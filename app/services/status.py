"""Status: gather what the server reports about its own background work.

The readouts are built here, from the state the services already keep,
so that a route has one call to make and a new readout has one place to
be added. Nothing is stored: each call reads the services as they are.
What they keep lives in memory, so a readout starts again from nothing
when the server restarts, and says so.

Key components:
    - statusItems_build: every readout, in the order shown.
    - doorbellItems_build: the doorbell's two, the ring and the mailbox.

Typical usage:
    items = statusItems_build(doorbell_get())

Dependencies:
    ``app.services.doorbell`` for the doorbell's recorded outcomes.
"""

from __future__ import annotations

from app.models.status import StatusItem
from app.services.doorbell import Doorbell


def statusItems_build(doorbell: Doorbell) -> list[StatusItem]:
    """Build every readout of the server's status.

    Args:
        doorbell: The doorbell whose rings and clearings are reported.

    Returns:
        The readouts, in the order they are to be shown.

    Example:
        >>> [item.key for item in statusItems_build(Doorbell())]
        ['doorbell']
    """
    return doorbellItems_build(doorbell)


def doorbellItems_build(doorbell: Doorbell) -> list[StatusItem]:
    """Build the doorbell's readouts: the last ring, and the mailbox it clears.

    Args:
        doorbell: The doorbell to report on.

    Returns:
        One readout, ``off``, for a doorbell that is switched off;
        otherwise the ring and the mailbox, in that order.

    Example:
        >>> doorbellItems_build(Doorbell())[0].value
        'off'
        >>> [item.value for item in doorbellItems_build(Doorbell(send=lambda: None))]
        ['on, not rung since the server started', 'not cleared: no mailbox login is set']
    """
    if doorbell.send is None:
        return [StatusItem(key="doorbell", label="doorbell", value="off")]
    return [_ringItem_build(doorbell), _mailboxItem_build(doorbell)]


def _ringItem_build(doorbell: Doorbell) -> StatusItem:
    """Build the readout of the last ring.

    Args:
        doorbell: A doorbell that is switched on.

    Returns:
        ``rang`` with its time, the kind of failure with its time, or a
        note that nothing has rung since the server started.
    """
    rung = doorbell.rung
    if rung is None:
        return StatusItem(
            key="doorbell", label="doorbell", value="on, not rung since the server started"
        )
    if rung.failure is not None:
        return StatusItem(
            key="doorbell",
            label="doorbell",
            value=f"ring not sent ({rung.failure})",
            tone="bad",
            at=rung.at,
        )
    return StatusItem(key="doorbell", label="doorbell", value="rang", tone="good", at=rung.at)


def _mailboxItem_build(doorbell: Doorbell) -> StatusItem:
    """Build the readout of the mailbox the rings land in.

    Args:
        doorbell: A doorbell that is switched on.

    Returns:
        How many older rings have been cleared since the server started
        and when the mailbox was last gone through, the kind of failure
        with its time, or a note that no clearing is set or has run.
    """
    if doorbell.clean is None:
        return StatusItem(
            key="mailbox", label="mailbox", value="not cleared: no mailbox login is set"
        )
    cleared = doorbell.cleared
    if cleared is None:
        return StatusItem(
            key="mailbox", label="mailbox", value="not cleared yet since the server started"
        )
    if cleared.failure is not None:
        return StatusItem(
            key="mailbox",
            label="mailbox",
            value=f"not cleared ({cleared.failure})",
            tone="bad",
            at=cleared.at,
        )
    rings: str = "ring" if doorbell.clearedTotal == 1 else "rings"
    return StatusItem(
        key="mailbox",
        label="mailbox",
        value=f"{doorbell.clearedTotal} older {rings} cleared, last checked",
        tone="good",
        at=cleared.at,
    )
