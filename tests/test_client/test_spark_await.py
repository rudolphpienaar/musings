"""Tests for spark --await: waiting on the room for an agent that cannot wait for itself."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from client import spark, spark_await
from client.spark import Room, spark_run
from client.spark_await import (
    EXIT_FAILED,
    EXIT_LINES,
    EXIT_NOTHING,
    AwaitedLine,
    AwaitError,
    await_run,
    awaited_render,
    cursor_read,
    cursor_write,
    cursorPath_choose,
    lines_await,
)
from tests.conftest import TEST_TOKEN, LiveServer


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep spark from reading the .env of whoever runs the suite."""
    monkeypatch.setattr(spark, "env_load", lambda: None)


def later(seconds: float, action) -> threading.Thread:
    """Do something after a delay, on another thread."""
    thread = threading.Thread(target=lambda: (time.sleep(seconds), action()), daemon=True)
    thread.start()
    return thread


def test_a_first_wait_starts_from_the_present_and_returns_what_is_said_next(
    live_server: LiveServer,
) -> None:
    """History is not news: only a line said after the wait began ends it."""
    client = live_server.client()
    Room(client, "muse").line_say("said long before")
    later(0.4, lambda: Room(live_server.client(), "rudolph").line_say("@duet are you there?"))
    began = time.monotonic()
    awaited = lines_await(client, "duet", None, timeout=10.0, interval=0.1, settle=0.0)
    assert time.monotonic() - began < 5.0
    assert [(each.room, each.author, each.text) for each in awaited.lines] == [
        ("main", "rudolph", "@duet are you there?")
    ]
    assert awaited.cursor > 0


def test_any_line_from_anyone_else_ends_the_wait_in_any_room(live_server: LiveServer) -> None:
    """The agent is woken for the room, not only for its name."""
    client = live_server.client()
    assert client.post("/rooms", json={"name": "sketches"}).status_code == 201
    start = lines_await(client, "duet", None, timeout=0.0, interval=0.1).cursor
    Room(client, "muse", roomName="sketches").line_say("a sketch, addressed to nobody")
    awaited = lines_await(client, "duet", start, timeout=5.0, interval=0.1, settle=0.0)
    assert [(each.room, each.text) for each in awaited.lines] == [
        ("sketches", "a sketch, addressed to nobody")
    ]


def test_the_agents_own_lines_and_other_mail_do_not_end_the_wait(live_server: LiveServer) -> None:
    """What the agent said itself, and mail that is not a line of a room, are not news."""
    client = live_server.client()
    start = lines_await(client, "duet", None, timeout=0.0, interval=0.1).cursor
    Room(client, "duet").line_say("my own reply")
    client.post("/messages", json={"author": "agy", "content": "a job result"})
    awaited = lines_await(client, "duet", start, timeout=0.6, interval=0.1)
    assert awaited.lines == []
    assert awaited.cursor > start, "the cursor still moves past what was read"


def test_lines_said_between_two_waits_are_handed_over_by_the_second(
    live_server: LiveServer,
) -> None:
    """Nothing is missed while the agent is busy answering, and nothing comes twice."""
    client = live_server.client()
    first = lines_await(client, "duet", None, timeout=0.0, interval=0.1)
    Room(client, "rudolph").line_say("one")
    Room(client, "muse").line_say("two")
    began = time.monotonic()
    second = lines_await(client, "duet", first.cursor, timeout=30.0, interval=0.1, settle=0.0)
    assert time.monotonic() - began < 3.0, "what is already there is handed over at once"
    assert [each.text for each in second.lines] == ["one", "two"]
    third = lines_await(client, "duet", second.cursor, timeout=0.3, interval=0.1)
    assert third.lines == []


def test_lines_said_together_are_handed_over_together(live_server: LiveServer) -> None:
    """A burst costs the agent one turn, not one for each line."""
    client = live_server.client()
    start = lines_await(client, "duet", None, timeout=0.0, interval=0.1).cursor
    later(0.3, lambda: Room(live_server.client(), "rudolph").line_say("first"))
    later(0.7, lambda: Room(live_server.client(), "muse").line_say("and right after"))
    awaited = lines_await(client, "duet", start, timeout=10.0, interval=0.1, settle=1.2)
    assert [each.text for each in awaited.lines] == ["first", "and right after"]


def test_a_cursor_the_server_does_not_know_starts_again_from_what_it_has(
    live_server: LiveServer,
) -> None:
    """After a restart with other data, the wait does not hang on a cursor from the old one."""
    client = live_server.client()
    Room(client, "muse").line_say("all there is")
    awaited = lines_await(client, "duet", 9_999, timeout=3.0, interval=0.1, settle=0.0)
    assert [each.text for each in awaited.lines] == ["all there is"]
    assert 0 < awaited.cursor < 9_999


