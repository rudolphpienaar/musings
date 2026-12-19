"""Tests for the rush rendezvous store."""

from __future__ import annotations

import asyncio
import json

from app.models.rush import (
    RushChunk,
    RushResult,
    SessionEvent,
    SessionExit,
    SessionOpenRequest,
)
from app.services.rush_store import (
    ExecutorBusyError,
    NoExecutorError,
    RushStore,
    SessionUnsupportedError,
    UnclaimedSubmissionError,
    UnknownSubmissionError,
)
import pytest


def test_submission_without_executor_fails_fast() -> None:
    """Submission creation fails fast when nobody is attached."""
    store = RushStore()
    with pytest.raises(NoExecutorError):
        store.submission_create("ls", "")


def test_claim_empty_returns_none() -> None:
    """Claiming with nothing pending returns None after the wait."""
    store = RushStore(nextWaitSeconds=0.1)
    assert asyncio.run(store.submission_claim("e1")) is None


def test_full_flow_streams_chunks_then_envelope() -> None:
    """Claim, chunk, result, and the stream yields them in order."""
    store = RushStore()

    async def flow():
        store.executor_touch("e1")
        record = store.submission_create("echo hi", "")
        submission = await store.submission_claim("e1")
        assert submission.submissionId == record.submission.submissionId
        streamTask = asyncio.create_task(
            collect_lines(store, record.submission.submissionId)
        )
        await asyncio.sleep(0)
        store.chunk_post(
            record.submission.submissionId, RushChunk(stream="stdout", data="hi\n")
        )
        store.result_post(
            record.submission.submissionId,
            RushResult(status=True, returncode=0, stdout="hi\n", stderr=""),
        )
        return await streamTask

    lines = asyncio.run(flow())
    assert len(lines) == 2
    assert lines[0]["stream"] == "stdout"
    assert lines[0]["data"] == "hi\n"
    assert lines[1]["type"] == "result"
    assert lines[1]["returncode"] == 0


async def collect_lines(store: RushStore, submissionId: str) -> list[dict]:
    """Drain a stream into parsed JSON lines.

    Args:
        store: Store holding the stream.
        submissionId: Submission to drain.

    Returns:
        Parsed lines in arrival order.
    """
    lines = []
    async for line in store.stream_lines(submissionId):
        lines.append(json.loads(line))
    return lines


def test_chunk_and_result_require_claim() -> None:
    """Chunks and results for unclaimed submissions are rejected."""
    store = RushStore()
    store.executor_touch("e1")
    record = store.submission_create("ls", "")
    with pytest.raises(UnclaimedSubmissionError):
        store.chunk_post(
            record.submission.submissionId, RushChunk(stream="stdout", data="x")
        )
    with pytest.raises(UnclaimedSubmissionError):
        store.result_post(
            record.submission.submissionId,
            RushResult(status=True, returncode=0, stdout="", stderr=""),
        )


def test_chunk_unknown_raises() -> None:
    """Chunks for unknown submissions are rejected."""
    store = RushStore()
    with pytest.raises(UnknownSubmissionError):
        store.chunk_post("nope", RushChunk(stream="stdout", data="x"))


def test_disconnected_long_poll_does_not_claim() -> None:
    """A long-poll whose executor dropped leaves the submission for a live one."""
    store = RushStore(presenceWindowSeconds=60.0, claimTimeoutSeconds=5.0, nextWaitSeconds=1.0)
    store.executor_touch("dead")
    record = store.submission_create("pwd", "")

    async def gone() -> bool:
        return True

    async def alive() -> bool:
        return False

    async def scenario() -> tuple[object, object]:
        first = await store.submission_claim("dead", gone)
        second = await store.submission_claim("live", alive)
        return first, second

    first, second = asyncio.run(scenario())
    assert first is None
    assert second is not None
    assert second.submissionId == record.submission.submissionId
    assert record.executorId == "live"


