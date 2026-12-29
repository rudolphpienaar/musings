"""Tests for spark, the chat room over the ``/messages`` list."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from client import spark
from client.spark import (
    PALETTES,
    SAY_CHARS_MOST,
    SPARK_MARKER,
    Room,
    RoomError,
    RoomWatch,
    SparkLine,
    line_render,
    palette_choose,
    parts_split,
    pins_parse,
    prompt_build,
    splash_render,
    sent_print,
    speaker_color,
    text_color,
    text_wrap,
    name_resolve,
    names_recent,
    spark_run,
)
from tests.conftest import LiveServer


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep spark from reading the .env of whoever runs the suite."""
    monkeypatch.setattr(spark, "env_load", lambda: None)


def input_script(lines: list[str], beforeEach: Callable[[], None] | None = None) -> Callable:
    """Build a stand-in for ``input`` that types the given lines, then ends the input.

    Args:
        lines: What the user types, in order.
        beforeEach: Called before each line is returned, to let the room settle.

    Returns:
        A function with the signature of ``input``.
    """
    remaining: Iterator[str] = iter(lines)

    def input_fake(prompt: str = "") -> str:
        if beforeEach is not None:
            beforeEach()
        try:
            return next(remaining)
        except StopIteration:
            raise EOFError from None

    return input_fake


def test_two_participants_hear_each_other(live_server: LiveServer) -> None:
    """What one says, the other fetches, with the author and the text intact."""
    rudolph = Room(live_server.client(), "rudolph")
    muse = Room(live_server.client(), "muse")
    rudolph.line_say("anyone there?")
    heard = muse.lines_fetch()
    assert [(line.author, line.text) for line in heard] == [("rudolph", "anyone there?")]
    muse.line_say("here")
    assert [(line.author, line.text) for line in rudolph.lines_fetch()] == [("muse", "here")]


def test_a_line_is_handed_out_once(live_server: LiveServer) -> None:
    """A second fetch with nothing new returns nothing."""
    muse = Room(live_server.client(), "muse")
    Room(live_server.client(), "rudolph").line_say("once")
    assert len(muse.lines_fetch()) == 1
    assert muse.lines_fetch() == []


def test_the_speaker_is_not_shown_their_own_line(live_server: LiveServer) -> None:
    """A line said through a room is already seen by every view sharing its memory."""
    room = Room(live_server.client(), "rudolph")
    watchRoom = Room(live_server.client(), "rudolph", room.memory)
    room.line_say("mine")
    assert watchRoom.lines_fetch() == []


def test_a_chat_line_is_an_ordinary_marked_message(live_server: LiveServer) -> None:
    """On the wire a line is a message with the marker and the speaker as author."""
    Room(live_server.client(), "rudolph").line_say("plain")
    with live_server.client() as client:
        messages = client.get("/messages").json()
    assert [(m["author"], m["content"]) for m in messages] == [("rudolph", f"{SPARK_MARKER}plain")]


def test_unmarked_inbox_messages_stay_out_of_the_room(live_server: LiveServer) -> None:
    """Work requests sharing the list are not chat, and are left where they are."""
    with live_server.client() as client:
        client.post("/messages", json={"content": "please rebuild", "author": "rudolph"})
        room = Room(live_server.client(), "muse")
        assert room.lines_fetch() == []
        assert len(client.get("/messages").json()) == 1


def test_a_popped_line_does_not_disturb_the_others(live_server: LiveServer) -> None:
    """If someone deletes a line, later lines still arrive and nothing repeats."""
    rudolph = Room(live_server.client(), "rudolph")
    muse = Room(live_server.client(), "muse")
    rudolph.line_say("first")
    assert [line.text for line in muse.lines_fetch()] == ["first"]
    with live_server.client() as client:
        messageId = client.get("/messages").json()[0]["messageId"]
        assert client.delete(f"/messages/{messageId}").status_code == 200
    rudolph.line_say("second")
    assert [line.text for line in muse.lines_fetch()] == ["second"]


def test_lines_come_oldest_first(live_server: LiveServer) -> None:
    """Lines are ordered by the time the server stored them."""
    rudolph = Room(live_server.client(), "rudolph")
    for text in ("one", "two", "three"):
        rudolph.line_say(text)
    assert [line.text for line in Room(live_server.client(), "muse").lines_list()] == [
        "one",
        "two",
        "three",
    ]


def test_joining_shows_only_the_tail_of_the_room(live_server: LiveServer) -> None:
    """A joiner gets the last few lines, and the rest are never replayed."""
    rudolph = Room(live_server.client(), "rudolph")
    for text in ("one", "two", "three"):
        rudolph.line_say(text)
    muse = Room(live_server.client(), "muse")
    assert [line.text for line in muse.history_skip(2)] == ["two", "three"]
    assert muse.lines_fetch() == []
    duet = Room(live_server.client(), "duet")
    assert duet.history_skip(0) == []
    assert duet.lines_fetch() == []


