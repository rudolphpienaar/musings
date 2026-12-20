"""The rush client at a terminal: raw mode, the escape, resize, exit status, and the fallback.

``rush`` is run here as a real process inside a pseudo-terminal of its own,
which is what it has when a person runs it. The test plays the person:
it types into that terminal and reads the screen. The far side is a
current executor served in this process, hosting ``/bin/sh``.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path

import httpx

from client.rush_executor import submission_execute
from client.rush_pty import PtySession, winsize_set
from client.rush_tty import EscapeFilter, Filtered
from tests.conftest import TEST_TOKEN
from tests.legacy import rush_executor_v021 as legacy
from tests.processes import process_awaitGone

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_escape_filter_passes_ordinary_typing_through() -> None:
    """A tilde that is not first on a line is just a tilde."""
    keys = EscapeFilter()
    assert keys.feed(b"ls ~/x\r") == Filtered(b"ls ~/x\r")
    assert keys.feed(b"echo a~.b\r") == Filtered(b"echo a~.b\r")


def test_escape_filter_disconnects_on_tilde_dot_at_line_start() -> None:
    """``~.`` first on a line is the way out, whether typed at once or key by key."""
    assert EscapeFilter().feed(b"~.") == Filtered(b"", disconnect=True)
    keys = EscapeFilter()
    assert keys.feed(b"ls\r") == Filtered(b"ls\r")
    assert keys.feed(b"~") == Filtered(b"")
    assert keys.feed(b".") == Filtered(b"", disconnect=True)
    # What was typed before the escape in the same read is still sent.
    assert EscapeFilter().feed(b"ok\n~.") == Filtered(b"ok\n", disconnect=True)


def test_escape_filter_resolves_a_held_tilde() -> None:
    """``~~`` sends one tilde; ``~`` and another key sends both."""
    assert EscapeFilter().feed(b"~~") == Filtered(b"~")
    assert EscapeFilter().feed(b"~/bin\r") == Filtered(b"~/bin\r")
    keys = EscapeFilter()
    assert keys.feed(b"~") == Filtered(b"")
    assert keys.feed(b"x") == Filtered(b"~x")
    # After ~~ the line has started: a following dot is only a dot.
    assert EscapeFilter().feed(b"~~.") == Filtered(b"~.")


class Screen:
    """A local terminal with ``rush`` running in it, and what it has shown."""

    def __init__(self, live, tmp_path: Path, *arguments: str, rows: int = 24, cols: int = 80) -> None:
        environment = {
            "MUSINGS_URL": live.url,
            "MUSINGS_TOKEN": TEST_TOKEN,
            "PYTHONPATH": str(REPO_ROOT),
            "TERM": "xterm",
            # Keeps the prompt's saved history out of the real home directory.
            "XDG_STATE_HOME": str(tmp_path / "state"),
        }
        saved = {name: os.environ.get(name) for name in environment}
        cleared = {
            name: os.environ.pop(name)
            for name in list(os.environ)
            if name.startswith("MUSINGS_") and name not in environment
        }
        os.environ.update(environment)
        try:
            self.terminal = PtySession(
                [sys.executable, "-m", "client.rush", *arguments],
                cwd=str(tmp_path),
                rows=rows,
                cols=cols,
                term="xterm",
            )
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            os.environ.update(cleared)
        self.shown = bytearray()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while True:
            data = self.terminal.read()
            if not data:
                return
            self.shown.extend(data)

    def type(self, keys: bytes) -> None:
        self.terminal.write(keys)

    def prompt_await(self) -> None:
        """Wait for the far shell's first prompt, as a person would before typing."""
        self.expect(r"\$ $")

    def expect(self, pattern: str, limit: float = 15.0) -> re.Match:
        deadline = time.monotonic() + limit
        while True:
            text = self.shown.decode("utf-8", "replace")
            found = re.search(pattern, text)
            if found:
                return found
            assert time.monotonic() < deadline, f"no {pattern!r} on screen: {text!r}"
            time.sleep(0.02)

    def exit_status(self, limit: float = 15.0) -> int:
        deadline = time.monotonic() + limit
        while self.terminal.process.poll() is None:
            assert time.monotonic() < deadline, f"rush did not exit; screen: {bytes(self.shown)!r}"
            time.sleep(0.02)
        self._reader.join(5.0)
        status = self.terminal.process.returncode
        self.terminal.hangup()
        return status