def test_a_server_that_is_away_is_asked_again_until_it_answers() -> None:
    """A restart in the middle of a wait must not end it."""
    answers = iter(
        [
            httpx.ConnectError("refused"),
            httpx.Response(503),
            httpx.Response(200, json={"messages": [], "cursor": 4, "more": False}),
            httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "author": "muse",
                            "content": "[spark] back",
                            "createdAt": "2026-12-27T23:07:47Z",
                            "room": "main",
                            "seq": 5,
                        }
                    ],
                    "cursor": 5,
                    "more": False,
                },
            ),
            httpx.Response(200, json={"messages": [], "cursor": 5, "more": False}),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x/api/v1")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("client.spark_await.RETRY_SECONDS", 0.01)
        awaited = lines_await(client, "duet", 4, timeout=5.0, interval=0.01, settle=0.0)
    assert [each.text for each in awaited.lines] == ["back"] and awaited.cursor == 5


def test_a_server_never_reached_or_without_a_feed_is_a_failure_and_not_a_silence() -> None:
    """Saying "nothing new" when nothing could be read would be a lie."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    away = httpx.Client(transport=httpx.MockTransport(refuse), base_url="http://x/api/v1")
    with pytest.raises(AwaitError, match="could not be reached"):
        lines_await(away, "duet", 4, timeout=0.0, interval=0.01)
    for status, said in ((404, "older than musings 0.19.0"), (401, "answered 401")):
        old = httpx.Client(
            transport=httpx.MockTransport(lambda request, status=status: httpx.Response(status)),
            base_url="http://x/api/v1",
        )
        with pytest.raises(AwaitError, match=said):
            lines_await(old, "duet", 4, timeout=5.0, interval=0.01)


def test_the_cursor_file_survives_being_missing_damaged_or_half_written(tmp_path: Path) -> None:
    """A bad file costs a fresh start, never a crash."""
    path = tmp_path / "deep" / "await.cursor"
    assert cursor_read(path) is None
    cursor_write(path, 41)
    assert cursor_read(path) == 41 and path.read_text() == "41\n"
    cursor_write(path, 42)
    assert cursor_read(path) == 42 and not path.with_name("await.cursor.part").exists()
    for damaged in ("", "forty", "-3", "4.5"):
        path.write_text(damaged)
        assert cursor_read(path) is None
    assert cursorPath_choose("duet") == Path.home() / ".musings" / "await-duet.cursor"


def test_lines_are_written_one_to_a_line_with_room_and_utc_time() -> None:
    """Another agent reads this text, so it carries everything on one line."""
    said = datetime(2026, 12, 27, 23, 7, 47, tzinfo=timezone.utc)
    text = awaited_render(
        [
            AwaitedLine("main", "rudolph", "@duet are you there?", said),
            AwaitedLine("sketches", "muse", "two\nlines", said),
        ]
    )
    assert text == (
        "23:07:47Z #main rudolph> @duet are you there?\n23:07:47Z #sketches muse> two lines"
    )
    assert awaited_render([]) == ""


def test_the_command_prints_the_lines_keeps_the_cursor_and_says_when_nothing_came(
    live_server: LiveServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 0 with lines, 3 with nothing, and the file carries the place between runs."""
    client = live_server.client()
    path = tmp_path / "duet.cursor"
    assert await_run(client, "duet", 0.0, 0.1, path) == EXIT_NOTHING
    assert capsys.readouterr().out == "nothing new for duet in 0 seconds\n"
    before = cursor_read(path)
    assert before is not None
    Room(client, "rudolph").line_say("while nobody waited")
    assert await_run(client, "duet", 5.0, 0.1, path) == EXIT_LINES
    printed = capsys.readouterr().out
    assert printed.endswith("Z #main rudolph> while nobody waited\n") and printed.count("\n") == 1
    after = cursor_read(path)
    assert after is not None and after > before
    assert await_run(client, "duet", 0.0, 0.1, path) == EXIT_NOTHING

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    away = httpx.Client(transport=httpx.MockTransport(refuse), base_url="http://x/api/v1")
    assert await_run(away, "duet", 0.0, 0.1, path) == EXIT_FAILED
    assert "cannot wait" in capsys.readouterr().err and cursor_read(path) == after