def test_an_empty_line_is_refused_before_it_is_sent(live_server: LiveServer) -> None:
    """Whitespace is not a line of chat, and nothing reaches the server."""
    room = Room(live_server.client(), "rudolph")
    with pytest.raises(ValueError, match="cannot be empty"):
        room.line_say("   ")
    assert room.lines_list() == []


def test_an_unreachable_server_is_a_room_error() -> None:
    """A refused connection surfaces as RoomError, for reading and for saying."""
    client = httpx.Client(base_url="http://127.0.0.1:9/api/v1", timeout=2.0, trust_env=False)
    room = Room(client, "rudolph")
    with pytest.raises(RoomError):
        room.lines_fetch()
    with pytest.raises(RoomError):
        room.line_say("hello")


def test_a_rejected_token_is_a_room_error(live_server: LiveServer) -> None:
    """A 401 from the server is reported, not read as an empty room."""
    client = httpx.Client(
        base_url=live_server.url,
        headers={"Authorization": "Bearer wrong"},
        timeout=5.0,
        trust_env=False,
    )
    with pytest.raises(RoomError, match="401"):
        Room(client, "rudolph").lines_fetch()


def test_an_answer_that_is_not_a_message_list_is_a_room_error() -> None:
    """Something other than musings answering is reported, not shown as chat."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"hello": "world"}))
    room = Room(httpx.Client(base_url="http://room.invalid", transport=transport), "rudolph")
    with pytest.raises(RoomError):
        room.lines_fetch()


def test_watch_survives_an_outage_and_says_so_once() -> None:
    """While the server is away the watch keeps polling, with one notice each way."""
    state = {"up": False}
    moment = datetime(2026, 12, 20, 14, 2, tzinfo=timezone.utc).isoformat()
    payload = [
        {"messageId": "m1", "content": f"{SPARK_MARKER}hi", "author": "muse", "createdAt": moment}
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=payload)

    client = httpx.Client(base_url="http://room.invalid", transport=httpx.MockTransport(handle))
    heard: list[SparkLine] = []
    notices: list[str] = []
    watch = RoomWatch(Room(client, "rudolph"), 0.01, heard.append, notices.append)
    for _ in range(3):
        watch.room_poll()
    assert len(notices) == 1 and "lost the room" in notices[0]
    assert heard == []
    state["up"] = True
    watch.room_poll()
    watch.room_poll()
    assert notices[1:] == ["spark: back in the room"]
    assert [line.text for line in heard] == ["hi"]


def test_watch_thread_delivers_lines_and_stops(live_server: LiveServer) -> None:
    """Started on its thread, the watch delivers a new line and ends when stopped."""
    heard: list[SparkLine] = []
    arrived = threading.Event()

    def line_take(line: SparkLine) -> None:
        heard.append(line)
        arrived.set()

    watch = RoomWatch(Room(live_server.client(), "muse"), 0.05, line_take, lambda notice: None)
    watch.start()
    Room(live_server.client(), "rudolph").line_say("ping")
    assert arrived.wait(5.0)
    watch.stop()
    assert [line.text for line in heard] == ["ping"]
    assert watch._thread is not None and not watch._thread.is_alive()


def test_line_render_shows_local_time_author_and_text() -> None:
    """A line reads as HH:MM author> text, in the local timezone."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    assert line_render(SparkLine("m1", "muse", "hello", moment)) == "14:02 muse> hello"


def test_line_render_keeps_or_flattens_a_multi_line_text() -> None:
    """A terminal gets indented continuation lines; a pipe gets one physical line."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "one\ntwo", moment)
    assert line_render(line) == "14:02 muse> one\n    two"
    assert line_render(line, flat=True) == "14:02 muse> one\\ntwo"


def test_names_recent_lists_only_recent_speakers() -> None:
    """/who counts those who spoke inside the window, each once, sorted."""
    now = datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc)
    lines = [
        SparkLine("m1", "duet", "old", now - timedelta(hours=1)),
        SparkLine("m2", "muse", "new", now - timedelta(minutes=1)),
        SparkLine("m3", "muse", "newer", now),
        SparkLine("m4", "ada", "edge", now - spark.WHO_WINDOW),
    ]
    assert names_recent(lines, now) == ["ada", "muse"]
    assert names_recent([], now) == []


def test_name_comes_from_flag_then_environment_then_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--name wins, MUSINGS_SPARK_NAME is next, the login name is last."""
    monkeypatch.setenv("MUSINGS_SPARK_NAME", "fromenv")
    monkeypatch.setattr("client.spark.getpass.getuser", lambda: "fromlogin")
    assert name_resolve("fromflag") == "fromflag"
    assert name_resolve(None) == "fromenv"
    monkeypatch.delenv("MUSINGS_SPARK_NAME")
    assert name_resolve(None) == "fromlogin"


