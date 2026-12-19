"""Tests for the rush client's honest working-directory handling."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from dataclasses import dataclass, field

import httpx

from client.rush import (
    CaptureResult,
    cd_remote,
    command_capture,
    command_run,
    cwd_discover,
    cwd_join,
)
from client.rush_executor import submission_execute


def test_cwd_join_absolute_and_relative() -> None:
    """Candidates are normalized paths; nothing is clamped client-side."""
    assert cwd_join("/home/me", "work") == "/home/me/work"
    assert cwd_join("/home/me/work", "..") == "/home/me"
    assert cwd_join("/home/me", "../..") == "/"
    assert cwd_join("/home/me", "/etc") == "/etc"
    assert cwd_join("/home/me", "./a/../b") == "/home/me/b"
    assert cwd_join("", "work") == "work"


@dataclass
class StreamStub:
    """Stand-in for an ``httpx.Client`` whose ``/rush`` stream is scripted.

    Attributes:
        lines: JSON items to stream back, in order.
        status: HTTP status to answer with.
        posted: Every (command, cwd) pair submitted, for assertions.
    """

    lines: list[dict]
    status: int = 200
    posted: list[tuple[str, str]] = field(default_factory=list)
    body: dict = field(default_factory=lambda: {"detail": "No executor attached."})
    headers: dict = field(default_factory=dict)
    lineDelay: float = 0.0

    def stream(self, method: str, path: str, json: dict) -> "StreamStub":
        self.posted.append((json["command"], json["cwd"]))
        return self

    def __enter__(self) -> "StreamStub":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    @property
    def status_code(self) -> int:
        return self.status

    def raise_for_status(self) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.body).encode()

    def json(self) -> dict:
        return self.body

    def iter_lines(self):
        for item in self.lines:
            time.sleep(self.lineDelay)
            yield json.dumps(item)


def result_item(status: bool, errors: list[str] | None = None) -> dict:
    """Build a result envelope item."""
    return {
        "type": "result",
        "status": status,
        "returncode": 0 if status else 1,
        "stdout": "",
        "stderr": "",
        "errors": errors or [],
    }


def test_command_capture_collects_streams_and_result() -> None:
    """Chunks are gathered per stream and the envelope sets the outcome."""
    stub = StreamStub(
        [
            {"stream": "stdout", "data": "/home/muse\n"},
            {"stream": "stderr", "data": "warn"},
            result_item(True),
        ]
    )
    captured = command_capture(stub, "pwd", "")  # type: ignore[arg-type]
    assert captured == CaptureResult(ok=True, stdout="/home/muse\n", stderr="warn", errors=[])


def test_cwd_discover_uses_pwd_in_the_base() -> None:
    """Startup asks the executor where it is, with an empty cwd."""
    stub = StreamStub([{"stream": "stdout", "data": "/home/muse\n"}, result_item(True)])
    assert cwd_discover(stub) == "/home/muse"  # type: ignore[arg-type]
    assert stub.posted == [("pwd", "")]


def test_cwd_discover_without_executor_is_unknown(capsys) -> None:
    """No executor means no directory, and the user is told."""
    stub = StreamStub([], status=503)
    assert cwd_discover(stub) == ""  # type: ignore[arg-type]
    assert "No executor attached" in capsys.readouterr().err


def test_cd_remote_moves_to_the_path_the_executor_reports() -> None:
    """A successful probe sends the candidate as cwd and adopts the real path."""
    stub = StreamStub([{"stream": "stdout", "data": "/srv/data\n"}, result_item(True)])
    assert cd_remote(stub, "/home/muse", "/srv/link") == "/srv/data"  # type: ignore[arg-type]
    assert stub.posted == [("pwd", "/srv/link")]


def test_cd_remote_keeps_cwd_when_executor_refuses(capsys) -> None:
    """A clamped executor's refusal is shown and the prompt does not move."""
    stub = StreamStub([result_item(False, ["Working directory escapes base."])])
    assert cd_remote(stub, "/work", "..") == "/work"  # type: ignore[arg-type]
    assert stub.posted == [("pwd", "/")]
    assert "escapes base" in capsys.readouterr().err


