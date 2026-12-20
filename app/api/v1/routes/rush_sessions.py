"""Rush session routes: a terminal on the executor's machine.

A session is the interactive form of the rendezvous. The submitter
opens one and holds the response open; the executor that claims it
allocates a pseudo-terminal and runs a shell in it. From then on
bytes travel both ways: what the terminal produces streams down the
open response, and what the submitter types, each resize of its
window and its hangup are posted here and collected by the executor
through a long-poll. All of it is plain HTTP, so both sides still
need only outbound connections, through any proxy that passes a
long-poll.

Terminal traffic is bytes and travels base64-encoded. Control
characters are not interpreted on the way: Ctrl-C is the byte 0x03
until the terminal on the far side turns it into a signal for
whatever is in its foreground.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.api.v1.routes.rush import SUBMISSION_HEADER
from app.core.security import token_verify
from app.models.rush import (
    RushCancelReply,
    SessionBytes,
    SessionEvent,
    SessionEvents,
    SessionExit,
    SessionOpenRequest,
    SessionResize,
    SessionStreamLine,
    SessionUploadLine,
    SessionUploadReply,
)
from app.services.rush_store import (
    ExecutorBusyError,
    NoExecutorError,
    RushStore,
    SessionUnsupportedError,
    UnclaimedSubmissionError,
    UnknownSubmissionError,
    rush_store_get,
)

router = APIRouter()

SESSION_HEADER = "X-Rush-Session-Id"
EVENTS_WAIT_CAP_SECONDS = 30.0
STREAM_KEEPALIVE_SECONDS = 10.0
UPLOAD_LINE_MAX_BYTES = 1_048_576


@router.post("/rush/sessions")
async def session_open(
    payload: SessionOpenRequest,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> StreamingResponse:
    """Open a terminal session and stream what its terminal produces.

    The response stays open for the life of the session: JSON lines of
    ``output``, closed by an ``exit`` line with the status of what ran,
    or by an ``error`` line when the outcome is unknown. The session's
    identifier travels in the ``X-Rush-Session-Id`` header, ahead of the
    stream. Closing the response is a hangup.

    Args:
        payload: The target, starting directory, command and terminal.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        A streaming newline-delimited JSON response.

    Raises:
        HTTPException: 503 when no executor, or none of that name, is
            attached; 501 when those attached cannot host a terminal;
            409 when every one that can is busy.
    """
    try:
        record = store.session_create(payload)
    except NoExecutorError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SessionUnsupportedError as error:
        raise HTTPException(status_code=501, detail=str(error)) from error
    except ExecutorBusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    sessionId = record.submission.submissionId
    return StreamingResponse(
        store.stream_lines(sessionId),
        media_type="application/x-ndjson",
        headers={SESSION_HEADER: sessionId, SUBMISSION_HEADER: sessionId},
    )


def event_post(store: RushStore, sessionId: str, event: SessionEvent) -> dict:
    """Queue a submitter's event, turning an unknown session into a 404.

    Args:
        store: Rendezvous store.
        sessionId: Target session.
        event: The event to queue.

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended.
    """
    try:
        store.session_event_post(sessionId, event)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"status": "accepted"}


@router.post("/rush/sessions/{sessionId}/input", status_code=202)
async def session_input_post(
    sessionId: str,
    payload: SessionBytes,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Send bytes to a session's terminal, as if typed there.

    Args:
        sessionId: Target session.
        payload: The bytes, base64-encoded.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended.
    """
    return event_post(store, sessionId, SessionEvent(type="input", data=payload.data))


@router.post("/rush/sessions/{sessionId}/resize", status_code=202)
async def session_resize_post(
    sessionId: str,
    payload: SessionResize,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Tell a session's terminal its window changed size.

    Args:
        sessionId: Target session.
        payload: The new height and width.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended.
    """
    return event_post(
        store, sessionId, SessionEvent(type="resize", rows=payload.rows, cols=payload.cols)
    )


@router.post("/rush/sessions/{sessionId}/hangup", response_model=RushCancelReply)
async def session_hangup_post(
    sessionId: str,
    response: Response,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> RushCancelReply:
    """Close a session from the submitter's side.

    The executor closes the terminal, which hangs up whatever runs in
    it, and its exit line closes the stream.

    Args:
        sessionId: Session to close.
        response: The outgoing response, whose status is set here.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        ``cancelled`` with 200 when nothing had claimed it,
        ``cancelling`` with 202 when its executor has been told.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended.
    """
    try:
        status = store.session_hangup(sessionId)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    response.status_code = 200 if status == "cancelled" else 202
    return RushCancelReply(status=status)


@router.get("/rush/sessions/{sessionId}/events", response_model=SessionEvents)
async def session_events_get(
    sessionId: str,
    executorId: str,
    wait: float = Query(default=0.0, ge=0.0),
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> SessionEvents:
    """Executor long-poll: what the submitter has done since the last call.

    The call parks for up to ``wait`` seconds and returns the moment
    there is input, a resize or a hangup to deliver. It also holds the
    executor's presence for the length of the session.

    Args:
        sessionId: The session.
        executorId: The executor hosting it.
        wait: Seconds the call may park, capped at 30.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        Events in order; empty when the wait expired.

    Raises:
        HTTPException: 410 when the session is gone, which tells the
            executor to close the terminal; 409 when this executor
            does not hold it.
    """
    try:
        events = await store.session_events_wait(
            executorId, sessionId, min(wait, EVENTS_WAIT_CAP_SECONDS)
        )
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return SessionEvents(events=events)


@router.post("/rush/sessions/{sessionId}/output", status_code=202)
async def session_output_post(
    sessionId: str,
    payload: SessionBytes,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Executor post: bytes the session's terminal produced.

    Args:
        sessionId: Target session.
        payload: The bytes, base64-encoded.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended; 409 when it was never claimed.
    """
    try:
        store.session_output_post(sessionId, payload.data)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "accepted"}