@pytest.mark.parametrize("name", ["", "two words", "-dash", "x" * 33, "tab\tname", "a>b"])
def test_unusable_names_are_refused(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A name others could not address or that would garble the display is refused."""
    monkeypatch.delenv("MUSINGS_SPARK_NAME", raising=False)
    monkeypatch.setattr("client.spark.getpass.getuser", lambda: name)
    with pytest.raises(ValueError, match="not usable"):
        name_resolve(name or None)


def test_say_posts_one_line_and_exits(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spark --say posts under the given name and exits 0."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "muse", "--say", "on it"])
    assert leave.value.code == 0
    lines = Room(live_server.client(), "rudolph").lines_list()
    assert [(line.author, line.text) for line in lines] == [("muse", "on it")]


def test_say_reports_an_unreachable_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """spark --say exits 1 with a reason when the line could not be sent."""
    monkeypatch.setattr(
        "client.spark.transport.client_build",
        lambda timeout: httpx.Client(base_url="http://127.0.0.1:9", timeout=2.0, trust_env=False),
    )
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "muse", "--say", "on it"])
    assert leave.value.code == 1
    assert "not sent" in capsys.readouterr().err


@pytest.mark.parametrize(
    "arguments",
    [
        ["--say", "x", "--listen"],
        ["--interval", "0"],
        ["--history", "-1"],
        ["--name", "two words"],
        ["--name", "muse", "--say", "  "],
    ],
)
def test_usage_errors_exit_2(
    arguments: list[str], live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contradictory or unusable arguments are usage errors."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit) as leave:
        spark_run(arguments)
    assert leave.value.code == 2


def test_listen_prints_new_lines_one_per_line(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """spark --listen skips what was there, then prints each new line flat, until interrupted."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    speaker = Room(live_server.client(), "rudolph")
    speaker.line_say("before the listener joined")
    polls = {"count": 0}
    pollReal = RoomWatch.room_poll

    def poll_counted(self: RoomWatch) -> None:
        polls["count"] += 1
        if polls["count"] == 1:
            speaker.line_say("two\nlines")
        if polls["count"] == 3:
            raise KeyboardInterrupt
        pollReal(self)

    monkeypatch.setattr(RoomWatch, "room_poll", poll_counted)
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "bridge", "--listen", "--interval", "0.01"])
    assert leave.value.code == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 1
    assert printed[0].endswith("rudolph> two\\nlines")


