"""rush client: a shell-like prompt over the ``/rush`` rendezvous.

The user believes they are on a shell inside the executor's machine,
but in reality they are in this local read-eval-print loop: each
line becomes an ``/rush`` post, and the streamed output is printed
as it arrives. The client holds the shell state -- the working
directory -- and intercepts ``cd`` itself; every other line is sent
with the current directory.

The prompt shows the executor's real filesystem, honestly. At startup
rush runs ``pwd`` through the rendezvous to learn where the executor
starts, and every ``cd`` is a probe: the candidate directory is sent
as the working directory of a ``pwd``, so a directory that does not
exist, cannot be entered, or that a clamped executor refuses, is
reported and the prompt stays where it was. The executor, not this
client and not the server, decides what may be entered; rush only
reflects the answer. When nothing is known yet the prompt shows ``?``.

Ctrl-C while a command runs cancels that command on the executor and
keeps reading until its envelope arrives, so the prompt returns with
the truth about how it ended. A second Ctrl-C stops waiting and prints
the submission's identifier. At the prompt, Ctrl-C only clears the line.

Run with::

    export MUSINGS_URL=http://127.0.0.1:8000/api/v1
    export MUSINGS_TOKEN=<token>
    rush
"""

from __future__ import annotations

import contextlib
import json
import posixpath
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import httpx

from client import transport

SUBMISSION_HEADER = "X-Rush-Submission-Id"
REFUSAL_STATUSES = (409, 503)
CANCEL_TIMEOUT_SECONDS = 10.0


@dataclass
class CaptureResult:
    """What one submission produced, collected rather than printed.

    Attributes:
        ok: True when the executor ran the command and it exited 0.
        stdout: Collected standard output.
        stderr: Collected standard error.
        errors: Executor or rendezvous errors, in words.
    """

    ok: bool
    stdout: str
    stderr: str
    errors: list[str]


def cwd_join(current: str, arg: str) -> str:
    """Compute the directory a ``cd`` argument names, as a path string.

    Args:
        current: Current absolute directory on the executor, or "" when
            unknown.
        arg: ``cd`` argument: absolute, or relative to ``current``.

    Returns:
        The normalized candidate path. It is only a candidate: whether
        it exists, or may be entered, is for the executor to say.
    """
    if arg.startswith("/"):
        return posixpath.normpath(arg)
    return posixpath.normpath(posixpath.join(current, arg)) if current else arg


def client_build() -> httpx.Client:
    """Build an authenticated HTTP client from the environment.

    Returns:
        A client pointed at the configured service URL, with TLS trust
        resolved by ``client.transport``. It has no read timeout: a
        stream stays open for the whole command.

    Raises:
        SystemExit: When MUSINGS_URL or MUSINGS_TOKEN is unset.
    """
    return transport.client_build(
        timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    )


def refusal_describe(response: httpx.Response) -> str:
    """Put a fail-fast refusal into the server's own words.

    Args:
        response: A 503 (no executor attached) or 409 (executor busy)
            response, not yet read.

    Returns:
        The server's reason, or a plain one when it sent none.
    """
    fallback = "Executor busy." if response.status_code == 409 else "No executor attached."
    response.read()
    try:
        return response.json().get("detail", fallback)
    except ValueError:
        return fallback


def items_stream(
    client: httpx.Client,
    command: str,
    cwd: str,
    onSubmitted: Callable[[str], None] | None = None,
) -> Iterator[dict]:
    """Post one command and yield the stream's JSON items as they arrive.

    Rendezvous failures are turned into ``error`` items so callers see
    one shape: output chunks (``stream``/``data``), the ``result``
    envelope, or an ``error``.

    Args:
        client: Authenticated client.
        command: Command string for the executor to run.
        cwd: Working directory, as the executor should interpret it.
        onSubmitted: Called with the submission's identifier as soon as
            the server has accepted it, before any output; not called
            when the server sends none.

    Yields:
        Decoded JSON items from the response stream.
    """
    try:
        with client.stream("POST", "/rush", json={"command": command, "cwd": cwd}) as response:
            if response.status_code in REFUSAL_STATUSES:
                yield {"type": "error", "errors": refusal_describe(response)}
                return
            response.raise_for_status()
            submissionId = response.headers.get(SUBMISSION_HEADER)
            if submissionId and onSubmitted is not None:
                onSubmitted(submissionId)
            for line in response.iter_lines():
                if line:
                    yield json.loads(line)
    except httpx.HTTPStatusError as error:
        yield {"type": "error", "errors": f"Request failed: {error.response.status_code}"}
    except httpx.HTTPError as error:
        yield {"type": "error", "errors": f"Connection failed: {error}"}


