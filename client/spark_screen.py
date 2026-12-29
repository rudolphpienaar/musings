"""The full-screen face of spark: a room laid out as an IRC client lays one out.

``spark`` began by printing each line of the room as it arrived and
asking for the next line with ``input``. That works anywhere, and it is
still what a pipe gets, but a conversation of five participants scrolls
past its own prompt and says nothing about who is there or what is
waiting in another room.

This module draws the room on the whole terminal instead. The layout is
the one irssi and WeeChat arrived at for Internet Relay Chat, and for
the same reasons. Names sit right-aligned in a column of their own with
a rule beside them, so the eye finds who spoke without reading across;
text that wraps hangs under the text, not under the name. A status bar
says what the time is, who the participant is, which room this is, who
has spoken lately and which other rooms hold something unread. The line
being typed stays at the bottom, with editing and a history, while the
room moves above it. A line that names the participant is marked.

It relates to the rest of ``spark`` as a second view of the same model.
The ``Room``, the ``RoomWatch`` that polls it and the slash commands are
those of ``client.spark``; nothing here talks to the server in a way the
line mode does not. Everything that decides what goes where is a plain
function of entries and a width, tested without a terminal, and the
part that needs one, ``Screen``, only draws what those functions return.

Key components:
    - Span, Row: one styled run of text, and one row of the screen.
    - Notice: a line from spark itself, such as a command's answer.
    - entries_layout: turn the room's entries into rows for a width.
    - statusBar_render, titleBar_render: the two bars.
    - InputLine: the line being typed, its cursor and its history.
    - unread_count: what is waiting in the other rooms.
    - Screen: the curses terminal that draws the rows and reads the keys.
    - screen_run: run a conversation on the full screen.

Typical usage:
    status = screen_run(room, watchRoom, interval=2.0, history=None, palette=palette)

Dependencies:
    The standard library's ``curses``, which exists on Linux and macOS
    and not on Windows, where ``spark`` keeps to its line mode. Times
    are shown in the terminal's local time zone. Width is counted in
    terminal columns, with East Asian wide characters as two.
"""

from __future__ import annotations

import contextlib
import curses
import io
import locale
import os
import queue
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Literal

from client.spark import (
    Palette,
    Room,
    RoomError,
    RoomWatch,
    SparkLine,
    _history_call,
    command_run,
    names_recent,
    room_change,
    serverVersion_fetch,
    speaker_color,
    text_wrap,
)

TIME_WIDTH: int = 5
NICK_WIDTH_MINIMUM: int = 3
NICK_WIDTH_MAXIMUM: int = 12
RULE: str = "│"
NOTICE_NICK: str = "-!-"
NICK_CUT_MARK: str = "+"
TEXT_WIDTH_MINIMUM: int = 10
SCREEN_WIDTH_MINIMUM: int = 30
SCREEN_HEIGHT_MINIMUM: int = 5
SCROLLBACK_LOAD_LINES: int = 500
SCROLLBACK_KEEP_LINES: int = 5000
INPUT_HISTORY_KEEP: int = 200
INPUT_PROMPT: str = "> "
KEY_WAIT_MILLISECONDS: int = 100
ROOMS_POLL_SECONDS: float = 10.0
# The server's version is asked for once in this many looks at the rooms: every five minutes.
VERSION_EVERY_POLLS: int = 30
EVERYONE_NAMES: tuple[str, ...] = ("all", "everyone")
BASIC_COLORS: tuple[int, ...] = (
    curses.COLOR_CYAN,
    curses.COLOR_GREEN,
    curses.COLOR_YELLOW,
    curses.COLOR_MAGENTA,
    curses.COLOR_RED,
    curses.COLOR_BLUE,
)
COLORS_FULL: int = 256
PAIR_TIME: int = 1
PAIR_SPEAKER_FIRST: int = 2
ENTER_KEYS: tuple[str, ...] = ("\n", "\r")
BACKSPACE_KEYS: tuple[str, ...] = ("\x7f", "\x08")
CTRL_A: str = "\x01"
CTRL_D: str = "\x04"
CTRL_E: str = "\x05"
CTRL_K: str = "\x0b"
CTRL_L: str = "\x0c"
CTRL_U: str = "\x15"
CTRL_W: str = "\x17"

Style = Literal["time", "nick", "rule", "text", "mention", "notice", "day"]


@dataclass(frozen=True)
class Span:
    """One run of text drawn in one style.

    Attributes:
        text: What to draw.
        style: Which part of a line this is, which decides its look.
        speaker: For a name, whose it is, which decides its color.

    Example:
        >>> Span("muse", "nick", "muse").style
        'nick'
    """

    text: str
    style: Style
    speaker: str = ""


@dataclass(frozen=True)
class Row:
    """One row of the message area.

    Attributes:
        spans: The row's runs of text, left to right.

    Example:
        >>> Row((Span("hello", "text"),)).text
        'hello'
    """

    spans: tuple[Span, ...]

    @property
    def text(self) -> str:
        """The row as plain text, without its styles."""
        return "".join(span.text for span in self.spans)


