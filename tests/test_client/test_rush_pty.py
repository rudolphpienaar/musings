"""Terminal sessions end to end: a real PTY on the executor, driven through a real server.

Each test opens a session as a submitter would, types into it, and reads
what the far terminal produces. What runs there is ``/bin/sh`` unless a
test says otherwise, so nothing depends on the shell of whoever runs the
suite. The assertions are about the things a terminal is for: being a
tty, having a size, turning control characters into signals, job
control, an exit status, and hanging up.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import sys
import time
from pathlib import Path

import httpx
import pytest

from client.rush_executor import submission_execute
from client import rush_pty
from client.rush_pty import PtySession, shell_argv, shell_find, shell_usable
from tests.processes import process_awaitGone, process_isGone

CTRL_C = b"\x03"
CTRL_D = b"\x04"
CTRL_Z = b"\x1a"
CTRL_BACKSLASH = b"\x1c"


def host(
    live,
    executorId: str = "exec-1",
    baseDir: str = ".",
    clamp: bool = False,
    turns: int = 1,
    pollSeconds: float = 20.0,
):
    """Attach a current executor and serve ``turns`` submissions, sessions included."""
    live.attach(executorId, protocol=3)

    def execute(client: httpx.Client, submission: dict) -> None:
        with live.client(35.0) as second:
            submission_execute(
                client,
                submission,
                baseDir,
                30,
                100_000,
                clamp=clamp,
                executorId=executorId,
                watchClient=second,
                heartbeatWaitSeconds=pollSeconds,
            )

    return live.serve(executorId, execute, protocol=3, turns=turns)


def test_session_is_a_real_terminal_of_the_size_asked_for(live_server) -> None:
    """The far side has a tty, of the rows and columns the submitter sent, and TERM."""
    turn = host(live_server)
    session = live_server.session_open(rows=30, cols=100, term="vt100")
    session.send(b"tty; stty size; echo TERM=$TERM; echo SUM=$((40+2))\n")
    session.expect(r"/dev/(pts/\d+|ttys?\d+)")
    session.expect(r"30 100")
    session.expect(r"TERM=vt100")
    session.expect(r"SUM=42")
    session.send(b"exit\n")
    assert session.finish()["returncode"] == 0
    turn.join(10.0)
    assert not turn.is_alive()


def test_resize_changes_the_window_and_signals_the_foreground_program(
    live_server, tmp_path: Path
) -> None:
    """A resize reaches the terminal, and the program in front gets SIGWINCH."""
    watcher = tmp_path / "watcher.py"
    watcher.write_text(
        "import os, signal, sys\n"
        "def changed(*_):\n"
        "    size = os.get_terminal_size()\n"
        "    print(f'WINCH {size.lines}x{size.columns}', flush=True)\n"
        "signal.signal(signal.SIGWINCH, changed)\n"
        "print('READY', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    turn = host(live_server)
    session = live_server.session_open(command=f"{sys.executable} {watcher}", rows=24, cols=80)
    session.expect(r"READY")
    session.resize(40, 120)
    session.expect(r"WINCH 40x120")
    session.resize(10, 20)
    session.expect(r"WINCH 10x20")
    session.send(b"\n")
    assert session.finish()["returncode"] == 0
    turn.join(10.0)


def test_ctrl_c_interrupts_the_foreground_command_not_the_shell(live_server) -> None:
    """0x03 is only a byte on the way; the far terminal makes it SIGINT for the foreground."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"sleep 100\n")
    time.sleep(0.5)
    session.send(CTRL_C)
    # An interrupt flushes the terminal's pending input; type on once it has.
    time.sleep(0.5)
    session.send(b"echo RC=$?\n")
    session.expect(r"RC=130")
    session.send(b"exit 0\n")
    assert session.finish()["returncode"] == 0
    turn.join(10.0)


