"""Spark: a chat room over the ``/messages`` list.

The musings inbox is one shared list: anyone holding the token can post
to it with an author label, and anyone can read all of it. That is a
room already. Spark is the client that treats it as one, in the manner
of Unix ``talk`` and of IRC: what you type is posted for every listener,
and what anyone else posts appears above your prompt.

Spark needs nothing from the server beyond ``POST /messages`` and
``GET /messages``, so it works against any musings. A line of chat is an
ordinary message whose content starts with ``SPARK_MARKER``; spark shows
only marked messages, which keeps the work requests that share the list
out of the room, and it never deletes a message, since a deleted line
would vanish for every other listener too.

Because the list has no long-poll and no cursor, spark reads the whole
list every ``--interval`` seconds and shows what it has not shown
before. A line therefore arrives up to one interval late.

Key components:
    - SparkLine: one line of chat, parsed from a message.
    - Room: the room as one participant sees it: say a line, fetch the new ones.
    - line_render: one line as ``HH:MM author> text``.
    - names_recent: who has spoken lately, for ``/who``.
    - spark_run: the console script.

Typical usage:
    export MUSINGS_URL=https://musings.example.org:8888/api/v1
    export MUSINGS_TOKEN=<token>
    spark                      # join the room and talk
    spark --say "back in 5"    # post one line and leave
    spark --listen             # print the room to stdout, for a bridge

Dependencies:
    ``httpx`` and ``pydantic``, both already required by musings, and the
    standard ``readline`` module where the platform has it. The server
    must answer ``GET /messages`` with a list of objects carrying
    ``messageId``, ``content``, ``author`` and ``createdAt`` (ISO 8601).
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from client import transport

try:
    import readline
except ImportError:  # pragma: no cover - readline is absent only off POSIX
    readline = None  # type: ignore[assignment]  # optional module, checked before each use

SPARK_MARKER: str = "[spark] "
NAME_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
INTERVAL_DEFAULT_SECONDS: float = 2.0
HISTORY_DEFAULT_LINES: int = 20
WHO_WINDOW: timedelta = timedelta(minutes=10)
REQUEST_TIMEOUT_SECONDS: float = 15.0
CLEAR_LINE: str = "\r\x1b[K"
CURSOR_UP: str = "\x1b[{rows}A"
CLEAR_BELOW: str = "\r\x1b[J"


class WireMessage(BaseModel):
    """One message exactly as ``GET /messages`` returns it.

    Attributes:
        messageId: Identifier the server gave the message.
        content: Body text, marker included when the message is chat.
        author: Label the poster chose.
        createdAt: When the server stored the message.
    """

    messageId: str
    content: str
    author: str
    createdAt: datetime


WIRE_MESSAGES: TypeAdapter[list[WireMessage]] = TypeAdapter(list[WireMessage])


@dataclass(frozen=True)
class SparkLine:
    """One line of chat.

    Attributes:
        messageId: Identifier of the message that carries the line.
        author: Who said it.
        text: What was said, with the marker removed.
        createdAt: When the server stored it, timezone-aware.

    Example:
        >>> moment = datetime(2026, 12, 20, 14, 2, tzinfo=timezone.utc)
        >>> SparkLine("m1", "muse", "hello", moment).author
        'muse'
    """

    messageId: str
    author: str
    text: str
    createdAt: datetime


@dataclass
class RoomMemory:
    """Which lines a participant has already been shown.

    One participant may hold two views of the room, one to speak through
    and one polled from another thread. Sharing a memory between them is
    what keeps a line just spoken from being shown back to its speaker.

    Attributes:
        seen: Identifiers of the messages already shown or spoken.
        lock: Held for the whole of a post and while new lines are picked
            out, so a poll that races a post still finds the post recorded.

    Example:
        >>> RoomMemory().seen
        set()
    """

    seen: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


class RoomError(Exception):
    """The room could not be read or written: the server is away or answered wrongly."""


class Room:
    """The room as one participant sees it.

    A room remembers which lines it has already handed out, so each call
    to ``lines_fetch`` returns only what is new to this participant.

    Attributes:
        client: Authenticated HTTP client for the musings service.
        name: The author label this participant posts under.
        memory: The lines already shown to this participant.

    Example:
        >>> room = Room(client, "rudolph")  # doctest: +SKIP
        >>> room.line_say("hello")  # doctest: +SKIP
        >>> [line.text for line in room.lines_fetch()]  # doctest: +SKIP
        []
    """

    def __init__(self, client: httpx.Client, name: str, memory: RoomMemory | None = None) -> None:
        """Join the room under a name.

        Args:
            client: Authenticated HTTP client for the musings service.
            name: Author label to post under.
            memory: Memory to share with another view of the same room
                held by the same participant; None starts a fresh one.
        """
        self.client: httpx.Client = client
        self.name: str = name
        self.memory: RoomMemory = memory if memory is not None else RoomMemory()

    def lines_list(self) -> list[SparkLine]:
        """Read every line of chat the server holds, oldest first.

        Returns:
            All marked messages as lines, ordered by time and then by
            identifier. Empty when the room is silent.

        Raises:
            RoomError: If the server cannot be reached, answers with an
                error status, or sends something that is not a message list.

        Example:
            >>> len(room.lines_list())  # doctest: +SKIP
            3
        """
        try:
            response = self.client.get("/messages")
            response.raise_for_status()
            messages: list[WireMessage] = WIRE_MESSAGES.validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as error:
            raise RoomError(str(error)) from error
        lines: list[SparkLine] = [
            SparkLine(
                messageId=message.messageId,
                author=message.author,
                text=message.content[len(SPARK_MARKER) :],
                createdAt=message.createdAt,
            )
            for message in messages
            if message.content.startswith(SPARK_MARKER)
        ]
        return sorted(lines, key=lambda line: (line.createdAt, line.messageId))

    def lines_fetch(self) -> list[SparkLine]:
        """Read the lines this participant has not been handed yet.

        Returns:
            New lines, oldest first, the participant's own excluded when
            they were posted through ``line_say``. Empty when nothing is new.

        Raises:
            RoomError: As ``lines_list``.

        Example:
            >>> for line in room.lines_fetch():  # doctest: +SKIP
            ...     print(line_render(line))
        """
        lines: list[SparkLine] = self.lines_list()
        with self.memory.lock:
            fresh: list[SparkLine] = [
                line for line in lines if line.messageId not in self.memory.seen
            ]
            self.memory.seen.update(line.messageId for line in fresh)
        return fresh

    def history_skip(self, keep: int) -> list[SparkLine]:
        """Mark what is already in the room as seen, returning only its tail.

        Called once on joining, so that a participant starts with the
        last few lines for context and is not replayed the whole room.

        Args:
            keep: How many of the most recent lines to return; 0 returns none.

        Returns:
            The last ``keep`` lines, oldest first.

        Raises:
            RoomError: As ``lines_list``.

        Example:
            >>> room.history_skip(0)  # doctest: +SKIP
            []
        """
        lines: list[SparkLine] = self.lines_fetch()
        return lines[len(lines) - keep :] if keep > 0 else []

    def line_say(self, text: str) -> SparkLine:
        """Post one line to the room.

        The line is remembered as seen, so the speaker is not shown their
        own words a second time by the next ``lines_fetch``.

        Args:
            text: What to say. Must contain something other than whitespace.

        Returns:
            The line as the server stored it, with the server's time, which
            is the proof it was sent and the stamp to show beside it.

        Raises:
            ValueError: If ``text`` is empty or only whitespace.
            RoomError: If the server cannot be reached or refuses the post.

        Example:
            >>> room.line_say("hello").author  # doctest: +SKIP
            'rudolph'
        """
        if not text.strip():
            raise ValueError("a line of chat cannot be empty")
        with self.memory.lock:
            try:
                response = self.client.post(
                    "/messages", json={"content": f"{SPARK_MARKER}{text}", "author": self.name}
                )
                response.raise_for_status()
                posted: WireMessage = WireMessage.model_validate_json(response.content)
            except (httpx.HTTPError, ValidationError) as error:
                raise RoomError(str(error)) from error
            self.memory.seen.add(posted.messageId)
        return SparkLine(
            messageId=posted.messageId,
            author=posted.author,
            text=posted.content.removeprefix(SPARK_MARKER),
            createdAt=posted.createdAt,
        )


def line_render(line: SparkLine, flat: bool = False) -> str:
    """Render one line of chat for a terminal or a pipe.

    Args:
        line: The line to render.
        flat: When True the result is exactly one physical line, with any
            newline in the text written as the two characters ``\\n``, so
            a program reading a pipe gets one line of chat per line read.
            When False a multi-line text keeps its newlines, each
            continuation indented.

    Returns:
        ``HH:MM author> text``, the time in the local timezone.

    Example:
        >>> moment = datetime(2026, 12, 20, 14, 2).astimezone()
        >>> line_render(SparkLine("m1", "muse", "hello", moment))
        '14:02 muse> hello'
        >>> line_render(SparkLine("m1", "muse", "one\\ntwo", moment), flat=True)
        '14:02 muse> one\\\\ntwo'
    """
    stamp: str = line.createdAt.astimezone().strftime("%H:%M")
    text: str = line.text.replace("\n", "\\n") if flat else line.text.replace("\n", "\n    ")
    return f"{stamp} {line.author}> {text}"


def names_recent(lines: list[SparkLine], now: datetime) -> list[str]:
    """List who has spoken within ``WHO_WINDOW`` of a moment.

    The list has no presence of its own, so this is the best available
    answer to "who is here": a silent listener does not appear in it.

    Args:
        lines: Lines of chat, in any order.
        now: The moment to measure back from, timezone-aware.

    Returns:
        Distinct author names, sorted. Empty if nobody spoke in the window.

    Example:
        >>> now = datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc)
        >>> old = SparkLine("m1", "duet", "hi", now - timedelta(hours=1))
        >>> new = SparkLine("m2", "muse", "hi", now - timedelta(minutes=1))
        >>> names_recent([old, new], now)
        ['muse']
    """
    return sorted({line.author for line in lines if now - line.createdAt <= WHO_WINDOW})


def name_resolve(given: str | None) -> str:
    """Choose the name to speak under, and check it.

    Args:
        given: Name from ``--name``, or None to fall back to
            ``MUSINGS_SPARK_NAME`` and then to the login name.

    Returns:
        A name matching ``NAME_PATTERN``.

    Raises:
        ValueError: If the chosen name does not match ``NAME_PATTERN``.

    Example:
        >>> name_resolve("muse")
        'muse'
    """
    name: str = given or os.environ.get("MUSINGS_SPARK_NAME", "") or getpass.getuser()
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"spark name {name!r} is not usable: 1 to 32 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return name


def incoming_print(text: str, prompt: str) -> None:
    """Print text that arrived while the user may be typing.

    On a terminal with ``readline`` the half-typed input line is erased,
    the text is printed in its place, and the prompt and the typed text
    are drawn again beneath it. Anywhere else the text is simply printed.

    Args:
        text: What to print, without a trailing newline.
        prompt: The prompt ``input`` is currently showing.
    """
    if readline is None or not sys.stdout.isatty():
        print(text, flush=True)
        return
    sys.stdout.write(f"{CLEAR_LINE}{text}\n{prompt}{readline.get_line_buffer()}")
    sys.stdout.flush()


def sent_print(line: SparkLine, prompt: str, typed: str) -> None:
    """Show a line just sent as the room has it, with the server's time.

    On a terminal the row or rows holding the prompt and the typed text
    are replaced by the rendered line, so the screen reads as one
    transcript in which the speaker's lines are stamped like everyone
    else's. Anywhere else the rendered line is simply printed, since
    typed input is not echoed there.

    Args:
        line: The line as the server stored it.
        prompt: The prompt the text was typed at.
        typed: The text exactly as typed, used to count the rows to replace.
    """
    rendered: str = line_render(line)
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        print(rendered, flush=True)
        return
    columns: int = max(shutil.get_terminal_size().columns, 1)
    rows: int = (len(prompt) + len(typed)) // columns + 1
    sys.stdout.write(f"{CURSOR_UP.format(rows=rows)}{CLEAR_BELOW}{rendered}\n")
    sys.stdout.flush()


class RoomWatch:
    """Poll a room and hand each new line to a callback, reporting outages once.

    Attributes:
        room: The room polled.
        interval: Seconds between polls.
        onLine: Called with each new line, in order.
        onNotice: Called with a short notice when the room is lost and
            again when it is back, never once per failed poll.

    Example:
        >>> watch = RoomWatch(room, 2.0, print, print)  # doctest: +SKIP
        >>> watch.start()  # doctest: +SKIP
    """

    def __init__(
        self,
        room: Room,
        interval: float,
        onLine: Callable[[SparkLine], None],
        onNotice: Callable[[str], None],
    ) -> None:
        """Prepare a watch; nothing is polled until it is started or stepped.

        Args:
            room: The room to poll.
            interval: Seconds between polls.
            onLine: Called with each new line, in order.
            onNotice: Called with outage and recovery notices.
        """
        self.room: Room = room
        self.interval: float = interval
        self.onLine: Callable[[SparkLine], None] = onLine
        self.onNotice: Callable[[str], None] = onNotice
        self._stopped: threading.Event = threading.Event()
        self._lost: bool = False
        self._thread: threading.Thread | None = None

    def room_poll(self) -> None:
        """Poll once, delivering new lines or noting a change in reachability.

        Example:
            >>> watch.room_poll()  # doctest: +SKIP
        """
        try:
            lines: list[SparkLine] = self.room.lines_fetch()
        except RoomError as error:
            if not self._lost:
                self._lost = True
                self.onNotice(f"spark: lost the room ({error}); still trying")
            return
        if self._lost:
            self._lost = False
            self.onNotice("spark: back in the room")
        for line in lines:
            self.onLine(line)

    def polls_run(self) -> None:
        """Poll until stopped, waiting ``interval`` seconds between polls.

        Example:
            >>> watch.polls_run()  # doctest: +SKIP
        """
        while not self._stopped.is_set():
            self.room_poll()
            self._stopped.wait(self.interval)

    def start(self) -> None:
        """Begin polling on a daemon thread.

        Example:
            >>> watch.start()  # doctest: +SKIP
        """
        self._thread = threading.Thread(target=self.polls_run, name="spark-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop polling and wait briefly for the thread to end.

        Example:
            >>> watch.stop()  # doctest: +SKIP
        """
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=REQUEST_TIMEOUT_SECONDS)


