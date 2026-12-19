"""Rush models: synchronous command rendezvous payloads.

The ``/rush`` contract pairs one submitter POST with one attached
executor. The submitter's request stays open while the executor runs
the command; output arrives as JSON lines, and the final line is the
execution envelope. See ``docs/comms.adoc`` for the full contract.

The contract is versioned by what the executor says of itself. An
executor that claims with ``protocol=2`` heartbeats while it runs a
submission and honours a cancel; one that says nothing is protocol 1,
the executor as first shipped, and is served exactly as it always was.

An executor may also carry a name, and a submission a target. A name is
an address a person types, ``muse`` or ``duet``; the executor's
identifier stays what it was, the identity of one process.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# An executor's name, and so a submission's target: short, lowercase, and safe
# to type at a prompt or put in a URL.
NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"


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
    """

    submissionId: str
    command: str
    cwd: str
    target: str | None = None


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
