"""Tests for rush routes: auth, validation, fail-fast, long-poll, heartbeat, cancel."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator

import httpx
import pytest

from tests.conftest import LiveServer


def test_rush_requires_auth(test_client) -> None:
    """Unauthenticated submission is rejected with 401."""
    response = test_client.post("/api/v1/rush", json={"command": "ls"})
    assert response.status_code == 401


def test_rush_relays_any_cwd(test_client, auth_headers) -> None:
    """Absolute and parent-relative directories are not judged by the server."""
    for cwd in ("/etc", "../x", ""):
        response = test_client.post(
            "/api/v1/rush", json={"command": "ls", "cwd": cwd}, headers=auth_headers
        )
        # 503 (no executor) rather than 400: the path got as far as the store.
        assert response.status_code == 503


def test_rush_rejects_empty_command(test_client, auth_headers) -> None:
    """An empty command string fails validation."""
    response = test_client.post("/api/v1/rush", json={"command": ""}, headers=auth_headers)
    assert response.status_code == 422


def test_rush_fails_fast_without_executor(test_client, auth_headers) -> None:
    """A submission with no executor attached fails fast, not hangs."""
    response = test_client.post("/api/v1/rush", json={"command": "ls"}, headers=auth_headers)
    assert response.status_code == 503


def test_next_empty_returns_204(test_client, auth_headers) -> None:
    """Long-poll with nothing pending returns 204 when it expires."""
    response = test_client.get("/api/v1/rush/next", headers=auth_headers)
    assert response.status_code == 204


def test_chunk_and_result_unknown_are_404(test_client, auth_headers) -> None:
    """Chunks and results for unknown submissions are rejected."""
    response = test_client.post(
        "/api/v1/rush/nope/chunk",
        json={"stream": "stdout", "data": "hi"},
        headers=auth_headers,
    )
    assert response.status_code == 404
    response = test_client.post(
        "/api/v1/rush/nope/result",
        json={
            "status": True,
            "returncode": 0,
            "stdout": "",
            "stderr": "",
        },
        headers=auth_headers,
    )
    assert response.status_code == 404


def test_executor_status_requires_auth(test_client) -> None:
    """Executor presence is protected like every other route."""
    assert test_client.get("/api/v1/rush/executor").status_code == 401


def test_executor_status_follows_polls(test_client, auth_headers) -> None:
    """Presence flips to attached once an executor long-polls."""
    before = test_client.get("/api/v1/rush/executor", headers=auth_headers).json()
    assert before == {
        "attached": False,
        "lastSeenSecondsAgo": None,
        "executorId": None,
        "name": None,
        "protocol": 1,
        "busy": False,
        "submissionId": None,
        "busySeconds": None,
    }
    test_client.get("/api/v1/rush/next", params={"executorId": "muse-1"}, headers=auth_headers)
    after = test_client.get("/api/v1/rush/executor", headers=auth_headers).json()
    assert after["attached"] is True
    assert after["executorId"] == "muse-1"
    assert after["busy"] is False and after["submissionId"] is None


def test_fail_fast_detail_says_how_long_ago(test_client, auth_headers) -> None:
    """The 503 reason tells the submitter whether an executor was ever here."""
    response = test_client.post("/api/v1/rush", json={"command": "ls"}, headers=auth_headers)
    assert response.status_code == 503
    assert "none seen since the server started" in response.json()["detail"]


def test_heartbeat_and_cancel_require_auth(test_client) -> None:
    """The two new routes are protected like every other."""
    body = {"executorId": "e1", "submissionId": "s1"}
    assert test_client.post("/api/v1/rush/heartbeat", json=body).status_code == 401
    assert test_client.post("/api/v1/rush/s1/cancel").status_code == 401


def test_heartbeat_for_a_gone_submission_is_410(test_client, auth_headers) -> None:
    """410, not 404: a 404 is what a server without the route answers."""
    response = test_client.post(
        "/api/v1/rush/heartbeat",
        json={"executorId": "e1", "submissionId": "nope"},
        headers=auth_headers,
    )
    assert response.status_code == 410
    # Even a heartbeat about nothing is a sign of life.
    status = test_client.get("/api/v1/rush/executor", headers=auth_headers).json()
    assert status["attached"] is True and status["executorId"] == "e1"


def test_heartbeat_validates_its_body_and_wait(test_client, auth_headers) -> None:
    """Both identifiers are required, and a negative wait is refused."""
    assert (
        test_client.post(
            "/api/v1/rush/heartbeat", json={"executorId": "e1"}, headers=auth_headers
        ).status_code
        == 422
    )
    assert (
        test_client.post(
            "/api/v1/rush/heartbeat",
            params={"wait": -1},
            json={"executorId": "e1", "submissionId": "s1"},
            headers=auth_headers,
        ).status_code
        == 422
    )


def test_cancel_unknown_submission_is_404(test_client, auth_headers) -> None:
    """Cancelling what the server does not hold is a 404."""
    assert test_client.post("/api/v1/rush/nope/cancel", headers=auth_headers).status_code == 404


def test_submission_carries_its_id_in_a_header(test_client, auth_headers) -> None:
    """The identifier travels in a header; the stream's lines are unchanged."""
    test_client.get("/api/v1/rush/next", params={"executorId": "e1"}, headers=auth_headers)
    # Nothing claims it, so the stream ends when the claim timeout does.
    response = test_client.post("/api/v1/rush", json={"command": "ls"}, headers=auth_headers)
    assert response.status_code == 200
    assert len(response.headers["X-Rush-Submission-Id"]) == 32
    assert response.json() == {"type": "error", "errors": "No executor claimed in time"}


