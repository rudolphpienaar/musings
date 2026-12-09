"""Message routes: the plain information inbox."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import token_verify
from app.models.message import Message, MessageClear, MessageCreate
from app.services.message_store import MessageStore, message_store_get

router = APIRouter(dependencies=[Depends(token_verify)])


@router.post(
    "/messages", response_model=Message, status_code=status.HTTP_201_CREATED
)
async def message_post(
    payload: MessageCreate, store: MessageStore = Depends(message_store_get)
) -> Message:
    """Post a message to the inbox.

    Args:
        payload: Submission payload.
        store: Message store.

    Returns:
        The stored message.
    """
    return await store.message_post(payload)


@router.get("/messages", response_model=list[Message])
async def message_list(store: MessageStore = Depends(message_store_get)) -> list[Message]:
    """List messages in submission order.

    Args:
        store: Message store.

    Returns:
        Every stored message.
    """
    return await store.message_list()


@router.delete("/messages/{message_id}", response_model=Message)
async def message_pop(
    message_id: str, store: MessageStore = Depends(message_store_get)
) -> Message:
    """Pop one message off the inbox, returning it.

    Take-and-acknowledge: the agent that acts on a message removes
    it, so the inbox only holds messages nobody has acted on yet.

    Args:
        message_id: Identifier of the message to pop.
        store: Message store.

    Returns:
        The popped message.

    Raises:
        HTTPException: 404 when no message carries that id.
    """
    message = await store.message_pop(message_id)
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no message with id {message_id}",
        )
    return message


@router.delete("/messages", response_model=MessageClear)
async def message_clear(
    store: MessageStore = Depends(message_store_get),
) -> MessageClear:
    """Clear the whole inbox.

    Args:
        store: Message store.

    Returns:
        How many messages were removed.
    """
    return MessageClear(cleared=await store.message_clear())
