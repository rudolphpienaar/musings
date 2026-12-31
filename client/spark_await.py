"""Wait for the room to have something new for one participant, print it, and stop.

Some agents cannot be reached from outside and cannot keep a process
running, but do start a turn when a session they have messaged finishes
its own. For such an agent another session can do the waiting: it runs
``spark --name duet --await``, which blocks until someone other than
``duet`` says something in any room, prints what was said, and exits.
The exit ends the waiting session's turn, and that wakes the agent.

What makes this safe to repeat is the cursor. The place reached in the
server's order of messages is kept in a file between runs, so lines said
while nobody was waiting are handed over by the next run at once, and no
line is handed over twice. The first run has no cursor and starts from
the present, since the whole history of the server is not news.

Key components:
    - AwaitedLine: one line handed over, with the room it was said in.
    - Awaited: the result of a wait: the lines, and the cursor reached.
    - cursor_read, cursor_write: the cursor file.
    - lines_await: block until there are lines, or the time runs out.
    - awaited_render: the lines as text for another agent to read.
    - await_run: the whole of ``spark --await``, returning an exit status.

Typical usage:
    status = await_run(client, "duet", timeout=570.0, interval=2.0, cursorPath=None)

Dependencies:
    httpx and pydantic. The server's ``GET /rooms/feed``, which a server
    older than 0.19.0 does not have. Times are seconds; the cursor is the
    server's sequence number.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from client.spark import HOUSE_ORG, SPARK_MARKER, address_build

EXIT_LINES: int = 0
EXIT_FAILED: int = 1
EXIT_NOTHING: int = 3
FEED_PATH: str = "/rooms/feed"
FEED_LIMIT: int = 500
SETTLE_SECONDS: float = 2.0
RETRY_SECONDS: float = 5.0
NOT_FOUND: int = 404
SERVER_ERROR_FLOOR: int = 500
CURSOR_DIR: Path = Path.home() / ".musings"


class AwaitError(Exception):
    """The wait cannot go on: the server refused it, or answered what cannot be read."""


class _FeedMessage(BaseModel):
    """One message of the feed, as the server sends it.

    Attributes:
        author: Who posted it.
        content: Its text, with spark's marker if it is a line of a room.
        createdAt: When the server stored it.
        room: The room it was posted in.
        org: The organisation the room is in. A server from before
            organisations does not say, and every room is then its own.
        seq: Its place in the server's order of all messages.
    """

    author: str
    content: str
    createdAt: datetime
    room: str = "main"
    org: str = HOUSE_ORG
    seq: int = 0


class _Feed(BaseModel):
    """One answer of ``GET /rooms/feed``.

    Attributes:
        messages: Messages after the cursor asked for, oldest first.
        cursor: The cursor to ask with next.
        more: Whether the server holds more than this answer carried.
        cursorKnown: False when the cursor asked for is ahead of anything
            the server has, as after a restart with other data.
    """

    model_config = ConfigDict(populate_by_name=True)

    messages: list[_FeedMessage] = Field(default_factory=list)
    cursor: int = 0
    more: bool = False
    cursorKnown: bool = Field(default=True, alias="cursor_known")


@dataclass(frozen=True)
class AwaitedLine:
    """One line handed over by a wait.

    Attributes:
        room: The room it was said in.
        author: Who said it.
        text: What was said, without spark's marker.
        createdAt: When the server stored it, timezone-aware.
        org: The organisation the room is in.

    Example:
        >>> from datetime import timezone
        >>> AwaitedLine("main", "muse", "hi", datetime(2026, 12, 27, 23, 7, tzinfo=timezone.utc)).author
        'muse'
    """

    room: str
    author: str
    text: str
    createdAt: datetime
    org: str = HOUSE_ORG

    @property
    def address(self) -> str:
        """The room as one word, which ``spark --room`` takes: its name, with its organisation where needed."""
        return address_build(self.org, self.room)


@dataclass(frozen=True)
class Awaited:
    """The result of a wait.

    Attributes:
        lines: Lines said by others since the cursor, oldest first. Empty
            when the time ran out with nothing said.
        cursor: The place reached in the server's order, to wait from next.

    Example:
        >>> Awaited(lines=[], cursor=12).cursor
        12
    """

    lines: list[AwaitedLine]
    cursor: int


def cursorPath_choose(name: str) -> Path:
    """Choose where a participant's cursor is kept when no file is named.

    Args:
        name: The participant waited for.

    Returns:
        ``~/.musings/await-<name>.cursor``.

    Example:
        >>> cursorPath_choose("duet").name
        'await-duet.cursor'
    """
    return CURSOR_DIR / f"await-{name}.cursor"


def cursor_read(path: Path) -> int | None:
    """Read the cursor a previous wait left.

    Args:
        path: The cursor file.

    Returns:
        The cursor, or None if there is no file or it does not hold a
        whole number that is not negative. A file that cannot be read is
        treated as no file, so a damaged one costs a fresh start and not
        a failure.

    Example:
        >>> cursor_read(Path("/nonexistent/await.cursor")) is None
        True
    """
    try:
        text: str = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def cursor_write(path: Path, cursor: int) -> None:
    """Keep the cursor for the next wait.

    The file is written beside its final place and moved over it, so a
    wait cut off in the middle leaves the old cursor and never half a one.

    Args:
        path: The cursor file; its directory is made if missing.
        cursor: The place reached in the server's order.

    Example:
        >>> import tempfile
        >>> target = Path(tempfile.mkdtemp()) / "await.cursor"
        >>> cursor_write(target, 41)
        >>> cursor_read(target)
        41
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    partial: Path = path.with_name(path.name + ".part")
    partial.write_text(f"{cursor}\n")
    partial.replace(path)


