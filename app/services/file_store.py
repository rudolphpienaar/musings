"""File store: safe reads and writes under a configured base directory.

The store is the security boundary for ``POST /save`` and for the raw
``/files`` routes: every path is resolved against the base directory
and rejected when it would escape it, whether through ``..``
components, absolute paths, separators in the file name, or a symbolic
link that points outside. Parent directories are created on demand,
and every successful write is recorded for the run.

A path is what a client spells: ``preview/reel.mp4`` among the shared
files, ``users/reza/notes.txt`` among a user's. Where each lies on disk
is the layout's to say (``app.services.layout``), and the store asks it,
so that a client's paths stay as they were while the disk is laid out
by organisation. A path is held to the folder the layout places it in,
which is narrower than the base directory.

Key components:
    - path_resolve: Confines a dir/file pair to a directory.
    - relativePath_resolve: Confines one slash-separated path, following
      symbolic links before the check.
    - FileStore: Text saves, raw binary writes, lookups, and listings.
    - Entry: a file or folder found for a client's path.

Raw writes land in a temporary sibling file and are renamed into place,
so a reader never observes a half-written file under its final name.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from app.core.config import ROOMS_DIR_NAME, USERS_DIR_NAME
from app.models.file import (
    DirectoryEntry,
    DirectoryListing,
    FileSaveResponse,
    FileStoredResponse,
)
from app.services.layout import (
    FILES_DIR_NAME,
    HOUSE_ORG_NAME,
    LEDGER_FILE_NAME,
    ORGS_DIR_NAME,
    Layout,
    Place,
    PlaceError,
    name_checkIsState,
)

__all__ = ["LEDGER_FILE_NAME"]


class PathTraversalError(ValueError):
    """Raised when a requested path would escape the base directory."""


class FileTargetError(ValueError):
    """Raised when a write target cannot be a file, such as a directory."""


class FileOccupiedError(ValueError):
    """Raised when a write that must not replace finds a file already there."""


@dataclass(frozen=True)
class Entry:
    """A file or folder found for a client's path.

    Attributes:
        name: The path as a client spells it, tidied; empty for the top
            of the shared files.
        path: Where it is on disk; None for ``users`` and ``rooms``,
            which a listing shows and which are no folder on disk.
        isDirectory: Whether it is a folder.

    Example:
        >>> Entry("users", None, True).isDirectory
        True
    """

    name: str
    path: Path | None
    isDirectory: bool


@dataclass(frozen=True)
class Saver:
    """Who is saving a file.

    Attributes:
        agent: The name to record.
        isVerified: True when the name comes from a grant the server
            issued; False when a holder of the shared service token
            gave it for itself.

    Example:
        >>> Saver("gemini", True).agent
        'gemini'
    """

    agent: str
    isVerified: bool


@dataclass(frozen=True)
class SaveRecord:
    """What the ledger holds for one file.

    Attributes:
        agent: Who saved it.
        isVerified: Whether the server knew that, or was told it.
        modifiedNs: The file's modification time just after the save,
            in nanoseconds. A file changed since by other means no
            longer matches, and its record is not shown.

    Example:
        >>> SaveRecord("dot", True, 1).isVerified
        True
    """

    agent: str
    isVerified: bool
    modifiedNs: int


def path_resolve(baseDir: Path, dirName: str, fileName: str) -> Path:
    """Resolve a dir/file pair strictly under a base directory.

    Args:
        baseDir: Root directory all writes are confined to.
        dirName: Directory under the base, possibly nested and empty.
        fileName: Plain file name with no path separators.

    Returns:
        The resolved absolute path of the target file.

    Raises:
        PathTraversalError: When the target would escape the base.
    """
    baseResolved = baseDir.resolve()
    if Path(fileName).name != fileName or fileName in ("", ".", ".."):
        raise PathTraversalError(f"Invalid file name: {fileName!r}.")
    parts: list[str] = []
    if dirName:
        dirPath = Path(dirName)
        if dirPath.is_absolute():
            raise PathTraversalError(f"Absolute directory rejected: {dirName!r}.")
        for part in dirPath.parts:
            if part == "..":
                raise PathTraversalError(f"Parent escape rejected: {dirName!r}.")
            parts.append(part)
    candidate = baseResolved.joinpath(*parts, fileName) if parts else baseResolved / fileName
    if not candidate.is_relative_to(baseResolved):
        raise PathTraversalError(f"Path escapes base directory: {dirName!r}.")
    return candidate


def relativePath_resolve(baseDir: Path, relativePath: str) -> Path:
    """Resolve one slash-separated path strictly under a base directory.

    Applies the same rules as ``path_resolve`` and then follows symbolic
    links, so a link inside the base that points outside it is rejected
    instead of being read or written through.

    Args:
        baseDir: Root directory all access is confined to.
        relativePath: Path under the base, such as ``run/out/a.png``.
            Empty, or only slashes after the first character, means the
            base directory itself.

    Returns:
        The absolute path of the target, with the base resolved. The
        target itself need not exist.

    Raises:
        PathTraversalError: When the path is absolute, contains a
            ``..`` component, or resolves outside the base.
    """
    baseResolved: Path = baseDir.resolve()
    if relativePath.startswith("/"):
        raise PathTraversalError(f"Absolute path rejected: {relativePath!r}.")
    purePath: PurePosixPath = PurePosixPath(relativePath)
    if not purePath.parts:
        return baseResolved
    if ".." in purePath.parts:
        raise PathTraversalError(f"Parent escape rejected: {relativePath!r}.")
    dirName: str = "/".join(purePath.parts[:-1])
    candidate: Path = path_resolve(baseResolved, dirName, purePath.name)
    if not candidate.resolve().is_relative_to(baseResolved):
        raise PathTraversalError(f"Path escapes base directory: {relativePath!r}.")
    return candidate


class FileStore:
    """File reader and writer confined to one base directory.

    Attributes:
        baseDir: The base directory, as it was given.
        layout: Where a client's path lies under it.
        savedPaths: The paths written during this run, in order.

    Example:
        >>> store = FileStore(Path("/srv"))
        >>> store.path_locate("users/reza/notes.txt")
        PosixPath('/srv/orgs/reza/files/notes.txt')
        >>> store.path_name(store.path_locate("preview/reel.mp4"))
        'preview/reel.mp4'
    """

    def __init__(self, baseDir: Path) -> None:
        """Initialize the store and record its base directory.

        Args:
            baseDir: Root directory for all writes.
        """
        self.baseDir = baseDir
        self.layout = Layout(baseDir)
        self.savedPaths: list[str] = []
        self._savers: dict[Path, dict[str, SaveRecord]] = {}
        self._ledgerLock = threading.Lock()

    def _place_find(self, parts: tuple[str, ...], spelt: str) -> Place:
        """Ask the layout where a client's path lies.

        Args:
            parts: The path, part by part, with no ``..`` among them.
            spelt: The path as the client gave it, for the error.

        Returns:
            The place on disk.

        Raises:
            PathTraversalError: When the layout has no place for it.
            FileTargetError: When it is ``users`` or ``rooms`` alone,
                which is a folder in name only.
        """
        try:
            place: Place | None = self.layout.place_find(parts)
        except PlaceError as error:
            raise PathTraversalError(str(error)) from error
        if place is None:
            raise FileTargetError(f"Target is a directory: {spelt!r}.")
        return place

    def _path_place(self, relativePath: str) -> Place:
        """Place a client's path, and hold it to the folder it is placed in.

        Args:
            relativePath: The path as a client spells it.

        Returns:
            The place on disk.

        Raises:
            PathTraversalError: When the path is absolute, has a ``..``
                in it, or resolves outside its folder.
            FileTargetError: When it is ``users`` or ``rooms`` alone.
        """
        if relativePath.startswith("/"):
            raise PathTraversalError(f"Absolute path rejected: {relativePath!r}.")
        parts: tuple[str, ...] = PurePosixPath(relativePath).parts
        if ".." in parts:
            raise PathTraversalError(f"Parent escape rejected: {relativePath!r}.")
        place: Place = self._place_find(parts, relativePath)
        if not place.path.resolve().is_relative_to(place.root.resolve()):
            raise PathTraversalError(f"Path escapes base directory: {relativePath!r}.")
        return place

    def path_locate(self, relativePath: str) -> Path:
        """Say where on disk a client's path lies, and hold it to its folder.

        The path is held to the folder the layout places it in: the
        shared files, one user's files, one room, or one of the server's
        own records. Symbolic links are followed before the check, so a
        link inside the folder that points out of it is refused.

        Args:
            relativePath: The path as a client spells it. Empty is the
                top of the shared files.

        Returns:
            The absolute path, which need not exist.

        Raises:
            PathTraversalError: When the path is absolute, has a ``..``
                in it, or resolves outside its folder.
            FileTargetError: When it is ``users`` or ``rooms`` alone.

        Example:
            >>> FileStore(Path("/srv")).path_locate("run/out/a.png")
            PosixPath('/srv/orgs/musings/files/run/out/a.png')
        """
        return self._path_place(relativePath).path

    def pair_locate(self, dirName: str, fileName: str) -> Path:
        """Say where on disk a directory and file name, given apart, lie.

        Args:
            dirName: Directory as a client spells it, possibly nested
                and empty.
            fileName: Plain file name with no path separators.

        Returns:
            The absolute path of the file, which need not exist.

        Raises:
            PathTraversalError: When the file name is not a plain name,
                or the directory is absolute or has a ``..`` in it.
            FileTargetError: When the pair names a folder of the layout
                and no file in it.

        Example:
            >>> FileStore(Path("/srv")).pair_locate("a/b", "c.txt")
            PosixPath('/srv/orgs/musings/files/a/b/c.txt')
        """
        if Path(fileName).name != fileName or fileName in ("", ".", ".."):
            raise PathTraversalError(f"Invalid file name: {fileName!r}.")
        if Path(dirName).is_absolute():
            raise PathTraversalError(f"Absolute directory rejected: {dirName!r}.")
        dirParts: tuple[str, ...] = Path(dirName).parts if dirName else ()
        if ".." in dirParts:
            raise PathTraversalError(f"Parent escape rejected: {dirName!r}.")
        place: Place = self._place_find((*dirParts, fileName), f"{dirName}/{fileName}")
        if place.isFolder and not place.rest:
            raise FileTargetError(f"Target is a directory: {dirName}/{fileName!r}.")
        return place.path

    def path_name(self, target: Path) -> str:
        """Give the path a client would spell for a place on disk.

        Args:
            target: An absolute path, as ``path_locate`` gives it.

        Returns:
            The client's path; empty for the top of the shared files.

        Example:
            >>> FileStore(Path("/srv")).path_name(Path("/srv/orgs/reza/files/a.txt"))
            'users/reza/a.txt'
        """
        return self.layout.name_derive(target)

    def _ledger_find(self, target: Path) -> tuple[Path, str]:
        """Say which ledger a file is recorded in, and under what name.

        Each organisation keeps the ledger of its own files, beside
        them, with paths relative to them. Anything else the holder of
        the service token writes is recorded with the shared files.

        Args:
            target: An absolute path, as ``path_locate`` gives it.

        Returns:
            The ledger's path and the name the file has in it.
        """
        parts: tuple[str, ...] = target.relative_to(self.layout.baseDir).parts
        if len(parts) > 3 and parts[0] == ORGS_DIR_NAME and parts[2] == FILES_DIR_NAME:
            return self.layout.filesDir_get(parts[1]) / LEDGER_FILE_NAME, "/".join(parts[3:])
        house: Path = self.layout.filesDir_get(HOUSE_ORG_NAME)
        return house / LEDGER_FILE_NAME, self.path_name(target)

    def _savers_load(self, ledger: Path) -> dict[str, SaveRecord]:
        """Read a ledger once, the later line for a path replacing the earlier.

        Args:
            ledger: The ledger's path.

        Returns:
            The record for each path that has one. A line that cannot be
            read is passed over: the ledger is a convenience, and a
            damaged one must not stop the files being served.
        """
        if ledger in self._savers:
            return self._savers[ledger]
        savers: dict[str, SaveRecord] = {}
        try:
            lines: list[str] = ledger.read_text("utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                item = json.loads(line)
                savers[str(item["path"])] = SaveRecord(
                    str(item["agent"]), bool(item["verified"]), int(item["modifiedNs"])
                )
            except (ValueError, KeyError, TypeError):
                continue
        self._savers[ledger] = savers
        return savers

    def _save_record(self, target: Path, saver: Saver | None) -> None:
        """Note who saved a file, or forget who did when nobody says.

        Args:
            target: The file just written.
            saver: Who wrote it; None when the writer gave no name, in
                which case an earlier record no longer describes the file.
        """
        ledgerPath, relativePath = self._ledger_find(target)
        with self._ledgerLock:
            savers: dict[str, SaveRecord] = self._savers_load(ledgerPath)
            if saver is None:
                savers.pop(relativePath, None)
                return
            record = SaveRecord(saver.agent, saver.isVerified, target.stat().st_mtime_ns)
            savers[relativePath] = record
            line: str = json.dumps(
                {
                    "path": relativePath,
                    "agent": record.agent,
                    "verified": record.isVerified,
                    "modifiedNs": record.modifiedNs,
                }
            )
            try:
                ledgerPath.parent.mkdir(parents=True, exist_ok=True)
                with ledgerPath.open("a", encoding="utf-8") as ledger:
                    ledger.write(line + "\n")
            except OSError:
                # The file is saved; only the note of who saved it is lost on a restart.
                return

    def saver_find(self, target: Path) -> SaveRecord | None:
        """Say who saved a file, if the ledger knows and the file is unchanged since.

        Args:
            target: An absolute path under the base.

        Returns:
            The record, or None when there is none or the file has been
            changed since by something that left no record.
        """
        ledgerPath, relativePath = self._ledger_find(target)
        with self._ledgerLock:
            record: SaveRecord | None = self._savers_load(ledgerPath).get(relativePath)
        if record is None:
            return None
        try:
            return record if target.stat().st_mtime_ns == record.modifiedNs else None
        except OSError:
            return None

    def file_save(
        self,
        dirName: str,
        fileName: str,
        content: str,
        saver: Saver | None = None,
        isCreateOnly: bool = False,
    ) -> FileSaveResponse:
        """Write content to a file under the base directory.

        Args:
            dirName: Directory under the base, possibly nested.
            fileName: Plain file name.
            content: Text content to write.
            saver: Who is saving, to be shown in listings.
            isCreateOnly: Refuse if a file is already there.

        Returns:
            The save outcome, with the path relative to the base.

        Raises:
            PathTraversalError: When the target escapes the base.
            FileTargetError: When the target is a folder of the layout.
            FileOccupiedError: When ``isCreateOnly`` and the file exists.
        """
        target = self.pair_locate(dirName, fileName)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        try:
            with target.open("xb" if isCreateOnly else "wb") as handle:
                handle.write(data)
        except FileExistsError as error:
            raise FileOccupiedError(f"A file is already at {fileName!r}.") from error
        relativePath = self.path_name(target)
        self.savedPaths.append(relativePath)
        self._save_record(target, saver)
        return FileSaveResponse(path=relativePath, bytesWritten=len(data))

    async def file_write(
        self,
        relativePath: str,
        chunks: AsyncIterator[bytes],
        saver: Saver | None = None,
        isCreateOnly: bool = False,
    ) -> FileStoredResponse:
        """Write a stream of raw bytes to a file under the base directory.

        The bytes go to a temporary sibling file that is renamed over
        the target once the stream ends, so the target is replaced
        atomically and an interrupted upload leaves no partial file.

        Args:
            relativePath: Target path relative to the base, possibly
                nested. Parent directories are created on demand.
            chunks: Body chunks in order, as yielded by the request.
            saver: Who is saving, to be shown in listings.
            isCreateOnly: Refuse if a file is already there. The check
                is made again, atomically, when the bytes are in.

        Returns:
            The stored-file outcome, with size and SHA-256 digest.

        Raises:
            PathTraversalError: When the target escapes the base.
            FileTargetError: When the target is the base itself or an
                existing directory, or a parent component is a file.
            FileOccupiedError: When ``isCreateOnly`` and the file exists.
        """
        place: Place = self._path_place(relativePath)
        target: Path = place.path
        if (place.isFolder and not place.rest) or target.is_dir():
            raise FileTargetError(f"Target is a directory: {relativePath!r}.")
        if isCreateOnly and target.exists():
            raise FileOccupiedError(f"A file is already at {relativePath!r}.")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError) as error:
            raise FileTargetError(f"A parent of {relativePath!r} is a file.") from error
        partialPath: Path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        digest = hashlib.sha256()
        bytesWritten: int = 0
        try:
            with partialPath.open("wb") as handle:
                async for chunk in chunks:
                    handle.write(chunk)
                    digest.update(chunk)
                    bytesWritten += len(chunk)
            if isCreateOnly:
                # A hard link fails if the name is taken, where a rename would replace it.
                try:
                    os.link(partialPath, target)
                except FileExistsError as error:
                    raise FileOccupiedError(f"A file is already at {relativePath!r}.") from error
            else:
                os.replace(partialPath, target)
        finally:
            partialPath.unlink(missing_ok=True)
        storedPath: str = self.path_name(target)
        self.savedPaths.append(storedPath)
        self._save_record(target, saver)
        return FileStoredResponse(
            path=storedPath, bytesWritten=bytesWritten, sha256=digest.hexdigest()
        )

    def roomFolder_find(self, room: str) -> str:
        """Say which folder the files of a room are saved under.

        A user's room has the folder a client spells ``users/NAME``,
        made when the user was; its being there is what makes the room a
        user's. On disk it is the files of the organisation of that
        name. Any other room saves into the shared tree.

        Args:
            room: The room's name, already known to be a room's.

        Returns:
            The folder as a client spells it, or empty for the shared
            tree.

        Example:
            >>> FileStore(Path("/nonexistent")).roomFolder_find("main")
            ''
        """
        if not room or room == HOUSE_ORG_NAME or "/" in room:
            return ""
        return f"{USERS_DIR_NAME}/{room}" if self.layout.filesDir_get(room).is_dir() else ""

    def orgFolder_find(self, org: str) -> str:
        """Say where the files of an organisation's rooms are saved, as the file routes spell it.

        Args:
            org: The organisation.

        Returns:
            ``users/ORG`` for an organisation that has a folder of files
            of its own; empty, the shared tree, for the server's own
            organisation and for one with no such folder.

        Example:
            >>> from pathlib import Path
            >>> FileStore(Path("/nonexistent")).orgFolder_find("musings")
            ''
        """
        return self.roomFolder_find(org)

    def roomHome_find(self, org: str, room: str) -> str:
        """Say where files saved through a room go, as the file routes spell it.

        Args:
            org: The organisation the room is in.
            room: The room's name.

        Returns:
            The folder of the room's organisation. For a room of the
            server's own organisation that is the shared tree, empty,
            with one exception kept from before organisations: a room
            there that is named as a user saves to that user's files.

        Example:
            >>> from pathlib import Path
            >>> FileStore(Path("/nonexistent")).roomHome_find("musings", "main")
            ''
        """
        return self.roomFolder_find(room) if org == HOUSE_ORG_NAME else self.orgFolder_find(org)

    def userFolder_make(self, name: str) -> None:
        """Make the folder of a user's files, which is what makes a name a user's.

        Args:
            name: The user's name, already checked to be one.

        Example:
            >>> import tempfile
            >>> store = FileStore(Path(tempfile.mkdtemp()))
            >>> store.userFolder_make("reza")
            >>> store.roomFolder_find("reza")
            'users/reza'
        """
        self.layout.filesDir_get(name).mkdir(parents=True, exist_ok=True)

    def entry_find(self, relativePath: str) -> Entry:
        """Find an existing file or folder for a client's path.

        Args:
            relativePath: The path as a client spells it; empty means
                the top of the shared files.

        Returns:
            The entry. ``users`` and ``rooms`` are found as folders with
            no place on disk, and the top of the shared files is found
            whether or not anything has been saved there yet.

        Raises:
            PathTraversalError: When the path escapes its folder.
            FileNotFoundError: When nothing exists at the path.

        Example:
            >>> FileStore(Path("/nonexistent")).entry_find("users").path is None
            True
        """
        if PurePosixPath(relativePath).parts in ((USERS_DIR_NAME,), (ROOMS_DIR_NAME,)):
            return Entry(PurePosixPath(relativePath).parts[0], None, True)
        target: Path = self.path_locate(relativePath)
        if target == self.layout.filesDir_get(HOUSE_ORG_NAME):
            # The top of the shared files is there to be listed before anything has been saved in it.
            return Entry("", target, True)
        if not target.exists():
            raise FileNotFoundError(f"No such file or directory: {relativePath!r}.")
        return Entry(self.path_name(target), target, target.is_dir())

    def _child_describe(self, child: Path, name: str) -> DirectoryEntry:
        """Describe one file or folder as a listing shows it.

        Args:
            child: Where it is on disk.
            name: The name the listing gives it.

        Returns:
            The entry, with who saved it when the ledger knows.
        """
        isDirectory: bool = child.is_dir()
        childStat: os.stat_result = child.stat()
        modifiedAt: datetime = datetime.fromtimestamp(childStat.st_mtime, tz=timezone.utc)
        record: SaveRecord | None = None if isDirectory else self.saver_find(child)
        return DirectoryEntry(
            name=name,
            kind="dir" if isDirectory else "file",
            bytes=0 if isDirectory else childStat.st_size,
            modifiedAt=modifiedAt.isoformat(),
            savedBy=None if record is None else record.agent,
            savedByVerified=record is not None and record.isVerified,
        )

    def _children_find(self, entry: Entry) -> dict[str, Path]:
        """Find what a folder holds, by the names a listing gives.

        The top of the shared files also shows what a client's paths can
        name beside them: ``users`` when there is a user, ``rooms`` when
        there is a room, and the server's own records. ``users`` and
        ``rooms`` are shown as folders and are none on disk, so each
        stands on the folder of the organisations for its date.

        Args:
            entry: A folder, as ``entry_find`` gives it.

        Returns:
            Where each thing in it is on disk, by name.
        """
        if entry.path is None and entry.name == USERS_DIR_NAME:
            return {user: self.layout.filesDir_get(user) for user in self.layout.users_list()}
        if entry.path is None:
            return {room.name: room for room in self.layout.rooms_list()}
        if entry.name:
            return {child.name: child for child in entry.path.iterdir()}
        children: dict[str, Path] = (
            {child.name: child for child in entry.path.iterdir()} if entry.path.is_dir() else {}
        )
        if self.layout.users_list():
            children[USERS_DIR_NAME] = self.layout.orgsDir
        if self.layout.rooms_list():
            children[ROOMS_DIR_NAME] = self.layout.orgsDir
        if self.layout.baseDir.is_dir():
            children.update(
                (state.name, state)
                for state in self.layout.baseDir.iterdir()
                if name_checkIsState(state.name)
            )
        return children

    def entry_list(self, entry: Entry) -> DirectoryListing:
        """List one folder.

        Args:
            entry: A folder, as ``entry_find`` gives it.

        Returns:
            The listing, entries sorted by name, with the folder's path
            as a client spells it.

        Example:
            >>> import tempfile
            >>> store = FileStore(Path(tempfile.mkdtemp()))
            >>> saved = store.file_save("run", "a.txt", "x")
            >>> [each.name for each in store.entry_list(store.entry_find("run")).entries]
            ['a.txt']
        """
        children: dict[str, Path] = self._children_find(entry)
        return DirectoryListing(
            path=entry.name,
            entries=[self._child_describe(children[name], name) for name in sorted(children)],
        )

    def saved_list(self) -> list[str]:
        """List paths written during this run, relative to the base.

        Returns:
            Saved paths in write order.
        """
        return list(self.savedPaths)


_FILE_STORE: FileStore | None = None


def file_store_get() -> FileStore:
    """Return the process-wide file store (FastAPI dependency).

    Returns:
        The shared file store, rooted at the configured base directory.
    """
    global _FILE_STORE
    if _FILE_STORE is None:
        from app.core.config import settings_get

        _FILE_STORE = FileStore(settings_get().musingsBaseDir)
    return _FILE_STORE
