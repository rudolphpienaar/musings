"""The unupgraded executor against the new server.

The executor on the Muse VM is musings 0.2.1 and will stay that for some
time. ``tests/legacy/rush_executor_v021.py`` is that file, byte for byte,
and these tests run its real ``submission_execute`` against the current
server: it sends no ``protocol``, no heartbeat and no ``cancelled`` field,
and everything it could do before must still work.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import httpx

from client import rush
from tests.legacy import rush_executor_v021 as legacy

REPO_ROOT = Path(__file__).resolve().parents[2]
LEGACY_COMMIT = "c2e5712"


def legacy_turn(
    live,
    executorId: str = "htch-runtime-1950",
    timeoutSeconds: int = 30,
    loopErrors: list[httpx.HTTPError] | None = None,
    turns: int = 1,
    baseDir: str = ".",
):
    """Start one turn of the 0.2.1 executor, claiming exactly as it does.

    Its loop catches ``httpx.HTTPError`` from a turn, prints it and polls
    again; ``loopErrors`` collects what that loop would have caught.
    """

    def execute(client: httpx.Client, submission: dict) -> None:
        try:
            legacy.submission_execute(client, submission, baseDir, timeoutSeconds, 100_000)
        except httpx.HTTPError as error:
            if loopErrors is None:
                raise
            loopErrors.append(error)

    return live.serve(executorId, execute, protocol=None, turns=turns)


def test_frozen_copy_is_the_shipped_file() -> None:
    """The copy under test is the 0.2.1 executor, unedited."""
    shipped = subprocess.run(
        ["git", "show", f"{LEGACY_COMMIT}:client/rush_executor.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if shipped.returncode != 0:
        # A shallow clone without that commit cannot make the comparison.
        return
    assert shipped.stdout == (REPO_ROOT / "tests/legacy/rush_executor_v021.py").read_text()


def test_legacy_executor_runs_a_command_and_streams_it(live_server, tmp_path: Path) -> None:
    """Claim without a protocol, chunks, and an envelope without ``cancelled``: all accepted."""
    (tmp_path / "note.txt").write_text("hello from 0.2.1\n")
    live_server.attach("htch-runtime-1950")
    turn = legacy_turn(live_server)
    submitted = live_server.submit("cat note.txt; echo warn >&2; exit 3", cwd=str(tmp_path)).finish()
    turn.join(10.0)
    assert not turn.is_alive()
    assert submitted.submissionId
    assert {"stream": "stdout", "data": "hello from 0.2.1\n"} in submitted.items
    assert {"stream": "stderr", "data": "warn\n"} in submitted.items
    final = submitted.final
    assert final["type"] == "result" and final["status"] is False and final["returncode"] == 3
    assert final["stdout"] == "hello from 0.2.1\n" and final["cancelled"] is False


def test_legacy_executor_serves_the_rush_shell_probes(live_server, tmp_path: Path) -> None:
    """The ``pwd`` and ``cd`` probes the rush client sends still get their answers."""
    live_server.attach("htch-runtime-1950")
    for cwd, expected in ((str(tmp_path), f"{tmp_path}\n"), ("", f"{Path.cwd()}\n")):
        turn = legacy_turn(live_server)
        submitted = live_server.submit("pwd", cwd=cwd).finish()
        turn.join(10.0)
        assert submitted.final["status"] is True and submitted.final["stdout"] == expected


def test_legacy_executor_is_reported_busy(live_server) -> None:
    """Busy comes from the server's own records, so it holds for an executor that never heartbeats."""
    live_server.attach("htch-runtime-1950")
    turn = legacy_turn(live_server)
    first = live_server.submit("sleep 1.5; echo first")
    time.sleep(0.6)
    with live_server.client() as client:
        status = client.get("/rush/executor").json()
    assert status["attached"] is True and status["busy"] is True
    assert status["submissionId"] == first.submissionId
    second = live_server.submit("echo second")
    assert second.status == 409
    assert "htch-runtime-1950 is attached but busy" in second.detail
    first.finish()
    turn.join(10.0)
    assert first.final["stdout"] == "first\n"


def test_cancel_of_a_legacy_executor_is_unconfirmed_and_harmless(live_server) -> None:
    """A cancel it cannot hear ends the submitter's wait honestly and breaks nothing after."""
    live_server.attach("htch-runtime-1950")
    turn = legacy_turn(live_server)
    submitted = live_server.submit("sleep 1.5; echo late")
    time.sleep(0.5)
    with live_server.client() as client:
        reply = client.post(f"/rush/{submitted.submissionId}/cancel")
        assert reply.status_code == 202 and reply.json() == {"status": "unconfirmed"}
        submitted.finish(5.0)
        assert submitted.final["type"] == "error"
        assert "cannot confirm" in submitted.final["errors"]
        assert "may still be running" in submitted.final["errors"]
        # It is in fact still running, and still busy.
        assert client.get("/rush/executor").json()["busy"] is True
        assert live_server.submit("echo no").status == 409
        # Its chunk and its envelope arrive after the stream closed: both are
        # taken, so the old loop sees no error and goes back to polling.
        turn.join(10.0)
        assert not turn.is_alive()
        assert client.get("/rush/executor").json()["busy"] is False
    turn = legacy_turn(live_server)
    after = live_server.submit("echo fine").finish()
    turn.join(10.0)
    assert after.final["status"] is True and after.final["stdout"] == "fine\n"


