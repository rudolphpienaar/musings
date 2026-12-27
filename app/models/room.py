"""Wire models of the room history routes.

The room keeps a log, and four routes act on it: save the room under a
name, list what is kept, restore a kept room, and clear the room into
an archive. These are their requests and answers. They are apart from
the message models because they describe the room as a whole, not a
line in it. Field names on the wire are snake_case; in Python they are
lowerCamelCase.

Key components:
    - RoomName: the body that names a room to save or restore.
    - RoomRecord: one saved or archived room in a listing.
    - RoomCleared: what clearing did.
    - RoomRestored: what restoring did.

Typical usage:
    RoomCleared(cleared=12, archive="20261227T162301Z").model_dump(by_alias=True)

Dependencies:
    Pydantic v2. No I/O.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RoomName(BaseModel):
    """The name of a room to save or restore.

    Attributes:
        name: 1 to 64 letters, digits, dots, dashes or underscores.

    Example:
        >>> RoomName(name="before-the-demo").name
        'before-the-demo'
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)


class RoomRecord(BaseModel):
    """One saved or archived room.

    Attributes:
        name: The name to restore it by.
        kind: ``saved`` for a room saved under a chosen name, ``archive``
            for one closed by a clear or a restore.
        messageCount: How many messages it would show if restored.
        savedAt: When it was written.

    Example:
        >>> record = RoomRecord(
        ...     name="demo", kind="saved", messageCount=3, savedAt=datetime(2026, 12, 27)
        ... )
        >>> record.model_dump(by_alias=True)["message_count"]
        3
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    kind: Literal["saved", "archive"]
    messageCount: int = Field(alias="message_count")
    savedAt: datetime = Field(alias="saved_at")


class RoomCleared(BaseModel):
    """What clearing the room did.

    Attributes:
        cleared: How many messages the room held.
        archive: The name the room was archived under, or None when it
            held nothing worth keeping.

    Example:
        >>> RoomCleared(cleared=0, archive=None).cleared
        0
    """

    cleared: int
    archive: str | None


class RoomRestored(BaseModel):
    """What restoring a room did.

    Attributes:
        restored: How many messages the room now holds.
        archive: The name the replaced room was archived under, or None
            when it held nothing.

    Example:
        >>> RoomRestored(restored=3, archive=None).restored
        3
    """

    restored: int
    archive: str | None
