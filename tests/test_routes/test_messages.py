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
    """Popping returns the message and takes it off the list."""
    posted = test_client.post(
        "/api/v1/messages", json={"content": "take me"}, headers=auth_headers
    )
    message_id = posted.json()["messageId"]
    test_client.post(
        "/api/v1/messages", json={"content": "leave me"}, headers=auth_headers
    )

    popped = test_client.delete(
        f"/api/v1/messages/{message_id}", headers=auth_headers
    )
    assert popped.status_code == 200
    assert popped.json()["content"] == "take me"

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert [item["content"] for item in listed.json()] == ["leave me"]


def test_message_pop_unknown_id_is_404(test_client, auth_headers) -> None:
    """Popping an id that is not in the box is a 404."""
    popped = test_client.delete(
        "/api/v1/messages/no-such-id", headers=auth_headers
    )
    assert popped.status_code == 404


def test_message_clear_empties_inbox(test_client, auth_headers) -> None:
    """Clearing reports the count and leaves the box empty."""
    for content in ("one", "two", "three"):
        test_client.post(
            "/api/v1/messages", json={"content": content}, headers=auth_headers
        )

    cleared = test_client.delete("/api/v1/messages", headers=auth_headers)
    assert cleared.status_code == 200
    assert cleared.json() == {"cleared": 3}

    listed = test_client.get("/api/v1/messages", headers=auth_headers)
    assert listed.json() == []

    cleared_again = test_client.delete("/api/v1/messages", headers=auth_headers)
    assert cleared_again.json() == {"cleared": 0}
