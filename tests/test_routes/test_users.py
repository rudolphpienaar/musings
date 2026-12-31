"""Tests for users: a room, a folder, and a grant confined to both."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.services.layout import Layout
from tests.conftest import houseFiles_get, userFiles_get

ALL = ["messages:read", "messages:post", "rooms:manage", "files:read", "files:write"]
API = "/api/v1"


def user_pair(
    client: TestClient, admin: dict[str, str], name: str, scopes: list[str], home: bool = True
) -> dict[str, str]:
    """Pair a device as ``name``, as a user unless ``home`` is false, and return its bearer header."""
    begun = client.post(
        f"{API}/oauth/device_authorization", data={"client_id": name, "scope": " ".join(scopes)}
    ).json()
    body = {"user_code": begun["user_code"], "agent": name, "scopes": scopes} | (
        {"home": True} if home else {}
    )
    approved = client.post(f"{API}/pairing/approve", json=body, headers=admin)
    assert approved.status_code == 200, approved.text
    tokens = client.post(
        f"{API}/oauth/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": begun["device_code"],
        },
    ).json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn pairing on for the test."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)


def test_approving_a_user_makes_a_room_and_a_folder_and_says_so_in_the_listings(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """The approval is what creates the user; the room listing then names the room's folder."""
    assert Layout(tmp_path).users_list() == []
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    assert (userFiles_get(tmp_path, "reza")).is_dir()

    rooms = {
        room["name"]: room["files_home"]
        for room in test_client.get(f"{API}/rooms", headers=auth_headers).json()
    }
    assert rooms == {"main": "", "reza": "users/reza"}, (
        "the owner sees every room, and where its files go"
    )
    grants = test_client.get(f"{API}/pairing/grants", headers=auth_headers).json()
    assert [(grant["agent"], grant["home"]) for grant in grants] == [("reza", "reza")]

    second = user_pair(test_client, auth_headers, "reza", ["messages:read"])
    assert test_client.get(f"{API}/rooms", headers=second).json()[0]["name"] == "reza", (
        "a second device, the same home"
    )
    assert test_client.get(f"{API}/rooms", headers=reza).status_code == 200


