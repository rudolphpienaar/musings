"""Rush rendezvous store: pair submitters with executors.

The store holds submissions, the pending queue, and executor
presence. A submitter's request stays open on a per-submission
asyncio queue; the executor claims through the pending queue and
posts chunks and the final envelope into that queue. The store
never executes anything itself, and it never judges a working
directory either: the executor is the one party entitled to decide
what may run where on its own disk, so ``cwd`` passes through as the
submitter wrote it. See ``docs/comms.adoc``.

An executor is busy from the moment it claims a submission until it
posts the envelope, and the store knows that from its own records, so
it holds for every executor. What a protocol 2 executor adds is the
heartbeat: a long-poll it keeps open while a command runs, which
stamps its presence and is how a cancel request reaches it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.models.rush import (
    ExecutorStatus,
    RushChunk,
    RushError,
    RushResult,
    RushSubmission,
)

logger = logging.getLogger("musings.rush")

PROTOCOL_HEARTBEAT = 2
STREAM_CHECK_SECONDS = 1.0


class NoExecutorError(Exception):
    """Raised when a submission arrives with no executor attached."""


class ExecutorBusyError(Exception):
    """Raised when a submission arrives and every attached executor is running one."""


def seconds_describe(seconds: float) -> str:
    """Render a duration for a human, coarsely.

    Args:
        seconds: Elapsed seconds.

    Returns:
        ``"42s"``, ``"7m"``, or ``"3h12m"`` as the size warrants.
    """
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m"
    return f"{whole // 3600}h{(whole % 3600) // 60:02d}m"


class UnknownSubmissionError(Exception):
    """Raised when a chunk or result names an unknown submission."""


class UnclaimedSubmissionError(Exception):
    """Raised when a chunk or result names an unclaimed submission."""


@dataclass
class RushRecord:
    """Server-side state for one submission.

    Attributes:
        submission: The command handed to an executor.
        streamQueue: Chunks and the final envelope, in order.
        claimed: True once an executor has claimed the submission.
        executorId: Claiming executor, if any.
        createdAt: Monotonic timestamp of submission.
        claimedAt: Monotonic timestamp of the claim, or None.
        protocol: What the claiming executor said it speaks; 1 when it
            said nothing.
        finished: True once the executor has posted the envelope.
        streamClosed: True once nothing reads the stream any more,
            because it ended or the submitter went away.
        cancelRequestedAt: Monotonic timestamp of a cancel request, or
            None.
        wake: Set when a cancel is requested or the envelope arrives,
            which is what a parked heartbeat waits for.
    """

    submission: RushSubmission
    streamQueue: asyncio.Queue = field(default_factory=asyncio.Queue)
    claimed: bool = False
    executorId: str | None = None
    createdAt: float = field(default_factory=time.monotonic)
    claimedAt: float | None = None
    protocol: int = 1
    finished: bool = False
    streamClosed: bool = False
    cancelRequestedAt: float | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)


class RushStore:
    """In-memory rendezvous between submitters and executors."""

    def __init__(
        self,
        presenceWindowSeconds: float = 60.0,
        claimTimeoutSeconds: float = 60.0,
        nextWaitSeconds: float = 25.0,
        cancelGraceSeconds: float = 15.0,
    ) -> None:
        """Initialize an empty store.

        Args:
            presenceWindowSeconds: How recently an executor must have
                polled to count as attached.
            claimTimeoutSeconds: How long an unclaimed submission waits
                before its stream ends with an error.
            nextWaitSeconds: How long a ``/next`` long-poll waits.
            cancelGraceSeconds: How long a cancelled submission waits
                for its executor's envelope before the stream ends
                with an error.
        """
        self.presenceWindowSeconds = presenceWindowSeconds
        self.claimTimeoutSeconds = claimTimeoutSeconds
        self.nextWaitSeconds = nextWaitSeconds
        self.cancelGraceSeconds = cancelGraceSeconds
        self._records: dict[str, RushRecord] = {}
        self._pending: deque[str] = deque()
        self._executors: dict[str, float] = {}
        self._attachedAnnounced: set[str] = set()

    def executor_touch(self, executorId: str) -> None:
        """Record a poll from an executor.

        The first poll from an executor, or the first after it was
        reported lost, is logged as an attachment, so the server's own
        log carries the timeline of executors coming and going.

        Args:
            executorId: Executor identifier from the poll request.
        """
        self._executors[executorId] = time.monotonic()
        if executorId not in self._attachedAnnounced:
            self._attachedAnnounced.add(executorId)
            logger.info("rush executor %s attached", executorId)

    def presence_sweep(self) -> None:
        """Log executors that have fallen silent since they were announced.

        Called from every presence check and from the server's periodic
        sweeper, so a loss is logged within a sweep interval of the
        presence window expiring, whether or not anyone submits.
        """
        now = time.monotonic()
        for executorId in list(self._attachedAnnounced):
            elapsed = now - self._executors.get(executorId, 0.0)
            if elapsed > self.presenceWindowSeconds:
                self._attachedAnnounced.discard(executorId)
                logger.warning(
                    "rush executor %s lost; last poll %.0fs ago", executorId, elapsed
                )

    def executor_present(self) -> bool:
        """Report whether any executor has polled recently.

        Returns:
            True when at least one executor is within the window.
        """
        self.presence_sweep()
        now = time.monotonic()
        return any(now - seen <= self.presenceWindowSeconds for seen in self._executors.values())

    def record_running(self, executorId: str) -> RushRecord | None:
        """Find the submission an executor has claimed and not yet answered.

        Args:
            executorId: Executor to look up.

        Returns:
            The running record, or None when the executor is idle.
        """
        for record in self._records.values():
            if record.claimed and not record.finished and record.executorId == executorId:
                return record
        return None

    def executor_status(self) -> ExecutorStatus:
        """Report the most recently seen executor and how long ago that was.

        Returns:
            Attachment status; ``lastSeenSecondsAgo`` and ``executorId``
            are None when no executor has ever polled this run. The busy
            fields describe the submission that executor is running.
        """
        self.presence_sweep()
        if not self._executors:
            return ExecutorStatus(attached=False)
        executorId, seenAt = max(self._executors.items(), key=lambda item: item[1])
        now = time.monotonic()
        elapsed = now - seenAt
        attached = elapsed <= self.presenceWindowSeconds
        running = self.record_running(executorId) if attached else None
        return ExecutorStatus(
            attached=attached,
            lastSeenSecondsAgo=elapsed,
            executorId=executorId,
            busy=running is not None,
            submissionId=running.submission.submissionId if running else None,
            busySeconds=now - (running.claimedAt or now) if running else None,
        )

    def absence_describe(self) -> str:
        """Describe a missing executor for a fail-fast refusal.

        Returns:
            "No executor attached" followed by how long ago one was
            last heard from, or that none was seen this run.
        """
        status = self.executor_status()
        if status.lastSeenSecondsAgo is None:
            return "No executor attached (none seen since the server started)."
        return (
            f"No executor attached (last seen {seconds_describe(status.lastSeenSecondsAgo)} ago)."
        )

    def busy_describe(self, record: RushRecord) -> str:
        """Describe a busy executor for a refusal.

        Args:
            record: The submission the executor is running.

        Returns:
            The executor, the submission it is running, and for how long.
        """
        running = time.monotonic() - (record.claimedAt or record.createdAt)
        return (
            f"Executor {record.executorId} is attached but busy with submission "
            f"{record.submission.submissionId} (running {seconds_describe(running)})."
        )

    def sweep_stale(self) -> None:
        """End streams whose executor disappeared or never claimed.

        Claimed submissions whose executor has not polled within the
        presence window, and unclaimed submissions older than the
        claim timeout, receive an error line. Their records are
        dropped; a stale id still sitting in the pending queue is
        skipped when claimed.
        """
        now = time.monotonic()
        for submissionId, record in list(self._records.items()):
            if record.claimed:
                lastSeen = self._executors.get(record.executorId or "", 0.0)
                if now - lastSeen > self.presenceWindowSeconds:
                    record.streamQueue.put_nowait(
                        RushError(errors="Executor lost").model_dump()
                    )
                    del self._records[submissionId]
            elif now - record.createdAt > self.claimTimeoutSeconds:
                record.streamQueue.put_nowait(
                    RushError(errors="No executor claimed in time").model_dump()
                )
                del self._records[submissionId]

    def submission_create(self, command: str, cwd: str) -> RushRecord:
        """Create a submission, or fail fast with nobody free to run it.

        An executor runs one submission at a time, so a submission that
        arrives while every attached executor is running one is refused
        with the name of what is in the way, not queued behind it.

        Args:
            command: Command string for the executor to run.
            cwd: Working directory, passed through to the executor.

        Returns:
            The new record, already queued for claiming.

        Raises:
            NoExecutorError: When no executor has polled recently.
            ExecutorBusyError: When every attached executor is running
                a submission.
        """
        self.sweep_stale()
        if not self.executor_present():
            raise NoExecutorError(self.absence_describe())
        now = time.monotonic()
        attached = sorted(
            (
                (seenAt, executorId)
                for executorId, seenAt in self._executors.items()
                if now - seenAt <= self.presenceWindowSeconds
            ),
            reverse=True,
        )
        running = [self.record_running(executorId) for _, executorId in attached]
        if all(record is not None for record in running):
            raise ExecutorBusyError(self.busy_describe(running[0]))
        submission = RushSubmission(
            submissionId=uuid.uuid4().hex,
            command=command,
            cwd=cwd,
        )
        record = RushRecord(submission=submission)
        self._records[submission.submissionId] = record
        self._pending.append(submission.submissionId)
        return record

    async def submission_claim(
        self,
        executorId: str,
        isDisconnected: Callable[[], Awaitable[bool]] | None = None,
        protocol: int = 1,
    ) -> RushSubmission | None:
        """Claim the next pending submission, waiting if necessary.

        A long-poll whose executor has gone away must never claim: the
        submission would be marked claimed by a process that will not
        run it, and the submitter would wait on a stream nobody feeds
        until the presence window expired. So before each claim the
        wait asks whether the requesting connection is still there.

        Args:
            executorId: Claiming executor, recorded for presence.
            isDisconnected: Awaitable probe for the requesting
                connection having dropped; None means never.
            protocol: What the executor says it speaks. From 2 up it
                heartbeats while running and can be cancelled.

        Returns:
            The claimed submission, or None when the wait expires or
            the connection dropped.
        """
        self.executor_touch(executorId)
        self.sweep_stale()
        deadline = time.monotonic() + self.nextWaitSeconds
        while True:
            if isDisconnected is not None and await isDisconnected():
                return None
            while self._pending:
                submissionId = self._pending.popleft()
                record = self._records.get(submissionId)
                if record is None:
                    continue
                if time.monotonic() - record.createdAt > self.claimTimeoutSeconds:
                    record.streamQueue.put_nowait(
                        RushError(errors="No executor claimed in time").model_dump()
                    )
                    del self._records[submissionId]
                    continue
                record.claimed = True
                record.executorId = executorId
                record.claimedAt = time.monotonic()
                record.protocol = protocol
                return record.submission
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(remaining, 0.5))

    def record_claimed(self, submissionId: str) -> RushRecord:
        """Look up a submission an executor is entitled to post to.

        Args:
            submissionId: Target submission.

        Returns:
            The claimed, unfinished record.

        Raises:
            UnknownSubmissionError: When the submission is unknown or
                already answered.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self._records.get(submissionId)
        if record is None or record.finished:
            raise UnknownSubmissionError(submissionId)
        if not record.claimed:
            raise UnclaimedSubmissionError(submissionId)
        return record

    def chunk_post(self, submissionId: str, chunk: RushChunk) -> None:
        """Append an output chunk to a submission's stream.

        A chunk for a stream nobody reads any more is accepted and
        dropped: the command is still running, and its executor is not
        at fault for the submitter having left.

        Args:
            submissionId: Target submission.
            chunk: Output chunk to deliver.

        Raises:
            UnknownSubmissionError: When the submission is unknown.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self.record_claimed(submissionId)
        if not record.streamClosed:
            record.streamQueue.put_nowait(chunk.model_dump())

    def result_post(self, submissionId: str, result: RushResult) -> None:
        """Close a submission's stream with the result envelope.

        The envelope ends the executor's busy state. A record whose
        stream nobody reads is dropped here, since the envelope was the
        last thing it was kept for.

        Args:
            submissionId: Target submission.
            result: Final execution envelope.

        Raises:
            UnknownSubmissionError: When the submission is unknown.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self.record_claimed(submissionId)
        record.finished = True
        record.wake.set()
        if record.streamClosed:
            self._records.pop(submissionId, None)
        else:
            record.streamQueue.put_nowait(result.model_dump())

    async def heartbeat_wait(self, executorId: str, submissionId: str, waitSeconds: float) -> bool:
        """Stamp a working executor's presence and tell it whether to stop.

        The call parks until a cancel is requested, the envelope is
        posted, or the wait expires, so a cancel reaches the executor in
        a round-trip and not at its next scheduled visit. Presence is
        stamped on arrival and again on return.

        Args:
            executorId: Executor sending the heartbeat.
            submissionId: Submission it is running.
            waitSeconds: Longest the call may park.

        Returns:
            True when the submission should be stopped.

        Raises:
            UnknownSubmissionError: When the submission is unknown or
                already answered.
            UnclaimedSubmissionError: When this executor does not hold
                the claim.
        """
        self.executor_touch(executorId)
        record = self.record_claimed(submissionId)
        if record.executorId != executorId:
            raise UnclaimedSubmissionError(submissionId)
        if waitSeconds > 0 and not record.wake.is_set():
            try:
                await asyncio.wait_for(record.wake.wait(), timeout=waitSeconds)
            except asyncio.TimeoutError:
                pass
        self.executor_touch(executorId)
        return record.cancelRequestedAt is not None

    def submission_cancel(self, submissionId: str) -> str:
        """Ask for a submission to be stopped.

        What can be promised depends on who holds it. Nobody: it is
        removed and its stream ends. A protocol 2 executor: it is told
        through its heartbeat, and its envelope closes the stream. A
        protocol 1 executor: it cannot be told, so the stream ends with
        an error that says so, and the record stays until that executor
        answers or is lost, because it is still busy.

        Args:
            submissionId: Submission to stop.

        Returns:
            ``cancelled``, ``cancelling`` or ``unconfirmed``.

        Raises:
            UnknownSubmissionError: When the submission is unknown or
                already answered.
        """
        record = self._records.get(submissionId)
        if record is None or record.finished:
            raise UnknownSubmissionError(submissionId)
        if not record.claimed:
            record.streamQueue.put_nowait(
                RushError(errors="Cancelled before an executor claimed it.").model_dump()
            )
            del self._records[submissionId]
            return "cancelled"
        confirmable = record.protocol >= PROTOCOL_HEARTBEAT
        if record.cancelRequestedAt is None:
            record.cancelRequestedAt = time.monotonic()
            record.wake.set()
            if not confirmable:
                record.streamQueue.put_nowait(
                    RushError(
                        errors="Cancel requested, but this executor cannot confirm one; "
                        "the command may still be running."
                    ).model_dump()
                )
        return "cancelling" if confirmable else "unconfirmed"

    async def stream_lines(self, submissionId: str):
        """Yield a submission's stream as JSON lines.

        The generator ends the stream itself when nothing claims the
        submission in time, when a claimed executor stops stamping its
        presence, or when a cancelled executor does not answer within
        the grace period: each yields an error line, since a stream
        ending without a result envelope means unknown outcome.

        When the stream ends for any reason, including the submitter
        going away, the record is kept only if a command is still
        running under it, so that its executor stays busy until it
        answers.

        Args:
            submissionId: Submission whose stream to drain.

        Yields:
            One JSON line per chunk, ending with the result or error
            envelope, each newline-terminated.
        """
        record = self._records.get(submissionId)
        if record is None:
            yield json.dumps(RushError(errors="Unknown submission").model_dump()) + "\n"
            return
        try:
            while not record.claimed:
                if submissionId not in self._records:
                    break
                if time.monotonic() - record.createdAt > self.claimTimeoutSeconds:
                    yield json.dumps(
                        RushError(errors="No executor claimed in time").model_dump()
                    ) + "\n"
                    self._records.pop(submissionId, None)
                    return
                await asyncio.sleep(0.1)
            while True:
                try:
                    item = await asyncio.wait_for(
                        record.streamQueue.get(),
                        timeout=min(self.presenceWindowSeconds, STREAM_CHECK_SECONDS),
                    )
                except asyncio.TimeoutError:
                    now = time.monotonic()
                    lastSeen = self._executors.get(record.executorId or "", 0.0)
                    if now - lastSeen > self.presenceWindowSeconds:
                        yield json.dumps(RushError(errors="Executor lost").model_dump()) + "\n"
                        self._records.pop(submissionId, None)
                        return
                    requestedAt = record.cancelRequestedAt
                    if requestedAt is not None and now - requestedAt > self.cancelGraceSeconds:
                        yield json.dumps(
                            RushError(
                                errors="Cancel requested, but the executor did not confirm within "
                                f"{seconds_describe(self.cancelGraceSeconds)}; the command may "
                                "still be running."
                            ).model_dump()
                        ) + "\n"
                        return
                    continue
                yield json.dumps(item) + "\n"
                if item.get("type") in ("result", "error"):
                    return
        finally:
            record.streamClosed = True
            if record.finished or not record.claimed:
                self._records.pop(submissionId, None)


_RUSH_STORE: RushStore | None = None


def rush_store_get() -> RushStore:
    """Return the process-wide rendezvous store.

    Returns:
        The shared store.
    """
    global _RUSH_STORE
    if _RUSH_STORE is None:
        _RUSH_STORE = RushStore()
    return _RUSH_STORE