def test_listen_with_history_prints_earlier_lines_first(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--history N with --listen replays the last N lines before listening."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    speaker = Room(live_server.client(), "rudolph")
    for text in ("one", "two", "three"):
        speaker.line_say(text)

    def poll_interrupt(self: RoomWatch) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(RoomWatch, "room_poll", poll_interrupt)
    with pytest.raises(SystemExit):
        spark_run(["--name", "bridge", "--listen", "--history", "2"])
    printed = capsys.readouterr().out.splitlines()
    assert [line.split("> ", 1)[1] for line in printed] == ["two", "three"]


def test_conversation_sends_what_is_typed_and_shows_what_arrives(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In the room: history first, typed lines go out, a reply comes in, own lines do not echo."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    muse = Room(live_server.client(), "muse")
    muse.line_say("earlier")
    typedCount = {"count": 0}

    def room_settle() -> None:
        typedCount["count"] += 1
        if typedCount["count"] == 2:
            muse.line_say("hello rudolph")
        time.sleep(0.3)

    monkeypatch.setattr(
        "builtins.input", input_script(["hello muse", "", "/who", "/quit"], room_settle)
    )
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    assert leave.value.code == 0
    printed = capsys.readouterr().out
    assert "muse> earlier" in printed
    assert "in the room as rudolph" in printed
    assert "muse> hello rudolph" in printed
    assert printed.count("rudolph> hello muse") == 1
    stamped = next(line for line in printed.splitlines() if line.endswith("rudolph> hello muse"))
    assert stamped[2] == ":" and stamped[:2].isdigit() and stamped[3:5].isdigit()
    assert "spoke in the last 10 minutes: muse, rudolph" in printed
    said = [line.text for line in muse.lines_list() if line.author == "rudolph"]
    assert said == ["hello muse"]


def test_conversation_ends_on_end_of_input(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-D leaves the room with status 0."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    monkeypatch.setattr("builtins.input", input_script([]))
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "rudolph", "--history", "0"])
    assert leave.value.code == 0


def test_conversation_cannot_join_an_unreachable_room(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no server there is no room to join: exit 1, with the reason."""
    monkeypatch.setattr(
        "client.spark.transport.client_build",
        lambda timeout: httpx.Client(base_url="http://127.0.0.1:9", timeout=2.0, trust_env=False),
    )
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "rudolph"])
    assert leave.value.code == 1
    assert "cannot join the room" in capsys.readouterr().err


def test_saying_a_line_returns_it_as_the_server_stored_it(live_server: LiveServer) -> None:
    """line_say hands back the stored line: the text without the marker, and the server's time."""
    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    sent = Room(live_server.client(), "rudolph").line_say("stamp me")
    assert (sent.author, sent.text) == ("rudolph", "stamp me")
    assert before <= sent.createdAt <= datetime.now(timezone.utc) + timedelta(seconds=5)


def test_a_sent_line_off_a_terminal_is_printed_stamped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Where input is not echoed, the sent line is printed once in transcript form."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    sent_print(SparkLine("m1", "rudolph", "hello?", moment), "rudolph> ", "hello?")
    assert capsys.readouterr().out == "14:02 rudolph> hello?\n"


@pytest.mark.parametrize(("typed", "rows"), [("hello?", 1), ("x" * 31, 2), ("x" * 75, 3)])
def test_a_sent_line_on_a_terminal_replaces_what_was_typed(
    typed: str, rows: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a terminal the typed rows, however many it wrapped to, give way to the stamped line."""
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("client.spark.sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "client.spark.shutil.get_terminal_size", lambda: spark.os.terminal_size((40, 24))
    )
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "rudolph", typed, moment)
    sent_print(line, "rudolph> ", typed)
    stamped = line_render(line, width=40)
    assert capsys.readouterr().out == f"\x1b[{rows}A\r\x1b[J{stamped}\n"
    assert stamped.replace("\n" + " " * 15, "") == f"14:02 rudolph> {typed}"


def test_a_colored_line_draws_time_and_speaker_and_leaves_the_text_plain() -> None:
    """With a palette the time and the speaker are colored; what was said is not."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    palette = PALETTES["dark"]
    rendered = line_render(SparkLine("m1", "muse", "hello", moment), palette=palette)
    speaker = speaker_color("muse", palette)
    assert (
        rendered == f"\x1b[38;5;{palette.time}m14:02\x1b[0m \x1b[38;5;{speaker}mmuse>\x1b[0m hello"
    )


def test_stripped_of_color_a_line_is_the_plain_line() -> None:
    """Color adds escape sequences and nothing else, in either mode and flat or not."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "one\ntwo", moment)
    for mode in ("dark", "light"):
        for flat in (False, True):
            colored = line_render(line, flat=flat, palette=PALETTES[mode])
            assert re.sub(r"\x1b\[[0-9;]*m", "", colored) == line_render(line, flat=flat)


def test_a_speaker_keeps_one_color_and_it_comes_from_the_palette() -> None:
    """The same name always maps to the same palette entry, in each mode."""
    for palette in PALETTES.values():
        first = speaker_color("rudolph", palette)
        assert first == speaker_color("rudolph", palette)
        assert first in palette.speakers


def test_the_palette_shares_its_colors_among_speakers() -> None:
    """Different names spread over the palette instead of all landing on one color."""
    palette = PALETTES["dark"]
    names = ["rudolph", "muse", "duet", "codex", "ada", "grace", "linus", "ken", "dennis", "bjarne"]
    assert len({speaker_color(name, palette) for name in names}) >= 4


def test_dark_and_light_are_different_palettes_of_valid_colors() -> None:
    """The two modes differ, and every entry is a 256-color palette number."""
    assert sorted(PALETTES) == ["dark", "light"]
    assert PALETTES["dark"] != PALETTES["light"]
    for palette in PALETTES.values():
        assert len(set(palette.speakers)) == len(palette.speakers) >= 6
        assert all(0 <= color <= 255 for color in (palette.time, *palette.speakers))


def test_text_color_wraps_and_resets() -> None:
    """A colored piece ends with a reset, so color never leaks into what follows."""
    assert text_color("x", 81) == "\x1b[38;5;81mx\x1b[0m"


def test_color_is_for_a_terminal_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pipe gets no color; a terminal gets the palette of the chosen mode."""
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: False)
    assert palette_choose("dark", {}) is None
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: True)
    assert palette_choose("dark", {}) is PALETTES["dark"]
    assert palette_choose("light", {}) is PALETTES["light"]


def test_no_color_turns_color_off_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """NO_COLOR set to anything non-empty wins over the mode; empty does not."""
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: True)
    assert palette_choose("dark", {"NO_COLOR": "1"}) is None
    assert palette_choose("dark", {"NO_COLOR": ""}) is PALETTES["dark"]


def test_an_unknown_mode_is_refused() -> None:
    """Asked for a mode that does not exist, the chooser raises instead of guessing."""
    with pytest.raises(ValueError, match="unknown mode"):
        palette_choose("sepia", {})


