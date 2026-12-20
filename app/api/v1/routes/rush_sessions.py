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

from fastapi import APIRouter, Depends, HTTPException, Query, Response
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