def test_ctrl_backslash_quits_the_foreground_command(live_server) -> None:
    """0x1c becomes SIGQUIT for the foreground."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"sleep 100\n")
    time.sleep(0.5)
    session.send(CTRL_BACKSLASH)
    # An interrupt flushes the terminal's pending input; type on once it has.
    time.sleep(0.5)
    session.send(b"echo RC=$?\n")
    session.expect(r"RC=131")
    session.send(b"exit 0\n")
    session.finish()
    turn.join(10.0)


def test_ctrl_z_suspends_the_foreground_command_under_job_control(live_server) -> None:
    """0x1a stops the job and the shell takes the terminal back: job control is real."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"sleep 100\n")
    time.sleep(0.5)
    session.send(CTRL_Z)
    session.expect(r"(?i)stopped")
    session.send(b"jobs\n")
    session.expect(r"(?i)\[1\].*stopped.*sleep 100")
    # SIGKILL, since a stopped job does not act on SIGTERM until it is continued,
    # and a shell with a stopped job left declines to exit.
    session.send(b"kill -KILL %1; wait; echo KILLED\n")
    session.expect(r"KILLED\r\n")
    # Shells differ on whether a first "exit" is honoured just after a job was
    # stopped, so the session is closed from this side: the test is about ^Z.
    session.post("hangup")
    session.finish()
    turn.join(10.0)


def test_ctrl_d_at_the_prompt_ends_the_shell(live_server) -> None:
    """End of file on a terminal is a byte too, and the shell exits on it."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"echo UP=$((1+1))\n")
    session.expect(r"UP=2")
    session.send(CTRL_D)
    assert session.finish()["returncode"] == 0
    turn.join(10.0)


def test_exit_status_comes_back(live_server) -> None:
    """The far shell's status closes the stream, whatever it is."""
    turn = host(live_server, turns=2)
    session = live_server.session_open()
    session.send(b"exit 7\n")
    assert session.finish() == {"type": "exit", "returncode": 7, "signal": None, "errors": []}
    killed = live_server.session_open(command="kill -TERM $$")
    assert killed.finish() == {"type": "exit", "returncode": 143, "signal": 15, "errors": []}
    turn.join(10.0)


def test_hangup_closes_the_terminal_and_what_runs_in_it(live_server) -> None:
    """A hangup from the submitter ends the shell and its foreground program."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"echo SHELL=$$; sh -c 'echo FG=$$; exec sleep 300'\n")
    shellPid = int(session.expect(r"SHELL=(\d+)").group(1))
    foregroundPid = int(session.expect(r"FG=(\d+)").group(1))
    assert not process_isGone(shellPid) and not process_isGone(foregroundPid)
    reply = session.post("hangup")
    assert reply.status_code == 202 and reply.json() == {"status": "cancelling"}
    final = session.finish()
    assert final["type"] == "exit" and final["signal"] is not None
    assert process_awaitGone(shellPid) and process_awaitGone(foregroundPid)
    turn.join(10.0)
    assert not turn.is_alive()
    with live_server.client() as client:
        assert client.get("/rush/executor").json()["busy"] is False


def test_submitter_going_away_is_a_hangup(live_server) -> None:
    """Closing the output stream, with no hangup sent, ends the far shell as well."""
    turn = host(live_server)
    timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    seen = b""
    with live_server.client(timeout) as client, live_server.client() as other:
        with client.stream("POST", "/rush/sessions", json={"command": "/bin/sh"}) as response:
            sessionId = response.headers["X-Rush-Session-Id"]
            typed = base64.b64encode(b"echo SHELL=$$\n").decode("ascii")
            other.post(f"/rush/sessions/{sessionId}/input", json={"data": typed})
            for line in response.iter_lines():
                seen += base64.b64decode(json.loads(line).get("data", ""))
                found = re.search(rb"SHELL=(\d+)", seen)
                if found:
                    break
        # Leaving the block closed the stream, mid-session, with nothing said.
    shellPid = int(found.group(1))
    assert process_awaitGone(shellPid, limit=10.0)
    turn.join(10.0)
    assert not turn.is_alive()
    assert sessionId not in live_server.rushStore._records


def test_session_lost_by_the_server_closes_the_terminal(live_server) -> None:
    """When the server no longer holds the session, the executor hangs it up."""
    turn = host(live_server, pollSeconds=0.5)
    session = live_server.session_open()
    session.send(b"echo SHELL=$$\n")
    shellPid = int(session.expect(r"SHELL=(\d+)").group(1))
    # What a server restart does to a session: the record is gone. The
    # executor's next events poll meets a 410.
    del live_server.rushStore._records[session.sessionId]
    assert process_awaitGone(shellPid, limit=10.0)
    turn.join(10.0)
    assert not turn.is_alive()


def test_a_repl_works_in_a_session(live_server) -> None:
    """An interpreter that wants a terminal gets one: Python's own prompt."""
    turn = host(live_server)
    session = live_server.session_open(command=f"{sys.executable} -q", term="dumb")
    session.expect(r">>> ")
    session.send(b"print(6 * 7)\n")
    session.expect(r"42")
    session.send(b"import sys; sys.stdout.isatty()\n")
    session.expect(r"True")
    session.send(b"raise SystemExit(3)\n")
    assert session.finish()["returncode"] == 3
    turn.join(10.0)