def test_executor_status_tracks_last_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Status reports the newest executor and whether it is within the window."""
    store = RushStore(presenceWindowSeconds=10.0)
    assert store.executor_status().attached is False
    assert store.executor_status().lastSeenSecondsAgo is None
    clock = [1000.0]
    monkeypatch.setattr("app.services.rush_store.time.monotonic", lambda: clock[0])
    store.executor_touch("muse-1")
    status = store.executor_status()
    assert status.attached is True and status.executorId == "muse-1"
    clock[0] += 11.0
    status = store.executor_status()
    assert status.attached is False
    assert status.lastSeenSecondsAgo == pytest.approx(11.0)
    assert "last seen 11s ago" in store.absence_describe()


def test_executor_attach_and_loss_are_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The server log carries the executor timeline, once per transition."""
    store = RushStore(presenceWindowSeconds=10.0)
    clock = [1000.0]
    monkeypatch.setattr("app.services.rush_store.time.monotonic", lambda: clock[0])
    with caplog.at_level("INFO", logger="musings.rush"):
        store.executor_touch("muse-1")
        store.executor_touch("muse-1")
        clock[0] += 11.0
        store.presence_sweep()
        store.presence_sweep()
        clock[0] += 1.0
        store.executor_touch("muse-1")
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "rush executor muse-1 attached",
        "rush executor muse-1 lost; last poll 11s ago",
        "rush executor muse-1 attached",
    ]


def test_seconds_describe_is_coarse() -> None:
    """Durations render in the unit a human would use."""
    from app.services.rush_store import seconds_describe

    assert seconds_describe(42.7) == "42s"
    assert seconds_describe(420.0) == "7m"
    assert seconds_describe(3 * 3600 + 12 * 60 + 5) == "3h12m"


RESULT_OK = RushResult(status=True, returncode=0, stdout="", stderr="")


def test_busy_executor_refuses_a_second_submission() -> None:
    """One executor, one submission at a time: the second is refused with the reason."""
    store = RushStore()

    async def flow() -> None:
        store.executor_touch("e1")
        first = store.submission_create("sleep 60", "")
        await store.submission_claim("e1")
        with pytest.raises(ExecutorBusyError) as refusal:
            store.submission_create("ls", "")
        assert "Executor e1 is attached but busy with submission" in str(refusal.value)
        assert first.submission.submissionId in str(refusal.value)
        status = store.executor_status()
        assert status.busy is True and status.submissionId == first.submission.submissionId
        assert status.busySeconds is not None and status.busySeconds >= 0
        # The envelope ends the busy state, before the executor polls again.
        store.result_post(first.submission.submissionId, RESULT_OK)
        assert store.executor_status().busy is False
        store.submission_create("ls", "")

    asyncio.run(flow())


def test_an_idle_second_executor_keeps_submissions_flowing() -> None:
    """Busy means every attached executor is busy, not any of them."""
    store = RushStore()

    async def flow() -> None:
        store.executor_touch("e1")
        store.executor_touch("e2")
        store.submission_create("sleep 60", "")
        await store.submission_claim("e1")
        second = store.submission_create("ls", "")
        claimed = await store.submission_claim("e2")
        assert claimed.submissionId == second.submission.submissionId
        with pytest.raises(ExecutorBusyError):
            store.submission_create("ls", "")

    asyncio.run(flow())


def test_heartbeat_stamps_presence_and_waits_for_a_cancel() -> None:
    """The heartbeat holds presence, parks, and returns at once when a cancel arrives."""
    store = RushStore()

    async def flow() -> None:
        store.executor_touch("e1")
        record = store.submission_create("sleep 60", "")
        submissionId = record.submission.submissionId
        with pytest.raises(UnclaimedSubmissionError):
            await store.heartbeat_wait("e1", submissionId, 0.0)
        await store.submission_claim("e1", protocol=2)
        store._executors["e1"] -= 1000.0
        assert await store.heartbeat_wait("e1", submissionId, 0.0) is False
        assert store.executor_present() is True
        with pytest.raises(UnclaimedSubmissionError):
            await store.heartbeat_wait("e2", submissionId, 0.0)
        with pytest.raises(UnknownSubmissionError):
            await store.heartbeat_wait("e1", "nope", 0.0)
        parked = asyncio.create_task(store.heartbeat_wait("e1", submissionId, 30.0))
        await asyncio.sleep(0.05)
        assert not parked.done()
        assert store.submission_cancel(submissionId) == "cancelling"
        assert await asyncio.wait_for(parked, timeout=1.0) is True
        # Told once, told every time after.
        assert await store.heartbeat_wait("e1", submissionId, 30.0) is True

    asyncio.run(flow())


