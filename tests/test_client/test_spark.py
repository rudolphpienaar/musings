"""Tests for spark, the chat room over the ``/messages`` list."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from client import spark
from client.spark import (
    SPARK_MARKER,
    Room,
    RoomError,
    RoomWatch,
    SparkLine,
    line_render,
    sent_print,
    name_resolve,
    names_recent,
    spark_run,
)
from tests.conftest import LiveServer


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
    sent_print(SparkLine("m1", "rudolph", typed, moment), "rudolph> ", typed)
    assert capsys.readouterr().out == f"\x1b[{rows}A\r\x1b[J14:02 rudolph> {typed}\n"