def editor_command() -> str | None:
    """Pick a full-screen editor to test with, started without the user's configuration.

    Returns:
        A command line, or None when the machine has no such editor.
    """
    for program in ("vim", "nvim"):
        if shutil.which(program):
            return f"{program} -u NONE -i NONE -n note.txt"
    return "vi note.txt" if shutil.which("vi") else None


@pytest.mark.skipif(editor_command() is None, reason="no vi-like editor on this machine")
def test_a_full_screen_editor_works_in_a_session(live_server, tmp_path: Path) -> None:
    """An editor opens, takes keys, writes the file, and exits 0: the case that started all this."""
    target = tmp_path / "note.txt"
    turn = host(live_server, baseDir=str(tmp_path))
    session = live_server.session_open(command=editor_command(), rows=24, cols=80, term="xterm")
    # A full-screen program switches to the alternate screen before it reads a key.
    session.expect(r"\x1b\[", limit=15.0)
    time.sleep(1.0)
    session.send(b"ihello from vi")
    # The editor echoes what is typed by drawing it: the keys arrived and were understood.
    session.expect(r"hello from vi", limit=15.0)
    session.send(b"\x1b")
    time.sleep(0.5)
    session.send(b":wq\r")
    assert session.finish(20.0)["returncode"] == 0
    assert target.read_text() == "hello from vi\n"
    turn.join(10.0)


def test_long_running_command_interrupted_midway(live_server) -> None:
    """A command that prints as it goes is seen live, then stopped with Ctrl-C."""
    turn = host(live_server)
    session = live_server.session_open()
    session.send(b"i=0; while true; do i=$((i+1)); echo TICK$i; sleep 0.2; done\n")
    session.expect(r"TICK3")
    assert not session.done.is_set()
    session.send(CTRL_C)
    # An interrupt flushes the terminal's pending input; type on once it has.
    time.sleep(0.5)
    session.send(b"echo STOPPED-AT-PROMPT\n")
    session.expect(r"STOPPED-AT-PROMPT")
    session.send(b"exit 0\n")
    assert session.finish()["returncode"] == 0
    turn.join(10.0)


def test_session_keeps_the_executor_busy_and_attached(live_server) -> None:
    """A session occupies its executor like a command, and holds its presence with no heartbeat."""
    live_server.rushStore.presenceWindowSeconds = 1.0
    turn = host(live_server, pollSeconds=0.3)
    session = live_server.session_open()
    session.send(b"echo UP\n")
    session.expect(r"UP")
    time.sleep(2.2)
    with live_server.client() as client:
        status = client.get("/rush/executor").json()
        assert status["attached"] is True and status["busy"] is True
        assert status["submissionId"] == session.sessionId and status["protocol"] == 3
        refused = client.post("/rush", json={"command": "ls"})
        assert refused.status_code == 409
        assert f"busy with terminal session {session.sessionId}" in refused.json()["detail"]
    assert not session.done.is_set()
    session.send(b"exit 0\n")
    session.finish()
    turn.join(10.0)


def test_session_obeys_the_executors_directory_rules(live_server, tmp_path: Path) -> None:
    """Clamp and a missing directory refuse a session as they refuse a command."""
    (tmp_path / "inside").mkdir()
    turn = host(live_server, baseDir=str(tmp_path), clamp=True, turns=3)
    escaped = live_server.session_open(cwd="/etc").finish()
    assert escaped["returncode"] is None and escaped["errors"] == ["Working directory escapes base."]
    missing = live_server.session_open(cwd="nowhere").finish()
    assert missing["errors"] == [f"No such directory: {tmp_path / 'nowhere'}"]
    inside = live_server.session_open(command="pwd", cwd="inside")
    inside.expect(str(tmp_path / "inside"))
    assert inside.finish()["returncode"] == 0
    turn.join(10.0)


