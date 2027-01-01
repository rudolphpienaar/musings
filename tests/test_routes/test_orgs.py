"""Tests for organisations: rooms known by two names, their owners, and the old addresses that still answer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.services import pairing_store, room_timers
from app.services.pairing_store import pairing_store_get
from tests.test_routes.test_users import ALL, API, user_pair
from tests.test_services.test_layout import served

# What the user on the live server was given: no scope for managing rooms, none for writing files.
USER_SCOPES: list[str] = ["messages:read", "messages:post", "files:read"]


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn pairing on for the test."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)


def line_post(client: TestClient, headers: dict[str, str], path: str, text: str) -> int:
    """Post one line to a room by its path, and return the status."""
    body = {"author": "muse", "content": f"[spark] {text}"}
    return client.post(f"{API}{path}/messages", json=body, headers=headers).status_code


def lines_read(client: TestClient, headers: dict[str, str], path: str) -> list[str]:
    """Read a room's lines by its path, without the marker."""
    listed = client.get(f"{API}{path}/messages", headers=headers)
    assert listed.status_code == 200, (path, listed.status_code, listed.text)
    return [line["content"].removeprefix("[spark] ") for line in listed.json()]


def test_every_route_that_names_a_room_or_an_organisation_is_closed_to_a_confined_stranger(
    test_client: TestClient, auth_headers, paired
) -> None:
    """A confined grant is let onto room routes by their shape, so every one of them must refuse a room not its own.

    The routes are read from the API's own description, so one added later is swept without being named here.
    """
    test_client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers)
    for path in ("/rooms", "/orgs/films/rooms"):
        test_client.post(API + path, json={"name": "sketches"}, headers=auth_headers)
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    swept: list[str] = []
    for path, methods in test_client.app.openapi()["paths"].items():
        if "{room}" not in path and "{org}" not in path:
            continue
        asked = path.replace("{org}", "films").replace("{room}", "sketches").replace("{filePath}", "x.txt")
        asked = asked.replace("{grantId}", "0" * 32).replace("{agent}", "sol")
        assert "{" not in asked, f"{path} has a part this sweep does not know how to fill"
        for method in methods:
            answer = test_client.request(method.upper(), asked, json={}, headers=reza)
            # Moving a room is the administrator's: refused as such before the room is even looked for.
            expected = 403 if path.endswith("/move") else 404
            assert answer.status_code == expected, (method, path, answer.status_code, answer.text)
            assert test_client.request(method.upper(), asked, json={}).status_code == 401, (method, path)
            swept.append(f"{method} {path}")
    named_alone = [each for each in swept if "/rooms/{room}" in each and "{org}" not in each]
    named_in_full = [each for each in swept if "/orgs/{org}/rooms/{room}" in each]
    assert len(named_alone) >= 14 and len(named_in_full) == len(named_alone) + 1, swept
    assert {"get /api/v1/orgs/{org}/rooms", "post /api/v1/orgs/{org}/rooms", "get /api/v1/orgs/{org}/rooms/feed",
            "get /api/v1/orgs/{org}/files", "put /api/v1/orgs/{org}/files/{filePath}"} <= set(swept)  # fmt: skip


def test_an_owner_makes_rooms_in_its_own_organisation_without_the_scope_for_managing(
    test_client: TestClient, auth_headers, paired
) -> None:
    """A user with the scopes the live one has makes a room; it is the user's, and still manages nothing else."""
    reza = user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    made = test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza)
    assert made.status_code == 201, made.text
    assert (made.json()["name"], made.json()["org"], made.json()["files_home"]) == ("studio", "reza", "users/reza")
    again = test_client.post(f"{API}/orgs/reza/rooms", json={"name": "studio"}, headers=reza)
    assert again.status_code == 200 and again.json()["org"] == "reza"

    listed = test_client.get(f"{API}/rooms", headers=reza).json()
    assert [(room["org"], room["name"]) for room in listed] == [("reza", "reza"), ("reza", "studio")]
    assert test_client.get(f"{API}/orgs/reza/rooms", headers=reza).json() == listed
    orgs = test_client.get(f"{API}/orgs", headers=reza).json()
    assert orgs == [{"name": "reza", "house": False, "room_count": 2, "files_home": "users/reza", "mine": True}]

    assert line_post(test_client, reza, "/rooms/studio", "first") == 201
    assert line_post(test_client, reza, "/orgs/reza/rooms/studio", "second") == 201
    assert lines_read(test_client, reza, "/rooms/studio") == ["first", "second"]
    feed = test_client.get(f"{API}/rooms/feed?after=0", headers=reza).json()["messages"]
    assert [(line["org"], line["room"], line["author"]) for line in feed] == [("reza", "studio", "reza")] * 2

    # Owning the organisation is leave to make rooms and nothing more: the rest needs the scope, as for anyone.
    for method, path in (("PUT", "/rooms/studio/topic"), ("PUT", "/rooms/studio/timer"), ("POST", "/rooms/studio/clear")):
        refused = test_client.request(method, API + path, json={"text": "x", "seconds": 60}, headers=reza)
        assert refused.status_code == 403, (method, path, refused.status_code)

    everyone = test_client.get(f"{API}/rooms", headers=auth_headers).json()
    assert [(room["org"], room["name"]) for room in everyone] == [
        ("musings", "main"), ("reza", "reza"), ("reza", "studio"),
    ]  # fmt: skip


