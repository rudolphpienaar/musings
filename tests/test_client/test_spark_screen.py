"""Tests for the full-screen spark: the layout as plain functions, and the terminal for real."""

from __future__ import annotations

import curses
import fcntl
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from client.spark import Room, SparkLine
from client.spark_screen import (
    InputLine,
    Notice,
    RoomCount,
    entries_layout,
    entry_layout,
    mention_checkHas,
    nick_fit,
    nickWidth_choose,
    offset_limit,
    rows_window,
    statusBar_render,
    text_clip,
    text_measure,
    titleBar_render,
    unread_count,
)
from tests.conftest import TEST_TOKEN, LiveServer

NOON = datetime(2026, 12, 27, 12, 0).astimezone()


def line(author: str, text: str, at: datetime = NOON, messageId: str = "m") -> SparkLine:
    """Build a line of the room."""
    return SparkLine(messageId, author, text, at)


def test_names_sit_right_aligned_and_wrapped_text_hangs_under_the_text() -> None:
    """The column of names is what makes a busy room readable."""
    rows = entry_layout(
        line("muse", "one two three four five six seven eight nine ten"), 41, 8, "rudolph"
    )
    assert [row.text for row in rows] == [
        "12:00     muse │ one two three four five",
        "               │ six seven eight nine ten",
    ]
    assert all(text_measure(row.text) <= 41 for row in rows)
    assert [span.style for span in rows[0].spans] == ["time", "text", "nick", "rule", "text"]
    assert rows[0].spans[2].speaker == "muse"


def test_the_name_column_is_as_wide_as_the_longest_name_within_limits() -> None:
    """Short names do not waste the width, and one long name does not take it all."""
    assert nickWidth_choose([line("dot", "x"), line("instinct", "x")]) == 8
    assert nickWidth_choose([line("a-participant-with-a-long-name", "x")]) == 12
    assert nickWidth_choose([Notice("x", NOON)]) == 3
    assert nick_fit("a-participant-with-a-long-name", 12) == "a-participa+"
    rows = entries_layout([line("dot", "hi"), line("instinct", "hi")], 40, "rudolph")
    assert rows[1].text == "12:00      dot │ hi" and rows[2].text == "12:00 instinct │ hi"


def test_a_line_that_calls_on_the_participant_is_marked_and_their_own_is_not() -> None:
    """Being named is the thing most worth seeing at a glance."""
    called = entry_layout(line("muse", "@rudolph look at this"), 60, 8, "rudolph")[0]
    assert [span.style for span in called.spans][2::2] == ["mention", "mention"]
    everyone = entry_layout(line("muse", "@all standup"), 60, 8, "rudolph")[0]
    assert everyone.spans[4].style == "mention"
    own = entry_layout(line("rudolph", "@rudolph note to self"), 60, 8, "rudolph")[0]
    other = entry_layout(line("muse", "@dot not for you"), 60, 8, "rudolph")[0]
    assert own.spans[4].style == "text" and other.spans[4].style == "text"
    assert not mention_checkHas("mail rudolph@example.org", "rudolph")
    assert not mention_checkHas("@rudolphus", "rudolph")
    assert mention_checkHas("hey @RUDOLPH.", "rudolph")


def test_a_notice_keeps_the_columns_of_a_table_that_fits() -> None:
    """A command's answer is shown as spark's own line, its alignment intact."""
    table = "* main         7 messages\n  sketches     1 messages"
    rows = entry_layout(Notice(table, NOON), 60, 8, "rudolph")
    assert [row.text for row in rows] == [
        "12:00      -!- │ * main         7 messages",
        "               │   sketches     1 messages",
    ]
    assert rows[0].spans[2].style == "notice"
    long = entry_layout(Notice("word " * 30, NOON), 40, 8, "rudolph")
    assert len(long) > 1 and all(text_measure(row.text) <= 40 for row in long)


