"""In-memory message store for the information inbox.

The inbox holds posted messages in submission order. A consumer reads
them with a list, and removes what it has acted on with a pop, so the
box holds only messages nobody has acted on yet. State lives in process
memory and dies with the server.

Key components:
    - MessageStore: the inbox, with post, list, pop and clear.
    - message_store_get: FastAPI dependency returning the shared store.

Typical usage:
    store = MessageStore()
    posted = await store.message_post(MessageCreate(content="hello"))
    taken = await store.message_pop(posted.messageId)

Dependencies:
    Standard library and the message models. Every method takes the
    store's asyncio lock, so calls from concurrent requests serialize.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from app.models.message import Message, MessageCreate


class MessageStore:
    """In-memory inbox of posted messages, in submission order.

    Attributes:
        messages: Stored messages, oldest first.
        lock: Serializes every read and write of ``messages``.

    Example:
        >>> import asyncio
        >>> store = MessageStore()
        >>> posted = asyncio.run(store.message_post(MessageCreate(content="hello")))
        >>> [message.content for message in asyncio.run(store.message_list())]
        ['hello']
    """

    def __init__(self) -> None:
        """Initialize an empty store."""
        self.messages: list[Message] = []
        self.lock = asyncio.Lock()

    async def message_post(self, payload: MessageCreate) -> Message:
        """Store a message.

        Args:
            payload: Submission payload.

        Returns:
            The stored message.
        """
        async with self.lock:
            message = Message(
                messageId=uuid.uuid4().hex,
                content=payload.content,
                author=payload.author,
                createdAt=datetime.now(timezone.utc),
            )
            self.messages.append(message)
            return message

    async def message_list(self) -> list[Message]:
        """List messages in submission order.

        Returns:
            Every stored message.
        """
        async with self.lock:
            return list(self.messages)

    async def message_pop(self, messageId: str) -> Message | None:
        """Remove and return one message, by identifier.

        This is the take-and-acknowledge operation: a consumer that has
        acted on a message pops it, so the inbox holds only messages
        nobody has acted on yet. The removal is atomic, so of two
        consumers popping the same identifier exactly one receives the
        message.

        Args:
            messageId: Identifier of the message to remove.

        Returns:
            The removed message, or None when no message carries that
            identifier, including one already popped.

        Example:
            >>> import asyncio
            >>> store = MessageStore()
            >>> posted = asyncio.run(store.message_post(MessageCreate(content="take me")))
            >>> asyncio.run(store.message_pop(posted.messageId)).content
            'take me'
            >>> asyncio.run(store.message_pop(posted.messageId)) is None
            True
        """
        async with self.lock:
            for index, message in enumerate(self.messages):
                if message.messageId == messageId:
                    return self.messages.pop(index)
            return None

    async def messages_clear(self) -> int:
        """Remove every message in the inbox.

        Returns:
            How many messages were removed; 0 when the inbox was empty.

        Example:
            >>> import asyncio
            >>> store = MessageStore()
            >>> _ = asyncio.run(store.message_post(MessageCreate(content="one")))
            >>> asyncio.run(store.messages_clear())
            1
        """
        async with self.lock:
            clearedCount: int = len(self.messages)
            self.messages.clear()
            return clearedCount


MESSAGE_STORE = MessageStore()


def message_store_get() -> MessageStore:
    """Return the process-wide message store (FastAPI dependency).

    Returns:
        The shared message store.
    """
    return MESSAGE_STORE
