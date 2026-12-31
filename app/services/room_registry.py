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

Since 0.41.0 a room belongs to an organisation, and a room is known by
the two names together: ``RoomRef("reza", "studio")``. Two organisations
may each have a room of one name. A name on its own is still enough
wherever it can only mean one room, which is how every address from
before organisations keeps working: ``room_find`` looks first in the
organisation the caller prefers, then in the server's own, then for the
one room of that name anywhere.

Key components:
    - RoomRef: an organisation's name and a room's, which together name a room.
    - RoomAddress, address_parse: a room as someone wrote it, taken apart.
    - RoomRegistry: the rooms, made on request and found at start-up.
    - RoomSummary: one room as a listing shows it.
    - RoomReservedError: a name the registry will not make.
    - RoomAmbiguousError: a bare name that more than one organisation holds.
    - RoomLimitError: an organisation that has as many rooms as it may.
    - RoomTakenError: a move onto a room that is already there.
    - room_registry_get: FastAPI dependency returning the shared registry.

Typical usage:
    registry = RoomRegistry()
    registry.orgs_open(Path("/srv/musings/orgs"), "musings")
    store, made = registry.room_create("sketches")
    studio, made = registry.room_create("studio", "reza")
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

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.services.layout import FILES_DIR_NAME, HOUSE_ORG_NAME
from app.services.message_store import MAIN_ROOM_NAME, NAME_PATTERN, MessageStore, name_check

ROOM_NAMES_RESERVED: frozenset[str] = frozenset({MAIN_ROOM_NAME, FILES_DIR_NAME})
# The separator of an organisation and a room when the two are written as one word.
ADDRESS_SEPARATOR: str = "/"


class RoomReservedError(ValueError):
    """A room name that is already spoken for.

    Example:
        >>> str(RoomReservedError("main"))
        'main'
    """


class RoomAmbiguousError(ValueError):
    """A room named without its organisation, where more than one organisation has it.

    Example:
        >>> str(RoomAmbiguousError("studio"))
        'studio'
    """


class RoomLimitError(ValueError):
    """An organisation that already has as many rooms as it may.

    Example:
        >>> str(RoomLimitError("20"))
        '20'
    """


class RoomTakenError(ValueError):
    """A room that cannot be moved, since where it would go there is one already.

    Example:
        >>> str(RoomTakenError("studio"))
        'studio'
    """


@dataclass(frozen=True, order=True)
class RoomRef:
    """An organisation's name and a room's, which together name a room.

    Attributes:
        org: The organisation the room is in.
        name: The room's name, which is its own within the organisation.

    Example:
        >>> RoomRef("reza", "studio").address, RoomRef("musings", "main").address
        ('reza/studio', 'main')
        >>> RoomRef("reza", "reza").address, RoomRef("reza", "reza").twin
        ('reza', RoomRef(org='musings', name='reza'))
    """

    org: str
    name: str

    @property
    def address(self) -> str:
        """The room as one word: ``ORG/NAME``, or the name alone where that cannot mislead.

        The name alone is the room of the server's own organisation, and
        a user's own room, which is named as its organisation is. Those
        are the rooms there were before organisations, and they keep the
        word they were known by.
        """
        if self.org in (HOUSE_ORG_NAME, self.name):
            return self.name
        return f"{self.org}{ADDRESS_SEPARATOR}{self.name}"

    @property
    def twin(self) -> RoomRef | None:
        """The other room that the name alone could mean, which therefore may not exist."""
        if self.org == self.name:
            return RoomRef(HOUSE_ORG_NAME, self.name)
        if self.org == HOUSE_ORG_NAME:
            return RoomRef(self.name, self.name)
        return None


@dataclass(frozen=True)
class RoomAddress:
    """A room as someone wrote it: its name, with or without its organisation.

    Attributes:
        org: The organisation, or None when only the name was written.
        name: The room's name.

    Example:
        >>> RoomAddress(None, "main").name
        'main'
    """

    org: str | None
    name: str