def test_legacy_executor_is_lost_only_when_it_stops_polling(live_server) -> None:
    """Without a heartbeat a command longer than the window is reported lost, as it always was."""
    live_server.rushStore.presenceWindowSeconds = 1.0
    live_server.attach("htch-runtime-1950")
    loopErrors: list[httpx.HTTPError] = []
    turn = legacy_turn(live_server, loopErrors=loopErrors)
    submitted = live_server.submit("sleep 3").finish(10.0)
    assert submitted.final == {"type": "error", "errors": "Executor lost"}
    turn.join(10.0)
    assert not turn.is_alive()
    # Its late envelope meets a 404, which its loop logs and survives, as in 0.2.1.
    assert [error.response.status_code for error in loopErrors] == [404]


# --- named targets -------------------------------------------------------------


def test_bare_rush_session_on_the_legacy_executor_alone(monkeypatch, live_server, tmp_path, capsys) -> None:
    """The Muse VM as it is today: bare ``rush``, one unnamed executor, nothing addressed."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "note.txt").write_text("still here\n")
    live_server.attach("htch-runtime-1950")
    listed = live_server.client().get("/rush/executors").json()["executors"]
    assert [(entry["name"], entry["executorId"]) for entry in listed] == [(None, "htch-runtime-1950")]
    turn = legacy_turn(live_server, turns=4, baseDir=str(tmp_path))
    typed = iter(["cat note.txt", "cd sub", "pwd", "quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(typed))
    monkeypatch.setattr(
        rush,
        "client_build",
        lambda: live_server.client(httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)),
    )
    rush.rush_run([])
    turn.join(10.0)
    assert not turn.is_alive()
    out = capsys.readouterr().out
    assert "still here" in out and f"{tmp_path / 'sub'}" in out
    # Nothing it was handed carried a target.
    assert all(record.submission.target is None for record in live_server.rushStore._records.values())


def test_legacy_executor_never_takes_targeted_work(live_server) -> None:
    """Beside a named executor, the unnamed one is handed only untargeted submissions."""
    live_server.attach("htch-runtime-1950")
    live_server.attach("duet-1", protocol=2, name="duet")
    turn = legacy_turn(live_server, turns=1)
    targeted = live_server.submit("echo for-duet", target="duet")
    time.sleep(1.0)
    # The legacy executor is polling the whole time and has not been given it.
    assert turn.is_alive() and not targeted.done.is_set()
    assert live_server.rushStore._records[targeted.submissionId].claimed is False

    def duet(client: httpx.Client, submission: dict) -> None:
        client.post(
            f"/rush/{submission['submissionId']}/result",
            json={"status": True, "returncode": 0, "stdout": "duet ran it", "stderr": ""},
        ).raise_for_status()

    served = live_server.serve("duet-1", duet, name="duet")
    assert targeted.finish().final["stdout"] == "duet ran it"
    served.join(10.0)
    # Untargeted work still reaches the legacy executor.
    untargeted = live_server.submit("echo for-anyone").finish()
    turn.join(10.0)
    assert untargeted.final["stdout"] == "for-anyone\n"


def test_targeting_a_name_the_legacy_executor_does_not_have_is_refused(live_server) -> None:
    """With only the unnamed executor attached, ``rush muse`` is told there is no muse."""
    live_server.attach("htch-runtime-1950")
    refused = live_server.submit("ls", target="muse")
    assert refused.status == 503
    assert refused.detail == (
        "No executor named 'muse' attached (none seen since the server started). "
        "Attached: (unnamed)."
    )


# --- terminal sessions ---------------------------------------------------------


def test_legacy_executor_is_never_handed_a_terminal_session(live_server) -> None:
    """Beside an executor that hosts terminals, the old one polls past the session untouched."""
    live_server.attach("htch-runtime-1950")
    live_server.attach("new-1", protocol=3)
    loopErrors: list[httpx.HTTPError] = []
    turn = legacy_turn(live_server, loopErrors=loopErrors)
    session = live_server.session_open(command="")
    time.sleep(1.0)
    assert live_server.rushStore._records[session.sessionId].claimed is False
    assert turn.is_alive() and loopErrors == []
    # A command still reaches it while the session waits for someone who can host it.
    command = live_server.submit("echo still-serving").finish()
    turn.join(10.0)
    assert command.final["stdout"] == "still-serving\n"
    assert session.post("hangup").json() == {"status": "cancelled"}


def test_session_on_the_legacy_executor_alone_is_refused_with_the_reason(live_server) -> None:
    """With only the 0.2.1 executor attached, a session is a 501 that says to upgrade."""
    live_server.attach("htch-runtime-1950")
    refused = live_server.session_open(command="")
    assert refused.status == 501
    assert refused.detail == (
        "Executor htch-runtime-1950 is attached but cannot host a terminal session "
        "(protocol 1, needs 3); upgrade it, or use line mode."
    )
    with live_server.client() as client:
        listed = client.get("/rush/executors").json()["executors"]
    assert [(entry["executorId"], entry["protocol"]) for entry in listed] == [
        ("htch-runtime-1950", 1)
    ]
    # And line mode is exactly as it was.
    turn = legacy_turn(live_server)
    assert live_server.submit("echo line-mode").finish().final["stdout"] == "line-mode\n"
    turn.join(10.0)
