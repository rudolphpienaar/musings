"""Tests for the rush client's honest working-directory handling."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from dataclasses import dataclass, field

import httpx

import pytest

from client import rush
from client.rush import (
    CaptureResult,
    cd_remote,
    command_capture,
    command_run,
    cwd_discover,
    cwd_join,
    rush_run,
    target_resolve,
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
    payloads: list[dict] = field(default_factory=list)

    def stream(self, method: str, path: str, json: dict) -> "StreamStub":
        self.posted.append((json["command"], json["cwd"]))
        self.payloads.append(json)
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


# --- named targets -------------------------------------------------------------


def status(name: str | None, executorId: str, attached: bool = True) -> dict:
    """Build one executor status as the server lists it."""
    return {
        "attached": attached,
        "lastSeenSecondsAgo": 1.0,
        "executorId": executorId,
        "name": name,
        "busy": False,
        "submissionId": None,
        "busySeconds": None,
    }


def listing_client(statuses: list[dict] | None) -> httpx.Client:
    """A client whose server lists these executors, or has no such route when None."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/rush/executors"
        if statuses is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(200, json={"executors": statuses})

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test/api/v1")


def test_every_submission_of_a_session_carries_the_target() -> None:
    """Commands and both probes are addressed; nothing goes out untargeted."""
    envelope = result_item(True)
    out = {"stream": "stdout", "data": "/home/muse\n"}
    stub = StreamStub(lines=[out, envelope])
    assert cwd_discover(stub, "muse") == "/home/muse"
    assert cd_remote(stub, "/home/muse", "work", "muse") == "/home/muse"
    assert cd_remote(stub, "/home/muse", None, "muse") == "/home/muse"
    command_run(stub, "ls", "/home/muse", target="muse")
    command_capture(stub, "ls", "/home/muse", "muse")
    assert [payload["target"] for payload in stub.payloads] == ["muse"] * 5


def test_untargeted_session_sends_the_body_it_always_did() -> None:
    """Without a target the field is absent, so an old server sees nothing new."""
    stub = StreamStub(lines=[result_item(True)])
    cwd_discover(stub)
    command_run(stub, "ls", "")
    assert stub.payloads == [{"command": "pwd", "cwd": ""}, {"command": "ls", "cwd": ""}]


def test_bare_rush_with_nobody_attached_is_untargeted() -> None:
    """Nothing to choose from: the session starts as it always did and reports the absence."""
    assert target_resolve(listing_client([]), None) is None
    assert target_resolve(listing_client([status("muse", "m1", attached=False)]), None) is None


def test_bare_rush_with_one_unnamed_executor_is_untargeted() -> None:
    """The unupgraded executor alone: exactly today's behaviour."""
    assert target_resolve(listing_client([status(None, "htch-runtime-1950")]), None) is None


def test_bare_rush_pins_to_the_one_named_executor() -> None:
    """One named target is used and pinned, including when two processes share the name."""
    assert target_resolve(listing_client([status("muse", "m1")]), None) == "muse"
    both = [status("muse", "old-pid"), status("muse", "new-pid"), status("duet", "d1", False)]
    assert target_resolve(listing_client(both), None) == "muse"


def test_bare_rush_with_several_targets_lists_them_and_stops(capsys) -> None:
    """Guessing would run commands on a machine nobody chose."""
    several = [status("duet", "d1"), status("muse", "m1")]
    with pytest.raises(SystemExit) as stop:
        target_resolve(listing_client(several), None)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "Several executors are attached; say which one: rush <name>" in err
    assert "duet" in err and "muse" in err and "unnamed executor cannot" not in err


def test_bare_rush_explains_an_unnamed_executor_among_several(capsys) -> None:
    """An unnamed executor beside a named one cannot be addressed, and rush says so."""
    with pytest.raises(SystemExit):
        target_resolve(listing_client([status("duet", "d1"), status(None, "htch-1950")]), None)
    err = capsys.readouterr().err
    assert "(unnamed)" in err and "restart it with --name" in err


def test_a_given_name_is_the_target_whoever_is_attached() -> None:
    """Naming a target needs no guessing; the server answers for an absent one."""
    assert target_resolve(listing_client([status("duet", "d1"), status("muse", "m1")]), "muse") == "muse"
    assert target_resolve(listing_client([]), "muse") == "muse"


def test_a_name_is_refused_against_a_server_without_targets() -> None:
    """An old server would ignore the target and run the command on anyone."""
    with pytest.raises(SystemExit, match="does not support named targets"):
        target_resolve(listing_client(None), "muse")
    assert target_resolve(listing_client(None), None) is None


def test_rush_refuses_a_bad_name_before_connecting(monkeypatch) -> None:
    """The rule is checked locally, so a typo is not a 422 from the server."""
    monkeypatch.setattr(rush, "client_build", lambda: pytest.fail("connected"))
    with pytest.raises(SystemExit, match="Invalid name 'Muse'"):
        rush_run(["Muse"])


def test_rush_list_prints_the_attached_executors(monkeypatch, capsys) -> None:
    """``rush --list`` shows who can be addressed and what each is doing."""
    busy = status("muse", "m1") | {"busy": True, "submissionId": "abc", "busySeconds": 42.4}
    statuses = [busy, status(None, "htch-1950"), status("duet", "d1", attached=False)]
    monkeypatch.setattr(rush, "client_build", lambda: listing_client(statuses))
    rush_run(["--list"])
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].split() == ["muse", "m1", "busy", "with", "abc", "for", "42s"]
    assert lines[1].split() == ["(unnamed)", "htch-1950", "idle"]


