"""Status models: what the server reports about its own background work.

A reader of the room sees lines arrive but not what the server does on
their account between them: a doorbell rung, a mailbox cleared. The
status is that work as a list of short readouts. Each is a label, a
value in words, a tone, and where it helps the moment it happened, so a
client can draw any of them without knowing what it is about. A new
readout is one more item in the list and changes no client.

Key components:
    - StatusItem: one readout.
    - StatusResponse: the list of them, as ``GET /status`` answers.

Typical usage:
    StatusResponse(items=[StatusItem(key="doorbell", label="doorbell", value="off")])

Dependencies:
    Pydantic. Times are timezone-aware and travel as ISO 8601.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

StatusTone = Literal["plain", "good", "bad"]


class StatusItem(BaseModel):
    """One readout of the server's status.

    Attributes:
        key: A stable name for the readout, for a client that wants to
            find one in particular.
        label: What the readout is about, as shown.
        value: What is so, in a few words. Never an address, a password
            or the text of a message.
        tone: ``good`` when the thing works, ``bad`` when it failed, and
            ``plain`` when there is nothing to judge.
        at: When what the value says happened, for a client to show as
            an age after the value; None when the value is not an event.

    Example:
        >>> StatusItem(key="doorbell", label="doorbell", value="off").tone
        'plain'
    """

    key: str
    label: str
    value: str
    tone: StatusTone = "plain"
    at: datetime | None = None


class StatusResponse(BaseModel):
    """The server's status, as ``GET /status`` answers.

    Attributes:
        items: The readouts, in the order they are to be shown.

    Example:
        >>> StatusResponse(items=[]).model_dump()
        {'items': []}
    """

    items: list[StatusItem]
