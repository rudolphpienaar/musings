"""Tests for the rush executor: where a command may run, and how one is run and stopped."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path

import httpx
import pytest

from client import rush_executor
from client.rush_executor import (
    SubmissionWatch,
    claim_params,
    cwd_resolve,
    executor_run,
    name_check,
    result_post,
    submission_execute,
)
from tests.processes import GROUP_COMMAND, process_awaitGone


def test_unconfined_accepts_absolute_paths(tmp_path: Path) -> None:
    """Without --clamp any directory on the machine may be named."""
    outside = tmp_path / "outside"
    outside.mkdir()
    base = tmp_path / "base"
    base.mkdir()
    assert cwd_resolve(str(base), str(outside), clamp=False) == str(outside.resolve())
    assert cwd_resolve(str(base), "..", clamp=False) == str(tmp_path.resolve())


def test_empty_cwd_is_the_base_in_both_modes(tmp_path: Path) -> None:
    """An empty working directory lands in the base, confined or not."""
    assert cwd_resolve(str(tmp_path), "", clamp=False) == str(tmp_path.resolve())
    assert cwd_resolve(str(tmp_path), "", clamp=True) == str(tmp_path.resolve())


def test_relative_cwd_joins_the_base(tmp_path: Path) -> None:
    """A relative directory is taken from the base."""
    assert cwd_resolve(str(tmp_path), "a/b", clamp=True) == str((tmp_path / "a" / "b").resolve())


def test_clamped_refuses_escapes(tmp_path: Path) -> None:
    """With --clamp a path outside the base, however spelled, is refused."""
    base = tmp_path / "base"
    base.mkdir()
    assert cwd_resolve(str(base), "..", clamp=True) is None
    assert cwd_resolve(str(base), str(tmp_path), clamp=True) is None
    assert cwd_resolve(str(base), "a/../../x", clamp=True) is None


def test_clamped_accepts_absolute_path_inside_base(tmp_path: Path) -> None:
    """An absolute path that stays inside the base is fine when clamped."""
    inside = tmp_path / "inside"
    inside.mkdir()
    assert cwd_resolve(str(tmp_path), str(inside), clamp=True) == str(inside.resolve())


# --- running, heartbeat, cancel, timeout, and a vanished submission -----------
#
# These run real commands through a real server (the ``live_server`` fixture),
# because what is under test is the interplay of a parked heartbeat, an open
# stream and a process group.


def executor_turn(live, executorId: str = "exec-1", timeoutSeconds: int = 30, baseDir: str = "."):
    """Start one turn of the current executor: claim, then run with a heartbeat."""

    def execute(client: httpx.Client, submission: dict) -> None:
        with live.client(35.0) as watchClient:
            submission_execute(
                client,
                submission,
                baseDir,
                timeoutSeconds,
                100_000,
                executorId=executorId,
                watchClient=watchClient,
                heartbeatWaitSeconds=0.3,
            )

    return live.serve(executorId, execute)


def test_quiet_command_outlives_the_presence_window(live_server) -> None:
    """A command silent for longer than the window keeps its executor attached."""
    live_server.rushStore.presenceWindowSeconds = 1.0
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server)
    submitted = live_server.submit("sleep 2.5; echo done")
    time.sleep(1.8)
    with live_server.client() as client:
        status = client.get("/rush/executor").json()
    assert status["attached"] is True and status["busy"] is True
    assert status["submissionId"] == submitted.submissionId
    assert status["busySeconds"] > 1.0
    submitted.finish()
    turn.join(10.0)
    assert submitted.final["type"] == "result" and submitted.final["status"] is True
    assert submitted.final["stdout"] == "done\n" and submitted.final["cancelled"] is False
    with live_server.client() as client:
        after = client.get("/rush/executor").json()
    assert after["busy"] is False and after["submissionId"] is None


def test_second_submission_is_refused_as_busy(live_server) -> None:
    """While the one executor runs a command, another submission gets a 409 that names it."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server)
    first = live_server.submit("sleep 1.5")
    time.sleep(0.6)
    second = live_server.submit("echo no")
    assert second.status == 409
    assert "exec-1 is attached but busy with submission" in second.detail
    assert first.submissionId in second.detail
    first.finish()
    turn.join(10.0)
    turn = executor_turn(live_server)
    third = live_server.submit("echo yes").finish()
    turn.join(10.0)
    assert third.final["stdout"] == "yes\n"