@dataclass(frozen=True)
class Notice:
    """A line from spark itself: a command's answer, or word of the server.

    Attributes:
        text: What to say. May hold several lines.
        createdAt: When it was said.

    Example:
        >>> Notice("saved 3 messages as demo", datetime(2026, 12, 27, tzinfo=timezone.utc)).text
        'saved 3 messages as demo'
    """

    text: str
    createdAt: datetime


Entry = SparkLine | Notice


@dataclass(frozen=True)
class RoomCount:
    """How many messages a room holds, as the server's listing says.

    Attributes:
        name: The room's name.
        messageCount: How many messages it holds.
        topic: What the room is for; empty if no topic is set, or the
            server is from before rooms had topics.

    Example:
        >>> RoomCount("sketches", 3).messageCount
        3
    """

    name: str
    messageCount: int
    topic: str = ""


@dataclass(frozen=True)
class InputView:
    """The part of the typed line that fits on screen, and where the cursor is in it.

    Attributes:
        text: The visible part of the line.
        cursorColumn: The cursor's column within ``text``.

    Example:
        >>> InputView("hello", 5).cursorColumn
        5
    """

    text: str
    cursorColumn: int


def text_measure(text: str) -> int:
    """Count the terminal columns a text takes.

    Args:
        text: The text.

    Returns:
        Its width: two for an East Asian wide or fullwidth character,
        none for a combining mark, one for anything else.

    Example:
        >>> text_measure("muse"), text_measure("日本")
        (4, 4)
    """
    return sum(
        0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        for char in text
    )


def text_clip(text: str, width: int) -> str:
    """Cut a text to what fits in a number of columns.

    Args:
        text: The text.
        width: The columns there are; less than 1 gives nothing.

    Returns:
        The longest start of ``text`` that fits.

    Example:
        >>> text_clip("hello world", 5)
        'hello'
    """
    used: int = 0
    for index, char in enumerate(text):
        used += text_measure(char)
        if used > width:
            return text[:index]
    return text


def mention_checkHas(text: str, name: str) -> bool:
    """Say whether a line calls on a participant by name, or on everyone.

    Args:
        text: The line.
        name: The participant's name.

    Returns:
        True when the text holds ``@<name>``, ``@all`` or ``@everyone``
        as a whole word, in any letter case.

    Example:
        >>> mention_checkHas("@Rudolph are you there?", "rudolph")
        True
        >>> mention_checkHas("mail rudolph@example.org", "rudolph")
        False
    """
    names: str = "|".join(re.escape(each) for each in (name, *EVERYONE_NAMES))
    return re.search(rf"(?<![\w.])@(?:{names})(?![\w-])", text, re.IGNORECASE) is not None


def nickWidth_choose(entries: list[Entry]) -> int:
    """Choose the width of the name column for what is on screen.

    Args:
        entries: The room's entries.

    Returns:
        The width of the longest name among them, kept between
        ``NICK_WIDTH_MINIMUM`` and ``NICK_WIDTH_MAXIMUM``.

    Example:
        >>> now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        >>> nickWidth_choose([SparkLine("m1", "instinct", "hi", now)])
        8
        >>> nickWidth_choose([])
        3
    """
    longest: int = max(
        (text_measure(entry.author) for entry in entries if isinstance(entry, SparkLine)),
        default=NICK_WIDTH_MINIMUM,
    )
    return min(max(longest, NICK_WIDTH_MINIMUM), NICK_WIDTH_MAXIMUM)


def nick_fit(name: str, width: int) -> str:
    """Fit a name into the name column, right-aligned.

    Args:
        name: The name.
        width: The column's width.

    Returns:
        The name padded on the left, or cut and ended with a mark when
        it is longer than the column.

    Example:
        >>> nick_fit("muse", 8)
        '    muse'
        >>> nick_fit("a-very-long-name", 8)
        'a-very-+'
    """
    if text_measure(name) > width:
        name = text_clip(name, width - 1) + NICK_CUT_MARK
    return " " * (width - text_measure(name)) + name


def notice_wrap(text: str, width: int) -> list[str]:
    """Break a notice into rows, keeping the columns of a line that fits.

    A command's answer may be a small table. Its lines are kept as they
    are when they fit, so the columns stay aligned, and only a line that
    is too long is wrapped.

    Args:
        text: The notice, which may hold several lines.
        width: The columns there are for text.

    Returns:
        The rows, in order.

    Example:
        >>> notice_wrap("a  b\\nc  d", 10)
        ['a  b', 'c  d']
    """
    rows: list[str] = []
    for line in text.split("\n"):
        rows.extend([line] if text_measure(line) <= width else text_wrap(line, width))
    return rows


