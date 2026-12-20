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

An executor may claim under a name, and a submission may carry a
target. A named executor takes submissions targeted at its name and
untargeted ones; an unnamed executor takes only untargeted ones. Two
executors under one name are a pool for that target, which is also
what a restarted executor briefly is with its former self.

A terminal session is a submission of another kind, held by the same
record and the same rules of presence, target and busy. What it adds
is a second queue, running the other way: input, resize and hangup
events from the submitter, which the executor collects by long-poll
and applies to the terminal in order.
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
    ExecutorList,
    ExecutorStatus,
    RushChunk,
    RushError,
    RushResult,
    RushSubmission,
    SessionEvent,
    SessionExit,
    SessionExitLine,
    SessionOpenRequest,
    SessionOutputLine,
)

logger = logging.getLogger("musings.rush")

PROTOCOL_HEARTBEAT = 2
PROTOCOL_SESSION = 3
EVENT_TAIL_LENGTH = 4096
STREAM_END_TYPES = ("result", "error", "exit")
STREAM_CHECK_SECONDS = 1.0
EXECUTOR_FORGET_SECONDS = 3600.0


class NoExecutorError(Exception):
    """Raised when a submission arrives with no executor attached."""


class ExecutorBusyError(Exception):
    """Raised when a submission arrives and every attached executor is running one."""


