"""System routes: public health and version, status, EOT termination, and the stream probe.

The status is what the server reports about its own background work,
such as the doorbell's last ring. It is for whoever may read the room,
and a grant confined to one user's room is not shown it.

The probe answers one question about the path between a client and this
server: does it deliver a streamed body as the body is produced, or hold
it back until the end? An intercepting proxy may do either, and which it
does decides whether a long-lived stream can carry a terminal. The probe
streams timed lines down, and times the pieces of a body sent up.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from app import __version__
from app.core.security import message_verify, token_verify
from app.models.status import StatusResponse
from app.models.system import (
    EotRequest,
    EotResponse,
    VersionResponse,
    HealthResponse,
    ProbeChunk,
    ProbeTick,
    ProbeUpload,
)
from app.services import termination
from app.services.doorbell import Doorbell, doorbell_get
from app.services.file_store import FileStore, file_store_get
from app.services.status import statusItems_build

router = APIRouter()

PROBE_COUNT_MAX = 50
PROBE_INTERVAL_MAX_SECONDS = 2.0
PROBE_PAD_MAX_BYTES = 8192
PROBE_UPLOAD_MAX_BYTES = 65536
PROBE_UPLOAD_MAX_CHUNKS = 200


@router.get("/health", response_model=HealthResponse)
async def health_get() -> HealthResponse:
    """Report service health. This route is intentionally public.

    Returns:
        The health payload.
    """
    return HealthResponse(version=__version__)


@router.get("/version", response_model=VersionResponse)
async def version_get(request: Request) -> VersionResponse:
    """Report the server's version and the commit it started from. Public, like health.

    The revision is the one read when the process started. A server run
    from a working tree keeps serving the code it loaded even after the
    tree moves to another commit, and this answers for the code that is
    running.

    Args:
        request: The request, for the application's recorded revision.

    Returns:
        Version and revision; the revision is None when the server does
        not run from a git checkout.
    """
    revision: str | None = getattr(request.app.state, "revision", None)
    return VersionResponse(version=__version__, revision=revision)


@router.get(
    "/status",
    response_model=StatusResponse,
    dependencies=[Depends(message_verify("messages:read"))],
)
async def status_get(doorbell: Doorbell = Depends(doorbell_get)) -> StatusResponse:
    """Report what the server has been doing in the background, as short readouts.

    Open to the service token and to any paired reader of the room. It
    carries no address, no password and no text of any message. A grant
    confined to one user's room is answered 404, as for every route
    outside its home.

    Args:
        doorbell: The doorbell, for its last ring and last clearing.

    Returns:
        The readouts, in the order they are to be shown.

    Example:
        >>> import asyncio
        >>> asyncio.run(status_get(Doorbell())).items[0].value
        'off'
    """
    return StatusResponse(items=statusItems_build(doorbell))


@router.post("/eot", response_model=EotResponse)
async def eot_post(
    payload: EotRequest,
    backgroundTasks: BackgroundTasks,
    fileStore: FileStore = Depends(file_store_get),
    _token: str = Depends(token_verify),
) -> EotResponse:
    """Write the bare EOT marker and shut the server down.

    The endpoint does only this: the payload model guards against
    generic POSTs, the marker is written before the response is
    returned, and the process exits only after the response has
    been sent, so the caller always observes the termination
    outcome. In ChRIS mode the marker lands in the plugin output
    directory, and the process exit is what lets the workflow DAG
    continue.

    Args:
        payload: Termination request; ``confirm`` must be ``EOT``.
        backgroundTasks: Runner for the post-response shutdown.
        fileStore: File store, for the base directory.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        The termination outcome.
    """
    eotPath = termination.eot_write(fileStore.baseDir, payload.reason)
    termination.shutdown_schedule(backgroundTasks)
    return EotResponse(eotPath=eotPath.name)


@router.get("/probe/stream")
async def probe_stream(
    count: int = Query(default=5, ge=1, le=PROBE_COUNT_MAX),
    interval: float = Query(default=0.5, ge=0.0, le=PROBE_INTERVAL_MAX_SECONDS),
    pad: int = Query(default=0, ge=0, le=PROBE_PAD_MAX_BYTES),
    _token: str = Depends(token_verify),
) -> StreamingResponse:
    """Stream timed lines, to show whether the path delivers a download as it is sent.

    A client notes when each line arrives. Lines arriving ``interval``
    apart mean the path streams; lines arriving together at the end mean
    it holds the response back.

    Args:
        count: How many lines to send.
        interval: Seconds between lines.
        pad: Bytes of filler in each line. Small lines are what a
            terminal produces; padding shows whether a path that holds
            back small pieces lets larger ones through.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        A stream of JSON lines, each a ``ProbeTick``.
    """

    async def ticks_emit() -> AsyncIterator[str]:
        start = time.monotonic()
        for seq in range(count):
            if seq:
                await asyncio.sleep(interval)
            tick = ProbeTick(seq=seq, elapsed=round(time.monotonic() - start, 3), pad="x" * pad)
            yield tick.model_dump_json() + "\n"

    # no-store and X-Accel-Buffering ask caches and nginx-style proxies not to
    # collect the response, so that a held-back result is the path's own doing.
    return StreamingResponse(
        ticks_emit(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/probe/upload", response_model=ProbeUpload)
async def probe_upload(request: Request, _token: str = Depends(token_verify)) -> ProbeUpload:
    """Time the pieces of an uploaded body, to show whether the path delivers it as sent.

    A client sends a body in pieces with pauses between them. The reply
    says when each piece reached the server: spread over time means the
    path streams an upload; bunched at the end means it was held back.

    Args:
        request: The request, whose body is read as it arrives.
        _token: Verified bearer token (unused beyond verification).

    Returns:
        The pieces in arrival order, with their sizes and arrival times.

    Raises:
        HTTPException: 413 when the body exceeds ``PROBE_UPLOAD_MAX_BYTES``.
    """
    start = time.monotonic()
    total = 0
    chunks: list[ProbeChunk] = []
    async for piece in request.stream():
        if not piece:
            continue
        total += len(piece)
        if total > PROBE_UPLOAD_MAX_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Probe upload is limited to {PROBE_UPLOAD_MAX_BYTES} bytes.",
            )
        if len(chunks) < PROBE_UPLOAD_MAX_CHUNKS:
            chunks.append(ProbeChunk(size=len(piece), elapsed=round(time.monotonic() - start, 3)))
    return ProbeUpload(total=total, chunks=chunks)
