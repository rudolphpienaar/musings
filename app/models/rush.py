"""Rush models: synchronous command rendezvous payloads.

The ``/rush`` contract pairs one submitter POST with one attached
executor. The submitter's request stays open while the executor runs
the command; output arrives as JSON lines, and the final line is the
execution envelope. See ``docs/comms.adoc`` for the full contract.

The contract is versioned by what the executor says of itself. An
executor that claims with ``protocol=2`` heartbeats while it runs a
submission and honours a cancel; one that says nothing is protocol 1,
the executor as first shipped, and is served exactly as it always was.

Protocol 3 adds terminal sessions: a submission of kind ``session``
asks the executor for a pseudo-terminal with a shell in it, and bytes
then travel both ways until the shell exits. Sessions are handed only
to executors that claim with ``protocol=3``; nothing about a command
submission changes.

An executor may also carry a name, and a submission a target. A name is
an address a person types, ``muse`` or ``duet``; the executor's
identifier stays what it was, the identity of one process.
"""

from __future__ import annotations

import base64
import binascii
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# An executor's name, and so a submission's target: short, lowercase, and safe
# to type at a prompt or put in a URL.
NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"

# A terminal type as terminfo names them, relayed into the far side's TERM.
TERM_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$"
WINDOW_MAX = 2000


def base64_check(value: str) -> str:
    """Refuse a payload that is not base64, before it is relayed.

    Args:
        value: The field as received.

    Returns:
        The same value.

    Raises:
        ValueError: When it does not decode.
    """
    try:
        base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("not valid base64") from error
    return value


class RushSubmitRequest(BaseModel):
    """Payload for submitting a command to ``/rush``.

    Attributes:
        command: Command string for the executor to run.
        cwd: Working directory for the command, as the executor will
            interpret it: an absolute path on the executor's machine,
            or a path relative to the executor's base directory. Empty
            means the base itself. The server relays it unjudged.
        target: Name of the executor that must run the command. None
            leaves it to whichever attached executor claims it first.
    """

    command: str = Field(min_length=1)
    cwd: str = ""
    target: str | None = Field(default=None, pattern=NAME_PATTERN)


class RushSubmission(BaseModel):
    """A command handed to an executor.

    Attributes:
        submissionId: Server-assigned identifier for this submission.
        command: Command string to run.
        cwd: Working directory, as submitted.
        target: The executor name the submitter asked for, or None.
        kind: ``command`` for a command to run to completion, which is
            all an executor below protocol 3 is ever handed;
            ``session`` for a terminal session.
        rows: Terminal height for a session, else None.
        cols: Terminal width for a session, else None.
        term: Terminal type for a session, else None.
        streams: True on a session when this server offers the streamed
            session routes, so an executor that knows them (protocol 4)
            can use them without first asking. An older executor ignores
            the field and uses the request-per-piece routes.
    """

    submissionId: str
    command: str
    cwd: str
    target: str | None = None
    kind: Literal["command", "session"] = "command"
    rows: int | None = None
    cols: int | None = None
    term: str | None = None
    streams: bool = False


class RushChunk(BaseModel):
    """One streamed output chunk.

    Attributes:
        stream: Which stream the chunk came from.
        data: Raw output text for this chunk.
    """

    stream: Literal["stdout", "stderr"]
    data: str


class RushResult(BaseModel):
    """Execution envelope closing an ``/rush`` stream.

    Attributes:
        type: Always ``result``; distinguishes the envelope from
            output chunks on the same stream.
        status: True when the program started and exited 0.
        returncode: Exit status, or None when the program could not
            be started.
        stdout: Complete standard output, as captured by the executor.
        stderr: Complete standard error, as captured by the executor.
        errors: Why a failed run failed, in words.
        truncated: True when output was capped by the executor.
        durationSeconds: How long the command ran.
        cancelled: True when the command was stopped on request before
            it ended. Absent from a protocol 1 executor, which cannot
            cancel, and so False.
    """

    type: Literal["result"] = "result"
    status: bool
    returncode: int | None
    stdout: str
    stderr: str
    errors: list[str] = []
    truncated: bool = False
    durationSeconds: float = 0.0
    cancelled: bool = False


class RushError(BaseModel):
    """Error line ending an ``/rush`` stream without a result.

    A stream ending this way means the outcome is unknown: the
    command may still be running on an executor that disappeared.

    Attributes:
        type: Always ``error``.
        errors: What went wrong, in words.
    """

    type: Literal["error"] = "error"
    errors: str


class ExecutorStatus(BaseModel):
    """Whether a rush executor is attached to this service.

    An executor counts as attached when it has hit ``GET /rush/next``
    within the server's presence window. Unlike the jobs API, ``/rush``
    fails fast without one, so this is the thing to look at when a
    submission is refused: it says how long ago the last executor was
    heard from, which separates a restart gap of seconds from an
    executor that has been gone for hours.

    Attributes:
        attached: True when an executor polled within the window.
        lastSeenSecondsAgo: Seconds since the most recent poll by any
            executor, or None when none has polled this run.
        executorId: Identifier of the most recently seen executor, or
            None when none has polled this run.
        name: The name that executor claims under, or None for one
            that has none; when a name was asked about, that name.
        protocol: What that executor said it speaks on its last claim:
            1 for one that said nothing, 2 for heartbeat and cancel,
            3 for terminal sessions as well.
        busy: True when that executor is attached and running a
            submission, so that a new one would be refused.
        submissionId: The submission it is running, or None when idle.
        busySeconds: How long it has been running that submission, or
            None when idle.
    """

    attached: bool
    lastSeenSecondsAgo: float | None = None
    executorId: str | None = None
    name: str | None = None
    protocol: int = 1
    busy: bool = False
    submissionId: str | None = None
    busySeconds: float | None = None