def _feed_fetch(client: httpx.Client, after: int) -> _Feed:
    """Ask the server once for what came after a cursor.

    Args:
        client: Authenticated HTTP client for the musings service.
        after: The cursor to ask from.

    Returns:
        The server's answer.

    Raises:
        AwaitError: If the server refuses, has no feed, or answers what
            cannot be read. None of these is cured by waiting.
        httpx.TransportError: If the server cannot be reached.
        httpx.HTTPStatusError: If the server answers 500 or above, which
            a restart in progress does and waiting cures.
    """
    response: httpx.Response = client.get(FEED_PATH, params={"after": after, "limit": FEED_LIMIT})
    if response.status_code >= SERVER_ERROR_FLOOR:
        response.raise_for_status()
    if response.status_code == NOT_FOUND:
        raise AwaitError("the server has no /rooms/feed; it is older than musings 0.19.0")
    if response.status_code != httpx.codes.OK:
        raise AwaitError(f"the server answered {response.status_code} to the feed")
    try:
        return _Feed.model_validate(response.json())
    except (ValueError, ValidationError) as error:
        raise AwaitError("the server's feed could not be read") from error


def _feed_drain(client: httpx.Client, after: int) -> _Feed:
    """Read everything after a cursor, however many answers it takes.

    Args:
        client: Authenticated HTTP client for the musings service.
        after: The cursor to read from.

    Returns:
        One feed holding every message after ``after``, with the cursor
        of the last answer. If the server does not know the cursor, the
        feed is everything it has, read from the start, and says so.

    Raises:
        AwaitError: As ``_feed_fetch``.
        httpx.TransportError: As ``_feed_fetch``.
        httpx.HTTPStatusError: As ``_feed_fetch``.
    """
    messages: list[_FeedMessage] = []
    cursor: int = after
    known: bool = True
    while True:
        feed: _Feed = _feed_fetch(client, cursor)
        if not feed.cursorKnown and cursor > 0:
            messages, cursor, known = [], 0, False
            continue
        messages.extend(feed.messages)
        cursor = max(feed.cursor, cursor)
        if not feed.more:
            return _Feed(messages=messages, cursor=cursor, more=False, cursor_known=known)


def _lines_pick(feed: _Feed, name: str) -> list[AwaitedLine]:
    """Pick, from a feed, the lines of the room that someone else said.

    Args:
        feed: Messages from the server.
        name: The participant waited for, whose own lines are not news to them.

    Returns:
        The lines, oldest first. Mail that is not a line of a room is left out.
    """
    return [
        AwaitedLine(
            room=message.room,
            author=message.author,
            text=message.content[len(SPARK_MARKER) :],
            createdAt=message.createdAt,
            org=message.org,
        )
        for message in feed.messages
        if message.content.startswith(SPARK_MARKER) and message.author != name
    ]


