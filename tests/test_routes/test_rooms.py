"""Tests for named rooms: separate lists, separate logs, and the main room left as it was."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.main import app_create
from app.services import message_store as ms
from app.services import room_registry as rr
from app.services.message_store import MessageStore, message_store_get
from app.services.room_registry import RoomRegistry, room_registry_get

MESSAGES = "/api/v1/messages"
ROOMS = "/api/v1/rooms"


@pytest.fixture
def kept(test_client: TestClient, tmp_path: Path) -> TestClient:
    """A client whose rooms all keep their logs in a temporary directory."""
    main = MessageStore(tmp_path / "rooms" / "main")
    registry = RoomRegistry(tmp_path / "rooms")
    test_client.app.dependency_overrides[message_store_get] = lambda: main
    test_client.app.dependency_overrides[room_registry_get] = lambda: registry
    return test_client


def said(client: TestClient, auth: dict[str, str], path: str) -> list[str]:
    """Return the contents of a message list."""
    return [line["content"] for line in client.get(path, headers=auth).json()]


def test_the_main_room_is_the_messages_list_under_another_name(
    test_client: TestClient, auth_headers
) -> None:
    """/messages and /rooms/main/messages are one list, whichever is written to."""
    test_client.post(MESSAGES, json={"content": "by the old path"}, headers=auth_headers)
    posted = test_client.post(
        f"{ROOMS}/main/messages", json={"content": "by the new path"}, headers=auth_headers
    )
    assert posted.status_code == 201
    both = ["by the old path", "by the new path"]
    assert said(test_client, auth_headers, MESSAGES) == both
    assert said(test_client, auth_headers, f"{ROOMS}/main/messages") == both
    listed = test_client.get(ROOMS, headers=auth_headers).json()
    assert [(room["name"], room["message_count"]) for room in listed] == [("main", 2)]
    assert listed[0]["last_at"] is not None


def test_a_new_room_is_separate_from_the_main_room(test_client: TestClient, auth_headers) -> None:
    """What is said in one room is not seen in another."""
    made = test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    assert made.status_code == 201
    assert made.json() == {
        "name": "sketches", "message_count": 0, "last_at": None, "topic": "", "files_home": "", "org": "musings",
    }
    again = test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    assert again.status_code == 200

    test_client.post(MESSAGES, json={"content": "in main"}, headers=auth_headers)
    test_client.post(
        f"{ROOMS}/sketches/messages", json={"content": "in sketches"}, headers=auth_headers
    )
    assert said(test_client, auth_headers, MESSAGES) == ["in main"]
    assert said(test_client, auth_headers, f"{ROOMS}/sketches/messages") == ["in sketches"]
    names = [room["name"] for room in test_client.get(ROOMS, headers=auth_headers).json()]
    assert names == ["main", "sketches"]


def test_asking_to_make_main_answers_with_the_main_room(
    test_client: TestClient, auth_headers
) -> None:
    """main always exists, so making it is the same as finding it."""
    test_client.post(MESSAGES, json={"content": "one"}, headers=auth_headers)
    answer = test_client.post(ROOMS, json={"name": "main"}, headers=auth_headers)
    assert answer.status_code == 200 and answer.json()["message_count"] == 1


def test_an_unknown_room_is_not_made_by_posting_to_it(
    test_client: TestClient, auth_headers
) -> None:
    """A typo in a path is a 404, not a new room."""
    for method, path in (
        ("GET", "/nowhere/messages"),
        ("POST", "/nowhere/messages"),
        ("POST", "/nowhere/clear"),
        ("GET", "/nowhere/saved"),
    ):
        answer = test_client.request(
            method, ROOMS + path, json={"content": "x", "name": "x"}, headers=auth_headers
        )
        assert answer.status_code == 404, path
    assert [room["name"] for room in test_client.get(ROOMS, headers=auth_headers).json()] == [
        "main"
    ]


@pytest.mark.parametrize("name", ["../escape", "a/b", ".hidden", "with space", "x" * 65])
def test_room_names_that_could_leave_the_directory_are_refused(
    kept: TestClient, auth_headers, tmp_path: Path, name: str
) -> None:
    """A room name is a directory name and nothing more."""
    assert kept.post(ROOMS, json={"name": name}, headers=auth_headers).status_code == 422
    assert sorted(item.name for item in (tmp_path / "rooms").iterdir()) == ["main"]


def test_each_room_has_its_own_history(kept: TestClient, auth_headers) -> None:
    """Clearing, saving and restoring one room leaves the other alone."""
    kept.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    kept.post(MESSAGES, json={"content": "main line"}, headers=auth_headers)
    kept.post(f"{ROOMS}/sketches/messages", json={"content": "a sketch"}, headers=auth_headers)

    saved = kept.post(f"{ROOMS}/sketches/save", json={"name": "v1"}, headers=auth_headers)
    assert saved.status_code == 201 and saved.json()["message_count"] == 1
    cleared = kept.post(f"{ROOMS}/sketches/clear", headers=auth_headers).json()
    assert cleared["cleared"] == 1 and cleared["archive"]
    assert said(kept, auth_headers, f"{ROOMS}/sketches/messages") == []
    assert said(kept, auth_headers, MESSAGES) == ["main line"]

    assert len(kept.get(f"{ROOMS}/sketches/saved", headers=auth_headers).json()) == 2
    assert kept.get("/api/v1/room/saved", headers=auth_headers).json() == []
    assert kept.get(f"{ROOMS}/main/saved", headers=auth_headers).json() == []
    # One room's saved copy cannot be put into another.
    crossed = kept.post("/api/v1/room/restore", json={"name": "v1"}, headers=auth_headers)
    assert crossed.status_code == 404
    kept.post(f"{ROOMS}/sketches/restore", json={"name": "v1"}, headers=auth_headers)
    assert said(kept, auth_headers, f"{ROOMS}/sketches/messages") == ["a sketch"]
    assert said(kept, auth_headers, MESSAGES) == ["main line"]


def test_a_paired_agent_reads_and_posts_in_a_room_under_its_own_name_and_no_more(
    test_client: TestClient, auth_headers, monkeypatch
) -> None:
    """A grant works in any room as it does in main, and cannot make or manage rooms."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    begun = test_client.post(
        "/api/v1/oauth/device_authorization",
        data={"client_id": "dot", "scope": "messages:read messages:post"},
    ).json()
    test_client.post(
        "/api/v1/pairing/approve",
        json={
            "user_code": begun["user_code"],
            "agent": "dot",
            "scopes": ["messages:read", "messages:post"],
        },
        headers=auth_headers,
    )
    token = test_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": begun["device_code"],
        },
    ).json()["access_token"]
    agent = {"Authorization": f"Bearer {token}"}
    test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)

    posted = test_client.post(
        f"{ROOMS}/sketches/messages", json={"content": "hi", "author": "rudolph"}, headers=agent
    )
    assert posted.status_code == 201 and posted.json()["author"] == "dot"
    assert said(test_client, agent, f"{ROOMS}/sketches/messages") == ["hi"]
    assert [room["name"] for room in test_client.get(ROOMS, headers=agent).json()] == [
        "main",
        "sketches",
    ]
    for method, path in (
        ("POST", ""),
        ("POST", "/sketches/save"),
        ("GET", "/sketches/saved"),
        ("POST", "/sketches/restore"),
        ("POST", "/sketches/clear"),
    ):
        refused = test_client.request(method, ROOMS + path, json={"name": "x"}, headers=agent)
        assert refused.status_code == 403, path