def session_run(monkeypatch, live_server, argv: list[str], lines: list[str]) -> None:
    """Run a whole rush session against the live server, typing ``lines``."""
    typed = iter(lines)
    monkeypatch.setattr("builtins.input", lambda prompt: next(typed))
    monkeypatch.setattr(
        rush,
        "client_build",
        lambda: live_server.client(httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)),
    )
    rush_run(argv)


def named_executor(live_server, name: str, baseDir, turns: int):
    """Serve ``turns`` submissions as the executor ``name``, rooted at ``baseDir``."""

    def execute(client: httpx.Client, submission: dict) -> None:
        submission_execute(client, submission, str(baseDir), 30, 100_000, executorId=f"{name}-1")

    return live_server.serve(f"{name}-1", execute, name=name, turns=turns)


def test_rush_name_talks_only_to_that_executor(monkeypatch, live_server, tmp_path, capsys) -> None:
    """``rush duet`` with muse also attached: probes and commands all land on duet."""
    for name in ("muse", "duet"):
        (tmp_path / name / "sub").mkdir(parents=True)
        (tmp_path / name / "who.txt").write_text(f"i am {name}\n")
        live_server.attach(f"{name}-1", protocol=2, name=name)
    muse = named_executor(live_server, "muse", tmp_path / "muse", turns=1)
    duet = named_executor(live_server, "duet", tmp_path / "duet", turns=4)
    session_run(monkeypatch, live_server, ["duet"], ["cat who.txt", "cd sub", "pwd", "quit"])
    duet.join(10.0)
    assert not duet.is_alive()
    out = capsys.readouterr().out
    assert "i am duet" in out and "i am muse" not in out
    assert f"{tmp_path / 'duet' / 'sub'}" in out
    # muse was never handed anything: its one turn is still waiting.
    assert muse.is_alive()


def test_bare_rush_with_two_named_executors_lists_both(monkeypatch, live_server, capsys) -> None:
    """The acceptance case from the issue: muse and duet attached, bare rush lists both."""
    live_server.attach("muse-1", protocol=2, name="muse")
    live_server.attach("duet-1", protocol=2, name="duet")
    with pytest.raises(SystemExit):
        session_run(monkeypatch, live_server, [], ["quit"])
    err = capsys.readouterr().err
    assert "duet" in err and "muse" in err and "say which one" in err


def test_bare_rush_pins_a_session_to_the_single_named_executor(
    monkeypatch, live_server, tmp_path, capsys
) -> None:
    """One named executor attached: bare rush uses it, and addresses it by name."""
    (tmp_path / "who.txt").write_text("i am muse\n")
    live_server.attach("muse-1", protocol=2, name="muse")
    seen: list[str | None] = []

    def execute(client: httpx.Client, submission: dict) -> None:
        seen.append(submission["target"])
        submission_execute(client, submission, str(tmp_path), 30, 100_000, executorId="muse-1")

    turn = live_server.serve("muse-1", execute, name="muse", turns=2)
    session_run(monkeypatch, live_server, [], ["cat who.txt", "quit"])
    turn.join(10.0)
    assert seen == ["muse", "muse"]
    assert "i am muse" in capsys.readouterr().out


def test_history_file_is_per_executor_under_the_state_directory(tmp_path) -> None:
    """Each executor has its own history file under XDG_STATE_HOME/musings."""
    from client.rush import historyPath_resolve

    environ = {"XDG_STATE_HOME": str(tmp_path)}
    assert historyPath_resolve("muse", environ) == tmp_path / "musings" / "rush-muse.history"
    assert historyPath_resolve(None, environ) == tmp_path / "musings" / "rush.history"


def test_history_file_defaults_to_local_state_in_the_home_directory(monkeypatch, tmp_path) -> None:
    """Without XDG_STATE_HOME the file is under ~/.local/state/musings."""
    from client.rush import historyPath_resolve

    monkeypatch.setattr("client.rush.Path.home", lambda: tmp_path)
    expected = tmp_path / ".local" / "state" / "musings" / "rush-duet.history"
    assert historyPath_resolve("duet", {}) == expected


def test_history_variable_overrides_the_path_and_empty_turns_it_off(tmp_path) -> None:
    """MUSINGS_RUSH_HISTORY names the file; set to nothing, history is not saved."""
    from client.rush import historyPath_resolve

    chosen = tmp_path / "mine.history"
    assert historyPath_resolve("muse", {"MUSINGS_RUSH_HISTORY": str(chosen)}) == chosen
    assert historyPath_resolve("muse", {"MUSINGS_RUSH_HISTORY": ""}) is None


def test_history_round_trips_through_its_file(tmp_path) -> None:
    """What one run saves the next loads, in a file only its owner can read."""
    import readline

    from client.rush import history_load, history_save

    path = tmp_path / "deep" / "dir" / "rush.history"
    readline.clear_history()
    readline.add_history("ls -la")
    readline.add_history("vi notes.txt")
    history_save(path)
    assert path.stat().st_mode & 0o777 == 0o600
    readline.clear_history()
    history_load(path)
    recalled = [
        readline.get_history_item(i) for i in range(1, readline.get_current_history_length() + 1)
    ]
    readline.clear_history()
    assert recalled == ["ls -la", "vi notes.txt"]


def test_history_with_no_file_or_no_path_is_simply_empty(tmp_path, capsys) -> None:
    """A missing file loads nothing, None does nothing, and neither complains."""
    import readline

    from client.rush import history_load, history_save

    readline.clear_history()
    history_load(tmp_path / "absent.history")
    history_load(None)
    history_save(None)
    assert readline.get_current_history_length() == 0
    assert capsys.readouterr().err == ""


def test_history_that_cannot_be_written_is_reported_not_fatal(tmp_path, capsys) -> None:
    """An unwritable location costs a message on stderr and nothing else."""
    from client.rush import history_save

    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    history_save(blocker / "rush.history")
    assert "history not saved" in capsys.readouterr().err