class SessionUnsupportedError(Exception):
    """Raised when a session is asked of executors that cannot host a terminal."""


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
        events: For a session, what the submitter has done since the
            executor last asked, oldest first.
        eventsWake: Set when an event is queued or the session ends,
            which is what a parked events poll waits for.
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
    events: deque[SessionEvent] = field(default_factory=deque)
    eventSeq: int = 0
    eventTail: deque[tuple[int, SessionEvent]] = field(
        default_factory=lambda: deque(maxlen=EVENT_TAIL_LENGTH)
    )
    eventsWake: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def isSession(self) -> bool:
        """True when the submission is a terminal session."""
        return self.submission.kind == "session"

    def finish(self) -> None:
        """Mark the submission answered, and release whoever waits on it."""
        self.finished = True
        self.wake.set()
        self.eventsWake.set()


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
        self._executorNames: dict[str, str | None] = {}
        self._executorProtocols: dict[str, int] = {}
        self._attachedAnnounced: set[str] = set()

    def executor_touch(self, executorId: str) -> None:
        """Record a sign of life from an executor.

        The first from an executor, or the first after it was reported
        lost, is logged as an attachment, so the server's own log
        carries the timeline of executors coming and going.

        Args:
            executorId: Executor identifier from the request.
        """
        self._executors[executorId] = time.monotonic()
        self._executorNames.setdefault(executorId, None)
        if executorId not in self._attachedAnnounced:
            self._attachedAnnounced.add(executorId)
            logger.info("rush executor %s attached", self.executor_describe(executorId))

    def executor_register(self, executorId: str, name: str | None, protocol: int = 1) -> None:
        """Record a claim poll from an executor, with what it says of itself.

        Args:
            executorId: Executor identifier from the poll request.
            name: Name it claims under, or None for an unnamed one.
            protocol: What it says it speaks; 1 when it said nothing.
        """
        self._executorNames[executorId] = name
        self._executorProtocols[executorId] = protocol
        self.executor_touch(executorId)

    def executor_describe(self, executorId: str) -> str:
        """Name an executor for a log line or a refusal.

        Args:
            executorId: Executor identifier.

        Returns:
            ``muse (host-123)`` for a named executor, the bare
            identifier for an unnamed one.
        """
        name = self._executorNames.get(executorId)
        return f"{name} ({executorId})" if name else executorId

    def executors_attached(self, target: str | None = None) -> list[str]:
        """List the executors within the presence window, most recent first.

        Args:
            target: A name to restrict the list to, or None for all.

        Returns:
            Executor identifiers.
        """
        now = time.monotonic()
        attached = sorted(
            (
                (seenAt, executorId)
                for executorId, seenAt in self._executors.items()
                if now - seenAt <= self.presenceWindowSeconds
                and (target is None or self._executorNames.get(executorId) == target)
            ),
            reverse=True,
        )
        return [executorId for _, executorId in attached]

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
                    "rush executor %s lost; last poll %.0fs ago",
                    self.executor_describe(executorId),
                    elapsed,
                )
        self.executors_forget(now)

    def executors_forget(self, now: float) -> None:
        """Drop executors silent for an hour, keeping the last one of each name.

        An executor's identifier is the identity of one process, so
        every restart leaves one behind. The most recent of each name,
        and of the unnamed, is kept however old, because "last seen two
        days ago" is the thing a refusal has to be able to say.

        Args:
            now: Current monotonic time.
        """
        latest: dict[str | None, str] = {}
        for executorId, seenAt in self._executors.items():
            name = self._executorNames.get(executorId)
            if name not in latest or seenAt > self._executors[latest[name]]:
                latest[name] = executorId
        for executorId, seenAt in list(self._executors.items()):
            if now - seenAt > EXECUTOR_FORGET_SECONDS and executorId not in latest.values():
                del self._executors[executorId]
                self._executorNames.pop(executorId, None)
                self._executorProtocols.pop(executorId, None)

    def executor_present(self, target: str | None = None) -> bool:
        """Report whether an executor has polled recently.

        Args:
            target: A name to ask about, or None for any executor.

        Returns:
            True when at least one such executor is within the window.
        """
        self.presence_sweep()
        return bool(self.executors_attached(target))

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

    def status_build(self, executorId: str) -> ExecutorStatus:
        """Describe one executor.

        Args:
            executorId: Executor identifier, known to the store.

        Returns:
            Its attachment, its name, and what it is running.
        """
        now = time.monotonic()
        elapsed = now - self._executors[executorId]
        attached = elapsed <= self.presenceWindowSeconds
        running = self.record_running(executorId) if attached else None
        return ExecutorStatus(
            attached=attached,
            lastSeenSecondsAgo=elapsed,
            executorId=executorId,
            name=self._executorNames.get(executorId),
            protocol=self._executorProtocols.get(executorId, 1),
            busy=running is not None,
            submissionId=running.submission.submissionId if running else None,
            busySeconds=now - (running.claimedAt or now) if running else None,
        )

    def executor_status(self, name: str | None = None) -> ExecutorStatus:
        """Report the most recently seen executor and how long ago that was.

        Args:
            name: A name to ask about, or None for any executor.

        Returns:
            Attachment status; ``lastSeenSecondsAgo`` and ``executorId``
            are None when no such executor has polled this run. The busy
            fields describe the submission that executor is running.
        """
        self.presence_sweep()
        known = [
            executorId
            for executorId in self._executors
            if name is None or self._executorNames.get(executorId) == name
        ]
        if not known:
            return ExecutorStatus(attached=False, name=name)
        return self.status_build(max(known, key=lambda executorId: self._executors[executorId]))

    def executors_list(self) -> ExecutorList:
        """List every executor the store still remembers.

        Returns:
            One status per executor process, attached ones first, then
            by name, then most recently seen.
        """
        self.presence_sweep()
        statuses = [self.status_build(executorId) for executorId in self._executors]
        statuses.sort(
            key=lambda status: (
                not status.attached,
                status.name is None,
                status.name or "",
                status.lastSeenSecondsAgo or 0.0,
            )
        )
        return ExecutorList(executors=statuses)

    def absence_describe(self, target: str | None = None) -> str:
        """Describe a missing executor for a fail-fast refusal.

        Args:
            target: The name that was asked for, or None for any.

        Returns:
            That no executor, or none of that name, is attached, and
            how long ago one was last heard from; for a name, also
            which names are attached.
        """
        status = self.executor_status(target)
        subject = f"No executor named '{target}' attached" if target else "No executor attached"
        if status.lastSeenSecondsAgo is None:
            reason = f"{subject} (none seen since the server started)."
        else:
            reason = f"{subject} (last seen {seconds_describe(status.lastSeenSecondsAgo)} ago)."
        if target is None:
            return reason
        names = sorted(
            {
                self._executorNames.get(executorId) or "(unnamed)"
                for executorId in self.executors_attached()
            }
        )
        return f"{reason} Attached: {', '.join(names) if names else 'none'}."

    def busy_describe(self, record: RushRecord) -> str:
        """Describe a busy executor for a refusal.

        Args:
            record: The submission the executor is running.

        Returns:
            The executor, the submission it is running, and for how long.
        """
        running = time.monotonic() - (record.claimedAt or record.createdAt)
        what = "terminal session" if record.isSession else "submission"
        return (
            f"Executor {self.executor_describe(record.executorId or '')} is attached but busy "
            f"with {what} {record.submission.submissionId} "
            f"(running {seconds_describe(running)})."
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

    def submission_create(self, command: str, cwd: str, target: str | None = None) -> RushRecord:
        """Create a submission, or fail fast with nobody free to run it.

        An executor runs one submission at a time, so a submission that
        arrives while every executor that could take it is running one
        is refused with the name of what is in the way, not queued
        behind it. With a target, only executors of that name count.

        Args:
            command: Command string for the executor to run.
            cwd: Working directory, passed through to the executor.
            target: Name of the executor that must run it, or None for
                any.

        Returns:
            The new record, already queued for claiming.

        Raises:
            NoExecutorError: When no executor, or none of that name,
                has polled recently.
            ExecutorBusyError: When every such executor is running a
                submission.
        """
        self.sweep_stale()
        if not self.executor_present(target):
            raise NoExecutorError(self.absence_describe(target))
        running = [self.record_running(executorId) for executorId in self.executors_attached(target)]
        if all(record is not None for record in running):
            raise ExecutorBusyError(self.busy_describe(running[0]))
        submission = RushSubmission(
            submissionId=uuid.uuid4().hex,
            command=command,
            cwd=cwd,
            target=target,
        )
        record = RushRecord(submission=submission)
        self._records[submission.submissionId] = record
        self._pending.append(submission.submissionId)
        return record

    def session_create(self, request: SessionOpenRequest) -> RushRecord:
        """Create a terminal session, or fail fast with nobody able to host it.

        The rules are those of a command, with one more: only an
        executor that claims with protocol 3 can host a terminal, so
        the others do not count, and when none of the attached ones can
        the refusal says so.

        Args:
            request: Where the session should run and the terminal it
                should have.

        Returns:
            The new record, already queued for claiming.

        Raises:
            NoExecutorError: When no executor, or none of that name,
                has polled recently.
            SessionUnsupportedError: When executors are attached but
                none of them can host a terminal.
            ExecutorBusyError: When every one that can is running a
                submission.
        """
        self.sweep_stale()
        target = request.target
        if not self.executor_present(target):
            raise NoExecutorError(self.absence_describe(target))
        attached = self.executors_attached(target)
        capable = [
            executorId
            for executorId in attached
            if self._executorProtocols.get(executorId, 1) >= PROTOCOL_SESSION
        ]
        if not capable:
            raise SessionUnsupportedError(
                f"Executor {self.executor_describe(attached[0])} is attached but cannot host a "
                f"terminal session (protocol {self._executorProtocols.get(attached[0], 1)}, "
                f"needs {PROTOCOL_SESSION}); upgrade it, or use line mode."
            )
        running = [self.record_running(executorId) for executorId in capable]
        if all(record is not None for record in running):
            raise ExecutorBusyError(self.busy_describe(running[0]))
        submission = RushSubmission(
            submissionId=uuid.uuid4().hex,
            command=request.command,
            cwd=request.cwd,
            target=target,
            kind="session",
            rows=request.rows,
            cols=request.cols,
            term=request.term,
            streams=True,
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
        name: str | None = None,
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
            name: The name the executor claims under. It takes
                submissions targeted at that name and untargeted ones;
                None takes only untargeted ones.

        Returns:
            The claimed submission, or None when the wait expires or
            the connection dropped.
        """
        self.executor_register(executorId, name, protocol)
        self.sweep_stale()
        deadline = time.monotonic() + self.nextWaitSeconds
        while True:
            if isDisconnected is not None and await isDisconnected():
                return None
            # Oldest first, passing over what is addressed to someone else.
            for submissionId in list(self._pending):
                record = self._records.get(submissionId)
                if record is None:
                    self._pending.remove(submissionId)
                    continue
                if time.monotonic() - record.createdAt > self.claimTimeoutSeconds:
                    record.streamQueue.put_nowait(
                        RushError(errors="No executor claimed in time").model_dump()
                    )
                    del self._records[submissionId]
                    self._pending.remove(submissionId)
                    continue
                if record.submission.target not in (None, name):
                    continue
                if record.isSession and protocol < PROTOCOL_SESSION:
                    continue
                self._pending.remove(submissionId)
                record.claimed = True
                record.executorId = executorId
                record.claimedAt = time.monotonic()
                record.protocol = protocol
                return record.submission
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(remaining, 0.5))

    def record_claimed(self, submissionId: str, kind: str = "command") -> RushRecord:
        """Look up a submission an executor is entitled to post to.

        Args:
            submissionId: Target submission.
            kind: The kind the caller's route is for. A command's
                routes do not accept a session's identifier, nor a
                session's a command's.

        Returns:
            The claimed, unfinished record.

        Raises:
            UnknownSubmissionError: When the submission is unknown,
                already answered, or of the other kind.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self._records.get(submissionId)
        if record is None or record.finished or record.submission.kind != kind:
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
        record.finish()
        if record.streamClosed:
            self._records.pop(submissionId, None)
        else:
            record.streamQueue.put_nowait(result.model_dump())

    def session_event_post(self, sessionId: str, event: SessionEvent) -> None:
        """Queue something the submitter did, for the executor to apply.

        Events are accepted before the session is claimed as well, so
        that what is typed while an executor is on its way is not lost.

        Args:
            sessionId: Target session.
            event: Input bytes, a resize, or a hangup.

        Raises:
            UnknownSubmissionError: When there is no such session, or
                it has ended.
        """
        record = self._records.get(sessionId)
        if record is None or record.finished or not record.isSession:
            raise UnknownSubmissionError(sessionId)
        self.event_queue(record, event)

    def event_queue(self, record: RushRecord, event: SessionEvent) -> None:
        """Queue an event for a session's executor, by either way it listens.

        The long-poll takes events from ``events`` and forgets them. The
        stream is given them from ``eventTail`` by sequence number, so an
        executor whose stream broke can ask again for what it missed.

        Args:
            record: The session's record.
            event: The event to queue.
        """
        record.eventSeq += 1
        record.events.append(event)
        record.eventTail.append((record.eventSeq, event))
        record.eventsWake.set()

    async def session_events_since(
        self, executorId: str, sessionId: str, after: int, waitSeconds: float
    ) -> list[tuple[int, SessionEvent]]:
        """Wait for a session's events numbered above a cursor, for the events stream.

        Args:
            executorId: The executor asking; it must be the one that
                claimed the session.
            sessionId: The session.
            after: Sequence number of the last event the executor has;
                0 for none.
            waitSeconds: How long to park when there is nothing newer.

        Returns:
            ``(seq, event)`` pairs above ``after``, oldest first; empty
            when the wait expired. Events older than the retained tail
            cannot be returned.

        Raises:
            UnknownSubmissionError: If the session is gone or has ended.
            UnclaimedSubmissionError: If another executor holds it.
        """
        self.executor_touch(executorId)
        record = self.record_claimed(sessionId, "session")
        if record.executorId != executorId:
            raise UnclaimedSubmissionError(sessionId)
        pending = [pair for pair in record.eventTail if pair[0] > after]
        if not pending and waitSeconds > 0:
            # No await separates the check above from this clear, so an
            # event cannot be queued in between and then slept through.
            record.eventsWake.clear()
            try:
                await asyncio.wait_for(record.eventsWake.wait(), timeout=waitSeconds)
            except asyncio.TimeoutError:
                pass
            pending = [pair for pair in record.eventTail if pair[0] > after]
        self.executor_touch(executorId)
        # The stream is this session's listener, so the long-poll's queue
        # would otherwise only grow.
        record.events.clear()
        return pending

    async def session_events_wait(
        self, executorId: str, sessionId: str, waitSeconds: float
    ) -> list[SessionEvent]:
        """Hand a session's executor what the submitter has done, waiting if nothing yet.

        This is the executor's ear for the length of a session, and
        each call stamps its presence on arrival and on return, so a
        session needs no separate heartbeat.

        Args:
            executorId: Executor hosting the session.
            sessionId: The session.
            waitSeconds: Longest the call may park with nothing to
                deliver.

        Returns:
            Events since the last call, oldest first; empty when the
            wait expired.

        Raises:
            UnknownSubmissionError: When there is no such session, or
                it has ended.
            UnclaimedSubmissionError: When this executor does not hold
                it.
        """
        self.executor_touch(executorId)
        record = self.record_claimed(sessionId, "session")
        if record.executorId != executorId:
            raise UnclaimedSubmissionError(sessionId)
        if waitSeconds > 0 and not record.events and not record.eventsWake.is_set():
            try:
                await asyncio.wait_for(record.eventsWake.wait(), timeout=waitSeconds)
            except asyncio.TimeoutError:
                pass
        self.executor_touch(executorId)
        events = list(record.events)
        record.events.clear()
        if not record.finished:
            record.eventsWake.clear()
        return events

    def session_output_post(self, sessionId: str, data: str) -> None:
        """Append terminal output to a session's stream.

        Args:
            sessionId: Target session.
            data: Base64 bytes the terminal produced.

        Raises:
            UnknownSubmissionError: When there is no such session, or
                it has ended.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self.record_claimed(sessionId, "session")
        if not record.streamClosed:
            record.streamQueue.put_nowait(SessionOutputLine(data=data).model_dump())

    def session_exit_post(self, sessionId: str, exit: SessionExit) -> None:
        """Close a session's stream with how its terminal ended.

        Args:
            sessionId: Target session.
            exit: The exit status, or why the session never started.

        Raises:
            UnknownSubmissionError: When there is no such session, or
                it has ended.
            UnclaimedSubmissionError: When it was never claimed.
        """
        record = self.record_claimed(sessionId, "session")
        record.finish()
        if record.streamClosed:
            self._records.pop(sessionId, None)
        else:
            record.streamQueue.put_nowait(SessionExitLine(**exit.model_dump()).model_dump())

    def session_hangup(self, sessionId: str) -> str:
        """Close a session from the submitter's side.

        An unclaimed session is withdrawn. A claimed one is told
        through its events, and the executor's exit closes the stream;
        the cancel grace bounds the wait for that.

        Args:
            sessionId: Session to close.

        Returns:
            ``cancelled`` or ``cancelling``, as for a command.

        Raises:
            UnknownSubmissionError: When there is no such session, or
                it has ended.
        """
        record = self._records.get(sessionId)
        if record is None or record.finished or not record.isSession:
            raise UnknownSubmissionError(sessionId)
        return self.submission_cancel(sessionId)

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
            record.finish()
            record.streamQueue.put_nowait(
                RushError(errors="Cancelled before an executor claimed it.").model_dump()
            )
            del self._records[submissionId]
            return "cancelled"
        confirmable = record.protocol >= PROTOCOL_HEARTBEAT
        if record.cancelRequestedAt is None:
            record.cancelRequestedAt = time.monotonic()
            record.wake.set()
            if record.isSession:
                # A session's executor listens on its events, not a heartbeat.
                self.event_queue(record, SessionEvent(type="hangup"))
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
                if item.get("type") in STREAM_END_TYPES:
                    return
        finally:
            record.streamClosed = True
            if record.finished or not record.claimed:
                self._records.pop(submissionId, None)
            elif record.isSession and record.cancelRequestedAt is None:
                # Nobody is at the terminal any more: that is a hangup. A
                # command, by contrast, runs on when its submitter leaves.
                record.cancelRequestedAt = time.monotonic()
                self.event_queue(record, SessionEvent(type="hangup"))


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