class ExecutorList(BaseModel):
    """Every executor the server has heard from recently.

    Attributes:
        executors: One status per executor process, attached ones
            first. Two processes may share a name: they are then two
            hands for the same target.
    """

    executors: list[ExecutorStatus]


class RushHeartbeat(BaseModel):
    """An executor's sign of life while it runs a submission.

    Attributes:
        executorId: The executor sending it.
        submissionId: The submission it is running.
    """

    executorId: str = Field(min_length=1)
    submissionId: str = Field(min_length=1)


class RushHeartbeatReply(BaseModel):
    """What the server tells a heartbeating executor.

    Attributes:
        cancel: True when the submitter asked for the submission to be
            stopped; the executor kills the command and posts its
            envelope.
    """

    cancel: bool = False


class RushCancelReply(BaseModel):
    """The outcome of a cancel request.

    Attributes:
        status: ``cancelled`` when the submission had not been claimed
            and is now gone; ``cancelling`` when the executor running
            it has been told and its envelope will close the stream;
            ``unconfirmed`` when a protocol 1 executor is running it,
            which cannot be told, so the stream is closed with an error
            and the command may still be running.
    """

    status: Literal["cancelled", "cancelling", "unconfirmed"]


class SessionOpenRequest(BaseModel):
    """Payload for opening a terminal session with ``POST /rush/sessions``.

    Attributes:
        target: Name of the executor that must host the session, or
            None for whichever capable executor claims it first.
        cwd: Directory the shell starts in, as the executor will
            interpret it; empty means its base directory.
        command: What to run in the terminal. Empty means the
            executor's interactive shell.
        rows: Terminal height in character cells.
        cols: Terminal width in character cells.
        term: Terminal type, which becomes ``TERM`` on the far side.
    """

    target: str | None = Field(default=None, pattern=NAME_PATTERN)
    cwd: str = ""
    command: str = ""
    rows: int = Field(default=24, ge=1, le=WINDOW_MAX)
    cols: int = Field(default=80, ge=1, le=WINDOW_MAX)
    term: str = Field(default="xterm-256color", pattern=TERM_PATTERN)


class SessionBytes(BaseModel):
    """Bytes for or from a session's terminal.

    Terminal traffic is bytes, not text: control characters, escape
    sequences, and multi-byte characters split anywhere. It travels
    base64-encoded so that JSON never has to interpret it.

    Attributes:
        data: The bytes, base64-encoded.
    """

    data: str

    _data_check = field_validator("data")(base64_check)


class SessionResize(BaseModel):
    """A new window size for a session's terminal.

    Attributes:
        rows: Terminal height in character cells.
        cols: Terminal width in character cells.
    """

    rows: int = Field(ge=1, le=WINDOW_MAX)
    cols: int = Field(ge=1, le=WINDOW_MAX)


class SessionEvent(BaseModel):
    """One thing the submitter did, delivered to the executor in order.

    Attributes:
        type: ``input`` for bytes to write to the terminal, ``resize``
            for a new window size, ``hangup`` for the submitter having
            closed the session or gone away.
        data: Base64 bytes, for ``input``.
        rows: New height, for ``resize``.
        cols: New width, for ``resize``.
    """

    type: Literal["input", "resize", "hangup"]
    data: str | None = None
    rows: int | None = None
    cols: int | None = None


class SessionStreamLine(BaseModel):
    """One line of the executor's events stream.

    Attributes:
        type: ``input``, ``resize`` or ``hangup`` for an event from the
            submitter; ``keepalive`` for a line that only shows the stream
            is alive; ``end`` as the last line, when the session is over.
        seq: Position of an event in the session, from 1. An executor
            that loses the stream reopens it with ``after`` set to the
            last one it received. None on ``keepalive`` and ``end``.
        data: Base64 bytes of an ``input`` event.
        rows: Height of a ``resize`` event.
        cols: Width of a ``resize`` event.
    """

    type: Literal["input", "resize", "hangup", "keepalive", "end"]
    seq: int | None = None
    data: str | None = None
    rows: int | None = None
    cols: int | None = None


class SessionEvents(BaseModel):
    """What an executor's events long-poll returns.

    Attributes:
        events: Events since the last poll, oldest first; empty when
            the wait expired with nothing to deliver.
    """

    events: list[SessionEvent] = []


class SessionExit(BaseModel):
    """How a session's terminal ended, posted by the executor.

    Attributes:
        returncode: The exit status of what ran in the terminal, or
            None when it could not be started.
        signal: The signal that ended it, when one did, else None.
        errors: Why a session that could not start did not, in words.
    """

    returncode: int | None
    signal: int | None = None
    errors: list[str] = []


class SessionUploadLine(BaseModel):
    """One line of the executor's streamed output.

    Exactly one field is set on a meaningful line. A line with neither
    is a keepalive.

    Attributes:
        data: Base64 bytes the terminal produced.
        exit: How the terminal ended; the last line of the stream.
    """

    data: str | None = None
    exit: SessionExit | None = None


class SessionUploadReply(BaseModel):
    """What the server answers when a streamed output body ends.

    Attributes:
        pieces: How many pieces of output it relayed.
        exited: Whether the body carried the exit line.
    """

    pieces: int
    exited: bool


class SessionExitLine(SessionExit):
    """The line that closes a session's stream.

    Attributes:
        type: Always ``exit``; distinguishes it from output lines.
    """

    type: Literal["exit"] = "exit"


class SessionOutputLine(SessionBytes):
    """One line of a session's stream: bytes the terminal produced.

    Attributes:
        type: Always ``output``.
    """

    type: Literal["output"] = "output"
