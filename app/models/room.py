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
    - RoomInfo: one room in a listing of rooms.
    - RoomFeed: what is new across rooms since a number.
    - RoomCleared: what clearing did.
    - RoomRestored: what restoring did.
    - RoomTimerSet: the body that sets a room's timer.
    - RoomTimerInfo: a room's timer, or that it has none.

Typical usage:
    RoomCleared(cleared=12, archive="20261227T162301Z").model_dump(by_alias=True)

Dependencies:
    Pydantic v2. No I/O.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.message import Message
from app.models.pairing import AGENT_PATTERN, USER_CODE_PATTERN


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


class RoomMove(BaseModel):
    """A request to move a room to another organisation.

    Attributes:
        to: The organisation to move it to.

    Example:
        >>> RoomMove(to="films").to
        'films'
    """

    model_config = ConfigDict(extra="forbid")

    to: str = Field(min_length=1, max_length=64)


class OrgInfo(BaseModel):
    """One organisation, as the listing of organisations shows it.

    Attributes:
        name: The organisation's name.
        house: Whether it is the server's own, where a room named alone
            is looked for and made.
        roomCount: How many rooms it holds.
        filesHome: The folder its rooms' files are saved under, as the
            file routes spell it: empty, the shared tree, for the
            server's own, and ``users/NAME`` for any other.
        mine: Whether the caller may make rooms in it and manage them:
            true for its owner and for the holder of the service token.

    Example:
        >>> OrgInfo(name="reza", house=False, roomCount=2, filesHome="users/reza", mine=True).name
        'reza'
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    house: bool
    roomCount: int = Field(alias="room_count")
    filesHome: str = Field(default="", alias="files_home")
    mine: bool = False


class AgentAdmit(BaseModel):
    """An owner lets one of their own agents into their organisation.

    Attributes:
        userCode: The verification code the agent's device is showing.
        agent: The name the agent paired under, repeated on purpose: it
            must agree with what the device asked for.
        rooms: The rooms to hold the agent to; None for every room of
            the organisation.
        files: Whether the agent may also read and write the
            organisation's files, if it asked to.

    Example:
        >>> AgentAdmit(user_code="9BA80BC393", agent="sol", rooms=["studio"]).rooms
        ['studio']
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    userCode: str = Field(alias="user_code", pattern=USER_CODE_PATTERN)
    agent: str = Field(pattern=AGENT_PATTERN)
    rooms: list[str] | None = Field(default=None, min_length=1, max_length=64)
    files: bool = False


class AgentRooms(BaseModel):
    """Which rooms an owner says an agent of theirs may be in.

    Attributes:
        rooms: The rooms to hold the agent to; None for every room of
            the organisation, those made later included.

    Example:
        >>> AgentRooms(rooms=["studio"]).rooms
        ['studio']
        >>> AgentRooms().rooms is None
        True
    """

    model_config = ConfigDict(extra="forbid")

    rooms: list[str] | None = Field(default=None, min_length=1, max_length=64)


class RingSet(BaseModel):
    """An owner sets a ring for an agent of theirs.

    Attributes:
        kind: ``email`` to write to an address, ``web`` to POST to one.
        target: The email address, or the ``https`` address.

    Example:
        >>> RingSet(kind="web", target="https://example.org/hooks/sol").kind
        'web'
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["email", "web"]
    target: str = Field(min_length=3, max_length=2000)


class OrgRing(BaseModel):
    """One ring of an organisation, as its owner sees it.

    Attributes:
        agent: Who it calls.
        kind: ``email`` or ``web``.
        target: Where it goes. A web address is shown by its host only,
            since the rest of it may be a secret.
        lastAt: When it was last tried; None if not since the server started.
        lastFailure: The kind of error the last try met; None if it was
            sent, or was not tried.

    Example:
        >>> OrgRing(agent="sol", kind="email", target="sol@example.org").model_dump(by_alias=True)["last_at"]
    """

    model_config = ConfigDict(populate_by_name=True)

    agent: str
    kind: Literal["email", "web"]
    target: str
    lastAt: datetime | None = Field(default=None, alias="last_at")
    lastFailure: str | None = Field(default=None, alias="last_failure")


class OrgAgent(BaseModel):
    """One agent admitted to an organisation, as its owner sees it.

    Attributes:
        grantId: The handle to dismiss it by. None for one admitted but
            not yet collected by its device, which has no grant yet.
        agent: The name it posts under.
        scopes: What it may do.
        rooms: The rooms it is held to; None for the whole organisation.
        admittedBy: Who admitted it.

    Example:
        >>> OrgAgent(grantId="g1", agent="sol", scopes=["messages:read"], rooms=None, admittedBy="reza").agent
        'sol'
    """

    model_config = ConfigDict(populate_by_name=True)

    grantId: str | None = Field(alias="grant_id")
    agent: str
    scopes: list[str]
    rooms: list[str] | None = None
    admittedBy: str | None = Field(default=None, alias="admitted_by")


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


class RoomInfo(BaseModel):
    """One room, as the listing of rooms shows it.

    Attributes:
        name: The room's name; ``main`` is the room behind ``/messages``.
        messageCount: How many messages it holds now.
        lastAt: When its newest message was posted, or None when empty.
        topic: What the room is for, as its owner set it; empty if unset.
        filesHome: The folder, as the file routes spell it, that files
            saved through this room land in: ``users/NAME`` for a room
            of the organisation ``NAME``, and empty, meaning the shared
            tree, for a room of the server's own.
        org: The organisation the room is in; ``musings`` is the
            server's own, where every room was before 0.41.0.

    Example:
        >>> info = RoomInfo(name="main", messageCount=0, lastAt=None).model_dump(by_alias=True)
        >>> info["name"], info["org"], info["files_home"]
        ('main', 'musings', '')
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    messageCount: int = Field(alias="message_count")
    lastAt: datetime | None = Field(alias="last_at")
    topic: str = ""
    filesHome: str = Field(default="", alias="files_home")
    org: str = "musings"


