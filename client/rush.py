"""rush client: a shell on the executor's machine, over the ``/rush`` rendezvous.

``rush`` has three ways of being a shell, and they differ in where a
keystroke is handled.

At a terminal the default is the hybrid prompt. The line is typed and
edited here, with this machine's readline, so typing costs nothing
however slow the path to the executor is. On Enter the command runs on
the executor in a real pseudo-terminal, and for as long as it runs this
terminal is wired to it: an editor, a pager, a password prompt or a
question all work, colors and progress bars arrive as the program drew
them, and Ctrl-C is a real interrupt over there. When the command ends
the local prompt returns. Each command is its own process on the far
side, so the directory carries from line to line (rush tracks it) but a
variable or alias set in one line is gone in the next.

``rush --tty`` is the full terminal: one shell on the executor for the
whole visit, every keystroke sent to it, as over ssh. It keeps shell
state and gives remote tab completion, at the price of a round trip per
key. ``client.rush_tty`` carries both of these.

``rush --line`` is line mode: the same local prompt as the hybrid, but
each command runs without a terminal and its output is captured and
streamed back. It is what rush uses when it is not at a terminal (a
pipe, a script) and what the hybrid prompt falls back to when the
executor is too old to host a terminal. What follows describes the
prompt the hybrid and line modes share.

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

A session talks to one executor. ``rush muse`` addresses the executor
named ``muse``, and every submission of the session carries that
target, the ``pwd`` and ``cd`` probes included, so a directory learned
from one machine is never used on another. Bare ``rush`` asks the
server who is attached: with one target it uses it, with several it
lists them and stops, since guessing would run commands on a machine
nobody chose.

Run with::

    export MUSINGS_URL=http://127.0.0.1:8000/api/v1
    export MUSINGS_TOKEN=<token>
    rush                # the one attached executor
    rush muse           # the executor named muse
    rush --list         # who is attached
    rush --tty muse     # one continuous shell on muse, every key sent there
    rush --line muse    # commands run without a terminal, output captured
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import posixpath
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx

from client import transport

# Importing readline is what gives ``input`` its line editing: arrow keys,
# history, Ctrl-A and Ctrl-E, and Ctrl-L to clear the screen. Without it the
# prompt takes raw characters and prints ^L and ^[[A.
try:
    import readline
except ImportError:  # pragma: no cover - readline is absent only off POSIX
    readline = None  # type: ignore[assignment]  # optional module, checked before each use
from client.rush_executor import name_check
from client.rush_tty import SessionUnsupported, session_run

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
    target: str | None = None,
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
        target: Name of the executor that must run the command, or None
            to leave the field out, as a client without targets does.

    Yields:
        Decoded JSON items from the response stream.
    """
    payload = {"command": command, "cwd": cwd}
    if target:
        payload["target"] = target
    try:
        with client.stream("POST", "/rush", json=payload) as response:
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
    target: str | None = None,
) -> None:
    """Post one command and print its streamed output live.

    Ctrl-C cancels the command and the output keeps printing until its
    envelope arrives; a second Ctrl-C abandons the wait.

    Args:
        client: Authenticated client.
        command: Command string for the executor to run.
        cwd: Working directory, as the executor should interpret it.
        cancelClientBuild: Builds the client a cancel is sent with.
        target: Name of the executor that must run the command, or None.
    """
    state = RunState()

    def submission_note(submissionId: str) -> None:
        state.submissionId = submissionId

    try:
        with interrupt_route(state, cancelClientBuild):
            for item in items_stream(client, command, cwd, submission_note, target):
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


def command_capture(
    client: httpx.Client, command: str, cwd: str, target: str | None = None
) -> CaptureResult:
    """Post one command and collect its output instead of printing it.

    Args:
        client: Authenticated client.
        command: Command string for the executor to run.
        cwd: Working directory, as the executor should interpret it.
        target: Name of the executor that must run the command, or None.

    Returns:
        The collected output and outcome.
    """
    stdoutParts: list[str] = []
    stderrParts: list[str] = []
    errors: list[str] = []
    ok = False
    for item in items_stream(client, command, cwd, target=target):
        if "stream" in item:
            (stdoutParts if item["stream"] == "stdout" else stderrParts).append(item["data"])
        elif item.get("type") == "result":
            ok = bool(item["status"])
            errors.extend(item.get("errors", []))
        elif item.get("type") == "error":
            errors.append(str(item["errors"]))
    return CaptureResult(
        ok=ok, stdout="".join(stdoutParts), stderr="".join(stderrParts), errors=errors
    )