def test_a_confined_grant_is_held_to_its_organisation_by_every_spelling(
    test_client: TestClient, auth_headers, paired
) -> None:
    """Named alone, named in full, or asked for with a query: another organisation's rooms and files are not there."""
    assert test_client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers).status_code == 201
    for path in ("/rooms", "/orgs/films/rooms"):
        made = test_client.post(API + path, json={"name": "sketches"}, headers=auth_headers)
        assert made.status_code == 201, made.text
    assert line_post(test_client, auth_headers, "/orgs/films/rooms/sketches", "films only") == 201
    assert line_post(test_client, auth_headers, "/orgs/musings/rooms/sketches", "house only") == 201
    test_client.put(f"{API}/files/preview/reel.txt", content=b"shared", headers=auth_headers)
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    assert test_client.post(f"{API}/rooms", json={"name": "sketches"}, headers=reza).status_code == 201
    assert line_post(test_client, reza, "/rooms/sketches", "mine") == 201

    # Her own room of a name two others also have: the name alone means hers.
    assert lines_read(test_client, reza, "/rooms/sketches") == ["mine"]
    assert lines_read(test_client, reza, "/orgs/reza/rooms/sketches") == ["mine"]
    body = {"content": "x", "text": "x", "name": "x", "seconds": 60, "to": "reza"}
    outside = [
        ("GET", "/orgs/films/rooms"), ("GET", "/orgs/musings/rooms"), ("GET", "/orgs/films/rooms/feed"),
        ("GET", "/orgs/films/rooms/sketches/messages"), ("POST", "/orgs/films/rooms/sketches/messages"),
        ("GET", "/orgs/musings/rooms/sketches/messages"), ("GET", "/orgs/musings/rooms/main/messages"),
        ("PUT", "/orgs/films/rooms/sketches/topic"), ("POST", "/orgs/films/rooms/sketches/clear"),
        ("GET", "/orgs/films/rooms/sketches/files"), ("PUT", "/orgs/films/rooms/sketches/files/x.txt"),
        ("GET", "/orgs/musings/files"), ("GET", "/orgs/musings/files/preview/reel.txt"),
        ("PUT", "/orgs/films/files/x.txt"), ("POST", "/orgs/films/rooms"), ("GET", "/orgs/nowhere/rooms"),
        ("GET", "/rooms/sketches/messages?org=films"), ("GET", "/rooms/sketches/messages?org=musings"),
        ("GET", "/rooms/main/messages?org=musings"), ("GET", "/rooms?org=films"), ("GET", "/rooms/feed?org=films"),
        ("PUT", "/rooms/sketches/files/x.txt?org=films"),
        ("GET", "/rooms/feed?rooms=films/sketches"), ("GET", "/rooms/feed?rooms=musings/sketches"),
        ("GET", "/rooms/feed?rooms=main"), ("GET", "/orgs/reza/rooms/main/messages"),
    ]  # fmt: skip
    for method, path in outside:
        answer = test_client.request(method, API + path, json=body, headers=reza)
        assert answer.status_code == 404, (method, path, answer.status_code, answer.text)
    for path in ("/rooms?org=films", "/rooms?org=musings"):
        answer = test_client.post(API + path, json={"name": "elsewhere"}, headers=reza)
        assert answer.status_code == 404, (path, answer.status_code, answer.text)
    for method, path in (("POST", "/orgs"), ("POST", "/orgs/reza/rooms/sketches/move")):
        answer = test_client.request(method, API + path, json=body, headers=reza)
        assert answer.status_code == 403, (method, path, answer.status_code)

    feed = test_client.get(f"{API}/rooms/feed?after=0", headers=reza).json()["messages"]
    assert {(line["org"], line["room"]) for line in feed} == {("reza", "sketches")}
    assert [org["name"] for org in test_client.get(f"{API}/orgs", headers=reza).json()] == ["reza"]
    assert lines_read(test_client, auth_headers, "/orgs/films/rooms/sketches") == ["films only"]
    assert lines_read(test_client, auth_headers, "/orgs/musings/rooms/sketches") == ["house only"]


def test_a_confined_grant_that_is_not_the_owner_makes_no_rooms(
    test_client: TestClient, auth_headers, paired
) -> None:
    """An agent held to someone's organisation reads and posts there, and the making of rooms stays the owner's."""
    held = user_pair(test_client, auth_headers, "reza", ALL)
    store = test_client.app.dependency_overrides.get(pairing_store_get, pairing_store_get)()
    grant = next(each for each in store.grants_list() if each.home == "reza")
    grant.agent = "sol"
    assert line_post(test_client, held, "/rooms/reza", "from her agent") == 201
    made = test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=held)
    assert made.status_code == 403 and "may not make rooms" in made.json()["detail"]
    assert test_client.get(f"{API}/orgs", headers=held).json()[0]["mine"] is False


def test_other_grants_make_rooms_in_the_servers_organisation_as_before_and_in_no_one_elses(
    test_client: TestClient, auth_headers, paired
) -> None:
    """An unconfined grant with the scope still makes a room by POST /rooms; a user's organisation is closed to it."""
    user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    manager = user_pair(test_client, auth_headers, "rudolph", ALL, home=False)
    reader = user_pair(test_client, auth_headers, "dot", ["messages:read", "messages:post"], home=False)
    made = test_client.post(f"{API}/rooms", json={"name": "sketches"}, headers=manager)
    assert made.status_code == 201 and made.json()["org"] == "musings"
    assert test_client.post(f"{API}/rooms", json={"name": "x"}, headers=reader).status_code == 403
    refused = test_client.post(f"{API}/orgs/reza/rooms", json={"name": "studio"}, headers=manager)
    assert refused.status_code == 403 and "Only the owner" in refused.json()["detail"]
    assert test_client.post(f"{API}/orgs/reza/rooms", json={"name": "studio"}, headers=auth_headers).status_code == 201
    # What it could see before, it still sees: every room, the user's among them.
    assert [room["name"] for room in test_client.get(f"{API}/rooms", headers=reader).json()] == [
        "main", "sketches", "reza", "studio",
    ]  # fmt: skip
    assert line_post(test_client, reader, "/rooms/studio", "hello") == 201