def test_parked_heartbeat_is_released_by_the_envelope() -> None:
    """A heartbeat does not outlive the submission it watches."""
    store = RushStore()

    async def flow() -> None:
        store.executor_touch("e1")
        record = store.submission_create("ls", "")
        submissionId = record.submission.submissionId
        await store.submission_claim("e1", protocol=2)
        parked = asyncio.create_task(store.heartbeat_wait("e1", submissionId, 30.0))
        await asyncio.sleep(0.05)
        store.result_post(submissionId, RESULT_OK)
        assert await asyncio.wait_for(parked, timeout=1.0) is False
        with pytest.raises(UnknownSubmissionError):
            await store.heartbeat_wait("e1", submissionId, 0.0)
        with pytest.raises(UnknownSubmissionError):
            store.result_post(submissionId, RESULT_OK)

    asyncio.run(flow())


def test_cancel_depends_on_who_holds_the_submission() -> None:
    """Unclaimed: withdrawn. Protocol 2: told. Protocol 1: unconfirmed, and still busy."""
    store = RushStore(nextWaitSeconds=0.1)

    async def flow() -> None:
        with pytest.raises(UnknownSubmissionError):
            store.submission_cancel("nope")
        store.executor_touch("e1")
        unclaimed = store.submission_create("ls", "")
        assert store.submission_cancel(unclaimed.submission.submissionId) == "cancelled"
        assert await collect_lines(store, unclaimed.submission.submissionId) == [
            {"type": "error", "errors": "Unknown submission"}
        ]
        assert await store.submission_claim("e1") is None

        legacy = store.submission_create("sleep 60", "")
        legacyId = legacy.submission.submissionId
        await store.submission_claim("e1")
        assert store.submission_cancel(legacyId) == "unconfirmed"
        assert store.submission_cancel(legacyId) == "unconfirmed"
        lines = await collect_lines(store, legacyId)
        assert len(lines) == 1 and "cannot confirm" in lines[0]["errors"]
        assert store.record_running("e1") is legacy
        # Its late chunk is dropped and its envelope frees it.
        store.chunk_post(legacyId, RushChunk(stream="stdout", data="late"))
        assert legacy.streamQueue.empty()
        store.result_post(legacyId, RESULT_OK)
        assert store.record_running("e1") is None and legacyId not in store._records

    asyncio.run(flow())


def test_stream_abandoned_by_the_submitter_keeps_the_running_record() -> None:
    """A submitter going away closes its stream and nothing else."""
    store = RushStore()

    async def flow() -> None:
        store.executor_touch("e1")
        record = store.submission_create("sleep 60", "")
        submissionId = record.submission.submissionId
        await store.submission_claim("e1", protocol=2)
        store.chunk_post(submissionId, RushChunk(stream="stdout", data="one\n"))
        stream = store.stream_lines(submissionId)
        assert json.loads(await anext(stream)) == {"stream": "stdout", "data": "one\n"}
        await stream.aclose()
        assert record.streamClosed is True and store.record_running("e1") is record
        assert await store.heartbeat_wait("e1", submissionId, 0.0) is False
        store.result_post(submissionId, RESULT_OK)
        assert submissionId not in store._records

    asyncio.run(flow())


def test_unclaimed_stream_abandoned_by_the_submitter_is_dropped() -> None:
    """Nothing runs under an unclaimed submission, so nothing is kept for it."""
    store = RushStore(nextWaitSeconds=0.1)

    async def flow() -> None:
        store.executor_touch("e1")
        record = store.submission_create("ls", "")
        stream = store.stream_lines(record.submission.submissionId)
        waiting = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.15)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert record.submission.submissionId not in store._records
        assert await store.submission_claim("e1") is None

    asyncio.run(flow())


def test_lost_executor_frees_its_record_even_after_a_cancel() -> None:
    """An executor that stops stamping presence is lost, and no longer counts as busy."""
    store = RushStore(presenceWindowSeconds=60.0)

    async def flow() -> None:
        store.executor_touch("e1")
        record = store.submission_create("sleep 60", "")
        await store.submission_claim("e1")
        store.submission_cancel(record.submission.submissionId)
        store._executors["e1"] -= 1000.0
        with pytest.raises(NoExecutorError):
            store.submission_create("ls", "")
        assert record.submission.submissionId not in store._records

    asyncio.run(flow())


# --- named targets -------------------------------------------------------------


