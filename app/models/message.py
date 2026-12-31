"""Message models for the plain information inbox.

Messages are the unstructured counterpart to jobs: free-form
information sent to the service, stored in submission order, with no
execution semantics attached.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class MessageCreate(BaseModel):
    """Payload for posting a message.

    Attributes:
        content: Message body text.
        author: Who sent the message, for display only.
    """

    content: str = Field(min_length=1)
    author: str = "anonymous"


class Message(BaseModel):
    """A stored message.

    Attributes:
        messageId: Unique message identifier.
        content: Message body text.
        author: Who sent the message.
        createdAt: When the message was posted.
        room: The room it was posted in; ``main`` is the room behind
            ``/messages``.
        org: The organisation the room is in; ``musings`` is the
            server's own, where every room was before 0.41.0.
        seq: Its place in the order of everything posted on this server,
            in any room. Later messages have larger numbers, and a
            reader that remembers the largest it has seen can ask the
            feed for what came after. 0 only on a message built outside
            a store.
    """

    messageId: str
    content: str
    author: str
    createdAt: datetime
    room: str = "main"
    org: str = "musings"
    seq: int = 0


class MessagesCleared(BaseModel):
    """Outcome of clearing the inbox.

    Attributes:
        cleared: How many messages were removed.

    Example:
        >>> MessagesCleared(cleared=3).cleared
        3
    """

    cleared: int