def cwd_discover(client: httpx.Client, target: str | None = None) -> str:
    """Learn where the executor starts, by running ``pwd`` there.

    Args:
        client: Authenticated client.
        target: Name of the executor to ask, or None.

    Returns:
        The executor's starting directory, or "" when it could not be
        learned (no executor attached, or the probe failed), in which
        case the problem is printed.
    """
    probe = command_capture(client, "pwd", "", target)
    if probe.ok and probe.stdout.strip():
        return probe.stdout.strip()
    for message in probe.errors or [probe.stderr.strip() or "pwd probe failed"]:
        print(message, file=sys.stderr)
    return ""


def cd_remote(client: httpx.Client, cwd: str, arg: str | None, target: str | None = None) -> str:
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
        target: Name of the executor to ask, or None.

    Returns:
        The new current directory.
    """
    candidate = "" if arg is None else cwd_join(cwd, arg)
    probe = command_capture(client, "pwd", candidate, target)
    if probe.ok and probe.stdout.strip():
        return probe.stdout.strip()
    shown = arg if arg is not None else "~"
    for message in probe.errors or [probe.stderr.strip() or "cannot enter directory"]:
        print(f"cd: {shown}: {message}", file=sys.stderr)
    return cwd


def executors_fetch(client: httpx.Client) -> list[dict] | None:
    """Ask the server which executors it has heard from.

    Args:
        client: Authenticated client.

    Returns:
        One status per executor, or None when the server has no such
        route, which is a server from before named targets.

    Raises:
        httpx.HTTPError: When the server cannot be reached or refuses.
    """
    response = client.get("/rush/executors")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()["executors"]


def executor_describe(status: dict) -> str:
    """Render one executor for a listing.

    Args:
        status: An executor status from the server.

    Returns:
        Its name or ``(unnamed)``, its identifier, and what it is doing.
    """
    doing = "idle"
    if status.get("busy"):
        doing = f"busy with {status.get('submissionId')} for {int(status.get('busySeconds') or 0)}s"
    return f"{status.get('name') or '(unnamed)':<16} {status.get('executorId')}  {doing}"


def executors_print(statuses: list[dict], stream=None) -> None:
    """Print the attached executors, one per line.

    Args:
        statuses: Executor statuses from the server.
        stream: Where to print; standard output by default.
    """
    attached = [status for status in statuses if status.get("attached")]
    if not attached:
        print("No executor attached.", file=stream)
    for status in attached:
        print(executor_describe(status), file=stream)


def target_resolve(client: httpx.Client, name: str | None) -> str | None:
    """Decide which executor a session talks to.

    A name given on the command line is the target. Without one, the
    server's list decides: a single target is used, and when its
    executor has a name the session is pinned to that name, so an
    executor attaching later cannot take a command meant for it.
    Executors sharing a name are one target.

    Args:
        client: Authenticated client.
        name: The name given on the command line, or None.

    Returns:
        The target every submission of the session carries, or None for
        untargeted submissions: nobody attached yet, a single unnamed
        executor, or a server from before named targets.

    Raises:
        SystemExit: When several targets are attached and none was
            chosen, or a name was given to a server that cannot honour
            one.
    """
    try:
        statuses = executors_fetch(client)
    except httpx.HTTPError as error:
        # Unreachable now; the first submission will report it as it always did.
        print(f"Could not list executors: {error}", file=sys.stderr)
        return name
    if statuses is None:
        if name:
            raise SystemExit(
                "This server does not support named targets; it would run the command on "
                "whichever executor claimed it. Run plain 'rush', or upgrade the server."
            )
        return None
    if name:
        return name
    attached = [status for status in statuses if status.get("attached")]
    targets = {status.get("name") for status in attached}
    if len(targets) > 1:
        print("Several executors are attached; say which one: rush <name>", file=sys.stderr)
        executors_print(attached, sys.stderr)
        if None in targets:
            print(
                "An unnamed executor cannot be addressed while others are attached; "
                "restart it with --name.",
                file=sys.stderr,
            )
        raise SystemExit(2)
    return next(iter(targets)) if targets else None


HISTORY_LENGTH = 2000
HISTORY_VARIABLE = "MUSINGS_RUSH_HISTORY"


def historyPath_resolve(target: str | None, environ: dict[str, str] | None = None) -> Path | None:
    """Decide where the prompt's history is kept between runs.

    History is kept per executor, because what is typed at one machine,
    its paths above all, is rarely what is wanted at another. The file
    lives under the state directory of the XDG base directory
    specification, which is where a program's history belongs.

    Args:
        target: Name of the executor this run talks to, or None when it
            talks to the one unnamed executor.
        environ: Environment to consult; None means the process environment.

    Returns:
        ``$MUSINGS_RUSH_HISTORY`` when that is set to a path;
        otherwise ``rush-<target>.history``, or ``rush.history`` with no
        target, inside ``$XDG_STATE_HOME/musings`` (``~/.local/state/musings``
        by default). None when ``MUSINGS_RUSH_HISTORY`` is set to an
        empty string, which turns saved history off.
    """
    environment = os.environ if environ is None else environ
    if HISTORY_VARIABLE in environment:
        chosen = environment[HISTORY_VARIABLE]
        return Path(chosen).expanduser() if chosen else None
    stateHome = environment.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    name = f"rush-{target}.history" if target else "rush.history"
    return Path(stateHome) / "musings" / name


def history_load(path: Path | None) -> None:
    """Fill the prompt's history from a file saved by an earlier run.

    A missing or unreadable file leaves the history empty: a prompt
    without yesterday's commands is not worth refusing to start for.

    Args:
        path: The history file, or None when saved history is off or
            there is no readline.
    """
    if readline is None or path is None:
        return
    readline.set_history_length(HISTORY_LENGTH)
    with contextlib.suppress(OSError):
        readline.read_history_file(str(path))


def history_save(path: Path | None) -> None:
    """Write the prompt's history to its file, for the next run.

    The file is readable by its owner only, since a command line can
    carry a secret, and holds at most ``HISTORY_LENGTH`` lines. Two
    prompts open on the same executor each write the whole history as
    they leave, so the last to leave decides the file. A file that
    cannot be written is reported and otherwise ignored.

    Args:
        path: The history file, or None when saved history is off or
            there is no readline.
    """
    if readline is None or path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(descriptor)
        os.chmod(path, 0o600)
        readline.set_history_length(HISTORY_LENGTH)
        readline.write_history_file(str(path))
    except OSError as error:
        print(f"rush: history not saved to {path}: {error}", file=sys.stderr)


def rush_run(argv: list[str] | None = None) -> None:
    """Run the read-eval-print loop until quit or EOF.

    Args:
        argv: Argument list; None means sys.argv.
    """
    parser = argparse.ArgumentParser(
        prog="rush", description="A shell-like prompt over the musings rush rendezvous."
    )
    parser.add_argument(
        "name",
        nargs="?",
        default=None,
        help="The executor to talk to. Without it, the one attached executor is used.",
    )
    parser.add_argument("--list", action="store_true", help="List the attached executors and exit.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--tty",
        action="store_true",
        help="Open one continuous shell on the executor and send it every keystroke, as "
        "ssh does. Keeps shell state and gives remote completion; each key crosses the "
        "network. The default at a terminal is a local prompt that runs each command in "
        "a terminal of its own.",
    )
    mode.add_argument(
        "--line",
        action="store_true",
        help="Run each command without a terminal and print its captured output. It is "
        "what rush uses when it is not at a terminal, and falls back to when the executor "
        "cannot host one.",
    )
    args = parser.parse_args(argv)
    atTerminal: bool = sys.stdin.isatty() and sys.stdout.isatty()
    if args.tty and not atTerminal:
        parser.error("--tty needs a terminal on both standard input and standard output")
    try:
        name = name_check(args.name)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    client = client_build()
    if args.list:
        statuses = executors_fetch(client)
        if statuses is None:
            raise SystemExit("This server cannot list executors; try GET /rush/executor.")
        executors_print(statuses)
        return
    target = target_resolve(client, name)
    if args.tty:
        try:
            raise SystemExit(session_run(client, target, cancelClient_build))
        except SessionUnsupported as unsupported:
            print(f"{unsupported}\nUsing line mode.", file=sys.stderr)
    inTerminal: bool = atTerminal and not args.line and not args.tty
    cwd = cwd_discover(client, target)
    label = f"rush@{target}" if target else "rush"
    historyPath = historyPath_resolve(target) if atTerminal else None
    history_load(historyPath)
    try:
        while True:
            display = cwd if cwd else "?"
            try:
                line = input(f"{label}:{display}$ ")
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
                cwd = cd_remote(client, cwd, arg, target)
                continue
            if inTerminal:
                try:
                    session_run(client, target, cancelClient_build, command=stripped, cwd=cwd)
                    continue
                except SessionUnsupported as unsupported:
                    # Nothing ran and nothing local changed: say why, and serve
                    # this line and the rest the way this executor can.
                    print(f"{unsupported}\nUsing line mode.", file=sys.stderr)
                    inTerminal = False
            command_run(client, stripped, cwd, target=target)
    finally:
        history_save(historyPath)


if __name__ == "__main__":
    rush_run()