def test_a_rule_marks_where_the_day_changes() -> None:
    """A room that is kept across days says which day a line was said on."""
    entries = [
        line("muse", "yesterday", NOON - timedelta(days=1)),
        line("dot", "today"),
        line("muse", "also today", NOON + timedelta(minutes=1)),
    ]
    rows = entries_layout(entries, 40, "rudolph")
    kinds = [row.spans[0].style for row in rows]
    assert kinds == ["day", "time", "day", "time", "time"]
    assert rows[0].text.startswith("── Sat 26 Dec 2026 ─") and text_measure(rows[0].text) == 40
    assert entries_layout([], 40, "rudolph") == []


def test_wide_characters_count_as_two_columns() -> None:
    """Japanese text must not push a row past the edge of the screen."""
    assert text_measure("日本語") == 6 and text_measure("e\u0301") == 1
    assert text_clip("日本語", 5) == "日本" and text_clip("abc", 0) == ""


def test_the_window_shows_the_newest_rows_and_scrolls_back_within_bounds() -> None:
    """PgUp moves toward the oldest row and stops there."""
    rows = entries_layout([line("muse", str(n), messageId=str(n)) for n in range(20)], 40, "r")
    assert len(rows) == 21
    assert [row.text[-2:].strip() for row in rows_window(rows, 3, 0)] == ["17", "18", "19"]
    assert [row.text[-2:].strip() for row in rows_window(rows, 3, 5)] == ["12", "13", "14"]
    assert rows_window(rows, 3, 999)[0].spans[0].style == "day"
    assert len(rows_window(rows[:2], 5, 0)) == 2
    assert offset_limit(21, 3, 999) == 18 and offset_limit(21, 3, -1) == 0
    assert offset_limit(2, 5, 3) == 0


def test_the_status_bar_fills_the_width_and_sheds_what_does_not_fit() -> None:
    """The bar is always exactly as wide as the screen, whatever is in it."""
    here = ["dot", "gemini", "instinct", "muse", "rudolph"]
    wide = statusBar_render(NOON, "rudolph", "main", here, {"sketches": 3, "ops": 1}, 0, 100)
    assert wide.rstrip() == (
        " [12:00] [rudolph] [#main] [here: dot gemini instinct muse rudolph] [ops +1] [sketches +3]"
    )
    for width in (100, 60, 40, 30):
        bar = statusBar_render(NOON, "rudolph", "main", here, {"sketches": 3}, 0, width)
        assert text_measure(bar) == width
    narrow = statusBar_render(NOON, "rudolph", "main", here, {"sketches": 3}, 0, 50)
    assert "[here: 5]" in narrow and "[sketches +3]" in narrow
    scrolled = statusBar_render(NOON, "rudolph", "main", [], {}, 7, 100)
    assert "[scrolled back 7, PgDn for newer]" in scrolled
    assert "[nobody has spoken lately]" in scrolled


def test_the_title_bar_names_the_room_and_the_server() -> None:
    """The top bar says where the participant is."""
    bar = titleBar_render("sketches", "https://musings.example.org/api/v1/", 70)
    assert bar.startswith(" spark  #sketches ") and bar.endswith(
        " https://musings.example.org/api/v1/ "
    )
    assert text_measure(bar) == 70
    assert text_measure(titleBar_render("sketches", "https://musings.example.org", 30)) == 30
    titled = titleBar_render("sketches", "https://musings.example.org", 70, "plan the demo")
    assert titled.startswith(" spark  #sketches  plan the demo ") and text_measure(titled) == 70
    assert titled.endswith(" https://musings.example.org ")
    narrow = titleBar_render("sketches", "https://musings.example.org", 28, "plan the harbor demo")
    assert narrow == " spark  #sketches  plan the h"[:28] and "musings" not in narrow


