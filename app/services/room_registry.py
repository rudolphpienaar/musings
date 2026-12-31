"""The rooms beside the main one: a named message store each, with its own log.

musings began with one room, the list behind ``/messages``. That room
stays what it was, under the name ``main``, and every agent that reads
``/messages`` keeps reading it. This registry holds the others. Each is
a ``MessageStore`` of its own with its own directory, so each has its
own log, its own archives and its own saved copies, and clearing one
room does nothing to another.

It exists so that a side conversation, a single task or a guest can
have a place that is not the room everyone is woken for. It follows the
channels of Internet Relay Chat, "a named group of one or more clients
which will all receive messages addressed to that channel" (Oikarinen
and Reed, 1993, RFC 1459, section 1.3). There a channel "ceases to
exist when the last client leaves it". Here a room stays once made,
with or without anyone in it, because agents come and go by the minute
and the conversation has to be there when they return. Joining is a
matter of which path a client reads, not of state held on the server.

The registry does not own the main room. A caller resolves ``main`` to
the shared message store and any other name here, which keeps the main
room's wiring, and every test that replaces it, as it was.

Key components:
    - RoomRegistry: the named rooms, made on request and found at start-up.
    - RoomSummary: one room as a listing shows it.
    - RoomReservedError: a name the registry will not make.
    - RoomDuplicateError: one name held by two organisations.
    - room_registry_get: FastAPI dependency returning the shared registry.

Typical usage:
    registry = RoomRegistry(Path("/srv/musings/rooms"))
    store, made = registry.room_create("sketches")
    await store.message_post(MessageCreate(content="hello"))

Dependencies:
    The message store. Given a directory, each room is a subdirectory of
    it named for the room; the subdirectory ``main`` belongs to the main
    room and is left alone, as is ``files``, which holds an
    organisation's files and is no room. Given the folder of the
    organisations (``orgs_open``), the rooms of every organisation are
    found, each in its own organisation's folder. Without a directory,
    rooms live in memory.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.services.layout import FILES_DIR_NAME
from app.services.message_store import MAIN_ROOM_NAME, NAME_PATTERN, MessageStore, name_check

ROOM_NAMES_RESERVED: frozenset[str] = frozenset({MAIN_ROOM_NAME, FILES_DIR_NAME})


class RoomReservedError(ValueError):
    """A room name that is already spoken for.

    Example:
        >>> str(RoomReservedError("main"))
        'main'
    """


class RoomDuplicateError(ValueError):
    """Two organisations hold a room of one name, and rooms are found by name alone.

    Example:
        >>> str(RoomDuplicateError("sketches"))
        'sketches'
    """


def _rooms_load(directory: Path) -> dict[str, MessageStore]:
    """Load the rooms that are folders of one directory.

    Args:
        directory: A folder whose subfolders are rooms.

    Returns:
        Each room's store, by name. A subfolder whose name could not be
        a room's is passed over, as are the main room's and the folder
        of an organisation's files.
    """
    return {
        path.name: MessageStore(path, path.name)
        for path in sorted(directory.iterdir())
        if path.is_dir()
        and path.name not in ROOM_NAMES_RESERVED
        and NAME_PATTERN.fullmatch(path.name)
    }


@dataclass(frozen=True)
class RoomSummary:
    """One room, as a listing shows it.

    Attributes:
        name: The room's name.
        messageCount: How many messages it holds now.
        lastAt: When its newest message was posted, or None when empty.
        topic: What the room is for, as its owner set it; empty if unset.

    Example:
        >>> RoomSummary("sketches", 0, None).name
        'sketches'
    """

    name: str
    messageCount: int
    lastAt: datetime | None
    topic: str = ""


async def room_summarize(name: str, store: MessageStore) -> RoomSummary:
    """Describe one room from its store.

    Args:
        name: The room's name.
        store: Its messages.

    Returns:
        The room's summary.

    Example:
        >>> import asyncio
        >>> asyncio.run(room_summarize("main", MessageStore())).messageCount
        0
    """
    messages = await store.message_list()
    return RoomSummary(
        name, len(messages), messages[-1].createdAt if messages else None, store.topic
    )


class RoomRegistry:
    """The named rooms other than the main one.

    Attributes:
        rooms: Each room's store, by name.
        directory: Where a new room's directory is made, or None for
            rooms kept in memory only.
        orgsDirectory: The folder of the organisations, when the rooms
            were opened by organisation; None otherwise.

    Example:
        >>> registry = RoomRegistry()
        >>> registry.room_create("sketches")[1]
        True
        >>> registry.names_list()
        ['sketches']
    """

    def __init__(self, directory: Path | None = None) -> None:
        """Initialize the registry, finding the rooms already on disk.

        Args:
            directory: Where the rooms' directories are; None keeps
                rooms in memory.
        """
        self.rooms: dict[str, MessageStore] = {}
        self.directory: Path | None = None
        self.orgsDirectory: Path | None = None
        if directory is not None:
            self.rooms_open(directory)

    def rooms_open(self, directory: Path) -> int:
        """Keep rooms under a directory, and load those found there.

        A subdirectory whose name could not be a room's is ignored, as
        is the main room's.

        Args:
            directory: Where the rooms' directories are. Created if missing.

        Returns:
            How many rooms were found.

        Example:
            >>> import tempfile
            >>> RoomRegistry().rooms_open(Path(tempfile.mkdtemp()))
            0
        """
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.orgsDirectory = None
        self.rooms = _rooms_load(directory)
        return len(self.rooms)

    def orgs_open(self, orgsDirectory: Path, house: str) -> int:
        """Keep rooms by organisation, and load those of every organisation.

        Called once at start-up. A room made afterwards goes into the
        house organisation unless another is named.

        Args:
            orgsDirectory: The folder that holds one folder for each
                organisation. Created if missing.
            house: The organisation new rooms are made in.

        Returns:
            How many rooms were found.

        Raises:
            RoomDuplicateError: When two organisations hold a room of
                the same name.

        Example:
            >>> import tempfile
            >>> orgs = Path(tempfile.mkdtemp())
            >>> (orgs / "reza" / "reza").mkdir(parents=True)
            >>> registry = RoomRegistry()
            >>> registry.orgs_open(orgs, "musings"), registry.names_list()
            (1, ['reza'])
        """
        (orgsDirectory / house).mkdir(parents=True, exist_ok=True)
        rooms: dict[str, MessageStore] = {}
        for org in sorted(each for each in orgsDirectory.iterdir() if each.is_dir()):
            found: dict[str, MessageStore] = _rooms_load(org)
            twice: set[str] = rooms.keys() & found.keys()
            if twice:
                raise RoomDuplicateError(
                    f"More than one organisation under {orgsDirectory} has a room named "
                    f"{', '.join(sorted(twice))}."
                )
            rooms.update(found)
        self.directory = orgsDirectory / house
        self.orgsDirectory = orgsDirectory
        self.rooms = rooms
        return len(self.rooms)

    def room_get(self, name: str) -> MessageStore | None:
        """Find a room by name.

        Args:
            name: The room's name.

        Returns:
            Its store, or None when there is no such room here. The main
            room is not here.

        Example:
            >>> RoomRegistry().room_get("nowhere") is None
            True
        """
        return self.rooms.get(name)

    def room_create(self, name: str, org: str | None = None) -> tuple[MessageStore, bool]:
        """Make a room, or find it if it is already there.

        Args:
            name: The room's name.
            org: The organisation to make it in, when the rooms are kept
                by organisation; None for the house organisation. A room
                already there stays where it is.

        Returns:
            The room's store, and whether this call made it.

        Raises:
            RoomNameError: When the name cannot be a directory name.
            RoomReservedError: When the name is the main room's, or the
                one kept for an organisation's files.

        Example:
            >>> registry = RoomRegistry()
            >>> registry.room_create("sketches")[1], registry.room_create("sketches")[1]
            (True, False)
        """
        if name_check(name) == MAIN_ROOM_NAME:
            raise RoomReservedError(f"The room {MAIN_ROOM_NAME!r} always exists.")
        if name in ROOM_NAMES_RESERVED:
            raise RoomReservedError(f"No room can be named {name!r}.")
        existing: MessageStore | None = self.rooms.get(name)
        if existing is not None:
            return existing, False
        directory: Path | None = self.directory
        if org is not None and self.orgsDirectory is not None:
            directory = self.orgsDirectory / org
        store = MessageStore(directory / name if directory is not None else None, name)
        self.rooms[name] = store
        return store, True

    def names_list(self) -> list[str]:
        """List the rooms' names.

        Returns:
            The names, sorted. The main room is not among them.

        Example:
            >>> RoomRegistry().names_list()
            []
        """
        return sorted(self.rooms)


ROOM_REGISTRY = RoomRegistry()


def room_registry_get() -> RoomRegistry:
    """Return the process-wide room registry (FastAPI dependency).

    It starts in memory. The server gives it a directory at start-up
    with ``rooms_open``.

    Returns:
        The shared registry.
    """
    return ROOM_REGISTRY
