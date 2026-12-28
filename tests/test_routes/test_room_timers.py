"""A room's timer: what sets it, when it speaks, and when it stops."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.models.message import MessageCreate
from app.services.doorbell import Doorbell
from app.services.message_store import MessageStore
from app.services.room_timers import TIMER_AUTHOR, RoomTimers, room_timers_get
from client.spark import SPARK_MARKER

ROOMS = "/api/v1/rooms"
START = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)


class Rung(Doorbell):
    """A doorbell that only counts what it was told of."""

    def __init__(self) -> None:
        """Start with nothing noticed."""
        super().__init__()
        self.noticed: list[str] = []

    def message_notice(self, message) -> None:
        """Record the line in place of ringing."""
        self.noticed.append(message.content)


@pytest.fixture
def timers(test_client: TestClient) -> RoomTimers:
    """Timers of this test's own, in place of the process-wide ones."""
    own = RoomTimers()
    test_client.app.dependency_overrides[room_timers_get] = lambda: own
    return own


def run(timers: RoomTimers, store: MessageStore, bell: Doorbell, now: datetime) -> list[str]:
    """Look at the timers once, at a given moment, and return what they said."""
    said = asyncio.run(timers.timers_run(lambda name: store if name == "main" else None, bell, now))
    return [each.content for each in said]


def say(store: MessageStore, author: str, text: str = "hello") -> None:
    """Say a line in the room, as spark does."""
    asyncio.run(store.message_post(MessageCreate(content=SPARK_MARKER + text, author=author)))


def test_a_timer_speaks_only_once_the_room_has_been_quiet_for_its_time() -> None:
    """Silence is what is measured, from the later of the last line and the setting."""
    timers, store, bell = RoomTimers(), MessageStore(), Rung()
    timers.timer_set("main", 300, "keep  going\n please", "rudolph", 5, START)

    assert run(timers, store, bell, START + timedelta(seconds=299)) == []
    said = run(timers, store, bell, START + timedelta(seconds=300))
    assert said == [f"{SPARK_MARKER}keep going please (timer set by rudolph; nudge 1 of 5)"]
    assert bell.noticed == said, "a nudge rings the doorbell as any line does"
    last = asyncio.run(store.message_list())[-1]
    assert last.author == TIMER_AUTHOR


def test_a_line_from_anyone_puts_the_timer_off_and_starts_its_count_again() -> None:
    """Talk resets both the wait and the count of unanswered nudges."""
    timers, store, bell = RoomTimers(), MessageStore(), Rung()
    say(store, "muse", "said before the timer was set")
    begun = datetime.now(timezone.utc) + timedelta(seconds=1)
    timer = timers.timer_set("main", 60, "anyone?", "rudolph", 3, begun)

    assert len(run(timers, store, bell, begun + timedelta(seconds=60))) == 1
    assert timer.unanswered == 1
    say(store, "dot", "here")
    spoke = asyncio.run(store.message_list())[-1].createdAt
    assert spoke < begun + timedelta(seconds=60), "the test's clock runs ahead of the real one"
    timer.quietSince = spoke - timedelta(seconds=1)
    assert run(timers, store, bell, spoke + timedelta(seconds=59)) == []
    assert timer.unanswered == 0, "somebody answered"
    said = run(timers, store, bell, spoke + timedelta(seconds=60))
    assert said[0].endswith("nudge 1 of 3)")


def test_mail_that_is_not_a_line_of_the_room_is_not_speech() -> None:
    """A job result in the main room neither breaks the silence nor answers a nudge."""
    timers, store, bell = RoomTimers(), MessageStore(), Rung()
    timers.timer_set("main", 60, "anyone?", "rudolph", 5, START)
    asyncio.run(store.message_post(MessageCreate(content="a job finished", author="agy")))
    assert len(run(timers, store, bell, START + timedelta(seconds=60))) == 1