def test_cd_remote_bare_cd_returns_to_base() -> None:
    """A bare ``cd`` probes with an empty cwd, which the executor maps to its base."""
    stub = StreamStub([{"stream": "stdout", "data": "/work\n"}, result_item(True)])
    assert cd_remote(stub, "/work/deep", None) == "/work"  # type: ignore[arg-type]
    assert stub.posted == [("pwd", "")]


def test_no_executor_shows_the_server_reason(capsys) -> None:
    """A 503 prints the server's reason, which says how long the executor has been gone."""
    from client.rush import command_run

    stub = StreamStub([], status=503)
    stub.body = {"detail": "No executor attached (last seen 3h12m ago)."}
    command_run(stub, "ls", "/")  # type: ignore[arg-type]
    assert "last seen 3h12m ago" in capsys.readouterr().err


def test_busy_executor_shows_the_server_reason(capsys) -> None:
    """A 409 is a refusal like the 503, shown in the server's words."""
    reason = "Executor muse is attached but busy with submission abc (running 42s)."
    stub = StreamStub(lines=[], status=409, body={"detail": reason})
    command_run(stub, "ls", "")
    assert f"Error: {reason}" in capsys.readouterr().err


def test_cancelled_envelope_prints_cancelled_not_an_exit_code(capsys) -> None:
    """A cancelled command says so, in place of the signal's exit status."""
    envelope = result_item(False, errors=["cancelled"]) | {"returncode": -15, "cancelled": True}
    command_run(StreamStub(lines=[envelope]), "sleep 60", "")
    err = capsys.readouterr().err
    assert "[cancelled]" in err and "[exit" not in err


def sigint_after(seconds: float) -> threading.Timer:
    """Send this process a Ctrl-C after a delay, as a terminal would."""
    timer = threading.Timer(seconds, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    return timer


def test_ctrl_c_cancels_the_command_and_waits_for_its_envelope(live_server, capsys) -> None:
    """One Ctrl-C stops the command on the executor; the prompt returns with the truth."""
    live_server.attach("exec-1", protocol=2)

    def execute(client: httpx.Client, submission: dict) -> None:
        with live_server.client(35.0) as watchClient:
            submission_execute(
                client,
                submission,
                ".",
                30,
                100_000,
                executorId="exec-1",
                watchClient=watchClient,
                heartbeatWaitSeconds=0.3,
            )

    turn = live_server.serve("exec-1", execute)
    before = signal.getsignal(signal.SIGINT)
    timer = sigint_after(1.0)
    started = time.monotonic()
    try:
        with live_server.client(httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)) as client:
            command_run(client, "echo started; sleep 60", "", cancelClientBuild=live_server.client)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 8
    assert signal.getsignal(signal.SIGINT) is before
    captured = capsys.readouterr()
    # The executor shares this process in the test, and logs its own line to stdout.
    assert captured.out.splitlines()[0] == "started"
    assert "Cancelling; Ctrl-C again to stop waiting." in captured.err
    assert "[cancelled]" in captured.err
    turn.join(10.0)
    assert not turn.is_alive()
    with live_server.client() as client:
        assert client.get("/rush/executor").json()["busy"] is False


def test_second_ctrl_c_stops_waiting_and_names_the_submission(live_server, capsys) -> None:
    """When the executor does not answer the cancel, a second Ctrl-C returns the prompt."""
    live_server.attach("exec-1", protocol=2)
    # An executor that claims and then does nothing at all.
    turn = live_server.serve("exec-1", lambda client, submission: None)
    first = sigint_after(0.8)
    second = sigint_after(1.6)
    started = time.monotonic()
    try:
        with live_server.client(httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)) as client:
            command_run(client, "sleep 60", "", cancelClientBuild=live_server.client)
    finally:
        first.cancel()
        second.cancel()
    assert time.monotonic() - started < 6
    turn.join(5.0)
    err = capsys.readouterr().err
    submissionId = next(iter(live_server.rushStore._records))
    assert f"Stopped waiting for submission {submissionId}; it may still be running." in err


def test_ctrl_c_with_nothing_to_cancel_just_interrupts(capsys) -> None:
    """Against a server that sends no identifier, Ctrl-C keeps its plain meaning."""
    stub = StreamStub(lines=[{"stream": "stdout", "data": "x"}], lineDelay=5.0)
    timer = sigint_after(0.3)
    started = time.monotonic()
    try:
        command_run(stub, "sleep 60", "")
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3
    assert "Interrupted before the server accepted the command." in capsys.readouterr().err