@router.post("/rush/sessions/{sessionId}/exit", status_code=202)
async def session_exit_post(
    sessionId: str,
    payload: SessionExit,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> dict:
    """Executor post: how the session's terminal ended.

    Args:
        sessionId: Target session.
        payload: The exit status, or why the session never started.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        An acceptance acknowledgement.

    Raises:
        HTTPException: 404 when there is no such session, or it has
            ended; 409 when it was never claimed.
    """
    try:
        store.session_exit_post(sessionId, payload)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "accepted"}


@router.get("/rush/sessions/{sessionId}/events/stream")
async def session_events_stream(
    sessionId: str,
    executorId: str,
    after: int = Query(default=0, ge=0),
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> StreamingResponse:
    """Executor: receive the session's events on one long-lived response.

    This is the long-poll of ``GET .../events`` without the re-poll: an
    event is written to the response the moment it is queued, so a
    keystroke costs one trip to the executor, not a request. Each event
    carries a sequence number. A ``keepalive`` line is sent whenever
    ``STREAM_KEEPALIVE_SECONDS`` pass in silence, and an ``end`` line
    closes the stream when the session is over. An executor whose stream
    breaks reopens it with ``after`` set to the last number it received.

    Args:
        sessionId: The session.
        executorId: The executor hosting it.
        after: Sequence number of the last event already received.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        A stream of JSON lines, each a ``SessionStreamLine``.

    Raises:
        HTTPException: 410 when the session is gone; 409 when this
            executor does not hold it.
    """
    try:
        first = await store.session_events_since(executorId, sessionId, after, 0.0)
    except UnknownSubmissionError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except UnclaimedSubmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    def line_dump(line: SessionStreamLine) -> str:
        return line.model_dump_json(exclude_none=True) + "\n"

    async def lines_emit() -> AsyncIterator[str]:
        cursor = after
        pending = first
        while True:
            for seq, event in pending:
                cursor = seq
                yield line_dump(SessionStreamLine(seq=seq, **event.model_dump()))
            try:
                pending = await store.session_events_since(
                    executorId, sessionId, cursor, STREAM_KEEPALIVE_SECONDS
                )
            except (UnknownSubmissionError, UnclaimedSubmissionError):
                yield line_dump(SessionStreamLine(type="end"))
                return
            if not pending:
                yield line_dump(SessionStreamLine(type="keepalive"))

    return StreamingResponse(
        lines_emit(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/rush/sessions/{sessionId}/output/stream", response_model=SessionUploadReply)
async def session_output_stream(
    sessionId: str,
    request: Request,
    store: RushStore = Depends(rush_store_get),
    _token: str = Depends(token_verify),
) -> SessionUploadReply:
    """Executor: send the terminal's output, and then its exit, as one streamed body.

    The body is JSON lines read as they arrive: ``{"data": ...}`` for a
    piece of output, relayed to the submitter at once, and
    ``{"exit": {...}}`` last. An empty line is a keepalive. This replaces
    a request per piece and the separate exit request, so output costs
    one trip and the exit follows it without waiting for an answer.

    Args:
        sessionId: The session.
        request: The request, whose body is read as it arrives.
        store: Rendezvous store.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        How many pieces were relayed and whether the exit was received.

    Raises:
        HTTPException: 404 when the session is gone, reported once the
            body has ended; 400 when a line is not valid; 413 when a
            line exceeds ``UPLOAD_LINE_MAX_BYTES``.
    """
    pieces = 0
    exited = False
    gone = False
    buffer = b""
    async for chunk in request.stream():
        buffer += chunk
        if len(buffer) > UPLOAD_LINE_MAX_BYTES and b"\n" not in buffer:
            raise HTTPException(status_code=413, detail="Output line too long.")
        while b"\n" in buffer:
            raw, buffer = buffer.split(b"\n", 1)
            if not raw.strip() or gone or exited:
                continue
            try:
                line = SessionUploadLine.model_validate(json.loads(raw))
            except ValueError as error:
                raise HTTPException(status_code=400, detail=f"Bad output line: {error}") from error
            try:
                if line.exit is not None:
                    store.session_exit_post(sessionId, line.exit)
                    exited = True
                elif line.data is not None:
                    store.session_output_post(sessionId, line.data)
                    pieces += 1
            except UnknownSubmissionError:
                # Nobody is listening any more. The rest of the body is read
                # and dropped, so the executor's upload ends cleanly.
                gone = True
    if gone:
        raise HTTPException(status_code=404, detail=f"Unknown submission: {sessionId}")
    return SessionUploadReply(pieces=pieces, exited=exited)