def test_a_timer_stops_after_its_limit_of_unanswered_nudges() -> None:
    """A room nobody is in does not talk to itself for ever."""
    timers, store, bell = RoomTimers(), MessageStore(), Rung()
    timers.timer_set("main", 60, "anyone?", "rudolph", 2, START)
    moment = START
    said: list[str] = []
    for _ in range(10):
        moment += timedelta(seconds=60)
        said += run(timers, store, bell, moment)
    assert [each[-13:] for each in said] == ["nudge 1 of 2)", "nudge 2 of 2)"]
    assert timers.timer_get("main") is None


def test_a_timer_whose_room_is_gone_is_dropped_and_bad_settings_are_refused() -> None:
    """The registry keeps nothing it cannot run."""
    timers, bell = RoomTimers(), Rung()
    timers.timer_set("gone", 60, "anyone?", "rudolph", 2, START)
    assert asyncio.run(timers.timers_run(lambda name: None, bell, START)) == []
    assert timers.timer_get("gone") is None
    for seconds, text, limit in (
        (59, "x", 1),
        (86_401, "x", 1),
        (60, "x" * 501, 1),
        (60, "x", 0),
        (60, "x", 51),
    ):
        with pytest.raises(ValueError):
            timers.timer_set("main", seconds, text, "rudolph", limit)


def test_the_routes_set_show_and_stop_a_rooms_timer(
    test_client: TestClient, auth_headers, timers: RoomTimers
) -> None:
    """PUT sets, GET shows, DELETE stops; an unknown room is a 404."""
    path = f"{ROOMS}/main/timer"
    assert test_client.get(path, headers=auth_headers).json() == {
        "room": "main", "active": False, "seconds": None, "text": None,
        "set_by": None, "limit": None, "unanswered": None, "next_at": None,
    }  # fmt: skip
    put = test_client.put(path, json={"seconds": 300, "text": "anyone?"}, headers=auth_headers)
    assert put.status_code == 200, put.text
    shown = test_client.get(path, headers=auth_headers).json()
    assert (shown["active"], shown["seconds"], shown["text"], shown["limit"], shown["unanswered"]) == (
        True, 300, "anyone?", 5, 0,
    )  # fmt: skip
    assert shown["set_by"] == "admin" and shown["next_at"] is not None
    named = {"seconds": 60, "text": "x", "limit": 2, "set_by": "rudolph"}
    assert test_client.put(path, json=named, headers=auth_headers).json()["set_by"] == "rudolph"
    assert timers.timer_get("main").seconds == 60, "a second setting replaces the first"

    assert test_client.delete(path, headers=auth_headers).json()["active"] is False
    assert test_client.delete(path, headers=auth_headers).status_code == 200
    assert timers.timer_get("main") is None

    for body in (
        {"seconds": 59, "text": "x"},
        {"seconds": 60, "text": "x" * 501},
        {"seconds": 60, "text": "x", "limit": 51},
    ):
        assert test_client.put(path, json=body, headers=auth_headers).status_code == 422, body
    untitled = test_client.put(path, json={"seconds": 60, "text": ""}, headers=auth_headers)
    assert untitled.status_code == 400 and "topic" in untitled.json()["detail"]
    for method in ("GET", "PUT", "DELETE"):
        gone = test_client.request(
            method,
            f"{ROOMS}/nowhere/timer",
            json={"seconds": 60, "text": "x"},
            headers=auth_headers,
        )
        assert gone.status_code == 404, method
    assert test_client.get(path).status_code == 401


