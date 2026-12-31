"""The message store: the room's lines, kept on disk so a restart loses nothing.

The store holds posted messages in submission order. A consumer reads
them with a list, and removes what it has acted on with a pop, so a
list shows only messages nobody has taken yet.

It began as a list in memory that died with the server, and every
restart emptied the room. It now keeps a log. Each post and each pop is
appended to a file as it happens, and the file is replayed at start-up,
so the room comes back as it was. The log is the record and the list in
memory is derived from it, which is event sourcing in its plainest form:
"capture all changes to an application state as a sequence of events"
(Fowler, 2005). The same shape, live state beside an append-only
readable ledger, is what the survey in ``docs/landscape.adoc`` found in
the projects that persist.

Every message is numbered as it is posted, from one count shared by all
the rooms of the server, and the number is written with the message.
A reader that remembers the largest number it has seen can ask for
everything after it, in any room, with one call and no bookkeeping per
room. The number only grows: at start-up the count resumes above the
largest number found in any log, archives and saved copies included.

Nothing is deleted. A pop is a line in the log that says a message was
taken. Clearing the room closes the log under a timestamped name in an
archive directory and starts a new one. A room can also be saved under
a chosen name and restored later; restoring archives the current room
first, so it is never a way to lose one.

A store built without a directory keeps no log and behaves as the old
one did. Tests and one-off tools use that.

Key components:
    - MessageStore: the room, with post, list, pop, clear, save and restore.
    - Sequence: the server-wide count that orders messages across rooms.
    - RoomEntry: one saved or archived room, as a listing shows it.
    - RoomNameError, RoomUnknownError, RoomExistsError, RoomUnkeptError: refusals.
    - message_store_get: FastAPI dependency returning the shared store.

Typical usage:
    store = MessageStore(Path("/srv/musings/room"))
    posted = await store.message_post(MessageCreate(content="hello"))
    await store.room_save("before-the-demo")
    await store.messages_clear()
    await store.room_restore("before-the-demo")

Dependencies:
    Standard library and the message models. Every method takes the
    store's asyncio lock, so calls from concurrent requests serialize.
    The log is JSON Lines under the given directory: ``current.jsonl``,
    ``archive/<UTC time>.jsonl`` and ``saved/<name>.jsonl``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from app.models.message import Message, MessageCreate
from app.services.layout import HOUSE_ORG_NAME

CURRENT_NAME: str = "current.jsonl"
TOPIC_NAME: str = "topic.txt"
TOPIC_MAXIMUM: int = 300
ARCHIVE_DIR_NAME: str = "archive"
SAVED_DIR_NAME: str = "saved"
LOG_SUFFIX: str = ".jsonl"
ARCHIVE_STAMP_FORMAT: str = "%Y%m%dT%H%M%SZ"
NAME_PATTERN: re.Pattern[str] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
OP_POST: str = "post"
OP_POP: str = "pop"

MAIN_ROOM_NAME: str = "main"

RoomKind = Literal["saved", "archive"]


class Sequence:
    """A count that only grows, shared by every room of a server.

    Attributes:
        last: The largest number given out or seen so far; 0 at first.

    Example:
        >>> sequence = Sequence()
        >>> sequence.number_take(), sequence.number_take()
        (1, 2)
        >>> sequence.floor_raise(10)
        >>> sequence.number_take()
        11
    """

    def __init__(self) -> None:
        """Start the count at zero."""
        self.last: int = 0

    def number_take(self) -> int:
        """Give out the next number.

        Returns:
            A number larger than any given out or seen before.

        Example:
            >>> Sequence().number_take()
            1
        """
        self.last += 1
        return self.last

    def floor_raise(self, seen: int) -> None:
        """Make sure later numbers are larger than one found in a log.

        Args:
            seen: A number already used. A smaller one changes nothing.

        Example:
            >>> sequence = Sequence()
            >>> sequence.floor_raise(5)
            >>> sequence.last
            5
        """
        self.last = max(self.last, seen)


SEQUENCE = Sequence()


class RoomNameError(ValueError):
    """A room name that cannot be a file name.

    Example:
        >>> str(RoomNameError("bad"))
        'bad'
    """


class RoomUnknownError(LookupError):
    """No saved or archived room has the name asked for.

    Example:
        >>> str(RoomUnknownError("none"))
        'none'
    """


class RoomExistsError(ValueError):
    """A room is already saved under the name asked for.

    Example:
        >>> str(RoomExistsError("taken"))
        'taken'
    """


class RoomUnkeptError(RuntimeError):
    """The store keeps no log, so there is nothing to save, list or restore.

    Example:
        >>> str(RoomUnkeptError("no log"))
        'no log'
    """


@dataclass(frozen=True)
class RoomEntry:
    """One saved or archived room, as a listing shows it.

    Attributes:
        name: The name to restore it by.
        kind: ``saved`` for a room saved under a chosen name, ``archive``
            for one closed by a clear or a restore.
        messageCount: How many messages it would show if restored.
        savedAt: When the file was written.

    Example:
        >>> RoomEntry("demo", "saved", 3, datetime(2026, 12, 27, tzinfo=timezone.utc)).kind
        'saved'
    """

    name: str
    kind: RoomKind
    messageCount: int
    savedAt: datetime


def name_check(name: str) -> str:
    """Check a room name is safe to use as a file name.

    Args:
        name: The name given.

    Returns:
        The name, unchanged.

    Raises:
        RoomNameError: When it is empty, longer than 64 characters,
            starts with a dot or dash, or has a character other than
            letters, digits, dot, dash and underscore.

    Example:
        >>> name_check("before-the-demo")
        'before-the-demo'
    """
    if not NAME_PATTERN.fullmatch(name):
        raise RoomNameError(
            "A room name is 1 to 64 letters, digits, dots, dashes or underscores, "
            "starting with a letter or digit."
        )
    return name


def topic_clean(text: str) -> str:
    """Put a topic in the form it is kept in: one line, single spaces.

    Args:
        text: The topic as given.

    Returns:
        The topic, trimmed, with runs of white space made single spaces.

    Raises:
        ValueError: When the result is longer than ``TOPIC_MAXIMUM``.

    Example:
        >>> topic_clean(" plan  the demo ")
        'plan the demo'
    """
    topic: str = " ".join(text.split())
    if len(topic) > TOPIC_MAXIMUM:
        raise ValueError(f"A topic is at most {TOPIC_MAXIMUM} characters.")
    return topic


def records_replay(lines: list[str]) -> list[Message]:
    """Rebuild the visible room from the lines of a log.

    A line that is not a record this version understands is skipped: a
    server stopped mid-write leaves a torn last line, and one bad line
    must not cost the rest of the room.

    Args:
        lines: The log's lines, oldest first.

    Returns:
        The messages posted and not since popped, oldest first.

    Example:
        >>> post = '{"op": "post", "message": {"messageId": "m1", "content": "hi", '
        >>> post += '"author": "muse", "createdAt": "2026-12-27T12:00:00Z"}}'
        >>> [message.content for message in records_replay([post, "torn {"])]
        ['hi']
        >>> records_replay([post, '{"op": "pop", "messageId": "m1"}'])
        []
    """
    messages: dict[str, Message] = {}
    for line in lines:
        try:
            record: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("op") == OP_POST:
            try:
                message: Message = Message.model_validate(record.get("message"))
            except ValidationError:
                continue
            messages[message.messageId] = message
        elif record.get("op") == OP_POP:
            messages.pop(str(record.get("messageId")), None)
    return list(messages.values())


def record_render(message: Message) -> str:
    """Render the log line that records a post.

    Args:
        message: The stored message.

    Returns:
        One line of JSON, without a newline.

    Example:
        >>> stored = Message(
        ...     messageId="m1", content="hi", author="muse",
        ...     createdAt=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        ... )
        >>> records_replay([record_render(stored)])[0].author
        'muse'
    """
    # The organisation is where the log lies, so a room that moves need not be rewritten.
    return json.dumps(
        {"op": OP_POST, "message": message.model_dump(mode="json", exclude={"org"})}
    )


class MessageStore:
    """The room: posted messages in submission order, logged to disk when given a directory.

    Attributes:
        messages: Messages posted and not yet popped, oldest first.
        lock: Serializes every read and write of ``messages`` and the log.
        directory: Where the log is kept, or None for a store in memory only.
        roomName: The room this store is, written on each of its messages.
        org: The organisation the room is in, written on each of its
            messages as they are served. It is not what the log is
            trusted for: a room that moves takes its log with it.
        sequence: The count its messages are numbered from.

    Example:
        >>> import asyncio
        >>> store = MessageStore()
        >>> posted = asyncio.run(store.message_post(MessageCreate(content="hello")))
        >>> [message.content for message in asyncio.run(store.message_list())]
        ['hello']
    """

    def __init__(
        self,
        directory: Path | None = None,
        roomName: str = MAIN_ROOM_NAME,
        sequence: Sequence | None = None,
        org: str = HOUSE_ORG_NAME,
    ) -> None:
        """Initialize the store, replaying the log when a directory is given.

        Args:
            directory: Where to keep the log; None keeps nothing on disk.
            roomName: The room this store is.
            sequence: The count to number messages from; None uses the
                one shared by the whole process.
            org: The organisation the room is in.
        """
        self.org: str = org
        self.messages: list[Message] = []
        self.topic: str = ""
        self.lock = asyncio.Lock()
        self.directory: Path | None = None
        self.roomName: str = roomName
        self.sequence: Sequence = sequence if sequence is not None else SEQUENCE
        if directory is not None:
            self.log_open(directory)

    def log_open(self, directory: Path) -> int:
        """Start keeping the log in a directory, and load the room found there.

        Called once at start-up, before requests are served. Messages
        already in memory are replaced by the log's.

        Args:
            directory: Where the log is kept. It is created if missing.

        Returns:
            How many messages the room holds after loading.

        Example:
            >>> import tempfile
            >>> MessageStore().log_open(Path(tempfile.mkdtemp()))
            0
        """
        for folder in (directory, directory / ARCHIVE_DIR_NAME, directory / SAVED_DIR_NAME):
            folder.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        try:
            self.topic = topic_clean((directory / TOPIC_NAME).read_text("utf-8"))
        except (OSError, ValueError):
            self.topic = ""
        current: Path = directory / CURRENT_NAME
        for kept in directory.rglob("*" + LOG_SUFFIX):
            self.sequence.floor_raise(max((m.seq for m in _log_read(kept)), default=0))
        loaded: list[Message] = _log_read(current)
        self.messages = [self._message_adopt(message) for message in loaded]
        if [(m.room, m.seq) for m in self.messages] != [(m.room, m.seq) for m in loaded]:
            # A log from before messages were numbered. Number them once,
            # in order, and write the numbers down so they never change.
            self._current_write(self.messages)
        # A run stopped mid-write leaves a last line with no newline. Close
        # it, or the next record would be joined to it and lost with it.
        if current.is_file() and current.stat().st_size > 0:
            with open(current, "rb+") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
        return len(self.messages)

    def _message_adopt(self, message: Message) -> Message:
        """Make a message read from a log belong to this room, numbered.

        Args:
            message: A message as it was logged.

        Returns:
            The message with this room's name and organisation, and with
            a number from the count if the log gave it none.
        """
        seq: int = message.seq if message.seq > 0 else self.sequence.number_take()
        if (seq, message.room, message.org) == (message.seq, self.roomName, self.org):
            return message
        return message.model_copy(update={"room": self.roomName, "org": self.org, "seq": seq})

    def org_set(self, org: str) -> None:
        """Say the room is now in another organisation.

        Called with the room's lock held, by the registry as it moves the room.

        Args:
            org: The organisation it is in now.

        Example:
            >>> store = MessageStore()
            >>> store.org_set("films")
            >>> store.org
            'films'
        """
        self.org = org
        self.messages = [message.model_copy(update={"org": org}) for message in self.messages]

    def _current_write(self, messages: list[Message]) -> None:
        """Replace the current log with one that holds exactly these messages.

        Args:
            messages: The room's messages, oldest first.
        """
        if self.directory is None:
            return
        scratch: Path = self.directory / (CURRENT_NAME + ".tmp")
        scratch.write_text(
            "".join(record_render(message) + "\n" for message in messages), encoding="utf-8"
        )
        os.replace(scratch, self.directory / CURRENT_NAME)

    def _line_append(self, line: str) -> None:
        """Append one record to the current log, when a log is kept.

        Args:
            line: One line of JSON, without a newline.
        """
        if self.directory is None:
            return
        with open(self.directory / CURRENT_NAME, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def _directory_require(self) -> Path:
        """Return the log directory, or refuse when the store keeps no log.

        Returns:
            The directory.

        Raises:
            RoomUnkeptError: When the store is in memory only.
        """
        if self.directory is None:
            raise RoomUnkeptError("This server keeps no room history.")
        return self.directory

    def _current_archive(self) -> str | None:
        """Close the current log under a timestamped name and start an empty room.

        Returns:
            The archive's name, or None when there was no log to close:
            the room had never been written to, or no log is kept.
        """
        self.messages = []
        if self.directory is None:
            return None
        current: Path = self.directory / CURRENT_NAME
        if not current.exists() or current.stat().st_size == 0:
            return None
        stamp: str = datetime.now(timezone.utc).strftime(ARCHIVE_STAMP_FORMAT)
        name: str = stamp
        serial: int = 1
        while (self.directory / ARCHIVE_DIR_NAME / (name + LOG_SUFFIX)).exists():
            serial += 1
            name = f"{stamp}-{serial}"
        os.replace(current, self.directory / ARCHIVE_DIR_NAME / (name + LOG_SUFFIX))
        return name

    async def message_post(self, payload: MessageCreate) -> Message:
        """Store a message.

        Args:
            payload: Submission payload.

        Returns:
            The stored message.
        """
        async with self.lock:
            message = Message(
                messageId=uuid.uuid4().hex,
                content=payload.content,
                author=payload.author,
                createdAt=datetime.now(timezone.utc),
                room=self.roomName,
                org=self.org,
                seq=self.sequence.number_take(),
            )
            self._line_append(record_render(message))
            self.messages.append(message)
            return message

    async def topic_set(self, text: str) -> str:
        """Set what the room is for, or clear it with an empty text.

        The topic belongs to the room and not to its history: clearing
        the room, or restoring a saved copy of it, leaves the topic as
        it is. It is kept beside the log and read again at start-up.

        Args:
            text: The topic; runs of white space become single spaces.

        Returns:
            The topic as kept; empty when cleared.

        Raises:
            ValueError: When the text is longer than ``TOPIC_MAXIMUM``.

        Example:
            >>> import asyncio
            >>> asyncio.run(MessageStore().topic_set("  the   harbor demo "))
            'the harbor demo'
        """
        topic: str = topic_clean(text)
        async with self.lock:
            self.topic = topic
            if self.directory is not None:
                (self.directory / TOPIC_NAME).write_text(topic, encoding="utf-8")
        return topic

    async def message_list(self) -> list[Message]:
        """List messages in submission order.

        Returns:
            Every message posted and not yet popped.
        """
        async with self.lock:
            return list(self.messages)

    async def message_pop(self, messageId: str) -> Message | None:
        """Take one message out of the room, by identifier.

        This is the take-and-acknowledge operation: a consumer that has
        acted on a message pops it, so a list shows only messages nobody
        has acted on yet. The removal is atomic, so of two consumers
        popping the same identifier exactly one receives the message.
        In the log the message stays, followed by a record that it was
        taken.

        Args:
            messageId: Identifier of the message to remove.

        Returns:
            The removed message, or None when no message carries that
            identifier, including one already popped.

        Example:
            >>> import asyncio
            >>> store = MessageStore()
            >>> posted = asyncio.run(store.message_post(MessageCreate(content="take me")))
            >>> asyncio.run(store.message_pop(posted.messageId)).content
            'take me'
            >>> asyncio.run(store.message_pop(posted.messageId)) is None
            True
        """
        async with self.lock:
            for index, message in enumerate(self.messages):
                if message.messageId == messageId:
                    self._line_append(json.dumps({"op": OP_POP, "messageId": messageId}))
                    return self.messages.pop(index)
            return None

    async def messages_clear(self) -> int:
        """Empty the room. With a log, the room is archived, not destroyed.

        Returns:
            How many messages the room held; 0 when it was empty.

        Example:
            >>> import asyncio
            >>> store = MessageStore()
            >>> _ = asyncio.run(store.message_post(MessageCreate(content="one")))
            >>> asyncio.run(store.messages_clear())
            1
        """
        clearedCount, _archive = await self.room_clear()
        return clearedCount

    async def room_clear(self) -> tuple[int, str | None]:
        """Empty the room and say where it went.

        Returns:
            How many messages the room held, and the name of the archive
            it was closed under, or None when nothing was archived.

        Example:
            >>> import asyncio
            >>> asyncio.run(MessageStore().room_clear())
            (0, None)
        """
        async with self.lock:
            clearedCount: int = len(self.messages)
            return clearedCount, self._current_archive()

    async def room_save(self, name: str) -> RoomEntry:
        """Save the room as it stands under a chosen name. The room carries on.

        Args:
            name: The name to save it under.

        Returns:
            The saved room's entry.

        Raises:
            RoomNameError: When the name cannot be a file name.
            RoomExistsError: When a room is already saved under it.
            RoomUnkeptError: When the store keeps no log.

        Example:
            >>> import asyncio, tempfile
            >>> store = MessageStore(Path(tempfile.mkdtemp()))
            >>> _ = asyncio.run(store.message_post(MessageCreate(content="one")))
            >>> asyncio.run(store.room_save("demo")).messageCount
            1
        """
        directory: Path = self._directory_require()
        target: Path = directory / SAVED_DIR_NAME / (name_check(name) + LOG_SUFFIX)
        async with self.lock:
            if target.exists():
                raise RoomExistsError(f"A room is already saved as {name!r}.")
            scratch: Path = target.with_suffix(".tmp")
            scratch.write_text(
                "".join(record_render(message) + "\n" for message in self.messages),
                encoding="utf-8",
            )
            os.replace(scratch, target)
            return _entry_read(target, "saved")

    async def room_restore(self, name: str) -> tuple[int, str | None]:
        """Bring back a saved or archived room in place of the current one.

        The current room is archived first, so a restore can itself be
        undone by restoring that archive. A saved room is looked for
        before an archive of the same name. Restored messages keep the
        numbers they were posted with, so a reader following the feed
        is not handed them again as new.

        Args:
            name: The name of a saved room or an archive.

        Returns:
            How many messages the restored room holds, and the name of
            the archive the replaced room was closed under, or None when
            it had nothing in it.

        Raises:
            RoomNameError: When the name cannot be a file name.
            RoomUnknownError: When nothing is kept under it.
            RoomUnkeptError: When the store keeps no log.

        Example:
            >>> import asyncio, tempfile
            >>> store = MessageStore(Path(tempfile.mkdtemp()))
            >>> _ = asyncio.run(store.message_post(MessageCreate(content="one")))
            >>> _ = asyncio.run(store.room_save("demo"))
            >>> _ = asyncio.run(store.room_clear())
            >>> asyncio.run(store.room_restore("demo"))[0]
            1
        """
        directory: Path = self._directory_require()
        fileName: str = name_check(name) + LOG_SUFFIX
        async with self.lock:
            source: Path | None = next(
                (
                    candidate
                    for candidate in (
                        directory / SAVED_DIR_NAME / fileName,
                        directory / ARCHIVE_DIR_NAME / fileName,
                    )
                    if candidate.is_file()
                ),
                None,
            )
            if source is None:
                raise RoomUnknownError(f"No saved or archived room is named {name!r}.")
            restored: list[Message] = [
                self._message_adopt(message) for message in _log_read(source)
            ]
            archive: str | None = self._current_archive()
            self._current_write(restored)
            self.messages = restored
            return len(restored), archive

    async def rooms_list(self) -> list[RoomEntry]:
        """List the saved rooms and the archives, newest first.

        Returns:
            One entry for each. Empty when nothing has been saved or cleared.

        Raises:
            RoomUnkeptError: When the store keeps no log.

        Example:
            >>> import asyncio, tempfile
            >>> asyncio.run(MessageStore(Path(tempfile.mkdtemp())).rooms_list())
            []
        """
        directory: Path = self._directory_require()
        async with self.lock:
            entries: list[RoomEntry] = [
                _entry_read(path, kind)
                for kind, folder in (("saved", SAVED_DIR_NAME), ("archive", ARCHIVE_DIR_NAME))
                for path in (directory / folder).glob("*" + LOG_SUFFIX)
            ]
        return sorted(entries, key=lambda entry: entry.savedAt, reverse=True)


def _log_read(path: Path) -> list[Message]:
    """Read a log file into the room it describes.

    Args:
        path: The log file.

    Returns:
        The visible messages, oldest first. Empty when the file is missing.
    """
    if not path.is_file():
        return []
    return records_replay(path.read_text(encoding="utf-8").splitlines())


def _entry_read(path: Path, kind: RoomKind) -> RoomEntry:
    """Describe one saved or archived room.

    Args:
        path: Its log file.
        kind: Which directory it came from.

    Returns:
        Its entry.
    """
    return RoomEntry(
        name=path.name.removesuffix(LOG_SUFFIX),
        kind=kind,
        messageCount=len(_log_read(path)),
        savedAt=datetime.fromtimestamp(path.stat().st_mtime, timezone.utc),
    )


MESSAGE_STORE = MessageStore()


def message_store_get() -> MessageStore:
    """Return the process-wide message store (FastAPI dependency).

    It starts in memory. The server gives it a directory at start-up
    with ``log_open``; a process that only imports this module, a test
    or a tool, never touches the disk.

    Returns:
        The shared message store.
    """
    return MESSAGE_STORE