def who_print(room: Room) -> None:
    """Print who has spoken in the room lately, for ``/who``.

    Args:
        room: The room to ask.
    """
    try:
        names: list[str] = names_recent(room.lines_list(), datetime.now(timezone.utc))
    except RoomError as error:
        print(f"spark: cannot read the room: {error}", file=sys.stderr)
        return
    minutes: int = int(WHO_WINDOW.total_seconds() // 60)
    if names:
        print(f"spoke in the last {minutes} minutes: {', '.join(names)}")
    else:
        print(f"nobody has spoken in the last {minutes} minutes")


def conversation_run(room: Room, watchRoom: Room, interval: float, history: int) -> int:
    """Run the interactive room until the user leaves.

    Args:
        room: The room used to say lines, on the calling thread.
        watchRoom: A second view of the same room with its own HTTP
            client and the same memory, polled from the watch thread.
        interval: Seconds between polls.
        history: How many earlier lines to show on joining.

    Returns:
        Process exit status: 0 after a normal leave, 1 if the room could
        not be read on joining.
    """
    prompt: str = f"{room.name}> "
    try:
        earlier: list[SparkLine] = watchRoom.history_skip(history)
    except RoomError as error:
        print(f"spark: cannot join the room: {error}", file=sys.stderr)
        return 1
    for line in earlier:
        print(line_render(line))
    print("spark: in the room as " + room.name + "; /who lists speakers, /quit or Ctrl-D leaves")
    watch = RoomWatch(
        watchRoom,
        interval,
        onLine=lambda line: incoming_print(line_render(line), prompt),
        onNotice=lambda notice: incoming_print(notice, prompt),
    )
    watch.start()
    try:
        while True:
            try:
                typed: str = input(prompt)
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue
            text: str = typed.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                break
            if text == "/who":
                who_print(room)
                continue
            try:
                sent: SparkLine = room.line_say(text)
            except RoomError as error:
                print(f"spark: not sent: {error}", file=sys.stderr)
                continue
            sent_print(sent, prompt, typed)
    finally:
        watch.stop()
    return 0


def listening_run(room: Room, interval: float, history: int) -> int:
    """Print the room to stdout, one line of chat per line, until interrupted.

    Args:
        room: The room to listen to.
        interval: Seconds between polls.
        history: How many earlier lines to print first.

    Returns:
        Process exit status: 0 when interrupted, 1 if the room could not
        be read on joining.
    """
    try:
        earlier: list[SparkLine] = room.history_skip(history)
    except RoomError as error:
        print(f"spark: cannot join the room: {error}", file=sys.stderr)
        return 1
    for line in earlier:
        print(line_render(line, flat=True), flush=True)
    watch = RoomWatch(
        room,
        interval,
        onLine=lambda line: print(line_render(line, flat=True), flush=True),
        onNotice=lambda notice: print(notice, file=sys.stderr, flush=True),
    )
    try:
        watch.polls_run()
    except KeyboardInterrupt:
        pass
    return 0


def spark_run(argv: list[str] | None = None) -> None:
    """Run spark: join the room, say one line, or listen.

    Args:
        argv: Argument list; None means sys.argv.

    Raises:
        SystemExit: Always, with status 0 on success, 1 when the room
            cannot be reached, and 2 for a usage error or missing settings.

    Example:
        >>> spark_run(["--say", "hello"])  # doctest: +SKIP
    """
    parser = argparse.ArgumentParser(
        description="A chat room over the musings message list: type to everyone listening."
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Name others see. Default: MUSINGS_SPARK_NAME, then your login name.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--say", metavar="TEXT", default=None, help="Post one line and exit.")
    mode.add_argument(
        "--listen",
        action="store_true",
        help="Print the room to stdout, one line of chat per line, and read no input.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=INTERVAL_DEFAULT_SECONDS,
        help=f"Seconds between polls of the room (default {INTERVAL_DEFAULT_SECONDS:g}).",
    )
    parser.add_argument(
        "--history",
        type=int,
        default=None,
        help=f"Earlier lines to show on joining (default {HISTORY_DEFAULT_LINES}, "
        "or 0 with --listen).",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")
    if args.history is not None and args.history < 0:
        parser.error("--history cannot be negative")
    try:
        name: str = name_resolve(args.name)
    except ValueError as error:
        parser.error(str(error))
    room = Room(transport.client_build(timeout=REQUEST_TIMEOUT_SECONDS), name)
    if args.say is not None:
        try:
            room.line_say(args.say)
        except ValueError as error:
            parser.error(str(error))
        except RoomError as error:
            print(f"spark: not sent: {error}", file=sys.stderr)
            raise SystemExit(1) from error
        raise SystemExit(0)
    if args.listen:
        raise SystemExit(listening_run(room, args.interval, args.history or 0))
    history: int = HISTORY_DEFAULT_LINES if args.history is None else args.history
    watchRoom = Room(transport.client_build(timeout=REQUEST_TIMEOUT_SECONDS), name, room.memory)
    raise SystemExit(conversation_run(room, watchRoom, args.interval, history))


if __name__ == "__main__":
    spark_run()
