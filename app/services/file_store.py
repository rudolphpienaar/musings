"""File store: safe reads and writes under a configured base directory.

The store is the security boundary for ``POST /save`` and for the raw
``/files`` routes: every path is resolved against the base directory
and rejected when it would escape it, whether through ``..``
components, absolute paths, separators in the file name, or a symbolic
link that points outside. Parent directories are created on demand,
and every successful write is recorded for the run.

Key components:
    - path_resolve: Confines a dir/file pair to the base directory.
    - relativePath_resolve: Confines one slash-separated path, following
      symbolic links before the check.
    - FileStore: Text saves, raw binary writes, lookups, and listings.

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

from app.core.config import USERS_DIR_NAME
from app.models.file import (
    DirectoryEntry,
    DirectoryListing,
    FileSaveResponse,
    FileStoredResponse,
)


class PathTraversalError(ValueError):
    """Raised when a requested path would escape the base directory."""


class FileTargetError(ValueError):
    """Raised when a write target cannot be a file, such as a directory."""


class FileOccupiedError(ValueError):
    """Raised when a write that must not replace finds a file already there."""


# Who saved each file is kept beside the files, one JSON object to a line.
# The name begins with a dot, so no paired agent can read or write it.
LEDGER_FILE_NAME: str = ".musings-saved.jsonl"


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
    """File reader and writer confined to one base directory."""

    def __init__(self, baseDir: Path) -> None:
        """Initialize the store and record its base directory.

        Args:
            baseDir: Root directory for all writes.
        """
        self.baseDir = baseDir
        self.savedPaths: list[str] = []
        self._savers: dict[str, SaveRecord] | None = None
        self._ledgerLock = threading.Lock()

    def _savers_load(self) -> dict[str, SaveRecord]:
        """Read the ledger once, the later line for a path replacing the earlier.

        Returns:
            The record for each path that has one. A line that cannot be
            read is passed over: the ledger is a convenience, and a
            damaged one must not stop the files being served.
        """
        if self._savers is not None:
            return self._savers
        savers: dict[str, SaveRecord] = {}
        try:
            lines: list[str] = (self.baseDir / LEDGER_FILE_NAME).read_text("utf-8").splitlines()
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
        self._savers = savers
        return savers

    def _save_record(self, target: Path, saver: Saver | None) -> None:
        """Note who saved a file, or forget who did when nobody says.

        Args:
            target: The file just written.
            saver: Who wrote it; None when the writer gave no name, in
                which case an earlier record no longer describes the file.
        """
        relativePath: str = str(target.relative_to(self.baseDir.resolve()))
        with self._ledgerLock:
            savers: dict[str, SaveRecord] = self._savers_load()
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
                with (self.baseDir / LEDGER_FILE_NAME).open("a", encoding="utf-8") as ledger:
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
        with self._ledgerLock:
            record: SaveRecord | None = self._savers_load().get(
                str(target.relative_to(self.baseDir.resolve()))
            )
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
            FileOccupiedError: When ``isCreateOnly`` and the file exists.
        """
        target = path_resolve(self.baseDir, dirName, fileName)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        try:
            with target.open("xb" if isCreateOnly else "wb") as handle:
                handle.write(data)
        except FileExistsError as error:
            raise FileOccupiedError(f"A file is already at {fileName!r}.") from error
        relativePath = str(target.relative_to(self.baseDir.resolve()))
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
        target: Path = relativePath_resolve(self.baseDir, relativePath)
        if target == self.baseDir.resolve() or target.is_dir():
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
        storedPath: str = str(target.relative_to(self.baseDir.resolve()))
        self.savedPaths.append(storedPath)
        self._save_record(target, saver)
        return FileStoredResponse(
            path=storedPath, bytesWritten=bytesWritten, sha256=digest.hexdigest()
        )

    def roomFolder_find(self, room: str) -> str:
        """Say which folder the files of a room are saved under.

        A user's room has the folder ``users/NAME``, made when the user
        was; its being there is what makes the room a user's. Any other
        room saves into the shared tree.

        Args:
            room: The room's name, already known to be a room's.

        Returns:
            The folder relative to the base directory, or empty for the
            shared tree.

        Example:
            >>> FileStore(Path("/nonexistent")).roomFolder_find("main")
            ''
        """
        folder: Path = self.baseDir / USERS_DIR_NAME / room
        return f"{USERS_DIR_NAME}/{room}" if room and folder.is_dir() else ""

    def entry_locate(self, relativePath: str) -> Path:
        """Locate an existing file or directory under the base directory.

        Args:
            relativePath: Path relative to the base; empty means the base.

        Returns:
            The absolute path of the existing entry.

        Raises:
            PathTraversalError: When the path escapes the base.
            FileNotFoundError: When nothing exists at the path.
        """
        target: Path = relativePath_resolve(self.baseDir, relativePath)
        if not target.exists():
            raise FileNotFoundError(f"No such file or directory: {relativePath!r}.")
        return target

    def directory_list(self, directory: Path) -> DirectoryListing:
        """List one directory under the base directory.

        Args:
            directory: Absolute directory path, as returned by
                ``entry_locate``.

        Returns:
            The listing, entries sorted by name, with the directory
            path relative to the base.
        """
        entries: list[DirectoryEntry] = []
        for child in sorted(directory.iterdir(), key=lambda entry: entry.name):
            isDirectory: bool = child.is_dir()
            childStat: os.stat_result = child.stat()
            modifiedAt: datetime = datetime.fromtimestamp(childStat.st_mtime, tz=timezone.utc)
            record: SaveRecord | None = None if isDirectory else self.saver_find(child)
            entries.append(
                DirectoryEntry(
                    name=child.name,
                    kind="dir" if isDirectory else "file",
                    bytes=0 if isDirectory else childStat.st_size,
                    modifiedAt=modifiedAt.isoformat(),
                    savedBy=None if record is None else record.agent,
                    savedByVerified=record is not None and record.isVerified,
                )
            )
        listedPath: str = str(directory.relative_to(self.baseDir.resolve()))
        return DirectoryListing(path="" if listedPath == "." else listedPath, entries=entries)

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
