"""Spark: a chat room over the ``/messages`` list.

The musings inbox is one shared list: anyone holding the token can post
to it with an author label, and anyone can read all of it. That is a
room already. Spark is the client that treats it as one, in the manner
of Unix ``talk`` and of IRC: what you type is posted for every listener,
and what anyone else posts appears above your prompt.

Spark needs nothing from the server beyond ``POST /messages`` and
``GET /messages``, so it works against any musings. A line of chat is an
ordinary message whose content starts with ``SPARK_MARKER``; spark shows
only marked messages, which keeps the work requests that share the list
out of the room, and it never deletes a message, since a deleted line
would vanish for every other listener too.

Because the list has no long-poll and no cursor, spark reads the whole
list every ``--interval`` seconds and shows what it has not shown
before. A line therefore arrives up to one interval late.

Key components:
    - SparkLine: one line of chat, parsed from a message.
    - Room: the room as one participant sees it: say a line, fetch the new ones.
    - line_render: one line as ``HH:MM author> text``.
    - Palette: the colors of one ``--mode``, dark or light.
    - splash_render: the banner shown on joining, with spark's own version.
    - names_recent: who has spoken lately, for ``/who``.
    - room_change, rooms_report: going to another room and listing them.
    - spark_run: the console script.

Typical usage:
    export MUSINGS_URL=https://musings.example.org:8888/api/v1
    export MUSINGS_TOKEN=<token>
    spark                      # join the room and talk
    spark --say "back in 5"    # post one line and leave
    spark --listen             # print the room to stdout, for a bridge

Dependencies:
    ``httpx`` and ``pydantic``, both already required by musings, and the
    standard ``readline`` module where the platform has it. The server
    must answer ``GET /messages`` with a list of objects carrying
    ``messageId``, ``content``, ``author`` and ``createdAt`` (ISO 8601).
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import sys
import textwrap
import threading
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from client import transport
from client.env import env_load

try:
    import readline
except ImportError:  # pragma: no cover - readline is absent only off POSIX
    readline = None  # type: ignore[assignment]  # optional module, checked before each use

__version__ = "0.12.0"

SPARK_MARKER: str = "[spark] "
MAIN_ROOM: str = "main"
# The server's own organisation, whose rooms are written by name alone.
HOUSE_ORG: str = "musings"
ADDRESS_SEPARATOR: str = "/"
SAY_CHARS_MOST: int = 32_000
# Room kept in each part for its mark, "(12/34) ", so a marked part is never longer than a line may be.
PART_MARK_CHARS: int = len("(999/999) ")
# A break is taken only in the later half of what fits, so no part is needlessly short.
PART_BREAK_FLOOR: float = 0.5
PARAGRAPH_BREAK: re.Pattern[str] = re.compile(r"\n[ \t]*\n")
SENTENCE_BREAK: re.Pattern[str] = re.compile(r"[.!?][\"')\]]*\s")
WORD_BREAK: re.Pattern[str] = re.compile(r"\s")
UI_CHOICES: tuple[str, ...] = ("auto", "screen", "line")
UI_DEFAULT: str = "auto"
SPLASH_ART: str = r"""
                          __
   _________  ____ ______/ /__
  / ___/ __ \/ __ `/ ___/ //_/
 (__  ) /_/ / /_/ / /  / ,<
/____/ .___/\__,_/_/  /_/|_|
    /_/
"""
WRAP_WIDTH_MINIMUM: int = 20
NAME_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
INTERVAL_DEFAULT_SECONDS: float = 2.0
HISTORY_DEFAULT_LINES: int = 20
WHO_WINDOW: timedelta = timedelta(minutes=10)
# Under the ten minutes that some agents may hold one command for.
AWAIT_TIMEOUT_SECONDS: float = 570.0
REQUEST_TIMEOUT_SECONDS: float = 15.0
CLEAR_LINE: str = "\r\x1b[K"
CURSOR_UP: str = "\x1b[{rows}A"
CLEAR_BELOW: str = "\r\x1b[J"
COLOR_RESET: str = "\x1b[0m"
MODE_DEFAULT: str = "dark"


@dataclass(frozen=True)
class Palette:
    """The colors spark draws a line in, for one terminal background.

    Colors are numbers from the 256-color terminal palette, which unlike
    the sixteen named colors look the same whatever theme a terminal has.

    Attributes:
        time: Color of the time at the start of a line, kept quiet so
            that the eye lands on the speaker.
        speakers: Colors shared out among speakers. A name always gets
            the same one, so a speaker is recognisable by color.
        pins: Colors chosen by the participant for particular names,
            as pairs of a lower-case name and a color. A pinned name
            gets its color whatever the checksum would have given it.

    Example:
        >>> PALETTES["dark"].speakers[0]
        81
    """

    time: int
    speakers: tuple[int, ...]
    pins: tuple[tuple[str, int], ...] = ()


# Sixteen each. With eight, two of five participants in one room were
# given the same color; the chance of that falls by half with sixteen.
PALETTES: dict[str, Palette] = {
    "dark": Palette(
        time=245,
        speakers=(81, 114, 221, 213, 209, 141, 80, 185, 39, 203, 156, 177, 215, 117, 150, 211),
    ),
    "light": Palette(
        time=242,
        speakers=(25, 28, 130, 125, 88, 54, 30, 94, 19, 160, 22, 91, 166, 24, 58, 127),
    ),
}
COLOR_MAXIMUM: int = 255
# Which bits of the checksum choose the color. With the lowest bits, two of
# the six agents first in the room shared a color; from the fifth bit up,
# all six differ. Any choice suits some set of names and not another.
CHECKSUM_SHIFT_BITS: int = 4


def text_color(text: str, color: int) -> str:
    """Wrap text in the escape sequences that draw it in one color.

    Args:
        text: What to draw.
        color: Number from the 256-color terminal palette, 0 to 255.

    Returns:
        The text between a set-foreground sequence and a reset.

    Example:
        >>> text_color("muse", 81)
        '\\x1b[38;5;81mmuse\\x1b[0m'
    """
    return f"\x1b[38;5;{color}m{text}{COLOR_RESET}"


def speaker_color(name: str, palette: Palette) -> int:
    """Pick a speaker's color: always the same one for the same name.

    A name the participant has pinned gets the color pinned to it. Any
    other gets one by a checksum of the name, so it does not change
    between runs or between machines, and two people in the room see a
    given speaker in the same position of their own palette. A checksum
    cannot keep two names apart, so two speakers may share a color;
    pinning one of them is the remedy.

    Args:
        name: The speaker's name. Pins match it in any letter case.
        palette: The palette to choose from.

    Returns:
        The pinned color, or one of ``palette.speakers``.

    Example:
        >>> speaker_color("muse", PALETTES["dark"]) == speaker_color("muse", PALETTES["dark"])
        True
    """
    for pinned, color in palette.pins:
        if pinned == name.lower():
            return color
    checksum: int = zlib.crc32(name.encode("utf-8")) >> CHECKSUM_SHIFT_BITS
    return palette.speakers[checksum % len(palette.speakers)]


def pins_parse(spec: str) -> tuple[tuple[str, int], ...]:
    """Read the colors a participant has pinned to names.

    Args:
        spec: Pairs of ``name:color`` separated by commas, as in
            ``muse:213,instinct:114``. A color is a number from the
            256-color terminal palette, 0 to 255. Spaces are ignored,
            and an empty spec pins nothing.

    Returns:
        The pairs, names in lower case, in the order given. A name
        given twice keeps its first color.

    Raises:
        ValueError: If a pair has no colon, no name, or a color that is
            not a whole number from 0 to 255.

    Example:
        >>> pins_parse("Muse:213, instinct:114")
        (('muse', 213), ('instinct', 114))
        >>> pins_parse("")
        ()
    """
    pins: dict[str, int] = {}
    for pair in (piece.strip() for piece in spec.split(",")):
        if not pair:
            continue
        name, colon, number = pair.rpartition(":")
        name = name.strip().lower()
        if not colon or not name or not number.strip().isdigit():
            raise ValueError(f"expected name:color, as in muse:213, not {pair!r}")
        color: int = int(number)
        if color > COLOR_MAXIMUM:
            raise ValueError(f"a color is a number from 0 to {COLOR_MAXIMUM}, not {color}")
        pins.setdefault(name, color)
    return tuple(pins.items())


def serverVersion_fetch(client: httpx.Client) -> str:
    """Ask the server which version of musings it is running.

    Args:
        client: A client for the service.

    Returns:
        The version, as in ``0.31.0``; empty when the server cannot be
        asked, or is from before it could say.

    Example:
        >>> serverVersion_fetch(client)  # doctest: +SKIP
        '0.31.0'
    """
    try:
        response: httpx.Response = client.get("/version")
        if response.status_code != httpx.codes.OK:
            return ""
        return str(response.json()["version"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ""


def splash_render(
    name: str, address: str, palette: Palette | None = None, serverVersion: str = ""
) -> str:
    """Build the banner spark shows on joining the room.

    Spark carries a version of its own, ``__version__`` in this module,
    separate from the version of the musings package it ships in: the
    package version moves with every change to the service, and this one
    only when spark itself changes.

    Args:
        name: The name the participant speaks under.
        address: The musings service the room lives on, as a URL.
        palette: Colors; with one the lettering is drawn in the
            participant's own speaker color. None renders plain.
        serverVersion: The version of musings the service runs, shown
            after its address; empty when it is not known.

    Returns:
        The name in figlet lettering (the ``slant`` font, kept as a
        literal), then one line with spark's version, the participant's
        name, the service address and the service's version. No
        trailing newline.

    Example:
        >>> banner = splash_render("rudolph", "https://musings.example.org:8888/api/v1")
        >>> banner.splitlines()[-1] == (
        ...     f"  version {__version__}   speaking as rudolph"
        ...     "   on https://musings.example.org:8888/api/v1"
        ... )
        True
        >>> splash_render("rudolph", "https://x", None, "0.31.0").endswith("on https://x (musings 0.31.0)")
        True
    """
    art: str = SPLASH_ART.strip("\n")
    if palette is not None:
        color: int = speaker_color(name, palette)
        art = "\n".join(text_color(row, color) for row in art.split("\n"))
    server: str = f" (musings {serverVersion})" if serverVersion else ""
    return f"{art}\n\n  version {__version__}   speaking as {name}   on {address}{server}"


def palette_choose(
    mode: str, environ: dict[str, str] | None = None, pins: tuple[tuple[str, int], ...] = ()
) -> Palette | None:
    """Decide whether to color, and with which palette.

    Color is for a person at a terminal. Output going to a pipe or a file
    is left plain, and so is everything when ``NO_COLOR`` is set to a
    non-empty value, the convention of https://no-color.org.

    Args:
        mode: ``dark`` or ``light``: the background of the terminal.
        environ: Environment to consult; None means the process environment.
        pins: Colors pinned to names, as ``pins_parse`` returns them.

    Returns:
        The palette for the mode, carrying the pins, or None when output
        should be plain.

    Raises:
        ValueError: If ``mode`` is not a key of ``PALETTES``.

    Example:
        >>> palette_choose("dark", {"NO_COLOR": "1"}) is None
        True
    """
    if mode not in PALETTES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {sorted(PALETTES)}")
    environment = os.environ if environ is None else environ
    if environment.get("NO_COLOR") or not sys.stdout.isatty():
        return None
    return replace(PALETTES[mode], pins=pins) if pins else PALETTES[mode]


class WireMessage(BaseModel):
    """One message exactly as ``GET /messages`` returns it.

    Attributes:
        messageId: Identifier the server gave the message.
        content: Body text, marker included when the message is chat.
        author: Label the poster chose.
        createdAt: When the server stored the message.
    """

    messageId: str
    content: str
    author: str
    createdAt: datetime


WIRE_MESSAGES: TypeAdapter[list[WireMessage]] = TypeAdapter(list[WireMessage])


@dataclass(frozen=True)
class SparkLine:
    """One line of chat.

    Attributes:
        messageId: Identifier of the message that carries the line.
        author: Who said it.
        text: What was said, with the marker removed.
        createdAt: When the server stored it, timezone-aware.

    Example:
        >>> moment = datetime(2026, 12, 20, 14, 2, tzinfo=timezone.utc)
        >>> SparkLine("m1", "muse", "hello", moment).author
        'muse'
    """

    messageId: str
    author: str
    text: str
    createdAt: datetime


@dataclass
class RoomMemory:
    """Which lines a participant has already been shown.

    One participant may hold two views of the room, one to speak through
    and one polled from another thread. Sharing a memory between them is
    what keeps a line just spoken from being shown back to its speaker.

    Attributes:
        seen: Identifiers of the messages already shown or spoken.
        lock: Held for the whole of a post and while new lines are picked
            out, so a poll that races a post still finds the post recorded.

    Example:
        >>> RoomMemory().seen
        set()
    """

    seen: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class RoomAddress:
    """A room as it is written on a command line: its name, with or without its organisation.

    Attributes:
        org: The organisation, or None when only the name was written.
        name: The room's name.

    Example:
        >>> address_parse("reza/studio").path, address_parse("sketches").path
        ('/orgs/reza/rooms/studio', '/rooms/sketches')
    """

    org: str | None
    name: str

    @property
    def collectionPath(self) -> str:
        """Where rooms are listed and made beside this one."""
        return "/rooms" if self.org is None else f"/orgs/{self.org}/rooms"

    @property
    def path(self) -> str:
        """The prefix of this room's routes."""
        return f"{self.collectionPath}/{self.name}"


def address_parse(address: str) -> RoomAddress:
    """Take a room written as one word apart.

    Args:
        address: ``NAME``, or ``ORG/NAME`` for a room named with its organisation.

    Returns:
        The organisation, or None when none was written, and the name.

    Example:
        >>> address_parse("main")
        RoomAddress(org=None, name='main')
    """
    org, separator, name = address.partition(ADDRESS_SEPARATOR)
    return RoomAddress(org, name) if separator else RoomAddress(None, address)


def address_build(org: str, name: str) -> str:
    """Write a room as one word, as short as cannot mislead.

    Args:
        org: The organisation the room is in.
        name: The room's name.

    Returns:
        The name alone for a room of the server's own organisation and
        for a user's own room, which is named as its organisation is:
        these are the rooms there were before organisations, and they
        are written as they always were. ``ORG/NAME`` for any other.

    Example:
        >>> address_build("musings", "main"), address_build("reza", "reza"), address_build("reza", "studio")
        ('main', 'reza', 'reza/studio')
    """
    return name if org in (HOUSE_ORG, name) else f"{org}{ADDRESS_SEPARATOR}{name}"


class RoomError(Exception):
    """The room could not be read or written: the server is away or answered wrongly."""


class Room:
    """The room as one participant sees it.

    A room remembers which lines it has already handed out, so each call
    to ``lines_fetch`` returns only what is new to this participant.

    Attributes:
        client: Authenticated HTTP client for the musings service.
        name: The author label this participant posts under.
        memory: The lines already shown to this participant.
        roomName: Which room on the server this is; ``main`` is the one
            every agent reads. ``ORG/NAME`` names a room with its
            organisation, for one the name alone does not reach.

    Example:
        >>> room = Room(client, "rudolph")  # doctest: +SKIP
        >>> room.line_say("hello")  # doctest: +SKIP
        >>> [line.text for line in room.lines_fetch()]  # doctest: +SKIP
        []
    """

    def __init__(
        self,
        client: httpx.Client,
        name: str,
        memory: RoomMemory | None = None,
        roomName: str = MAIN_ROOM,
    ) -> None:
        """Join the room under a name.

        Args:
            client: Authenticated HTTP client for the musings service.
            name: Author label to post under.
            memory: Memory to share with another view of the same room
                held by the same participant; None starts a fresh one.
            roomName: Which room to be in.
        """
        self.client: httpx.Client = client
        self.name: str = name
        self.memory: RoomMemory = memory if memory is not None else RoomMemory()
        self.roomName: str = roomName

    @property
    def messagesPath(self) -> str:
        """Where this room's messages are read and posted.

        The main room keeps the path it has always had, so ``spark``
        still works against a server from before rooms had names.
        """
        if self.roomName == MAIN_ROOM:
            return "/messages"
        return f"{address_parse(self.roomName).path}/messages"

    @property
    def historyPath(self) -> str:
        """The prefix of this room's save, clear and restore routes."""
        return "/room" if self.roomName == MAIN_ROOM else address_parse(self.roomName).path

    def room_enter(self, roomName: str) -> None:
        """Turn this view to another room, forgetting what was shown of the last.

        Args:
            roomName: The room to be in from now on.

        Example:
            >>> room.room_enter("sketches")  # doctest: +SKIP
        """
        with self.memory.lock:
            self.roomName = roomName
            self.memory.seen.clear()

    def lines_list(self) -> list[SparkLine]:
        """Read every line of chat the server holds, oldest first.

        Returns:
            All marked messages as lines, ordered by time and then by
            identifier. Empty when the room is silent.

        Raises:
            RoomError: If the server cannot be reached, answers with an
                error status, or sends something that is not a message list.

        Example:
            >>> len(room.lines_list())  # doctest: +SKIP
            3
        """
        try:
            response = self.client.get(self.messagesPath)
            response.raise_for_status()
            messages: list[WireMessage] = WIRE_MESSAGES.validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as error:
            raise RoomError(str(error)) from error
        lines: list[SparkLine] = [
            SparkLine(
                messageId=message.messageId,
                author=message.author,
                text=message.content[len(SPARK_MARKER) :],
                createdAt=message.createdAt,
            )
            for message in messages
            if message.content.startswith(SPARK_MARKER)
        ]
        return sorted(lines, key=lambda line: (line.createdAt, line.messageId))

    def lines_fetch(self) -> list[SparkLine]:
        """Read the lines this participant has not been handed yet.

        Returns:
            New lines, oldest first, the participant's own excluded when
            they were posted through ``line_say``. Empty when nothing is new.

        Raises:
            RoomError: As ``lines_list``.

        Example:
            >>> for line in room.lines_fetch():  # doctest: +SKIP
            ...     print(line_render(line))
        """
        lines: list[SparkLine] = self.lines_list()
        with self.memory.lock:
            fresh: list[SparkLine] = [
                line for line in lines if line.messageId not in self.memory.seen
            ]
            self.memory.seen.update(line.messageId for line in fresh)
        return fresh

    def history_skip(self, keep: int) -> list[SparkLine]:
        """Mark what is already in the room as seen, returning only its tail.

        Called once on joining, so that a participant starts with the
        last few lines for context and is not replayed the whole room.

        Args:
            keep: How many of the most recent lines to return; 0 returns none.

        Returns:
            The last ``keep`` lines, oldest first.

        Raises:
            RoomError: As ``lines_list``.

        Example:
            >>> room.history_skip(0)  # doctest: +SKIP
            []
        """
        lines: list[SparkLine] = self.lines_fetch()
        return lines[len(lines) - keep :] if keep > 0 else []

    def line_say(self, text: str) -> SparkLine:
        """Post one line to the room.

        The line is remembered as seen, so the speaker is not shown their
        own words a second time by the next ``lines_fetch``.

        Args:
            text: What to say. Must contain something other than whitespace.

        Returns:
            The line as the server stored it, with the server's time, which
            is the proof it was sent and the stamp to show beside it.

        Raises:
            ValueError: If ``text`` is empty or only whitespace.
            RoomError: If the server cannot be reached or refuses the post.

        Example:
            >>> room.line_say("hello").author  # doctest: +SKIP
            'rudolph'
        """
        if not text.strip():
            raise ValueError("a line of chat cannot be empty")
        with self.memory.lock:
            try:
                response = self.client.post(
                    self.messagesPath,
                    json={"content": f"{SPARK_MARKER}{text}", "author": self.name},
                )
                response.raise_for_status()
                posted: WireMessage = WireMessage.model_validate_json(response.content)
            except (httpx.HTTPError, ValidationError) as error:
                raise RoomError(str(error)) from error
            self.memory.seen.add(posted.messageId)
        return SparkLine(
            messageId=posted.messageId,
            author=posted.author,
            text=posted.content.removeprefix(SPARK_MARKER),
            createdAt=posted.createdAt,
        )

    def lines_say(self, text: str) -> list[SparkLine]:
        """Post a text to the room, as one line or, when too long for one, in parts.

        A text longer than a line may hold is split by ``parts_split`` and
        its parts are posted in order. Posting stops at the first part the
        server does not take, so parts never arrive out of order or with a
        gap in the middle.

        Args:
            text: What to say. Must contain something other than whitespace.

        Returns:
            The lines as the server stored them, in order: one for a text
            that fits in a line, otherwise one for each part.

        Raises:
            ValueError: If ``text`` is empty or only whitespace.
            RoomError: If the server cannot be reached or refuses a post.
                When some parts had already been sent, the message says
                how many.

        Example:
            >>> len(room.lines_say("hello"))  # doctest: +SKIP
            1
        """
        parts: list[str] = parts_split(text)
        sent: list[SparkLine] = []
        for part in parts:
            try:
                sent.append(self.line_say(part))
            except RoomError as error:
                if len(parts) == 1:
                    raise
                raise RoomError(
                    f"part {len(sent) + 1} of {len(parts)} was not sent, nor any after it; "
                    f"{len(sent)} before it {'was' if len(sent) == 1 else 'were'}: {error}"
                ) from error
        return sent


def _break_find(window: str) -> int:
    """Find where to end a part of a long text within the most that fits.

    Args:
        window: The start of what is left of the text, as long as a part may be.

    Returns:
        How many characters of ``window`` the part takes: up to the last
        paragraph break in its later half, failing that the last end of a
        sentence, failing that the last space, and failing that all of it.
    """
    floor: int = int(len(window) * PART_BREAK_FLOOR)
    for pattern in (PARAGRAPH_BREAK, SENTENCE_BREAK, WORD_BREAK):
        ends: list[int] = [found.end() for found in pattern.finditer(window, floor)]
        if ends:
            return ends[-1]
    return len(window)


def parts_split(text: str, most: int = SAY_CHARS_MOST) -> list[str]:
    """Split a text too long for one line into marked parts that each fit.

    Only the client ever holds the whole of a long text, so the splitting
    is the client's to do. A part ends between paragraphs where it can,
    else at the end of a sentence, else between words, and each carries
    its place, ``(2/3)``, so a reader can tell the parts are one text and
    whether one is missing. The web client splits in the same way.

    Args:
        text: What to say.
        most: The most characters one line may hold, mark included. Must
            be more than twice the room a mark takes.

    Returns:
        ``text`` alone, unmarked, when it fits in one line. Otherwise the
        parts in order, each starting with its mark and none longer than
        ``most``.

    Raises:
        ValueError: If ``most`` leaves no room for text beside the mark.

    Example:
        >>> parts_split("One. Two. Three. Four. Five.", most=26)
        ['(1/3) One. Two.', '(2/3) Three. Four.', '(3/3) Five.']
        >>> parts_split("short")
        ['short']
    """
    if most <= 2 * PART_MARK_CHARS:
        raise ValueError(f"a line must hold more than {2 * PART_MARK_CHARS} characters to be split")
    if len(text) <= most:
        return [text]
    room: int = most - PART_MARK_CHARS
    pieces: list[str] = []
    rest: str = text.strip()
    while len(rest) > room:
        taken: int = _break_find(rest[:room])
        pieces.append(rest[:taken].rstrip())
        rest = rest[taken:].lstrip()
    if rest:
        pieces.append(rest)
    return [f"({place}/{len(pieces)}) {piece}" for place, piece in enumerate(pieces, start=1)]


def text_wrap(text: str, width: int) -> list[str]:
    """Break text into rows no wider than a width, at word boundaries.

    Each line of the text is wrapped on its own, so a line break the
    speaker typed is kept. A single word longer than the width is cut,
    since there is no boundary to break it at.

    Args:
        text: What to wrap; may contain newlines.
        width: Most characters a row may hold; at least 1.

    Returns:
        The rows, in order. An empty line of text yields one empty row.

    Example:
        >>> text_wrap("the quick brown fox", 10)
        ['the quick', 'brown fox']
    """
    rows: list[str] = []
    for paragraph in text.split("\n"):
        rows.extend(
            textwrap.wrap(paragraph, width, break_long_words=True, break_on_hyphens=False) or [""]
        )
    return rows


def width_measure() -> int | None:
    """Measure how wide a line may be drawn, when output is a terminal.

    Returns:
        The terminal's width in columns, or None when output is not a
        terminal and text should be left unwrapped.
    """
    if not sys.stdout.isatty():
        return None
    return shutil.get_terminal_size().columns


def line_render(
    line: SparkLine,
    flat: bool = False,
    palette: Palette | None = None,
    width: int | None = None,
) -> str:
    """Render one line of chat for a terminal or a pipe.

    Args:
        line: The line to render.
        flat: When True the result is exactly one physical line, with any
            newline in the text written as the two characters ``\\n``, so
            a program reading a pipe gets one line of chat per line read.
            When False a multi-line text keeps its newlines, each
            continuation indented.
        palette: Colors for the time and the speaker; None renders plain.
        width: Columns available. When given and not ``flat``, the text
            is wrapped at word boundaries to fit, and every row after the
            first is indented to start under the first word of the text,
            clear of the time and the speaker. None leaves long text to
            the terminal, and a width too narrow to leave
            ``WRAP_WIDTH_MINIMUM`` columns for the text is ignored.

    Returns:
        ``HH:MM author> text``, the time in the local timezone. With a
        palette the time is drawn in its quiet color and the speaker,
        with the ``>`` that follows, in that speaker's own.

    Example:
        >>> moment = datetime(2026, 12, 20, 14, 2).astimezone()
        >>> line_render(SparkLine("m1", "muse", "hello", moment))
        '14:02 muse> hello'
        >>> line_render(SparkLine("m1", "muse", "one\\ntwo", moment), flat=True)
        '14:02 muse> one\\\\ntwo'
        >>> wide = SparkLine("m1", "muse", "the quick brown fox jumps over the lazy dog", moment)
        >>> print(line_render(wide, width=36))
        14:02 muse> the quick brown fox
                    jumps over the lazy dog
    """
    stamp: str = line.createdAt.astimezone().strftime("%H:%M")
    speaker: str = f"{line.author}>"
    indent: int = len(stamp) + 1 + len(speaker) + 1
    text: str
    if flat:
        text = line.text.replace("\n", "\\n")
    elif width is not None and width - 1 - indent >= WRAP_WIDTH_MINIMUM:
        # One column is left free: a row that exactly fills a terminal makes
        # some of them wrap the cursor and leave a blank row behind it.
        text = ("\n" + " " * indent).join(text_wrap(line.text, width - 1 - indent))
    else:
        text = line.text.replace("\n", "\n    ")
    if palette is not None:
        stamp = text_color(stamp, palette.time)
        speaker = text_color(speaker, speaker_color(line.author, palette))
    return f"{stamp} {speaker} {text}"


def names_recent(lines: list[SparkLine], now: datetime) -> list[str]:
    """List who has spoken within ``WHO_WINDOW`` of a moment.

    The list has no presence of its own, so this is the best available
    answer to "who is here": a silent listener does not appear in it.

    Args:
        lines: Lines of chat, in any order.
        now: The moment to measure back from, timezone-aware.

    Returns:
        Distinct author names, sorted. Empty if nobody spoke in the window.

    Example:
        >>> now = datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc)
        >>> old = SparkLine("m1", "duet", "hi", now - timedelta(hours=1))
        >>> new = SparkLine("m2", "muse", "hi", now - timedelta(minutes=1))
        >>> names_recent([old, new], now)
        ['muse']
    """
    return sorted({line.author for line in lines if now - line.createdAt <= WHO_WINDOW})


def name_resolve(given: str | None) -> str:
    """Choose the name to speak under, and check it.

    Args:
        given: Name from ``--name``, or None to fall back to
            ``MUSINGS_SPARK_NAME`` and then to the login name.

    Returns:
        A name matching ``NAME_PATTERN``.

    Raises:
        ValueError: If the chosen name does not match ``NAME_PATTERN``.

    Example:
        >>> name_resolve("muse")
        'muse'
    """
    name: str = given or os.environ.get("MUSINGS_SPARK_NAME", "") or getpass.getuser()
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"spark name {name!r} is not usable: 1 to 32 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return name


READLINE_HIDE_START: str = "\x01"
READLINE_HIDE_END: str = "\x02"
TIME_COLUMNS: int = len("HH:MM ")


@dataclass(frozen=True)
class Prompt:
    """The input prompt, in the three forms its three users need.

    The prompt is indented by the width of a time, so that what is typed
    starts in the same column as the text of every line above it, and the
    stamp that replaces a sent line lands without anything moving.

    Attributes:
        plain: The prompt without color, whose length is its width on screen.
        shown: The prompt as written straight to the terminal, with color.
        asked: The prompt as handed to ``input``. With ``readline`` each
            color sequence is bracketed by the markers that tell it the
            sequence takes no columns, without which it misplaces the
            cursor on a long or recalled line.

    Example:
        >>> prompt_build("rudolph", None).plain
        '      rudolph> '
    """

    plain: str
    shown: str
    asked: str


def prompt_build(name: str, palette: Palette | None) -> Prompt:
    """Build the input prompt for a participant.

    Args:
        name: The name the participant speaks under.
        palette: Colors; with one the name is drawn in the participant's
            own speaker color, as it is on their lines. None is plain.

    Returns:
        The prompt in its plain, shown and asked forms. Without a palette
        the three are the same string.

    Example:
        >>> prompt_build("rudolph", None).asked
        '      rudolph> '
    """
    plain: str = f"{' ' * TIME_COLUMNS}{name}> "
    if palette is None:
        return Prompt(plain=plain, shown=plain, asked=plain)
    start: str = f"\x1b[38;5;{speaker_color(name, palette)}m"
    shown: str = f"{' ' * TIME_COLUMNS}{start}{name}>{COLOR_RESET} "
    if readline is None:
        return Prompt(plain=plain, shown=shown, asked=shown)
    asked: str = (
        f"{' ' * TIME_COLUMNS}{READLINE_HIDE_START}{start}{READLINE_HIDE_END}{name}>"
        f"{READLINE_HIDE_START}{COLOR_RESET}{READLINE_HIDE_END} "
    )
    return Prompt(plain=plain, shown=shown, asked=asked)


def incoming_print(text: str, prompt: str) -> None:
    """Print text that arrived while the user may be typing.

    On a terminal with ``readline`` the half-typed input line is erased,
    the text is printed in its place, and the prompt and the typed text
    are drawn again beneath it. Anywhere else the text is simply printed.

    Args:
        text: What to print, without a trailing newline.
        prompt: The prompt ``input`` is currently showing, in the form
            that can be written straight to the terminal.
    """
    if readline is None or not sys.stdout.isatty():
        print(text, flush=True)
        return
    sys.stdout.write(f"{CLEAR_LINE}{text}\n{prompt}{readline.get_line_buffer()}")
    sys.stdout.flush()


def sent_print(line: SparkLine, prompt: str, typed: str, palette: Palette | None = None) -> None:
    """Show a line just sent as the room has it, with the server's time.

    On a terminal the row or rows holding the prompt and the typed text
    are replaced by the rendered line, so the screen reads as one
    transcript in which the speaker's lines are stamped like everyone
    else's. Anywhere else the rendered line is simply printed, since
    typed input is not echoed there.

    Args:
        line: The line as the server stored it.
        prompt: The prompt the text was typed at, without color, so
            that its length is its width on screen.
        typed: The text exactly as typed, used to count the rows to replace.
        palette: Colors for the rendered line; None renders plain.
    """
    rendered: str = line_render(line, palette=palette, width=width_measure())
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        print(rendered, flush=True)
        return
    columns: int = max(shutil.get_terminal_size().columns, 1)
    rows: int = (len(prompt) + len(typed)) // columns + 1
    sys.stdout.write(f"{CURSOR_UP.format(rows=rows)}{CLEAR_BELOW}{rendered}\n")
    sys.stdout.flush()


class RoomWatch:
    """Poll a room and hand each new line to a callback, reporting outages once.

    Attributes:
        room: The room polled.
        interval: Seconds between polls.
        onLine: Called with each new line, in order.
        onNotice: Called with a short notice when the room is lost and
            again when it is back, never once per failed poll.

    Example:
        >>> watch = RoomWatch(room, 2.0, print, print)  # doctest: +SKIP
        >>> watch.start()  # doctest: +SKIP
    """

    def __init__(
        self,
        room: Room,
        interval: float,
        onLine: Callable[[SparkLine], None],
        onNotice: Callable[[str], None],
    ) -> None:
        """Prepare a watch; nothing is polled until it is started or stepped.

        Args:
            room: The room to poll.
            interval: Seconds between polls.
            onLine: Called with each new line, in order.
            onNotice: Called with outage and recovery notices.
        """
        self.room: Room = room
        self.interval: float = interval
        self.onLine: Callable[[SparkLine], None] = onLine
        self.onNotice: Callable[[str], None] = onNotice
        self._stopped: threading.Event = threading.Event()
        self._lost: bool = False
        self._thread: threading.Thread | None = None

    def room_poll(self) -> None:
        """Poll once, delivering new lines or noting a change in reachability.

        Example:
            >>> watch.room_poll()  # doctest: +SKIP
        """
        try:
            lines: list[SparkLine] = self.room.lines_fetch()
        except RoomError as error:
            if not self._lost:
                self._lost = True
                self.onNotice(f"spark: lost the room ({error}); still trying")
            return
        if self._lost:
            self._lost = False
            self.onNotice("spark: back in the room")
        for line in lines:
            self.onLine(line)

    def polls_run(self) -> None:
        """Poll until stopped, waiting ``interval`` seconds between polls.

        Example:
            >>> watch.polls_run()  # doctest: +SKIP
        """
        while not self._stopped.is_set():
            self.room_poll()
            self._stopped.wait(self.interval)

    def start(self) -> None:
        """Begin polling on a daemon thread.

        Example:
            >>> watch.start()  # doctest: +SKIP
        """
        self._thread = threading.Thread(target=self.polls_run, name="spark-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop polling and wait briefly for the thread to end.

        Example:
            >>> watch.stop()  # doctest: +SKIP
        """
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=REQUEST_TIMEOUT_SECONDS)


def who_print(room: Room) -> None:
    """Print who has spoken in the room lately, for ``/who``.

    Args:
        room: The room to ask.
    """
    try:
        names: list[str] = names_recent(room.lines_list(), datetime.now(timezone.utc))
    except RoomError as error:
        print(f"spark: cannot read the room: {error}", file=sys.stderr)
        return
    minutes: int = int(WHO_WINDOW.total_seconds() // 60)
    if names:
        print(f"spoke in the last {minutes} minutes: {', '.join(names)}")
    else:
        print(f"nobody has spoken in the last {minutes} minutes")


HELP_TEXT: str = (
    "/who            who has spoken lately\n"
    "/room           say which room this is\n"
    "/room NAME      go to a room, making it if it is not there\n"
    "/rooms          list the rooms\n"
    "/save NAME      save the room under a name; the room carries on\n"
    "/history        list saved rooms and archives\n"
    "/restore NAME   bring a saved or archived room back; the current one is archived\n"
    "/clear          empty the room into an archive\n"
    "/topic          say what the room is for\n"
    "/topic TEXT     set what the room is for; it is said in the room\n"
    "/topic off      clear the room's topic\n"
    "/timer          say whether the room has a timer\n"
    "/timer 300 TEXT say TEXT whenever the room has been quiet for 300 seconds (also 5m, 1h)\n"
    "/timer 300      the same, speaking of the room's topic\n"
    "/timer off      stop the room's timer\n"
    "/quit           leave (also /exit, Ctrl-D)"
)
HTTP_ERROR_FLOOR: int = 400
TIMER_PATTERN: re.Pattern[str] = re.compile(r"^(\d+)([smh]?)(?:\s+(.+))?$", re.DOTALL)
TOPIC_MAXIMUM: int = 300
TIMER_UNIT_SECONDS: dict[str, int] = {"": 1, "s": 1, "m": 60, "h": 3600}
TIMER_QUOTES: str = "\"'"


def _history_call(room: Room, method: str, path: str, name: str | None = None) -> httpx.Response:
    """Send one room-management request and refuse on any failure.

    Args:
        room: The room, for its client.
        method: HTTP method.
        path: Full route, such as ``/room/save`` or ``/rooms``.
        name: A room name to send as the body, if the route takes one.

    Returns:
        The successful answer.

    Raises:
        RoomError: When the server cannot be reached or answers with an
            error, carrying its explanation.
    """
    try:
        response: httpx.Response = room.client.request(
            method, path, json={"name": name} if name is not None else None
        )
    except httpx.HTTPError as error:
        raise RoomError(str(error) or type(error).__name__) from error
    if response.status_code >= HTTP_ERROR_FLOOR:
        try:
            detail: object = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        if response.status_code in (401, 403):
            detail = "only the holder of the service token may do that"
        raise RoomError(detail if isinstance(detail, str) else f"status {response.status_code}")
    return response


def history_report(room: Room, command: str, name: str | None) -> str:
    """Carry out one room-history command and describe what happened.

    Args:
        room: The room to act on.
        command: ``save``, ``history``, ``restore`` or ``clear``.
        name: The room name for ``save`` and ``restore``; ignored otherwise.

    Returns:
        A line, or for ``history`` several, to show the person.

    Raises:
        RoomError: When the server refuses or cannot be reached.

    Example:
        >>> history_report(room, "save", "before-the-demo")  # doctest: +SKIP
        'saved 12 messages as before-the-demo'
    """
    if command == "save":
        saved = _history_call(room, "POST", f"{room.historyPath}/save", name).json()
        return f"saved {saved['message_count']} messages as {saved['name']}"
    if command == "restore":
        restored = _history_call(room, "POST", f"{room.historyPath}/restore", name).json()
        kept: str = (
            f"; the room it replaced is archived as {restored['archive']}"
            if restored["archive"]
            else ""
        )
        return f"restored {restored['restored']} messages from {name}{kept}"
    if command == "clear":
        cleared = _history_call(room, "POST", f"{room.historyPath}/clear").json()
        if cleared["archive"] is None:
            return "the room was already empty"
        return f"cleared {cleared['cleared']} messages; archived as {cleared['archive']}"
    entries = _history_call(room, "GET", f"{room.historyPath}/saved").json()
    if not entries:
        return "nothing saved or archived yet"
    return "\n".join(
        f"{entry['kind']:7}  {entry['name']:24}  {entry['message_count']:4} messages  "
        f"{entry['saved_at'][:16].replace('T', ' ')}Z"
        for entry in entries
    )


@dataclass(frozen=True)
class TimerRequest:
    """What a typed ``/timer`` asks for.

    Attributes:
        seconds: Silence, in seconds, before the timer speaks.
        text: The line it says; empty for a timer that speaks of the
            room's topic.

    Example:
        >>> TimerRequest(300, "keep going").seconds
        300
    """

    seconds: int
    text: str


def timerRequest_parse(argument: str) -> TimerRequest | None:
    """Read what follows ``/timer`` when it sets one.

    Args:
        argument: The rest of the line: a whole number, with ``s``, ``m``
            or ``h`` after it if wanted, then the line to say, which may
            be in quotes. With no line, the timer speaks of the topic.

    Returns:
        The request, or None if the argument is not of that form.

    Example:
        >>> timerRequest_parse('300s "keep the conversation going"')
        TimerRequest(seconds=300, text='keep the conversation going')
        >>> timerRequest_parse("5m anyone?").seconds
        300
        >>> timerRequest_parse("300")
        TimerRequest(seconds=300, text='')
        >>> timerRequest_parse("soon") is None
        True
    """
    found: re.Match[str] | None = TIMER_PATTERN.match(argument.strip())
    if found is None:
        return None
    text: str = (found.group(3) or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in TIMER_QUOTES:
        text = text[1:-1].strip()
    return TimerRequest(int(found.group(1)) * TIMER_UNIT_SECONDS[found.group(2)], text)


def timer_describe(timer: dict[str, object]) -> str:
    """Say in a line what a room's timer is, from the server's account of it.

    Args:
        timer: The answer of a timer route.

    Returns:
        A sentence for the person.

    Example:
        >>> timer_describe({"active": False})
        'this room has no timer'
    """
    if not timer.get("active"):
        return "this room has no timer"
    says: str = f"says: {timer['text']}" if timer["text"] else "speaks of the room's topic"
    return (
        f"after {timer['seconds']} seconds of quiet the timer {says} "
        f"(set by {timer['set_by']}; {timer['unanswered']} of {timer['limit']} nudges unanswered)"
    )


def timer_report(room: Room, argument: str) -> str:
    """Carry out a ``/timer`` command and describe what happened.

    Args:
        room: The room to act on.
        argument: What followed ``/timer``: nothing to show the timer,
            ``off`` to stop it, or seconds and a line to set it.

    Returns:
        A line to show the person.

    Raises:
        RoomError: When the server refuses or cannot be reached.

    Example:
        >>> timer_report(room, "300 keep going")  # doctest: +SKIP
        'after 300 seconds of quiet the timer says: keep going (set by rudolph; 0 of 5 nudges unanswered)'
    """
    path: str = f"{address_parse(room.roomName).path}/timer"
    if not argument:
        return timer_describe(_history_call(room, "GET", path).json())
    if argument == "off":
        _history_call(room, "DELETE", path)
        return "the timer is off"
    request: TimerRequest | None = timerRequest_parse(argument)
    if request is None:
        return 'use /timer 300 "a line to say", /timer off, or /timer alone to see it'
    try:
        response: httpx.Response = room.client.put(
            path, json={"seconds": request.seconds, "text": request.text, "set_by": room.name}
        )
    except httpx.HTTPError as error:
        raise RoomError(str(error) or type(error).__name__) from error
    if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
        raise RoomError("the wait must be 60 seconds to a day, and the line at most 500 characters")
    if response.status_code == httpx.codes.BAD_REQUEST:
        raise RoomError("give the timer a line to say, or set the room's topic first with /topic")
    if response.status_code >= HTTP_ERROR_FLOOR:
        raise RoomError(f"status {response.status_code}")
    return timer_describe(response.json())


def topic_report(room: Room, argument: str) -> str:
    """Carry out a ``/topic`` command and describe what happened.

    Args:
        room: The room to act on.
        argument: What followed ``/topic``: nothing to show the topic,
            ``off`` to clear it, or the topic to set.

    Returns:
        A line to show the person.

    Raises:
        RoomError: When the server refuses or cannot be reached.

    Example:
        >>> topic_report(room, "plan the harbor demo")  # doctest: +SKIP
        'the topic is: plan the harbor demo'
    """
    path: str = f"{address_parse(room.roomName).path}/topic"
    if not argument:
        known: str = str(_history_call(room, "GET", path).json()["topic"])
        return f"the topic is: {known}" if known else "this room has no topic"
    if argument == "off":
        _history_call(room, "DELETE", f"{path}?set_by={room.name}")
        return "the topic is cleared"
    if len(argument) > TOPIC_MAXIMUM:
        return f"a topic is at most {TOPIC_MAXIMUM} characters"
    try:
        response: httpx.Response = room.client.put(
            path, json={"text": argument, "set_by": room.name}
        )
    except httpx.HTTPError as error:
        raise RoomError(str(error) or type(error).__name__) from error
    if response.status_code >= HTTP_ERROR_FLOOR:
        raise RoomError(f"status {response.status_code}")
    return f"the topic is: {response.json()['topic']}"


def rooms_report(room: Room) -> str:
    """List the rooms on the server, marking the one this participant is in.

    Args:
        room: The room the person is in.

    Returns:
        One line for each room: the word to give ``/room`` to go there,
        which names the organisation where the name alone would not
        do, how many messages it holds and when the newest was posted.

    Raises:
        RoomError: When the server refuses or cannot be reached.

    Example:
        >>> print(rooms_report(room))  # doctest: +SKIP
        * main                         42 messages  2026-12-27 16:23Z
          reza/studio                   3 messages  2026-12-31 09:12Z
    """
    lines: list[str] = []
    for entry in _history_call(room, "GET", "/rooms").json():
        # A server from before organisations says nothing of them: every room is its own.
        address: str = address_build(entry.get("org", HOUSE_ORG), entry["name"])
        isHere: bool = room.roomName in (address, f"{entry.get('org', HOUSE_ORG)}/{entry['name']}")
        lines.append(
            f"{'*' if isHere else ' '} {address:24}  {entry['message_count']:4} messages  "
            + (f"{entry['last_at'][:16].replace('T', ' ')}Z" if entry["last_at"] else "empty")
        )
    return "\n".join(lines)


def room_change(room: Room, watchRoom: Room, roomName: str) -> list[SparkLine]:
    """Go to another room, making it if it is not there.

    Both of the participant's views are turned to the new room. The
    watch must be stopped while this runs, so that a poll of the old
    room cannot land in the new one.

    Args:
        room: The view the participant speaks through.
        watchRoom: The view polled for others' lines.
        roomName: The room to go to.

    Returns:
        Every line already in the new room, oldest first, now marked as seen.

    Raises:
        RoomError: When the room cannot be made or read. The participant
            is then still in the room they were in.

    Example:
        >>> room_change(room, watchRoom, "sketches")  # doctest: +SKIP
        []
    """
    if roomName != MAIN_ROOM:
        asked: RoomAddress = address_parse(roomName)
        _history_call(room, "POST", asked.collectionPath, asked.name)
    previous: str = room.roomName
    room.room_enter(roomName)
    watchRoom.room_enter(roomName)
    try:
        return watchRoom.lines_fetch()
    except RoomError:
        room.room_enter(previous)
        watchRoom.room_enter(previous)
        watchRoom.lines_fetch()
        raise


def command_run(room: Room, text: str) -> None:
    """Carry out a slash command typed in the room, and print the outcome.

    A line that starts with a slash is never posted to the room, so a
    mistyped command cannot end up as something said.

    Args:
        room: The room the person is in.
        text: The line typed, starting with a slash.
    """
    command, _, argument = text[1:].partition(" ")
    name: str = argument.strip()
    if command == "who":
        who_print(room)
    elif command == "help":
        print(HELP_TEXT)
    elif command == "room":
        print(f"spark: in the room {room.roomName}; /room NAME goes to another, /rooms lists them")
    elif command == "rooms":
        try:
            print(rooms_report(room))
        except RoomError as error:
            print(f"spark: /rooms failed: {error}", file=sys.stderr)
    elif command == "timer":
        try:
            print(timer_report(room, name))
        except RoomError as error:
            print(f"spark: /timer failed: {error}", file=sys.stderr)
    elif command == "topic":
        try:
            print(topic_report(room, name))
        except RoomError as error:
            print(f"spark: /topic failed: {error}", file=sys.stderr)
    elif command in ("save", "restore") and not name:
        print(f"spark: /{command} needs a name, as in /{command} before-the-demo")
    elif command in ("save", "restore", "history", "clear"):
        try:
            print(history_report(room, command, name or None))
        except RoomError as error:
            print(f"spark: /{command} failed: {error}", file=sys.stderr)
    else:
        print(f"spark: no command /{command}; /help lists them")


def conversation_run(
    room: Room, watchRoom: Room, interval: float, history: int, palette: Palette | None = None
) -> int:
    """Run the interactive room until the user leaves.

    Args:
        room: The room used to say lines, on the calling thread.
        watchRoom: A second view of the same room with its own HTTP
            client and the same memory, polled from the watch thread.
        interval: Seconds between polls.
        history: How many earlier lines to show on joining.
        palette: Colors for the lines shown; None shows them plain.

    Returns:
        Process exit status: 0 after a normal leave, 1 if the room could
        not be read on joining.
    """
    prompt: Prompt = prompt_build(room.name, palette)
    try:
        earlier: list[SparkLine] = watchRoom.history_skip(history)
    except RoomError as error:
        print(f"spark: cannot join the room: {error}", file=sys.stderr)
        return 1
    serverVersion: str = serverVersion_fetch(room.client)
    print(f"\n{splash_render(room.name, str(room.client.base_url), palette, serverVersion)}\n")
    for line in earlier:
        print(line_render(line, palette=palette, width=width_measure()))
    print("spark: in the room as " + room.name + "; /help lists commands, /quit or Ctrl-D leaves")
    if room.roomName != MAIN_ROOM:
        print(f"spark: this is the room {room.roomName}")

    def watch_begin() -> RoomWatch:
        started = RoomWatch(
            watchRoom,
            interval,
            onLine=lambda line: incoming_print(
                line_render(line, palette=palette, width=width_measure()), prompt.shown
            ),
            onNotice=lambda notice: incoming_print(notice, prompt.shown),
        )
        started.start()
        return started

    watch: RoomWatch = watch_begin()
    try:
        while True:
            try:
                typed: str = input(prompt.asked)
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue
            text: str = typed.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                break
            if text.startswith("/room "):
                target: str = text.removeprefix("/room ").strip()
                watch.stop()
                try:
                    found: list[SparkLine] = room_change(room, watchRoom, target)
                except RoomError as error:
                    print(f"spark: /room failed: {error}", file=sys.stderr)
                else:
                    print(f"spark: now in the room {target}")
                    for line in found[len(found) - history :] if history > 0 else []:
                        print(line_render(line, palette=palette, width=width_measure()))
                watch = watch_begin()
                continue
            if text.startswith("/"):
                command_run(room, text)
                continue
            try:
                sent: list[SparkLine] = room.lines_say(text)
            except RoomError as error:
                print(f"spark: not sent: {error}", file=sys.stderr)
                continue
            # Only the first replaces the rows the typed text took; the rest follow it.
            sent_print(sent[0], prompt.plain, typed, palette)
            for part in sent[1:]:
                print(line_render(part, palette=palette, width=width_measure()), flush=True)
    finally:
        watch.stop()
    return 0


def listening_run(room: Room, interval: float, history: int, palette: Palette | None = None) -> int:
    """Print the room to stdout, one line of chat per line, until interrupted.

    Args:
        room: The room to listen to.
        interval: Seconds between polls.
        history: How many earlier lines to print first.
        palette: Colors for the lines printed; None prints them plain,
            which is what a pipe gets.

    Returns:
        Process exit status: 0 when interrupted, 1 if the room could not
        be read on joining.
    """
    try:
        earlier: list[SparkLine] = room.history_skip(history)
    except RoomError as error:
        print(f"spark: cannot join the room: {error}", file=sys.stderr)
        return 1
    for line in earlier:
        print(line_render(line, flat=True, palette=palette), flush=True)
    watch = RoomWatch(
        room,
        interval,
        onLine=lambda line: print(line_render(line, flat=True, palette=palette), flush=True),
        onNotice=lambda notice: print(notice, file=sys.stderr, flush=True),
    )
    try:
        watch.polls_run()
    except KeyboardInterrupt:
        pass
    return 0


def screen_try(
    room: Room,
    watchRoom: Room,
    interval: float,
    history: int | None,
    palette: Palette | None,
) -> int | None:
    """Run the conversation on the full screen, if this terminal can show one.

    Args:
        room: The view the participant speaks through.
        watchRoom: The view polled for others' lines.
        interval: Seconds between polls.
        history: The most earlier lines to load; None for the screen's own default.
        palette: Colors; None draws without color.

    Returns:
        The exit status of the conversation, or None when the full
        screen is not to be had: there is no ``curses`` here, as on
        Windows, or the terminal cannot be driven by it.

    Example:
        >>> screen_try(room, watchRoom, 2.0, None, None)  # doctest: +SKIP
        0
    """
    try:
        # Imported here because curses is missing on some platforms, and
        # the line mode, --say and --listen must work without it.
        import curses  # noqa: PLC0415

        from client.spark_screen import screen_run  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return screen_run(room, watchRoom, interval, history, palette)
    except curses.error:
        # Whatever the screen read before it failed has not been shown to
        # anyone, so the line mode that follows must be handed it again.
        with room.memory.lock:
            room.memory.seen.clear()
        return None


def spark_run(argv: list[str] | None = None) -> None:
    """Run spark: join the room, say one line, or listen.

    Args:
        argv: Argument list; None means sys.argv.

    Raises:
        SystemExit: Always, with status 0 on success, 1 when the room
            cannot be reached, and 2 for a usage error or missing settings.

    Example:
        >>> spark_run(["--say", "hello"])  # doctest: +SKIP
    """
    # Before the options are built, since their defaults are read from the
    # environment: without this, spark's own settings in .env were ignored
    # and only the address and token, read later, were taken from it.
    env_load()
    parser = argparse.ArgumentParser(
        description="A chat room over the musings message list: type to everyone listening."
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Name others see. Default: MUSINGS_SPARK_NAME, then your login name.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--say", metavar="TEXT", default=None, help="Post one line and exit.")
    mode.add_argument(
        "--listen",
        action="store_true",
        help="Print the room to stdout, one line of chat per line, and read no input.",
    )
    mode.add_argument(
        "--await",
        dest="awaitLines",
        action="store_true",
        help="Wait until someone else says something in any room, print it, and exit: "
        "0 with the lines, 3 if --timeout passed with nothing said. Lines said between "
        "two runs are handed over by the second, since the place reached is kept in a file.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=AWAIT_TIMEOUT_SECONDS,
        help=f"With --await: longest to wait, in seconds (default {AWAIT_TIMEOUT_SECONDS:g}); "
        "0 looks once.",
    )
    parser.add_argument(
        "--cursor",
        type=Path,
        default=None,
        metavar="FILE",
        help="With --await: where the place reached is kept between runs "
        "(default ~/.musings/await-NAME.cursor).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=INTERVAL_DEFAULT_SECONDS,
        help=f"Seconds between polls of the room (default {INTERVAL_DEFAULT_SECONDS:g}).",
    )
    parser.add_argument(
        "--history",
        type=int,
        default=None,
        help=f"Earlier lines to show on joining (default {HISTORY_DEFAULT_LINES}, "
        "or 0 with --listen).",
    )
    parser.add_argument(
        "--room",
        default=os.environ.get("MUSINGS_SPARK_ROOM") or MAIN_ROOM,
        help=f"Room to be in (default: MUSINGS_SPARK_ROOM, then {MAIN_ROOM}, which is the "
        "room every agent reads). ORG/NAME names a room with its organisation, as "
        "reza/studio, for one the name alone does not reach. With --say and --listen the "
        "room must exist; in conversation it is made if it does not.",
    )
    parser.add_argument(
        "--colors",
        metavar="NAME:COLOR,...",
        default=os.environ.get("MUSINGS_SPARK_COLORS") or "",
        help="Colors of your own choosing for particular speakers, as in "
        "muse:213,instinct:114, where a color is a number from the 256-color "
        "terminal palette. Anyone not named keeps the color their name gives "
        "them (default: MUSINGS_SPARK_COLORS).",
    )
    parser.add_argument(
        "--ui",
        choices=UI_CHOICES,
        default=os.environ.get("MUSINGS_SPARK_UI") or UI_DEFAULT,
        help="How a conversation is shown: screen takes the whole terminal, with a "
        "status bar and scrollback; line prints each line as it comes; auto is screen "
        f"on a terminal that can do it and line otherwise (default: MUSINGS_SPARK_UI, "
        f"then {UI_DEFAULT}). --say and --listen are not affected.",
    )
    parser.add_argument("--version", action="version", version=f"spark {__version__}")
    parser.add_argument(
        "--mode",
        choices=sorted(PALETTES),
        default=os.environ.get("MUSINGS_SPARK_MODE") or MODE_DEFAULT,
        help="Background of your terminal, which decides the colors of the time and "
        f"the speaker (default: MUSINGS_SPARK_MODE, then {MODE_DEFAULT}). Output to a "
        "pipe is never colored, and NO_COLOR turns color off.",
    )
    args = parser.parse_args(argv)
    if args.ui not in UI_CHOICES:
        parser.error(f"MUSINGS_SPARK_UI must be one of {list(UI_CHOICES)}, not {args.ui!r}")
    if args.mode not in PALETTES:
        parser.error(f"MUSINGS_SPARK_MODE must be one of {sorted(PALETTES)}, not {args.mode!r}")
    try:
        pins: tuple[tuple[str, int], ...] = pins_parse(args.colors)
    except ValueError as error:
        parser.error(f"--colors, or MUSINGS_SPARK_COLORS: {error}")
    palette: Palette | None = palette_choose(args.mode, pins=pins)
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")
    if args.history is not None and args.history < 0:
        parser.error("--history cannot be negative")
    try:
        name: str = name_resolve(args.name)
    except ValueError as error:
        parser.error(str(error))
    room = Room(transport.client_build(timeout=REQUEST_TIMEOUT_SECONDS), name, roomName=args.room)
    if args.say is not None:
        try:
            said: list[SparkLine] = room.lines_say(args.say)
        except ValueError as error:
            parser.error(str(error))
        except RoomError as error:
            print(f"spark: not sent: {error}", file=sys.stderr)
            raise SystemExit(1) from error
        if len(said) > 1:
            print(
                f"spark: too long for one line; sent as {len(said)} lines, marked (1/{len(said)}) to ({len(said)}/{len(said)})",
                file=sys.stderr,
            )
        raise SystemExit(0)
    if args.awaitLines:
        if args.timeout < 0:
            parser.error("--timeout cannot be negative")
        # Imported here because that module builds on this one.
        from client.spark_await import await_run

        raise SystemExit(await_run(room.client, name, args.timeout, args.interval, args.cursor))
    if args.listen:
        raise SystemExit(listening_run(room, args.interval, args.history or 0, palette))
    history: int = HISTORY_DEFAULT_LINES if args.history is None else args.history
    watchRoom = Room(
        transport.client_build(timeout=REQUEST_TIMEOUT_SECONDS), name, room.memory, args.room
    )
    if args.room != MAIN_ROOM:
        try:
            asked: RoomAddress = address_parse(args.room)
            _history_call(room, "POST", asked.collectionPath, asked.name)
        except RoomError as error:
            print(f"spark: cannot join the room {args.room}: {error}", file=sys.stderr)
            raise SystemExit(1) from error
    if args.ui != "line" and sys.stdin.isatty() and sys.stdout.isatty():
        status: int | None = screen_try(room, watchRoom, args.interval, args.history, palette)
        if status is not None:
            raise SystemExit(status)
        if args.ui == "screen":
            print("spark: this terminal cannot show the full screen; using lines", file=sys.stderr)
    raise SystemExit(conversation_run(room, watchRoom, args.interval, history, palette))


if __name__ == "__main__":
    spark_run()