def test_cancel_before_a_claim_removes_the_submission(live_server) -> None:
    """An unclaimed submission is simply withdrawn, and its stream says so."""
    live_server.attach("e1", protocol=2)
    submitted = live_server.submit("echo never")
    with live_server.client() as client:
        reply = client.post(f"/rush/{submitted.submissionId}/cancel")
        assert reply.status_code == 200 and reply.json() == {"status": "cancelled"}
        submitted.finish(5.0)
        assert submitted.items == [
            {"type": "error", "errors": "Cancelled before an executor claimed it."}
        ]
        # Nothing is left to claim.
        assert client.get("/rush/next", params={"executorId": "e1"}).status_code == 204


def test_heartbeat_parks_until_a_cancel_and_holds_presence(live_server) -> None:
    """A parked heartbeat returns the moment a cancel is requested, and stamps presence."""
    live_server.rushStore.presenceWindowSeconds = 1.0
    live_server.attach("e1", protocol=2)
    submitted = live_server.submit("sleep 60")
    with live_server.client() as client, live_server.client() as other:
        claimed = client.get("/rush/next", params={"executorId": "e1", "protocol": 2}).json()
        assert claimed["submissionId"] == submitted.submissionId
        body = {"executorId": "e1", "submissionId": claimed["submissionId"]}
        # Heartbeats across more than one presence window: still attached, not lost.
        for _ in range(4):
            reply = client.post("/rush/heartbeat", params={"wait": 0.4}, json=body)
            assert reply.status_code == 200 and reply.json() == {"cancel": False}
        assert other.get("/rush/executor").json()["attached"] is True
        assert not submitted.done.is_set()
        # Another executor may not heartbeat a submission it does not hold.
        stranger = {"executorId": "e2", "submissionId": claimed["submissionId"]}
        assert client.post("/rush/heartbeat", json=stranger).status_code == 409
        threading.Timer(0.3, lambda: other.post(f"/rush/{claimed['submissionId']}/cancel")).start()
        started = time.monotonic()
        reply = client.post("/rush/heartbeat", params={"wait": 20}, json=body)
        assert reply.json() == {"cancel": True}
        assert time.monotonic() - started < 3
        client.post(
            f"/rush/{claimed['submissionId']}/result",
            json={
                "status": False,
                "returncode": -15,
                "stdout": "",
                "stderr": "",
                "errors": ["cancelled"],
                "cancelled": True,
            },
        ).raise_for_status()
        submitted.finish(5.0)
        assert submitted.final["cancelled"] is True
        # Answered: the heartbeat and the cancel both say it is over.
        assert client.post("/rush/heartbeat", json=body).status_code == 410
        assert other.post(f"/rush/{claimed['submissionId']}/cancel").status_code == 404


def test_cancel_unanswered_within_grace_ends_the_stream(live_server) -> None:
    """An executor that was told and never answers does not hold the submitter forever."""
    live_server.rushStore.cancelGraceSeconds = 0.5
    live_server.attach("e1", protocol=2)
    submitted = live_server.submit("sleep 60")
    with live_server.client() as client:
        claimed = client.get("/rush/next", params={"executorId": "e1", "protocol": 2}).json()
        reply = client.post(f"/rush/{claimed['submissionId']}/cancel")
        assert reply.json() == {"status": "cancelling"}
        # Asking twice changes nothing.
        assert client.post(f"/rush/{claimed['submissionId']}/cancel").json() == {
            "status": "cancelling"
        }
        submitted.finish(6.0)
        assert submitted.final["type"] == "error"
        assert "did not confirm within 0s" in submitted.final["errors"]
        # The command may still be running, so the executor is still busy.
        assert client.get("/rush/executor").json()["busy"] is True