def test_an_organisation_holds_only_so_many_rooms(
    test_client: TestClient, auth_headers, paired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap is on an organisation other than the server's own, whoever is asking."""
    monkeypatch.setattr(settings_get(), "orgRoomsMax", 2)
    reza = user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    assert test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza).status_code == 201
    full = test_client.post(f"{API}/rooms", json={"name": "third"}, headers=reza)
    assert full.status_code == 409 and "as many as it may" in full.json()["detail"]
    assert test_client.post(f"{API}/orgs/reza/rooms", json={"name": "third"}, headers=auth_headers).status_code == 409
    assert test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza).status_code == 200
    for name in ("a", "b", "c"):
        assert test_client.post(f"{API}/rooms", json={"name": name}, headers=auth_headers).status_code == 201


def test_names_an_organisation_or_a_room_cannot_have(test_client: TestClient, auth_headers, paired) -> None:
    """The reserved names are refused, and so is a second room that the name alone would also mean."""
    for name in ("files", "main", "feed", "a.b", "Films", "../up"):
        refused = test_client.post(f"{API}/orgs", json={"name": name}, headers=auth_headers)
        assert refused.status_code == 422, (name, refused.status_code)
    assert test_client.post(f"{API}/orgs", json={"name": "musings"}, headers=auth_headers).status_code == 200
    assert test_client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers).status_code == 201
    assert test_client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers).status_code == 200
    for name in ("main", "files"):
        refused = test_client.post(f"{API}/orgs/films/rooms", json={"name": name}, headers=auth_headers)
        assert refused.status_code == 422, name

    user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    twin = test_client.post(f"{API}/orgs/musings/rooms", json={"name": "reza"}, headers=auth_headers)
    assert twin.status_code == 409 and "already means" in twin.json()["detail"]
    # Asked for by name alone, the user's own room is found and none is made, as before organisations.
    found = test_client.post(f"{API}/rooms", json={"name": "reza"}, headers=auth_headers)
    assert found.status_code == 200 and found.json()["org"] == "reza"


def test_a_name_alone_that_two_organisations_have_is_not_guessed_at(
    test_client: TestClient, auth_headers
) -> None:
    """The server's own room wins the bare name; with none there, two others make it a conflict that says so."""
    for org in ("films", "lab"):
        test_client.post(f"{API}/orgs", json={"name": org}, headers=auth_headers)
        test_client.post(f"{API}/orgs/{org}/rooms", json={"name": "sketches"}, headers=auth_headers)
        assert line_post(test_client, auth_headers, f"/orgs/{org}/rooms/sketches", org) == 201
    unsure = test_client.get(f"{API}/rooms/sketches/messages", headers=auth_headers)
    assert unsure.status_code == 409 and "films, lab" in unsure.json()["detail"]
    assert test_client.get(f"{API}/rooms/feed?rooms=sketches", headers=auth_headers).status_code == 409
    asked = test_client.get(f"{API}/rooms/sketches/messages?org=lab", headers=auth_headers)
    assert [line["content"] for line in asked.json()] == ["[spark] lab"]
    feed = test_client.get(f"{API}/rooms/feed?rooms=films/sketches,lab/sketches", headers=auth_headers).json()
    assert [line["org"] for line in feed["messages"]] == ["films", "lab"]
    assert [line["org"] for line in test_client.get(f"{API}/orgs/lab/rooms/feed", headers=auth_headers).json()["messages"]] == ["lab"]

    test_client.post(f"{API}/orgs/musings/rooms", json={"name": "sketches"}, headers=auth_headers)
    assert lines_read(test_client, auth_headers, "/rooms/sketches") == []


