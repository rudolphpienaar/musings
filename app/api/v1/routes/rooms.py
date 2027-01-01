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

import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status

from app.api.v1.routes import room as history
from app.api.v1.routes.pairing import userName_checkIsValid
from app.core.config import settings_get
from app.core.security import (
    admin_verify,
    caller_resolve,
    grant_checkIsAdmin,
    grant_checkIsOwner,
    message_verify,
)
from app.models.message import Message, MessageCreate
from app.models.pairing import AGENT_FILE_SCOPES, AGENT_PATTERN, AGENT_SCOPES, USER_PATTERN
from app.models.room import (
    RoomCleared,
    RoomFeed,
    AgentAdmit,
    AgentRooms,
    OrgAgent,
    OrgInfo,
    OrgRing,
    RingSet,
    RoomInfo,
    RoomMove,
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
from app.services.org_rings import (
    LineRinger,
    OrgRings,
    Ring,
    RingError,
    RingKind,
    lineRinger_get,
    org_rings_get,
)
from client.spark import SPARK_MARKER
from app.services.message_store import (
    MAIN_ROOM_NAME,
    MessageStore,
    RoomNameError,
    message_store_get,
)
from app.services.pairing_store import (
    Grant,
    PairingApprovedError,
    PairingMismatchError,
    PairingStore,
    PairingUnknownError,
    pairing_store_get,
)
from app.services.room_timers import RoomTimer, RoomTimers, room_timers_get
from app.services.room_registry import (
    RoomAmbiguousError,
    RoomLimitError,
    RoomRef,
    RoomRegistry,
    RoomReservedError,
    RoomSummary,
    RoomTakenError,
    address_parse,
    room_registry_get,
    room_summarize,
)

# An agent an owner admits is named as a user could be: no dot, so it is never an address.
AGENT_NAME: re.Pattern[str] = re.compile(USER_PATTERN)

FEED_LIMIT_DEFAULT: int = 200
FEED_LIMIT_MAX: int = 500

# The room routes are written once and served twice: under /rooms, where a room is named
# alone, and under /orgs/{org}/rooms, where its organisation is named too.
roomRouter = APIRouter()
router = APIRouter()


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
        filesHome="" if files is None else files.roomHome_find(summary.org, summary.name),
        org=summary.org,
    )


def confine_read(caller: Grant | None) -> str | None:
    """Say which organisation a caller is confined to.

    Args:
        caller: None for the service token; the grant of a paired agent.

    Returns:
        The organisation, or None for a caller that sees them all.

    Example:
        >>> confine_read(None) is None
        True
    """
    return None if caller is None else caller.home


def held_read(caller: Grant | None) -> list[str] | None:
    """Say which rooms of its organisation a caller is held to.

    Args:
        caller: None for the service token; the grant of a paired agent.

    Returns:
        The rooms, or None for a caller held to none in particular.

    Example:
        >>> held_read(None) is None
        True
    """
    return None if caller is None else caller.rooms


def org_check(org: str | None, confine: str | None, registry: RoomRegistry) -> str | None:
    """Settle which organisation a request is about.

    Args:
        org: The organisation the request named, or None.
        confine: The organisation the caller is confined to, or None.
        registry: The rooms, which know the organisations there are.

    Returns:
        The one organisation to look in, or None for all of them: the
        caller's own if it is confined, otherwise the one named.

    Raises:
        HTTPException: 404 when the organisation named is not there, or
            is not the one the caller is confined to.

    Example:
        >>> org_check(None, "reza", RoomRegistry()), org_check("musings", None, RoomRegistry())
        ('reza', 'musings')
    """
    if confine is not None and org not in (None, confine):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    only: str | None = confine or org
    if org is not None and org not in registry.orgs:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No organisation is named {org!r}.")
    return only