def test_only_a_grant_that_manages_rooms_sets_a_timer_and_it_is_set_in_its_name(
    test_client: TestClient, auth_headers, timers: RoomTimers, monkeypatch
) -> None:
    """Reading a timer needs reading; setting and stopping need rooms:manage."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)

    def pair(agent: str, scopes: list[str]) -> dict[str, str]:
        begun = test_client.post(
            "/api/v1/oauth/device_authorization",
            data={"client_id": agent, "scope": " ".join(scopes)},
        ).json()
        test_client.post(
            "/api/v1/pairing/approve",
            json={"user_code": begun["user_code"], "agent": agent, "scopes": scopes},
            headers=auth_headers,
        )
        tokens = test_client.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": begun["device_code"],
            },
        ).json()
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    path = f"{ROOMS}/main/timer"
    agent = pair("dot", ["messages:read", "messages:post"])
    owner = pair("rudolph", ["messages:read", "messages:post", "rooms:manage"])
    body = {"seconds": 60, "text": "anyone?", "set_by": "muse"}

    assert test_client.put(path, json=body, headers=agent).status_code == 403
    assert test_client.delete(path, headers=agent).status_code == 403
    assert test_client.put(path, json=body, headers=owner).json()["set_by"] == "rudolph"
    assert test_client.get(path, headers=agent).json()["active"] is True
    assert test_client.delete(path, headers=owner).json()["active"] is False


def test_the_running_server_says_the_line_without_being_asked(tmp_path, monkeypatch) -> None:
    """The loop the app starts is what runs the timers, in the main room and in others."""
    import time

    import app.main as main
    import app.services.message_store as ms
    import app.services.room_registry as rr
    import app.services.room_timers as rt
    from app.services.room_registry import RoomRegistry

    bell = Rung()
    long_ago = datetime(2020, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(settings_get(), "musingsBaseDir", tmp_path)
    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    monkeypatch.setattr(rr, "ROOM_REGISTRY", RoomRegistry())
    monkeypatch.setattr(rt, "ROOM_TIMERS", RoomTimers())
    monkeypatch.setattr(main, "doorbell_get", lambda: bell)
    monkeypatch.setattr(main, "TIMERS_LOOK_SECONDS", 0.05)
    with TestClient(main.app_create()) as running:
        auth = {"Authorization": f"Bearer {settings_get().musingsToken}"}
        assert running.post(ROOMS, json={"name": "sketches"}, headers=auth).status_code == 201
        rt.ROOM_TIMERS.timer_set("main", 60, "anyone?", "rudolph", 1, long_ago)
        rt.ROOM_TIMERS.timer_set("sketches", 60, "any sketches?", "rudolph", 1, long_ago)
        rt.ROOM_TIMERS.timer_set("nowhere", 60, "x", "rudolph", 1, long_ago)
        deadline = time.monotonic() + 5.0
        while len(bell.noticed) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        lines = [
            (each["author"], each["content"])
            for each in running.get(f"{ROOMS}/sketches/messages", headers=auth).json()
        ]
    assert sorted(bell.noticed) == [
        f"{SPARK_MARKER}any sketches? (timer set by rudolph; nudge 1 of 1)",
        f"{SPARK_MARKER}anyone? (timer set by rudolph; nudge 1 of 1)",
    ]
    assert lines == [("timer", f"{SPARK_MARKER}any sketches? (timer set by rudolph; nudge 1 of 1)")]
    assert rt.ROOM_TIMERS.timers == {}, (
        "each stopped at its limit, and the one with no room was dropped"
    )


def test_a_timer_with_no_line_speaks_of_the_topic_as_it_stands(test_client, auth_headers) -> None:
    """Set with no text in a room that has a topic, a timer nudges with the topic of the moment."""
    from app.services.room_timers import RoomTimer

    assert test_client.put("/api/v1/rooms/main/topic", json={"text": "the demo"}, headers=auth_headers).status_code == 200
    made = test_client.put("/api/v1/rooms/main/timer", json={"seconds": 60}, headers=auth_headers)
    assert made.status_code == 200 and made.json()["text"] == ""

    timer = RoomTimer("main", 60, "", "rudolph", 5, START)
    assert timer.nudge_render("the demo") == (
        "The topic is: the demo. Where does it stand? (timer set by rudolph; nudge 1 of 5)"
    )
    assert timer.nudge_render("ship it").startswith("The topic is: ship it.")
    assert timer.nudge_render("").startswith("The room has gone quiet.")
    assert RoomTimer("main", 60, "anyone?", "rudolph", 5, START).nudge_render("the demo").startswith("anyone?")