def test_unread_counts_what_came_since_the_last_look_elsewhere() -> None:
    """Only other rooms are unread, and only by what is new."""
    rooms = [RoomCount("main", 9), RoomCount("sketches", 5), RoomCount("ops", 2)]
    assert unread_count(rooms, {"main": 4, "sketches": 2, "ops": 2}, "main") == {"sketches": 3}
    assert unread_count(rooms, {"main": 9, "sketches": 5}, "sketches") == {"ops": 2}
    assert unread_count([], {}, "main") == {}


def keys(target: InputLine, typed: list[str | int]) -> list[str]:
    """Apply keys to an input line and return what was submitted."""
    return [sent for sent in (target.key_apply(key) for key in typed) if sent is not None]


def test_the_input_line_edits_in_place() -> None:
    """Cursor keys, both kinds of delete, and the readline control keys."""
    typed = InputLine()
    keys(typed, [*"helo wrld", curses.KEY_HOME, curses.KEY_RIGHT, curses.KEY_RIGHT])
    keys(typed, [curses.KEY_RIGHT, "l", curses.KEY_END, *[curses.KEY_LEFT] * 3, "o"])
    assert typed.text == "hello world" and typed.cursor == 8
    keys(typed, ["\x7f"])
    assert typed.text == "hello wrld"
    keys(typed, [curses.KEY_DC])
    assert typed.text == "hello wld"
    keys(typed, ["\x05", "\x17"])
    assert typed.text == "hello "
    keys(typed, [*"big world", "\x01", curses.KEY_RIGHT, "\x0b"])
    assert typed.text == "h"
    keys(typed, [*"ello", "\x15"])
    assert typed.text == "" and typed.cursor == 0
    keys(typed, [curses.KEY_BACKSPACE, curses.KEY_LEFT, curses.KEY_DC, "\x00", 99999])
    assert typed.text == ""


def test_the_input_line_submits_and_recalls_what_was_sent() -> None:
    """Up and Down walk the lines sent before, and the unsent draft survives the walk."""
    typed = InputLine()
    assert keys(typed, [*"one", "\n", *"two", "\r", *"two", "\n", " ", "\n"]) == [
        "one",
        "two",
        "two",
        " ",
    ]
    assert typed.history == ["one", "two"]
    keys(typed, [*"draft", curses.KEY_UP])
    assert typed.text == "two"
    keys(typed, [curses.KEY_UP, curses.KEY_UP])
    assert typed.text == "one"
    keys(typed, [curses.KEY_DOWN, curses.KEY_DOWN])
    assert typed.text == "draft"
    keys(typed, [curses.KEY_DOWN])
    assert typed.text == "draft"


def test_a_long_typed_line_scrolls_sideways_to_keep_the_cursor_in_sight() -> None:
    """Typing past the edge must not lose the cursor."""
    typed = InputLine()
    typed.text_replace("abcdefghijklmnopqrstuvwxyz")
    view = typed.view_take(10)
    assert view.text == "rstuvwxyz" and view.cursorColumn == 9
    keys(typed, [curses.KEY_HOME])
    assert typed.view_take(10).text == "abcdefghi" and typed.view_take(10).cursorColumn == 0