def test_an_organisations_files_answer_by_both_spellings(test_client: TestClient, auth_headers, paired) -> None:
    """/orgs/NAME/files is the address in full of what /files and /files/users/NAME already reach."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza)
    assert test_client.put(f"{API}/orgs/musings/files/preview/a.txt", content=b"house", headers=auth_headers).status_code == 201
    assert test_client.get(f"{API}/files/preview/a.txt", headers=auth_headers).content == b"house"
    assert test_client.put(f"{API}/orgs/reza/files/notes/b.txt", content=b"hers", headers=reza).status_code == 201
    assert test_client.get(f"{API}/files/users/reza/notes/b.txt", headers=auth_headers).content == b"hers"
    assert test_client.get(f"{API}/files/notes/b.txt", headers=reza).content == b"hers"

    through = test_client.put(f"{API}/orgs/reza/rooms/studio/files/c.txt", content=b"by room", headers=reza)
    assert through.status_code == 201, through.text
    assert test_client.get(f"{API}/rooms/studio/files/c.txt", headers=reza).content == b"by room"
    assert test_client.get(f"{API}/orgs/reza/files/c.txt", headers=auth_headers).content == b"by room"
    listed = test_client.get(f"{API}/orgs/reza/files", headers=reza).json()
    assert sorted(entry["name"] for entry in listed["entries"]) == ["c.txt", "notes"]
    assert test_client.get(f"{API}/orgs/nowhere/files", headers=auth_headers).status_code == 404


def test_a_room_moves_to_another_organisation_with_all_that_was_said_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """On disk the folder is renamed; the room keeps its lines, its topic, its copies and its timer, and its old word."""
    monkeypatch.setattr(room_timers, "ROOM_TIMERS", room_timers.RoomTimers())
    with served(tmp_path, monkeypatch) as client:
        client.post(f"{API}/rooms", json={"name": "dharma"}, headers=auth_headers)
        assert line_post(client, auth_headers, "/rooms/dharma", "cut nine") == 201
        client.put(f"{API}/rooms/dharma/topic", json={"text": "the reel"}, headers=auth_headers)
        client.post(f"{API}/rooms/dharma/save", json={"name": "v9"}, headers=auth_headers)
        client.put(f"{API}/rooms/dharma/timer", json={"seconds": 600, "text": "anyone?"}, headers=auth_headers)
        client.put(f"{API}/rooms/dharma/files/preview/v9.txt", content=b"film", headers=auth_headers)
        before = lines_read(client, auth_headers, "/rooms/dharma")

        missing = client.post(f"{API}/orgs/musings/rooms/dharma/move", json={"to": "films"}, headers=auth_headers)
        assert missing.status_code == 404 and "films" in missing.json()["detail"]
        client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers)
        moved = client.post(f"{API}/orgs/musings/rooms/dharma/move", json={"to": "films"}, headers=auth_headers)
        assert moved.status_code == 200, moved.text
        assert (moved.json()["org"], moved.json()["topic"], moved.json()["files_home"]) == ("films", "the reel", "users/films")
        assert not (tmp_path / "orgs" / "musings" / "dharma").exists()
        assert (tmp_path / "orgs" / "films" / "dharma" / "current.jsonl").is_file()

        assert lines_read(client, auth_headers, "/orgs/films/rooms/dharma") == before
        # The name alone still finds it, since no other room has the name: an old client loses nothing.
        assert lines_read(client, auth_headers, "/rooms/dharma") == before
        assert client.get(f"{API}/orgs/musings/rooms/dharma/messages", headers=auth_headers).status_code == 404
        assert [copy["name"] for copy in client.get(f"{API}/rooms/dharma/saved", headers=auth_headers).json()] == ["v9"]
        assert client.get(f"{API}/orgs/films/rooms/dharma/timer", headers=auth_headers).json()["active"] is True
        assert line_post(client, auth_headers, "/rooms/dharma", "cut ten") == 201
        assert client.get(f"{API}/rooms/feed?after=0", headers=auth_headers).json()["messages"][-1]["org"] == "films"
        # What was saved before the move stays where it was; what is saved after goes to the new organisation.
        assert client.get(f"{API}/files/preview/v9.txt", headers=auth_headers).content == b"film"
        client.put(f"{API}/rooms/dharma/files/v10.txt", content=b"next", headers=auth_headers)
        assert (tmp_path / "orgs" / "films" / "files" / "v10.txt").read_bytes() == b"next"

        for body, status in (({"to": "films"}, 200), ({"to": "nowhere"}, 404)):
            again = client.post(f"{API}/orgs/films/rooms/dharma/move", json=body, headers=auth_headers)
            assert again.status_code == status, (body, again.status_code)
        assert client.post(f"{API}/orgs/musings/rooms/main/move", json={"to": "films"}, headers=auth_headers).status_code == 422
        client.post(f"{API}/orgs/musings/rooms", json={"name": "dharma"}, headers=auth_headers)
        taken = client.post(f"{API}/orgs/films/rooms/dharma/move", json={"to": "musings"}, headers=auth_headers)
        assert taken.status_code == 409

    # The log never says which organisation a room is in: the folder does, so a move rewrites nothing.
    log = (tmp_path / "orgs" / "films" / "dharma" / "current.jsonl").read_text().splitlines()
    assert all("org" not in json.loads(line).get("message", {}) for line in log)
    with served(tmp_path, monkeypatch) as client:
        assert lines_read(client, auth_headers, "/orgs/films/rooms/dharma") == [*before, "cut ten"]
        listed = client.get(f"{API}/rooms", headers=auth_headers).json()
        assert [(room["org"], room["name"]) for room in listed] == [
            ("musings", "main"), ("musings", "dharma"), ("films", "dharma"),
        ]  # fmt: skip


def test_becoming_a_user_takes_an_earlier_room_of_that_name_into_the_users_organisation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """A room made before its user was is moved when the user is made, with what was said in it."""
    with served(tmp_path, monkeypatch) as client:
        client.post(f"{API}/rooms", json={"name": "ana"}, headers=auth_headers)
        assert line_post(client, auth_headers, "/rooms/ana", "before she came") == 201
        assert (tmp_path / "orgs" / "musings" / "ana").is_dir()
        ana = user_pair(client, auth_headers, "ana", USER_SCOPES)
        assert (tmp_path / "orgs" / "ana" / "ana" / "current.jsonl").is_file()
        assert not (tmp_path / "orgs" / "musings" / "ana").exists()
        assert lines_read(client, ana, "/rooms/ana") == ["before she came"]
        assert [(room["org"], room["name"]) for room in client.get(f"{API}/rooms", headers=ana).json()] == [("ana", "ana")]
        again = user_pair(client, auth_headers, "ana", USER_SCOPES)
        assert lines_read(client, again, "/rooms/ana") == ["before she came"]


def test_a_client_that_knows_nothing_of_organisations_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """Only the routes and fields there were before 0.41.0, against rooms in three organisations and across a restart."""
    monkeypatch.setattr(room_timers, "ROOM_TIMERS", room_timers.RoomTimers())
    with served(tmp_path, monkeypatch) as client:
        old = user_pair(client, auth_headers, "muse", ["messages:read", "messages:post", "rooms:manage"], home=False)
        user_pair(client, auth_headers, "reza", USER_SCOPES)
        assert client.post(f"{API}/rooms", json={"name": "dharma"}, headers=old).status_code == 201
        client.post(f"{API}/orgs", json={"name": "films"}, headers=auth_headers)
        client.post(f"{API}/orgs/musings/rooms/dharma/move", json={"to": "films"}, headers=auth_headers)

        names = [room["name"] for room in client.get(f"{API}/rooms", headers=old).json()]
        assert names == ["main", "dharma", "reza"]
        for name in names:
            said = client.post(f"{API}/rooms/{name}/messages", json={"content": f"[spark] in {name}"}, headers=old)
            assert said.status_code == 201 and said.json()["room"] == name and said.json()["author"] == "muse"
        assert client.post(f"{API}/messages", json={"content": "[spark] old path"}, headers=old).status_code == 201
        feed = client.get(f"{API}/rooms/feed?after=0&rooms=main,dharma,reza", headers=old).json()
        assert [line["room"] for line in feed["messages"]] == ["main", "dharma", "reza", "main"]
        cursor = feed["cursor"]
        assert client.put(f"{API}/rooms/dharma/topic", json={"text": "reel"}, headers=old).status_code == 200
        timer = client.get(f"{API}/rooms/dharma/timer", headers=old).json()
        assert (timer["room"], timer["active"]) == ("dharma", False)
        assert client.post(f"{API}/rooms", json={"name": "dharma"}, headers=old).status_code == 200

    with served(tmp_path, monkeypatch) as client:
        again = {"Authorization": old["Authorization"]}
        assert [room["name"] for room in client.get(f"{API}/rooms", headers=again).json()] == ["main", "dharma", "reza"]
        waiting = client.get(f"{API}/rooms/feed?after={cursor}", headers=again).json()
        assert [line["author"] for line in waiting["messages"]] == ["topic"]
        assert lines_read(client, again, "/rooms/reza") == ["in reza"]


def device_begin(client: TestClient, name: str, scopes: list[str]) -> dict[str, str]:
    """Start a device pairing as an agent would, and return its two codes."""
    begun = client.post(f"{API}/oauth/device_authorization", data={"client_id": name, "scope": " ".join(scopes)})
    assert begun.status_code == 200, begun.text
    return begun.json()


def device_collect(client: TestClient, begun: dict[str, str]) -> dict[str, str]:
    """Collect the tokens of an approved pairing, as a bearer header."""
    tokens = client.post(
        f"{API}/oauth/token",
        data={"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": begun["device_code"]},
    )
    assert tokens.status_code == 200, tokens.text
    return {"Authorization": f"Bearer {tokens.json()['access_token']}"}


def agent_admit(
    client: TestClient, owner: dict[str, str], org: str, name: str, **more: object
) -> dict[str, str]:
    """Pair an agent and have an owner admit it; return the agent's bearer header."""
    begun = device_begin(client, name, ALL)
    body = {"user_code": begun["user_code"], "agent": name} | more
    admitted = client.post(f"{API}/orgs/{org}/admit", json=body, headers=owner)
    assert admitted.status_code == 201, admitted.text
    return device_collect(client, begun)