def host(live, monkeypatch, executorId: str = "exec-1", name: str | None = None):
    """Serve one session as a current executor whose shell is ``/bin/sh``."""
    monkeypatch.setenv("SHELL", "/bin/sh")
    live.attach(executorId, protocol=3, name=name)

    def execute(client: httpx.Client, submission: dict) -> None:
        with live.client(35.0) as second:
            submission_execute(
                client, submission, ".", 30, 100_000, executorId=executorId, watchClient=second
            )

    return live.serve(executorId, execute, protocol=3, name=name)


def test_rush_tty_is_the_far_shell(live_server, monkeypatch, tmp_path) -> None:
    """Keys go across, output comes back, and rush exits with the far shell's status."""
    turn = host(live_server, monkeypatch)
    screen = Screen(live_server, tmp_path, "--tty", rows=31, cols=101)
    screen.prompt_await()
    screen.type(b"tty; stty size; echo SUM=$((40+2))\r")
    screen.expect(r"/dev/(pts/\d+|ttys?\d+)")
    # The far terminal has the size of the local one, sent when the session opened.
    screen.expect(r"31 101")
    screen.expect(r"SUM=42")
    screen.type(b"exit 5\r")
    assert screen.exit_status() == 5
    turn.join(10.0)
    assert not turn.is_alive()


def test_resizing_the_local_window_resizes_the_far_terminal(live_server, monkeypatch, tmp_path) -> None:
    """SIGWINCH here becomes a new window size there."""
    turn = host(live_server, monkeypatch)
    screen = Screen(live_server, tmp_path, "--tty", rows=24, cols=80)
    screen.prompt_await()
    screen.type(b"echo READY\r")
    screen.expect(r"READY\r\n")
    # What a terminal emulator does when its window is dragged: set the size,
    # and the kernel signals the program in front, which is rush.
    winsize_set(screen.terminal.masterFd, 43, 132)
    time.sleep(1.0)
    screen.type(b"stty size\r")
    screen.expect(r"43 132")
    screen.type(b"exit 0\r")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_ctrl_c_goes_to_the_far_side_and_rush_stays(live_server, monkeypatch, tmp_path) -> None:
    """In raw mode Ctrl-C is not rush's to act on: the far command is interrupted, rush lives."""
    turn = host(live_server, monkeypatch)
    screen = Screen(live_server, tmp_path, "--tty")
    screen.prompt_await()
    screen.type(b"sleep 100\r")
    time.sleep(0.8)
    screen.type(b"\x03")
    # An interrupt flushes the terminal's pending input, here as on any
    # terminal, so the next line is typed once the shell is back.
    screen.expect(r"\^C")
    time.sleep(0.5)
    screen.type(b"echo RC=$?\r")
    screen.expect(r"RC=130")
    assert screen.terminal.process.poll() is None
    screen.type(b"exit 0\r")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_tilde_dot_disconnects_and_hangs_up_the_far_shell(live_server, monkeypatch, tmp_path) -> None:
    """The local escape closes the session from this side, and the far shell goes with it."""
    turn = host(live_server, monkeypatch)
    screen = Screen(live_server, tmp_path, "--tty")
    screen.prompt_await()
    screen.type(b"echo SHELL=$$\r")
    shellPid = int(screen.expect(r"SHELL=(\d+)").group(1))
    screen.type(b"~.")
    assert screen.exit_status() == 255
    assert "disconnected" in screen.shown.decode("utf-8", "replace")
    assert process_awaitGone(shellPid, limit=10.0)
    turn.join(10.0)
    assert not turn.is_alive()


