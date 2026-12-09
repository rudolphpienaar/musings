"""Tests for the ``musings`` command-line client's inbox commands."""

from __future__ import annotations

import json

import httpx
import pytest

from client import cli

MESSAGE: dict[str, str] = {
    "messageId": "abc123",
    "content": "take me",
    "author": "anonymous",
    "createdAt": "2026-12-09T00:00:00Z",
}


@pytest.fixture
def requests_seen(monkeypatch) -> list[httpx.Request]:
    """Route the CLI through a stub server and record what it sends.

    Args:
        monkeypatch: Pytest fixture used to replace the client factory.

    Returns:
        The requests the CLI made, in order, filled in as it runs.
    """
    requestsSeen: list[httpx.Request] = []

    def request_handle(request: httpx.Request) -> httpx.Response:
        """Answer one request the way the service would.

        Args:
            request: The request the CLI sent.

        Returns:
            A canned response for the inbox routes; 404 for an unknown id.
        """
        requestsSeen.append(request)
        path: str = request.url.path
        if request.method == "GET" and path == "/api/v1/messages":
            return httpx.Response(200, json=[MESSAGE])
        if request.method == "DELETE" and path == "/api/v1/messages/abc123":
            return httpx.Response(200, json=MESSAGE)
        if request.method == "DELETE" and path == "/api/v1/messages":
            return httpx.Response(200, json={"cleared": 2})
        return httpx.Response(404, json={"detail": "No message with that id."})

    monkeypatch.setattr(
        cli,
        "client_build",
        lambda: httpx.Client(
            transport=httpx.MockTransport(request_handle), base_url="http://stub/api/v1"
        ),
    )
    return requestsSeen


def test_messages_lists_inbox(requests_seen, capsys) -> None:
    """``musings messages`` GETs the inbox and prints it."""
    cli.cli_run(["messages"])
    assert [(r.method, r.url.path) for r in requests_seen] == [("GET", "/api/v1/messages")]
    assert json.loads(capsys.readouterr().out) == [MESSAGE]


def test_pop_deletes_one_message(requests_seen, capsys) -> None:
    """``musings pop <id>`` DELETEs that message and prints it."""
    cli.cli_run(["pop", "abc123"])
    assert [(r.method, r.url.path) for r in requests_seen] == [
        ("DELETE", "/api/v1/messages/abc123")
    ]
    assert json.loads(capsys.readouterr().out) == MESSAGE


def test_pop_unknown_id_exits_nonzero(requests_seen, capsys) -> None:
    """A 404 from the service is reported and the CLI exits 1."""
    with pytest.raises(SystemExit) as excinfo:
        cli.cli_run(["pop", "missing"])
    assert excinfo.value.code == 1
    assert "404" in capsys.readouterr().err


def test_clear_deletes_inbox(requests_seen, capsys) -> None:
    """``musings clear`` DELETEs the inbox and prints the count."""
    cli.cli_run(["clear"])
    assert [(r.method, r.url.path) for r in requests_seen] == [("DELETE", "/api/v1/messages")]
    assert json.loads(capsys.readouterr().out) == {"cleared": 2}
