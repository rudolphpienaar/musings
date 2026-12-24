"""Tests for health, EOT and stream probe routes."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator

from app import __version__
from app.main import app_create
from app.services import termination
from tests.conftest import LiveServer


def test_health_is_public(test_client) -> None:
    """Health needs no token."""
    response = test_client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["service"] == "musings"
    assert response.json()["status"] == "ok"


def test_version_is_public_and_reports_the_revision_the_server_started_from(
    test_client, monkeypatch
) -> None:
    """Version needs no token, and gives the release and the recorded commit."""
    monkeypatch.setattr(test_client.app.state, "revision", "abc1234", raising=False)
    response = test_client.get("/api/v1/version")
    assert response.status_code == 200
    assert response.json() == {"service": "musings", "version": __version__, "revision": "abc1234"}


def test_version_outside_a_git_checkout_has_no_revision(test_client, monkeypatch) -> None:
    """An installed server, with no checkout to ask, reports a null revision."""
    monkeypatch.setattr(test_client.app.state, "revision", None, raising=False)
    assert test_client.get("/api/v1/version").json()["revision"] is None


def test_the_revision_is_read_once_when_the_application_is_created(monkeypatch) -> None:
    """Moving the checkout later does not change what a running server reports."""
    monkeypatch.setattr("app.main.revision_read", lambda: "1111111")
    application = app_create()
    monkeypatch.setattr("app.main.revision_read", lambda: "2222222")
    assert application.state.revision == "1111111"


def test_eot_writes_bare_marker_without_exiting(
    test_client, auth_headers, tmp_path, monkeypatch
) -> None:
    """EOT writes a bare marker and schedules the hook.

    The shutdown hook is replaced with a recorder so the test process
    survives the termination request. The marker carries no job or
    file accounting: its presence is the signal.
    """
    calls: list[None] = []
    monkeypatch.setattr(termination, "shutdown_hook", lambda: calls.append(None))

    test_client.post(
        "/api/v1/save",
        json={"dir": "", "file": "a.txt", "content": "hi"},
        headers=auth_headers,
    )
    response = test_client.post(
        "/api/v1/eot",
        json={"confirm": "EOT", "reason": "test done"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["eotPath"] == "EOT"
    assert calls == [None]

    eotPath = tmp_path / "EOT"
    assert eotPath.exists()
    content = eotPath.read_text()
    assert "test done" in content
    assert "a.txt" not in content


def test_eot_rejects_generic_posts(test_client, auth_headers) -> None:
    """A generic POST must not terminate: the payload model guards."""
    assert test_client.post("/api/v1/eot", json={}, headers=auth_headers).status_code == 422
    assert (
        test_client.post("/api/v1/eot", json={"reason": "x"}, headers=auth_headers).status_code
        == 422
    )
    assert (
        test_client.post("/api/v1/eot", json={"confirm": "yes"}, headers=auth_headers).status_code
        == 422
    )


def test_eot_requires_auth(test_client) -> None:
    """Unauthenticated termination is rejected with 401."""
    response = test_client.post("/api/v1/eot", json={"confirm": "EOT"})
    assert response.status_code == 401


def test_terminate_route_is_gone(test_client, auth_headers) -> None:
    """The old manifest-writing terminate endpoint no longer exists."""
    response = test_client.post("/api/v1/terminate", json={}, headers=auth_headers)
    assert response.status_code == 404


def test_probe_stream_delivers_lines_as_they_are_sent(live_server: LiveServer) -> None:
    """Over a direct connection the lines arrive spaced, not together at the end."""
    arrivals: list[float] = []
    ticks: list[dict] = []
    with live_server.client() as client:
        start = time.monotonic()
        with client.stream(
            "GET", "/probe/stream", params={"count": 4, "interval": 0.2}
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/x-ndjson")
            assert response.headers["cache-control"] == "no-store"
            for line in response.iter_lines():
                if line:
                    arrivals.append(time.monotonic() - start)
                    ticks.append(json.loads(line))
    assert [tick["seq"] for tick in ticks] == [0, 1, 2, 3]
    assert arrivals[0] < 0.15
    gaps = [later - earlier for earlier, later in zip(arrivals, arrivals[1:], strict=False)]
    assert all(0.1 < gap < 0.5 for gap in gaps), gaps
    assert ticks[3]["elapsed"] >= 0.55


def test_probe_stream_pads_each_line_when_asked(live_server: LiveServer) -> None:
    """Padding makes each line carry that many filler bytes."""
    with live_server.client() as client:
        response = client.get("/probe/stream", params={"count": 2, "interval": 0, "pad": 100})
    lines = [json.loads(line) for line in response.text.splitlines()]
    assert [len(line["pad"]) for line in lines] == [100, 100]


def test_probe_stream_limits_its_parameters(test_client, auth_headers) -> None:
    """Out-of-range requests are refused, so the probe cannot be made a long or heavy stream."""
    for params in ({"count": 0}, {"count": 51}, {"interval": 2.5}, {"interval": -1}, {"pad": 8193}):
        response = test_client.get("/api/v1/probe/stream", params=params, headers=auth_headers)
        assert response.status_code == 422, params


def test_probe_routes_need_the_token(test_client) -> None:
    """Both probe routes are protected like everything but health."""
    assert test_client.get("/api/v1/probe/stream").status_code in (401, 403)
    assert test_client.post("/api/v1/probe/upload", content=b"x").status_code in (401, 403)


def test_probe_upload_reports_pieces_as_they_arrive(live_server: LiveServer) -> None:
    """A body sent in spaced pieces is seen by the server as spaced pieces."""

    def pieces_send() -> Iterator[bytes]:
        for index in range(4):
            if index:
                time.sleep(0.2)
            yield b"piece-%d" % index

    with live_server.client() as client:
        response = client.post("/probe/upload", content=pieces_send())
    assert response.status_code == 200
    report = response.json()
    assert report["total"] == 4 * len(b"piece-0")
    elapsed = [chunk["elapsed"] for chunk in report["chunks"]]
    assert len(elapsed) == 4
    assert elapsed[-1] - elapsed[0] >= 0.5
    assert all(later - earlier > 0.1 for earlier, later in zip(elapsed, elapsed[1:], strict=False))


def test_probe_upload_refuses_a_body_over_its_limit(live_server: LiveServer) -> None:
    """The probe is not a way to push bulk data at the server."""
    with live_server.client() as client:
        response = client.post("/probe/upload", content=b"x" * 65537)
    assert response.status_code == 413


def test_probe_upload_of_nothing_is_an_empty_report(live_server: LiveServer) -> None:
    """An empty body is a valid, empty answer."""
    with live_server.client() as client:
        response = client.post("/probe/upload", content=b"")
    assert response.json() == {"total": 0, "chunks": []}
