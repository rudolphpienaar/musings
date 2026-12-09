"""Tests for the message routes."""

from __future__ import annotations


def test_message_post_and_list(test_client, auth_headers) -> None:
    """Posted messages come back in submission order."""
    first = test_client.post(
        "/api/v1/messages",
        json={"content": "first", "author": "rudolph"},
        headers=auth_headers,
    )
    assert first.status_code == 201
    second = test_client.post(
        "/api/v1/messages", json={"content": "second"}, headers=auth_headers
    )
    assert second.status_code == 201

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert [item["content"] for item in listed.json()] == ["first", "second"]


def test_message_pop_removes_and_returns(test_client, auth_headers) -> None:
    """Popping returns the message and takes only that one off the list."""
    posted = test_client.post(
        "/api/v1/messages", json={"content": "take me"}, headers=auth_headers
    )
    messageId: str = posted.json()["messageId"]
    test_client.post("/api/v1/messages", json={"content": "leave me"}, headers=auth_headers)

    popped = test_client.delete(f"/api/v1/messages/{messageId}", headers=auth_headers)
    assert popped.status_code == 200
    assert popped.json()["messageId"] == messageId
    assert popped.json()["content"] == "take me"

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert [item["content"] for item in listed.json()] == ["leave me"]


def test_message_pop_is_taken_once(test_client, auth_headers) -> None:
    """A second pop of the same identifier is a 404: one consumer wins."""
    posted = test_client.post(
        "/api/v1/messages", json={"content": "only once"}, headers=auth_headers
    )
    messageId: str = posted.json()["messageId"]

    first = test_client.delete(f"/api/v1/messages/{messageId}", headers=auth_headers)
    second = test_client.delete(f"/api/v1/messages/{messageId}", headers=auth_headers)
    assert first.status_code == 200
    assert second.status_code == 404


def test_message_pop_unknown_id_is_404(test_client, auth_headers) -> None:
    """Popping an identifier that is not in the inbox is a 404."""
    test_client.post("/api/v1/messages", json={"content": "stay"}, headers=auth_headers)

    popped = test_client.delete("/api/v1/messages/no-such-id", headers=auth_headers)
    assert popped.status_code == 404

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert [item["content"] for item in listed.json()] == ["stay"]


def test_messages_clear_empties_inbox(test_client, auth_headers) -> None:
    """Clearing reports the count, empties the inbox, and is repeatable."""
    for content in ("one", "two", "three"):
        test_client.post("/api/v1/messages", json={"content": content}, headers=auth_headers)

    cleared = test_client.delete("/api/v1/messages", headers=auth_headers)
    assert cleared.status_code == 200
    assert cleared.json() == {"cleared": 3}

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert listed.json() == []

    clearedAgain = test_client.delete("/api/v1/messages", headers=auth_headers)
    assert clearedAgain.json() == {"cleared": 0}


def test_message_deletes_require_auth(test_client, auth_headers) -> None:
    """Unauthenticated pops and clears are 401 and remove nothing."""
    posted = test_client.post(
        "/api/v1/messages", json={"content": "guarded"}, headers=auth_headers
    )
    messageId: str = posted.json()["messageId"]

    assert test_client.delete(f"/api/v1/messages/{messageId}").status_code == 401
    assert test_client.delete("/api/v1/messages").status_code == 401

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert [item["content"] for item in listed.json()] == ["guarded"]