def test_rush_name_opens_the_session_on_that_executor(live_server, monkeypatch, tmp_path) -> None:
    """A named session is hosted by the named executor."""
    turn = host(live_server, monkeypatch, executorId="duet-1", name="duet")
    live_server.attach("muse-1", protocol=3, name="muse")
    screen = Screen(live_server, tmp_path, "--tty", "duet")
    screen.prompt_await()
    screen.type(b"echo HERE\r")
    screen.expect(r"HERE\r\n")
    record = next(iter(live_server.rushStore._records.values()))
    assert record.submission.target == "duet" and record.executorId == "duet-1"
    screen.type(b"exit 0\r")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_rush_falls_back_to_line_mode_on_an_executor_without_terminals(
    live_server, tmp_path
) -> None:
    """The 0.2.1 executor cannot host a terminal: rush says so and gives the line prompt."""
    live_server.attach("htch-runtime-1950")

    def execute(client: httpx.Client, submission: dict) -> None:
        assert submission.get("kind", "command") == "command"
        legacy.submission_execute(client, submission, str(tmp_path), 30, 100_000)

    turn = live_server.serve("htch-runtime-1950", execute, protocol=None, turns=2)
    screen = Screen(live_server, tmp_path, "--tty")
    screen.expect(r"cannot host a\s+terminal session \(protocol 1, needs 3\)")
    screen.expect(r"Using line mode\.")
    screen.expect(rf"rush:{re.escape(str(tmp_path))}\$ ")
    screen.type(b"echo line-$((1+1))\n")
    screen.expect(r"line-2")
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_rush_line_flag_keeps_line_mode_at_a_terminal(live_server, monkeypatch, tmp_path) -> None:
    """``--line`` is the old prompt on request, even where a session could be had."""
    live_server.attach("exec-1", protocol=3)

    def execute(client: httpx.Client, submission: dict) -> None:
        assert submission["kind"] == "command"
        submission_execute(client, submission, str(tmp_path), 30, 100_000, executorId="exec-1")

    turn = live_server.serve("exec-1", execute, protocol=3, turns=2)
    screen = Screen(live_server, tmp_path, "--line")
    screen.expect(rf"rush:{re.escape(str(tmp_path))}\$ ")
    screen.type(b"echo line-$((2+2))\n")
    screen.expect(r"line-4")
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_rush_with_nobody_attached_reports_and_does_not_touch_the_terminal(
    live_server, tmp_path
) -> None:
    """A refusal leaves the terminal as it was and falls to the line prompt's own report."""
    screen = Screen(live_server, tmp_path, "--tty")
    screen.expect(r"No executor attached")
    assert screen.exit_status() == 255


def prompt_awaitAfter(screen: Screen, marker: str, prompt: str) -> None:
    """Wait until a command has shown its marker and the local prompt is back.

    Keys typed while a command still runs go to that command's terminal,
    as they would at any shell, so a test types its next line only once
    the prompt has returned.
    """
    screen.expect(marker + r"[\s\S]*" + prompt)


def host_turns(live, monkeypatch, tmp_path: Path, turns: int, executorId: str = "exec-1"):
    """Serve several submissions, commands and sessions alike, from ``tmp_path``."""
    monkeypatch.setenv("SHELL", "/bin/sh")
    live.attach(executorId, protocol=3)
    kinds: list[str] = []

    def execute(client: httpx.Client, submission: dict) -> None:
        kinds.append(submission.get("kind", "command"))
        with live.client(35.0) as second:
            submission_execute(
                client,
                submission,
                str(tmp_path),
                30,
                100_000,
                executorId=executorId,
                watchClient=second,
            )

    return live.serve(executorId, execute, protocol=3, turns=turns), kinds


