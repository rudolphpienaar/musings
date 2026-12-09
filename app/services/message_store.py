"""In-memory message store for the information inbox."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from app.models.message import Message, MessageCreate


class MessageStore:
    """Append-only in-memory store for posted messages."""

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
        """Remove and return one message, by id.

        This is the take-and-acknowledge operation: an agent that has
        taken a message off the inbox pops it, so the box only ever
        holds messages nobody has acted on yet.

        Args:
            messageId: Identifier of the message to remove.

        Returns:
            The removed message, or None when no message carries
            that id.
        """
        async with self.lock:
            for index, message in enumerate(self.messages):
                if message.messageId == messageId:
                    return self.messages.pop(index)
            return None

    async def message_clear(self) -> int:
        """Remove every message in the inbox.

        Returns:
            How many messages were removed.
        """
        async with self.lock:
            cleared = len(self.messages)
            self.messages.clear()
            return cleared


MESSAGE_STORE = MessageStore()


def message_store_get() -> MessageStore:
    """Return the process-wide message store (FastAPI dependency).

    Returns:
        The shared message store.
    """
    return MESSAGE_STORE
