"""Rush executor: claim ``/rush`` submissions and run them.

The executor is the agent side of the synchronous rendezvous. It
long-polls ``GET /rush/next`` (204 means nothing pending), runs the
claimed command through hostlib, streams output chunks back as they
arrive, and closes with the result envelope. It only needs outbound
connections, like the job poller.

One submission runs at a time, in a process group of its own, so that
stopping it stops everything the command started. While it runs, a
second thread keeps a heartbeat long-poll open: that holds the
executor's presence on the server for as long as the command takes,
and it is how a cancel request arrives. The command is stopped, as a
group, when it is cancelled, when its time is up, when the server no
longer knows the submission, or when the executor itself is
interrupted.

Attaching an executor is the act of exposing this machine to whoever
holds the token, and the executor is the one party entitled to decide
how much of it. By default it is unconfined: a submission names any
directory on this machine and the command runs there, exactly like a
shell session would. ``--clamp`` confines every command to
``MUSINGS_RUSH_BASE_DIR`` instead, refusing a working directory that
escapes it. The server never judges directories; this is where that
decision lives, on the disk it concerns.

A submission may also be a terminal session, which this executor hosts
because it claims with protocol 3 or above: a shell in a pseudo-terminal,
with bytes relayed both ways until it exits. It claims with protocol 4,
which adds carrying a session on two long-lived streams when the server
offers them. ``client.rush_pty`` does that;
the working-directory rules, clamp included, are the same.

An executor may be given a name, with ``--name`` or
``MUSINGS_RUSH_EXECUTOR_NAME``. A named executor is one a submitter can
address: ``rush muse`` reaches the executor named ``muse`` and no
other. It still takes untargeted submissions as well. The name is
separate from the executor's identifier, which names one process and
changes at every restart.

Run with::

    export MUSINGS_URL=http://127.0.0.1:8000/api/v1
    export MUSINGS_TOKEN=<token>
    musings-rush-executor                 # whole machine, starting here
    musings-rush-executor --name muse     # addressable as "rush muse"
    MUSINGS_RUSH_BASE_DIR=/work musings-rush-executor --clamp
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

import httpx
from hostlib import JobHandle, JobResult, JobSpec, job_start
from hostlib.sink import SinkBase

from client.env import env_load
from client.poller import output_truncate
from client.rush_pty import session_serve
from client.transport import client_build

HEARTBEAT_INTERVAL_SECONDS = 1800.0
ERROR_BACKOFF_SECONDS = 10.0

# What this executor tells the server it speaks on every claim: from 2 up
# the server expects a heartbeat while a submission runs and may cancel it;
# from 3 up it may be handed a terminal session.
PROTOCOL = 4
HEARTBEAT_WAIT_SECONDS = 20.0
HEARTBEAT_RETRY_SECONDS = 2.0
HEARTBEAT_JOIN_SECONDS = 2.0
WAIT_SLICE_SECONDS = 0.2
EXIT_TIMED_OUT = 124

# The same rule the server applies to a name and to a submission's target.
NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"
NAME_RULE = (
    "a name is 1 to 63 characters, lowercase letters, digits, '.', '_' and '-', "
    "starting with a letter or digit"
)


def name_check(name: str | None) -> str | None:
    """Validate an executor name, or a submission's target.

    Args:
        name: The name as given, or None or empty for none.

    Returns:
        The name, or None when none was given.

    Raises:
        ValueError: When the name breaks the rule, with the rule in words.
    """
    if not name:
        return None
    if not re.fullmatch(NAME_PATTERN, name):
        raise ValueError(f"Invalid name {name!r}: {NAME_RULE}.")
    return name


def claim_params(executorId: str, name: str | None) -> dict[str, str | int]:
    """Build the query an executor claims with.

    Args:
        executorId: This executor's identifier.
        name: The name it claims under, or None.

    Returns:
        The identifier and protocol, and the name when there is one, so
        that an unnamed executor's claim is what it always was.
    """
    params: dict[str, str | int] = {"executorId": executorId, "protocol": PROTOCOL}
    if name:
        params["name"] = name
    return params


class SubmissionWatch(threading.Thread):
    """Heartbeat for one running submission, and the ear for its cancel.

    The thread long-polls ``POST /rush/heartbeat`` for as long as the
    command runs. Each call stamps the executor's presence; a reply
    saying ``cancel`` sets ``cancelRequested``, and a 410 sets ``gone``,
    which means the server no longer holds the submission and nobody is
    waiting for its output. A server without the route answers 404, and
    the watch then ends quietly: the command runs as it would have
    before heartbeats existed.

    Attributes:
        cancelRequested: Set when the submitter asked for a stop.
        gone: Set when the server no longer knows the submission.
    """

    def __init__(
        self,
        client: httpx.Client,
        executorId: str,
        submissionId: str,
        waitSeconds: float = HEARTBEAT_WAIT_SECONDS,
    ) -> None:
        """Initialize the watch; ``start`` begins the heartbeat.

        Args:
            client: Authenticated client used by this thread alone, with
                a read timeout longer than ``waitSeconds``.
            executorId: This executor's identifier.
            submissionId: The submission being run.
            waitSeconds: How long each heartbeat asks the server to park.
        """
        super().__init__(daemon=True)
        self._client = client
        self._executorId = executorId
        self._submissionId = submissionId
        self._waitSeconds = waitSeconds
        self._stopped = threading.Event()
        self.cancelRequested = threading.Event()
        self.gone = threading.Event()

    def run(self) -> None:
        """Heartbeat until stopped, cancelled, or the submission is gone."""
        while not self._stopped.is_set():
            try:
                response = self._client.post(
                    "/rush/heartbeat",
                    params={"wait": self._waitSeconds},
                    json={"executorId": self._executorId, "submissionId": self._submissionId},
                )
            except httpx.HTTPError as error:
                print(f"Heartbeat failed: {error}", file=sys.stderr)
                if self._stopped.wait(HEARTBEAT_RETRY_SECONDS):
                    return
                continue
            if self._stopped.is_set():
                return
            if response.status_code == 410:
                self.gone.set()
                return
            if response.status_code in (404, 405):
                print(
                    "This server has no heartbeat route; long commands may be reported lost.",
                    file=sys.stderr,
                )
                return
            if response.status_code >= 400:
                print(f"Heartbeat refused: {response.status_code}", file=sys.stderr)
                if self._stopped.wait(HEARTBEAT_RETRY_SECONDS):
                    return
                continue
            if response.json().get("cancel"):
                self.cancelRequested.set()
                return

    def stop(self) -> None:
        """End the heartbeat; the server releases a parked call when the envelope lands."""
        self._stopped.set()


class ChunkForwardSink(SinkBase):
    """Forward hostlib output chunks to the server as they arrive.

    Attributes:
        client: Authenticated client for chunk posts.
        submissionId: Submission receiving the chunks.
        maxChars: Total forwarded characters before truncating.
    """

    def __init__(self, client: httpx.Client, submissionId: str, maxChars: int) -> None:
        """Initialize the sink.

        Args:
            client: Authenticated client.
            submissionId: Submission receiving the chunks.
            maxChars: Total forwarded characters before truncating.
        """
        super().__init__()
        self._client = client
        self._submissionId = submissionId
        self._maxChars = maxChars
        self._forwardedChars = 0
        self.truncated = False
        self.gone = threading.Event()

    def _chunk_post(self, stream: str, data: str) -> None:
        """Forward one chunk, respecting the character cap.

        Args:
            stream: ``stdout`` or ``stderr``.
            data: Raw output text for this chunk.
        """
        if self.gone.is_set():
            return
        if self._forwardedChars >= self._maxChars:
            self.truncated = True
            return
        kept = data[: self._maxChars - self._forwardedChars]
        if len(kept) < len(data):
            self.truncated = True
        self._forwardedChars += len(kept)
        try:
            response = self._client.post(
                f"/rush/{self._submissionId}/chunk",
                json={"stream": stream, "data": kept},
            )
            if response.status_code == 404:
                # The server no longer holds the submission: nobody reads this.
                self.gone.set()
                return
            response.raise_for_status()
        except httpx.HTTPError as error:
            print(f"Chunk post failed: {error}", file=sys.stderr)

    def stdout_write(self, data: str) -> None:
        """Forward a stdout chunk.

        Args:
            data: Raw stdout text.
        """
        self._chunk_post("stdout", data)

    def stderr_write(self, data: str) -> None:
        """Forward a stderr chunk.

        Args:
            data: Raw stderr text.
        """
        self._chunk_post("stderr", data)


def result_post(client: httpx.Client, submissionId: str, envelope: dict) -> bool:
    """Post a submission's envelope, treating a vanished submission as settled.

    A 404 means the server dropped the submission, because it restarted
    or the stream was closed on its side. There is nobody to tell, so
    that is noted and the executor moves on.

    Args:
        client: Authenticated client.
        submissionId: Submission the envelope closes.
        envelope: The result envelope.

    Returns:
        True when the server took the envelope, False when the
        submission was gone.

    Raises:
        httpx.HTTPStatusError: For any other refusal.
    """
    response = client.post(f"/rush/{submissionId}/result", json=envelope)
    if response.status_code == 404:
        print(f"Submission {submissionId} is gone; its result is discarded.", flush=True)
        return False
    response.raise_for_status()
    return True


def job_supervise(
    handle: JobHandle, sink: ChunkForwardSink, watch: SubmissionWatch | None, timeoutSeconds: float
) -> JobResult:
    """Wait for a running command, stopping it when anything says to.

    The wait is taken in short slices so that a cancel, a vanished
    submission and the timeout are each noticed within a slice.

    Args:
        handle: The running command, leading its own process group.
        sink: Its chunk forwarder, which learns from a 404 that the
            submission is gone.
        watch: Its heartbeat, or None when none is kept.
        timeoutSeconds: Longest the command may run.

    Returns:
        The command's record: as it ended, cancelled, or timed out.
    """
    deadline = time.monotonic() + timeoutSeconds
    while True:
        result = handle.wait(timeout=WAIT_SLICE_SECONDS)
        if result is not None:
            return result
        if sink.gone.is_set() or (watch is not None and watch.gone.is_set()):
            return handle.cancel()
        if watch is not None and watch.cancelRequested.is_set():
            return handle.cancel()
        if time.monotonic() >= deadline:
            return handle.terminate()


def cwd_resolve(baseDir: str, cwd: str, clamp: bool) -> str | None:
    """Resolve a submission's working directory on this machine.

    Args:
        baseDir: Executor base directory: where an empty ``cwd`` lands,
            and the boundary when clamped.
        cwd: Submitted working directory. Absolute paths stand on their
            own; relative ones are joined to the base.
        clamp: When True, a resolved path outside the base is refused.

    Returns:
        The resolved absolute path, or None when clamped and the path
        escapes the base.
    """
    base = Path(baseDir).resolve()
    target = (base / cwd).resolve() if cwd else base
    if clamp and not target.is_relative_to(base):
        return None
    return str(target)


def cwd_refusal(resolved: str | None) -> str | None:
    """Say why a resolved working directory cannot be used, if it cannot.

    Args:
        resolved: What ``cwd_resolve`` returned.

    Returns:
        The refusal in words, or None when the directory is usable.
    """
    if resolved is None:
        return "Working directory escapes base."
    if not Path(resolved).is_dir():
        return f"No such directory: {resolved}"
    return None


def submission_execute(
    client: httpx.Client,
    submission: dict,
    baseDir: str,
    timeoutSeconds: int,
    maxChars: int,
    clamp: bool = False,
    executorId: str = "",
    watchClient: httpx.Client | None = None,
    heartbeatWaitSeconds: float = HEARTBEAT_WAIT_SECONDS,
) -> None:
    """Run one submission and report its envelope.

    Args:
        client: Authenticated client.
        submission: Claimed submission (id, command, cwd).
        baseDir: Executor base directory.
        timeoutSeconds: Execution timeout.
        maxChars: Output character cap.
        clamp: Refuse working directories outside the base.
        executorId: This executor's identifier, sent with each heartbeat.
        watchClient: Client for the heartbeat thread. None runs the
            command without a heartbeat, and so without cancel.
        heartbeatWaitSeconds: How long each long-poll parks on the
            server: the heartbeat of a command, the events poll of a
            session.
    """
    submissionId = submission["submissionId"]
    resolved = cwd_resolve(baseDir, submission["cwd"], clamp)
    refusal = cwd_refusal(resolved)
    if submission.get("kind") == "session":
        if watchClient is None:
            refusal = refusal or "This executor was started without a second connection."
        session_serve(
            client,
            watchClient or client,
            submission,
            resolved,
            refusal,
            executorId,
            eventsWaitSeconds=heartbeatWaitSeconds,
        )
        return
    sink = ChunkForwardSink(client, submissionId, maxChars)
    handle: JobHandle | None = None
    if refusal is None:
        try:
            # Explicit shell, per hostlib's rule: the shell's involvement is
            # visible in the argument list rather than implicit. A session of
            # its own, so that stopping the shell stops what it started.
            handle = job_start(
                JobSpec(
                    argv=["sh", "-c", submission["command"]],
                    cwd=resolved,
                    timeout=float(timeoutSeconds),
                    newSession=True,
                ),
                sink=sink,
            )
        except OSError as error:
            refusal = f"cannot run sh: {error.strerror or error}"
    if handle is None:
        result_post(
            client,
            submissionId,
            {
                "status": False,
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "errors": [refusal],
                "truncated": False,
                "durationSeconds": 0.0,
            },
        )
        return
    watch: SubmissionWatch | None = None
    if watchClient is not None:
        watch = SubmissionWatch(watchClient, executorId, submissionId, heartbeatWaitSeconds)
        watch.start()
    try:
        result = job_supervise(handle, sink, watch, float(timeoutSeconds))
    except BaseException:
        # The command leads its own session, so an interrupt of this
        # executor does not reach it: stop it before passing the interrupt on.
        handle.cancel()
        raise
    finally:
        if watch is not None:
            watch.stop()
    gone = sink.gone.is_set() or (watch is not None and watch.gone.is_set())
    exitCode = (
        EXIT_TIMED_OUT if result.timedOut else (result.returncode if result.returncode is not None else 1)
    )
    if gone:
        print(f"Submission {submissionId} is gone; its command was stopped.", flush=True)
    else:
        stdoutTruncation = output_truncate(result.stdout, maxChars)
        stderrTruncation = output_truncate(result.stderr, maxChars)
        result_post(
            client,
            submissionId,
            {
                "status": result.status,
                "returncode": exitCode,
                "stdout": stdoutTruncation.text,
                "stderr": stderrTruncation.text,
                "errors": list(result.errors),
                "truncated": sink.truncated
                or stdoutTruncation.truncated
                or stderrTruncation.truncated,
                "durationSeconds": result.duration,
                "cancelled": result.cancelled,
            },
        )
        outcome = "was cancelled" if result.cancelled else f"finished with exit code {exitCode}"
        print(f"Submission {submissionId} {outcome}.", flush=True)
    if watch is not None:
        watch.join(HEARTBEAT_JOIN_SECONDS)


def executor_run(argv: list[str] | None = None) -> None:
    """Run the executor loop until interrupted.

    Args:
        argv: Argument list; None means sys.argv.
    """
    parser = argparse.ArgumentParser(description="Attach a rush executor to musings.")
    parser.add_argument(
        "--clamp",
        action="store_true",
        help="Confine every command to MUSINGS_RUSH_BASE_DIR; by default any "
        "directory on this machine may be named.",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Name this executor, so that 'rush <name>' reaches it and no other. "
        "Defaults to MUSINGS_RUSH_EXECUTOR_NAME; unnamed when neither is set.",
    )
    args = parser.parse_args(argv)
    env_load()
    try:
        name = name_check(args.name or os.environ.get("MUSINGS_RUSH_EXECUTOR_NAME"))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    baseDir = os.environ.get("MUSINGS_RUSH_BASE_DIR", ".")
    executorId = os.environ.get(
        "MUSINGS_RUSH_EXECUTOR_ID", f"{socket.gethostname()}-{os.getpid()}"
    )
    timeoutSeconds = int(os.environ.get("JOB_TIMEOUT_SECONDS", "300"))
    maxChars = int(os.environ.get("MAX_OUTPUT_CHARS", "100000"))

    # The next-poll timeout exceeds the server's 25s long-poll wait, and the
    # heartbeat thread has a client of its own, outliving its parked call.
    client = client_build(timeout=35.0)
    watchClient = client_build(timeout=HEARTBEAT_WAIT_SECONDS + 15.0)
    baseShown = str(Path(baseDir).resolve())
    shown = f"{name} ({executorId})" if name else executorId
    if args.clamp:
        print(f"Executor {shown} attached, confined to {baseShown}.", flush=True)
    else:
        print(
            f"Executor {shown} attached, unconfined; commands may run anywhere on "
            f"this machine as this user, starting in {baseShown}.",
            flush=True,
        )
    lastHeartbeat = time.monotonic()
    try:
        while True:
            try:
                response = client.get("/rush/next", params=claim_params(executorId, name))
                if response.status_code == 204:
                    now = time.monotonic()
                    if now - lastHeartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                        print(f"Executor {executorId} alive, polling.", flush=True)
                        lastHeartbeat = now
                    continue
                response.raise_for_status()
                submission = response.json()
                what = "terminal session" if submission.get("kind") == "session" else "command"
                print(
                    f"Claimed {what} {submission['submissionId']}: {submission['command']}",
                    flush=True,
                )
                submission_execute(
                    client,
                    submission,
                    baseDir,
                    timeoutSeconds,
                    maxChars,
                    clamp=args.clamp,
                    executorId=executorId,
                    watchClient=watchClient,
                )
            except httpx.HTTPError as error:
                print(f"Executor error: {error}", file=sys.stderr)
                time.sleep(5)
            except Exception:
                # Anything else, a malformed payload or a hostlib failure,
                # must not kill the daemon. Log the traceback and keep
                # polling.
                traceback.print_exc(file=sys.stderr)
                time.sleep(ERROR_BACKOFF_SECONDS)
    except KeyboardInterrupt:
        print("Executor stopped.", flush=True)


if __name__ == "__main__":
    executor_run()