def manager_pair(test_client: TestClient, auth_headers, asked: str, granted: list[str]):
    """Pair an agent, asking for some scopes and being granted some, and return the answers."""
    begun = test_client.post(
        "/api/v1/oauth/device_authorization", data={"client_id": "rudolph", "scope": asked}
    )
    assert begun.status_code == 200, begun.text
    approved = test_client.post(
        "/api/v1/pairing/approve",
        json={"user_code": begun.json()["user_code"], "agent": "rudolph", "scopes": granted},
        headers=auth_headers,
    )
    if approved.status_code != 200:
        return approved, None
    tokens = test_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": begun.json()["device_code"],
        },
    ).json()
    return approved, tokens


def test_a_grant_that_may_manage_rooms_makes_saves_restores_and_clears_them(
    kept: TestClient, auth_headers, monkeypatch
) -> None:
    """rooms:manage gives a paired browser the room commands, and nothing beyond them."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    everything = "messages:read messages:post rooms:manage"
    _, tokens = manager_pair(kept, auth_headers, everything, everything.split())
    assert sorted(tokens["scope"].split()) == sorted(everything.split())
    owner = {"Authorization": f"Bearer {tokens['access_token']}"}

    assert kept.post(ROOMS, json={"name": "sketches"}, headers=owner).status_code == 201
    said_in = f"{ROOMS}/sketches/messages"
    assert kept.post(said_in, json={"content": "a sketch"}, headers=owner).status_code == 201
    saved = kept.post(f"{ROOMS}/sketches/save", json={"name": "keep"}, headers=owner)
    assert saved.status_code == 201 and saved.json()["message_count"] == 1
    assert kept.post(f"{ROOMS}/sketches/clear", headers=owner).json()["cleared"] == 1
    assert said(kept, owner, said_in) == []
    kinds = {each["kind"] for each in kept.get(f"{ROOMS}/sketches/saved", headers=owner).json()}
    assert kinds == {"saved", "archive"}
    restored = kept.post(f"{ROOMS}/sketches/restore", json={"name": "keep"}, headers=owner)
    assert restored.status_code == 200 and said(kept, owner, said_in) == ["a sketch"]
    assert (
        kept.post("/api/v1/room/save", json={"name": "main-keep"}, headers=owner).status_code == 201
    )
    assert kept.get("/api/v1/room/saved", headers=owner).status_code == 200

    for method, path in (
        ("DELETE", "/api/v1/messages"),
        ("GET", "/api/v1/pairing/grants"),
        ("GET", "/api/v1/jobs/pending"),
        ("GET", "/api/v1/rush/executors"),
    ):
        assert kept.request(method, path, headers=owner).status_code == 401, path


def test_managing_rooms_is_granted_only_when_asked_for_and_approved(
    test_client: TestClient, auth_headers, monkeypatch
) -> None:
    """Neither the device alone nor the administrator alone can add the scope."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    two = ["messages:read", "messages:post"]
    everything = "messages:read messages:post rooms:manage"

    _, narrowed = manager_pair(test_client, auth_headers, everything, two)
    assert sorted(narrowed["scope"].split()) == sorted(two)
    plain = {"Authorization": f"Bearer {narrowed['access_token']}"}
    assert test_client.post(ROOMS, json={"name": "x"}, headers=plain).status_code == 403
    assert test_client.post(f"{ROOMS}/main/clear", headers=plain).status_code == 403

    widened, tokens = manager_pair(
        test_client, auth_headers, "messages:read messages:post", everything.split()
    )
    assert widened.status_code != 200 and tokens is None

    unknown = test_client.post(
        "/api/v1/oauth/device_authorization",
        data={"client_id": "rudolph", "scope": "messages:read rooms:own"},
    )
    assert unknown.status_code == 400 and unknown.json()["error"] == "invalid_scope"


