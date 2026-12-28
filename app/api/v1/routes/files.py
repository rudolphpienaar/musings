"""File routes: the agent-to-user file path, as text and as raw bytes.

``POST /save`` writes posted text. ``PUT /files/{path}`` stores a raw
request body and ``GET /files/{path}`` returns raw bytes, or a JSON
listing when the path names a directory, so binary files such as
images cross the service without a base64 detour. Every route is
confined to the base directory by the file store. The service token
reads and writes everything there. A pairing grant reads with the scope
``files:read`` and writes with ``files:write``, and in either case
reaches the drop box and none of the server's own state.

Typical usage:
    curl -T scene1.png -H "Authorization: Bearer $MUSINGS_TOKEN" \\
        "$MUSINGS_URL/files/run/out/scene1.png"
    curl -o scene1.png -H "Authorization: Bearer $MUSINGS_TOKEN" \\
        "$MUSINGS_URL/files/run/out/scene1.png"
"""

from __future__ import annotations

from pathlib import Path, PurePath

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse

from app.core.config import CONNECTOR_KEY_DIR_NAME, ROOMS_DIR_NAME
from app.core.security import message_verify
from app.models.file import (
    DirectoryListing,
    FileSaveRequest,
    FileSaveResponse,
    FileStoredResponse,
)
from app.services.file_store import (
    FileStore,
    FileTargetError,
    PathTraversalError,
    file_store_get,
    path_resolve,
    relativePath_resolve,
)
from app.services.oauth_clients import CLIENTS_FILE_NAME
from app.services.pairing_store import GRANTS_FILE_NAME, Grant

router = APIRouter()

# The drop box shares its directory with the server's own state: who is
# paired, which connectors are registered, the connector's key, and the logs
# of the rooms. The service token reads all of it, as it always has. A grant
# reads none of it: these names at the top of the base directory, and any
# name beside them that begins with one (a file half written), are hidden
# from it, as is anything whose name begins with a dot.
PRIVATE_NAMES: tuple[str, ...] = (
    ROOMS_DIR_NAME,
    CONNECTOR_KEY_DIR_NAME,
    GRANTS_FILE_NAME,
    CLIENTS_FILE_NAME,
)
ENTRY_HEADER: str = "X-Musings-Entry"
FILE_HEADERS: dict[str, str] = {ENTRY_HEADER: "file", "X-Content-Type-Options": "nosniff"}


def entry_checkIsPrivate(relative: PurePath) -> bool:
    """Decide whether a path under the base directory is the server's own.

    Args:
        relative: The path relative to the base directory, already
            resolved, so that it has no ``..`` in it.

    Returns:
        True if a grant must not see it: it is, or lies under, one of the
        server's state files or directories, or some part of it begins
        with a dot.

    Example:
        >>> entry_checkIsPrivate(PurePath("pairing-grants.json"))
        True
        >>> entry_checkIsPrivate(PurePath("rooms/main/current.jsonl"))
        True
        >>> entry_checkIsPrivate(PurePath("harbor/.cache/x"))
        True
        >>> entry_checkIsPrivate(PurePath("harbor/rooms/plan.md"))
        False
    """
    parts: tuple[str, ...] = relative.parts
    if not parts:
        return False
    if any(part.startswith(".") for part in parts):
        return True
    return any(parts[0] == name or parts[0].startswith(name + ".") for name in PRIVATE_NAMES)


def target_checkIsWritable(store: FileStore, target: Path) -> None:
    """Refuse a paired agent a target that is the server's own.

    The check is made on the resolved target, so no spelling of the path
    reaches the server's state by way of ``..`` or a symbolic link.

    Args:
        store: File store, for its base directory.
        target: The absolute target, already confined to the base.

    Raises:
        HTTPException: 403 when the target is, or lies under, one of the
            server's state files or directories, or has a part that
            begins with a dot.
    """
    if entry_checkIsPrivate(PurePath(target.relative_to(store.baseDir.resolve()))):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "That place is kept for the server's own records."
        )


@router.post(
    "/save",
    response_model=FileSaveResponse,
    status_code=status.HTTP_201_CREATED,
)
async def file_save(
    payload: FileSaveRequest,
    store: FileStore = Depends(file_store_get),
    grant: Grant | None = Depends(message_verify("files:write")),
) -> FileSaveResponse:
    """Save posted content to a file under the base directory.

    Args:
        payload: Directory, file name, and content.
        store: File store.
        grant: None for the service token; the grant of a paired agent,
            which may not write where the server keeps its own state.

    Returns:
        The save outcome.

    Raises:
        HTTPException: 400 when the target would escape the base; 403
            when a paired agent names a place that is the server's own.
    """
    try:
        if grant is not None:
            target_checkIsWritable(store, path_resolve(store.baseDir, payload.dir, payload.file))
        return store.file_save(payload.dir, payload.file, payload.content)
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error


@router.put(
    "/files/{filePath:path}",
    response_model=FileStoredResponse,
    status_code=status.HTTP_201_CREATED,
)
async def file_put(
    filePath: str,
    request: Request,
    store: FileStore = Depends(file_store_get),
    grant: Grant | None = Depends(message_verify("files:write")),
) -> FileStoredResponse:
    """Store the raw request body as a file under the base directory.

    The body is streamed to disk as it arrives and the target is
    replaced atomically, so an existing file is overwritten whole.

    Args:
        filePath: Target path relative to the base directory.
        request: The incoming request, whose body is the file content.
        store: File store.
        grant: None for the service token; the grant of a paired agent,
            which may not write where the server keeps its own state.

    Returns:
        The stored path, byte count, and SHA-256 digest.

    Raises:
        HTTPException: 400 when the target would escape the base; 403
            when a paired agent names a place that is the server's own;
            409 when the target is a directory or sits under a file.
    """
    try:
        if grant is not None:
            target_checkIsWritable(store, relativePath_resolve(store.baseDir, filePath))
        return await store.file_write(filePath, request.stream())
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except FileTargetError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error


@router.get("/files", response_model=None)
@router.get("/files/{filePath:path}", response_model=None)
async def file_get(
    filePath: str = "",
    store: FileStore = Depends(file_store_get),
    grant: Grant | None = Depends(message_verify("files:read")),
) -> FileResponse | JSONResponse:
    """Return a file's raw bytes, or a listing when the path is a directory.

    The answer says which it is in the ``X-Musings-Entry`` header,
    ``file`` or ``directory``, since a listing and a JSON file are
    otherwise alike to a client.

    The holder of the service token reads everything under the base
    directory. A paired agent with ``files:read`` reads the drop box and
    not the server's own state, which is answered as if it were not
    there and is left out of the listings it is given.

    Args:
        filePath: Path relative to the base directory; empty lists the
            base directory itself.
        store: File store.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The file as a raw byte response, or the directory listing.

    Raises:
        HTTPException: 400 when the path would escape the base; 404
            when nothing exists there, or it is not for this caller.
    """
    try:
        target: Path = store.entry_locate(filePath)
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    relative: PurePath = PurePath(target.relative_to(store.baseDir.resolve()))
    if grant is not None and entry_checkIsPrivate(relative):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No such file or directory: {filePath!r}.")
    if not target.is_dir():
        return FileResponse(target, headers=FILE_HEADERS)
    listing: DirectoryListing = store.directory_list(target)
    if grant is not None:
        listing = listing.model_copy(
            update={
                "entries": [
                    entry
                    for entry in listing.entries
                    if not entry_checkIsPrivate(relative / entry.name)
                ]
            }
        )
    return JSONResponse(listing.model_dump(mode="json"), headers={ENTRY_HEADER: "directory"})