def test_submitter_leaving_does_not_stop_the_command(live_server) -> None:
    """A dropped submitter changes nothing for the executor: its posts are still taken."""
    live_server.attach("e1", protocol=2)
    timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    with live_server.client() as client:
        leaving = live_server.client(timeout)
        stream = leaving.stream("POST", "/rush", json={"command": "sleep 60", "cwd": ""})
        response = stream.__enter__()
        submissionId = response.headers["X-Rush-Submission-Id"]
        claimed = client.get("/rush/next", params={"executorId": "e1", "protocol": 2}).json()
        assert claimed["submissionId"] == submissionId
        stream.__exit__(None, None, None)
        leaving.close()
        deadline = time.monotonic() + 5.0
        while not live_server.rushStore._records[submissionId].streamClosed:
            assert time.monotonic() < deadline, "the server did not notice the submitter leave"
            time.sleep(0.05)
        body = {"executorId": "e1", "submissionId": submissionId}
        assert client.post("/rush/heartbeat", json=body).json() == {"cancel": False}
        assert (
            client.post(
                f"/rush/{submissionId}/chunk", json={"stream": "stdout", "data": "unread"}
            ).status_code
            == 202
        )
        assert client.get("/rush/executor").json()["busy"] is True
        client.post(
            f"/rush/{submissionId}/result",
            json={"status": True, "returncode": 0, "stdout": "unread", "stderr": ""},
        ).raise_for_status()
        assert client.get("/rush/executor").json()["busy"] is False
        assert submissionId not in live_server.rushStore._records


# --- named targets -------------------------------------------------------------


def test_names_are_validated_everywhere_they_enter(test_client, auth_headers) -> None:
    """A name is short, lowercase and URL-safe, on the claim, the target and the query."""
    for bad in ("Muse", "has space", "-lead", "a" * 64, "x/y"):
        assert (
            test_client.get(
                "/api/v1/rush/next", params={"executorId": "e", "name": bad}, headers=auth_headers
            ).status_code
            == 422
        ), bad
        assert (
            test_client.post(
                "/api/v1/rush", json={"command": "ls", "target": bad}, headers=auth_headers
            ).status_code
            == 422
        ), bad
        assert (
            test_client.get(
                "/api/v1/rush/executor", params={"name": bad}, headers=auth_headers
            ).status_code
            == 422
        ), bad
    for good in ("muse", "duet-2", "a", "x.y_z", "9lives"):
        assert (
            test_client.get(
                "/api/v1/rush/next", params={"executorId": "e", "name": good}, headers=auth_headers
            ).status_code
            == 204
        ), good


def test_executors_list_requires_auth_and_names_who_is_there(test_client, auth_headers) -> None:
    """The list is protected, empty at first, and carries each executor's name."""
    assert test_client.get("/api/v1/rush/executors").status_code == 401
    assert test_client.get("/api/v1/rush/executors", headers=auth_headers).json() == {
        "executors": []
    }
    test_client.get(
        "/api/v1/rush/next", params={"executorId": "m1", "name": "muse"}, headers=auth_headers
    )
    test_client.get("/api/v1/rush/next", params={"executorId": "u1"}, headers=auth_headers)
    listed = test_client.get("/api/v1/rush/executors", headers=auth_headers).json()["executors"]
    assert [(entry["name"], entry["executorId"], entry["attached"]) for entry in listed] == [
        ("muse", "m1", True),
        (None, "u1", True),
    ]
    assert set(listed[0]) == {
        "attached",
        "lastSeenSecondsAgo",
        "executorId",
        "name",
        "protocol",
        "busy",
        "submissionId",
        "busySeconds",
    }
    one = test_client.get(
        "/api/v1/rush/executor", params={"name": "muse"}, headers=auth_headers
    ).json()
    assert one["attached"] is True and one["executorId"] == "m1" and one["name"] == "muse"
    missing = test_client.get(
        "/api/v1/rush/executor", params={"name": "duet"}, headers=auth_headers
    ).json()
    assert missing["attached"] is False and missing["name"] == "duet"


