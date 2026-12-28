"""Room history routes: save, list, restore and clear.

The room is the shared list of messages that ``spark`` shows. Its log
is kept on disk, so it survives a restart, and these routes let the
owner manage what is kept: save the room under a name before a change
of subject, clear it without losing it, and bring an earlier one back.

They exist because a room that only grows becomes unreadable, and a
room that can only be wiped is one people are afraid to tidy. Here a
clear is an archive and a restore archives what it replaces, so neither
can destroy a conversation. Every route needs the service token. A
paired agent or a connector holds a grant that reads and posts; it can
not rearrange the room for everyone else.

The older ``DELETE /messages`` still empties the room and now archives
it too. ``POST /room/clear`` does the same and says where it went.

Key components:
    - room_save: ``POST /room/save``.
    - rooms_list: ``GET /room/saved``.
    - room_restore: ``POST /room/restore``.
    - room_clear: ``POST /room/clear``.

Typical usage:
    POST /api/v1/room/save      {"name": "before-the-demo"}
    POST /api/v1/room/clear
    POST /api/v1/room/restore   {"name": "before-the-demo"}

Dependencies:
    FastAPI and the message store. Routes answer 409 when the server
    keeps no log, which is the case only for a store built in memory.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import message_verify
from app.models.room import RoomCleared, RoomName, RoomRecord, RoomRestored
from app.services.message_store import (
    MessageStore,
    RoomEntry,
    RoomExistsError,
    RoomNameError,
    RoomUnkeptError,
    RoomUnknownError,
    message_store_get,
)

# Named here because Starlette renamed its constant for 422 between versions.
NAME_REFUSED_STATUS: int = 422

router = APIRouter(prefix="/room", dependencies=[Depends(message_verify("rooms:manage"))])


def _record_build(entry: RoomEntry) -> RoomRecord:
    """Turn a store entry into its wire form.

    Args:
        entry: The entry from the store.

    Returns:
        The record a route answers with.
    """
    return RoomRecord(
        name=entry.name, kind=entry.kind, messageCount=entry.messageCount, savedAt=entry.savedAt
    )


@router.post("/save", response_model=RoomRecord, status_code=status.HTTP_201_CREATED)
async def room_save(
    payload: RoomName, store: MessageStore = Depends(message_store_get)
) -> RoomRecord:
    """Save the room as it stands under a name. The room carries on unchanged.

    Args:
        payload: The name to save under.
        store: Message store.

    Returns:
        The saved room's record.

    Raises:
        HTTPException: 422 for a name that cannot be a file name, 409
            when the name is taken or the server keeps no log.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> store = MessageStore(Path(tempfile.mkdtemp()))
        >>> asyncio.run(room_save(RoomName(name="demo"), store)).kind
        'saved'
    """
    try:
        return _record_build(await store.room_save(payload.name))
    except RoomNameError as error:
        raise HTTPException(NAME_REFUSED_STATUS, str(error)) from error
    except (RoomExistsError, RoomUnkeptError) as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error


@router.get("/saved", response_model=list[RoomRecord])
async def rooms_list(store: MessageStore = Depends(message_store_get)) -> list[RoomRecord]:
    """List the saved rooms and the archives, newest first.

    Args:
        store: Message store.

    Returns:
        One record for each.

    Raises:
        HTTPException: 409 when the server keeps no log.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> asyncio.run(rooms_list(MessageStore(Path(tempfile.mkdtemp()))))
        []
    """
    try:
        return [_record_build(entry) for entry in await store.rooms_list()]
    except RoomUnkeptError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error


@router.post("/restore", response_model=RoomRestored)
async def room_restore(
    payload: RoomName, store: MessageStore = Depends(message_store_get)
) -> RoomRestored:
    """Bring back a saved or archived room in place of the current one.

    The current room is archived first. No doorbell rings for restored
    messages: nobody just said them.

    Args:
        payload: The name of a saved room or an archive.
        store: Message store.

    Returns:
        How many messages the room now holds, and where the replaced
        room went.

    Raises:
        HTTPException: 404 when nothing is kept under the name, 422 for
            a name that cannot be a file name, 409 when the server keeps
            no log.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> store = MessageStore(Path(tempfile.mkdtemp()))
        >>> _ = asyncio.run(room_save(RoomName(name="demo"), store))
        >>> asyncio.run(room_restore(RoomName(name="demo"), store)).restored
        0
    """
    try:
        restored, archive = await store.room_restore(payload.name)
    except RoomNameError as error:
        raise HTTPException(NAME_REFUSED_STATUS, str(error)) from error
    except RoomUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except RoomUnkeptError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    return RoomRestored(restored=restored, archive=archive)


@router.post("/clear", response_model=RoomCleared)
async def room_clear(store: MessageStore = Depends(message_store_get)) -> RoomCleared:
    """Empty the room into an archive.

    Args:
        store: Message store.

    Returns:
        How many messages the room held, and the archive's name, or None
        when the room had nothing in it.

    Example:
        >>> import asyncio
        >>> asyncio.run(room_clear(MessageStore()))
        RoomCleared(cleared=0, archive=None)
    """
    cleared, archive = await store.room_clear()
    return RoomCleared(cleared=cleared, archive=archive)
