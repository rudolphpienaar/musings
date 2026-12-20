"""The terminal side of a rush session: this terminal, wired to a far one.

``rush`` at a terminal opens a session on the executor and becomes
transparent. The local terminal is put in raw mode, so every key is
read as bytes the moment it is pressed and nothing is echoed or acted
on here; those bytes are posted to the session, and what the far
terminal produces is written here unchanged. Ctrl-C, Ctrl-Z and Ctrl-D
therefore mean what they mean on the far side, because they are only
bytes on this one. The window size is sent when the session opens and
again whenever this window changes, and when the far shell exits, rush
exits with its status.

Since no key is local any more, one sequence is kept back as the way
out, the one ssh uses: ``~.`` typed at the start of a line closes the
session from this side, and ``~~`` sends a single ``~``.

Key components:
    - session_run: open a session and relay until it ends.
    - EscapeFilter: find ``~.`` in what is typed.
    - SessionUnsupported: raised when the far side has no terminals.

Typical usage:
    status = session_run(client, target="muse", clientBuild=transport_client)
    raise SystemExit(status)

Dependencies:
    Standard library on a POSIX terminal, and an ``httpx.Client`` for
    the musings server.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import select
import signal
import sys
import termios
import threading
import tty
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import httpx

SESSION_HEADER = "X-Rush-Session-Id"
UNSUPPORTED_STATUSES = (404, 405, 501)
REFUSAL_STATUSES = (409, 503)
EXIT_LOST = 255
READ_SIZE = 4096
DISCONNECT_GRACE_SECONDS = 3.0
ESCAPE = ord("~")
NEWLINES = (ord("\r"), ord("\n"))


class SessionUnsupported(Exception):
    """Raised when a terminal session cannot be had, and line mode can."""


@dataclass
class Filtered:
    """What an ``EscapeFilter`` made of some typed bytes.

    Attributes:
        data: Bytes to send to the far side.
        disconnect: True when the escape to close the session was typed.
    """

    data: bytes
    disconnect: bool = False


class EscapeFilter:
    """Watch typed bytes for the local escape, ``~.`` at the start of a line.

    A ``~`` typed first on a line is held back until the next key says
    what it was: ``.`` closes the session, ``~`` sends one ``~``, and
    anything else sends both keys as typed.

    Example:
        >>> keys = EscapeFilter()
        >>> keys.feed(b"ls ~\\r")
        Filtered(data=b'ls ~\\r', disconnect=False)
        >>> keys.feed(b"~")
        Filtered(data=b'', disconnect=False)
        >>> keys.feed(b".")
        Filtered(data=b'', disconnect=True)
    """

    def __init__(self) -> None:
        """Start at the beginning of a line, as a new session is."""
        self._atLineStart = True
        self._held = False

    def feed(self, data: bytes) -> Filtered:
        """Pass typed bytes through, holding back and resolving a leading ``~``.

        Args:
            data: Bytes read from the local terminal.

        Returns:
            What to send, and whether the session should be closed.
        """
        out = bytearray()
        for byte in data:
            if self._held:
                self._held = False
                if byte == ord("."):
                    return Filtered(bytes(out), disconnect=True)
                if byte != ESCAPE:
                    out.append(ESCAPE)
                out.append(byte)
                self._atLineStart = byte in NEWLINES
            elif byte == ESCAPE and self._atLineStart:
                self._held = True
            else:
                out.append(byte)
                self._atLineStart = byte in NEWLINES
        return Filtered(bytes(out))


def window_size(fd: int) -> tuple[int, int]:
    """Read a terminal's window size.

    Args:
        fd: A file descriptor open on the terminal.

    Returns:
        Rows and columns, or 24 by 80 when the terminal will not say.
    """
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return 24, 80
    return size.lines or 24, size.columns or 80


@contextlib.contextmanager
def terminal_raw(fd: int) -> Iterator[None]:
    """Put a terminal in raw mode for the length of a block, then restore it.

    Args:
        fd: A file descriptor open on the terminal.

    Yields:
        Nothing; the terminal is raw inside the block.
    """
    saved = termios.tcgetattr(fd)
    try:
        # TCSANOW, not the default flush: what was typed while the session
        # was opening is kept and sent, as type-ahead is at any prompt.
        tty.setraw(fd, termios.TCSANOW)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def output_write(fd: int, data: bytes) -> None:
    """Write bytes to the local terminal, all of them.

    Args:
        fd: The terminal's output descriptor.
        data: Bytes from the far terminal.
    """
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


class InputPump(threading.Thread):
    """Read this terminal and this window, and post both to the session.

    The thread waits on two things at once: the keyboard, and a pipe
    the SIGWINCH handler writes to. Keys are posted in the order typed,
    one request at a time. A window change posts the new size.

    Attributes:
        disconnected: Set when the local escape closed the session.
    """

    def __init__(
        self,
        client: httpx.Client,
        sessionId: str,
        inputFd: int,
        wakeFd: int,
        onDisconnect: Callable[[], None],
    ) -> None:
        """Bind the pump to a session and a terminal.

        Args:
            client: Authenticated client used by this thread alone.
            sessionId: The session's identifier.
            inputFd: The local terminal's input descriptor, in raw mode.
            wakeFd: Read end of the pipe that signals a window change
                or the end of the session.
            onDisconnect: Called after the local escape has asked the
                server to close the session.
        """
        super().__init__(daemon=True)
        self._client = client
        self._sessionId = sessionId
        self._inputFd = inputFd
        self._wakeFd = wakeFd
        self._onDisconnect = onDisconnect
        self._filter = EscapeFilter()
        self._stopped = threading.Event()
        self._size = window_size(inputFd)
        self.disconnected = threading.Event()

    def post(self, action: str, payload: dict | None = None) -> None:
        """Post one action for the session, noting a failure without stopping.

        Args:
            action: ``input``, ``resize`` or ``hangup``.
            payload: The request body, if the action has one.
        """
        try:
            self._client.post(f"/rush/sessions/{self._sessionId}/{action}", json=payload)
        except httpx.HTTPError:
            # The output stream is the judge of whether the session lives;
            # a lost keystroke is reported by the far side not echoing it.
            pass

    def run(self) -> None:
        """Relay keys and window changes until stopped or disconnected."""
        while not self._stopped.is_set():
            ready, _, _ = select.select([self._inputFd, self._wakeFd], [], [])
            if self._wakeFd in ready:
                with contextlib.suppress(OSError):
                    os.read(self._wakeFd, READ_SIZE)
                size = window_size(self._inputFd)
                if size != self._size and not self._stopped.is_set():
                    self._size = size
                    self.post("resize", {"rows": size[0], "cols": size[1]})
            if self._inputFd in ready and not self._stopped.is_set():
                try:
                    data = os.read(self._inputFd, READ_SIZE)
                except OSError:
                    data = b""
                if not data:
                    # The local terminal is gone: that is a hangup too.
                    self.post("hangup")
                    return
                typed = self._filter.feed(data)
                if typed.data:
                    self.post("input", {"data": base64.b64encode(typed.data).decode("ascii")})
                if typed.disconnect:
                    self.disconnected.set()
                    self.post("hangup")
                    self._onDisconnect()
                    return

    def stop(self) -> None:
        """Ask the pump to end; the caller wakes it through the pipe."""
        self._stopped.set()

    def client_close(self) -> None:
        """Close the pump's HTTP client, once its thread has ended.

        One rush can run many sessions, one per command at its prompt, and
        each builds a client for its pump. Without this they would pile up
        for as long as rush runs. A thread still alive is left its client:
        closing it mid-request would raise inside the thread.
        """
        if not self.is_alive():
            self._client.close()


def refusal_read(response: httpx.Response, fallback: str) -> str:
    """Read the server's reason from a refusal.

    Args:
        response: A non-200 response, not yet read.
        fallback: What to say when the server gave no reason.

    Returns:
        The reason in the server's words, or the fallback.
    """
    response.read()
    try:
        return response.json().get("detail", fallback)
    except ValueError:
        return fallback


def session_run(
    client: httpx.Client,
    target: str | None,
    clientBuild: Callable[[], httpx.Client],
    command: str = "",
    cwd: str = "",
    inputFd: int | None = None,
    outputFd: int | None = None,
) -> int:
    """Open a terminal session and be its terminal until it ends.

    Args:
        client: Authenticated client with no read timeout, for the
            session's output stream.
        target: Name of the executor to host the session, or None.
        clientBuild: Builds the client the input thread posts with.
        command: What to run in the far terminal; empty for a shell.
        cwd: Directory to start in, as the executor interprets it.
        inputFd: The local terminal's input; standard input by default.
        outputFd: The local terminal's output; standard output by default.

    Returns:
        The exit status of what ran on the far side: its own status,
        128 plus the signal number when a signal ended it, and 255 when
        the session was refused, lost, or closed from this side.

    Raises:
        SessionUnsupported: When the server or the executor has no
            terminal sessions. Nothing has been changed locally, and
            line mode can be used.
    """
    inputFd = sys.stdin.fileno() if inputFd is None else inputFd
    outputFd = sys.stdout.fileno() if outputFd is None else outputFd
    rows, cols = window_size(inputFd)
    payload: dict[str, str | int] = {
        "cwd": cwd,
        "command": command,
        "rows": rows,
        "cols": cols,
        "term": os.environ.get("TERM") or "xterm-256color",
    }
    if target:
        payload["target"] = target
    status = EXIT_LOST
    message: str | None = "rush: connection to the session was lost."
    try:
        with client.stream("POST", "/rush/sessions", json=payload) as response:
            if response.status_code in UNSUPPORTED_STATUSES:
                raise SessionUnsupported(
                    refusal_read(response, "This server has no terminal sessions.")
                )
            if response.status_code in REFUSAL_STATUSES:
                print(refusal_read(response, "No executor available."), file=sys.stderr)
                return EXIT_LOST
            response.raise_for_status()
            sessionId = response.headers[SESSION_HEADER]
            wakeRead, wakeWrite = os.pipe()
            os.set_blocking(wakeWrite, False)
            ended = threading.Event()

            def disconnect_force() -> None:
                # The far side was asked to close. If the stream does not end,
                # because the server cannot be reached, leave anyway: this is
                # the user's way out and must not depend on the network.
                if not ended.wait(DISCONNECT_GRACE_SECONDS):
                    termios.tcsetattr(inputFd, termios.TCSADRAIN, saved)
                    os.write(outputFd, b"\r\nrush: disconnected.\r\n")
                    os._exit(EXIT_LOST)

            saved = termios.tcgetattr(inputFd)
            pump = InputPump(clientBuild(), sessionId, inputFd, wakeRead, disconnect_force)
            previousWinch = signal.signal(signal.SIGWINCH, lambda signalNumber, frame: None)
            previousWakeup = signal.set_wakeup_fd(wakeWrite, warn_on_full_buffer=False)
            try:
                with terminal_raw(inputFd):
                    pump.start()
                    for line in response.iter_lines():
                        if not line:
                            continue
                        item = json.loads(line)
                        if item.get("type") == "output":
                            output_write(outputFd, base64.b64decode(item["data"]))
                        elif item.get("type") == "exit":
                            message = None
                            if item.get("returncode") is None:
                                message = "rush: " + "; ".join(
                                    item.get("errors") or ["the session could not start"]
                                )
                            else:
                                status = item["returncode"]
                            break
                        elif item.get("type") == "error":
                            message = f"rush: {item['errors']}"
                            break
            finally:
                ended.set()
                pump.stop()
                signal.set_wakeup_fd(previousWakeup)
                signal.signal(signal.SIGWINCH, previousWinch)
                with contextlib.suppress(OSError):
                    os.write(wakeWrite, b"x")
                pump.join(DISCONNECT_GRACE_SECONDS)
                pump.client_close()
                os.close(wakeRead)
                os.close(wakeWrite)
            if pump.disconnected.is_set():
                message, status = "rush: disconnected.", EXIT_LOST
    except httpx.HTTPStatusError as error:
        message = f"rush: request failed: {error.response.status_code}"
    except httpx.HTTPError as error:
        message = f"rush: connection failed: {error}"
    if message:
        print(message, file=sys.stderr)
    return status