def test_a_connector_is_not_offered_the_scope_that_manages_rooms(
    test_client: TestClient, monkeypatch
) -> None:
    """A connector's sign-in is told of the room and file scopes, and never of managing rooms."""
    from app.models.pairing import ALL_SCOPES, CONNECTOR_SCOPES, ServerMetadata

    assert CONNECTOR_SCOPES == ("messages:read", "messages:post", "files:read", "files:write")
    assert set(ALL_SCOPES) - set(CONNECTOR_SCOPES) == {"rooms:manage"}
    told = ServerMetadata.model_fields["scopesSupported"].default
    assert told == ["messages:read", "messages:post", "files:read", "files:write"]


def test_rooms_need_a_credential(test_client: TestClient, auth_headers) -> None:
    """Nothing about rooms is public."""
    test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    for method, path in (
        ("GET", ""),
        ("POST", ""),
        ("GET", "/sketches/messages"),
        ("POST", "/sketches/messages"),
        ("POST", "/sketches/clear"),
    ):
        bare = test_client.request(method, ROOMS + path, json={"name": "x", "content": "x"})
        assert bare.status_code == 401, path


def test_a_post_in_any_room_rings_the_doorbell(test_client: TestClient, auth_headers) -> None:
    """An agent following a side room is woken like one following main."""
    from app.services.doorbell import doorbell_get

    rung: list[str] = []

    class Bell:
        def message_notice(self, message) -> None:
            rung.append(message.content)

    test_client.app.dependency_overrides[doorbell_get] = lambda: Bell()
    test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    test_client.post(f"{ROOMS}/sketches/messages", json={"content": "wake"}, headers=auth_headers)
    assert rung == ["wake"]