def test_named_executor_takes_its_own_and_untargeted_work() -> None:
    """A name is an address: targeted work goes only there, untargeted work anywhere."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("m1", "muse")
        store.executor_register("d1", "duet")
        store.executor_register("u1", None)
        forDuet = store.submission_create("ls", "", "duet")
        assert forDuet.submission.target == "duet"
        # Neither the other name nor the unnamed executor may take it.
        assert await store.submission_claim("m1", name="muse") is None
        assert await store.submission_claim("u1") is None
        claimed = await store.submission_claim("d1", name="duet")
        assert claimed.submissionId == forDuet.submission.submissionId and claimed.target == "duet"
        untargeted = store.submission_create("ls", "")
        assert (await store.submission_claim("m1", name="muse")).submissionId == (
            untargeted.submission.submissionId
        )

    asyncio.run(flow())


def test_claim_passes_over_work_for_others_and_keeps_the_order() -> None:
    """An executor takes the oldest submission it may, without disturbing the rest."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("m1", "muse")
        store.executor_register("d1", "duet")
        first = store.submission_create("one", "", "duet")
        second = store.submission_create("two", "", "muse")
        third = store.submission_create("three", "")
        assert (await store.submission_claim("m1", name="muse")).command == "two"
        assert list(store._pending) == [first.submission.submissionId, third.submission.submissionId]
        store.result_post(second.submission.submissionId, RESULT_OK)
        assert (await store.submission_claim("m1", name="muse")).command == "three"
        assert (await store.submission_claim("d1", name="duet")).command == "one"

    asyncio.run(flow())


def test_refusals_are_about_the_target() -> None:
    """503 and 409 for a targeted submission name the target, not just anyone."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("m1", "muse")
        with pytest.raises(NoExecutorError) as absent:
            store.submission_create("ls", "", "duet")
        assert str(absent.value) == (
            "No executor named 'duet' attached (none seen since the server started). "
            "Attached: muse."
        )
        store.executor_register("d1", "duet")
        running = store.submission_create("sleep 60", "", "duet")
        await store.submission_claim("d1", name="duet")
        with pytest.raises(ExecutorBusyError) as busy:
            store.submission_create("ls", "", "duet")
        assert "Executor duet (d1) is attached but busy with submission" in str(busy.value)
        assert running.submission.submissionId in str(busy.value)
        # muse is idle: its own work and untargeted work still flow.
        store.submission_create("ls", "", "muse")
        store.submission_create("ls", "")
        store._executors["d1"] -= 1000.0
        with pytest.raises(NoExecutorError) as lost:
            store.submission_create("ls", "", "duet")
        assert "No executor named 'duet' attached (last seen 16m ago)." in str(lost.value)

    asyncio.run(flow())


def test_executors_sharing_a_name_are_a_pool() -> None:
    """A restarted executor and its former self serve one target between them."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("old-pid", "muse")
        store.executor_register("new-pid", "muse")
        store.submission_create("sleep 60", "", "muse")
        await store.submission_claim("old-pid", name="muse")
        second = store.submission_create("ls", "", "muse")
        assert (await store.submission_claim("new-pid", name="muse")).submissionId == (
            second.submission.submissionId
        )
        with pytest.raises(ExecutorBusyError):
            store.submission_create("ls", "", "muse")

    asyncio.run(flow())