def entry_layout(entry: Entry, width: int, nickWidth: int, me: str) -> list[Row]:
    """Lay one entry out as rows: time, name, rule, then text that wraps under itself.

    Args:
        entry: A line of the room, or a notice.
        width: The columns of the message area.
        nickWidth: The width of the name column.
        me: The participant's name; a line that calls on it is marked.

    Returns:
        The entry's rows, in order; at least one.

    Example:
        >>> said = datetime(2026, 12, 27, 14, 2).astimezone()
        >>> rows = entry_layout(SparkLine("m1", "muse", "hello there", said), 40, 8, "rudolph")
        >>> rows[0].text
        '14:02     muse │ hello there'
    """
    stamp: str = entry.createdAt.astimezone().strftime("%H:%M")
    textWidth: int = max(width - (TIME_WIDTH + 1 + nickWidth + 3), TEXT_WIDTH_MINIMUM)
    if isinstance(entry, Notice):
        name, nameStyle, textStyle, speaker = NOTICE_NICK, "notice", "notice", ""
        texts: list[str] = notice_wrap(entry.text, textWidth)
    else:
        called: bool = entry.author != me and mention_checkHas(entry.text, me)
        name, speaker = entry.author, entry.author
        nameStyle, textStyle = ("mention", "mention") if called else ("nick", "text")
        texts = text_wrap(entry.text, textWidth)
    rows: list[Row] = []
    for index, text in enumerate(texts):
        first: bool = index == 0
        rows.append(
            Row(
                (
                    Span(stamp if first else " " * TIME_WIDTH, "time"),
                    Span(" ", "text"),
                    Span(nick_fit(name if first else "", nickWidth), nameStyle, speaker),
                    Span(f" {RULE} ", "rule"),
                    Span(text, textStyle),
                )
            )
        )
    return rows


def day_render(day: date, width: int) -> Row:
    """Draw the row that marks the start of a day.

    Args:
        day: The day that begins.
        width: The columns of the message area.

    Returns:
        A rule across the width with the date in it.

    Example:
        >>> day_render(date(2026, 12, 27), 30).text
        '── Sun 27 Dec 2026 ───────────'
    """
    label: str = f"── {day.strftime('%a %d %b %Y')} "
    return Row((Span(text_clip(label + "─" * width, width), "day"),))


def entries_layout(entries: list[Entry], width: int, me: str) -> list[Row]:
    """Lay the room out as rows for a width, with a rule where the day changes.

    Args:
        entries: The room's entries, oldest first.
        width: The columns of the message area.
        me: The participant's name.

    Returns:
        Every row, oldest first. Empty when there are no entries.

    Example:
        >>> first = datetime(2026, 12, 26, 12, 0).astimezone()
        >>> second = datetime(2026, 12, 27, 12, 0).astimezone()
        >>> lines = [SparkLine("m1", "muse", "one", first), SparkLine("m2", "dot", "two", second)]
        >>> [row.text[:5] for row in entries_layout(lines, 40, "rudolph")]
        ['── Sa', '12:00', '── Su', '12:00']
    """
    nickWidth: int = nickWidth_choose(entries)
    rows: list[Row] = []
    previous: date | None = None
    for entry in entries:
        day: date = entry.createdAt.astimezone().date()
        if day != previous:
            rows.append(day_render(day, width))
            previous = day
        rows.extend(entry_layout(entry, width, nickWidth, me))
    return rows


def rows_window(rows: list[Row], height: int, offset: int) -> list[Row]:
    """Pick the rows that show in the message area.

    Args:
        rows: Every row, oldest first.
        height: The rows of the message area.
        offset: How many rows the view is scrolled back from the newest.

    Returns:
        At most ``height`` rows. With no offset they are the newest; an
        offset larger than there is to scroll shows the oldest.

    Example:
        >>> rows = [Row((Span(str(n), "text"),)) for n in range(10)]
        >>> [row.text for row in rows_window(rows, 3, 0)]
        ['7', '8', '9']
        >>> [row.text for row in rows_window(rows, 3, 2)]
        ['5', '6', '7']
    """
    end: int = max(len(rows) - max(offset, 0), min(height, len(rows)))
    return rows[max(end - height, 0) : end]


def offset_limit(rowCount: int, height: int, offset: int) -> int:
    """Keep a scroll offset within what there is to scroll.

    Args:
        rowCount: How many rows there are.
        height: The rows of the message area.
        offset: The offset asked for.

    Returns:
        The offset, no less than 0 and no more than leaves the oldest
        row at the top.

    Example:
        >>> offset_limit(10, 3, 99), offset_limit(10, 3, -5), offset_limit(2, 3, 1)
        (7, 0, 0)
    """
    return min(max(offset, 0), max(rowCount - height, 0))


def unread_count(listing: list[RoomCount], seen: dict[str, int], current: str) -> dict[str, int]:
    """Work out what is waiting in the rooms the participant is not in.

    Args:
        listing: Every room and how many messages it holds now.
        seen: How many messages each room held when the participant last
            looked; a room missing from it has never been looked at.
        current: The room the participant is in, which is never unread.

    Returns:
        The rooms that hold more than was seen, with how many more.

    Example:
        >>> rooms = [RoomCount("main", 9), RoomCount("sketches", 5), RoomCount("ops", 2)]
        >>> unread_count(rooms, {"main": 4, "sketches": 2, "ops": 2}, "main")
        {'sketches': 3}
    """
    return {
        room.name: room.messageCount - seen.get(room.name, 0)
        for room in listing
        if room.name != current and room.messageCount > seen.get(room.name, 0)
    }