def test_cancel_stops_the_whole_process_group(live_server) -> None:
    """A cancel kills the command and what it started, and the envelope says cancelled."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server)
    submitted = live_server.submit(GROUP_COMMAND)
    childPid = int(submitted.stdout_await())
    started = time.monotonic()
    with live_server.client() as client:
        reply = client.post(f"/rush/{submitted.submissionId}/cancel")
    assert reply.status_code == 202 and reply.json() == {"status": "cancelling"}
    submitted.finish(10.0)
    turn.join(10.0)
    assert time.monotonic() - started < 6
    final = submitted.final
    assert final["type"] == "result" and final["cancelled"] is True and final["status"] is False
    assert final["errors"] == ["cancelled"]
    assert process_awaitGone(childPid)
    with live_server.client() as client:
        assert client.post(f"/rush/{submitted.submissionId}/cancel").status_code == 404
        assert client.get("/rush/executor").json()["busy"] is False


def test_timeout_stops_the_whole_process_group(live_server) -> None:
    """A timed-out command cannot leave a child behind holding the run open."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server, timeoutSeconds=1)
    submitted = live_server.submit(GROUP_COMMAND)
    childPid = int(submitted.stdout_await())
    submitted.finish(10.0)
    turn.join(10.0)
    assert not turn.is_alive()
    final = submitted.final
    assert final["returncode"] == 124 and final["status"] is False and final["cancelled"] is False
    assert final["errors"] == ["timed out after 1.0s"]
    assert process_awaitGone(childPid)


def test_child_that_outlives_the_shell_is_stopped_by_the_timeout(live_server) -> None:
    """A shell that exits at once, leaving a child writing, does not block the executor."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server, timeoutSeconds=1)
    submitted = live_server.submit("sleep 60 & echo $!")
    childPid = int(submitted.stdout_await())
    submitted.finish(10.0)
    turn.join(10.0)
    assert not turn.is_alive()
    assert submitted.final["returncode"] == 124
    assert process_awaitGone(childPid)


def test_vanished_submission_stops_its_command(live_server) -> None:
    """When the server no longer knows the submission, the executor kills the command."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server)
    submitted = live_server.submit(GROUP_COMMAND)
    childPid = int(submitted.stdout_await())
    # What a server restart does to a running submission: the record is gone.
    del live_server.rushStore._records[submitted.submissionId]
    turn.join(10.0)
    assert not turn.is_alive()
    assert process_awaitGone(childPid)


def test_interrupting_the_executor_stops_its_command(live_server) -> None:
    """Ctrl-C on the executor reaches a command that leads its own session."""
    live_server.attach("exec-1", protocol=2)
    submitted = live_server.submit(GROUP_COMMAND)
    with live_server.client(35.0) as client, live_server.client(35.0) as watchClient:
        submission = client.get("/rush/next", params={"executorId": "exec-1", "protocol": 2}).json()
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        try:
            with pytest.raises(KeyboardInterrupt):
                submission_execute(
                    client, submission, ".", 30, 100_000, executorId="exec-1", watchClient=watchClient
                )
        finally:
            timer.cancel()
    assert process_awaitGone(int(submitted.stdout_await()))


def test_missing_directory_is_refused_in_the_envelope(live_server, tmp_path: Path) -> None:
    """A working directory that does not exist is the executor's refusal, as before."""
    live_server.attach("exec-1", protocol=2)
    turn = executor_turn(live_server, baseDir=str(tmp_path))
    submitted = live_server.submit("pwd", cwd="nowhere").finish()
    turn.join(10.0)
    assert submitted.final["status"] is False and submitted.final["returncode"] is None
    assert submitted.final["errors"] == [f"No such directory: {tmp_path / 'nowhere'}"]


def test_result_post_treats_404_as_gone_not_an_error(live_server) -> None:
    """A result for a submission the server dropped is noted and skipped."""
    envelope = {"status": True, "returncode": 0, "stdout": "", "stderr": ""}
    with live_server.client() as client:
        assert result_post(client, "no-such-submission", envelope) is False


def watch_run(handler) -> SubmissionWatch:
    """Run a heartbeat watch to its end against a scripted server."""
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test/api/v1")
    watch = SubmissionWatch(client, "exec-1", "sub-1", waitSeconds=0.0)
    watch.start()
    watch.join(5.0)
    assert not watch.is_alive()
    return watch