def test_status_and_list_are_per_name() -> None:
    """Presence is tracked per name, and the list shows every executor."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        never = store.executor_status("muse")
        assert never.attached is False and never.name == "muse" and never.executorId is None
        assert never.lastSeenSecondsAgo is None
        store.executor_register("m1", "muse")
        store.executor_register("u1", None)
        store.executor_register("d1", "duet")
        store._executors["d1"] -= 1000.0
        running = store.submission_create("sleep 60", "", "muse")
        await store.submission_claim("m1", name="muse")
        muse = store.executor_status("muse")
        assert muse.attached and muse.executorId == "m1" and muse.name == "muse"
        assert muse.busy and muse.submissionId == running.submission.submissionId
        duet = store.executor_status("duet")
        assert duet.attached is False and duet.executorId == "d1" and duet.busy is False
        listed = store.executors_list().executors
        assert [(status.name, status.executorId, status.attached) for status in listed] == [
            ("muse", "m1", True),
            (None, "u1", True),
            ("duet", "d1", False),
        ]
        # A heartbeat stamps presence without touching the name.
        await store.heartbeat_wait("m1", running.submission.submissionId, 0.0)
        assert store.executor_status("muse").executorId == "m1"

    asyncio.run(flow())


def test_long_silent_executors_are_forgotten_except_the_last_of_each_name() -> None:
    """Every restart leaves an identifier behind; only the latest per name is kept for good."""
    store = RushStore()
    store.executor_register("muse-old", "muse")
    store.executor_register("muse-new", "muse")
    store.executor_register("unnamed-old", None)
    store._executors["muse-old"] -= 8000.0
    store._executors["muse-new"] -= 7000.0
    store._executors["unnamed-old"] -= 9000.0
    store.presence_sweep()
    assert sorted(store._executors) == ["muse-new", "unnamed-old"]
    assert store.executor_status("muse").executorId == "muse-new"


# --- terminal sessions ---------------------------------------------------------

OPEN = SessionOpenRequest(rows=30, cols=100, term="vt100")


def test_session_needs_an_executor_that_can_host_a_terminal() -> None:
    """Nobody: 503. Only older executors: unsupported, saying which and why."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        with pytest.raises(NoExecutorError):
            store.session_create(OPEN)
        store.executor_register("old", None, 1)
        store.executor_register("mid", "muse", 2)
        with pytest.raises(SessionUnsupportedError) as unsupported:
            store.session_create(OPEN)
        assert "cannot host a terminal session" in str(unsupported.value)
        assert "needs 3" in str(unsupported.value)
        with pytest.raises(SessionUnsupportedError) as named:
            store.session_create(SessionOpenRequest(target="muse"))
        assert "Executor muse (mid)" in str(named.value) and "protocol 2" in str(named.value)
        with pytest.raises(NoExecutorError):
            store.session_create(SessionOpenRequest(target="duet"))

    asyncio.run(flow())


def test_session_is_handed_only_to_protocol_3_executors() -> None:
    """Older executors poll past a session and keep taking commands."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("old", None, 1)
        store.executor_register("mid", None, 2)
        store.executor_register("new", None, 3)
        session = store.session_create(OPEN)
        command = store.submission_create("ls", "")
        assert (await store.submission_claim("old")).submissionId == command.submission.submissionId
        assert await store.submission_claim("mid", protocol=2) is None
        claimed = await store.submission_claim("new", protocol=3)
        assert claimed.submissionId == session.submission.submissionId
        assert (claimed.kind, claimed.rows, claimed.cols, claimed.term) == (
            "session", 30, 100, "vt100",
        )
        assert store.executor_status().protocol == 3

    asyncio.run(flow())


def test_session_busy_counts_only_executors_that_can_host() -> None:
    """A free old executor does not make a session possible; the refusal is busy."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("old", None, 1)
        store.executor_register("new", None, 3)
        running = store.session_create(OPEN)
        await store.submission_claim("new", protocol=3)
        with pytest.raises(ExecutorBusyError) as busy:
            store.session_create(OPEN)
        assert f"busy with terminal session {running.submission.submissionId}" in str(busy.value)
        # A command can still go to the old executor.
        store.submission_create("ls", "")

    asyncio.run(flow())


