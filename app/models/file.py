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
        savedBy: The agent that saved the file, when the server has a
            record of it and the file is unchanged since; else None.
        savedByVerified: True when that name comes from the agent's own
            grant; False when a holder of the shared service token gave
            it for itself, or there is no name.
    """

    name: str
    kind: Literal["file", "dir"]
    bytes: int
    modifiedAt: str
    savedBy: str | None = None
    savedByVerified: bool = False


class DirectoryListing(BaseModel):
    """Listing returned by ``GET /files/{path}`` when the path is a directory.

    Attributes:
        path: Directory path relative to the base directory; empty for
            the base itself.
        entries: Entries sorted by name.
    """

    path: str
    entries: list[DirectoryEntry]


class FileTicketRequest(BaseModel):
    """A request for leave to send or fetch one file without a bearer token.

    Attributes:
        path: The file, relative to the base directory.
        method: ``PUT`` to send it, ``GET`` to fetch it.
        overwrite: For a ticket to send: whether it may replace a file
            already at the path. Ignored for a ticket to fetch.

    Example:
        >>> FileTicketRequest(path="gemini/harbor.png", method="PUT").method
        'PUT'
    """

    path: str = Field(min_length=1, max_length=1024)
    method: Literal["PUT", "GET"]
    overwrite: bool = False


class FileTicketIssued(BaseModel):
    """A ticket as it is handed to the one who asked.

    Attributes:
        ticket: The secret to present, once, at ``/tickets/{ticket}``.
        path: The file it is for, relative to the base directory.
        method: ``PUT`` or ``GET``.
        expiresIn: Seconds until it lapses.

    Example:
        >>> FileTicketIssued(ticket="s", path="a.png", method="PUT", expiresIn=600).expiresIn
        600
    """

    ticket: str
    path: str
    method: Literal["PUT", "GET"]
    expiresIn: int


class FileLinkRequest(BaseModel):
    """A request for a link that fetches one file without a bearer token.

    Attributes:
        path: The file, as the caller's file paths are read: relative to
            the base directory, or to a confined grant's own folder.

    Example:
        >>> FileLinkRequest(path="preview/reel.mp4").path
        'preview/reel.mp4'
    """

    path: str = Field(min_length=1, max_length=1024)


class FileLinkIssued(BaseModel):
    """A link as it is handed to the one who asked.

    Attributes:
        url: The address that answers with the file, on this server,
            beginning at the root of the host. It carries the link's
            secret and the file's name, and needs no token.
        path: The file it is for, as the request named it.
        expiresIn: Seconds until it lapses.
        plays: Whether the file is of a kind the link serves for showing
            in place, as it does sound and film; any other is served
            only for saving.

    Example:
        >>> FileLinkIssued(url="/api/v1/links/s/a.mp4", path="a.mp4", expiresIn=1800, plays=True).plays
        True
    """

    url: str
    path: str
    expiresIn: int
    plays: bool