def room_locate(
    name: str,
    org: str | None,
    confine: str | None,
    main: MessageStore,
    registry: RoomRegistry,
    held: list[str] | None = None,
) -> MessageStore:
    """Find the store behind a room's name.

    Args:
        name: The room's name.
        org: The organisation it was named with, or None for the name alone.
        confine: The organisation the caller is confined to, or None. A
            confined caller's rooms are looked for there and nowhere else.
        main: The main room's store.
        registry: The other rooms.
        held: The rooms of its organisation the caller is held to, or
            None for all of them. Any other room is as if not there.

    Returns:
        The room's store.

    Raises:
        HTTPException: 404 when there is no such room, or it is not in
            the caller's organisation or among the rooms it is held to;
            409 when the name alone could mean rooms of more than one
            organisation.

    Example:
        >>> main = MessageStore()
        >>> room_locate("main", None, None, main, RoomRegistry()) is main
        True
    """
    missing = HTTPException(status.HTTP_404_NOT_FOUND, f"No room is named {name!r}.")
    if confine is not None and org not in (None, confine):
        raise missing
    if held is not None and name not in held:
        raise missing
    where: str | None = confine or org
    if name == MAIN_ROOM_NAME:
        if where in (None, registry.house):
            return main
        raise missing
    try:
        ref: RoomRef | None = registry.room_find(name, where)
    except RoomAmbiguousError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    if ref is None:
        raise missing
    return registry.rooms[ref]


def room_resolve(
    room: str,
    org: str | None = None,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    caller: Grant | None = Depends(caller_resolve),
) -> MessageStore:
    """Find the store behind a room name in a path (FastAPI dependency).

    Every route of one room finds it through here, which is what holds a
    confined grant to the rooms of its own organisation.

    Args:
        room: The name from the path.
        org: The organisation from the path, under ``/orgs/{org}``; None
            under ``/rooms``, where the room is named alone.
        main: The main room's store.
        registry: The other rooms.
        caller: None for the service token; the grant of a paired agent.

    Returns:
        The room's store.

    Raises:
        HTTPException: 404 when there is no room of that name, or it is
            not one this caller may see; 409 when the name alone could
            mean rooms of more than one organisation.

    Example:
        >>> main = MessageStore()
        >>> room_resolve("main", None, main, RoomRegistry(), None) is main
        True
    """
    return room_locate(room, org, confine_read(caller), main, registry, held_read(caller))


def address_read(store: MessageStore) -> str:
    """Give the one word a room is known by, which its timer is kept under.

    Args:
        store: The room's store.

    Returns:
        The name alone for a room of the server's organisation and for
        a user's own room; ``ORG/NAME`` for any other.

    Example:
        >>> address_read(MessageStore())
        'main'
    """
    return RoomRef(store.org, store.roomName).address


@roomRouter.get("", response_model=list[RoomInfo])
async def rooms_list(
    org: str | None = None,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
    files: FileStore = Depends(file_store_get),
) -> list[RoomInfo]:
    """List the rooms: the main one first, then the server's own, then each organisation's.

    Args:
        org: The organisation whose rooms to list, under
            ``/orgs/{org}/rooms``; None, under ``/rooms``, lists every
            room the caller may see.
        main: The main room's store.
        registry: The other rooms.
        grant: None for the service token; the grant of a paired agent.
            One confined to an organisation is told of its rooms only.
        files: The file store, to say where each room's files go.

    Returns:
        Each room's name and organisation, how many messages it holds,
        when the newest was posted, its topic, and the folder its files
        are saved under.

    Raises:
        HTTPException: 404 for an organisation that is not there, or is
            not this caller's.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> store = FileStore(Path("/nonexistent"))
        >>> listing = rooms_list(None, MessageStore(), RoomRegistry(), None, store)
        >>> [info.name for info in asyncio.run(listing)]
        ['main']
    """
    only: str | None = org_check(org, confine_read(grant), registry)
    summaries: list[RoomSummary] = []
    if only in (None, registry.house):
        summaries.append(await room_summarize(MAIN_ROOM_NAME, main))
    held: list[str] | None = held_read(grant)
    for ref in registry.refs_list(only):
        if held is None or ref.name in held:
            summaries.append(await room_summarize(ref.name, registry.rooms[ref]))
    return [_info_build(summary, files) for summary in summaries]


