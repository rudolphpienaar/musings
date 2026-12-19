"""Tests for the rush rendezvous store."""

from __future__ import annotations

import asyncio
import json

from app.models.rush import RushChunk, RushResult
from app.services.rush_store import (
    ExecutorBusyError,
    NoExecutorError,
    RushStore,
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