def test_rush_at_a_terminal_is_a_local_prompt_running_each_command_in_a_terminal(
    live_server, monkeypatch, tmp_path
) -> None:
    """The default: a local prompt, and every command gets a real terminal on the far side."""
    turn, kinds = host_turns(live_server, monkeypatch, tmp_path, turns=3)
    screen = Screen(live_server, tmp_path, rows=29, cols=97)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"tty; stty size\n")
    screen.expect(r"/dev/(pts/\d+|ttys?\d+)")
    # The command's terminal has the size of the local one.
    prompt_awaitAfter(screen, r"29 97", prompt)
    screen.type(b"echo SUM=$((40+2))\n")
    prompt_awaitAfter(screen, r"SUM=42", prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)
    # The first submission is the pwd probe; each typed command is a session.
    assert kinds == ["command", "session", "session"]


def test_hybrid_prompt_returns_after_each_command(live_server, monkeypatch, tmp_path) -> None:
    """When a command ends the local prompt is back, in the same directory."""
    turn, _ = host_turns(live_server, monkeypatch, tmp_path, turns=2)
    screen = Screen(live_server, tmp_path)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"echo first-done\n")
    screen.expect(r"first-done\r?\n(.|\r|\n)*" + prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_hybrid_commands_can_be_answered_while_they_run(
    live_server, monkeypatch, tmp_path
) -> None:
    """A program that asks a question gets the answer typed here, which line mode cannot do."""
    turn, _ = host_turns(live_server, monkeypatch, tmp_path, turns=2)
    screen = Screen(live_server, tmp_path)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"printf 'continue? '; read answer; echo GOT=$answer\n")
    screen.expect(r"continue\? ")
    screen.type(b"yes\r")
    prompt_awaitAfter(screen, r"GOT=yes", prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_hybrid_ctrl_c_interrupts_the_command_and_keeps_the_prompt(
    live_server, monkeypatch, tmp_path
) -> None:
    """Ctrl-C during a command is a real interrupt on the far side; rush stays at its prompt."""
    turn, _ = host_turns(live_server, monkeypatch, tmp_path, turns=3)
    screen = Screen(live_server, tmp_path)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"echo STARTED; sleep 300\n")
    screen.expect(r"STARTED")
    time.sleep(0.5)
    screen.type(b"\x03")
    screen.expect(r"STARTED(.|\r|\n)*" + prompt)
    screen.type(b"echo still-$((1+1))\n")
    prompt_awaitAfter(screen, r"still-2", prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)


def test_hybrid_cd_carries_from_one_command_to_the_next(
    live_server, monkeypatch, tmp_path
) -> None:
    """cd is tracked locally and each command's terminal starts in the tracked directory."""
    (tmp_path / "sub").mkdir()
    turn, kinds = host_turns(live_server, monkeypatch, tmp_path, turns=3)
    screen = Screen(live_server, tmp_path)
    screen.expect(rf"rush:{re.escape(str(tmp_path))}\$ ")
    screen.type(b"cd sub\n")
    screen.expect(rf"rush:{re.escape(str(tmp_path / 'sub'))}\$ ")
    screen.type(b"echo HERE=$(pwd)\n")
    prompt_awaitAfter(
        screen,
        rf"HERE={re.escape(str(tmp_path / 'sub'))}",
        rf"rush:{re.escape(str(tmp_path / 'sub'))}\$ ",
    )
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)
    assert kinds == ["command", "command", "session"]


def test_hybrid_falls_back_to_line_mode_on_an_executor_without_terminals(
    live_server, tmp_path
) -> None:
    """With a 0.2.1 executor the first command says why, runs in line mode, and so do the rest."""
    live_server.attach("htch-runtime-1950")

    def execute(client: httpx.Client, submission: dict) -> None:
        assert submission.get("kind", "command") == "command"
        legacy.submission_execute(client, submission, str(tmp_path), 30, 100_000)

    turn = live_server.serve("htch-runtime-1950", execute, protocol=None, turns=3)
    screen = Screen(live_server, tmp_path)
    screen.expect(rf"rush:{re.escape(str(tmp_path))}\$ ")
    screen.type(b"echo one-$((1+1))\n")
    screen.expect(r"cannot host a\s+terminal session \(protocol 1, needs 3\)")
    screen.expect(r"Using line mode\.")
    screen.expect(r"one-2")
    screen.type(b"echo two-$((2+2))\n")
    screen.expect(r"two-4")
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)
    assert bytes(screen.shown).count(b"Using line mode.") == 1