def test_a_restarted_server_finds_every_room(tmp_path: Path, monkeypatch, auth_headers) -> None:
    """Two runs of the real application on one base directory share all the rooms."""
    monkeypatch.setattr(settings_get(), "musingsBaseDir", tmp_path)
    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    monkeypatch.setattr(rr, "ROOM_REGISTRY", RoomRegistry())
    with TestClient(app_create()) as first:
        first.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
        first.post(MESSAGES, json={"content": "main line"}, headers=auth_headers)
        first.post(f"{ROOMS}/sketches/messages", json={"content": "a sketch"}, headers=auth_headers)
    assert (tmp_path / "orgs" / "musings" / "sketches" / "current.jsonl").is_file()

    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    monkeypatch.setattr(rr, "ROOM_REGISTRY", RoomRegistry())
    with TestClient(app_create()) as second:
        assert said(second, auth_headers, MESSAGES) == ["main line"]
        assert said(second, auth_headers, f"{ROOMS}/sketches/messages") == ["a sketch"]
        listed = second.get(ROOMS, headers=auth_headers).json()
        assert [(room["name"], room["message_count"]) for room in listed] == [
            ("main", 1),
            ("sketches", 1),
        ]


def test_the_registry_leaves_the_main_room_and_stray_directories_alone(tmp_path: Path) -> None:
    """Only directories that could be rooms are rooms, and main is not the registry's."""
    for name in ("main", "sketches", ".git", "has space"):
        (tmp_path / name).mkdir()
    (tmp_path / "a-file").write_text("x")
    assert RoomRegistry(tmp_path).names_list() == ["sketches"]


FEED = f"{ROOMS}/feed"


def test_every_message_says_its_room_and_is_numbered_in_one_order(
    test_client: TestClient, auth_headers
) -> None:
    """Numbers grow across rooms, so one number orders everything on the server."""
    test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    posted = [
        test_client.post(path, json={"content": text}, headers=auth_headers).json()
        for path, text in (
            (MESSAGES, "one"),
            (f"{ROOMS}/sketches/messages", "two"),
            (f"{ROOMS}/main/messages", "three"),
        )
    ]
    assert [message["room"] for message in posted] == ["main", "sketches", "main"]
    numbers = [message["seq"] for message in posted]
    assert numbers == sorted(numbers) and len(set(numbers)) == 3 and numbers[0] > 0
    listed = test_client.get(MESSAGES, headers=auth_headers).json()
    assert [(message["content"], message["room"]) for message in listed] == [
        ("one", "main"),
        ("three", "main"),
    ]
    # The fields a reader had before are all still there.
    assert {"messageId", "content", "author", "createdAt"} <= set(listed[0])


def test_the_feed_gives_one_reader_everything_new_with_one_number_to_remember(
    test_client: TestClient, auth_headers
) -> None:
    """Read, remember the cursor, read again: only what came since, from any room."""
    test_client.post(ROOMS, json={"name": "sketches"}, headers=auth_headers)
    test_client.post(MESSAGES, json={"content": "one"}, headers=auth_headers)
    test_client.post(f"{ROOMS}/sketches/messages", json={"content": "two"}, headers=auth_headers)

    first = test_client.get(FEED, headers=auth_headers).json()
    assert [(m["room"], m["content"]) for m in first["messages"]] == [
        ("main", "one"),
        ("sketches", "two"),
    ]
    assert first["more"] is False and first["cursor_known"] is True
    assert first["cursor"] == first["messages"][-1]["seq"]

    quiet = test_client.get(FEED, params={"after": first["cursor"]}, headers=auth_headers).json()
    assert quiet["messages"] == [] and quiet["cursor"] == first["cursor"]

    test_client.post(f"{ROOMS}/sketches/messages", json={"content": "three"}, headers=auth_headers)
    again = test_client.get(FEED, params={"after": first["cursor"]}, headers=auth_headers).json()
    assert [(m["room"], m["content"]) for m in again["messages"]] == [("sketches", "three")]
    assert again["cursor"] > first["cursor"]


def test_the_feed_can_be_narrowed_to_some_rooms(test_client: TestClient, auth_headers) -> None:
    """A reader that follows one room is not handed the others."""
    for name in ("sketches", "ops"):
        test_client.post(ROOMS, json={"name": name}, headers=auth_headers)
        test_client.post(f"{ROOMS}/{name}/messages", json={"content": name}, headers=auth_headers)
    test_client.post(MESSAGES, json={"content": "main"}, headers=auth_headers)

    def contents(rooms: str) -> list[str]:
        answer = test_client.get(FEED, params={"rooms": rooms}, headers=auth_headers)
        return [message["content"] for message in answer.json()["messages"]]

    assert contents("main") == ["main"]
    assert contents("ops, sketches,ops") == ["sketches", "ops"]
    missing = test_client.get(FEED, params={"rooms": "main,nowhere"}, headers=auth_headers)
    assert missing.status_code == 404


