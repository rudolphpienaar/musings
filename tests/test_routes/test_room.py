"""Tests for the room history routes and for the room surviving a server restart."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.main import app_create
from app.services import message_store as ms
from app.services.message_store import MessageStore, message_store_get

MESSAGES = "/api/v1/messages"
ROOM = "/api/v1/room"


@pytest.fixture
def kept(test_client: TestClient, tmp_path: Path) -> TestClient:
    """A client whose room keeps its log in a temporary directory."""
    store = MessageStore(tmp_path / "room")
    test_client.app.dependency_overrides[message_store_get] = lambda: store
    return test_client


def say(client: TestClient, auth: dict[str, str], content: str) -> str:
    """Post one line and return its id."""
    response = client.post(MESSAGES, json={"content": content, "author": "rudolph"}, headers=auth)
    assert response.status_code == 201
    return response.json()["messageId"]


def room(client: TestClient, auth: dict[str, str]) -> list[str]:
    """Return the room's lines."""
    return [line["content"] for line in client.get(MESSAGES, headers=auth).json()]


def test_save_clear_restore_round_trip(kept: TestClient, auth_headers) -> None:
    """Save a room, clear it, list what is kept, and bring it back."""
    say(kept, auth_headers, "one")
    say(kept, auth_headers, "two")
    saved = kept.post(f"{ROOM}/save", json={"name": "demo"}, headers=auth_headers)
    assert saved.status_code == 201
    assert saved.json()["name"] == "demo" and saved.json()["message_count"] == 2
    assert saved.json()["kind"] == "saved"

    cleared = kept.post(f"{ROOM}/clear", headers=auth_headers).json()
    assert cleared["cleared"] == 2 and cleared["archive"]
    assert room(kept, auth_headers) == []

    listed = kept.get(f"{ROOM}/saved", headers=auth_headers).json()
    assert {(entry["name"], entry["kind"]) for entry in listed} == {
        ("demo", "saved"),
        (cleared["archive"], "archive"),
    }
    restored = kept.post(f"{ROOM}/restore", json={"name": "demo"}, headers=auth_headers).json()
    assert restored == {"restored": 2, "archive": None}
    assert room(kept, auth_headers) == ["one", "two"]


def test_the_old_delete_route_archives_too(kept: TestClient, auth_headers) -> None:
    """DELETE /messages keeps its answer, and what it empties can be restored."""
    say(kept, auth_headers, "one")
    assert kept.delete(MESSAGES, headers=auth_headers).json() == {"cleared": 1}
    archive = kept.get(f"{ROOM}/saved", headers=auth_headers).json()[0]["name"]
    kept.post(f"{ROOM}/restore", json={"name": archive}, headers=auth_headers)
    assert room(kept, auth_headers) == ["one"]


def test_refusals(kept: TestClient, auth_headers) -> None:
    """A taken name, an unknown name and an unsafe name each get their own answer."""
    say(kept, auth_headers, "one")
    assert kept.post(f"{ROOM}/save", json={"name": "demo"}, headers=auth_headers).status_code == 201
    assert kept.post(f"{ROOM}/save", json={"name": "demo"}, headers=auth_headers).status_code == 409
    missing = kept.post(f"{ROOM}/restore", json={"name": "nope"}, headers=auth_headers)
    assert missing.status_code == 404
    for unsafe in ("../../etc/passwd", "a/b", ".env"):
        for action in ("save", "restore"):
            answer = kept.post(f"{ROOM}/{action}", json={"name": unsafe}, headers=auth_headers)
            assert answer.status_code == 422, (action, unsafe)
    assert kept.post(f"{ROOM}/save", json={}, headers=auth_headers).status_code == 422
    assert room(kept, auth_headers) == ["one"]


def test_history_needs_the_service_token(kept: TestClient, auth_headers) -> None:
    """Without the token nothing here answers, and nothing is changed."""
    say(kept, auth_headers, "one")
    for method, path in (
        ("POST", "/save"),
        ("GET", "/saved"),
        ("POST", "/restore"),
        ("POST", "/clear"),
    ):
        bare = kept.request(method, ROOM + path, json={"name": "demo"})
        wrong = kept.request(
            method, ROOM + path, json={"name": "demo"}, headers={"Authorization": "Bearer nope"}
        )
        assert bare.status_code == 401 and wrong.status_code == 401, path
    assert room(kept, auth_headers) == ["one"]


def test_a_paired_agent_can_read_and_post_but_not_rearrange_the_room(
    kept: TestClient, auth_headers, monkeypatch
) -> None:
    """A grant that reads and posts is refused by every history route and by the clear."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    begun = kept.post(
        "/api/v1/oauth/device_authorization",
        data={"client_id": "dot", "scope": "messages:read messages:post"},
    ).json()
    kept.post(
        "/api/v1/pairing/approve",
        json={
            "user_code": begun["user_code"],
            "agent": "dot",
            "scopes": ["messages:read", "messages:post"],
        },
        headers=auth_headers,
    )
    token = kept.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": begun["device_code"],
        },
    ).json()["access_token"]
    agent = {"Authorization": f"Bearer {token}"}
    assert kept.post(MESSAGES, json={"content": "dot here"}, headers=agent).status_code == 201
    assert kept.get(MESSAGES, headers=agent).status_code == 200
    for method, path in (
        ("POST", f"{ROOM}/save"),
        ("GET", f"{ROOM}/saved"),
        ("POST", f"{ROOM}/restore"),
        ("POST", f"{ROOM}/clear"),
    ):
        refused = kept.request(method, path, json={"name": "demo"}, headers=agent)
        assert refused.status_code == 403, path
        assert "rooms:manage" in refused.json()["detail"], path
    assert kept.request("DELETE", MESSAGES, headers=agent).status_code == 401
    assert room(kept, auth_headers) == ["dot here"]


def test_a_server_without_a_log_says_so(test_client: TestClient, auth_headers) -> None:
    """A store in memory still clears, and refuses the rest plainly."""
    assert test_client.post(f"{ROOM}/clear", headers=auth_headers).json() == {
        "cleared": 0,
        "archive": None,
    }
    for method, path in (("POST", "/save"), ("GET", "/saved"), ("POST", "/restore")):
        answer = test_client.request(
            method, ROOM + path, json={"name": "demo"}, headers=auth_headers
        )
        assert answer.status_code == 409, path
        assert "no room history" in answer.json()["detail"]


def test_a_restarted_server_finds_the_room_where_it_was_left(
    tmp_path: Path, monkeypatch, auth_headers
) -> None:
    """Two runs of the real application on one base directory share the room."""
    monkeypatch.setattr(settings_get(), "musingsBaseDir", tmp_path)
    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    with TestClient(app_create()) as first:
        say(first, auth_headers, "said before the restart")
    assert (tmp_path / "orgs" / "musings" / "main" / "current.jsonl").is_file()

    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    with TestClient(app_create()) as second:
        assert room(second, auth_headers) == ["said before the restart"]
        say(second, auth_headers, "said after")
        assert room(second, auth_headers) == ["said before the restart", "said after"]