def test_an_owner_admits_an_agent_which_is_held_to_the_organisation_and_given_little(
    test_client: TestClient, auth_headers, paired
) -> None:
    """The agent asked for everything; it gets reading and posting, in her rooms, and none of her powers."""
    test_client.post(f"{API}/rooms", json={"name": "sketches"}, headers=auth_headers)
    reza = user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    test_client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza)
    sol = agent_admit(test_client, reza, "reza", "sol")

    listed = test_client.get(f"{API}/orgs/reza/agents", headers=reza).json()
    assert [(each["agent"], each["scopes"], each["rooms"], each["admitted_by"]) for each in listed] == [
        ("sol", ["messages:post", "messages:read"], None, "reza")
    ]
    assert [(room["org"], room["name"]) for room in test_client.get(f"{API}/rooms", headers=sol).json()] == [
        ("reza", "reza"), ("reza", "studio"),
    ]  # fmt: skip
    assert line_post(test_client, sol, "/rooms/studio", "sol here") == 201
    said = test_client.get(f"{API}/rooms/studio/messages", headers=reza).json()
    assert [(line["author"], line["org"]) for line in said] == [("sol", "reza")]

    body = {"content": "x", "text": "x", "name": "x", "seconds": 60}
    admit = {"user_code": "0A1B2C3D4E", "agent": "x"}
    for method, path, status in (
        ("GET", "/rooms/main/messages", 404), ("GET", "/rooms/sketches/messages", 404),
        ("GET", "/orgs/musings/rooms", 404), ("GET", "/messages", 404),
        ("POST", "/rooms", 403), ("POST", "/orgs/reza/rooms", 403), ("PUT", "/rooms/studio/topic", 403),
        ("POST", "/orgs/reza/admit", 403), ("GET", "/orgs/reza/agents", 403),
        ("DELETE", f"/orgs/reza/agents/{listed[0]['grant_id']}", 403),
        ("GET", "/files", 403), ("PUT", "/files/x.txt", 403), ("POST", "/orgs", 403),
        ("POST", "/orgs/reza/rooms/studio/move", 403),
    ):  # fmt: skip
        sent = admit if path.endswith("/admit") else {"name": "x"} if path.endswith(("/rooms", "/orgs")) else body
        answer = test_client.request(method, API + path, json=sent, headers=sol)
        assert answer.status_code == status, (method, path, answer.status_code, answer.text)
    assert test_client.get(f"{API}/orgs", headers=sol).json()[0]["mine"] is False

    dismissed = test_client.delete(f"{API}/orgs/reza/agents/{listed[0]['grant_id']}", headers=reza)
    assert dismissed.status_code == 200 and dismissed.json()["agent"] == "sol"
    assert test_client.get(f"{API}/rooms", headers=sol).status_code == 401
    assert test_client.get(f"{API}/orgs/reza/agents", headers=reza).json() == []
    assert test_client.get(f"{API}/rooms", headers=reza).status_code == 200, "her own grant is not an agent's"