def test_a_name_that_cannot_be_a_users_is_refused_and_nothing_is_approved(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """The main room and the feed's path are nobody's home, and a refusal leaves the request pending."""
    for name in ("main", "feed"):
        begun = test_client.post(
            f"{API}/oauth/device_authorization", data={"client_id": name, "scope": "messages:read"}
        ).json()
        body = {"user_code": begun["user_code"], "agent": name, "scopes": ["messages:read"]}
        refused = test_client.post(
            f"{API}/pairing/approve", json=body | {"home": True}, headers=auth_headers
        )
        assert refused.status_code == 400 and name in refused.json()["detail"], name
        assert (
            test_client.post(f"{API}/pairing/approve", json=body, headers=auth_headers).status_code
            == 200
        ), "still pending"
    assert Layout(tmp_path).users_list() == []


def test_a_confined_grant_sees_its_own_room_and_no_other(
    test_client: TestClient, auth_headers, paired
) -> None:
    """Rooms, feed, messages and the old main-room paths: all are the user's one room or nothing."""
    test_client.post(f"{API}/rooms", json={"name": "sketches"}, headers=auth_headers)
    for room, text in (("main", "for all"), ("sketches", "a secret")):
        test_client.post(
            f"{API}/rooms/{room}/messages",
            json={"author": "muse", "content": f"[spark] {text}"},
            headers=auth_headers,
        )
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    test_client.post(
        f"{API}/rooms/reza/messages",
        json={"author": "muse", "content": "[spark] hello reza"},
        headers=auth_headers,
    )

    assert [room["name"] for room in test_client.get(f"{API}/rooms", headers=reza).json()] == [
        "reza"
    ]
    feed = test_client.get(f"{API}/rooms/feed?after=0", headers=reza).json()
    assert [(line["room"], line["content"]) for line in feed["messages"]] == [
        ("reza", "[spark] hello reza")
    ]
    assert test_client.get(f"{API}/rooms/feed?after=0&rooms=reza", headers=reza).status_code == 200
    for asked in ("main", "sketches", "reza,main"):
        assert (
            test_client.get(f"{API}/rooms/feed?rooms={asked}", headers=reza).status_code == 404
        ), asked

    said = test_client.post(
        f"{API}/rooms/reza/messages", json={"content": "[spark] hi", "author": "muse"}, headers=reza
    )
    assert said.status_code == 201 and said.json()["author"] == "reza"
    assert len(test_client.get(f"{API}/rooms/reza/messages", headers=reza).json()) == 2

    outside = [
        ("GET", "/rooms/main/messages"), ("POST", "/rooms/main/messages"), ("GET", "/rooms/sketches/messages"),
        ("POST", "/rooms/sketches/messages"), ("GET", "/rooms/sketches/topic"), ("PUT", "/rooms/main/topic"),
        ("PUT", "/rooms/main/timer"), ("GET", "/rooms/main/timer"), ("POST", "/rooms/sketches/clear"),
        ("POST", "/rooms/main/save"), ("GET", "/rooms/main/saved"), ("GET", "/rooms/sketches/files"),
        ("PUT", "/rooms/main/files/x.txt"), ("GET", "/messages"), ("POST", "/messages"),
        ("POST", "/room/clear"), ("GET", "/room/history"), ("GET", "/rooms/nowhere/messages"),
    ]  # fmt: skip
    for method, path in outside:
        answer = test_client.request(
            method,
            API + path,
            json={"content": "x", "text": "x", "name": "x", "seconds": 60},
            headers=reza,
        )
        assert answer.status_code == 404, (method, path, answer.status_code)
    # Since 0.41.0 a user owns an organisation and may make rooms in it; before, this was refused.
    made = test_client.post(f"{API}/rooms", json={"name": "mine"}, headers=reza)
    assert made.status_code == 201 and made.json()["org"] == "reza"
    assert [
        line["content"]
        for line in test_client.get(f"{API}/rooms/main/messages", headers=auth_headers).json()
    ] == ["[spark] for all"]
    assert [
        line["content"]
        for line in test_client.get(f"{API}/rooms/sketches/messages", headers=auth_headers).json()
    ] == ["[spark] a secret"]


def test_a_confined_grant_manages_its_own_room_when_given_that(
    test_client: TestClient, auth_headers, paired
) -> None:
    """Topic and timer work at home; without the scope they are refused as for anyone."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    assert (
        test_client.put(
            f"{API}/rooms/reza/topic", json={"text": "my sketches"}, headers=reza
        ).json()["topic"]
        == "my sketches"
    )
    assert (
        test_client.put(f"{API}/rooms/reza/timer", json={"seconds": 60}, headers=reza).json()[
            "set_by"
        ]
        == "reza"
    )
    plain = user_pair(test_client, auth_headers, "ana", ["messages:read", "messages:post"])
    assert (
        test_client.put(f"{API}/rooms/ana/topic", json={"text": "x"}, headers=plain).status_code
        == 403
    )
    assert test_client.get(f"{API}/rooms/ana/topic", headers=plain).json() == {
        "room": "ana",
        "topic": "",
    }
    assert test_client.get(f"{API}/rooms/reza/topic", headers=plain).status_code == 404, (
        "one user is not another"
    )


def test_a_confined_grants_files_are_its_own_folder_and_nothing_else(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """Every path it gives lies under users/NAME, by every file route, and no spelling gets out."""
    (houseFiles_get(tmp_path) / "harbor").mkdir(parents=True)
    (houseFiles_get(tmp_path) / "harbor" / "plan.md").write_text("the owner's")
    (tmp_path / "pairing-grants.json").write_text("{}")
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    ana = user_pair(test_client, auth_headers, "ana", ALL)
    (userFiles_get(tmp_path, "ana") / "diary.txt").write_text("ana's")

    assert test_client.get(f"{API}/files", headers=reza).json() == {"path": "", "entries": []}
    put = test_client.put(f"{API}/files/art/one.txt", content=b"mine", headers=reza)
    assert put.status_code == 201 and put.json()["path"] == "art/one.txt"
    assert (userFiles_get(tmp_path, "reza") / "art" / "one.txt").read_bytes() == b"mine"
    saved = test_client.post(
        f"{API}/save",
        json={"dir": "notes", "file": "two.txt", "content": "also mine"},
        headers=reza,
    )
    assert saved.status_code == 201 and saved.json()["path"] == "notes/two.txt"
    assert (userFiles_get(tmp_path, "reza") / "notes" / "two.txt").read_text() == "also mine"
    through = test_client.put(f"{API}/rooms/reza/files/three.txt", content=b"3", headers=reza)
    assert through.status_code == 201 and through.json()["path"] == "three.txt"

    top = test_client.get(f"{API}/files", headers=reza).json()
    assert top["path"] == "" and [(entry["name"], entry["savedBy"]) for entry in top["entries"]] == [
        ("art", None), ("notes", None), ("three.txt", "reza"),
    ]  # fmt: skip
    assert test_client.get(f"{API}/files/art", headers=reza).json()["path"] == "art"
    assert test_client.get(f"{API}/files/art/one.txt", headers=reza).content == b"mine"
    assert test_client.get(f"{API}/rooms/reza/files/art/one.txt", headers=reza).content == b"mine"
    assert test_client.get(f"{API}/rooms/reza/files", headers=reza).json()["path"] == ""

    os.symlink(houseFiles_get(tmp_path) / "harbor", userFiles_get(tmp_path, "reza") / "door")
    for path in (
        "harbor/plan.md", "users/ana/diary.txt", "users", "pairing-grants.json", "../ana/diary.txt",
        "..", "%2e%2e/ana/diary.txt", "art/../../ana/diary.txt", "door/plan.md", "door",
    ):  # fmt: skip
        got = test_client.get(f"{API}/files/{path}", headers=reza)
        assert got.status_code in (400, 404), (path, got.status_code)
        assert b"ana's" not in got.content and b"the owner's" not in got.content, path
    for path in (
        "../ana/diary.txt",
        "%2e%2e/ana/diary.txt",
        "art/../../ana/diary.txt",
        "door/plan.md",
        "door/new.txt",
    ):
        sent = test_client.put(f"{API}/files/{path}", content=b"x", headers=reza)
        assert sent.status_code in (400, 404, 409), (path, sent.status_code)
    inside = test_client.put(f"{API}/files/harbor/plan.md", content=b"hers", headers=reza)
    assert inside.status_code == 201, (
        "a name the owner also uses is, for her, a path in her own folder"
    )
    assert (userFiles_get(tmp_path, "reza") / "harbor" / "plan.md").read_bytes() == b"hers"
    escape = test_client.post(
        f"{API}/save", json={"dir": "../ana", "file": "x.txt", "content": "x"}, headers=reza
    )
    assert escape.status_code == 400
    assert (houseFiles_get(tmp_path) / "harbor" / "plan.md").read_text() == "the owner's"
    assert sorted(each.name for each in (userFiles_get(tmp_path, "ana")).iterdir()) == ["diary.txt"]
    assert sorted(each.name for each in (houseFiles_get(tmp_path) / "harbor").iterdir()) == ["plan.md"]
    assert not (houseFiles_get(tmp_path) / "x.txt").exists() and not (houseFiles_get(tmp_path) / "door").exists()
    assert test_client.get(f"{API}/files", headers=ana).json()["entries"][0]["name"] == "diary.txt"

    reader = user_pair(test_client, auth_headers, "reza", ["messages:read", "files:read"])
    assert test_client.put(f"{API}/files/no.txt", content=b"x", headers=reader).status_code == 403
    assert test_client.post(
        f"{API}/connector/tickets", json={"path": "art/one.txt", "method": "GET"}, headers=reza
    ).status_code in (401, 403, 404)


def test_agents_save_through_a_room_and_the_file_lands_in_that_rooms_folder(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """One rule for an agent that serves every room: a user's room keeps its files apart, any other shares the tree."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    test_client.post(f"{API}/rooms", json={"name": "sketches"}, headers=auth_headers)
    agent = user_pair(test_client, auth_headers, "dot", ALL, home=False)

    named = auth_headers | {"X-Musings-Agent": "muse"}
    sent = test_client.put(
        f"{API}/rooms/reza/files/harbor/sketch.txt", content=b"for reza", headers=named
    )
    assert sent.status_code == 201 and sent.json()["path"] == "harbor/sketch.txt"
    assert (userFiles_get(tmp_path, "reza") / "harbor" / "sketch.txt").read_bytes() == b"for reza"
    assert (
        test_client.put(
            f"{API}/rooms/reza/files/by-dot.txt", content=b"d", headers=agent
        ).status_code
        == 201
    )
    listed = test_client.get(f"{API}/rooms/reza/files", headers=agent).json()
    assert listed["path"] == "" and [entry["name"] for entry in listed["entries"]] == [
        "by-dot.txt",
        "harbor",
    ]
    seen = test_client.get(f"{API}/files/harbor", headers=reza).json()["entries"]
    assert [(entry["name"], entry["savedBy"], entry["savedByVerified"]) for entry in seen] == [
        ("sketch.txt", "muse", False)
    ]
    assert (
        test_client.get(f"{API}/files/users/reza/harbor/sketch.txt", headers=agent).content
        == b"for reza"
    ), "the owner's agents see all"

    for room in ("main", "sketches"):
        shared = test_client.put(
            f"{API}/rooms/{room}/files/shared-{room}.txt", content=b"s", headers=agent
        )
        assert shared.status_code == 201 and shared.json()["path"] == f"shared-{room}.txt"
        assert (houseFiles_get(tmp_path) / f"shared-{room}.txt").is_file()
    assert (
        test_client.put(
            f"{API}/rooms/main/files/pairing-grants.json", content=b"x", headers=agent
        ).status_code
        == 403
    )
    assert (
        test_client.get(f"{API}/rooms/main/files/users/reza/by-dot.txt", headers=agent).content
        == b"d"
    )
    kept = test_client.put(
        f"{API}/rooms/reza/files/by-dot.txt",
        content=b"again",
        headers=agent | {"If-None-Match": "*"},
    )
    assert kept.status_code == 412
    assert test_client.put(
        f"{API}/rooms/reza/files/../../escape.txt", content=b"x", headers=auth_headers
    ).status_code in (400, 404)
    assert (
        test_client.put(
            f"{API}/rooms/nowhere/files/x.txt", content=b"x", headers=auth_headers
        ).status_code
        == 404
    )
    assert test_client.get(f"{API}/rooms/nowhere/files", headers=auth_headers).status_code == 404
    assert test_client.put(f"{API}/rooms/reza/files/x.txt", content=b"x").status_code == 401
    noFiles = user_pair(test_client, auth_headers, "eve", ["messages:read"], home=False)
    assert test_client.get(f"{API}/rooms/reza/files", headers=noFiles).status_code == 403


def test_grants_from_before_users_are_read_and_written_as_they_were(tmp_path) -> None:
    """A grants file with no homes loads, an unconfined grant is saved without the field, and a home is kept."""
    import json

    from app.services.pairing_store import PairingStore

    path = tmp_path / "pairing-grants.json"
    store = PairingStore(path)
    for name, isHome in (("dot", False), ("reza", True)):
        started = store.pairing_start(name, frozenset({"messages:read"}), "a")
        store.pairing_approve(started.userCode, name, frozenset({"messages:read"}), isHome)
        assert store.pairing_redeem(started.deviceCode) is not None
    written = {item["agent"]: item for item in json.loads(path.read_text())}
    assert "home" not in written["dot"] and written["reza"]["home"] == "reza"
    again = {grant.agent: grant.home for grant in PairingStore(path).grants_list()}
    assert again == {"dot": None, "reza": "reza"}


def test_a_device_that_asks_to_be_a_user_can_be_approved_in_no_other_way(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """home=true on the request is a promise the approval must keep; a slip cannot give the whole server."""
    form = {"client_id": "reza", "scope": "messages:read messages:post", "home": "true"}
    begun = test_client.post(f"{API}/oauth/device_authorization", data=form).json()
    body = {"user_code": begun["user_code"], "agent": "reza", "scopes": ["messages:read", "messages:post"]}
    slipped = test_client.post(f"{API}/pairing/approve", json=body, headers=auth_headers)
    assert slipped.status_code == 400 and "--user" in slipped.json()["detail"]
    assert Layout(tmp_path).users_list() == []
    assert test_client.post(f"{API}/pairing/approve", json=body | {"home": True}, headers=auth_headers).status_code == 200
    tokens = test_client.post(
        f"{API}/oauth/token",
        data={"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": begun["device_code"]},
    ).json()
    reza = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert [room["name"] for room in test_client.get(f"{API}/rooms", headers=reza).json()] == ["reza"]
    assert test_client.get(f"{API}/rooms/main/messages", headers=reza).status_code == 404

    for name in ("main", "feed", "a.b"):
        asked = test_client.post(f"{API}/oauth/device_authorization", data=form | {"client_id": name})
        assert asked.status_code == 400 and asked.json()["error"] == "invalid_request", name
    plain = test_client.post(f"{API}/oauth/device_authorization", data=form | {"client_id": "a.b", "home": "false"})
    assert plain.status_code == 200, "an agent that is no user may still have a dot in its name"


def test_anyone_may_ask_whether_a_name_is_a_user_and_learns_nothing_else(
    test_client: TestClient, auth_headers, tmp_path, paired
) -> None:
    """The web client asks before signing in: new user, or one coming back."""
    assert test_client.get(f"{API}/users/reza").json() == {"name": "reza", "exists": False}
    user_pair(test_client, auth_headers, "reza", ["messages:read"])
    known = test_client.get(f"{API}/users/reza")
    assert known.json() == {"name": "reza", "exists": True} and known.headers["cache-control"] == "no-store"
    userFiles_get(tmp_path, "a.b").mkdir(parents=True)
    for name in ("ana", "main", "a.b", "..", "Reza"):
        assert test_client.get(f"{API}/users/{name}").json().get("exists", False) is False, name


def test_the_administrator_sees_what_is_waiting_and_whether_it_asked_to_be_a_user(
    test_client: TestClient, auth_headers, paired
) -> None:
    """GET /pairing/pending is the owner's own view of a request, apart from any line the asker sends."""
    assert test_client.get(f"{API}/pairing/pending").status_code == 401
    assert test_client.get(f"{API}/pairing/pending", headers=auth_headers).json() == []
    user = test_client.post(
        f"{API}/oauth/device_authorization",
        data={"client_id": "reza", "scope": "messages:read files:read", "home": "true"},
    ).json()
    whole = test_client.post(
        f"{API}/oauth/device_authorization", data={"client_id": "eve", "scope": "messages:read"}
    ).json()
    listed = test_client.get(f"{API}/pairing/pending", headers=auth_headers)
    assert listed.headers["cache-control"] == "no-store"
    rows = {row["agent"]: row for row in listed.json()}
    assert rows["reza"]["user_code"] == user["user_code"] and rows["reza"]["wants_home"] is True
    assert rows["reza"]["scopes"] == ["files:read", "messages:read"] and rows["reza"]["kind"] == "device"
    assert rows["eve"]["wants_home"] is False and rows["eve"]["approved"] is False
    assert 0 < rows["eve"]["expires_in"] <= 600 and rows["eve"]["address"]
    assert "device_code" not in listed.text and user["device_code"] not in listed.text

    test_client.post(f"{API}/pairing/deny", json={"user_code": whole["user_code"]}, headers=auth_headers)
    body = {"user_code": user["user_code"], "agent": "reza", "scopes": ["messages:read"], "home": True}
    assert test_client.post(f"{API}/pairing/approve", json=body, headers=auth_headers).status_code == 200
    after = test_client.get(f"{API}/pairing/pending", headers=auth_headers).json()
    assert [(row["agent"], row["approved"]) for row in after] == [("reza", True)], "denied is gone; approved waits to be collected"
    reza = user_pair(test_client, auth_headers, "ana", ["messages:read"])
    assert test_client.get(f"{API}/pairing/pending", headers=reza).status_code in (401, 404), "not for a grant"
