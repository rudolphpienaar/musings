"""File models for the agent-to-user file path.

``POST /save`` writes posted text into a file under the configured
base directory. The ``dir`` argument may name nested directories; the
``file`` argument must be a plain file name. ``PUT /files/{path}`` and
``GET /files/{path}`` carry raw bytes instead, with no JSON request
body, and answer with the stored-file and directory-listing models
below. Path traversal outside the base directory is rejected by the
file service, not by these models.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class FileSaveRequest(BaseModel):
    """Payload for saving a file.

    Attributes:
        dir: Directory under the base directory, possibly nested
            (for example ``job-123/output``). Empty means the base
            directory itself.
        file: Plain file name, with no path separators.
        content: File content as text.
    """

    dir: str = ""
    file: str = Field(min_length=1)
    content: str = ""


class FileSaveResponse(BaseModel):
    """Outcome of a file save.

    Attributes:
        path: Path of the written file, relative to the base directory.
        bytesWritten: Number of bytes written.
    """

    path: str
    bytesWritten: int


class FileStoredResponse(BaseModel):
    """Outcome of a raw binary upload through ``PUT /files/{path}``.

    Attributes:
        path: Path of the written file, relative to the base directory.
        bytesWritten: Number of bytes written.
        sha256: Hex SHA-256 digest of the bytes as the server stored
            them, so an uploader can verify the transfer end to end.
    """

    path: str
    bytesWritten: int
    sha256: str


class DirectoryEntry(BaseModel):
    """One entry in a directory listing.

    Attributes:
        name: Entry name, without any directory part.
        kind: ``file`` or ``dir``.
        bytes: File size in bytes; 0 for a directory.
        modifiedAt: Last modification time, ISO 8601 in UTC.
    """

    name: str
    kind: Literal["file", "dir"]
    bytes: int
    modifiedAt: str


class DirectoryListing(BaseModel):
    """Listing returned by ``GET /files/{path}`` when the path is a directory.

    Attributes:
        path: Directory path relative to the base directory; empty for
            the base itself.
        entries: Entries sorted by name.
    """

    path: str
    entries: list[DirectoryEntry]