def test_an_agent_held_to_named_rooms_sees_no_other_room_of_the_organisation(
    test_client: TestClient, auth_headers, paired
) -> None:
    """Rooms listed, the feed, and every spelling of a room: the ones named, and nothing else of hers."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    for name in ("studio", "private"):
        test_client.post(f"{API}/rooms", json={"name": name}, headers=reza)
        assert line_post(test_client, reza, f"/rooms/{name}", f"in {name}") == 201
    begun = device_begin(test_client, "sol", ALL)
    body = {"user_code": begun["user_code"], "agent": "sol", "rooms": ["studio", "nowhere"], "files": True}
    assert test_client.post(f"{API}/orgs/reza/admit", json=body, headers=reza).status_code == 404
    sol = agent_admit(test_client, reza, "reza", "sol", rooms=["studio"], files=True)

    assert [room["name"] for room in test_client.get(f"{API}/rooms", headers=sol).json()] == ["studio"]
    feed = test_client.get(f"{API}/rooms/feed?after=0", headers=sol).json()["messages"]
    assert [line["room"] for line in feed] == ["studio"]
    for path in (
        "/rooms/private/messages", "/orgs/reza/rooms/private/messages", "/rooms/reza/messages",
        "/rooms/feed?rooms=private", "/rooms/feed?rooms=reza/private", "/rooms/private/files",
        "/rooms/private/topic", "/rooms/private/timer",
    ):  # fmt: skip
        assert test_client.get(API + path, headers=sol).status_code == 404, path
    assert line_post(test_client, sol, "/rooms/private", "x") == 404
    assert line_post(test_client, sol, "/orgs/reza/rooms/studio", "allowed") == 201
    # Files are the organisation's and not a room's: with leave for files it has all of hers, and only hers.
    assert test_client.put(f"{API}/rooms/studio/files/a.txt", content=b"made", headers=sol).status_code == 201
    assert test_client.get(f"{API}/files/a.txt", headers=sol).content == b"made"
    assert test_client.get(f"{API}/orgs/musings/files", headers=sol).status_code == 404
    listed = test_client.get(f"{API}/orgs/reza/agents", headers=reza).json()
    assert listed[0]["rooms"] == ["studio"]
    assert listed[0]["scopes"] == ["files:read", "files:write", "messages:post", "messages:read"]


def test_an_owner_changes_the_rooms_of_an_agent_without_a_new_code(
    test_client: TestClient, auth_headers, paired
) -> None:
    """Held to one room, then let into all, then held again: the same token throughout."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    for name in ("studio", "council"):
        test_client.post(f"{API}/rooms", json={"name": name}, headers=reza)
    sol = agent_admit(test_client, reza, "reza", "sol", rooms=["reza"])
    again = agent_admit(test_client, reza, "reza", "sol", rooms=["reza"])
    thor = agent_admit(test_client, reza, "reza", "thor", rooms=["studio"])

    def rooms_seen(headers: dict[str, str]) -> list[str]:
        return sorted(room["name"] for room in test_client.get(f"{API}/rooms", headers=headers).json())

    assert rooms_seen(sol) == ["reza"]
    placed = test_client.put(f"{API}/orgs/reza/agents/sol/rooms", json={}, headers=reza)
    assert placed.status_code == 200, placed.text
    assert [(each["agent"], each["rooms"]) for each in placed.json()] == [("sol", None), ("sol", None)], (
        "an agent admitted twice holds two grants, and both are changed"
    )
    assert rooms_seen(sol) == rooms_seen(again) == ["council", "reza", "studio"]
    assert rooms_seen(thor) == ["studio"], "another agent is left as it was"
    test_client.post(f"{API}/rooms", json={"name": "later"}, headers=reza)
    assert "later" in rooms_seen(sol), "every room means those made afterwards too"

    held = test_client.put(f"{API}/orgs/reza/agents/sol/rooms", json={"rooms": ["council"]}, headers=reza)
    assert held.status_code == 200 and {tuple(each["rooms"]) for each in held.json()} == {("council",)}
    assert rooms_seen(sol) == ["council"]
    assert test_client.get(f"{API}/rooms/studio/messages", headers=sol).status_code == 404
    listed = test_client.get(f"{API}/orgs/reza/agents", headers=reza).json()
    assert [(each["agent"], each["rooms"]) for each in listed] == [
        ("sol", ["council"]), ("sol", ["council"]), ("thor", ["studio"]),
    ]  # fmt: skip

    for body, who, status in (
        ({"rooms": ["nowhere"]}, reza, 404),
        ({"rooms": []}, reza, 422),
        ({"rooms": ["council"], "files": True}, reza, 422),
        ({}, sol, 403),
        ({}, thor, 403),
    ):
        answer = test_client.put(f"{API}/orgs/reza/agents/sol/rooms", json=body, headers=who)
        assert answer.status_code == status, (body, answer.status_code, answer.text)
    assert test_client.put(f"{API}/orgs/reza/agents/nobody/rooms", json={}, headers=reza).status_code == 404
    assert test_client.put(f"{API}/orgs/reza/agents/reza/rooms", json={"rooms": ["council"]}, headers=reza).status_code == 404, (
        "the owner's own grant is not an agent's and cannot be held to rooms here"
    )
    assert test_client.put(f"{API}/orgs/musings/agents/sol/rooms", json={}, headers=auth_headers).status_code == 403
    assert test_client.put(f"{API}/orgs/reza/agents/thor/rooms", json={}, headers=auth_headers).status_code == 200, (
        "the service token may, as it may admit"
    )
    assert rooms_seen(thor) == ["council", "later", "reza", "studio"]