def test_the_feed_pages_without_losing_or_repeating_a_message(
    test_client: TestClient, auth_headers
) -> None:
    """With a limit, following the cursor walks every message exactly once."""
    for index in range(7):
        test_client.post(MESSAGES, json={"content": f"m{index}"}, headers=auth_headers)
    seen: list[str] = []
    cursor, pages = 0, 0
    while True:
        page = test_client.get(
            FEED, params={"after": cursor, "limit": 3}, headers=auth_headers
        ).json()
        seen += [message["content"] for message in page["messages"]]
        cursor, pages = page["cursor"], pages + 1
        if not page["more"]:
            break
    assert seen == [f"m{index}" for index in range(7)] and pages == 3
    for bad in ({"limit": 0}, {"limit": 501}, {"after": -1}):
        assert test_client.get(FEED, params=bad, headers=auth_headers).status_code == 422


def test_a_cursor_from_another_server_starts_the_reader_again(
    test_client: TestClient, auth_headers
) -> None:
    """A number no message has reached is answered from the start, and flagged."""
    test_client.post(MESSAGES, json={"content": "one"}, headers=auth_headers)
    answer = test_client.get(FEED, params={"after": 10**12}, headers=auth_headers).json()
    assert answer["cursor_known"] is False
    assert [message["content"] for message in answer["messages"]] == ["one"]
    assert answer["cursor"] == answer["messages"][0]["seq"]


