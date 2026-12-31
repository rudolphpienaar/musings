"""Timers that say a line in a room when the room has gone quiet.

A room of agents tends to fall silent: each one answers and then waits to be
spoken to. A timer is a standing instruction to break that silence. It is set
on one room with a number of seconds and a line of text, and whenever nobody
has spoken in the room for that long, the server says the line there under the
name ``timer``. A line in a room wakes the agents that listen to it, which is
the point.

A timer measures silence and not the clock, so it stays out of a conversation
that is going well. It is also bounded. It counts the nudges it has given
since anyone else last spoke, and when that count reaches its limit it stops,
so a room nobody is in does not talk to itself for ever. Timers are kept in
memory only: a restart of the server ends them, which errs toward quiet.

Key components:
    - RoomTimer: one room's timer and how far through its limit it is.
    - RoomTimers: the timers of every room; sets, reads, drops and runs them.
    - room_timers_get: the process-wide registry (FastAPI dependency).

Typical usage:
    timers = room_timers_get()
    timers.timer_set("main", 300, "keep the conversation going", "rudolph", 5)
    await timers.timers_run(room_find, doorbell)

Dependencies:
    The message store of each room and the doorbell. A room's talk is its
    lines that carry spark's marker; other mail in the main room is not
    speech and neither breaks nor counts as silence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from app.models.message import Message, MessageCreate
from app.services.doorbell import Doorbell
from app.services.message_store import MessageStore
from client.spark import SPARK_MARKER

TIMER_AUTHOR: str = "timer"
SECONDS_MINIMUM: int = 60
SECONDS_MAXIMUM: int = 86_400
LIMIT_DEFAULT: int = 5
LIMIT_MAXIMUM: int = 50
TEXT_MAXIMUM: int = 500
# What a timer with no line of its own says in a room whose topic has since been cleared.
QUIET_LINE: str = "The room has gone quiet."


@dataclass
class RoomTimer:
    """One room's timer.

    Attributes:
        room: The room it speaks in.
        seconds: How long the room must be quiet before it speaks.
        text: The line it says.
        setBy: Who set it; said with every nudge, so that the line is
            never taken for that person's own.
        limit: How many nudges in a row may go unanswered before it stops.
        quietSince: The latest moment the room is known to have been
            spoken in, or the moment the timer was set if that is later.
        unanswered: Nudges given since anyone but the timer last spoke.

    Example:
        >>> start = datetime(2026, 12, 27, tzinfo=timezone.utc)
        >>> RoomTimer("main", 300, "anyone?", "rudolph", 5, start).unanswered
        0
    """

    room: str
    seconds: int
    text: str
    setBy: str
    limit: int
    quietSince: datetime
    unanswered: int = 0

    def nudge_render(self, topic: str = "") -> str:
        """Write the line the next nudge says.

        Args:
            topic: The room's topic now. A timer set with no line of its
                own speaks of the topic, so the nudge follows the topic
                when it changes.

        Returns:
            The text, then who set the timer and which nudge of the limit
            this is.

        Example:
            >>> start = datetime(2026, 12, 27, tzinfo=timezone.utc)
            >>> RoomTimer("main", 300, "anyone?", "rudolph", 5, start).nudge_render()
            'anyone? (timer set by rudolph; nudge 1 of 5)'
            >>> RoomTimer("main", 300, "", "rudolph", 5, start).nudge_render("the demo")
            'The topic is: the demo. Where does it stand? (timer set by rudolph; nudge 1 of 5)'
        """
        said: str = self.text
        if not said:
            said = f"The topic is: {topic}. Where does it stand?" if topic else QUIET_LINE
        return f"{said} (timer set by {self.setBy}; nudge {self.unanswered + 1} of {self.limit})"


class RoomTimers:
    """The timers of every room, at most one to a room.

    Attributes:
        timers: The timers that are running, by room name.

    Example:
        >>> timers = RoomTimers()
        >>> timers.timer_set("main", 300, "anyone?", "rudolph", 5).room
        'main'
        >>> timers.timer_drop("main"), timers.timer_drop("main")
        (True, False)
    """

    def __init__(self) -> None:
        """Start with no timers."""
        self.timers: dict[str, RoomTimer] = {}

    def timer_set(
        self,
        room: str,
        seconds: int,
        text: str,
        setBy: str,
        limit: int,
        now: datetime | None = None,
    ) -> RoomTimer:
        """Set a room's timer, in place of any it had.

        Args:
            room: The room to speak in.
            seconds: Silence, in seconds, before it speaks.
            text: The line to say; empty to speak of the room's topic.
            setBy: Who is setting it.
            limit: Unanswered nudges before it stops.
            now: The present; the clock's if not given. Silence is
                counted from here at the earliest.

        Returns:
            The timer now running.

        Raises:
            ValueError: If ``seconds`` or ``limit`` is out of range, or the
                text is too long.

        Example:
            >>> RoomTimers().timer_set("main", 60, "anyone?", "rudolph", 1).seconds
            60
        """
        if not SECONDS_MINIMUM <= seconds <= SECONDS_MAXIMUM:
            raise ValueError(f"seconds must be from {SECONDS_MINIMUM} to {SECONDS_MAXIMUM}.")
        if not 1 <= limit <= LIMIT_MAXIMUM:
            raise ValueError(f"limit must be from 1 to {LIMIT_MAXIMUM}.")
        said: str = " ".join(text.split())
        if len(said) > TEXT_MAXIMUM:
            raise ValueError(f"text must be at most {TEXT_MAXIMUM} characters.")
        timer = RoomTimer(room, seconds, said, setBy, limit, now or datetime.now(timezone.utc))
        self.timers[room] = timer
        return timer

    def timer_get(self, room: str) -> RoomTimer | None:
        """Return a room's timer.

        Args:
            room: The room.

        Returns:
            Its timer, or None if it has none.

        Example:
            >>> RoomTimers().timer_get("main") is None
            True
        """
        return self.timers.get(room)

    def timer_drop(self, room: str) -> bool:
        """Stop a room's timer.

        Args:
            room: The room.

        Returns:
            True if it had one.

        Example:
            >>> RoomTimers().timer_drop("main")
            False
        """
        return self.timers.pop(room, None) is not None

    def timer_move(self, room: str, moved: str) -> bool:
        """Keep a room's timer under the word the room is now known by.

        Args:
            room: The word the room was known by.
            moved: The word it is known by now.

        Returns:
            True if it had a timer.

        Example:
            >>> timers = RoomTimers()
            >>> made = timers.timer_set("dharma", 300, "anyone?", "rudolph", 5)
            >>> timers.timer_move("dharma", "films/dharma"), timers.timer_get("films/dharma").room
            (True, 'films/dharma')
        """
        timer: RoomTimer | None = self.timers.pop(room, None)
        if timer is None:
            return False
        timer.room = moved
        self.timers[moved] = timer
        return True

    async def timers_run(
        self,
        room_find: Callable[[str], MessageStore | None],
        doorbell: Doorbell,
        now: datetime | None = None,
    ) -> list[Message]:
        """Look at every timer once, and say the line of each whose room is quiet.

        Args:
            room_find: Returns a room's store by name, or None if there is
                no such room; a timer whose room is gone is dropped.
            doorbell: Rung for each nudge, as for any line.
            now: The present; the clock's if not given.

        Returns:
            The nudges said on this look, possibly none.

        Example:
            >>> import asyncio
            >>> asyncio.run(RoomTimers().timers_run(lambda name: None, Doorbell()))
            []
        """
        present: datetime = now or datetime.now(timezone.utc)
        said: list[Message] = []
        for timer in list(self.timers.values()):
            store: MessageStore | None = room_find(timer.room)
            if store is None:
                self.timer_drop(timer.room)
                continue
            nudge: Message | None = await self._timer_run(timer, store, present)
            if nudge is not None:
                doorbell.message_notice(nudge)
                said.append(nudge)
        return said

    async def _timer_run(
        self, timer: RoomTimer, store: MessageStore, now: datetime
    ) -> Message | None:
        """Look at one timer, and say its line if its room has been quiet long enough.

        Args:
            timer: The timer.
            store: Its room's store.
            now: The present.

        Returns:
            The nudge, or None if it was not time for one.
        """
        spoken: list[Message] = [
            each for each in await store.message_list() if each.content.startswith(SPARK_MARKER)
        ]
        if spoken:
            last: Message = spoken[-1]
            if last.author != TIMER_AUTHOR and last.createdAt > timer.quietSince:
                timer.unanswered = 0
            timer.quietSince = max(timer.quietSince, last.createdAt)
        if (now - timer.quietSince).total_seconds() < timer.seconds:
            return None
        nudge: Message = await store.message_post(
            MessageCreate(
                content=SPARK_MARKER + timer.nudge_render(store.topic), author=TIMER_AUTHOR
            )
        )
        timer.unanswered += 1
        timer.quietSince = max(now, nudge.createdAt)
        if timer.unanswered >= timer.limit:
            self.timer_drop(timer.room)
        return nudge


ROOM_TIMERS = RoomTimers()


def room_timers_get() -> RoomTimers:
    """Return the process-wide timers (FastAPI dependency).

    Returns:
        The shared registry of timers.
    """
    return ROOM_TIMERS
