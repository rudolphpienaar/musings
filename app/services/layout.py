"""Where things are kept on disk: organisations, their rooms and their files.

The base directory began flat. The rooms were under ``rooms``, a user's
files under ``users/NAME``, everyone else's files loose beside them, and
the server's own records in among the lot, so the disk did not say whose
anything was. This module is the one place that knows the layout that
replaced it::

    orgs/musings/files/...     the shared files
    orgs/musings/main/         a room: its log, archives, saved copies, topic
    orgs/reza/files/...        the files of the user reza
    orgs/reza/reza/            the room of the user reza
    pairing-grants.json ...    the server's own records, where they were

An organisation is a folder under ``orgs``. It holds one folder for each
of its rooms and one, ``files``, for the files its rooms share. The
organisation ``musings`` is the server's own and always exists; a user
has an organisation of the user's name.

The addresses clients use did not change with it. A path such as
``preview/reel.mp4``, ``users/reza/notes.txt`` or
``rooms/main/current.jsonl`` is still what a client sends and is given
back, and ``Layout`` says where on disk each one lies. Two of those
names, ``users`` and ``rooms``, are no longer folders on disk at all,
only names a listing shows.

Key components:
    - Layout: where an organisation, a room and a client's path lie.
    - Place: a folder on disk and a path under it.
    - layout_migrate: move a flat base directory into the layout, once.
    - moves_plan: what that migration would move, without moving it.
    - LayoutError: a base directory the migration will not touch.

Typical usage:
    report = layout_migrate(baseDir)
    layout = Layout(baseDir)
    log = layout.roomDir_get(HOUSE_ORG_NAME, "main") / "current.jsonl"

Dependencies:
    Standard library only. The migration renames within one filesystem
    and copies nothing, so the base directory must not span two.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from app.core.config import CONNECTOR_KEY_DIR_NAME, ROOMS_DIR_NAME, USERS_DIR_NAME

ORGS_DIR_NAME: str = "orgs"
HOUSE_ORG_NAME: str = "musings"
FILES_DIR_NAME: str = "files"
LAYOUT_FILE_NAME: str = "layout.json"
# The plan of a migration, written before anything moves and renamed to the
# layout file when all has moved. One found at start-up is a migration that
# was cut short.
JOURNAL_FILE_NAME: str = "layout-journal.json"
LAYOUT_VERSION: int = 2
# Who saved each file is kept beside the files, one JSON object to a line.
# The name begins with a dot, so no paired agent can read or write it.
LEDGER_FILE_NAME: str = ".musings-saved.jsonl"
# These are spelt here and not imported: the modules that own them use the
# file store, which uses this module. A test holds the two spellings equal.
GRANTS_STATE_NAME: str = "pairing-grants.json"
CLIENTS_STATE_NAME: str = "oauth-clients.json"
EOT_STATE_NAME: str = "EOT"
STATE_NAMES: tuple[str, ...] = (
    GRANTS_STATE_NAME,
    CLIENTS_STATE_NAME,
    CONNECTOR_KEY_DIR_NAME,
    EOT_STATE_NAME,
    LAYOUT_FILE_NAME,
    JOURNAL_FILE_NAME,
)

LayoutOutcome = Literal["current", "fresh", "migrated"]


class LayoutError(RuntimeError):
    """A base directory the migration will not touch, with the reason.

    Example:
        >>> str(LayoutError("half moved"))
        'half moved'
    """


class PlaceError(ValueError):
    """A client's path that names no place in the layout.

    Example:
        >>> str(PlaceError("no such room"))
        'no such room'
    """


@dataclass(frozen=True)
class Place:
    """A folder on disk and a path under it.

    Attributes:
        root: The folder, absolute. A path placed here may not leave it.
        rest: The path under the folder, part by part; empty for the
            folder itself.
        isFolder: Whether ``root`` is a folder by its nature, as an
            organisation's files or a room is. One of the server's own
            records may be a single file, and then it is not.

    Example:
        >>> Place(Path("/srv/orgs/musings/files"), ("a", "b.txt")).path
        PosixPath('/srv/orgs/musings/files/a/b.txt')
    """

    root: Path
    rest: tuple[str, ...]
    isFolder: bool = True

    @property
    def path(self) -> Path:
        """The place as one absolute path."""
        return self.root.joinpath(*self.rest)


@dataclass(frozen=True)
class Move:
    """One rename of a migration.

    Attributes:
        source: What is moved, relative to the base directory.
        target: Where it goes, relative to the base directory.

    Example:
        >>> Move("rooms/main", "orgs/musings/main").target
        'orgs/musings/main'
    """

    source: str
    target: str


@dataclass(frozen=True)
class LayoutReport:
    """What ``layout_migrate`` found and did.

    Attributes:
        outcome: ``current`` when the layout was already in place,
            ``fresh`` when there was nothing to move, ``migrated`` when a
            flat base directory was moved into it.
        moves: The renames made, in order; empty unless ``migrated``.

    Example:
        >>> LayoutReport("fresh", []).outcome
        'fresh'
    """

    outcome: LayoutOutcome
    moves: list[Move]


def name_checkIsState(name: str) -> bool:
    """Decide whether a name at the top of the base directory is the server's own.

    Args:
        name: The name of a file or folder directly under the base.

    Returns:
        True for one of the server's records, and for a name that is one
        of them with a suffix after a dot, as a scratch copy has.

    Example:
        >>> name_checkIsState("pairing-grants.json.tmp"), name_checkIsState("preview")
        (True, False)
    """
    return any(name == state or name.startswith(state + ".") for state in STATE_NAMES)


class Layout:
    """Where an organisation, a room and a client's path lie on disk.

    Attributes:
        baseDir: The base directory, resolved.

    Example:
        >>> layout = Layout(Path("/srv"))
        >>> layout.roomDir_get("musings", "main")
        PosixPath('/srv/orgs/musings/main')
        >>> layout.place_find(("users", "reza", "notes.txt")).path
        PosixPath('/srv/orgs/reza/files/notes.txt')
    """

    def __init__(self, baseDir: Path) -> None:
        """Initialize the layout over a base directory.

        Args:
            baseDir: The base directory. It need not exist yet.
        """
        self.baseDir: Path = baseDir.resolve()

    @property
    def orgsDir(self) -> Path:
        """The folder that holds one folder for each organisation."""
        return self.baseDir / ORGS_DIR_NAME

    def filesDir_get(self, org: str) -> Path:
        """Say where an organisation's files are.

        Args:
            org: The organisation's name.

        Returns:
            The folder, which may not exist yet.

        Example:
            >>> Layout(Path("/srv")).filesDir_get("reza")
            PosixPath('/srv/orgs/reza/files')
        """
        return self.orgsDir / org / FILES_DIR_NAME

    def roomDir_get(self, org: str, room: str) -> Path:
        """Say where a room of an organisation is.

        Args:
            org: The organisation's name.
            room: The room's name.

        Returns:
            The folder, which may not exist yet.

        Example:
            >>> Layout(Path("/srv")).roomDir_get("reza", "reza")
            PosixPath('/srv/orgs/reza/reza')
        """
        return self.orgsDir / org / room

    def orgs_list(self) -> list[str]:
        """List the organisations that are on disk.

        Returns:
            Their names, the server's own first and the rest sorted.
            Empty when the layout has not been made.

        Example:
            >>> Layout(Path("/nonexistent")).orgs_list()
            []
        """
        try:
            found: list[str] = sorted(each.name for each in self.orgsDir.iterdir() if each.is_dir())
        except OSError:
            return []
        return sorted(found, key=lambda name: name != HOUSE_ORG_NAME)

    def users_list(self) -> list[str]:
        """List the users: the organisations, other than the server's own, that hold files.

        Returns:
            Their names, sorted.

        Example:
            >>> Layout(Path("/nonexistent")).users_list()
            []
        """
        return [
            org
            for org in self.orgs_list()
            if org != HOUSE_ORG_NAME and self.filesDir_get(org).is_dir()
        ]

    def rooms_list(self) -> list[Path]:
        """List every room's folder, in every organisation.

        Returns:
            The folders, the server's own organisation's first. A room
            is any folder of an organisation other than its files.

        Example:
            >>> Layout(Path("/nonexistent")).rooms_list()
            []
        """
        rooms: list[Path] = []
        for org in self.orgs_list():
            rooms.extend(
                each
                for each in sorted((self.orgsDir / org).iterdir())
                if each.is_dir() and each.name != FILES_DIR_NAME
            )
        return rooms

    def roomDir_find(self, room: str) -> Path | None:
        """Find the folder of a room by its name alone.

        Args:
            room: The room's name.

        Returns:
            The folder, or None when no organisation has such a room.
            The server's own organisation is looked in first.

        Example:
            >>> Layout(Path("/nonexistent")).roomDir_find("main") is None
            True
        """
        return next((each for each in self.rooms_list() if each.name == room), None)

    def place_find(self, parts: tuple[str, ...]) -> Place | None:
        """Say where on disk a client's path lies.

        Args:
            parts: The path as a client spells it, part by part, with no
                ``..`` among them. Empty is the top of the shared files.

        Returns:
            The place; or None for ``users`` and ``rooms`` on their own,
            which a listing shows and which are no folder on disk.

        Raises:
            PlaceError: For a path under ``rooms`` whose room has the
                name kept for an organisation's files.

        Example:
            >>> layout = Layout(Path("/srv"))
            >>> layout.place_find(("preview", "reel.mp4")).path
            PosixPath('/srv/orgs/musings/files/preview/reel.mp4')
            >>> layout.place_find(("pairing-grants.json",)).path
            PosixPath('/srv/pairing-grants.json')
            >>> layout.place_find(("users",)) is None
            True
        """
        if not parts:
            return Place(self.filesDir_get(HOUSE_ORG_NAME), ())
        head: str = parts[0]
        if head in (USERS_DIR_NAME, ROOMS_DIR_NAME) and len(parts) == 1:
            return None
        if head == USERS_DIR_NAME:
            return Place(self.filesDir_get(parts[1]), parts[2:])
        if head == ROOMS_DIR_NAME:
            if parts[1] == FILES_DIR_NAME:
                raise PlaceError(f"No room can be named {FILES_DIR_NAME!r}.")
            found: Path | None = self.roomDir_find(parts[1])
            return Place(found or self.roomDir_get(HOUSE_ORG_NAME, parts[1]), parts[2:])
        if name_checkIsState(head):
            return Place(self.baseDir / head, parts[1:], isFolder=False)
        return Place(self.filesDir_get(HOUSE_ORG_NAME), parts)

    def name_derive(self, target: Path) -> str:
        """Give the path a client would spell for a place on disk.

        Args:
            target: An absolute path under the base directory, as
                ``place_find`` gives it.

        Returns:
            The client's path: empty for the top of the shared files.

        Raises:
            ValueError: When the target is outside the base directory, or
                is an organisation's own folder, which no client's path
                names.

        Example:
            >>> layout = Layout(Path("/srv"))
            >>> layout.name_derive(Path("/srv/orgs/reza/files/art/one.txt"))
            'users/reza/art/one.txt'
            >>> layout.name_derive(Path("/srv/orgs/musings/files"))
            ''
            >>> layout.name_derive(Path("/srv/orgs/musings/dharma/topic.txt"))
            'rooms/dharma/topic.txt'
        """
        parts: tuple[str, ...] = target.relative_to(self.baseDir).parts
        if not parts or parts[0] != ORGS_DIR_NAME:
            return "/".join(parts)
        if len(parts) < 3:
            raise ValueError(f"No client's path names {target}.")
        org, folder, rest = parts[1], parts[2], parts[3:]
        if folder != FILES_DIR_NAME:
            return "/".join((ROOMS_DIR_NAME, folder, *rest))
        if org == HOUSE_ORG_NAME:
            return "/".join(rest)
        return "/".join((USERS_DIR_NAME, org, *rest))


def moves_plan(baseDir: Path) -> list[Move]:
    """Work out what moving a flat base directory into the layout would rename.

    Nothing is moved. Every fault that would stop the migration part way
    is looked for here, so that it either moves everything or nothing.

    Args:
        baseDir: The base directory, in the flat layout.

    Returns:
        The renames, in the order they are to be made: the rooms, the
        users' files, then everything else that is not the server's own.

    Raises:
        LayoutError: When something under ``rooms`` or ``users`` is not
            a folder, or has a name the layout keeps for itself, or a
            place a rename would fill is already taken.

    Example:
        >>> import tempfile
        >>> base = Path(tempfile.mkdtemp())
        >>> (base / "rooms" / "main").mkdir(parents=True)
        >>> (base / "notes.txt").write_text("x")
        1
        >>> [(m.source, m.target) for m in moves_plan(base)]
        [('rooms/main', 'orgs/musings/main'), ('notes.txt', 'orgs/musings/files/notes.txt')]
    """
    moves: list[Move] = []
    users: list[str] = _folders_list(baseDir / USERS_DIR_NAME)
    if HOUSE_ORG_NAME in users:
        raise LayoutError(
            f"{USERS_DIR_NAME}/{HOUSE_ORG_NAME} would become the server's own organisation; "
            "rename that user first."
        )
    for room in _folders_list(baseDir / ROOMS_DIR_NAME):
        if room == FILES_DIR_NAME:
            raise LayoutError(
                f"{ROOMS_DIR_NAME}/{FILES_DIR_NAME} has the name kept for an organisation's "
                "files; rename that room first."
            )
        org: str = room if room in users else HOUSE_ORG_NAME
        moves.append(Move(f"{ROOMS_DIR_NAME}/{room}", f"{ORGS_DIR_NAME}/{org}/{room}"))
    moves.extend(
        Move(f"{USERS_DIR_NAME}/{user}", f"{ORGS_DIR_NAME}/{user}/{FILES_DIR_NAME}") for user in users
    )
    kept: tuple[str, ...] = (ORGS_DIR_NAME, ROOMS_DIR_NAME, USERS_DIR_NAME)
    moves.extend(
        Move(each.name, f"{ORGS_DIR_NAME}/{HOUSE_ORG_NAME}/{FILES_DIR_NAME}/{each.name}")
        for each in sorted(baseDir.iterdir())
        if each.name not in kept and not name_checkIsState(each.name)
    )
    taken: list[str] = [move.target for move in moves if (baseDir / move.target).exists()]
    if taken:
        raise LayoutError(f"Already there, and in the way: {', '.join(taken)}.")
    return moves


def _folders_list(directory: Path) -> list[str]:
    """List the folders directly under one of the flat layout's two folders.

    Args:
        directory: ``rooms`` or ``users`` under the base directory.

    Returns:
        The names, sorted; empty when the directory is not there.

    Raises:
        LayoutError: When something there is not a folder. The layout has
            no place for it, and it is not for the migration to guess.
    """
    if not directory.is_dir():
        return []
    strays: list[str] = sorted(each.name for each in directory.iterdir() if not each.is_dir())
    if strays:
        raise LayoutError(
            f"Not folders, so not moved, under {directory.name}: {', '.join(strays)}. "
            "Move them elsewhere and start again."
        )
    return sorted(each.name for each in directory.iterdir())


def _ledger_split(layout: Layout) -> None:
    """Give each user's files the ledger lines that are about them.

    The flat layout kept one ledger for every file, with a user's files
    named ``users/NAME/...`` in it. Each organisation now keeps its own,
    with paths relative to its files.

    Args:
        layout: The layout, its folders already in place and the old
            ledger moved with the shared files.
    """
    house: Path = layout.filesDir_get(HOUSE_ORG_NAME) / LEDGER_FILE_NAME
    try:
        lines: list[str] = house.read_text("utf-8").splitlines()
    except OSError:
        return
    kept: list[str] = []
    moved: dict[str, list[str]] = {}
    for line in lines:
        try:
            item = json.loads(line)
            parts: tuple[str, ...] = tuple(str(item["path"]).split("/"))
        except (ValueError, KeyError, TypeError):
            kept.append(line)
            continue
        if len(parts) < 3 or parts[0] != USERS_DIR_NAME or parts[1] not in layout.users_list():
            kept.append(line)
            continue
        item["path"] = "/".join(parts[2:])
        moved.setdefault(parts[1], []).append(json.dumps(item))
    for user, userLines in moved.items():
        with (layout.filesDir_get(user) / LEDGER_FILE_NAME).open("a", encoding="utf-8") as ledger:
            ledger.write("".join(line + "\n" for line in userLines))
    _text_replace(house, "".join(line + "\n" for line in kept))


def _text_replace(path: Path, text: str) -> None:
    """Write a file whole, so that a reader sees the old one or the new.

    Args:
        path: The file to write.
        text: What it is to hold.
    """
    scratch: Path = path.with_name(path.name + ".tmp")
    scratch.write_text(text, encoding="utf-8")
    os.replace(scratch, path)


def layout_migrate(baseDir: Path) -> LayoutReport:
    """Put a base directory into the layout, moving a flat one into it once.

    Called at start-up, before anything under the base is opened. A base
    directory already in the layout is left as it is. A flat one has its
    rooms, its users' files and its loose files renamed into place, its
    ledger divided among the organisations, and the layout file written
    last. The plan is written down before the first rename, as
    ``layout-journal.json``, and becomes the layout file when all is
    done; so a migration cut short leaves the journal behind, and the
    next start refuses to guess what state the files are in.

    Args:
        baseDir: The base directory. Created if missing.

    Returns:
        What was found and what was moved.

    Raises:
        LayoutError: When a migration was cut short, when the base is
            part flat and part not, when the layout file is of a version
            this server does not know, or for a fault ``moves_plan``
            finds. Nothing has been moved when it is raised.

    Example:
        >>> import tempfile
        >>> base = Path(tempfile.mkdtemp())
        >>> layout_migrate(base).outcome, layout_migrate(base).outcome
        ('fresh', 'current')
    """
    baseDir.mkdir(parents=True, exist_ok=True)
    layout = Layout(baseDir)
    base: Path = layout.baseDir
    marker: Path = base / LAYOUT_FILE_NAME
    journal: Path = base / JOURNAL_FILE_NAME
    if journal.exists():
        raise LayoutError(
            f"{journal} is there: a move into the new layout was cut short. Restore the copy "
            "of the base directory made before it, or finish the renames it lists by hand "
            "and rename it to " + LAYOUT_FILE_NAME + "."
        )
    if marker.exists():
        try:
            version: object = json.loads(marker.read_text("utf-8")).get("layout")
        except (OSError, ValueError, AttributeError) as error:
            raise LayoutError(f"{marker} cannot be read: {error}.") from error
        if version != LAYOUT_VERSION:
            raise LayoutError(f"{marker} names layout {version!r}; this server keeps {LAYOUT_VERSION}.")
        return LayoutReport("current", [])
    isFlat: bool = (base / ROOMS_DIR_NAME).exists() or (base / USERS_DIR_NAME).exists()
    if layout.orgsDir.exists():
        if isFlat:
            raise LayoutError(
                f"{base} holds both {ORGS_DIR_NAME} and the flat layout's folders, and no "
                f"{LAYOUT_FILE_NAME}. It is not for the server to guess which is current."
            )
        moves: list[Move] = []
    else:
        moves = moves_plan(base)
    stamp: str = datetime.now(timezone.utc).isoformat()
    record: dict[str, object] = {
        "layout": LAYOUT_VERSION,
        "at": stamp,
        "moves": [{"source": move.source, "target": move.target} for move in moves],
    }
    layout.filesDir_get(HOUSE_ORG_NAME).mkdir(parents=True, exist_ok=True)
    _text_replace(journal, json.dumps(record, indent=2) + "\n")
    for move in moves:
        target: Path = base / move.target
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(base / move.source, target)
    _ledger_split(layout)
    for emptied in (ROOMS_DIR_NAME, USERS_DIR_NAME):
        if (base / emptied).is_dir():
            (base / emptied).rmdir()
    os.replace(journal, marker)
    return LayoutReport("migrated" if moves else "fresh", moves)
