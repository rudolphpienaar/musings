"""Terminal sessions for the rush executor: a shell in a pseudo-terminal.

A session is what makes rush a terminal and not only a prompt. The
executor allocates a pseudo-terminal (PTY), runs a shell with that PTY
as its controlling terminal, and relays bytes: what the shell and its
programs write goes up to the server, and what the submitter types
comes down and is written to the PTY as if typed there. Nothing is
interpreted on the way. Ctrl-C arrives as the byte 0x03, and it is the
PTY's line discipline, on this machine, that turns it into SIGINT for
whatever is in the foreground; the same holds for Ctrl-Z, Ctrl-\\ and
the end-of-file of Ctrl-D. That is why an editor, a pager and a REPL
work: they are talking to a real terminal.

The shell is started as the leader of a new session, with the PTY as
its controlling terminal. Closing the PTY is therefore a hangup: the
kernel sends SIGHUP to the session, and whatever is still alive after
a grace period is killed as a group.

Key components:
    - PtySession: one shell in one PTY; write, resize, hangup, wait.
    - session_serve: relay a claimed session until it ends.

Typical usage:
    session = PtySession(["/bin/sh", "-i"], cwd="/work", rows=24, cols=80)
    session.write(b"echo hi\\n")
    session.read()          # b"echo hi\\r\\nhi\\r\\n$ " in pieces
    session.hangup()

Dependencies:
    Standard library, on a POSIX system with pseudo-terminals. The
    relay speaks to the musings server through an ``httpx.Client``.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import pwd
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx

READ_SIZE = 65536
EVENTS_WAIT_SECONDS = 20.0
UPLOAD_KEEPALIVE_SECONDS = 10.0
STREAM_FAILURE_LIMIT = 3
HANGUP_GRACE_SECONDS = 2.0
RETRY_SECONDS = 1.0
# How long the server may stay unreachable before the session is given up:
# nobody can be at a terminal whose every byte has failed to travel for this long.
UNREACHABLE_LIMIT_SECONDS = 120.0
EXIT_CANNOT_START = 127
FALLBACK_SHELL = "/bin/sh"
REFUSING_SHELLS = frozenset({"nologin", "false"})

# Run in the child between fork and exec, by a fresh interpreter and not by
# this process: make the PTY, already on its standard streams, the controlling
# terminal of its new session, then become the program asked for.
CONTROLLING_TTY_EXEC = (
    "import fcntl, os, sys, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


def shell_usable(path: str) -> bool:
    """Say whether a path names a shell a person can work in.

    Args:
        path: Candidate shell, as an absolute path; may be empty.

    Returns:
        True when the path is an executable file and is not one of the
        placeholders an account is given to refuse logins.
    """
    if not path or Path(path).name in REFUSING_SHELLS:
        return False
    return os.path.isfile(path) and os.access(path, os.X_OK)


def loginShell_read() -> str:
    """Read the running account's login shell from the password database.

    Returns:
        The shell field of the account's entry, or "" when the account
        has no entry, as a numeric uid in a container may not.
    """
    try:
        return pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        return ""


def shell_find() -> str:
    """Choose the shell a session's terminal runs.

    The order is the one a login follows, with a step added for a daemon
    started with a bare environment: ``SHELL`` when it names a usable
    shell; else the account's login shell from the password database, as
    ``sshd`` uses; else ``bash`` if it is on the path, because a person
    typing at the terminal wants line editing and history; else
    ``/bin/sh``, which POSIX guarantees.

    Returns:
        Absolute path of the shell to run.
    """
    for candidate in (os.environ.get("SHELL", ""), loginShell_read(), shutil.which("bash") or ""):
        if shell_usable(candidate):
            return candidate
    return FALLBACK_SHELL


def shell_argv(command: str) -> list[str]:
    """Decide what runs in a session's terminal.

    Args:
        command: The submitter's command, or empty for a shell.

    Returns:
        The shell chosen by ``shell_find``, interactive, or that shell
        running the command.
    """
    shell = shell_find()
    return [shell, "-c", command] if command else [shell, "-i"]


def winsize_set(fd: int, rows: int, cols: int) -> None:
    """Set a terminal's window size.

    On the controlling side of a PTY this also makes the kernel send
    SIGWINCH to the foreground process group, which is how a program
    learns its window changed.

    Args:
        fd: Either side of the PTY.
        rows: Height in character cells.
        cols: Width in character cells.
    """
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PtySession:
    """One program running in one pseudo-terminal.

    Attributes:
        process: The program, leader of its own session.
        masterFd: The controlling side of the PTY.

    Example:
        >>> session = PtySession(["/bin/sh", "-c", "echo hi"], cwd=".", rows=24, cols=80)
        >>> session.read()
        b'hi\\r\\n'
        >>> session.wait()
        0
    """

    def __init__(
        self, argv: list[str], cwd: str, rows: int, cols: int, term: str = "xterm-256color"
    ) -> None:
        """Start the program in a new PTY of the given size.

        The window size is set before the program starts, so its first
        look at the terminal is already right.

        Args:
            argv: Program and arguments.
            cwd: Directory to start in.
            rows: Terminal height.
            cols: Terminal width.
            term: Terminal type, exported as ``TERM``.

        Raises:
            OSError: When no PTY can be allocated or the program
                cannot be started.
        """
        self.masterFd, slaveFd = os.openpty()
        # Closing a descriptor does not wake a thread blocked reading it, so
        # the reader waits on this pipe as well, and a close writes to it.
        self._wakeRead, self._wakeWrite = os.pipe()
        self._closeLock = threading.Lock()
        self._closeAsked = threading.Event()
        self._isClosed = False
        try:
            winsize_set(slaveFd, rows, cols)
            environment = dict(os.environ)
            environment["TERM"] = term
            # Programs that start a shell of their own (an editor's shell
            # escape, tmux) read SHELL, so it must name the one chosen here.
            environment["SHELL"] = shell_find()
            self.process = subprocess.Popen(
                [sys.executable, "-c", CONTROLLING_TTY_EXEC, *argv],
                stdin=slaveFd,
                stdout=slaveFd,
                stderr=slaveFd,
                cwd=cwd,
                env=environment,
                start_new_session=True,
                close_fds=True,
            )
        except BaseException:
            for fd in (self.masterFd, self._wakeRead, self._wakeWrite):
                os.close(fd)
            raise
        finally:
            # The child holds its own copy; ours would keep the PTY open
            # after the child exits and hide the end of its output.
            os.close(slaveFd)

    def read(self, timeout: float | None = None) -> bytes | None:
        """Read what the terminal has produced, waiting for some.

        Args:
            timeout: Seconds to wait before giving up; None waits for as
                long as it takes.

        Returns:
            At least one byte; ``b""`` when the terminal has closed, because
            every process that had it open has exited or let go, or
            ``close`` was called on this side; None when ``timeout``
            passed with the terminal open and silent.
        """
        if self._closeAsked.is_set():
            return b""
        try:
            ready, _, _ = select.select([self.masterFd, self._wakeRead], [], [], timeout)
            if not ready:
                return None
            if self._wakeRead in ready or self._closeAsked.is_set():
                return b""
            return os.read(self.masterFd, READ_SIZE)
        except (OSError, ValueError):
            # Linux reports the far side closing as EIO, not end of file.
            return b""

    def write(self, data: bytes) -> None:
        """Write bytes to the terminal as if typed.

        Args:
            data: Keystrokes, control characters included.
        """
        view = memoryview(data)
        while view and not self._closeAsked.is_set():
            try:
                written = os.write(self.masterFd, view)
            except OSError:
                return
            view = view[written:]

    def resize(self, rows: int, cols: int) -> None:
        """Change the terminal's window size, signalling the foreground program.

        Args:
            rows: New height.
            cols: New width.
        """
        if self._closeAsked.is_set():
            return
        with contextlib.suppress(OSError):
            winsize_set(self.masterFd, rows, cols)

    def close(self) -> None:
        """Ask for the terminal to be closed, from any thread.

        This only wakes a ``read`` in progress and makes every later
        one return empty. The thread that reads is the one that then
        calls ``hangup``, which closes the descriptor for real; closing
        it here, under a reader, would leave that reader blocked.
        """
        self._closeAsked.set()
        with contextlib.suppress(OSError):
            os.write(self._wakeWrite, b"x")

    def master_close(self) -> None:
        """Close the controlling side of the PTY, once.

        This is the hangup itself: the kernel sends SIGHUP to the
        session whose controlling terminal it was.
        """
        self._closeAsked.set()
        with self._closeLock:
            if not self._isClosed:
                self._isClosed = True
                for fd in (self.masterFd, self._wakeRead, self._wakeWrite):
                    with contextlib.suppress(OSError):
                        os.close(fd)

    def hangup(self, grace: float = HANGUP_GRACE_SECONDS) -> None:
        """End the session: hang up the terminal, then kill what did not leave.

        Call it from the thread that reads the terminal, or when no
        thread does.

        Args:
            grace: Seconds the session's processes get to act on SIGHUP.
        """
        self.master_close()
        for signalNumber in (signal.SIGHUP, signal.SIGKILL):
            try:
                self.process.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                # The program leads its session, so its pid is its group's id.
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.process.pid, signalNumber)
        self.process.wait()

    def wait(self) -> int:
        """Wait for the program to exit.

        Returns:
            Its exit status; negative, the number of the signal that
            ended it, as ``subprocess`` reports it.
        """
        return self.process.wait()


class SessionRelay:
    """Carry one session's bytes between its PTY and the server.

    Two directions, two threads. The calling thread long-polls the
    server for events and applies them to the terminal. A second
    thread reads the terminal and posts what it produces, and when the
    terminal closes it posts the exit status, which is what ends the
    session on the server and releases the events poll.

    Attributes:
        sessionId: The session being served.
    """

    def __init__(
        self,
        client: httpx.Client,
        outputClient: httpx.Client,
        executorId: str,
        sessionId: str,
        session: PtySession,
        eventsWaitSeconds: float = EVENTS_WAIT_SECONDS,
        streams: bool = False,
    ) -> None:
        """Bind a running session to the server.

        Args:
            client: Authenticated client for the events poll, with a
                read timeout longer than ``eventsWaitSeconds``.
            outputClient: Authenticated client used by the output
                thread alone.
            executorId: This executor's identifier.
            sessionId: The session's identifier.
            session: The running terminal.
            eventsWaitSeconds: How long each events poll parks.
            streams: Whether the server offers the streamed session
                routes. With them the relay holds one long-lived request
                in each direction, and goes back to a request per piece
                only if a stream cannot be kept open.
        """
        self._streams = streams
        self._lastSeq = 0
        self._client = client
        self._outputClient = outputClient
        self._executorId = executorId
        self.sessionId = sessionId
        self._session = session
        self._eventsWaitSeconds = eventsWaitSeconds
        self._ended = threading.Event()
        self._gone = threading.Event()

    def output_pump(self) -> None:
        """Post terminal output until the terminal closes, then the exit status.

        Output is posted in the order read, one request at a time, so
        it reaches the submitter in order. While a post is in flight
        more output gathers in the PTY, and the next read takes it all:
        the batching is the network's own pace.
        """
        if self._streams and self.output_stream():
            self._ended.set()
            return
        try:
            while True:
                data = self._session.read()
                if not data:
                    break
                if not self.output_post(data):
                    break
        finally:
            # The terminal is closed or nobody is listening: either way end
            # what runs in it, so that the status below is its final one.
            self._session.hangup()
            returncode = self._session.wait()
            self.exit_post(returncode)
            self._ended.set()

    def output_lines(self) -> Iterator[bytes]:
        """Yield the streamed body: output as it is read, then the exit line.

        A silent terminal yields an empty line every
        ``UPLOAD_KEEPALIVE_SECONDS``, so that a proxy on the way does not
        take a quiet session for a dead connection.

        Yields:
            JSON lines, each ending in a newline.
        """
        while True:
            data = self._session.read(UPLOAD_KEEPALIVE_SECONDS)
            if data is None:
                yield b"\n"
                continue
            if not data:
                break
            yield json.dumps({"data": base64.b64encode(data).decode("ascii")}).encode() + b"\n"
        self._session.hangup()
        returncode = self._session.wait()
        ended = {
            "returncode": returncode if returncode >= 0 else 128 - returncode,
            "signal": -returncode if returncode < 0 else None,
        }
        yield json.dumps({"exit": ended}).encode() + b"\n"

    def output_stream(self) -> bool:
        """Send the whole of the terminal's output, and its exit, as one streamed request.

        Returns:
            True when the body was delivered to its end, exit included, or
            the server said the session is gone: either way the output
            side is finished. False when the stream broke or was refused
            before that, in which case the terminal is still to be
            served and the caller carries on with a request per piece.
            Output in flight when a stream breaks is not sent again,
            since it cannot be known whether it arrived.
        """
        try:
            response = self._outputClient.post(
                f"/rush/sessions/{self.sessionId}/output/stream", content=self.output_lines()
            )
        except httpx.HTTPError as error:
            print(f"Session output stream lost, using requests: {error}", file=sys.stderr)
            return False
        if response.status_code == 404:
            self._gone.set()
            self._session.hangup()
            return True
        if response.status_code >= 400:
            print(f"Session output stream refused: {response.status_code}", file=sys.stderr)
            return False
        return bool(response.json().get("exited"))

    def events_stream(self) -> bool:
        """Receive events on a long-lived response until the session ends.

        A stream that breaks is reopened from the last event received, so
        nothing is applied twice and nothing in the server's tail is
        missed. ``STREAM_FAILURE_LIMIT`` failures in a row, with no line
        received between them, give the stream up.

        Returns:
            True when the session is over. False when the stream could
            not be kept open and the caller should long-poll instead.
        """
        failures = 0
        while not self._ended.is_set():
            try:
                with self._client.stream(
                    "GET",
                    f"/rush/sessions/{self.sessionId}/events/stream",
                    params={"executorId": self._executorId, "after": self._lastSeq},
                ) as response:
                    if response.status_code in (404, 409, 410):
                        self._gone.set()
                        return True
                    if response.status_code >= 400:
                        failures += 1
                    else:
                        for line in response.iter_lines():
                            if not line:
                                continue
                            failures = 0
                            event = json.loads(line)
                            if event["type"] == "end":
                                self._gone.set()
                                return True
                            if event["type"] == "keepalive":
                                if self._ended.is_set():
                                    return True
                                continue
                            self._lastSeq = event["seq"]
                            self.event_apply(event)
                        # The response ended without an ``end`` line: it was cut.
                        failures += 1
            except (httpx.HTTPError, ValueError) as error:
                failures += 1
                print(f"Session events stream interrupted: {error}", file=sys.stderr)
            if failures >= STREAM_FAILURE_LIMIT:
                print("Session events stream given up, using requests.", file=sys.stderr)
                return False
            if failures:
                self._ended.wait(min(RETRY_SECONDS, 0.2 * failures))
        return True

    def output_post(self, data: bytes) -> bool:
        """Post one piece of terminal output, retrying while the server is away.

        Args:
            data: Bytes the terminal produced.

        Returns:
            False when the session is gone from the server or the
            server stayed unreachable too long: stop reading.
        """
        payload = {"data": base64.b64encode(data).decode("ascii")}
        deadline = time.monotonic() + UNREACHABLE_LIMIT_SECONDS
        while True:
            try:
                response = self._outputClient.post(
                    f"/rush/sessions/{self.sessionId}/output", json=payload
                )
                if response.status_code == 404:
                    self._gone.set()
                    return False
                response.raise_for_status()
                return True
            except httpx.HTTPError as error:
                if time.monotonic() >= deadline:
                    print(f"Session output undeliverable: {error}", file=sys.stderr)
                    return False
                time.sleep(RETRY_SECONDS)

    def exit_post(self, returncode: int) -> None:
        """Tell the server how the terminal ended; a vanished session is settled.

        Args:
            returncode: The program's status as ``subprocess`` reports it.
        """
        ended = {
            "returncode": returncode if returncode >= 0 else 128 - returncode,
            "signal": -returncode if returncode < 0 else None,
        }
        try:
            response = self._outputClient.post(f"/rush/sessions/{self.sessionId}/exit", json=ended)
            if response.status_code != 404:
                response.raise_for_status()
        except httpx.HTTPError as error:
            print(f"Session exit undeliverable: {error}", file=sys.stderr)

    def event_apply(self, event: dict) -> None:
        """Apply one event from the submitter to the terminal.

        Args:
            event: An ``input``, ``resize`` or ``hangup`` event.
        """
        if event["type"] == "input":
            self._session.write(base64.b64decode(event["data"]))
        elif event["type"] == "resize":
            self._session.resize(event["rows"], event["cols"])
        elif event["type"] == "hangup":
            # This wakes the output pump out of its read, and the pump does
            # the rest: close the PTY, kill what lingers, post the exit.
            self._session.close()

    def run(self) -> None:
        """Serve the session until its terminal has closed and its exit is posted."""
        pump = threading.Thread(target=self.output_pump, daemon=True)
        pump.start()
        unreachableSince: float | None = None
        try:
            if self._streams and self.events_stream():
                return
            while not self._ended.is_set():
                try:
                    response = self._client.get(
                        f"/rush/sessions/{self.sessionId}/events",
                        params={"executorId": self._executorId, "wait": self._eventsWaitSeconds},
                    )
                except httpx.HTTPError as error:
                    now = time.monotonic()
                    unreachableSince = unreachableSince or now
                    if now - unreachableSince >= UNREACHABLE_LIMIT_SECONDS:
                        print(f"Session abandoned, server unreachable: {error}", file=sys.stderr)
                        break
                    self._ended.wait(RETRY_SECONDS)
                    continue
                unreachableSince = None
                if response.status_code in (404, 409, 410):
                    # Ended, or no longer ours: nobody is at this terminal.
                    self._gone.set()
                    break
                if response.status_code >= 400:
                    print(f"Session events refused: {response.status_code}", file=sys.stderr)
                    self._ended.wait(RETRY_SECONDS)
                    continue
                for event in response.json().get("events", []):
                    self.event_apply(event)
        finally:
            self._session.close()
            pump.join()


def session_serve(
    client: httpx.Client,
    outputClient: httpx.Client,
    submission: dict,
    workDir: str | None,
    refusal: str | None,
    executorId: str,
    eventsWaitSeconds: float = EVENTS_WAIT_SECONDS,
) -> None:
    """Host one claimed terminal session from start to exit.

    Args:
        client: Authenticated client for the events poll.
        outputClient: Authenticated client for the output thread.
        submission: The claimed session (id, command, rows, cols, term).
        workDir: Directory the terminal starts in, already resolved and
            allowed by the executor's rules; None when refused.
        refusal: Why the directory was refused, or None.
        executorId: This executor's identifier.
        eventsWaitSeconds: How long each events poll parks.
    """
    sessionId = submission["submissionId"]
    session: PtySession | None = None
    if refusal is None and workDir is not None:
        try:
            session = PtySession(
                shell_argv(submission.get("command") or ""),
                cwd=workDir,
                rows=submission.get("rows") or 24,
                cols=submission.get("cols") or 80,
                term=submission.get("term") or "xterm-256color",
            )
        except OSError as error:
            refusal = f"cannot start a terminal: {error.strerror or error}"
    if session is None:
        response = client.post(
            f"/rush/sessions/{sessionId}/exit",
            json={"returncode": None, "errors": [refusal or "cannot start a terminal"]},
        )
        if response.status_code != 404:
            response.raise_for_status()
        return
    print(f"Session {sessionId} opened in {Path(workDir).resolve()}.", flush=True)
    relay = SessionRelay(
        client,
        outputClient,
        executorId,
        sessionId,
        session,
        eventsWaitSeconds,
        streams=bool(submission.get("streams")),
    )
    try:
        relay.run()
    except BaseException:
        # An interrupt of the executor must not leave a shell behind it. The
        # relay has already stopped its reader, so the hangup is safe here.
        session.hangup()
        raise
    print(f"Session {sessionId} closed.", flush=True)