@pytest.mark.parametrize("arguments", [["--mode", "sepia"], []])
def test_a_bad_mode_is_a_usage_error(
    arguments: list[str], live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode outside dark and light exits 2, from the flag or from the environment."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    if not arguments:
        monkeypatch.setenv("MUSINGS_SPARK_MODE", "sepia")
    with pytest.raises(SystemExit) as leave:
        spark_run([*arguments, "--name", "muse", "--say", "x"])
    assert leave.value.code == 2


def test_the_mode_comes_from_the_environment_when_no_flag_is_given(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """MUSINGS_SPARK_MODE=light colors a terminal listener with the light palette."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("MUSINGS_SPARK_MODE", "light")
    Room(live_server.client(), "muse").line_say("hi")

    def poll_interrupt(self: RoomWatch) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(RoomWatch, "room_poll", poll_interrupt)
    with pytest.raises(SystemExit):
        spark_run(["--name", "bridge", "--listen", "--history", "1"])
    printed = capsys.readouterr().out
    assert f"\x1b[38;5;{PALETTES['light'].time}m" in printed
    assert f"\x1b[38;5;{speaker_color('muse', PALETTES['light'])}mmuse>\x1b[0m hi" in printed


def test_a_piped_listener_stays_plain_whatever_the_mode(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Output that is not a terminal carries no escape sequences, so a bridge reads clean text."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    Room(live_server.client(), "muse").line_say("hi")

    def poll_interrupt(self: RoomWatch) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(RoomWatch, "room_poll", poll_interrupt)
    with pytest.raises(SystemExit):
        spark_run(["--name", "bridge", "--listen", "--history", "1", "--mode", "light"])
    assert "\x1b" not in capsys.readouterr().out


def test_a_sent_line_on_a_terminal_is_stamped_in_color(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stamp that replaces a typed line uses the palette too."""
    monkeypatch.setattr("client.spark.sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("client.spark.sys.stdin.isatty", lambda: True)
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "rudolph", "hello?", moment)
    sent_print(line, "rudolph> ", "hello?", PALETTES["dark"])
    assert capsys.readouterr().out.endswith(line_render(line, palette=PALETTES["dark"]) + "\n")


def test_long_text_wraps_at_words_under_the_first_word() -> None:
    """A line too long for the terminal breaks between words, indented past time and speaker."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "the quick brown fox jumps over the lazy dog", moment)
    rows = line_render(line, width=36).split("\n")
    assert rows == ["14:02 muse> the quick brown fox", "            jumps over the lazy dog"]
    assert all(len(row) < 36 for row in rows)


def test_wrapping_keeps_the_line_breaks_the_speaker_typed() -> None:
    """A newline in the text still starts a new row, at the same indent."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "first paragraph here\nsecond", moment)
    assert line_render(line, width=60).split("\n") == [
        "14:02 muse> first paragraph here",
        "            second",
    ]


def test_a_word_longer_than_the_width_is_cut() -> None:
    """With no boundary to break at, an overlong word is split so no row overflows."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "x" * 70, moment)
    rows = line_render(line, width=40).split("\n")
    assert len(rows) == 3
    assert all(len(row) < 40 for row in rows)
    assert "".join(row.strip().removeprefix("14:02 muse> ") for row in rows) == "x" * 70


def test_wrapping_measures_visible_width_when_colored() -> None:
    """Color sequences take no columns: a colored line wraps at the same words as a plain one."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "the quick brown fox jumps over the lazy dog", moment)
    colored = line_render(line, palette=PALETTES["dark"], width=36)
    assert re.sub(r"\x1b\[[0-9;]*m", "", colored) == line_render(line, width=36)


def test_a_terminal_too_narrow_to_wrap_in_is_left_alone() -> None:
    """Below the minimum text width the line is not wrapped, the terminal does what it can."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "the quick brown fox jumps over the lazy dog", moment)
    assert line_render(line, width=20) == line_render(line)


def test_flat_output_is_never_wrapped() -> None:
    """A bridge reading a pipe gets one physical line whatever width is passed."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    line = SparkLine("m1", "muse", "the quick brown fox jumps over the lazy dog", moment)
    assert "\n" not in line_render(line, flat=True, width=30)


def test_text_wrap_keeps_an_empty_line() -> None:
    """A blank line between paragraphs survives wrapping as an empty row."""
    assert text_wrap("one\n\ntwo", 10) == ["one", "", "two"]


def test_splash_carries_sparks_own_version_name_and_address() -> None:
    """The banner has the lettering and a detail line with spark's version, not the package's."""
    banner = splash_render("rudolph", "https://musings.example.org:8888/api/v1")
    assert spark.SPLASH_ART.strip("\n") in banner
    assert banner.splitlines()[-1] == (
        f"  version {spark.__version__}   speaking as rudolph"
        "   on https://musings.example.org:8888/api/v1"
    )
    assert all(row == row.rstrip() and len(row) <= 80 for row in spark.SPLASH_ART.splitlines())


def test_sparks_version_is_semver_and_its_own() -> None:
    """Spark's version is a three-part number kept in spark, apart from the package version."""
    import app

    assert re.fullmatch(r"\d+\.\d+\.\d+", spark.__version__)
    assert spark.__version__ != app.__version__


def test_splash_lettering_takes_the_speakers_color() -> None:
    """With a palette each row of the lettering is drawn in the participant's own color."""
    banner = splash_render("rudolph", "http://x", PALETTES["dark"])
    color = speaker_color("rudolph", PALETTES["dark"])
    assert banner.startswith(f"\x1b[38;5;{color}m")
    assert re.sub(r"\x1b\[[0-9;]*m", "", banner) == splash_render("rudolph", "http://x")


def test_joining_shows_the_splash_before_the_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An interactive start prints the banner first, then history, then the hint line."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    Room(live_server.client(), "muse").line_say("earlier")
    monkeypatch.setattr("builtins.input", input_script([]))
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph"])
    printed = capsys.readouterr().out
    splash = printed.index(f"version {spark.__version__}   speaking as rudolph   on ")
    assert splash < printed.index("muse> earlier") < printed.index("in the room as rudolph")


def test_say_and_listen_print_no_splash(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One-shot and bridge modes stay clean: no banner in their output."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit):
        spark_run(["--name", "muse", "--say", "x"])

    def poll_interrupt(self: RoomWatch) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(RoomWatch, "room_poll", poll_interrupt)
    with pytest.raises(SystemExit):
        spark_run(["--name", "bridge", "--listen"])
    captured = capsys.readouterr()
    assert "version" not in captured.out and "version" not in captured.err


def test_version_flag_prints_sparks_version(capsys: pytest.CaptureFixture[str]) -> None:
    """spark --version names spark and its own version, and exits 0."""
    with pytest.raises(SystemExit) as leave:
        spark_run(["--version"])
    assert leave.value.code == 0
    assert capsys.readouterr().out.strip() == f"spark {spark.__version__}"


def test_the_prompt_lines_up_with_the_text_of_the_lines_above() -> None:
    """Typed text starts in the column where a stamped line's text starts."""
    moment = datetime(2026, 12, 20, 14, 2).astimezone()
    prompt = prompt_build("rudolph", None)
    assert prompt.plain == "      rudolph> "
    assert len(prompt.plain) == len(line_render(SparkLine("m1", "rudolph", "", moment)))
    assert prompt.shown == prompt.asked == prompt.plain


def test_the_prompt_is_drawn_in_the_speakers_own_color() -> None:
    """With a palette the name in the prompt takes the color the speaker's lines have."""
    palette = PALETTES["dark"]
    prompt = prompt_build("rudolph", palette)
    color = speaker_color("rudolph", palette)
    assert prompt.shown == f"      \x1b[38;5;{color}mrudolph>\x1b[0m "
    assert re.sub(r"\x1b\[[0-9;]*m", "", prompt.shown) == prompt.plain


def test_the_prompt_given_to_readline_marks_its_color_as_taking_no_room() -> None:
    """Each color sequence sits between readline's markers, and nothing else does."""
    prompt = prompt_build("rudolph", PALETTES["dark"])
    hidden = re.findall(r"\x01(.*?)\x02", prompt.asked)
    assert len(hidden) == 2 and all(piece.startswith("\x1b[") for piece in hidden)
    assert re.sub(r"\x01.*?\x02", "", prompt.asked) == prompt.plain
    assert prompt.asked.replace("\x01", "").replace("\x02", "") == prompt.shown


def test_without_readline_the_prompt_carries_no_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where readline is absent the markers would be printed as junk, so they are left out."""
    monkeypatch.setattr(spark, "readline", None)
    prompt = prompt_build("rudolph", PALETTES["dark"])
    assert prompt.asked == prompt.shown
    assert "\x01" not in prompt.asked


def test_history_commands_save_clear_list_and_restore_the_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Typed in spark: /save, /clear, /history and /restore act on the room and say what they did."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    muse = Room(live_server.client(), "muse")
    muse.line_say("worth keeping")
    monkeypatch.setattr(
        "builtins.input",
        input_script(
            ["/save demo", "/clear", "/history", "/restore demo", "/quit"],
            lambda: time.sleep(0.15),
        ),
    )
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    assert leave.value.code == 0
    printed = capsys.readouterr().out
    assert "saved 1 messages as demo" in printed
    assert "cleared 1 messages; archived as " in printed
    assert "saved    demo" in printed and "archive  " in printed
    assert "restored 1 messages from demo" in printed
    assert [line.text for line in muse.lines_list()] == ["worth keeping"]


def test_a_slash_line_is_never_posted_to_the_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped or incomplete command is explained, not said aloud."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    monkeypatch.setattr(
        "builtins.input",
        input_script(
            ["/clera", "/save", "/restore nope", "/help", "/quit"], lambda: time.sleep(0.1)
        ),
    )
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    captured = capsys.readouterr()
    assert "no command /clera; /help lists them" in captured.out
    assert "/save needs a name" in captured.out
    assert "/restore failed: No saved or archived room is named 'nope'." in captured.err
    assert "/history" in captured.out and "/restore NAME" in captured.out
    assert Room(live_server.client(), "muse").lines_list() == []


def test_room_commands_move_between_rooms_that_do_not_hear_each_other(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """/room NAME makes and enters a room; lines go where the speaker is; /rooms lists them."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    main = Room(live_server.client(), "muse")
    main.line_say("said in main")
    monkeypatch.setattr(
        "builtins.input",
        input_script(
            [
                "/room",
                "/room sketches",
                "a sketch",
                "/room",
                "/rooms",
                "/room main",
                "back",
                "/quit",
            ],
            lambda: time.sleep(0.15),
        ),
    )
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    assert leave.value.code == 0
    printed = capsys.readouterr().out
    assert "in the room main; /room NAME goes to another" in printed
    assert "now in the room sketches" in printed
    assert "in the room sketches; /room NAME" in printed
    assert "* sketches" in printed and "  main" in printed
    assert "now in the room main" in printed
    assert printed.count("muse> said in main") == 2
    sketches = Room(live_server.client(), "muse", roomName="sketches")
    assert [line.text for line in sketches.lines_list()] == ["a sketch"]
    assert [line.text for line in main.lines_list()] == ["said in main", "back"]


def test_the_room_flag_says_and_listens_in_a_named_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--room with --say posts to that room only, and refuses a room that is not there."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit) as missing:
        spark_run(["--name", "rudolph", "--room", "sketches", "--say", "hello"])
    assert missing.value.code == 1
    assert "not sent" in capsys.readouterr().err

    monkeypatch.setattr("builtins.input", input_script(["/quit"]))
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--room", "sketches", "--interval", "0.05"])
    assert "this is the room sketches" in capsys.readouterr().out
    with pytest.raises(SystemExit) as sent:
        spark_run(["--name", "rudolph", "--room", "sketches", "--say", "hello"])
    assert sent.value.code == 0
    assert [
        line.text for line in Room(live_server.client(), "x", roomName="sketches").lines_list()
    ] == ["hello"]
    assert Room(live_server.client(), "x").lines_list() == []


def test_a_bad_room_name_leaves_the_speaker_where_they_were(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused /room changes nothing, and the next line still goes to the old room."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    monkeypatch.setattr(
        "builtins.input",
        input_script(["/room no/good", "still here", "/quit"], lambda: time.sleep(0.1)),
    )
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    captured = capsys.readouterr()
    assert "/room failed" in captured.err
    assert [line.text for line in Room(live_server.client(), "x").lines_list()] == ["still here"]


def test_the_agents_in_the_room_today_each_get_a_color_of_their_own() -> None:
    """Six speakers and sixteen colors: by default no two of these share one."""
    names = ["rudolph", "muse", "instinct", "dot", "gemini", "duet"]
    for mode in ("dark", "light"):
        palette = PALETTES[mode]
        assert len(palette.speakers) == len(set(palette.speakers)) == 16
        assert len({speaker_color(name, palette) for name in names}) == 6


def test_a_pinned_name_gets_its_color_and_everyone_else_keeps_theirs() -> None:
    """A pin overrides the checksum for that name only, in any letter case."""
    plain = PALETTES["dark"]
    pinned = palette_choose_forTest("dark", "Muse:9, dot:201")
    assert speaker_color("muse", pinned) == 9 and speaker_color("MUSE", pinned) == 9
    assert speaker_color("dot", pinned) == 201
    assert speaker_color("instinct", pinned) == speaker_color("instinct", plain)
    assert pinned.time == plain.time and pinned.speakers == plain.speakers
    assert plain.pins == ()
    shown = line_render(SparkLine("m1", "muse", "hi", datetime.now(timezone.utc)), palette=pinned)
    assert "\x1b[38;5;9mmuse>" in shown


def palette_choose_forTest(mode: str, spec: str):
    """Build a palette with pins, as spark does on a terminal."""
    from dataclasses import replace

    return replace(PALETTES[mode], pins=pins_parse(spec))


def test_pins_are_read_strictly() -> None:
    """A spec that cannot be read is refused, not half applied."""
    assert pins_parse("") == () and pins_parse(" , ") == ()
    assert pins_parse("muse:213,muse:9,dot:0") == (("muse", 213), ("dot", 0))
    for bad in ("muse", "muse:", ":213", "muse:pink", "muse:256", "muse:-1", "muse:1.5"):
        with pytest.raises(ValueError):
            pins_parse(bad)


def test_pins_come_from_the_flag_or_the_environment_and_a_bad_one_is_a_usage_error(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--colors and MUSINGS_SPARK_COLORS are checked before anything is sent."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit) as refused:
        spark_run(["--name", "rudolph", "--colors", "muse:pink", "--say", "hi"])
    assert refused.value.code == 2
    assert "expected name:color" in capsys.readouterr().err
    monkeypatch.setenv("MUSINGS_SPARK_COLORS", "muse:999")
    with pytest.raises(SystemExit) as refused:
        spark_run(["--name", "rudolph", "--say", "hi"])
    assert refused.value.code == 2 and "0 to 255" in capsys.readouterr().err
    assert Room(live_server.client(), "x").lines_list() == []
    monkeypatch.setenv("MUSINGS_SPARK_COLORS", "muse:213")
    with pytest.raises(SystemExit) as sent:
        spark_run(["--name", "rudolph", "--say", "hi"])
    assert sent.value.code == 0


def test_the_timer_command_sets_shows_and_stops_a_rooms_timer(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Typed in spark: /timer sets a nudge for a quiet room in the typist's name, and says nothing aloud."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    typed = [
        "/timer",
        '/timer 5m "keep the conversation going"',
        "/timer soon",
        "/timer 5 too soon",
        "/timer off",
        "/timer",
        "/quit",
    ]
    monkeypatch.setattr("builtins.input", input_script(typed, lambda: time.sleep(0.1)))
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    captured = capsys.readouterr()
    assert captured.out.count("this room has no timer") == 2
    assert (
        "after 300 seconds of quiet the timer says: keep the conversation going "
        "(set by rudolph; 0 of 5 nudges unanswered)"
    ) in captured.out
    assert "use /timer 300" in captured.out
    assert "/timer failed: the wait must be 60 seconds to a day" in captured.err
    assert "the timer is off" in captured.out
    assert Room(live_server.client(), "muse").lines_list() == []


def test_the_topic_command_sets_shows_and_clears_a_rooms_topic(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Typed in spark: /topic sets what the room is for in the typist's name, and a timer may speak of it."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    typed = [
        "/topic",
        "/timer 60",
        "/topic plan the harbor demo",
        "/topic",
        "/timer 60",
        "/timer off",
        "/topic off",
        "/topic",
        "/quit",
    ]
    monkeypatch.setattr("builtins.input", input_script(typed, lambda: time.sleep(0.1)))
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    captured = capsys.readouterr()
    assert captured.out.count("this room has no topic") == 2
    assert captured.out.count("the topic is: plan the harbor demo") == 2
    assert "the topic is cleared" in captured.out
    assert (
        "/timer failed: give the timer a line to say, or set the room's topic first" in captured.err
    )
    assert (
        "after 60 seconds of quiet the timer speaks of the room's topic (set by rudolph;"
        in captured.out
    )
    said = [line.text for line in Room(live_server.client(), "muse").lines_list()]
    assert said == ["rudolph set the topic: plan the harbor demo", "rudolph cleared the topic."]


def test_spark_says_which_version_of_musings_the_server_runs(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The banner names the server's version after its address; a server that cannot say leaves it out."""
    import httpx

    from app import __version__ as serverVersion
    from client.spark import serverVersion_fetch

    assert serverVersion_fetch(live_server.client()) == serverVersion
    old = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)), base_url="http://old")
    assert serverVersion_fetch(old) == ""
    down = httpx.Client(base_url="http://127.0.0.1:9")
    assert serverVersion_fetch(down) == ""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    monkeypatch.setattr("builtins.input", input_script(["/quit"], lambda: time.sleep(0.1)))
    with pytest.raises(SystemExit):
        spark_run(["--name", "rudolph", "--interval", "0.05"])
    assert f"(musings {serverVersion})" in capsys.readouterr().out


def test_a_text_that_fits_is_one_unmarked_line() -> None:
    """A text no longer than a line may hold is left as it is."""
    assert parts_split("short") == ["short"]
    assert parts_split("x" * SAY_CHARS_MOST) == ["x" * SAY_CHARS_MOST]


def test_a_long_text_is_split_where_a_reader_would_pause() -> None:
    """Parts end between paragraphs, else after a sentence, each marked and none too long."""
    assert parts_split("One. Two. Three. Four. Five.", most=26) == [
        "(1/3) One. Two.",
        "(2/3) Three. Four.",
        "(3/3) Five.",
    ]
    assert parts_split("First para here.\n\nSecond. Third one.", most=30) == [
        "(1/2) First para here.",
        "(2/2) Second. Third one.",
    ]
    long: str = ("A sentence of some words. " * 3000).strip()
    parts: list[str] = parts_split(long)
    assert len(parts) == 3
    for place, part in enumerate(parts, start=1):
        assert len(part) <= SAY_CHARS_MOST
        assert part.startswith(f"({place}/3) ")
        assert part.endswith(".")
    assert " ".join(part.split(" ", 1)[1] for part in parts) == long


def test_a_text_with_nowhere_to_pause_is_cut_at_the_limit() -> None:
    """An unbroken run still goes, in parts that fit, with nothing dropped."""
    parts: list[str] = parts_split("x" * 100, most=31)
    assert all(len(part) <= 31 for part in parts)
    assert "".join(part.split(" ", 1)[1] for part in parts) == "x" * 100
    with pytest.raises(ValueError, match="more than 20 characters"):
        parts_split("anything", most=20)


def test_say_sends_a_text_too_long_for_one_line_in_parts(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """spark --say posts every part in order, says that it did, and exits 0."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    long: str = ("A sentence of some words. " * 3000).strip()
    with pytest.raises(SystemExit) as leave:
        spark_run(["--name", "muse", "--say", long])
    assert leave.value.code == 0
    lines = Room(live_server.client(), "rudolph").lines_list()
    assert [line.text for line in lines] == parts_split(long)
    assert [line.author for line in lines] == ["muse"] * 3
    assert "sent as 3 lines, marked (1/3) to (3/3)" in capsys.readouterr().err


def test_parts_stop_at_the_first_the_server_does_not_take() -> None:
    """A failure part way says how many parts went, and sends none after it."""
    posts: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        if len(posts) == 2:
            return httpx.Response(503)
        return httpx.Response(
            201,
            json={
                "messageId": f"m{len(posts)}",
                "author": "muse",
                "content": "[spark] (1/3) part",
                "createdAt": "2026-12-29T15:00:00+00:00",
            },
        )

    room = Room(httpx.Client(transport=httpx.MockTransport(answer), base_url="http://x"), "muse")
    with pytest.raises(RoomError, match=r"^part 2 of 3 was not sent, nor any after it; 1 before it was: "):
        room.lines_say(("A sentence of some words. " * 3000).strip())
    assert len(posts) == 2