def address_parse(address: str) -> RoomAddress:
    """Take a room written as one word apart.

    Args:
        address: ``NAME`` or ``ORG/NAME``.

    Returns:
        The organisation, or None when none was given, and the name.

    Example:
        >>> address_parse("reza/studio"), address_parse("main")
        (RoomAddress(org='reza', name='studio'), RoomAddress(org=None, name='main'))
    """
    org, separator, name = address.partition(ADDRESS_SEPARATOR)
    return RoomAddress(org, name) if separator else RoomAddress(None, address)


def _rooms_load(directory: Path, org: str) -> dict[RoomRef, MessageStore]:
    """Load the rooms that are folders of one directory.

    Args:
        directory: A folder whose subfolders are rooms.
        org: The organisation those rooms are in.

    Returns:
        Each room's store. A subfolder whose name could not be a room's
        is passed over, as are the main room's and the folder of an
        organisation's files.
    """
    return {
        RoomRef(org, path.name): MessageStore(path, path.name, org=org)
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
        org: The organisation the room is in.

    Example:
        >>> RoomSummary("sketches", 0, None).name
        'sketches'
    """

    name: str
    messageCount: int
    lastAt: datetime | None
    topic: str = ""
    org: str = HOUSE_ORG_NAME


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
        name, len(messages), messages[-1].createdAt if messages else None, store.topic, store.org
    )


class RoomRegistry:
    """The rooms other than the main one, each in its organisation.

    Attributes:
        rooms: Each room's store, by organisation and name.
        orgs: The organisations there are, the server's own among them.
        directory: Where a room of the server's own organisation is
            made, or None for rooms kept in memory only.
        orgsDirectory: The folder of the organisations, when the rooms
            were opened by organisation; None otherwise.
        house: The server's own organisation, where a room goes when no
            other is named.

    Example:
        >>> registry = RoomRegistry()
        >>> registry.room_create("sketches")[1], registry.room_create("studio", "reza")[1]
        (True, True)
        >>> registry.names_list()
        ['sketches', 'studio']
        >>> [ref.address for ref in registry.refs_list()]
        ['sketches', 'reza/studio']
    """

    def __init__(self, directory: Path | None = None) -> None:
        """Initialize the registry, finding the rooms already on disk.

        Args:
            directory: Where the rooms' directories are; None keeps
                rooms in memory.
        """
        self.rooms: dict[RoomRef, MessageStore] = {}
        self.house: str = HOUSE_ORG_NAME
        self.orgs: set[str] = {HOUSE_ORG_NAME}
        self.directory: Path | None = None
        self.orgsDirectory: Path | None = None
        if directory is not None:
            self.rooms_open(directory)

    def rooms_open(self, directory: Path) -> int:
        """Keep rooms under one directory, all in the server's own organisation.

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
        self.orgs = {self.house}
        self.rooms = _rooms_load(directory, self.house)
        return len(self.rooms)

    def orgs_open(self, orgsDirectory: Path, house: str) -> int:
        """Keep rooms by organisation, and load those of every organisation.

        Called once at start-up. A room made afterwards goes into the
        house organisation unless another is named.

        Args:
            orgsDirectory: The folder that holds one folder for each
                organisation. Created if missing.
            house: The server's own organisation.

        Returns:
            How many rooms were found.

        Example:
            >>> import tempfile
            >>> orgs = Path(tempfile.mkdtemp())
            >>> (orgs / "reza" / "reza").mkdir(parents=True)
            >>> registry = RoomRegistry()
            >>> registry.orgs_open(orgs, "musings"), registry.names_list()
            (1, ['reza'])
            >>> sorted(registry.orgs)
            ['musings', 'reza']
        """
        (orgsDirectory / house).mkdir(parents=True, exist_ok=True)
        rooms: dict[RoomRef, MessageStore] = {}
        orgs: set[str] = set()
        for org in sorted(each for each in orgsDirectory.iterdir() if each.is_dir()):
            orgs.add(org.name)
            rooms.update(_rooms_load(org, org.name))
        self.house = house
        self.directory = orgsDirectory / house
        self.orgsDirectory = orgsDirectory
        self.orgs = orgs
        self.rooms = rooms
        return len(self.rooms)

    def room_get(self, name: str, org: str | None = None) -> MessageStore | None:
        """Find a room by name, in one organisation or wherever it can only be one room.

        Args:
            name: The room's name.
            org: The organisation to look in; None to look as
                ``room_find`` does with no preference.

        Returns:
            Its store, or None when there is no such room here, or the
            name alone does not say which. The main room is not here.

        Example:
            >>> RoomRegistry().room_get("nowhere") is None
            True
        """
        try:
            ref: RoomRef | None = self.room_find(name, org)
        except RoomAmbiguousError:
            return None
        return None if ref is None else self.rooms[ref]

    def room_find(
        self, name: str, org: str | None = None, prefer: str | None = None
    ) -> RoomRef | None:
        """Say which room a name means.

        Args:
            name: The room's name.
            org: The organisation it must be in; None when the caller
                gave only the name.
            prefer: The caller's own organisation, looked in first when
                only the name was given.

        Returns:
            The room; None when there is none. With an organisation
            given, only that one is looked in. With none, the preferred
            organisation is looked in, then the server's own, and then
            the room is taken if only one organisation has it.

        Raises:
            RoomAmbiguousError: When only the name was given, neither
                the preferred organisation nor the server's own has the
                room, and more than one other does.

        Example:
            >>> registry = RoomRegistry()
            >>> made = registry.room_create("studio", "reza")
            >>> registry.room_find("studio"), registry.room_find("studio", "ana") is None
            (RoomRef(org='reza', name='studio'), True)
        """
        if org is not None:
            return RoomRef(org, name) if RoomRef(org, name) in self.rooms else None
        for first in (prefer, self.house):
            if first is not None and RoomRef(first, name) in self.rooms:
                return RoomRef(first, name)
        found: list[RoomRef] = sorted(ref for ref in self.rooms if ref.name == name)
        if len(found) > 1:
            raise RoomAmbiguousError(
                f"More than one organisation has a room named {name!r}: "
                f"{', '.join(ref.org for ref in found)}. Name the organisation too."
            )
        return found[0] if found else None

    def org_create(self, name: str) -> bool:
        """Make an organisation, or find it if it is already there.

        Args:
            name: The organisation's name, which must be one a room
                could have.

        Returns:
            Whether this call made it.

        Raises:
            RoomNameError: When the name cannot be a directory name.
            RoomReservedError: When it is the name kept for files.

        Example:
            >>> registry = RoomRegistry()
            >>> registry.org_create("films"), registry.org_create("films")
            (True, False)
        """
        if name_check(name) == FILES_DIR_NAME:
            raise RoomReservedError(f"No organisation can be named {name!r}.")
        if name in self.orgs:
            return False
        if self.orgsDirectory is not None:
            (self.orgsDirectory / name / FILES_DIR_NAME).mkdir(parents=True, exist_ok=True)
        self.orgs.add(name)
        return True

    def room_create(
        self, name: str, org: str | None = None, limit: int | None = None
    ) -> tuple[MessageStore, bool]:
        """Make a room, or find it if it is already there.

        Args:
            name: The room's name.
            org: The organisation to make it in; None for the server's
                own. With None, a room of that name that any one
                organisation already has is found and not made again,
                as it was before organisations.
            limit: The most rooms the organisation may have; None for
                no limit.

        Returns:
            The room's store, and whether this call made it.

        Raises:
            RoomNameError: When the name cannot be a directory name.
            RoomReservedError: When the name is the main room's, or the
                one kept for an organisation's files.
            RoomLimitError: When the organisation has ``limit`` rooms.
            RoomAmbiguousError: When no organisation was named and more
                than one, the server's own not among them, has the room.
            RoomTakenError: When the name alone already means another
                room: a user's own room and a room of that name in the
                server's organisation cannot both exist.

        Example:
            >>> registry = RoomRegistry()
            >>> registry.room_create("sketches")[1], registry.room_create("sketches")[1]
            (True, False)
        """
        if name_check(name) == MAIN_ROOM_NAME:
            raise RoomReservedError(f"The room {MAIN_ROOM_NAME!r} always exists.")
        if name in ROOM_NAMES_RESERVED:
            raise RoomReservedError(f"No room can be named {name!r}.")
        existing: RoomRef | None = self.room_find(name, org)
        if existing is not None:
            return self.rooms[existing], False
        ref = RoomRef(org or self.house, name_check(name))
        name_check(ref.org)
        self._twin_refuse(ref)
        if limit is not None and sum(1 for each in self.rooms if each.org == ref.org) >= limit:
            raise RoomLimitError(
                f"The organisation {ref.org!r} has {limit} rooms, which is as many as it may."
            )
        directory: Path | None = self.directory
        if self.orgsDirectory is not None:
            directory = self.orgsDirectory / ref.org
        store = MessageStore(directory / name if directory is not None else None, name, org=ref.org)
        self.rooms[ref] = store
        self.orgs.add(ref.org)
        return store, True

    def _twin_refuse(self, ref: RoomRef, moving: RoomRef | None = None) -> None:
        """Refuse a room whose name alone already means another.

        Args:
            ref: The room that would be made, or moved to.
            moving: The room being moved there, which is not its own twin.

        Raises:
            RoomTakenError: When the twin exists.
        """
        twin: RoomRef | None = ref.twin
        if twin is not None and twin != moving and twin in self.rooms:
            raise RoomTakenError(
                f"The word {ref.name!r} already means the room {ref.name!r} of the organisation "
                f"{twin.org!r}; there cannot be another in {ref.org!r}."
            )

    async def room_move(self, ref: RoomRef, org: str) -> RoomRef:
        """Move a room to another organisation, with everything said in it.

        The room's folder is renamed under the room's own lock, so
        nothing is posted to it while it moves. Its files are not moved:
        they are the organisation's, not the room's.

        Args:
            ref: The room.
            org: The organisation to move it to, which must exist.

        Returns:
            The room under its new organisation; the same if it was
            there already.

        Raises:
            KeyError: When there is no such room or no such organisation.
            RoomTakenError: When that organisation has a room of the name.

        Example:
            >>> import asyncio
            >>> registry = RoomRegistry()
            >>> made = registry.room_create("dharma"), registry.org_create("films")
            >>> asyncio.run(registry.room_move(RoomRef("musings", "dharma"), "films")).address
            'films/dharma'
        """
        store: MessageStore = self.rooms[ref]
        if org not in self.orgs:
            raise KeyError(org)
        moved = RoomRef(org, ref.name)
        if moved == ref:
            return ref
        if moved in self.rooms:
            raise RoomTakenError(f"The organisation {org!r} already has a room named {ref.name!r}.")
        self._twin_refuse(moved, moving=ref)
        async with store.lock:
            if store.directory is not None and self.orgsDirectory is not None:
                target: Path = self.orgsDirectory / org / ref.name
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(store.directory, target)
                store.directory = target
            store.org_set(org)
            del self.rooms[ref]
            self.rooms[moved] = store
        return moved

    def refs_list(self, org: str | None = None) -> list[RoomRef]:
        """List the rooms.

        Args:
            org: The one organisation to list; None for all.

        Returns:
            The rooms, the server's own organisation's first, then by
            organisation and name. The main room is not among them.

        Example:
            >>> RoomRegistry().refs_list()
            []
        """
        return sorted(
            (ref for ref in self.rooms if org in (None, ref.org)),
            key=lambda ref: (ref.org != self.house, ref),
        )

    def names_list(self) -> list[str]:
        """List the rooms' names.

        Returns:
            The names, sorted. The main room is not among them.

        Example:
            >>> RoomRegistry().names_list()
            []
        """
        return sorted(ref.name for ref in self.rooms)


ROOM_REGISTRY = RoomRegistry()


def room_registry_get() -> RoomRegistry:
    """Return the process-wide room registry (FastAPI dependency).

    It starts in memory. The server gives it a directory at start-up
    with ``orgs_open``.

    Returns:
        The shared registry.
    """
    return ROOM_REGISTRY