def test_hybrid_with_nobody_attached_stays_at_an_honest_prompt(live_server, tmp_path) -> None:
    """No executor: rush says so and waits at a prompt that admits it knows no directory."""
    screen = Screen(live_server, tmp_path)
    screen.expect(r"No executor attached")
    screen.expect(r"rush:\?\$ ")
    screen.type(b"quit\n")
    assert screen.exit_status() == 0


def test_tty_and_line_cannot_be_combined(live_server, tmp_path) -> None:
    """The two flags name different modes; asking for both is a usage error."""
    screen = Screen(live_server, tmp_path, "--tty", "--line")
    screen.expect(r"not allowed with argument")
    assert screen.exit_status() == 2


def test_hybrid_prompt_has_line_editing_ctrl_l_clears_the_screen(
    live_server, monkeypatch, tmp_path
) -> None:
    """Ctrl-L at the local prompt clears the screen and redraws the prompt, and is not sent on."""
    turn, kinds = host_turns(live_server, monkeypatch, tmp_path, turns=2)
    screen = Screen(live_server, tmp_path)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"\x0c")
    # Home and erase-display, as readline's clear-screen emits them for this terminal.
    screen.expect(r"\x1b\[H\x1b\[2?J[\s\S]*" + prompt)
    assert b"^L" not in bytes(screen.shown)
    screen.type(b"echo after-$((2+3))\n")
    prompt_awaitAfter(screen, r"after-5", prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)
    assert kinds == ["command", "session"]


def test_hybrid_prompt_recalls_the_previous_command_with_the_up_arrow(
    live_server, monkeypatch, tmp_path
) -> None:
    """Up-arrow brings back the last line, which shows the prompt keeps a history."""
    turn, kinds = host_turns(live_server, monkeypatch, tmp_path, turns=3)
    screen = Screen(live_server, tmp_path)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    screen.expect(prompt)
    screen.type(b"echo recall-$((20+1))\n")
    prompt_awaitAfter(screen, r"recall-21", prompt)
    screen.type(b"\x1b[A\n")
    screen.expect(r"recall-21[\s\S]*recall-21[\s\S]*" + prompt)
    screen.type(b"quit\n")
    assert screen.exit_status() == 0
    turn.join(10.0)
    assert kinds == ["command", "session", "session"]


def test_hybrid_history_survives_to_the_next_run(live_server, monkeypatch, tmp_path) -> None:
    """A command typed in one run is recalled with the up arrow in the next."""
    turn, _ = host_turns(live_server, monkeypatch, tmp_path, turns=4)
    prompt = rf"rush:{re.escape(str(tmp_path))}\$ "
    first = Screen(live_server, tmp_path)
    first.expect(prompt)
    first.type(b"echo saved-$((30+3))\n")
    prompt_awaitAfter(first, r"saved-33", prompt)
    first.type(b"quit\n")
    assert first.exit_status() == 0
    saved = tmp_path / "state" / "musings" / "rush.history"
    assert "echo saved-$((30+3))" in saved.read_text()
    assert saved.stat().st_mode & 0o777 == 0o600
    second = Screen(live_server, tmp_path)
    second.expect(prompt)
    # Up twice: the newest entry is the "quit" that ended the first run.
    second.type(b"\x1b[A\x1b[A\n")
    prompt_awaitAfter(second, r"saved-33", prompt)
    second.type(b"quit\n")
    assert second.exit_status() == 0
    turn.join(10.0)