def test_session_events_arrive_in_order_and_wake_the_poll() -> None:
    """Input, resize and hangup are delivered oldest first, and a parked poll returns at once."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("new", None, 3)
        record = store.session_create(OPEN)
        sessionId = record.submission.submissionId
        # Typed before the claim: kept.
        store.session_event_post(sessionId, SessionEvent(type="input", data="bHM="))
        with pytest.raises(UnclaimedSubmissionError):
            await store.session_events_wait("new", sessionId, 0.0)
        await store.submission_claim("new", protocol=3)
        store.session_event_post(sessionId, SessionEvent(type="resize", rows=40, cols=120))
        events = await store.session_events_wait("new", sessionId, 0.0)
        assert [(event.type, event.data, event.rows) for event in events] == [
            ("input", "bHM=", None),
            ("resize", None, 40),
        ]
        assert await store.session_events_wait("new", sessionId, 0.05) == []
        with pytest.raises(UnclaimedSubmissionError):
            await store.session_events_wait("other", sessionId, 0.0)
        parked = asyncio.create_task(store.session_events_wait("new", sessionId, 30.0))
        await asyncio.sleep(0.05)
        assert not parked.done()
        store.session_event_post(sessionId, SessionEvent(type="input", data="eA=="))
        woken = await asyncio.wait_for(parked, timeout=1.0)
        assert [event.data for event in woken] == ["eA=="]
        # The poll holds presence, as the heartbeat does for a command.
        store._executors["new"] -= 1000.0
        await store.session_events_wait("new", sessionId, 0.0)
        assert store.executor_present() is True

    asyncio.run(flow())


def test_session_output_and_exit_close_the_stream() -> None:
    """Output lines stream in order and the exit line ends the session everywhere."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("new", None, 3)
        record = store.session_create(OPEN)
        sessionId = record.submission.submissionId
        await store.submission_claim("new", protocol=3)
        parked = asyncio.create_task(store.session_events_wait("new", sessionId, 30.0))
        await asyncio.sleep(0.05)
        store.session_output_post(sessionId, "aGk=")
        store.session_exit_post(sessionId, SessionExit(returncode=7))
        assert await collect_lines(store, sessionId) == [
            {"type": "output", "data": "aGk="},
            {"type": "exit", "returncode": 7, "signal": None, "errors": []},
        ]
        # The parked poll is released by the exit, with nothing to deliver.
        assert await asyncio.wait_for(parked, timeout=1.0) == []
        assert store.record_running("new") is None and sessionId not in store._records
        for call in (
            lambda: store.session_output_post(sessionId, "aGk="),
            lambda: store.session_exit_post(sessionId, SessionExit(returncode=0)),
            lambda: store.session_event_post(sessionId, SessionEvent(type="hangup")),
            lambda: store.session_hangup(sessionId),
        ):
            with pytest.raises(UnknownSubmissionError):
                call()

    asyncio.run(flow())


def test_hangup_reaches_the_executor_as_an_event() -> None:
    """Unclaimed: withdrawn. Claimed: a hangup event, then the grace period applies."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("new", None, 3)
        unclaimed = store.session_create(OPEN)
        assert store.session_hangup(unclaimed.submission.submissionId) == "cancelled"
        record = store.session_create(OPEN)
        sessionId = record.submission.submissionId
        await store.submission_claim("new", protocol=3)
        assert store.session_hangup(sessionId) == "cancelling"
        assert store.session_hangup(sessionId) == "cancelling"
        events = await store.session_events_wait("new", sessionId, 0.0)
        assert [event.type for event in events] == ["hangup"]
        assert record.cancelRequestedAt is not None

    asyncio.run(flow())


def test_a_session_whose_submitter_leaves_is_hung_up() -> None:
    """Closing the stream of a session is a hangup; a command's stream closing is not."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("new", None, 3)
        record = store.session_create(OPEN)
        sessionId = record.submission.submissionId
        await store.submission_claim("new", protocol=3)
        store.session_output_post(sessionId, "aGk=")
        stream = store.stream_lines(sessionId)
        await anext(stream)
        await stream.aclose()
        events = await store.session_events_wait("new", sessionId, 0.0)
        assert [event.type for event in events] == ["hangup"]
        # Still the executor's until it says the terminal has closed.
        assert store.record_running("new") is record
        store.session_exit_post(sessionId, SessionExit(returncode=129, signal=1))
        assert sessionId not in store._records

    asyncio.run(flow())


def test_command_and_session_routes_do_not_cross() -> None:
    """A session's identifier is unknown to a command's posts, and the reverse."""
    store = RushStore(nextWaitSeconds=0.05)

    async def flow() -> None:
        store.executor_register("a", None, 3)
        store.executor_register("b", None, 3)
        session = store.session_create(OPEN)
        await store.submission_claim("a", protocol=3)
        command = store.submission_create("ls", "")
        await store.submission_claim("b", protocol=3)
        sessionId, commandId = session.submission.submissionId, command.submission.submissionId
        with pytest.raises(UnknownSubmissionError):
            store.chunk_post(sessionId, RushChunk(stream="stdout", data="x"))
        with pytest.raises(UnknownSubmissionError):
            store.result_post(sessionId, RESULT_OK)
        with pytest.raises(UnknownSubmissionError):
            await store.heartbeat_wait("a", sessionId, 0.0)
        with pytest.raises(UnknownSubmissionError):
            store.session_output_post(commandId, "aGk=")
        with pytest.raises(UnknownSubmissionError):
            store.session_event_post(commandId, SessionEvent(type="hangup"))
        with pytest.raises(UnknownSubmissionError):
            await store.session_events_wait("b", commandId, 0.0)

    asyncio.run(flow())