def test_targeted_submission_without_that_executor_is_503_naming_it(
    test_client, auth_headers
) -> None:
    """The refusal says which target is missing and which are there."""
    test_client.get(
        "/api/v1/rush/next", params={"executorId": "m1", "name": "muse"}, headers=auth_headers
    )
    response = test_client.post(
        "/api/v1/rush", json={"command": "ls", "target": "duet"}, headers=auth_headers
    )
    assert response.status_code == 503
    assert response.json()["detail"] == (
        "No executor named 'duet' attached (none seen since the server started). Attached: muse."
    )


def test_each_target_reaches_only_its_own_executor(live_server) -> None:
    """With muse and duet attached, each name's work is claimed by that name alone."""
    ran: dict[str, list[str]] = {"muse": [], "duet": []}

    def executor(name: str):
        def execute(client: httpx.Client, submission: dict) -> None:
            ran[name].append(submission["command"])
            assert submission["target"] == name
            client.post(
                f"/rush/{submission['submissionId']}/result",
                json={"status": True, "returncode": 0, "stdout": name, "stderr": ""},
            ).raise_for_status()

        return live_server.serve(f"{name}-1", execute, name=name, turns=2)

    live_server.attach("muse-1", protocol=2, name="muse")
    live_server.attach("duet-1", protocol=2, name="duet")
    threads = [executor("muse"), executor("duet")]
    results = [
        live_server.submit(command, target=target).finish()
        for command, target in (
            ("for-duet-1", "duet"),
            ("for-muse-1", "muse"),
            ("for-muse-2", "muse"),
            ("for-duet-2", "duet"),
        )
    ]
    for thread in threads:
        thread.join(10.0)
    assert [result.final["stdout"] for result in results] == ["duet", "muse", "muse", "duet"]
    assert ran == {"muse": ["for-muse-1", "for-muse-2"], "duet": ["for-duet-1", "for-duet-2"]}


# --- terminal sessions ---------------------------------------------------------

SESSION_ROUTES = (
    ("POST", "/api/v1/rush/sessions", {}),
    ("POST", "/api/v1/rush/sessions/s1/input", {"data": "aGk="}),
    ("POST", "/api/v1/rush/sessions/s1/resize", {"rows": 24, "cols": 80}),
    ("POST", "/api/v1/rush/sessions/s1/hangup", None),
    ("GET", "/api/v1/rush/sessions/s1/events?executorId=e1", None),
    ("POST", "/api/v1/rush/sessions/s1/output", {"data": "aGk="}),
    ("POST", "/api/v1/rush/sessions/s1/exit", {"returncode": 0}),
)


def test_session_routes_require_auth(test_client) -> None:
    """Every one of the session routes is protected."""
    for method, path, body in SESSION_ROUTES:
        assert test_client.request(method, path, json=body).status_code == 401, path


def test_session_routes_for_an_unknown_session(test_client, auth_headers) -> None:
    """The submitter's routes and the executor's posts say 404; the events poll says 410."""
    expected = {"input": 404, "resize": 404, "hangup": 404, "output": 404, "exit": 404}
    for method, path, body in SESSION_ROUTES[1:]:
        action = path.rsplit("/", 1)[1].split("?")[0]
        status = test_client.request(method, path, json=body, headers=auth_headers).status_code
        assert status == expected.get(action, 410), path


def test_session_open_refusals(test_client, auth_headers) -> None:
    """503 with nobody, 501 with only executors that cannot host a terminal."""
    opened = test_client.post("/api/v1/rush/sessions", json={}, headers=auth_headers)
    assert opened.status_code == 503
    test_client.get("/api/v1/rush/next", params={"executorId": "old"}, headers=auth_headers)
    opened = test_client.post("/api/v1/rush/sessions", json={}, headers=auth_headers)
    assert opened.status_code == 501
    assert opened.json()["detail"] == (
        "Executor old is attached but cannot host a terminal session (protocol 1, needs 3); "
        "upgrade it, or use line mode."
    )
    # The old executor is still offered commands, and was never offered the session.
    assert (
        test_client.get(
            "/api/v1/rush/next", params={"executorId": "old"}, headers=auth_headers
        ).status_code
        == 204
    )