def test_the_rooms_an_agent_was_placed_in_outlast_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """The change is written down with the grant, so the server remembers it."""
    with served(tmp_path, monkeypatch) as client:
        reza = user_pair(client, auth_headers, "reza", ALL)
        client.post(f"{API}/rooms", json={"name": "studio"}, headers=reza)
        sol = agent_admit(client, reza, "reza", "sol", rooms=["reza"])
        assert client.put(f"{API}/orgs/reza/agents/sol/rooms", json={}, headers=reza).status_code == 200
    with served(tmp_path, monkeypatch) as client:
        assert sorted(room["name"] for room in client.get(f"{API}/rooms", headers=sol).json()) == ["reza", "studio"]


def test_who_may_admit_and_whom(test_client: TestClient, auth_headers, paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the owner, an administrator or the service token; never under a name in use, and only so many."""
    monkeypatch.setattr(settings_get(), "orgAgentsMax", 2)
    # This test starts many pairings from one address; the limits on that are not what it is about.
    for limit in ("MAX_PENDING_PER_ADDRESS", "MAX_STARTS_PER_ADDRESS_MINUTE", "MAX_STARTS_PER_MINUTE"):
        monkeypatch.setattr(pairing_store, limit, 64)
    reza = user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    ana = user_pair(test_client, auth_headers, "ana", USER_SCOPES)
    manager = user_pair(test_client, auth_headers, "rudolph", ALL, home=False)
    user_pair(test_client, auth_headers, "dot", ["messages:read"], home=False)

    begun = device_begin(test_client, "sol", ALL)
    body = {"user_code": begun["user_code"], "agent": "sol"}
    assert test_client.post(f"{API}/orgs/reza/admit", json=body, headers=ana).status_code == 404
    assert test_client.post(f"{API}/orgs/reza/admit", json=body, headers=manager).status_code == 403
    assert test_client.post(f"{API}/orgs/reza/admit", json=body).status_code == 401
    assert test_client.post(f"{API}/orgs/musings/admit", json=body, headers=auth_headers).status_code == 403
    assert test_client.post(f"{API}/orgs/reza/admit", json=body | {"agent": "other"}, headers=reza).status_code == 400
    assert test_client.post(f"{API}/orgs/reza/admit", json=body | {"user_code": "0A1B2C3D4E"}, headers=reza).status_code == 404
    assert test_client.post(f"{API}/orgs/reza/admit", json=body, headers=reza).status_code == 201
    assert test_client.post(f"{API}/orgs/reza/admit", json=body, headers=reza).status_code == 409
    device_collect(test_client, begun)

    # A name someone else on the server speaks under cannot be brought in: not an agent's, a user's or her own.
    for taken in ("dot", "rudolph", "ana", "reza"):
        begun = device_begin(test_client, taken, ALL)
        refused = test_client.post(
            f"{API}/orgs/reza/admit", json={"user_code": begun["user_code"], "agent": taken}, headers=reza
        )
        assert refused.status_code == 400, (taken, refused.status_code, refused.text)
    # The same name in another owner's organisation is also taken: one name, one speaker.
    begun = device_begin(test_client, "sol", ALL)
    again = test_client.post(f"{API}/orgs/ana/admit", json={"user_code": begun["user_code"], "agent": "sol"}, headers=ana)
    assert again.status_code == 400 and "already spoken under" in again.json()["detail"]
    # A second device for her own agent is the same agent; a third agent is one too many.
    agent_admit(test_client, reza, "reza", "sol")
    agent_admit(test_client, auth_headers, "reza", "luna")
    begun = device_begin(test_client, "third", ALL)
    full = test_client.post(f"{API}/orgs/reza/admit", json={"user_code": begun["user_code"], "agent": "third"}, headers=reza)
    assert full.status_code == 400 and "as many as it may" in full.json()["detail"]
    # A user's own page, which asked to be a user, is not an agent to be admitted.
    asked = test_client.post(
        f"{API}/oauth/device_authorization", data={"client_id": "mia", "scope": "messages:read", "home": "true"}
    ).json()
    page = test_client.post(f"{API}/orgs/reza/admit", json={"user_code": asked["user_code"], "agent": "mia"}, headers=reza)
    assert page.status_code == 400


def test_an_administrators_grant_does_the_work_of_organisations_and_no_more(
    test_client: TestClient, auth_headers, paired
) -> None:
    """The scope is added to a grant by the service token; no device can ask for it, and it does not approve pairings."""
    asked = test_client.post(
        f"{API}/oauth/device_authorization", data={"client_id": "rudolph", "scope": "messages:read server:admin"}
    )
    assert asked.status_code == 400 and asked.json()["error"] == "invalid_scope"
    rudolph = user_pair(test_client, auth_headers, "rudolph", ALL, home=False)
    reza = user_pair(test_client, auth_headers, "reza", USER_SCOPES)
    assert test_client.post(f"{API}/orgs", json={"name": "films"}, headers=rudolph).status_code == 403

    grants = {each["agent"]: each["grant_id"] for each in test_client.get(f"{API}/pairing/grants", headers=auth_headers).json()}
    held = test_client.post(f"{API}/pairing/grants/{grants['reza']}/scopes", json={"add": ["server:admin"]}, headers=auth_headers)
    assert held.status_code == 400, "a confined grant cannot administer the server"
    widened = test_client.post(
        f"{API}/pairing/grants/{grants['rudolph']}/scopes", json={"add": ["server:admin"]}, headers=auth_headers
    )
    assert widened.status_code == 200 and "server:admin" in widened.json()["scopes"]

    assert test_client.post(f"{API}/orgs", json={"name": "films"}, headers=rudolph).status_code == 201
    assert test_client.post(f"{API}/rooms", json={"name": "dharma"}, headers=rudolph).status_code == 201
    moved = test_client.post(f"{API}/orgs/musings/rooms/dharma/move", json={"to": "films"}, headers=rudolph)
    assert moved.status_code == 200 and moved.json()["org"] == "films"
    assert test_client.post(f"{API}/orgs/reza/rooms", json={"name": "studio"}, headers=rudolph).status_code == 201
    assert all(org["mine"] for org in test_client.get(f"{API}/orgs", headers=rudolph).json())
    sol = agent_admit(test_client, rudolph, "reza", "sol")
    assert line_post(test_client, sol, "/rooms/studio", "admitted by the administrator") == 201
    assert test_client.get(f"{API}/orgs/reza/agents", headers=rudolph).json()[0]["admitted_by"] == "rudolph"

    # Approval can give it in one step; a user's own page, confined, can never have it.
    begun = device_begin(test_client, "laptop", ["messages:read", "messages:post"])
    approval = {"user_code": begun["user_code"], "agent": "laptop", "scopes": ["messages:read", "messages:post"]}
    both = test_client.post(f"{API}/pairing/approve", json=approval | {"admin": True, "home": True}, headers=auth_headers)
    assert both.status_code == 400
    assert test_client.post(f"{API}/pairing/approve", json=approval | {"admin": True}, headers=auth_headers).status_code == 200
    laptop = device_collect(test_client, begun)
    assert test_client.post(f"{API}/orgs", json={"name": "lab"}, headers=laptop).status_code == 201

    # What gives everything else out stays with the service token.
    begun = device_begin(test_client, "eve", ["messages:read"])
    approve = {"user_code": begun["user_code"], "agent": "eve", "scopes": ["messages:read"]}
    for method, path, body in (
        ("POST", "/pairing/approve", approve), ("GET", "/pairing/grants", None), ("GET", "/pairing/pending", None),
        ("DELETE", f"/pairing/grants/{grants['reza']}", None),
        ("POST", f"/pairing/grants/{grants['reza']}/scopes", {"add": ["rooms:manage"]}),
        ("GET", "/files/pairing-grants.json", None),
    ):  # fmt: skip
        answer = test_client.request(method, API + path, json=body, headers=rudolph)
        assert answer.status_code in (401, 403, 404), (method, path, answer.status_code)
    assert test_client.get(f"{API}/rooms", headers=reza).status_code == 200


def test_agents_survive_a_restart_held_as_they_were_and_an_older_server_can_read_the_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """What 0.42.0 added is kept beside the grants file, which keeps the shape a 0.41 server reads."""
    with served(tmp_path, monkeypatch) as client:
        reza = user_pair(client, auth_headers, "reza", ALL)
        for name in ("studio", "private"):
            client.post(f"{API}/rooms", json={"name": name}, headers=reza)
        sol = agent_admit(client, reza, "reza", "sol", rooms=["studio"])
        dot = user_pair(client, auth_headers, "dot", ["messages:read"], home=False)

    main = json.loads((tmp_path / "pairing-grants.json").read_text())
    known = {"grantId", "agent", "scopes", "accessDigest", "accessExpires", "refreshDigest",
             "refreshExpires", "spentDigest", "clientId", "resource", "home"}  # fmt: skip
    assert all(set(record) <= known for record in main), "nothing a 0.41 server would refuse"
    assert {(record["agent"], record.get("home")) for record in main} == {("reza", "reza"), ("sol", "reza"), ("dot", None)}
    more = json.loads((tmp_path / "pairing-grants-more.json").read_text())
    assert list(more.values()) == [{"rooms": ["studio"], "admittedBy": "reza"}]
    assert (tmp_path / "pairing-grants-more.json").stat().st_mode & 0o777 == 0o600

    with served(tmp_path, monkeypatch) as client:
        assert [room["name"] for room in client.get(f"{API}/rooms", headers=sol).json()] == ["studio"]
        assert client.get(f"{API}/rooms/private/messages", headers=sol).status_code == 404
        assert client.get(f"{API}/rooms/main/messages", headers=dot).status_code == 200

    # If what holds an agent to its rooms cannot be read, the agent is dropped, not let further in.
    (tmp_path / "pairing-grants-more.json").write_text("{ not json")
    with served(tmp_path, monkeypatch) as client:
        assert client.get(f"{API}/rooms", headers=sol).status_code == 401
        assert client.get(f"{API}/rooms", headers=reza).status_code == 200
        assert client.get(f"{API}/rooms/main/messages", headers=dot).status_code == 200