def titleBar_render(roomName: str, address: str, width: int, topic: str = "") -> str:
    """Draw the bar at the top: what this is, which room, its topic, and which server.

    The server's address gives way first when the screen is narrow, and
    the topic is then cut to what fits.

    Args:
        roomName: The room the participant is in.
        address: The server's address.
        width: The columns of the screen.
        topic: What the room is for; empty for none.

    Returns:
        A line exactly ``width`` columns wide.

    Example:
        >>> titleBar_render("main", "https://musings.example.org", 44)
        ' spark  #main   https://musings.example.org '
        >>> titleBar_render("main", "https://musings.example.org", 30, "plan the demo")
        ' spark  #main  plan the demo  '
    """
    left: str = f" spark  #{roomName} " + (f" {topic} " if topic else "")
    right: str = f" {address} "
    if text_measure(left) + text_measure(right) > width:
        return text_clip(left, width).ljust(width)
    return left + " " * (width - text_measure(left) - text_measure(right)) + right


def statusBar_render(
    now: datetime,
    name: str,
    roomName: str,
    here: list[str],
    unread: dict[str, int],
    scrolledBy: int,
    width: int,
) -> str:
    """Draw the status bar: time, name, room, who is here and what is unread.

    Args:
        now: The time to show.
        name: The participant's name.
        roomName: The room the participant is in.
        here: Who has spoken lately.
        unread: Other rooms that hold something new, with how many.
        scrolledBy: How many rows the view is scrolled back; 0 for the newest.
        width: The columns of the screen.

    Returns:
        A line exactly ``width`` columns wide. Parts that do not fit are
        left off from the right; the list of who is here gives way to a
        count before it is left off.

    Example:
        >>> moment = datetime(2026, 12, 27, 14, 53).astimezone()
        >>> bar = statusBar_render(moment, "rudolph", "main", ["dot", "muse"], {"sketches": 3}, 0, 70)
        >>> bar.rstrip(), len(bar)
        (' [14:53] [rudolph] [#main] [here: dot muse] [sketches +3]', 70)
    """
    parts: list[str] = [f"[{now.astimezone().strftime('%H:%M')}]", f"[{name}]", f"[#{roomName}]"]
    if scrolledBy > 0:
        parts.append(f"[scrolled back {scrolledBy}, PgDn for newer]")
    hereFull: str = f"[here: {' '.join(here)}]" if here else "[nobody has spoken lately]"
    parts.append(hereFull)
    parts.extend(f"[{room} +{count}]" for room, count in sorted(unread.items()))
    line: str = ""
    for part in parts:
        if text_measure(line) + 1 + text_measure(part) > width:
            if part is not hereFull:
                break
            part = f"[here: {len(here)}]"
            if text_measure(line) + 1 + text_measure(part) > width:
                break
        line += " " + part
    return line + " " * (width - text_measure(line))


@dataclass
class InputLine:
    """The line being typed: its text, its cursor, and the lines sent before it.

    Attributes:
        text: What has been typed.
        cursor: The cursor's place in ``text``, counted in characters.
        history: Lines sent earlier, oldest first.
        recalled: Which line of ``history`` is shown, or None when the
            line is the one being typed.
        draft: What was being typed when the history was entered.

    Example:
        >>> line = InputLine()
        >>> [line.key_apply(key) for key in "hi"]
        [None, None]
        >>> line.key_apply("\\n")
        'hi'
        >>> line.text
        ''
    """

    text: str = ""
    cursor: int = 0
    history: list[str] = field(default_factory=list)
    recalled: int | None = None
    draft: str = ""

    def text_replace(self, text: str) -> None:
        """Put a text on the line with the cursor at its end.

        Args:
            text: The new text.

        Example:
            >>> line = InputLine()
            >>> line.text_replace("hello")
            >>> line.cursor
            5
        """
        self.text = text
        self.cursor = len(text)

    def history_step(self, back: bool) -> None:
        """Show the line before or after the one shown, among those sent.

        Args:
            back: True for an older line, False for a newer one.

        Example:
            >>> line = InputLine(history=["one", "two"])
            >>> line.history_step(back=True)
            >>> line.text
            'two'
        """
        if back:
            if not self.history or self.recalled == 0:
                return
            if self.recalled is None:
                self.draft = self.text
                self.recalled = len(self.history)
            self.recalled -= 1
            self.text_replace(self.history[self.recalled])
        elif self.recalled is not None:
            self.recalled += 1
            if self.recalled >= len(self.history):
                self.recalled = None
                self.text_replace(self.draft)
            else:
                self.text_replace(self.history[self.recalled])

    def word_erase(self) -> None:
        """Erase the word before the cursor, and the spaces after that word.

        Example:
            >>> line = InputLine()
            >>> line.text_replace("hello big world")
            >>> line.word_erase()
            >>> line.text
            'hello big '
        """
        start: int = self.cursor
        while start > 0 and self.text[start - 1] == " ":
            start -= 1
        while start > 0 and self.text[start - 1] != " ":
            start -= 1
        self.text = self.text[:start] + self.text[self.cursor :]
        self.cursor = start

    def line_submit(self) -> str:
        """Take the typed line, remember it, and leave the line empty.

        Returns:
            The line as typed.

        Example:
            >>> line = InputLine()
            >>> line.text_replace("hello")
            >>> line.line_submit(), line.history
            ('hello', ['hello'])
        """
        sent: str = self.text
        if sent.strip() and (not self.history or self.history[-1] != sent):
            self.history.append(sent)
            del self.history[:-INPUT_HISTORY_KEEP]
        self.text, self.cursor, self.recalled, self.draft = "", 0, None, ""
        return sent

    def key_apply(self, key: str | int) -> str | None:
        """Apply one key to the line.

        Args:
            key: A character as the terminal sent it, or a curses key code.

        Returns:
            The line, when the key was Enter; otherwise None. A key the
            line has no use for changes nothing.

        Example:
            >>> line = InputLine()
            >>> for key in "helo":
            ...     _ = line.key_apply(key)
            >>> _ = line.key_apply(curses.KEY_LEFT)
            >>> _ = line.key_apply("l")
            >>> line.text
            'hello'
        """
        if isinstance(key, str) and key in ENTER_KEYS:
            return self.line_submit()
        if key in BACKSPACE_KEYS or key == curses.KEY_BACKSPACE:
            if self.cursor > 0:
                self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
                self.cursor -= 1
        elif key == curses.KEY_DC:
            self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
        elif key == curses.KEY_LEFT:
            self.cursor = max(self.cursor - 1, 0)
        elif key == curses.KEY_RIGHT:
            self.cursor = min(self.cursor + 1, len(self.text))
        elif key in (curses.KEY_HOME, CTRL_A):
            self.cursor = 0
        elif key in (curses.KEY_END, CTRL_E):
            self.cursor = len(self.text)
        elif key == CTRL_U:
            self.text, self.cursor = self.text[self.cursor :], 0
        elif key == CTRL_K:
            self.text = self.text[: self.cursor]
        elif key == CTRL_W:
            self.word_erase()
        elif key == curses.KEY_UP:
            self.history_step(back=True)
        elif key == curses.KEY_DOWN:
            self.history_step(back=False)
        elif isinstance(key, str) and key.isprintable():
            self.text = self.text[: self.cursor] + key + self.text[self.cursor :]
            self.cursor += len(key)
        return None

    def view_take(self, width: int) -> InputView:
        """Pick the part of the line that fits, keeping the cursor in sight.

        Args:
            width: The columns there are for the line, after the prompt.

        Returns:
            The visible text and the cursor's column in it.

        Example:
            >>> line = InputLine()
            >>> line.text_replace("abcdefghij")
            >>> line.view_take(5)
            InputView(text='ghij', cursorColumn=4)
        """
        room: int = max(width - 1, 1)
        start: int = 0
        while text_measure(self.text[start : self.cursor]) > room:
            start += 1
        return InputView(
            text=text_clip(self.text[start:], room),
            cursorColumn=text_measure(self.text[start : self.cursor]),
        )


