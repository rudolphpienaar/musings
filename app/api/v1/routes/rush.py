"""Rush routes: synchronous command rendezvous.

A submitter POSTs a command and holds the response open while an
attached executor runs it; output streams back as JSON lines, and
the final line is the execution envelope. Executors claim work
through a long-poll, so they only need outbound connections.

An executor runs one submission at a time. While it does, a protocol 2
executor keeps a heartbeat long-poll open, which holds its presence
and carries a cancel request to it; the submitter learns its
submission's identifier from a response header and cancels by it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from app.core.security import token_verify
from app.models.rush import (
    NAME_PATTERN,
    ExecutorList,
    ExecutorStatus,
    RushCancelReply,
    RushChunk,
    RushHeartbeat,
    RushHeartbeatReply,
    RushResult,
    RushSubmitRequest,
)
from app.services.rush_store import (
    ExecutorBusyError,
    NoExecutorError,
    RushStore,
    UnclaimedSubmissionError,
    UnknownSubmissionError,
    rush_store_get,
)

router = APIRouter()

SUBMISSION_HEADER = "X-Rush-Submission-Id"
HEARTBEAT_WAIT_CAP_SECONDS = 30.0


@router.post("/rush")
async def rush_post(
    payload: RushSubmitRequest,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> StreamingResponse:
    """Submit a command and stream its execution back.

    The response stays open until the executor finishes: JSON lines
    for output chunks, closed by the result envelope. When no
    executor is attached, or every attached executor is already
    running a submission, the request fails fast instead of hanging.
    The submission's identifier travels in the ``X-Rush-Submission-Id``
    response header, ahead of the stream, so the submitter can cancel.

    Args:
        payload: Command string and working directory.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        A streaming newline-delimited JSON response.

    The working directory is relayed as written. Whether it is allowed
    is the executor's decision, made on the machine it refers to.

    A ``target`` in the payload names the executor that must run the
    command; both refusals are then about executors of that name.

    Raises:
        HTTPException: 503 when no executor is attached; 409 when
            every attached executor is busy, naming the executor and
            the submission it is running.
    """
    try:
        record = store.submission_create(payload.command, payload.cwd, payload.target)
    except NoExecutorError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ExecutorBusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return StreamingResponse(
        store.stream_lines(record.submission.submissionId),
        media_type="application/x-ndjson",
        headers={SUBMISSION_HEADER: record.submission.submissionId},
    )


@router.get("/rush/next")
async def rush_next(
    request: Request,
    executorId: str = "default",
    protocol: int = 1,
    name: str | None = Query(default=None, pattern=NAME_PATTERN),
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
):
    """Claim the next pending submission, waiting if necessary.

    This is the executor's long-poll: it returns the next
    submission, or 204 when the wait expires with nothing pending.
    Every call also marks the executor as attached. An executor that
    disconnects while parked here claims nothing: the wait watches
    the connection, so a dead executor cannot swallow a submission.

    Args:
        request: The incoming request, watched for disconnection.
        executorId: Executor identifier, for presence tracking.
        protocol: What the executor speaks. An executor that omits it
            is protocol 1; from 2 up it heartbeats while it runs a
            submission and honours a cancel.
        name: The name the executor claims under. It is handed
            submissions targeted at that name and untargeted ones; an
            executor that omits it is handed only untargeted ones.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        The claimed submission, or an empty 204 response.
    """
    submission = await store.submission_claim(
        executorId, request.is_disconnected, protocol, name
    )
    if submission is None:
        return Response(status_code=204)
    return submission


@router.get("/rush/executor", response_model=ExecutorStatus)
async def executor_status_get(
    name: str | None = Query(default=None, pattern=NAME_PATTERN),
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> ExecutorStatus:
    """Report whether a rush executor is attached, and when it was last seen.

    The companion of ``GET /jobs/poller`` for the reverse direction. A
    submission to ``/rush`` fails fast without an executor, and this
    route says whether that absence is a restart gap of seconds or an
    executor gone for hours.

    Args:
        name: A name to ask about; omitted, the most recently seen
            executor of any name answers.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        The executor attachment status.
    """
    return store.executor_status(name)


@router.get("/rush/executors", response_model=ExecutorList)
async def executors_list_get(
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> ExecutorList:
    """List the rush executors the server has heard from, attached ones first.

    This is what tells a submitter which targets exist: each entry
    carries the name its executor claims under, whether it is attached,
    and what it is running.

    Args:
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        One status per executor process.
    """
    return store.executors_list()


@router.post("/rush/heartbeat", response_model=RushHeartbeatReply)
async def rush_heartbeat_post(
    payload: RushHeartbeat,
    wait: float = Query(default=0.0, ge=0.0),
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> RushHeartbeatReply:
    """Keep a working executor attached, and tell it whether to stop.

    An executor makes no ``/rush/next`` call while it runs a command,
    so this is what holds its presence for the length of one. The call
    parks for up to ``wait`` seconds and returns early when a cancel is
    requested for the submission.

    Args:
        payload: The executor and the submission it is running.
        wait: Seconds the call may park, capped at 30.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        Whether the submission should be stopped.

    Raises:
        HTTPException: 410 when the submission is gone, which tells
            the executor nobody is waiting for it; 409 when this
            executor does not hold the claim.
    """
    try:
        cancel = await store.heartbeat_wait(
            payload.executorId, payload.submissionId, min(wait, HEARTBEAT_WAIT_CAP_SECONDS)
        )
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return RushHeartbeatReply(cancel=cancel)


@router.post("/rush/{submissionId}/cancel", response_model=RushCancelReply)
async def rush_cancel_post(
    submissionId: str,
    response: Response,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> RushCancelReply:
    """Ask for a submission to be stopped.

    Args:
        submissionId: Submission to stop.
        response: The outgoing response, whose status is set here.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        ``cancelled`` with 200 when nothing had claimed it;
        ``cancelling`` with 202 when its executor has been told;
        ``unconfirmed`` with 202 when its executor cannot be told.

    Raises:
        HTTPException: 404 for a submission that is unknown or already
            answered.
    """
    try:
        status = store.submission_cancel(submissionId)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    response.status_code = 200 if status == "cancelled" else 202
    return RushCancelReply(status=status)


@router.post("/rush/{submissionId}/chunk", status_code=202)
async def rush_chunk_post(
    submissionId: str,
    payload: RushChunk,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Append an output chunk to a submission's stream.

    Args:
        submissionId: Target submission.
        payload: Output chunk to deliver.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 for an unknown submission, 409 for one
            that was never claimed.
    """
    try:
        store.chunk_post(submissionId, payload)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "accepted"}


@router.post("/rush/{submissionId}/result", status_code=202)
async def rush_result_post(
    submissionId: str,
    payload: RushResult,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Close a submission's stream with the result envelope.

    Args:
        submissionId: Target submission.
        payload: Final execution envelope.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 for an unknown submission, 409 for one
            that was never claimed.
    """
    try:
        store.result_post(submissionId, payload)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "accepted"}
