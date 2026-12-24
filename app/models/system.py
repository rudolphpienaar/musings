"""System models: health, EOT termination.

The EOT (end-of-transmission) marker is the contract with downstream
consumers, including ChRIS workflows: its presence in the output
directory means transmission for this run is complete. The EOT
endpoint does only terminate, and its payload model is the guard
that keeps a generic POST from shutting the server down.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Service health payload.

    Attributes:
        service: Service name.
        version: Service version.
        status: Health status string.
    """

    service: str = "musings"
    version: str
    status: str = "ok"


class VersionResponse(BaseModel):
    """What the running server is: its version and the commit it started from.

    Attributes:
        service: Service name.
        version: Service version, as released.
        revision: Abbreviated git commit of the checkout when the server
            started, or None when it does not run from a git checkout.

    Example:
        >>> VersionResponse(version="0.14.0", revision="e7d7b41").model_dump()
        {'service': 'musings', 'version': '0.14.0', 'revision': 'e7d7b41'}
    """

    service: str = "musings"
    version: str
    revision: str | None = None


class EotRequest(BaseModel):
    """Payload for requesting server termination.

    Attributes:
        confirm: Must be exactly ``EOT``; the guard against generic
            POSTs triggering a shutdown.
        reason: Human-readable reason for termination, recorded in
            the EOT marker.
    """

    confirm: Literal["EOT"]
    reason: str = ""


class EotResponse(BaseModel):
    """Outcome of a termination request.

    Attributes:
        status: Always ``terminating``: the response is sent before the
            process exits.
        eotPath: Path of the EOT marker, relative to the base directory.
    """

    status: str = "terminating"
    eotPath: str


class ProbeTick(BaseModel):
    """One line of the stream probe's download.

    Attributes:
        seq: Position of the line in the stream, from 0.
        elapsed: Seconds from the start of the response to the moment the
            server sent this line.
        pad: Filler, present only when padding was asked for, to tell a
            path that holds back small pieces from one that holds back all.
    """

    seq: int
    elapsed: float
    pad: str = ""


class ProbeChunk(BaseModel):
    """One piece of an uploaded body, as it reached the server.

    Attributes:
        size: Bytes in the piece.
        elapsed: Seconds from the start of the request to its arrival.
    """

    size: int
    elapsed: float


class ProbeUpload(BaseModel):
    """What the server saw of a probe upload.

    Attributes:
        total: Bytes received in all.
        chunks: The pieces in arrival order. Pieces that arrived spread
            over time mean the path delivers an upload as it is sent;
            pieces bunched at the end mean something held it back.
    """

    total: int
    chunks: list[ProbeChunk]


class EotMarker(BaseModel):
    """Content of the EOT marker file.

    The marker carries no accounting: no job counts, no file index.
    Its presence is the completion signal; its content is only the
    reason it was written.

    Attributes:
        status: ``complete`` for a normal termination.
        reason: Reason supplied with the termination request.
    """

    status: str = "complete"
    reason: str = ""