def test_the_feed_needs_a_credential_and_a_grant_may_read_it(
    test_client: TestClient, auth_headers
) -> None:
    """Public callers get nothing; the service token reads it."""
    assert test_client.get(FEED).status_code == 401
    assert test_client.get(FEED, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert test_client.get(FEED, headers=auth_headers).status_code == 200


def test_numbers_keep_growing_across_a_restart_a_clear_and_a_restore(
    kept: TestClient, auth_headers, tmp_path: Path
) -> None:
    """No number is given twice, and a restored message is not new to a feed reader."""
    from app.services.message_store import Sequence

    first = kept.post(MESSAGES, json={"content": "one"}, headers=auth_headers).json()
    kept.post("/api/v1/room/save", json={"name": "kept"}, headers=auth_headers)
    kept.post("/api/v1/room/clear", headers=auth_headers)
    cursor = kept.get(FEED, headers=auth_headers).json()["cursor"]

    # A new process: its own count, the same directory, the room cleared.
    again = MessageStore(tmp_path / "rooms" / "main", sequence=Sequence())
    assert again.sequence.last >= first["seq"]
    kept.app.dependency_overrides[message_store_get] = lambda: again
    second = kept.post(MESSAGES, json={"content": "two"}, headers=auth_headers).json()
    assert second["seq"] > first["seq"]

    kept.post("/api/v1/room/restore", json={"name": "kept"}, headers=auth_headers)
    restored = kept.get(MESSAGES, headers=auth_headers).json()
    assert [(m["content"], m["seq"]) for m in restored] == [("one", first["seq"])]
    after = kept.get(FEED, params={"after": max(cursor, second["seq"])}, headers=auth_headers)
    assert after.json()["messages"] == []


def test_a_log_from_before_numbering_is_numbered_once_and_keeps_its_numbers(
    tmp_path: Path,
) -> None:
    """0.18.0 logs have no room or seq; they load, get numbers in order, and keep them."""
    import asyncio
    import json

    from app.services.message_store import Sequence

    old = [
        {
            "op": "post",
            "message": {
                "messageId": f"m{n}",
                "content": f"c{n}",
                "author": "muse",
                "createdAt": "2026-12-27T12:00:00Z",
            },
        }
        for n in range(3)
    ]
    (tmp_path / "current.jsonl").write_text("".join(json.dumps(line) + "\n" for line in old))
    loaded = asyncio.run(MessageStore(tmp_path, "sketches", Sequence()).message_list())
    assert [m.seq for m in loaded] == [1, 2, 3]
    assert {m.room for m in loaded} == {"sketches"}
    reloaded = asyncio.run(MessageStore(tmp_path, "sketches", Sequence()).message_list())
    assert reloaded == loaded


def test_a_room_has_a_topic_that_is_set_announced_listed_and_kept(
    test_client: TestClient, auth_headers, tmp_path, monkeypatch
) -> None:
    """The topic is set by one who manages rooms, said in the room, shown in listings, and survives a clear."""
    from app.core.config import settings_get
    from tests.test_routes.test_files import grant_pair

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    manager = grant_pair(test_client, auth_headers, ["messages:read", "messages:post", "rooms:manage"])
    agent = grant_pair(test_client, auth_headers, ["messages:read", "messages:post"])
    assert test_client.post("/api/v1/rooms", json={"name": "sketches"}, headers=auth_headers).status_code == 201
    path = "/api/v1/rooms/sketches/topic"

    assert test_client.get(path, headers=agent).json() == {"room": "sketches", "topic": ""}
    assert test_client.put(path, json={"text": "x"}, headers=agent).status_code == 403
    assert test_client.delete(path, headers=agent).status_code == 403
    assert test_client.put(path, json={"text": "x"}).status_code == 401

    put = test_client.put(path, json={"text": "  plan the   harbor demo "}, headers=manager)
    assert put.status_code == 200 and put.json() == {"room": "sketches", "topic": "plan the harbor demo"}
    assert test_client.get(path, headers=agent).json()["topic"] == "plan the harbor demo"
    rooms = {room["name"]: room["topic"] for room in test_client.get("/api/v1/rooms", headers=agent).json()}
    assert rooms == {"main": "", "sketches": "plan the harbor demo"}
    lines = test_client.get("/api/v1/rooms/sketches/messages", headers=agent).json()
    assert [(line["author"], line["content"]) for line in lines] == [
        ("topic", "[spark] rudolph set the topic: plan the harbor demo")
    ]
    feed = test_client.get("/api/v1/rooms/feed?after=0", headers=agent).json()
    assert feed["messages"][-1]["room"] == "sketches", "those who follow the feed learn of it"

    byToken = test_client.put(path, json={"text": "ship it", "set_by": "muse"}, headers=auth_headers)
    assert byToken.json()["topic"] == "ship it"
    last = test_client.get("/api/v1/rooms/sketches/messages", headers=agent).json()[-1]
    assert last["content"] == "[spark] muse set the topic: ship it"

    for body in ({"text": ""}, {"text": "x" * 301}, {}):
        assert test_client.put(path, json=body, headers=manager).status_code == 422, body
    assert test_client.put(path, json={"text": "   "}, headers=manager).status_code == 400
    assert test_client.get(path, headers=agent).json()["topic"] == "ship it", "a refused change changes nothing"
    assert test_client.put("/api/v1/rooms/nowhere/topic", json={"text": "x"}, headers=manager).status_code == 404

    assert test_client.post("/api/v1/rooms/sketches/clear", headers=manager).status_code == 200
    assert test_client.get(path, headers=agent).json()["topic"] == "ship it", "the topic is the room's, not its history's"

    dropped = test_client.delete(path, headers=manager)
    assert dropped.status_code == 200 and dropped.json()["topic"] == ""
    said = [line["content"] for line in test_client.get("/api/v1/rooms/sketches/messages", headers=agent).json()]
    assert said == ["[spark] rudolph cleared the topic."]
    assert test_client.delete(path, headers=manager).status_code == 200
    assert len(test_client.get("/api/v1/rooms/sketches/messages", headers=agent).json()) == 1, "clearing nothing says nothing"


def test_a_topic_is_read_again_when_the_server_starts(tmp_path) -> None:
    """The topic is kept beside the room's log."""
    import asyncio

    from app.services.message_store import MessageStore

    first = MessageStore(tmp_path / "room")
    assert asyncio.run(first.topic_set("plan the demo")) == "plan the demo"
    assert MessageStore(tmp_path / "room").topic == "plan the demo"
    asyncio.run(first.topic_set(""))
    assert MessageStore(tmp_path / "room").topic == ""


def test_the_holder_of_the_service_token_says_who_clears_a_topic(test_client: TestClient, auth_headers) -> None:
    """A client that holds the service token names its person, as it does when setting a timer."""
    path = "/api/v1/rooms/main/topic"
    assert test_client.put(path, json={"text": "x", "set_by": "rudolph"}, headers=auth_headers).status_code == 200
    assert test_client.delete(path + "?set_by=Not%20A%20Name", headers=auth_headers).status_code == 422
    assert test_client.delete(path + "?set_by=rudolph", headers=auth_headers).status_code == 200
    last = test_client.get("/api/v1/rooms/main/messages", headers=auth_headers).json()[-1]
    assert (last["author"], last["content"]) == ("topic", "[spark] rudolph cleared the topic.")