class RoomTopicSet(BaseModel):
    """A request to set what a room is for.

    Attributes:
        text: The topic, 1 to 300 characters.
        setBy: Who is setting it, for the holder of the service token to
            say; a paired agent's own name is used whatever is sent.

    Example:
        >>> RoomTopicSet(text="plan the harbor demo").text
        'plan the harbor demo'
    """

    model_config = ConfigDict(populate_by_name=True)

    text: str = Field(min_length=1, max_length=300)
    setBy: str | None = Field(default=None, alias="set_by", pattern=AGENT_PATTERN)


class RoomTopic(BaseModel):
    """What a room is for.

    Attributes:
        room: The room's name.
        topic: Its topic; empty if none is set.

    Example:
        >>> RoomTopic(room="main", topic="").topic
        ''
    """

    room: str
    topic: str


class RoomFeed(BaseModel):
    """What has been posted since a number, across rooms.

    Attributes:
        messages: The messages, oldest first, each naming its room.
        cursor: The number to send as ``after`` next time: that of the
            last message here, or the number asked from when there are none.
        more: Whether messages beyond the limit are waiting; ask again
            with ``cursor`` to get them.
        cursorKnown: False when the number asked from was larger than
            any this server has given out, and the answer therefore
            starts from the beginning.

    Example:
        >>> feed = RoomFeed(messages=[], cursor=7, more=False, cursorKnown=True)
        >>> feed.model_dump(by_alias=True)["cursor_known"]
        True
    """

    model_config = ConfigDict(populate_by_name=True)

    messages: list[Message]
    cursor: int
    more: bool
    cursorKnown: bool = Field(alias="cursor_known")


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


class RoomTimerSet(BaseModel):
    """What sets a room's timer.

    The bounds are those of ``app.services.room_timers``, which checks
    them again; they are stated here so that a bad request is refused
    with the field named.

    Attributes:
        seconds: Silence, in seconds, before the timer speaks: 60 to 86400.
        text: The line it says, up to 500 characters. Left empty, the
            timer speaks of the room's topic, which must then be set.
        limit: Nudges in a row that may go unanswered before it stops:
            1 to 50, and 5 if not given.
        setBy: Who is setting it, for the holder of the service token to
            say. A grant's own agent name is used whatever is sent.

    Example:
        >>> RoomTimerSet(seconds=300, text="keep the conversation going").limit
        5
    """

    model_config = ConfigDict(populate_by_name=True)

    seconds: int = Field(ge=60, le=86_400)
    text: str = Field(default="", max_length=500)
    limit: int = Field(default=5, ge=1, le=50)
    setBy: str | None = Field(default=None, alias="set_by", pattern=AGENT_PATTERN)


class RoomTimerInfo(BaseModel):
    """A room's timer, or that it has none.

    Attributes:
        room: The room.
        active: Whether a timer is running there. The fields below are
            None when it is not.
        seconds: Silence, in seconds, before it speaks.
        text: The line it says.
        setBy: Who set it.
        limit: Unanswered nudges before it stops.
        unanswered: Nudges given since anyone but the timer last spoke.
        nextAt: When it will next speak if nobody does first.

    Example:
        >>> RoomTimerInfo(room="main", active=False).model_dump(by_alias=True)["next_at"] is None
        True
    """

    model_config = ConfigDict(populate_by_name=True)

    room: str
    active: bool
    seconds: int | None = None
    text: str | None = None
    setBy: str | None = Field(default=None, alias="set_by")
    limit: int | None = None
    unanswered: int | None = None
    nextAt: datetime | None = Field(default=None, alias="next_at")