class Terminal:
    """spark running in a real pseudo-terminal, to type into and read from."""

    def __init__(
        self, live: LiveServer, cwd: Path, arguments: list[str], size: tuple[int, int]
    ) -> None:
        self.master, slave = pty.openpty()
        self.size_set(*size)
        environment = {
            **os.environ,
            "MUSINGS_URL": live.url,
            "MUSINGS_TOKEN": TEST_TOKEN,
            "TERM": "xterm-256color",
            "LC_ALL": "C.UTF-8",
        }
        for unwanted in ("MUSINGS_PROXY", "MUSINGS_SPARK_UI", "MUSINGS_SPARK_ROOM", "NO_COLOR"):
            environment.pop(unwanted, None)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "client.spark", *arguments],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env={**environment, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
            start_new_session=True,
        )
        os.close(slave)
        self.seen = ""

    def size_set(self, rows: int, columns: int) -> None:
        """Give the terminal a size."""
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def text_await(self, wanted: str, seconds: float = 10.0) -> str:
        """Read what spark draws until some text has appeared; return all that was read."""
        deadline = time.monotonic() + seconds
        while wanted not in self.seen:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"never drew {wanted!r}; drew: {self.seen[-600:]!r}"
            if select.select([self.master], [], [], min(remaining, 0.2))[0]:
                try:
                    self.seen += os.read(self.master, 65536).decode("utf-8", "replace")
                except OSError:
                    break
        return self.seen

    def keys_send(self, typed: str) -> None:
        """Type into the terminal."""
        os.write(self.master, typed.encode())

    def close(self) -> int:
        """End spark if it is still running, and return its exit status."""
        if self.process.poll() is None:
            self.process.kill()
        status = self.process.wait(timeout=10)
        os.close(self.master)
        return status


@pytest.fixture
def terminal(live_server: LiveServer, tmp_path: Path):
    """Build terminals that are closed when the test ends."""
    opened: list[Terminal] = []

    def open_one(arguments: list[str], size: tuple[int, int] = (24, 100)) -> Terminal:
        opened.append(Terminal(live_server, tmp_path, arguments, size))
        return opened[-1]

    yield open_one
    for each in opened:
        each.close()


def test_the_full_screen_shows_the_room_says_a_line_and_leaves(
    live_server: LiveServer, terminal
) -> None:
    """On a real terminal: history, bars, a line arriving, a line sent, and a clean exit."""
    muse = Room(live_server.client(), "muse")
    muse.line_say("said before joining")
    screen = terminal(["--name", "rudolph", "--interval", "0.1"])
    screen.text_await("said before joining")
    screen.text_await("[rudolph]")
    assert "#main" in screen.seen and "\x1b[" in screen.seen

    muse.line_say("@rudolph arriving while you watch")
    screen.text_await("@rudolph arriving while you watch")
    assert "\x07" in screen.text_await("\x07"), "a line that names the participant rings the bell"

    screen.keys_send("typed on the full screen\r")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        said = [each.text for each in muse.lines_list() if each.author == "rudolph"]
        if said:
            break
        time.sleep(0.1)
    assert said == ["typed on the full screen"]

    screen.keys_send("/quit\r")
    assert screen.process.wait(timeout=10) == 0


def test_the_full_screen_moves_between_rooms_and_shows_what_waits_elsewhere(
    live_server: LiveServer, terminal
) -> None:
    """/room switches the view, and a line in the room left behind shows as unread."""
    screen = terminal(["--name", "rudolph", "--interval", "0.1"])
    screen.text_await("[#main]")
    screen.keys_send("/room sketches\r")
    screen.text_await("now in the room sketches")
    # Curses redraws only the cells that changed, so the bar is asked for
    # by the part of it that is new.
    screen.text_await("sketches] [")
    screen.keys_send("a sketch\r")
    side = Room(live_server.client(), "muse", roomName="sketches")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not side.lines_list():
        time.sleep(0.1)
    assert [each.text for each in side.lines_list()] == ["a sketch"]
    assert Room(live_server.client(), "muse").lines_list() == []

    screen.keys_send("/rooms\r")
    screen.text_await("* sketches")
    screen.keys_send("/clera\r")
    screen.text_await("no command /clera")
    screen.keys_send("\x04")
    assert screen.process.wait(timeout=10) == 0


def test_the_full_screen_redraws_at_a_new_size(live_server: LiveServer, terminal) -> None:
    """A resized window is noticed without a signal, and the text is wrapped to it."""
    Room(live_server.client(), "muse").line_say("alpha bravo charlie delta echo foxtrot golf hotel")
    screen = terminal(["--name", "rudolph", "--interval", "0.1"], size=(24, 100))
    screen.text_await("alpha bravo charlie delta echo foxtrot golf hotel")
    screen.seen = ""
    screen.size_set(12, 40)
    screen.text_await("alpha bravo charlie")
    screen.text_await("[rudolph]")
    assert "alpha bravo charlie delta echo foxtrot golf hotel" not in screen.seen
    screen.keys_send("/quit\r")
    assert screen.process.wait(timeout=10) == 0


