"""Message routes: the plain information inbox.

Posting adds a message and listing returns every message still in the
inbox. The two DELETE routes take messages out: one message by
identifier (pop), or all of them (clear). Every route requires the
bearer token. A post may also email a reader who cannot poll the
inbox, and a listing tells that doorbell the inbox was fetched, which
is what makes a ring processed (see ``app.services.doorbell``).

Key components:
    - message_post: ``POST /messages``.
    - message_list: ``GET /messages``.
    - message_pop: ``DELETE /messages/{messageId}``.
    - messages_clear: ``DELETE /messages``.

Typical usage:
    curl -X DELETE -H "Authorization: Bearer $MUSINGS_TOKEN" \\
        "$MUSINGS_URL/messages/$MESSAGE_ID"

Dependencies:
    FastAPI, the message models, and the shared MessageStore, which is
    in process memory and dies with the server.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import message_verify, token_verify
from app.models.message import Message, MessageCreate, MessagesCleared
from app.services.doorbell import Doorbell, doorbell_get
from app.services.pairing_store import Grant
from app.services.message_store import MessageStore, message_store_get

router = APIRouter()


@router.post(
    "/messages", response_model=Message, status_code=status.HTTP_201_CREATED
)
async def message_post(
    payload: MessageCreate,
    store: MessageStore = Depends(message_store_get),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> Message:
    """Post a message to the inbox.

    Args:
        payload: Submission payload.
        store: Message store.
        doorbell: Emails a reader about messages posted for it, when
            configured. The response does not wait for the mail.
        grant: None for the service token; for a paired agent, its
            grant, whose agent name replaces whatever author was sent.

    Returns:
        The stored message.
    """
    if grant is not None:
        payload = payload.model_copy(update={"author": grant.agent})
    message: Message = await store.message_post(payload)
    doorbell.message_notice(message)
    return message


@router.get(
    "/messages", response_model=list[Message],
    dependencies=[Depends(message_verify("messages:read"))],
)
async def message_list(
    store: MessageStore = Depends(message_store_get),
    doorbell: Doorbell = Depends(doorbell_get),
) -> list[Message]:
    """List messages in submission order.

    Args:
        store: Message store.
        doorbell: Told the inbox was fetched, which retires the rings
            sent before the fetch. The response does not wait for any
            cleanup that schedules.

    Returns:
        Every stored message.
    """
    doorbell.inbox_notice()
    return await store.message_list()


@router.delete(
    "/messages/{messageId}", response_model=Message, dependencies=[Depends(token_verify)]
)
async def message_pop(
    messageId: str, store: MessageStore = Depends(message_store_get)
) -> Message:
    """Pop one message off the inbox, returning it.

    Take-and-acknowledge: the consumer that acts on a message removes
    it, so the inbox holds only messages nobody has acted on yet. Of
    two consumers popping the same identifier, one receives the message
    and the other a 404.

    Args:
        messageId: Identifier of the message to pop.
        store: Message store.

    Returns:
        The popped message.

    Raises:
        HTTPException: 404 when no message carries that identifier.

    Example:
        >>> import asyncio
        >>> store = MessageStore()
        >>> posted = asyncio.run(store.message_post(MessageCreate(content="take me")))
        >>> asyncio.run(message_pop(posted.messageId, store)).content
        'take me'
    """
    message: Message | None = await store.message_pop(messageId)
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No message with id {messageId!r}.",
        )
    return message


@router.delete(
    "/messages", response_model=MessagesCleared, dependencies=[Depends(token_verify)]
)
async def messages_clear(
    store: MessageStore = Depends(message_store_get),
) -> MessagesCleared:
    """Clear the whole inbox, acted on or not.

    Args:
        store: Message store.

    Returns:
        How many messages were removed.

    Example:
        >>> import asyncio
        >>> asyncio.run(messages_clear(MessageStore()))
        MessagesCleared(cleared=0)
    """
    return MessagesCleared(cleared=await store.messages_clear())