def test_session_payloads_are_validated(test_client, auth_headers) -> None:
    """Sizes, the terminal type, the target and base64 are all checked at the door."""
    test_client.get(
        "/api/v1/rush/next", params={"executorId": "new", "protocol": 3}, headers=auth_headers
    )
    for bad in (
        {"rows": 0},
        {"cols": 5000},
        {"term": "x term"},
        {"term": "../etc"},
        {"target": "Not A Name"},
    ):
        opened = test_client.post("/api/v1/rush/sessions", json=bad, headers=auth_headers)
        assert opened.status_code == 422, bad
    assert (
        test_client.post(
            "/api/v1/rush/sessions/s1/input", json={"data": "not base64!"}, headers=auth_headers
        ).status_code
        == 422
    )
    assert (
        test_client.post(
            "/api/v1/rush/sessions/s1/resize", json={"rows": 24}, headers=auth_headers
        ).status_code
        == 422
    )
    assert (
        test_client.get(
            "/api/v1/rush/sessions/s1/events",
            params={"executorId": "e", "wait": -1},
            headers=auth_headers,
        ).status_code
        == 422
    )


def test_session_wire_protocol_end_to_end(live_server) -> None:
    """The whole exchange, with a scripted executor: open, claim, events, output, exit."""
    live_server.attach("new", protocol=3, name="muse")
    session = live_server.session_open(command="", target="muse", rows=30, cols=100, term="vt100")
    assert session.status == 200 and len(session.sessionId) == 32
    session.send(b"typed early")
    with live_server.client(35.0) as executor:
        claimed = executor.get(
            "/rush/next", params={"executorId": "new", "protocol": 3, "name": "muse"}
        ).json()
        assert claimed == {
            "submissionId": session.sessionId,
            "command": "",
            "cwd": "",
            "target": "muse",
            "kind": "session",
            "rows": 30,
            "cols": 100,
            "term": "vt100",
            "streams": True,
        }
        events = f"/rush/sessions/{session.sessionId}/events"
        first = executor.get(events, params={"executorId": "new", "wait": 5}).json()["events"]
        assert first == [{"type": "input", "data": "dHlwZWQgZWFybHk=", "rows": None, "cols": None}]
        threading.Timer(0.3, session.resize, (40, 120)).start()
        started = time.monotonic()
        second = executor.get(events, params={"executorId": "new", "wait": 20}).json()["events"]
        assert time.monotonic() - started < 3
        assert second == [{"type": "resize", "data": None, "rows": 40, "cols": 120}]
        assert executor.get(events, params={"executorId": "other"}).status_code == 409
        executor.post(
            f"/rush/sessions/{session.sessionId}/output", json={"data": "aGVsbG8="}
        ).raise_for_status()
        session.expect("hello")
        assert session.post("hangup").json() == {"status": "cancelling"}
        third = executor.get(events, params={"executorId": "new", "wait": 5}).json()["events"]
        assert [event["type"] for event in third] == ["hangup"]
        executor.post(
            f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 129, "signal": 1}
        ).raise_for_status()
        assert session.finish() == {"type": "exit", "returncode": 129, "signal": 1, "errors": []}
        assert executor.get(events, params={"executorId": "new"}).status_code == 410
        assert session.post("input", {"data": "eA=="}).status_code == 404


def session_claim(live_server: LiveServer, executorId: str = "streamer"):
    """Open a session and claim it as a protocol-4 executor; returns (session, client)."""
    live_server.attach(executorId, protocol=4)
    session = live_server.session_open()
    executor = live_server.client(35.0)
    claimed = executor.get("/rush/next", params={"executorId": executorId, "protocol": 4}).json()
    assert claimed["submissionId"] == session.sessionId and claimed["streams"] is True
    return session, executor


def test_events_stream_delivers_numbered_events_then_ends(live_server: LiveServer) -> None:
    """Input, resize and hangup arrive as numbered lines, and the stream closes with ``end``."""
    session, executor = session_claim(live_server)
    session.send(b"hi")
    session.resize(50, 132)
    path = f"/rush/sessions/{session.sessionId}/events/stream"
    received: list[dict] = []
    with executor.stream("GET", path, params={"executorId": "streamer"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")
        for raw in response.iter_lines():
            if not raw:
                continue
            item = json.loads(raw)
            received.append(item)
            if item.get("seq") == 2:
                ended = executor.post(
                    f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 0}
                )
                assert ended.status_code == 202
    assert received[0] == {"type": "input", "seq": 1, "data": base64.b64encode(b"hi").decode()}
    assert received[1] == {"type": "resize", "seq": 2, "rows": 50, "cols": 132}
    assert received[-1] == {"type": "end"}
    assert session.finish()["returncode"] == 0
    executor.close()


def test_events_stream_replays_from_a_cursor(live_server: LiveServer) -> None:
    """Reopened with ``after``, the stream sends only the events above that number."""
    session, executor = session_claim(live_server)
    for piece in (b"one", b"two", b"three"):
        session.send(piece)
    path = f"/rush/sessions/{session.sessionId}/events/stream"
    seqs: list[int] = []
    with executor.stream("GET", path, params={"executorId": "streamer", "after": 1}) as response:
        for raw in response.iter_lines():
            item = json.loads(raw)
            if "seq" in item:
                seqs.append(item["seq"])
            if len(seqs) == 2:
                executor.post(f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 0})
    assert seqs == [2, 3]
    executor.close()