def test_line_mode_is_still_there_when_asked_for(live_server: LiveServer, terminal) -> None:
    """--ui line on a terminal gives the old line-by-line conversation."""
    Room(live_server.client(), "muse").line_say("said before joining")
    lines = terminal(["--name", "rudolph", "--interval", "0.1", "--ui", "line"])
    lines.text_await("said before joining")
    lines.text_await("in the room as rudolph")
    assert "[#main]" not in lines.seen
    lines.keys_send("/quit\r")
    assert lines.process.wait(timeout=10) == 0


def test_a_terminal_that_cannot_do_full_screen_falls_back_to_lines(
    live_server: LiveServer, tmp_path: Path
) -> None:
    """TERM=dumb must not stop anyone from talking."""
    Room(live_server.client(), "muse").line_say("said before joining")
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "client.spark", "--name", "rudolph", "--interval", "0.1"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=tmp_path,
        env={
            **os.environ,
            "MUSINGS_URL": live_server.url,
            "MUSINGS_TOKEN": TEST_TOKEN,
            "TERM": "dumb",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        },
        start_new_session=True,
    )
    os.close(slave)
    seen = ""
    deadline = time.monotonic() + 10
    while "in the room as rudolph" not in seen and time.monotonic() < deadline:
        if select.select([master], [], [], 0.2)[0]:
            seen += os.read(master, 65536).decode("utf-8", "replace")
    os.write(master, b"/quit\r")
    status = process.wait(timeout=10)
    os.close(master)
    assert "said before joining" in seen and "in the room as rudolph" in seen
    assert status == 0


def test_the_full_screen_draws_a_pinned_speaker_in_the_pinned_color(
    live_server: LiveServer, terminal
) -> None:
    """A color that is not one of the palette's still reaches the terminal."""
    Room(live_server.client(), "muse").line_say("said in a pinned color")
    screen = terminal(["--name", "rudolph", "--interval", "0.1", "--colors", "muse:9"])
    screen.text_await("said in a pinned color")
    assert "\x1b[38;5;9m" in screen.seen or "\x1b[91m" in screen.seen
    screen.keys_send("/quit\r")
    assert screen.process.wait(timeout=10) == 0


def test_spark_reads_its_own_settings_from_dotenv(live_server: LiveServer, tmp_path: Path) -> None:
    """MUSINGS_SPARK_* in .env count: a pinned color there is used, and a bad one is refused."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MUSINGS_") and key != "NO_COLOR"
    }
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    settings = (
        f"MUSINGS_URL={live_server.url}\nMUSINGS_TOKEN={TEST_TOKEN}\nMUSINGS_SPARK_NAME=fromfile\n"
    )

    def say(extra: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / ".env").write_text(settings + extra)
        return subprocess.run(
            [sys.executable, "-m", "client.spark", "--say", "hello"],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )

    refused = say("MUSINGS_SPARK_COLORS=muse:pink\n")
    assert refused.returncode == 2 and "MUSINGS_SPARK_COLORS" in refused.stderr
    assert Room(live_server.client(), "x").lines_list() == []
    for bad in ("MUSINGS_SPARK_MODE=sepia\n", "MUSINGS_SPARK_UI=hologram\n"):
        assert say(bad).returncode == 2
    sent = say("MUSINGS_SPARK_COLORS=muse:213\nMUSINGS_SPARK_MODE=light\n")
    assert sent.returncode == 0, sent.stderr
    assert [each.author for each in Room(live_server.client(), "x").lines_list()] == ["fromfile"]