def cancel_post(submissionId: str, cancelClientBuild: Callable[[], httpx.Client]) -> None:
    """Ask the server to stop a submission, from a thread of its own.

    Args:
        submissionId: Submission to stop.
        cancelClientBuild: Builds the client the request is sent with.
            It is not the client whose stream is being read: that one
            is in the middle of a read on the interrupted thread.
    """
    try:
        with cancelClientBuild() as cancelClient:
            response = cancelClient.post(f"/rush/{submissionId}/cancel")
        if response.status_code == 404:
            # Already answered: the envelope is on its way down the stream.
            return
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f"Cancel failed: {error}", file=sys.stderr)


def cancelClient_build() -> httpx.Client:
    """Build the short-lived client a cancel request is sent with.

    Returns:
        An authenticated client with an ordinary timeout.
    """
    return transport.client_build(timeout=CANCEL_TIMEOUT_SECONDS)


@dataclass
class RunState:
    """What a running command's interrupt handler needs to know.

    Attributes:
        submissionId: The submission's identifier once the server has
            accepted it, or None before that and against a server that
            sends none.
        cancelSent: True once a cancel has been requested.
    """

    submissionId: str | None = None
    cancelSent: bool = False


@contextlib.contextmanager
def interrupt_route(
    state: RunState, cancelClientBuild: Callable[[], httpx.Client]
) -> Iterator[None]:
    """Route Ctrl-C to a cancel of the running submission, for the length of a block.

    The first Ctrl-C asks the server to stop the submission and lets
    the interrupted read carry on, so the stream can still deliver the
    envelope. The handler must not raise for that to work, since an
    exception inside the read would close the stream. It must not make
    the request itself either, being run in the middle of that read, so
    it hands the request to a thread. A second Ctrl-C, or a first one
    with nothing to cancel, raises ``KeyboardInterrupt`` as usual.

    Off the main thread no handler can be installed, and Ctrl-C keeps
    its ordinary meaning.

    Args:
        state: The running command's state, shared with the handler.
        cancelClientBuild: Builds the client a cancel is sent with.

    Yields:
        Nothing; the handler is in place for the duration of the block.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt_handle(signalNumber: int, frame: object) -> None:
        if state.submissionId is None or state.cancelSent:
            raise KeyboardInterrupt
        state.cancelSent = True
        print("\nCancelling; Ctrl-C again to stop waiting.", file=sys.stderr, flush=True)
        threading.Thread(
            target=cancel_post, args=(state.submissionId, cancelClientBuild), daemon=True
        ).start()

    previous = signal.signal(signal.SIGINT, interrupt_handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def command_run(
    client: httpx.Client,
    command: str,
    cwd: str,
    cancelClientBuild: Callable[[], httpx.Client] = cancelClient_build,
) -> None:
    """Post one command and print its streamed output live.

    Ctrl-C cancels the command and the output keeps printing until its
    envelope arrives; a second Ctrl-C abandons the wait.

    Args:
        client: Authenticated client.
        command: Command string for the executor to run.
        cwd: Working directory, as the executor should interpret it.
        cancelClientBuild: Builds the client a cancel is sent with.
    """
    state = RunState()

    def submission_note(submissionId: str) -> None:
        state.submissionId = submissionId

    try:
        with interrupt_route(state, cancelClientBuild):
            for item in items_stream(client, command, cwd, submission_note):
                if "stream" in item:
                    target = sys.stdout if item["stream"] == "stdout" else sys.stderr
                    print(item["data"], end="", file=target, flush=True)
                elif item.get("type") == "result":
                    if item.get("cancelled"):
                        print("[cancelled]", file=sys.stderr)
                    elif not item["status"]:
                        print(f"[exit {item['returncode']}]", file=sys.stderr)
                        for message in item.get("errors", []):
                            print(message, file=sys.stderr)
                elif item.get("type") == "error":
                    print(f"Error: {item['errors']}", file=sys.stderr)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        if state.submissionId is None:
            print("Interrupted before the server accepted the command.", file=sys.stderr)
        else:
            print(
                f"Stopped waiting for submission {state.submissionId}; it may still be running.",
                file=sys.stderr,
            )


def command_capture(client: httpx.Client, command: str, cwd: str) -> CaptureResult:
    """Post one command and collect its output instead of printing it.

    Args:
        client: Authenticated client.
        command: Command string for the executor to run.
        cwd: Working directory, as the executor should interpret it.

    Returns:
        The collected output and outcome.
    """
    stdoutParts: list[str] = []
    stderrParts: list[str] = []
    errors: list[str] = []
    ok = False
    for item in items_stream(client, command, cwd):
        if "stream" in item:
            (stdoutParts if item["stream"] == "stdout" else stderrParts).append(item["data"])
        elif item.get("type") == "result":
            ok = bool(item["status"])
            errors.extend(item.get("errors", []))
        elif item.get("type") == "error":
            errors.append(str(item["errors"]))
    return CaptureResult(ok=ok, stdout="".join(stdoutParts), stderr="".join(stderrParts), errors=errors)


def cwd_discover(client: httpx.Client) -> str:
    """Learn where the executor starts, by running ``pwd`` there.

    Args:
        client: Authenticated client.

    Returns:
        The executor's starting directory, or "" when it could not be
        learned (no executor attached, or the probe failed), in which
        case the problem is printed.
    """
    probe = command_capture(client, "pwd", "")
    if probe.ok and probe.stdout.strip():
        return probe.stdout.strip()
    for message in probe.errors or [probe.stderr.strip() or "pwd probe failed"]:
        print(message, file=sys.stderr)
    return ""


def cd_remote(client: httpx.Client, cwd: str, arg: str | None) -> str:
    """Change directory by asking the executor whether the target works.

    The candidate path is sent as the working directory of a ``pwd``,
    so the executor applies its own rules: the directory must exist
    and be enterable, and a clamped executor refuses an escape. On
    success the prompt moves to the path the executor reports, which
    resolves symlinks; on failure the reason is printed and the
    current directory is kept.

    Args:
        client: Authenticated client.
        cwd: Current directory, or "" when unknown.
        arg: ``cd`` argument, or None for a bare ``cd`` (the executor's
            base directory).

    Returns:
        The new current directory.
    """
    candidate = "" if arg is None else cwd_join(cwd, arg)
    probe = command_capture(client, "pwd", candidate)
    if probe.ok and probe.stdout.strip():
        return probe.stdout.strip()
    shown = arg if arg is not None else "~"
    for message in probe.errors or [probe.stderr.strip() or "cannot enter directory"]:
        print(f"cd: {shown}: {message}", file=sys.stderr)
    return cwd


def rush_run(argv: list[str] | None = None) -> None:
    """Run the read-eval-print loop until quit or EOF.

    Args:
        argv: Unused; accepted for console-script symmetry.
    """
    client = client_build()
    cwd = cwd_discover(client)
    while True:
        display = cwd if cwd else "?"
        try:
            line = input(f"rush:{display}$ ")
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in ("quit", "exit"):
            break
        if stripped == "cd" or stripped.startswith("cd "):
            arg = stripped[2:].strip() or None
            cwd = cd_remote(client, cwd, arg)
            continue
        command_run(client, stripped, cwd)


if __name__ == "__main__":
    rush_run()