@dataclass(frozen=True)
class _Event:
    """Something that happened off the main thread, for the screen to take up.

    Attributes:
        kind: ``line`` for a new line of the room, ``notice`` for word
            from the watch, ``rooms`` for a new listing of the rooms.
        line: The line, for ``line``.
        text: The words, for ``notice``.
        rooms: The listing, for ``rooms``.
    """

    kind: Literal["line", "notice", "rooms"]
    line: SparkLine | None = None
    text: str = ""
    rooms: tuple[RoomCount, ...] = ()


class Screen:
    """The terminal: draws the rows the layout functions return, and reads the keys.

    Attributes:
        window: The curses window that is the whole terminal.
        room: The view the participant speaks through.
        watchRoom: The view polled for others' lines.
        interval: Seconds between polls of the room.
        palette: Colors, or None to draw with bold and reverse only.
        entries: What is in the message area, oldest first.
        input: The line being typed.
        offset: How many rows the view is scrolled back.
        seenCounts: How many messages each room held when last looked at.
        unread: Other rooms that hold something new.
        joinError: Why the room could not be read on joining; empty when it could.

    Example:
        >>> curses.wrapper(lambda window: Screen(window, room, watchRoom, 2.0, None).loop_run(20))
        ... # doctest: +SKIP
        0
    """

    def __init__(
        self,
        window: curses.window,
        room: Room,
        watchRoom: Room,
        interval: float,
        palette: Palette | None,
    ) -> None:
        """Prepare the screen; nothing is drawn or polled until ``loop_run``.

        Args:
            window: The curses window that is the whole terminal.
            room: The view the participant speaks through.
            watchRoom: The view polled for others' lines.
            interval: Seconds between polls of the room.
            palette: Colors; None draws without color.
        """
        self.window: curses.window = window
        self.room: Room = room
        self.watchRoom: Room = watchRoom
        self.interval: float = interval
        self.palette: Palette | None = palette
        self.entries: list[Entry] = []
        self.input: InputLine = InputLine()
        self.offset: int = 0
        self.seenCounts: dict[str, int] = {}
        self.unread: dict[str, int] = {}
        self.topics: dict[str, str] = {}
        self.serverVersion: str = ""
        self._events: queue.Queue[_Event] = queue.Queue()
        self._watch: RoomWatch | None = None
        self._stopped: threading.Event = threading.Event()
        self._roomsKnown: bool = False
        self._colored: bool = False
        self._fullColor: bool = False
        self._pairs: dict[int, int] = {}
        self._minuteDrawn: str = ""
        self.joinError: str = ""

    def colors_prepare(self) -> None:
        """Set up the color pairs, when there is a palette and the terminal has color.

        A terminal with fewer than 256 colors gets one of the basic
        ones for each speaker, so that speakers still differ.

        Example:
            >>> screen.colors_prepare()  # doctest: +SKIP
        """
        if self.palette is None or not curses.has_colors():
            return
        curses.use_default_colors()
        self._fullColor = curses.COLORS >= COLORS_FULL
        curses.init_pair(
            PAIR_TIME, self.palette.time if self._fullColor else curses.COLOR_WHITE, -1
        )
        self._colored = True

    def pair_resolve(self, color: int) -> int:
        """Find, or set up on first use, the color pair that draws one color.

        Pairs are made as colors are met, since a pinned color need not
        be one of the palette's.

        Args:
            color: A number from the 256-color terminal palette.

        Returns:
            The curses attribute for that color, or 0 when the terminal
            has no pair left to give.

        Example:
            >>> screen.pair_resolve(213)  # doctest: +SKIP
            512
        """
        number: int | None = self._pairs.get(color)
        if number is None:
            number = PAIR_SPEAKER_FIRST + len(self._pairs)
            if number >= curses.COLOR_PAIRS:
                return 0
            shown: int = color if self._fullColor else BASIC_COLORS[color % len(BASIC_COLORS)]
            curses.init_pair(number, shown, -1)
            self._pairs[color] = number
        return curses.color_pair(number)

    def span_style(self, span: Span) -> int:
        """Choose the curses attributes a span is drawn with.

        Args:
            span: The span.

        Returns:
            The attributes: a color pair where there is color, and bold,
            dim or reverse by the span's style.

        Example:
            >>> screen.span_style(Span("14:02", "time"))  # doctest: +SKIP
            256
        """
        pair: int = 0
        if self._colored and self.palette is not None:
            if span.style in ("time", "rule", "day", "notice"):
                pair = curses.color_pair(PAIR_TIME)
            elif span.speaker:
                pair = self.pair_resolve(speaker_color(span.speaker, self.palette))
        if span.style == "mention":
            return pair | curses.A_BOLD | (curses.A_REVERSE if span.speaker else 0)
        if span.style == "nick":
            return pair | curses.A_BOLD
        if span.style in ("time", "rule", "day", "notice") and not self._colored:
            return curses.A_DIM
        return pair

    def size_sync(self) -> bool:
        """Bring curses up to date with the size the terminal really has.

        Curses learns of a resize from a signal, and ``readline``, which
        ``spark`` loads for its line mode, takes that signal for itself.
        A screen that waited to be told drew at the old width for good.
        So the size is asked of the terminal on every turn of the loop.

        Returns:
            True when the size had changed and the screen needs drawing.

        Example:
            >>> screen.size_sync()  # doctest: +SKIP
            False
        """
        try:
            real: os.terminal_size = os.get_terminal_size(sys.stdout.fileno())
        except (OSError, ValueError):
            return False
        height, width = self.window.getmaxyx()
        if (real.lines, real.columns) == (height, width):
            return False
        curses.resizeterm(real.lines, real.columns)
        self.window.clearok(True)
        return True

    def text_draw(self, y: int, x: int, text: str, style: int) -> None:
        """Draw a text, ignoring the error curses raises at the last cell of the screen.

        Args:
            y: Row.
            x: Column.
            text: What to draw.
            style: Curses attributes.
        """
        with contextlib.suppress(curses.error):
            self.window.addstr(y, x, text, style)

    def frame_draw(self) -> None:
        """Draw the whole screen from what is held: bars, rows, and the typed line.

        Example:
            >>> screen.frame_draw()  # doctest: +SKIP
        """
        height, width = self.window.getmaxyx()
        self.window.erase()
        if height < SCREEN_HEIGHT_MINIMUM or width < SCREEN_WIDTH_MINIMUM:
            self.text_draw(0, 0, text_clip("spark: the window is too small", width - 1), 0)
            self.window.refresh()
            return
        areaHeight: int = height - 3
        rows: list[Row] = entries_layout(self.entries, width, self.room.name)
        self.offset = offset_limit(len(rows), areaHeight, self.offset)
        address: str = str(self.room.client.base_url)
        if self.serverVersion:
            address += f"  musings {self.serverVersion}"
        topic: str = self.topics.get(self.room.roomName, "")
        bar: str = titleBar_render(self.room.roomName, address, width, topic)
        self.text_draw(0, 0, bar, curses.A_REVERSE)
        shown: list[Row] = rows_window(rows, areaHeight, self.offset)
        for index, row in enumerate(shown, start=1 + areaHeight - len(shown)):
            column: int = 0
            for span in row.spans:
                piece: str = text_clip(span.text, width - column)
                self.text_draw(index, column, piece, self.span_style(span))
                column += text_measure(piece)
        now: datetime = datetime.now(timezone.utc)
        self._minuteDrawn = now.astimezone().strftime("%H:%M")
        here: list[str] = names_recent(
            [entry for entry in self.entries if isinstance(entry, SparkLine)], now
        )
        status: str = statusBar_render(
            now, self.room.name, self.room.roomName, here, self.unread, self.offset, width
        )
        self.text_draw(height - 2, 0, status, curses.A_REVERSE)
        view: InputView = self.input.view_take(width - len(INPUT_PROMPT))
        self.text_draw(height - 1, 0, INPUT_PROMPT + view.text, 0)
        with contextlib.suppress(curses.error):
            self.window.move(height - 1, len(INPUT_PROMPT) + view.cursorColumn)
        self.window.refresh()

    def entry_add(self, entry: Entry) -> None:
        """Put an entry at the end of the message area.

        A participant who has scrolled back is left where they are.

        Args:
            entry: A line of the room, or a notice.

        Example:
            >>> screen.entry_add(Notice("hello", datetime.now(timezone.utc)))  # doctest: +SKIP
        """
        if self.offset > 0:
            width: int = self.window.getmaxyx()[1]
            self.offset += len(entry_layout(entry, width, nickWidth_choose(self.entries), ""))
        self.entries.append(entry)
        del self.entries[:-SCROLLBACK_KEEP_LINES]

    def notice_add(self, text: str) -> None:
        """Say something from spark itself in the message area.

        Args:
            text: What to say; nothing is added for an empty text.

        Example:
            >>> screen.notice_add("spark: back in the room")  # doctest: +SKIP
        """
        if text.strip():
            self.entry_add(Notice(text.strip("\n"), datetime.now(timezone.utc)))

    def watch_begin(self) -> None:
        """Start polling the room the participant is in, feeding the event queue.

        Example:
            >>> screen.watch_begin()  # doctest: +SKIP
        """
        self._watch = RoomWatch(
            self.watchRoom,
            self.interval,
            onLine=lambda line: self._events.put(_Event("line", line=line)),
            onNotice=lambda notice: self._events.put(_Event("notice", text=notice)),
        )
        self._watch.start()

    def watch_end(self) -> None:
        """Stop polling, and drop what the poll had queued for the room being left.

        Example:
            >>> screen.watch_end()  # doctest: +SKIP
        """
        if self._watch is not None:
            self._watch.stop()
            self._watch = None
        kept: list[_Event] = []
        with contextlib.suppress(queue.Empty):
            while True:
                event: _Event = self._events.get_nowait()
                if event.kind == "rooms":
                    kept.append(event)
        for event in kept:
            self._events.put(event)

    def rooms_poll(self) -> None:
        """Ask the server for its rooms now and then, until told to stop.

        Runs on its own thread. A server from before rooms had names has
        no such list; the first refusal ends the asking, and the status
        bar then shows no other rooms.
        """
        polls: int = 0
        while not self._stopped.is_set():
            # Asked again now and then, so that a server restarted on a new release is shown as it is.
            if polls % VERSION_EVERY_POLLS == 0:
                self.serverVersion = serverVersion_fetch(self.room.client) or self.serverVersion
            polls += 1
            try:
                listing = _history_call(self.room, "GET", "/rooms").json()
                counts = tuple(
                    RoomCount(
                        str(each["name"]), int(each["message_count"]), str(each.get("topic") or "")
                    )
                    for each in listing
                )
            except (RoomError, KeyError, TypeError, ValueError):
                if not self._roomsKnown:
                    return
            else:
                self._roomsKnown = True
                self._events.put(_Event("rooms", rooms=counts))
            self._stopped.wait(ROOMS_POLL_SECONDS)

    def rooms_take(self, listing: tuple[RoomCount, ...]) -> None:
        """Take up a new listing of the rooms: work out what is unread elsewhere.

        The first listing is the starting point, so what was already in
        other rooms when spark started is not shown as new.

        Args:
            listing: Every room and how many messages it holds.

        Example:
            >>> screen.rooms_take((RoomCount("main", 4), RoomCount("sketches", 2)))  # doctest: +SKIP
        """
        if not self.seenCounts:
            self.seenCounts = {each.name: each.messageCount for each in listing}
        for each in listing:
            if each.name == self.room.roomName:
                self.seenCounts[each.name] = each.messageCount
        self.unread = unread_count(list(listing), self.seenCounts, self.room.roomName)
        self.topics = {each.name: each.topic for each in listing}

    def room_enter(self, roomName: str, history: int) -> None:
        """Go to another room and show what is already in it.

        Args:
            roomName: The room to go to; it is made if it is not there.
            history: The most earlier lines to show.

        Example:
            >>> screen.room_enter("sketches", 500)  # doctest: +SKIP
        """
        self.watch_end()
        try:
            found: list[SparkLine] = room_change(self.room, self.watchRoom, roomName)
        except RoomError as error:
            self.notice_add(f"/room failed: {error}")
        else:
            self.entries = list(found[len(found) - history :] if history > 0 else [])
            self.offset = 0
            self.seenCounts.pop(roomName, None)
            self.unread.pop(roomName, None)
            self.notice_add(f"now in the room {roomName}")
        self.watch_begin()

    def text_submit(self, typed: str, history: int) -> bool:
        """Act on a line the participant sent: a command, or something to say.

        Args:
            typed: The line as typed.
            history: The most earlier lines to show on entering a room.

        Returns:
            False when the line asks to leave, True otherwise.

        Example:
            >>> screen.text_submit("/quit", 500)  # doctest: +SKIP
            False
        """
        text: str = typed.strip()
        if not text:
            return True
        self.offset = 0
        if text in ("/quit", "/exit"):
            return False
        if text.startswith("/room "):
            self.room_enter(text.removeprefix("/room ").strip(), history)
        elif text.startswith("/"):
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                command_run(self.room, text)
            self.notice_add(printed.getvalue().replace("spark: ", ""))
        else:
            try:
                sent: list[SparkLine] = self.room.lines_say(text)
            except RoomError as error:
                self.notice_add(f"not sent: {error}")
            else:
                for line in sent:
                    self.entry_add(line)
                if len(sent) > 1:
                    self.notice_add(f"too long for one line; sent as {len(sent)} lines")
        return True

    def events_take(self) -> bool:
        """Take up everything that happened off the main thread since the last look.

        Returns:
            True when something was taken up and the screen needs drawing.

        Example:
            >>> screen.events_take()  # doctest: +SKIP
            False
        """
        changed: bool = False
        with contextlib.suppress(queue.Empty):
            while True:
                event: _Event = self._events.get_nowait()
                changed = True
                if event.kind == "line" and event.line is not None:
                    self.entry_add(event.line)
                    if event.line.author != self.room.name and mention_checkHas(
                        event.line.text, self.room.name
                    ):
                        with contextlib.suppress(curses.error):
                            curses.beep()
                elif event.kind == "notice":
                    self.notice_add(event.text.replace("spark: ", ""))
                elif event.kind == "rooms":
                    self.rooms_take(event.rooms)
        return changed

    def key_take(self, history: int) -> bool | None:
        """Read one key, if there is one, and act on it.

        Args:
            history: The most earlier lines to show on entering a room.

        Returns:
            None when no key came within the wait; False when the key
            asks to leave; True for any other key.

        Example:
            >>> screen.key_take(500)  # doctest: +SKIP
        """
        try:
            key: str | int = self.window.get_wch()
        except curses.error:
            return None
        except KeyboardInterrupt:
            self.input.text_replace("")
            return True
        page: int = max((self.window.getmaxyx()[0] - 3) // 2, 1)
        if key == curses.KEY_PPAGE:
            self.offset += page
        elif key == curses.KEY_NPAGE:
            self.offset = max(self.offset - page, 0)
        elif key == CTRL_L:
            self.window.clearok(True)
        elif key == CTRL_D and not self.input.text:
            return False
        elif key != curses.KEY_RESIZE:
            sent: str | None = self.input.key_apply(key)
            if sent is not None:
                return self.text_submit(sent, history)
        return True

    def loop_run(self, history: int) -> int:
        """Join the room and run until the participant leaves.

        Args:
            history: The most earlier lines to show on joining.

        Returns:
            Process exit status: 0 after a normal leave, 1 if the room
            could not be read on joining.

        Example:
            >>> screen.loop_run(500)  # doctest: +SKIP
            0
        """
        # The terminal is set up before the room is read, so that one that
        # cannot be driven fails here, with nothing yet marked as seen.
        self.colors_prepare()
        self.window.keypad(True)
        self.window.timeout(KEY_WAIT_MILLISECONDS)
        try:
            earlier: list[SparkLine] = self.watchRoom.history_skip(history)
        except RoomError as error:
            self.joinError = str(error)
            return 1
        self.entries = list(earlier)
        self.notice_add(
            f"in the room {self.room.roomName} as {self.room.name}; "
            "/help lists commands, PgUp and PgDn scroll, /quit or Ctrl-D leaves"
        )
        self.watch_begin()
        threading.Thread(target=self.rooms_poll, name="spark-rooms", daemon=True).start()
        self.frame_draw()
        try:
            while True:
                keyed: bool | None = self.key_take(history)
                if keyed is False:
                    return 0
                minute: str = datetime.now().astimezone().strftime("%H:%M")
                resized: bool = self.size_sync()
                if self.events_take() or keyed or resized or minute != self._minuteDrawn:
                    self.frame_draw()
        finally:
            self._stopped.set()
            self.watch_end()


def screen_run(
    room: Room,
    watchRoom: Room,
    interval: float,
    history: int | None,
    palette: Palette | None = None,
) -> int:
    """Run a conversation on the full screen until the participant leaves.

    Args:
        room: The view the participant speaks through.
        watchRoom: A second view of the same room for the same
            participant, sharing its memory, polled from another thread.
        interval: Seconds between polls.
        history: The most earlier lines to load on joining a room; None
            loads ``SCROLLBACK_LOAD_LINES``.
        palette: Colors; None draws without color.

    Returns:
        Process exit status: 0 after a normal leave, 1 if the room could
        not be read on joining.

    Raises:
        curses.error: When the terminal cannot be driven by curses, as
            with ``TERM=dumb``. The caller falls back to the line mode.

    Example:
        >>> screen_run(room, watchRoom, 2.0, None)  # doctest: +SKIP
        0
    """
    locale.setlocale(locale.LC_ALL, "")
    loaded: int = SCROLLBACK_LOAD_LINES if history is None else history
    held: list[Screen] = []

    def conversation(window: curses.window) -> int:
        screen = Screen(window, room, watchRoom, interval, palette)
        held.append(screen)
        return screen.loop_run(loaded)

    status: int = curses.wrapper(conversation)
    if status != 0 and held and held[0].joinError:
        print(f"spark: cannot join the room: {held[0].joinError}", file=sys.stderr)
    return status