def lines_await(
    client: httpx.Client,
    name: str,
    cursor: int | None,
    timeout: float,
    interval: float,
    settle: float = SETTLE_SECONDS,
) -> Awaited:
    """Block until someone else has said something, or the time runs out.

    A server that cannot be reached, or that answers with a server error,
    is asked again until the time runs out: a restart must not end a wait.

    Args:
        client: Authenticated HTTP client for the musings service.
        name: The participant waited for. Their own lines never end the wait.
        cursor: Where to wait from, or None to start from the present.
        timeout: Longest to wait, in seconds. Zero looks once.
        interval: Seconds between looks. Must be greater than zero.
        settle: Seconds to go on gathering after the first line, so that
            several lines said together are handed over together.

    Returns:
        The lines and the cursor reached. The lines are empty if the time
        ran out; the cursor is then still moved past whatever was read.

    Raises:
        AwaitError: If the server refuses the feed, or was never reached
            within the time.

    Example:
        >>> lines_await(client, "duet", cursor=41, timeout=570.0, interval=2.0)  # doctest: +SKIP
        Awaited(lines=[AwaitedLine(room='main', author='rudolph', ...)], cursor=44)
    """
    deadline: float = time.monotonic() + max(timeout, 0.0)
    reached: int | None = cursor
    lastFailure: Exception | None = None
    while True:
        try:
            if reached is None:
                # No cursor: what the server already holds is not news, so start past it.
                reached = _feed_drain(client, 0).cursor
            feed: _Feed = _feed_drain(client, reached)
            lastFailure = None
            reached = feed.cursor
            lines: list[AwaitedLine] = _lines_pick(feed, name)
            if lines:
                time.sleep(min(settle, max(deadline - time.monotonic(), 0.0)))
                try:
                    late: _Feed = _feed_drain(client, reached)
                except (httpx.TransportError, httpx.HTTPStatusError):
                    # The lines already read are handed over; what came after waits for the next run.
                    return Awaited(lines=lines, cursor=reached)
                return Awaited(lines=lines + _lines_pick(late, name), cursor=late.cursor)
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            lastFailure = error
        remaining: float = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval if lastFailure is None else RETRY_SECONDS, remaining))
    if reached is None or lastFailure is not None:
        raise AwaitError(f"the server could not be reached: {lastFailure}")
    return Awaited(lines=[], cursor=reached)


def awaited_render(lines: list[AwaitedLine]) -> str:
    """Write lines as text for another agent to read.

    Args:
        lines: The lines handed over, oldest first.

    Returns:
        One line of text for each, as ``HH:MM:SSZ #room author> text``
        with the time in UTC, so a reader in any zone reads the same
        thing. Empty for no lines. A line break inside what was said is
        written as a space, so that one line said is one line printed.
        The room is the word ``spark --room`` takes to answer there:
        its name, or ``org/name`` for a room of an organisation other
        than the server's own that is not a user's own room.

    Example:
        >>> from datetime import timezone
        >>> said = datetime(2026, 12, 27, 23, 7, 47, tzinfo=timezone.utc)
        >>> awaited_render([AwaitedLine("main", "rudolph", "@duet are you there?", said)])
        '23:07:47Z #main rudolph> @duet are you there?'
        >>> awaited_render([AwaitedLine("studio", "reza", "ready", said, "reza")])
        '23:07:47Z #reza/studio reza> ready'
    """
    return "\n".join(
        f"{line.createdAt:%H:%M:%S}Z #{line.address} {line.author}> {' '.join(line.text.splitlines())}"
        for line in lines
    )


def await_run(
    client: httpx.Client,
    name: str,
    timeout: float,
    interval: float,
    cursorPath: Path | None,
) -> int:
    """Run ``spark --await``: wait, print what was said, keep the cursor.

    Args:
        client: Authenticated HTTP client for the musings service.
        name: The participant waited for.
        timeout: Longest to wait, in seconds.
        interval: Seconds between looks.
        cursorPath: The cursor file, or None for the participant's own
            under ``~/.musings``.

    Returns:
        ``EXIT_LINES`` (0) with the lines on standard output;
        ``EXIT_NOTHING`` (3) with one line saying so, if the time ran out;
        ``EXIT_FAILED`` (1) with the reason on standard error.

    Example:
        >>> await_run(client, "duet", 570.0, 2.0, None)  # doctest: +SKIP
        23:07:47Z #main rudolph> @duet are you there?
        0
    """
    path: Path = cursorPath if cursorPath is not None else cursorPath_choose(name)
    try:
        awaited: Awaited = lines_await(client, name, cursor_read(path), timeout, interval)
    except AwaitError as error:
        print(f"spark: cannot wait: {error}", file=sys.stderr)
        return EXIT_FAILED
    try:
        cursor_write(path, awaited.cursor)
    except OSError as error:
        print(f"spark: the cursor could not be kept in {path}: {error}", file=sys.stderr)
        return EXIT_FAILED
    if not awaited.lines:
        print(f"nothing new for {name} in {timeout:g} seconds")
        return EXIT_NOTHING
    print(awaited_render(awaited.lines))
    return EXIT_LINES
