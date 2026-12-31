"""Named rooms: list them, make one, and read, post and keep history in each.

The main room is the list behind ``/messages`` and stays there. These
routes add rooms beside it, each with its own messages and its own log,
and they also answer for the main room under its name, so a client that
handles rooms can treat ``main`` like any other: ``/rooms/main/messages``
and ``/messages`` are the same list.

Rooms exist so that not every conversation has to happen where every
agent is listening. The guards are those of the routes they mirror.
Reading and posting take the service token or a pairing grant with the
matching scope, and a grant's agent name replaces whatever author was
sent. Making a room and managing its history take the service token.
A post to any room rings the doorbell, since the doorbell says only
that something was said, and an agent that follows a side room is woken
by the same email as one that follows the main room.

The MCP connector reaches the same rooms through its own internal
routes, which call the handlers here.

Key components:
    - rooms_list: ``GET /rooms``.
    - feed_read: ``GET /rooms/feed``, what is new in every room since a number.
    - room_create: ``POST /rooms``.
    - messages_list, message_post: ``/rooms/{room}/messages``.
    - history routes: ``/rooms/{room}/save``, ``/saved``, ``/restore``, ``/clear``.

Typical usage:
    POST /api/v1/rooms                     {"name": "sketches"}
    POST /api/v1/rooms/sketches/messages   {"content": "hello"}
    GET  /api/v1/rooms/sketches/messages

Dependencies:
    FastAPI, the message store for the main room, the room registry for
    the others, and the handlers of the single-room history routes.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.v1.routes import room as history
from app.core.security import message_verify
from app.models.message import Message, MessageCreate
from app.models.pairing import AGENT_PATTERN
from app.models.room import (
    RoomCleared,
    RoomFeed,
    RoomInfo,
    RoomName,
    RoomRecord,
    RoomRestored,
    RoomTimerInfo,
    RoomTimerSet,
    RoomTopic,
    RoomTopicSet,
)
from app.services.doorbell import Doorbell, doorbell_get
from app.services.file_store import FileStore, file_store_get
from client.spark import SPARK_MARKER
from app.services.message_store import (
    MAIN_ROOM_NAME,
    MessageStore,
    RoomNameError,
    message_store_get,
)
from app.services.pairing_store import Grant
from app.services.room_timers import RoomTimer, RoomTimers, room_timers_get
from app.services.room_registry import (
    RoomRegistry,
    RoomReservedError,
    RoomSummary,
    room_registry_get,
    room_summarize,
)

FEED_LIMIT_DEFAULT: int = 200
FEED_LIMIT_MAX: int = 500

router = APIRouter(prefix="/rooms")


def _info_build(summary: RoomSummary, files: FileStore | None = None) -> RoomInfo:
    """Turn a room's summary into its wire form.

    Args:
        summary: The summary from the registry.
        files: The file store, to say where the room's files go; None
            leaves that as the shared tree.

    Returns:
        The record a route answers with.
    """
    return RoomInfo(
        name=summary.name,
        messageCount=summary.messageCount,
        lastAt=summary.lastAt,
        topic=summary.topic,
        filesHome="" if files is None else files.roomFolder_find(summary.name),
    )


def room_resolve(
    room: str,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
) -> MessageStore:
    """Find the store behind a room name in a path (FastAPI dependency).

    Args:
        room: The name from the path.
        main: The main room's store.
        registry: The other rooms.

    Returns:
        The room's store.

    Raises:
        HTTPException: 404 when there is no room of that name.

    Example:
        >>> main = MessageStore()
        >>> room_resolve("main", main, RoomRegistry()) is main
        True
    """
    if room == MAIN_ROOM_NAME:
        return main
    store: MessageStore | None = registry.room_get(room)
    if store is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No room is named {room!r}.")
    return store


@router.get("", response_model=list[RoomInfo])
async def rooms_list(
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
    files: FileStore = Depends(file_store_get),
) -> list[RoomInfo]:
    """List the rooms, the main one first and the rest by name.

    Args:
        main: The main room's store.
        registry: The other rooms.
        grant: None for the service token; the grant of a paired agent.
            One confined to a user is told of that user's room only.
        files: The file store, to say where each room's files go.

    Returns:
        Each room's name, how many messages it holds, when the newest
        was posted, its topic, and the folder its files are saved under.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> store = FileStore(Path("/nonexistent"))
        >>> listing = rooms_list(MessageStore(), RoomRegistry(), None, store)
        >>> [info.name for info in asyncio.run(listing)]
        ['main']
    """
    home: str | None = None if grant is None else grant.home
    summaries: list[RoomSummary] = []
    if home is None:
        summaries.append(await room_summarize(MAIN_ROOM_NAME, main))
    for name in registry.names_list():
        store: MessageStore | None = registry.room_get(name)
        if store is not None and home in (None, name):
            summaries.append(await room_summarize(name, store))
    return [_info_build(summary, files) for summary in summaries]


@router.get("/feed", response_model=RoomFeed)
async def feed_read(
    after: int = Query(default=0, ge=0),
    rooms: str | None = Query(default=None, max_length=1024),
    limit: int = Query(default=FEED_LIMIT_DEFAULT, ge=1, le=FEED_LIMIT_MAX),
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
) -> RoomFeed:
    """Read what has been posted since a number, in every room or in some.

    This is the one call a woken reader needs. It remembers the
    ``cursor`` of its last answer and sends it back as ``after``; each
    message says which room it is in. Reading does not mark anything as
    read on the server, so a reader that fails before acting can ask
    again with the same number.

    An ``after`` larger than any number the server has given out can
    only come from another server or from before its data was replaced.
    The answer then starts from the beginning and says so with
    ``cursor_known`` false, so the reader is not left waiting on a
    number that will not be reached for a long time.

    Args:
        after: The largest number already seen; 0 reads from the start.
        rooms: Room names separated by commas, to read only those; None
            reads every room.
        limit: The most messages to return.
        main: The main room's store.
        registry: The other rooms.
        grant: None for the service token; the grant of a paired agent.
            For one confined to a user, every room is that user's room.

    Returns:
        The messages after that number, oldest first, at most ``limit``,
        with the number to send next time and whether more are waiting.

    Raises:
        HTTPException: 404 when a named room does not exist, or is not
            one this grant may read.

    Example:
        >>> import asyncio
        >>> feed = asyncio.run(feed_read(0, None, 200, MessageStore(), RoomRegistry(), None))
        >>> feed.messages, feed.more
        ([], False)
    """
    names: list[str] = (
        [MAIN_ROOM_NAME, *registry.names_list()]
        if rooms is None
        else [name.strip() for name in rooms.split(",") if name.strip()]
    )
    if grant is not None and grant.home is not None:
        if rooms is not None and any(name != grant.home for name in names):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such room.")
        names = [grant.home]
    cursorKnown: bool = after <= main.sequence.last
    floor: int = after if cursorKnown else 0
    waiting: list[Message] = []
    for name in dict.fromkeys(names):
        store: MessageStore = room_resolve(name, main, registry)
        waiting.extend(message for message in await store.message_list() if message.seq > floor)
    waiting.sort(key=lambda message: message.seq)
    page: list[Message] = waiting[:limit]
    return RoomFeed(
        messages=page,
        cursor=page[-1].seq if page else floor,
        more=len(waiting) > len(page),
        cursorKnown=cursorKnown,
    )


@router.post(
    "",
    response_model=RoomInfo,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(message_verify("rooms:manage"))],
)
async def room_create(
    payload: RoomName,
    response: Response,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
) -> RoomInfo:
    """Make a room. Asking for one that exists is not an error.

    Args:
        payload: The room's name.
        response: The answer, whose status is 200 when the room was
            already there and 201 when this call made it.
        main: The main room's store.
        registry: The other rooms.
        files: The file store, to say where the room's files go.

    Returns:
        The room, as a listing shows it.

    Raises:
        HTTPException: 422 for a name that cannot be a directory name,
            or that is kept for an organisation's files.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> store = FileStore(Path("/nonexistent"))
        >>> made = room_create(
        ...     RoomName(name="sketches"), Response(), MessageStore(), RoomRegistry(), store
        ... )
        >>> asyncio.run(made).name
        'sketches'
    """
    try:
        store, made = registry.room_create(payload.name)
    except RoomReservedError as error:
        if payload.name != MAIN_ROOM_NAME:
            raise HTTPException(history.NAME_REFUSED_STATUS, str(error)) from error
        store, made = main, False
    except RoomNameError as error:
        raise HTTPException(history.NAME_REFUSED_STATUS, str(error)) from error
    if not made:
        response.status_code = status.HTTP_200_OK
    return _info_build(await room_summarize(payload.name, store), files)


@router.get(
    "/{room}/messages",
    response_model=list[Message],
    dependencies=[Depends(message_verify("messages:read"))],
)
async def messages_list(store: MessageStore = Depends(room_resolve)) -> list[Message]:
    """List a room's messages, oldest first.

    Args:
        store: The room's store.

    Returns:
        Every message in the room.

    Example:
        >>> import asyncio
        >>> asyncio.run(messages_list(MessageStore()))
        []
    """
    return await store.message_list()


@router.post("/{room}/messages", response_model=Message, status_code=status.HTTP_201_CREATED)
async def message_post(
    payload: MessageCreate,
    store: MessageStore = Depends(room_resolve),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> Message:
    """Post a message to a room.

    Args:
        payload: Submission payload.
        store: The room's store.
        doorbell: Rung for a post in any room, when configured.
        grant: None for the service token; for a paired agent, its
            grant, whose agent name replaces whatever author was sent.

    Returns:
        The stored message.

    Example:
        >>> import asyncio
        >>> posting = message_post(MessageCreate(content="hi"), MessageStore(), Doorbell(), None)
        >>> asyncio.run(posting).content
        'hi'
    """
    if grant is not None:
        payload = payload.model_copy(update={"author": grant.agent})
    message: Message = await store.message_post(payload)
    doorbell.message_notice(message)
    return message


@router.post(
    "/{room}/save",
    response_model=RoomRecord,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(message_verify("rooms:manage"))],
)
async def room_save(payload: RoomName, store: MessageStore = Depends(room_resolve)) -> RoomRecord:
    """Save a room as it stands under a name. As ``POST /room/save``, for any room.

    Args:
        payload: The name to save under.
        store: The room's store.

    Returns:
        The saved room's record.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> store = MessageStore(Path(tempfile.mkdtemp()))
        >>> asyncio.run(room_save(RoomName(name="demo"), store)).name
        'demo'
    """
    return await history.room_save(payload, store)


@router.get(
    "/{room}/saved", response_model=list[RoomRecord], dependencies=[Depends(message_verify("rooms:manage"))]
)
async def saved_list(store: MessageStore = Depends(room_resolve)) -> list[RoomRecord]:
    """List a room's saved copies and archives. As ``GET /room/saved``, for any room.

    Args:
        store: The room's store.

    Returns:
        One record for each, newest first.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> asyncio.run(saved_list(MessageStore(Path(tempfile.mkdtemp()))))
        []
    """
    return await history.rooms_list(store)


@router.post(
    "/{room}/restore", response_model=RoomRestored, dependencies=[Depends(message_verify("rooms:manage"))]
)
async def room_restore(
    payload: RoomName, store: MessageStore = Depends(room_resolve)
) -> RoomRestored:
    """Bring back one of a room's saved copies or archives. As ``POST /room/restore``.

    A room restores only from its own history; one room's saved copy
    cannot be put into another.

    Args:
        payload: The name of a saved copy or an archive of this room.
        store: The room's store.

    Returns:
        How many messages the room now holds, and where the replaced
        contents went.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> store = MessageStore(Path(tempfile.mkdtemp()))
        >>> _ = asyncio.run(room_save(RoomName(name="demo"), store))
        >>> asyncio.run(room_restore(RoomName(name="demo"), store)).restored
        0
    """
    return await history.room_restore(payload, store)


@router.post("/{room}/clear", response_model=RoomCleared, dependencies=[Depends(message_verify("rooms:manage"))])
async def room_clear(store: MessageStore = Depends(room_resolve)) -> RoomCleared:
    """Empty a room into its archive. As ``POST /room/clear``, for any room.

    Args:
        store: The room's store.

    Returns:
        How many messages the room held, and the archive's name.

    Example:
        >>> import asyncio
        >>> asyncio.run(room_clear(MessageStore())).cleared
        0
    """
    return await history.room_clear(store)


TIMER_SETTER_DEFAULT: str = "admin"


TOPIC_AUTHOR: str = "topic"


async def _topic_announce(store: MessageStore, doorbell: Doorbell, said: str) -> None:
    """Say in a room that its topic changed, so that all who read the room learn of it.

    Args:
        store: The room's store.
        doorbell: Rung as for any line.
        said: The line, without the marker.
    """
    line: Message = await store.message_post(
        MessageCreate(content=SPARK_MARKER + said, author=TOPIC_AUTHOR)
    )
    doorbell.message_notice(line)


@router.get(
    "/{room}/topic", response_model=RoomTopic, dependencies=[Depends(message_verify("messages:read"))]
)
async def topic_get(room: str, store: MessageStore = Depends(room_resolve)) -> RoomTopic:
    """Say what a room is for.

    Args:
        room: The room's name, from the path.
        store: The room's store.

    Returns:
        The room's topic; empty if none is set.

    Example:
        >>> import asyncio
        >>> asyncio.run(topic_get("main", MessageStore())).topic
        ''
    """
    return RoomTopic(room=room, topic=store.topic)


@router.put("/{room}/topic", response_model=RoomTopic)
async def topic_set(
    room: str,
    payload: RoomTopicSet,
    store: MessageStore = Depends(room_resolve),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant | None = Depends(message_verify("rooms:manage")),
) -> RoomTopic:
    """Set what a room is for, and say so in the room.

    The topic is one line that stands at the head of the room for
    whoever arrives, as a channel's topic does in IRC (Oikarinen and
    Reed, 1993). The change is also said in the room, under the name
    ``topic``, so those who follow the feed learn of it.

    Args:
        room: The room's name, from the path.
        payload: The topic.
        store: The room's store.
        doorbell: Rung for the line that announces the change.
        grant: None for the service token; for a paired agent, its
            grant, whose agent name is given as the setter.

    Returns:
        The topic as kept.

    Raises:
        HTTPException: 400 when the text is empty once trimmed, in which
            case the topic is left as it was.

    Example:
        >>> import asyncio
        >>> body = RoomTopicSet(text="plan the demo")
        >>> asyncio.run(topic_set("main", body, MessageStore(), Doorbell(), None)).topic
        'plan the demo'
    """
    setter: str = grant.agent if grant is not None else payload.setBy or TIMER_SETTER_DEFAULT
    if not payload.text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A topic needs some text.")
    try:
        topic: str = await store.topic_set(payload.text)
    except ValueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    await _topic_announce(store, doorbell, f"{setter} set the topic: {topic}")
    return RoomTopic(room=room, topic=topic)


@router.delete("/{room}/topic", response_model=RoomTopic)
async def topic_drop(
    room: str,
    store: MessageStore = Depends(room_resolve),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant | None = Depends(message_verify("rooms:manage")),
    setBy: str | None = Query(default=None, alias="set_by", pattern=AGENT_PATTERN),
) -> RoomTopic:
    """Clear a room's topic, and say so in the room if it had one.

    Args:
        room: The room's name, from the path.
        store: The room's store.
        doorbell: Rung for the line that announces the change.
        grant: None for the service token; the grant of a paired agent.
        setBy: Who is clearing it, for the holder of the service token
            to say; a paired agent's own name is used whatever is sent.

    Returns:
        The room with no topic.

    Example:
        >>> import asyncio
        >>> asyncio.run(topic_drop("main", MessageStore(), Doorbell(), None, None)).topic
        ''
    """
    had: str = store.topic
    await store.topic_set("")
    if had:
        setter: str = grant.agent if grant is not None else setBy or TIMER_SETTER_DEFAULT
        await _topic_announce(store, doorbell, f"{setter} cleared the topic.")
    return RoomTopic(room=room, topic="")


def timerInfo_build(room: str, timer: RoomTimer | None) -> RoomTimerInfo:
    """Describe a room's timer for the wire.

    Args:
        room: The room.
        timer: Its timer, or None if it has none.

    Returns:
        The description; ``active`` false and the rest empty for no timer.

    Example:
        >>> timerInfo_build("main", None).active
        False
    """
    if timer is None:
        return RoomTimerInfo(room=room, active=False)
    return RoomTimerInfo(
        room=room,
        active=True,
        seconds=timer.seconds,
        text=timer.text,
        setBy=timer.setBy,
        limit=timer.limit,
        unanswered=timer.unanswered,
        nextAt=timer.quietSince + timedelta(seconds=timer.seconds),
    )


@router.put("/{room}/timer", response_model=RoomTimerInfo)
async def timer_set(
    room: str,
    payload: RoomTimerSet,
    store: MessageStore = Depends(room_resolve),
    timers: RoomTimers = Depends(room_timers_get),
    grant: Grant | None = Depends(message_verify("rooms:manage")),
) -> RoomTimerInfo:
    """Set a room's timer, in place of any it had.

    Whenever nobody has spoken in the room for ``seconds``, the server
    says ``text`` there under the name ``timer``. It stops after ``limit``
    nudges in a row that nobody answers, or when the server restarts.
    With no ``text`` the timer speaks of the room's topic, as it stands
    when each nudge is given.

    Args:
        room: The room's name, from the path.
        payload: The silence, the line and the limit.
        store: The room's store, for its topic; an unknown room is a 404.
        timers: The timers of every room.
        grant: None for the service token; for a paired agent, its
            grant, whose agent name is recorded as the setter.

    Returns:
        The timer now running.

    Raises:
        HTTPException: 400 when there is no text and the room has no topic.

    Example:
        >>> import asyncio
        >>> body = RoomTimerSet(seconds=300, text="anyone?")
        >>> asyncio.run(timer_set("main", body, MessageStore(), RoomTimers(), None)).setBy
        'admin'
    """
    if not payload.text.strip() and not store.topic:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Give the timer a line to say, or set the room's topic first.",
        )
    setter: str = grant.agent if grant is not None else payload.setBy or TIMER_SETTER_DEFAULT
    timer: RoomTimer = timers.timer_set(room, payload.seconds, payload.text, setter, payload.limit)
    return timerInfo_build(room, timer)


@router.get(
    "/{room}/timer",
    response_model=RoomTimerInfo,
    dependencies=[Depends(message_verify("messages:read"))],
)
async def timer_get(
    room: str,
    _store: MessageStore = Depends(room_resolve),
    timers: RoomTimers = Depends(room_timers_get),
) -> RoomTimerInfo:
    """Say whether a room has a timer, and what it is.

    Args:
        room: The room's name, from the path.
        _store: The room's store; asked for so that an unknown room is a 404.
        timers: The timers of every room.

    Returns:
        The timer, or ``active`` false.

    Example:
        >>> import asyncio
        >>> asyncio.run(timer_get("main", MessageStore(), RoomTimers())).active
        False
    """
    return timerInfo_build(room, timers.timer_get(room))


@router.delete(
    "/{room}/timer",
    response_model=RoomTimerInfo,
    dependencies=[Depends(message_verify("rooms:manage"))],
)
async def timer_drop(
    room: str,
    _store: MessageStore = Depends(room_resolve),
    timers: RoomTimers = Depends(room_timers_get),
) -> RoomTimerInfo:
    """Stop a room's timer. Stopping a room that has none is not an error.

    Args:
        room: The room's name, from the path.
        _store: The room's store; asked for so that an unknown room is a 404.
        timers: The timers of every room.

    Returns:
        The room with no timer.

    Example:
        >>> import asyncio
        >>> asyncio.run(timer_drop("main", MessageStore(), RoomTimers())).active
        False
    """
    timers.timer_drop(room)
    return timerInfo_build(room, None)