def test_shell_argv_uses_the_users_shell(monkeypatch) -> None:
    """No command means an interactive shell; a command is run by that shell."""
    monkeypatch.setattr(rush_pty, "shell_find", lambda: "/bin/zsh")
    assert shell_argv("") == ["/bin/zsh", "-i"]
    assert shell_argv("vi x") == ["/bin/zsh", "-c", "vi x"]


def shell_make(directory: Path, name: str, executable: bool = True) -> str:
    """Create a stand-in shell file and return its path."""
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755 if executable else 0o644)
    return str(path)


def test_shell_find_prefers_the_environment(tmp_path: Path, monkeypatch) -> None:
    """A usable SHELL wins over the account's login shell."""
    fromEnv = shell_make(tmp_path, "envshell")
    monkeypatch.setenv("SHELL", fromEnv)
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: shell_make(tmp_path, "loginshell"))
    assert shell_find() == fromEnv


def test_shell_find_uses_the_login_shell_when_the_environment_has_none(
    tmp_path: Path, monkeypatch
) -> None:
    """A daemon started without SHELL gets the account's login shell, as sshd gives."""
    fromLogin = shell_make(tmp_path, "loginshell")
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: fromLogin)
    assert shell_find() == fromLogin


def test_shell_find_skips_a_shell_that_is_not_there(tmp_path: Path, monkeypatch) -> None:
    """A SHELL naming a missing or non-executable file is passed over."""
    fromLogin = shell_make(tmp_path, "loginshell")
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: fromLogin)
    monkeypatch.setenv("SHELL", str(tmp_path / "gone"))
    assert shell_find() == fromLogin
    monkeypatch.setenv("SHELL", shell_make(tmp_path, "notexec", executable=False))
    assert shell_find() == fromLogin


def test_shell_find_prefers_bash_to_sh_for_an_account_that_refuses_logins(
    tmp_path: Path, monkeypatch
) -> None:
    """A service account with nologin still gets bash when bash is installed."""
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: shell_make(tmp_path, "nologin"))
    bash = shell_make(tmp_path, "bash")
    monkeypatch.setattr(rush_pty.shutil, "which", lambda name: bash if name == "bash" else None)
    assert shell_find() == bash


def test_shell_find_falls_back_to_sh(tmp_path: Path, monkeypatch) -> None:
    """With nothing better on the machine the shell is /bin/sh."""
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: "")
    monkeypatch.setattr(rush_pty.shutil, "which", lambda name: None)
    assert shell_find() == "/bin/sh"


def test_shell_usable_refuses_login_placeholders(tmp_path: Path) -> None:
    """nologin and false are not shells to work in, even when executable."""
    assert not shell_usable(shell_make(tmp_path, "nologin"))
    assert not shell_usable(shell_make(tmp_path, "false"))
    assert not shell_usable("")
    assert shell_usable(shell_make(tmp_path, "zsh"))


def test_login_shell_is_read_from_the_password_database(monkeypatch) -> None:
    """The login shell is the account's own entry, and absent when there is no entry."""
    assert rush_pty.loginShell_read() == rush_pty.pwd.getpwuid(rush_pty.os.getuid()).pw_shell

    def entry_missing(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(rush_pty.pwd, "getpwuid", entry_missing)
    assert rush_pty.loginShell_read() == ""


def test_a_session_without_shell_in_the_environment_runs_the_login_shell(
    tmp_path: Path, monkeypatch
) -> None:
    """End to end: SHELL unset, the terminal runs the chosen shell and exports it as SHELL."""
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(rush_pty, "loginShell_read", lambda: "/bin/sh")
    session = PtySession(shell_argv("echo SHELL_IS=$SHELL"), cwd=str(tmp_path), rows=24, cols=80)
    seen = b""
    while chunk := session.read():
        seen += chunk
    session.wait()
    assert b"SHELL_IS=/bin/sh" in seen


def test_pty_session_reports_a_program_that_cannot_start(tmp_path: Path) -> None:
    """A program that does not exist ends the terminal at once, with the shell's 127-style failure."""
    session = PtySession(["no_such_program_musings"], cwd=str(tmp_path), rows=24, cols=80)
    while session.read():
        pass
    assert session.wait() != 0
    session.hangup()