def test_watch_sets_cancel_when_the_server_says_so() -> None:
    """A heartbeat reply of cancel is what stops the command."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(200, json={"cancel": len(seen) >= 2})

    watch = watch_run(handler)
    assert watch.cancelRequested.is_set() and not watch.gone.is_set()
    assert seen[0] == {
        "path": "/api/v1/rush/heartbeat",
        "body": {"executorId": "exec-1", "submissionId": "sub-1"},
    }


def test_watch_sets_gone_on_410() -> None:
    """A 410 means the submission is gone from the server."""
    watch = watch_run(lambda request: httpx.Response(410, json={"detail": "sub-1"}))
    assert watch.gone.is_set() and not watch.cancelRequested.is_set()


def test_watch_ends_quietly_against_a_server_without_heartbeats(capsys) -> None:
    """An older server answers 404 for the route; the command must not be stopped for that."""
    watch = watch_run(lambda request: httpx.Response(404, json={"detail": "Not Found"}))
    assert not watch.gone.is_set() and not watch.cancelRequested.is_set()
    assert "no heartbeat route" in capsys.readouterr().err


# --- names ---------------------------------------------------------------------


def test_name_check_applies_the_servers_rule() -> None:
    """A name the server would refuse is refused before anything is sent."""
    assert name_check(None) is None and name_check("") is None
    for good in ("muse", "duet-2", "a", "x.y_z", "9lives"):
        assert name_check(good) == good
    for bad in ("Muse", "has space", "-lead", "a" * 64, "x/y"):
        with pytest.raises(ValueError, match="Invalid name"):
            name_check(bad)


def test_claim_params_leave_an_unnamed_claim_as_it_was() -> None:
    """Only a named executor sends a name."""
    assert claim_params("host-1", None) == {"executorId": "host-1", "protocol": 4}
    assert claim_params("host-1", "muse") == {"executorId": "host-1", "protocol": 4, "name": "muse"}


def claims_record(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> list[dict]:
    """Run the executor loop for one claim poll and return the queries it sent."""
    claims: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        claims.append(dict(request.url.params))
        raise KeyboardInterrupt

    monkeypatch.setattr(
        rush_executor,
        "client_build",
        lambda timeout=30.0: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="http://test/api/v1"
        ),
    )
    monkeypatch.setattr(rush_executor, "env_load", lambda: None)
    monkeypatch.setenv("MUSINGS_RUSH_EXECUTOR_ID", "host-1")
    executor_run(argv)
    return claims


def test_executor_claims_under_its_name_from_the_flag(monkeypatch, capsys) -> None:
    """``--name`` is sent on the claim and shown at startup."""
    monkeypatch.delenv("MUSINGS_RUSH_EXECUTOR_NAME", raising=False)
    assert claims_record(monkeypatch, ["--name", "muse"]) == [
        {"executorId": "host-1", "protocol": "4", "name": "muse"}
    ]
    assert "Executor muse (host-1) attached" in capsys.readouterr().out


def test_executor_claims_under_its_name_from_the_environment(monkeypatch) -> None:
    """``MUSINGS_RUSH_EXECUTOR_NAME`` names it too, and the flag wins over it."""
    monkeypatch.setenv("MUSINGS_RUSH_EXECUTOR_NAME", "duet")
    assert claims_record(monkeypatch, [])[0]["name"] == "duet"
    assert claims_record(monkeypatch, ["--name", "muse"])[0]["name"] == "muse"


def test_unnamed_executor_sends_no_name(monkeypatch, capsys) -> None:
    """Without either, the claim carries no name at all."""
    monkeypatch.delenv("MUSINGS_RUSH_EXECUTOR_NAME", raising=False)
    assert claims_record(monkeypatch, []) == [{"executorId": "host-1", "protocol": "4"}]
    assert "Executor host-1 attached" in capsys.readouterr().out


def test_executor_refuses_to_start_under_a_bad_name(monkeypatch) -> None:
    """A name the server would reject stops the executor with the rule, not a 422 loop."""
    monkeypatch.setattr(rush_executor, "env_load", lambda: None)
    with pytest.raises(SystemExit, match="Invalid name 'Muse VM'"):
        executor_run(["--name", "Muse VM"])
