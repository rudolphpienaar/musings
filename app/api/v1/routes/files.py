"""File routes: the agent-to-user file path, as text and as raw bytes.

``POST /save`` writes posted text. ``PUT /files/{path}`` stores a raw
request body and ``GET /files/{path}`` returns raw bytes, or a JSON
listing when the path names a directory, so binary files such as
images cross the service without a base64 detour. Every route requires
the bearer token and is confined to the base directory by the file
store.

Typical usage:
    curl -T scene1.png -H "Authorization: Bearer $MUSINGS_TOKEN" \\
        "$MUSINGS_URL/files/run/out/scene1.png"
    curl -o scene1.png -H "Authorization: Bearer $MUSINGS_TOKEN" \\
        "$MUSINGS_URL/files/run/out/scene1.png"
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse

from app.core.security import token_verify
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
)

router = APIRouter(dependencies=[Depends(token_verify)])


@router.post("/save", response_model=FileSaveResponse, status_code=status.HTTP_201_CREATED)
async def file_save(
    payload: FileSaveRequest, store: FileStore = Depends(file_store_get)
) -> FileSaveResponse:
    """Save posted content to a file under the base directory.

    Args:
        payload: Directory, file name, and content.
        store: File store.

    Returns:
        The save outcome.

    Raises:
        HTTPException: 400 when the target would escape the base.
    """
    try:
        return store.file_save(payload.dir, payload.file, payload.content)
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error


@router.put(
    "/files/{filePath:path}",
    response_model=FileStoredResponse,
    status_code=status.HTTP_201_CREATED,
)
async def file_put(
    filePath: str, request: Request, store: FileStore = Depends(file_store_get)
) -> FileStoredResponse:
    """Store the raw request body as a file under the base directory.

    The body is streamed to disk as it arrives and the target is
    replaced atomically, so an existing file is overwritten whole.

    Args:
        filePath: Target path relative to the base directory.
        request: The incoming request, whose body is the file content.
        store: File store.

    Returns:
        The stored path, byte count, and SHA-256 digest.

    Raises:
        HTTPException: 400 when the target would escape the base; 409
            when the target is a directory or sits under a file.
    """
    try:
        return await store.file_write(filePath, request.stream())
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except FileTargetError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error


@router.get("/files", response_model=None)
@router.get("/files/{filePath:path}", response_model=None)
async def file_get(
    filePath: str = "", store: FileStore = Depends(file_store_get)
) -> FileResponse | DirectoryListing:
    """Return a file's raw bytes, or a listing when the path is a directory.

    Args:
        filePath: Path relative to the base directory; empty lists the
            base directory itself.
        store: File store.

    Returns:
        The file as a raw byte response, or the directory listing.

    Raises:
        HTTPException: 400 when the path would escape the base; 404
            when nothing exists there.
    """
    try:
        target: Path = store.entry_locate(filePath)
    except PathTraversalError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    if target.is_dir():
        return store.directory_list(target)
    return FileResponse(target)
