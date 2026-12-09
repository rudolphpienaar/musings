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
import os
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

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
    candidate = (baseResolved.joinpath(*parts, fileName) if parts else baseResolved / fileName)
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

    def file_save(self, dirName: str, fileName: str, content: str) -> FileSaveResponse:
        """Write content to a file under the base directory.

        Args:
            dirName: Directory under the base, possibly nested.
            fileName: Plain file name.
            content: Text content to write.

        Returns:
            The save outcome, with the path relative to the base.

        Raises:
            PathTraversalError: When the target escapes the base.
        """
        target = path_resolve(self.baseDir, dirName, fileName)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        relativePath = str(target.relative_to(self.baseDir.resolve()))
        self.savedPaths.append(relativePath)
        return FileSaveResponse(path=relativePath, bytesWritten=len(data))

    async def file_write(
        self, relativePath: str, chunks: AsyncIterator[bytes]
    ) -> FileStoredResponse:
        """Write a stream of raw bytes to a file under the base directory.

        The bytes go to a temporary sibling file that is renamed over
        the target once the stream ends, so the target is replaced
        atomically and an interrupted upload leaves no partial file.

        Args:
            relativePath: Target path relative to the base, possibly
                nested. Parent directories are created on demand.
            chunks: Body chunks in order, as yielded by the request.

        Returns:
            The stored-file outcome, with size and SHA-256 digest.

        Raises:
            PathTraversalError: When the target escapes the base.
            FileTargetError: When the target is the base itself or an
                existing directory, or a parent component is a file.
        """
        target: Path = relativePath_resolve(self.baseDir, relativePath)
        if target == self.baseDir.resolve() or target.is_dir():
            raise FileTargetError(f"Target is a directory: {relativePath!r}.")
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
            os.replace(partialPath, target)
        finally:
            partialPath.unlink(missing_ok=True)
        storedPath: str = str(target.relative_to(self.baseDir.resolve()))
        self.savedPaths.append(storedPath)
        return FileStoredResponse(
            path=storedPath, bytesWritten=bytesWritten, sha256=digest.hexdigest()
        )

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
            entries.append(
                DirectoryEntry(
                    name=child.name,
                    kind="dir" if isDirectory else "file",
                    bytes=0 if isDirectory else childStat.st_size,
                    modifiedAt=modifiedAt.isoformat(),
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