@roomRouter.get("/feed", response_model=RoomFeed)
async def feed_read(
    org: str | None = None,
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
        org: The organisation to read, under ``/orgs/{org}/rooms/feed``;
            None, under ``/rooms/feed``, reads every one the caller may.
        after: The largest number already seen; 0 reads from the start.
        rooms: Rooms separated by commas, to read only those, each a
            name or ``ORG/NAME``; None reads every room.
        limit: The most messages to return.
        main: The main room's store.
        registry: The other rooms.
        grant: None for the service token; the grant of a paired agent.
            For one confined to an organisation, every room is every
            room of that organisation.

    Returns:
        The messages after that number, oldest first, at most ``limit``,
        with the number to send next time and whether more are waiting.

    Raises:
        HTTPException: 404 when a named room does not exist, or is not
            one this grant may read.

    Example:
        >>> import asyncio
        >>> feed = asyncio.run(feed_read(None, 0, None, 200, MessageStore(), RoomRegistry(), None))
        >>> feed.messages, feed.more
        ([], False)
    """
    confine: str | None = confine_read(grant)
    only: str | None = org_check(org, confine, registry)
    held: list[str] | None = held_read(grant)
    stores: list[MessageStore] = []
    if rooms is None:
        if only in (None, registry.house):
            stores.append(main)
        stores.extend(
            registry.rooms[ref]
            for ref in registry.refs_list(only)
            if held is None or ref.name in held
        )
    else:
        for address in (each.strip() for each in rooms.split(",")):
            asked = address_parse(address)
            if asked.name:
                stores.append(
                    room_locate(asked.name, asked.org or org, confine, main, registry, held)
                )
    cursorKnown: bool = after <= main.sequence.last
    floor: int = after if cursorKnown else 0
    waiting: list[Message] = []
    for store in {id(each): each for each in stores}.values():
        waiting.extend(message for message in await store.message_list() if message.seq > floor)
    waiting.sort(key=lambda message: message.seq)
    page: list[Message] = waiting[:limit]
    return RoomFeed(
        messages=page,
        cursor=page[-1].seq if page else floor,
        more=len(waiting) > len(page),
        cursorKnown=cursorKnown,
    )


@roomRouter.post("", response_model=RoomInfo, status_code=status.HTTP_201_CREATED)
async def room_create(
    payload: RoomName,
    response: Response,
    org: str | None = None,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
    grant: Grant | None = Depends(message_verify("rooms:manage", owner=True)),
) -> RoomInfo:
    """Make a room. Asking for one that exists is not an error.

    Under ``/rooms`` the room is made in the caller's own organisation:
    a user's, for a grant confined to one, and the server's for any
    other caller. Under ``/orgs/{org}/rooms`` it is made in the
    organisation named. A grant confined to an organisation makes rooms
    there only if it owns it, and an owner needs no scope for it beyond
    the one for posting.

    Args:
        payload: The room's name.
        response: The answer, whose status is 200 when the room was
            already there and 201 when this call made it.
        org: The organisation from the path, or None under ``/rooms``.
        main: The main room's store.
        registry: The other rooms.
        files: The file store, to say where the room's files go.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The room, as a listing shows it.

    Raises:
        HTTPException: 422 for a name that cannot be a directory name,
            or that is kept for an organisation's files; 403 for a
            confined grant that does not own its organisation, and for
            any other grant asking for a room in an organisation that
            is not the server's own; 404 for
            an organisation that is not there; 409 when the organisation
            has as many rooms as it may, or the name alone already means
            another room.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> store = FileStore(Path("/nonexistent"))
        >>> made = room_create(
        ...     RoomName(name="sketches"), Response(), None, MessageStore(), RoomRegistry(), store, None
        ... )
        >>> asyncio.run(made).name
        'sketches'
    """
    confine: str | None = confine_read(grant)
    where: str | None = org_check(org, confine, registry)
    if confine is not None and not grant_checkIsOwner(grant):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This grant may not make rooms.")
    isHouse: bool = where in (None, registry.house)
    if not grant_checkIsAdmin(grant) and confine is None and not isHouse:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Only the owner of the organisation {where!r} may make rooms in it.",
        )
    try:
        store, made = registry.room_create(
            payload.name, where, None if isHouse else settings_get().orgRoomsMax
        )
    except RoomReservedError as error:
        if payload.name != MAIN_ROOM_NAME or not isHouse:
            raise HTTPException(history.NAME_REFUSED_STATUS, str(error)) from error
        store, made = main, False
    except RoomNameError as error:
        raise HTTPException(history.NAME_REFUSED_STATUS, str(error)) from error
    except (RoomLimitError, RoomTakenError, RoomAmbiguousError) as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    if not made:
        response.status_code = status.HTTP_200_OK
    return _info_build(await room_summarize(payload.name, store), files)


@roomRouter.get(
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


@roomRouter.post("/{room}/messages", response_model=Message, status_code=status.HTTP_201_CREATED)
async def message_post(
    payload: MessageCreate,
    store: MessageStore = Depends(room_resolve),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
    ring: LineRinger = Depends(lineRinger_get),
) -> Message:
    """Post a message to a room.

    Args:
        payload: Submission payload.
        store: The room's store.
        doorbell: Rung for a post in any room, when configured.
        grant: None for the service token; for a paired agent, its
            grant, whose agent name replaces whatever author was sent.
        ring: Rings whoever the line names, where the organisation's
            owner has set a ring for them.

    Returns:
        The stored message.

    Example:
        >>> import asyncio
        >>> posting = message_post(
        ...     MessageCreate(content="hi"), MessageStore(), Doorbell(), None, lambda message: None
        ... )
        >>> asyncio.run(posting).content
        'hi'
    """
    if grant is not None:
        payload = payload.model_copy(update={"author": grant.agent})
    message: Message = await store.message_post(payload)
    doorbell.message_notice(message)
    ring(message)
    return message


@roomRouter.post(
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


@roomRouter.get(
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


@roomRouter.post(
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


@roomRouter.post("/{room}/clear", response_model=RoomCleared, dependencies=[Depends(message_verify("rooms:manage"))])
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


@roomRouter.get(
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


@roomRouter.put("/{room}/topic", response_model=RoomTopic)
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


@roomRouter.delete("/{room}/topic", response_model=RoomTopic)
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


@roomRouter.put("/{room}/timer", response_model=RoomTimerInfo)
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
    timer: RoomTimer = timers.timer_set(
        address_read(store), payload.seconds, payload.text, setter, payload.limit
    )
    return timerInfo_build(room, timer)


@roomRouter.get(
    "/{room}/timer",
    response_model=RoomTimerInfo,
    dependencies=[Depends(message_verify("messages:read"))],
)
async def timer_get(
    room: str,
    store: MessageStore = Depends(room_resolve),
    timers: RoomTimers = Depends(room_timers_get),
) -> RoomTimerInfo:
    """Say whether a room has a timer, and what it is.

    Args:
        room: The room's name, from the path.
        store: The room's store; an unknown room is a 404.
        timers: The timers of every room.

    Returns:
        The timer, or ``active`` false.

    Example:
        >>> import asyncio
        >>> asyncio.run(timer_get("main", MessageStore(), RoomTimers())).active
        False
    """
    return timerInfo_build(room, timers.timer_get(address_read(store)))


@roomRouter.delete(
    "/{room}/timer",
    response_model=RoomTimerInfo,
    dependencies=[Depends(message_verify("rooms:manage"))],
)
async def timer_drop(
    room: str,
    store: MessageStore = Depends(room_resolve),
    timers: RoomTimers = Depends(room_timers_get),
) -> RoomTimerInfo:
    """Stop a room's timer. Stopping a room that has none is not an error.

    Args:
        room: The room's name, from the path.
        store: The room's store; an unknown room is a 404.
        timers: The timers of every room.

    Returns:
        The room with no timer.

    Example:
        >>> import asyncio
        >>> asyncio.run(timer_drop("main", MessageStore(), RoomTimers())).active
        False
    """
    timers.timer_drop(address_read(store))
    return timerInfo_build(room, None)


def address_resolve(
    address: str, main: MessageStore, registry: RoomRegistry, confine: str | None = None
) -> MessageStore:
    """Find the store behind a room written as one word.

    This is for a caller that names a room in a body or an argument and
    not in a path, as the connector's tools do.

    Args:
        address: The room's name, or ``ORG/NAME``.
        main: The main room's store.
        registry: The other rooms.
        confine: The organisation the caller is confined to, or None.

    Returns:
        The room's store.

    Raises:
        HTTPException: As ``room_locate``.

    Example:
        >>> main = MessageStore()
        >>> address_resolve("main", main, RoomRegistry()) is main
        True
    """
    asked = address_parse(address)
    return room_locate(asked.name, asked.org, confine, main, registry)


def _org_describe(name: str, registry: RoomRegistry, files: FileStore, grant: Grant | None) -> OrgInfo:
    """Describe one organisation for the wire.

    Args:
        name: The organisation.
        registry: The rooms, to count its own.
        files: The file store, to say where its files go.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The organisation as a listing shows it.
    """
    isHouse: bool = name == registry.house
    return OrgInfo(
        name=name,
        house=isHouse,
        # The main room is the server's own and is not among the registry's.
        roomCount=len(registry.refs_list(name)) + (1 if isHouse else 0),
        filesHome=files.orgFolder_find(name),
        mine=grant_checkIsAdmin(grant) or (grant_checkIsOwner(grant) and grant.home == name),
    )


@router.get("/orgs", response_model=list[OrgInfo])
async def orgs_list(
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
) -> list[OrgInfo]:
    """List the organisations, the server's own first and the rest by name.

    Args:
        registry: The rooms, which know the organisations there are.
        files: The file store, to say where each one's files go.
        grant: None for the service token; the grant of a paired agent.
            One confined to an organisation is told of that one only.

    Returns:
        Each organisation's name, whether it is the server's own, how
        many rooms it holds, where its files go, and whether the caller
        may make rooms in it.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> listing = orgs_list(RoomRegistry(), FileStore(Path("/nonexistent")), None)
        >>> [(org.name, org.house, org.roomCount) for org in asyncio.run(listing)]
        [('musings', True, 1)]
    """
    confine: str | None = confine_read(grant)
    names: list[str] = sorted(registry.orgs, key=lambda name: (name != registry.house, name))
    return [
        _org_describe(name, registry, files, grant) for name in names if confine in (None, name)
    ]


@router.post(
    "/orgs",
    response_model=OrgInfo,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(admin_verify)],
)
async def org_create(
    payload: RoomName,
    response: Response,
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
) -> OrgInfo:
    """Administrator: make an organisation. Asking for one that exists is not an error.

    An organisation made here has no owner but the holder of the service
    token. A user's organisation is made when the user is, by approving
    a pairing.

    Args:
        payload: The organisation's name.
        response: The answer, whose status is 200 when the organisation
            was already there and 201 when this call made it.
        registry: The rooms, which know the organisations there are.
        files: The file store, for the organisation's folder of files.

    Returns:
        The organisation, as a listing shows it.

    Raises:
        HTTPException: 422 for a name an organisation cannot have.

    Example:
        >>> import asyncio, tempfile
        >>> from pathlib import Path
        >>> store = FileStore(Path(tempfile.mkdtemp()))
        >>> made = org_create(RoomName(name="films"), Response(), RoomRegistry(), store)
        >>> asyncio.run(made).filesHome
        'users/films'
    """
    if payload.name != registry.house and not userName_checkIsValid(payload.name):
        raise HTTPException(
            history.NAME_REFUSED_STATUS, f"No organisation can be named {payload.name!r}."
        )
    if not registry.org_create(payload.name):
        response.status_code = status.HTTP_200_OK
    if payload.name != registry.house:
        files.userFolder_make(payload.name)
    return _org_describe(payload.name, registry, files, None)


@router.post(
    "/orgs/{org}/rooms/{room}/move",
    response_model=RoomInfo,
    dependencies=[Depends(admin_verify)],
)
async def room_move(
    org: str,
    room: str,
    payload: RoomMove,
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
    timers: RoomTimers = Depends(room_timers_get),
) -> RoomInfo:
    """Administrator: move a room to another organisation, with all that was said in it.

    The room keeps its name, its messages, its saved copies, its topic
    and its timer. Files saved through it before the move stay where
    they are, since files are an organisation's and not a room's; files
    saved through it afterwards go to the organisation it is now in.

    Args:
        org: The organisation the room is in.
        room: The room's name.
        payload: The organisation to move it to.
        registry: The rooms.
        files: The file store, to say where the room's files now go.
        timers: The timers, so that the room's follows it.

    Returns:
        The room as a listing now shows it.

    Raises:
        HTTPException: 404 when there is no such room or no such
            organisation; 409 when the organisation has a room of that
            name, or the name alone would then mean two rooms; 422 for
            the main room, which does not move.

    Example:
        >>> import asyncio
        >>> from pathlib import Path
        >>> registry = RoomRegistry()
        >>> made = registry.room_create("dharma"), registry.org_create("films")
        >>> moved = room_move(
        ...     "musings", "dharma", RoomMove(to="films"), registry,
        ...     FileStore(Path("/nonexistent")), RoomTimers(),
        ... )
        >>> asyncio.run(moved).org
        'films'
    """
    if room == MAIN_ROOM_NAME:
        raise HTTPException(history.NAME_REFUSED_STATUS, "The main room does not move.")
    ref = RoomRef(org, room)
    if ref not in registry.rooms:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No room is named {room!r}.")
    if payload.to not in registry.orgs:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"No organisation is named {payload.to!r}."
        )
    try:
        moved: RoomRef = await registry.room_move(ref, payload.to)
    except RoomTakenError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    timers.timer_move(ref.address, moved.address)
    return _info_build(await room_summarize(room, registry.rooms[moved]), files)


def owner_require(org: str, grant: Grant | None, registry: RoomRegistry) -> str:
    """Let through only one who may say who is in an organisation.

    Args:
        org: The organisation, from the path.
        grant: None for the service token; the grant of a paired agent.
        registry: The rooms, which know the organisations there are.

    Returns:
        The name to record as having acted: the grant's agent, or
        ``admin`` for the holder of the service token.

    Raises:
        HTTPException: 404 when the organisation is not there or is not
            the caller's; 403 for a caller that is neither its owner nor
            an administrator, and for the server's own organisation,
            whose agents the administrator approves.

    Example:
        >>> registry = RoomRegistry()
        >>> registry.org_create("reza")
        True
        >>> owner_require("reza", None, registry)
        'admin'
    """
    org_check(org, confine_read(grant), registry)
    if org == registry.house:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Agents of the server's own organisation are approved by its administrator.",
        )
    isOwner: bool = grant_checkIsOwner(grant) and grant is not None and grant.home == org
    if not (isOwner or grant_checkIsAdmin(grant)):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"Only the owner of the organisation {org!r} may do that."
        )
    return TIMER_SETTER_DEFAULT if grant is None else grant.agent


@router.post("/orgs/{org}/admit", response_model=OrgAgent, status_code=status.HTTP_201_CREATED)
async def agent_admit(
    org: str,
    payload: AgentAdmit,
    registry: RoomRegistry = Depends(room_registry_get),
    store: PairingStore = Depends(pairing_store_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> OrgAgent:
    """Let an agent into an organisation, as its owner.

    The agent pairs as any device does and shows a code. The owner gives
    the code here with the agent's name. The grant the agent then
    collects is confined to the organisation, and to the rooms named if
    any are. It reads and posts, and reads and writes the organisation's
    files if the owner says so and it asked to. It never manages rooms,
    makes them, or admits others.

    Args:
        org: The organisation, from the path.
        payload: The code, the agent's name, and what to hold it to.
        registry: The rooms, to check those named are there.
        store: Pairing store.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The agent as admitted. It has no grant to dismiss until its
        device collects one.

    Raises:
        HTTPException: 403 for a caller that is not the owner or an
            administrator; 404 for an unknown organisation, room or
            code; 409 for a code approved already; 400 when the name is
            in use elsewhere, is not the one the device asked under, or
            the organisation has as many agents as it may.
    """
    admitter: str = owner_require(org, grant, registry)
    for room in payload.rooms or []:
        if registry.room_find(room, org) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No room is named {room!r}.")
    offered = frozenset({*AGENT_SCOPES, *(AGENT_FILE_SCOPES if payload.files else ())})
    if payload.agent in registry.orgs or not AGENT_NAME.fullmatch(payload.agent):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"No agent can be admitted as {payload.agent!r}."
        )
    try:
        scopes: list[str] = store.agent_admit(
            payload.userCode,
            payload.agent,
            org,
            offered,
            payload.rooms,
            admitter,
            settings_get().orgAgentsMax,
        )
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except PairingApprovedError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    except PairingMismatchError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    return OrgAgent(
        grantId=None, agent=payload.agent, scopes=scopes, rooms=payload.rooms, admittedBy=admitter
    )


@router.get("/orgs/{org}/agents", response_model=list[OrgAgent])
async def agents_list(
    org: str,
    registry: RoomRegistry = Depends(room_registry_get),
    store: PairingStore = Depends(pairing_store_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
) -> list[OrgAgent]:
    """List the agents admitted to an organisation, for its owner.

    Args:
        org: The organisation, from the path.
        registry: The rooms, which know the organisations there are.
        store: Pairing store.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        Each grant confined to the organisation that is not its owner's
        own, by agent name.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask.
    """
    owner_require(org, grant, registry)
    return [
        OrgAgent(
            grantId=each.grantId,
            agent=each.agent,
            scopes=each.scopes,
            rooms=each.rooms,
            admittedBy=each.admittedBy,
        )
        for each in sorted(store.grants_list(), key=lambda each: (each.agent, each.grantId))
        if each.home == org and each.agent != org
    ]


@router.put("/orgs/{org}/agents/{agent}/rooms", response_model=list[OrgAgent])
async def agent_place(
    org: str,
    agent: str,
    payload: AgentRooms,
    registry: RoomRegistry = Depends(room_registry_get),
    store: PairingStore = Depends(pairing_store_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> list[OrgAgent]:
    """Say again which rooms an admitted agent may be in, as the organisation's owner.

    The agent keeps its grant and its tokens, so it does not pair again.
    The change holds from its next request: a room taken away is gone
    for it at once, and a room given is there.

    Args:
        org: The organisation, from the path.
        agent: The agent, by the name it was admitted under.
        payload: The rooms to hold it to, or none for every room.
        registry: The rooms, to check those named are there.
        store: Pairing store.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The agent's grants as they now stand; more than one if it was
        admitted more than once.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask; 404 for a
            room that is not there, or when the organisation has
            admitted no agent of that name.
    """
    owner_require(org, grant, registry)
    for room in payload.rooms or []:
        if registry.room_find(room, org) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No room is named {room!r}.")
    try:
        placed: list[Grant] = store.agent_place(agent, org, payload.rooms)
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    return [
        OrgAgent(
            grantId=each.grantId,
            agent=each.agent,
            scopes=each.scopes,
            rooms=each.rooms,
            admittedBy=each.admittedBy,
        )
        for each in sorted(placed, key=lambda each: each.grantId)
    ]


RING_TEST_AUTHOR: str = "musings"


def _ring_show(ring: Ring) -> OrgRing:
    """Give a ring as its owner may see it.

    Args:
        ring: The ring.

    Returns:
        The ring, with a web address shown by its host only.
    """
    return OrgRing(
        agent=ring.agent,
        kind=ring.kind,
        target=ring.target_mask(),
        lastAt=ring.last.at if ring.last is not None else None,
        lastFailure=ring.last.failure if ring.last is not None else None,
    )


@router.get("/orgs/{org}/rings", response_model=list[OrgRing])
async def rings_list(
    org: str,
    registry: RoomRegistry = Depends(room_registry_get),
    rings: OrgRings = Depends(org_rings_get),
    grant: Grant | None = Depends(message_verify("messages:read")),
) -> list[OrgRing]:
    """List the rings of an organisation, for its owner.

    Args:
        org: The organisation, from the path.
        registry: The rooms, which know the organisations there are.
        rings: The rings.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        Each ring, by agent and kind, with how its last sending went.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask.
    """
    owner_require(org, grant, registry)
    return [_ring_show(ring) for ring in rings.rings_list(org)]


@router.put("/orgs/{org}/rings/{agent}", response_model=OrgRing)
async def ring_set(
    org: str,
    payload: RingSet,
    agent: str = Path(pattern=AGENT_PATTERN),
    registry: RoomRegistry = Depends(room_registry_get),
    rings: OrgRings = Depends(org_rings_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> OrgRing:
    """Set a ring for an agent, as the organisation's owner.

    The server cannot start an agent that is not listening. A ring is
    the server reaching out when the agent is named in a room of the
    organisation: an email to an address, or a POST to an ``https``
    address. An agent has at most one ring of each kind; setting one
    replaces the one it had.

    Args:
        org: The organisation, from the path.
        payload: The kind of ring, and where it goes.
        agent: Who it calls, by the name they are named under.
        registry: The rooms, which know the organisations there are.
        rings: The rings.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The ring as kept.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask; 422 when the
            target is not one a ring can be sent to, with the reason.
    """
    owner_require(org, grant, registry)
    try:
        return _ring_show(rings.ring_set(org, agent, payload.kind, payload.target))
    except RingError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error)) from error


@router.delete("/orgs/{org}/rings/{agent}", response_model=list[OrgRing])
async def ring_drop(
    org: str,
    agent: str = Path(pattern=AGENT_PATTERN),
    kind: RingKind | None = Query(default=None),
    registry: RoomRegistry = Depends(room_registry_get),
    rings: OrgRings = Depends(org_rings_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> list[OrgRing]:
    """Take away an agent's rings, as the organisation's owner.

    Args:
        org: The organisation, from the path.
        agent: Whose rings.
        kind: The kind to take away; both when not given.
        registry: The rooms, which know the organisations there are.
        rings: The rings.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The rings taken away.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask; 404 when the
            agent has no such ring.
    """
    owner_require(org, grant, registry)
    gone: list[Ring] = rings.ring_drop(org, agent, kind)
    if not gone:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such ring.")
    return [_ring_show(ring) for ring in gone]


@router.post("/orgs/{org}/rings/{agent}/test", response_model=list[OrgRing])
async def ring_test(
    org: str,
    agent: str = Path(pattern=AGENT_PATTERN),
    registry: RoomRegistry = Depends(room_registry_get),
    rings: OrgRings = Depends(org_rings_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> list[OrgRing]:
    """Send an agent's rings now, so its owner learns whether they arrive.

    Nothing is said in any room. What is sent says it is a trial. It
    counts against the organisation's day as any ring does.

    Args:
        org: The organisation, from the path.
        agent: Whose rings.
        registry: The rooms, which know the organisations there are.
        rings: The rings.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The agent's rings, each with how this sending went.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask; 404 when the
            agent has no ring.
    """
    owner_require(org, grant, registry)
    held: list[Ring] = [ring for ring in rings.rings_list(org) if ring.agent == agent]
    if not held:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such ring.")
    trial = Message(
        messageId="ring-test",
        content=f"@{agent} this is a trial of your ring, sent by the owner of {org}. Nothing was said in a room.",
        author=RING_TEST_AUTHOR,
        createdAt=datetime.now(timezone.utc),
        room=org,
        org=org,
    )
    for ring in held:
        await rings.ring_run(ring, trial, isTest=True)
    return [_ring_show(ring) for ring in held]


@router.delete("/orgs/{org}/agents/{grantId}", response_model=OrgAgent)
async def agent_dismiss(
    org: str,
    grantId: str,
    registry: RoomRegistry = Depends(room_registry_get),
    store: PairingStore = Depends(pairing_store_get),
    grant: Grant | None = Depends(message_verify("messages:post")),
) -> OrgAgent:
    """Dismiss an agent from an organisation: its grant stops working at once.

    Args:
        org: The organisation, from the path.
        grantId: The grant to end, from the listing.
        registry: The rooms, which know the organisations there are.
        store: Pairing store.
        grant: None for the service token; the grant of a paired agent.

    Returns:
        The agent that was dismissed.

    Raises:
        HTTPException: As ``agent_admit`` for who may ask; 404 when the
            organisation has no such agent. The owner's own grant is
            not an agent's and cannot be ended here.
    """
    owner_require(org, grant, registry)
    found: Grant | None = next(
        (
            each
            for each in store.grants_list()
            if each.grantId == grantId and each.home == org and each.agent != org
        ),
        None,
    )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent.")
    store.grant_revoke(grantId)
    return OrgAgent(
        grantId=found.grantId,
        agent=found.agent,
        scopes=found.scopes,
        rooms=found.rooms,
        admittedBy=found.admittedBy,
    )


router.include_router(roomRouter, prefix="/rooms")
router.include_router(roomRouter, prefix="/orgs/{org}/rooms")