def test_spark_await_is_a_mode_of_the_spark_command(
    live_server: LiveServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flag reaches the wait, with its name, timeout and cursor file."""
    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    path = tmp_path / "duet.cursor"
    with pytest.raises(SystemExit) as nothing:
        spark_run(["--name", "duet", "--await", "--timeout", "0", "--cursor", str(path)])
    assert nothing.value.code == EXIT_NOTHING
    Room(live_server.client(), "rudolph").line_say("hello duet")
    with pytest.raises(SystemExit) as found:
        spark_run(["--name", "duet", "--await", "--interval", "0.1", "--cursor", str(path)])
    assert found.value.code == EXIT_LINES
    for bad in (["--await", "--say", "x"], ["--await", "--listen"], ["--await", "--timeout", "-1"]):
        with pytest.raises(SystemExit) as refused:
            spark_run(["--name", "duet", *bad])
        assert refused.value.code == 2


def test_spark_await_as_a_process_blocks_and_then_exits_with_the_line(
    live_server: LiveServer, tmp_path: Path
) -> None:
    """What a waiting session actually runs: one command that returns when the room speaks."""
    import os

    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("MUSINGS_")
    }
    environment.update(
        MUSINGS_URL=live_server.url,
        MUSINGS_TOKEN=TEST_TOKEN,
        PYTHONPATH=str(Path(__file__).resolve().parents[2]),
    )
    command = [sys.executable, "-m", "client.spark", "--name", "duet", "--await"]
    command += ["--interval", "0.1", "--cursor", str(tmp_path / "c"), "--timeout", "20"]
    process = subprocess.Popen(
        command,
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(1.5)
    assert process.poll() is None, "it waits while the room is quiet"
    Room(live_server.client(), "rudolph").line_say("@duet wake up")
    out, err = process.communicate(timeout=15)
    assert process.returncode == EXIT_LINES, err
    assert out.strip().endswith("Z #main rudolph> @duet wake up")


def test_a_room_of_another_organisation_is_named_with_it_and_can_be_answered_by_that_word(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wait names the room by the word --room takes; the rooms there were before organisations keep theirs."""
    client = live_server.client()
    for org in ("films", "reza"):
        assert client.post("/orgs", json={"name": org}).status_code == 201
    for path, name in (("/orgs/films/rooms", "dharma"), ("/orgs/reza/rooms", "reza"), ("/rooms", "sketches")):
        assert client.post(path, json={"name": name}).status_code == 201
    start = lines_await(client, "duet", None, timeout=0.0, interval=0.1).cursor
    for address in ("films/dharma", "reza", "sketches", "main"):
        Room(client, "muse", roomName=address).line_say(f"said in {address}")
    awaited = lines_await(client, "duet", start, timeout=5.0, interval=0.1, settle=0.2)
    assert [(each.org, each.room, each.address) for each in awaited.lines] == [
        ("films", "dharma", "films/dharma"), ("reza", "reza", "reza"),
        ("musings", "sketches", "sketches"), ("musings", "main", "main"),
    ]  # fmt: skip
    assert [line.split()[1] for line in awaited_render(awaited.lines).splitlines()] == [
        "#films/dharma", "#reza", "#sketches", "#main",
    ]  # fmt: skip

    monkeypatch.setattr("client.spark.transport.client_build", live_server.client)
    with pytest.raises(SystemExit) as said:
        spark_run(["--name", "duet", "--room", "films/dharma", "--say", "answering there"])
    assert said.value.code in (0, None)
    assert [line["content"] for line in client.get("/orgs/films/rooms/dharma/messages").json()] == [
        "[spark] said in films/dharma", "[spark] answering there",
    ]  # fmt: skip
    room = Room(client, "duet", roomName="films/dharma")
    assert spark.topic_report(room, "the reel").startswith("the topic is")
    assert client.get("/orgs/films/rooms/dharma/topic").json()["topic"] == "the reel"
    listing = spark.rooms_report(room).splitlines()
    assert [line[:2] + line[2:26].strip() for line in listing] == [
        "  main", "  sketches", "* films/dharma", "  reza",
    ]  # fmt: skip


def test_a_feed_from_a_server_that_knows_no_organisations_reads_as_it_always_did() -> None:
    """Without the field, every room is the server's own, and its line is written as before."""
    feed = spark_await._Feed.model_validate(
        {"messages": [{"author": "muse", "content": "[spark] hi", "createdAt": "2026-12-27T23:07:47Z", "room": "reza", "seq": 3}], "cursor": 3}
    )
    lines = spark_await._lines_pick(feed, "duet")
    assert [(each.org, each.address) for each in lines] == [("musings", "reza")]
    assert awaited_render(lines) == "23:07:47Z #reza muse> hi"