def test_events_stream_sends_keepalives_in_silence(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing to deliver the stream still writes, so a quiet session is not taken for dead."""
    monkeypatch.setattr("app.api.v1.routes.rush_sessions.STREAM_KEEPALIVE_SECONDS", 0.1)
    session, executor = session_claim(live_server)
    path = f"/rush/sessions/{session.sessionId}/events/stream"
    kinds: list[str] = []
    with executor.stream("GET", path, params={"executorId": "streamer"}) as response:
        for raw in response.iter_lines():
            kinds.append(json.loads(raw)["type"])
            if kinds.count("keepalive") == 3:
                executor.post(f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 0})
    assert kinds[:3] == ["keepalive"] * 3 and kinds[-1] == "end"
    executor.close()


def test_events_stream_refuses_the_wrong_executor_and_a_gone_session(
    live_server: LiveServer,
) -> None:
    """Another executor gets 409; a session that never was, or has ended, gets 410."""
    session, executor = session_claim(live_server)
    path = f"/rush/sessions/{session.sessionId}/events/stream"
    assert executor.get(path, params={"executorId": "someone-else"}).status_code == 409
    gone = "/rush/sessions/nonexistent/events/stream"
    assert executor.get(gone, params={"executorId": "streamer"}).status_code == 410
    executor.post(f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 0})
    assert executor.get(path, params={"executorId": "streamer"}).status_code == 410
    executor.close()


def test_output_stream_relays_pieces_as_they_arrive_and_then_the_exit(
    live_server: LiveServer,
) -> None:
    """Each line of the upload reaches the submitter before the body has ended."""
    session, executor = session_claim(live_server)
    seenBeforeEnd: list[bool] = []

    def body() -> Iterator[bytes]:
        yield json.dumps({"data": base64.b64encode(b"FIRST").decode()}).encode() + b"\n"
        session.expect(r"FIRST")
        seenBeforeEnd.append(True)
        yield b"\n"
        half = json.dumps({"data": base64.b64encode(b"SECOND").decode()}).encode() + b"\n"
        yield half[:10]
        yield half[10:]
        session.expect(r"SECOND")
        yield json.dumps({"exit": {"returncode": 7}}).encode() + b"\n"

    reply = executor.post(f"/rush/sessions/{session.sessionId}/output/stream", content=body())
    assert reply.status_code == 200
    assert reply.json() == {"pieces": 2, "exited": True}
    assert seenBeforeEnd == [True]
    assert session.finish()["returncode"] == 7
    executor.close()


def test_output_stream_for_a_gone_session_is_404(live_server: LiveServer) -> None:
    """Output for a session nobody holds is read to its end and answered 404."""
    with live_server.client() as executor:
        body = json.dumps({"data": base64.b64encode(b"x").decode()}).encode() + b"\n"
        reply = executor.post("/rush/sessions/nonexistent/output/stream", content=body)
    assert reply.status_code == 404


def test_output_stream_refuses_a_line_that_is_not_valid(live_server: LiveServer) -> None:
    """A body that is not JSON lines is a 400, not something relayed to a terminal."""
    session, executor = session_claim(live_server)
    reply = executor.post(
        f"/rush/sessions/{session.sessionId}/output/stream", content=b"not json\n"
    )
    assert reply.status_code == 400
    executor.post(f"/rush/sessions/{session.sessionId}/exit", json={"returncode": 0})
    executor.close()


def test_stream_routes_need_the_token(test_client) -> None:
    """Both streamed routes are protected like the rest."""
    events = test_client.get("/api/v1/rush/sessions/x/events/stream", params={"executorId": "e"})
    output = test_client.post("/api/v1/rush/sessions/x/output/stream", content=b"")
    assert events.status_code in (401, 403) and output.status_code in (401, 403)
