"""The main server's side of the MCP connector: its forward and its back door.

The connector, ``musings-mcp``, is a separate process. It speaks MCP to
an assistant's service and holds no credential that can do anything by
itself: not the service token, and no token of its own for messages.
This module is the two places where the main server meets it.

The first is the forward. The server is the only thing listening on
the public port, so it passes requests for ``/mcp`` to the connector
over loopback, bodies and headers untouched, and streams the answers
back. It does not read them. Parsing MCP is the connector's job, done
in a process that cannot reach the shell credential.

The second is the back door: three routes the connector calls to do
its work. For every call the connector presents the bearer token the
assistant sent it, and the server decides, each time, whether that
token may do the thing asked. The token must be a connector grant's,
issued for the connector's address (Campbell et al., 2020, RFC 8707).
This is the check a resource server normally makes by token
introspection (Richer, 2015, RFC 7662), joined to the action so that
the connector never holds a decision of its own.

The back door is not public. Each call must also carry the connector
key, a random value the server writes at start-up to a file that only
the connector is given. The key proves a request came through the
connector. By itself it authorises nothing: without a valid grant
token every route here refuses.

All of this answers 404 unless connector sign-in is on and
``MUSINGS_CONNECTOR_URL`` says where the connector listens.

Key components:
    - mcp_forward: pass ``/mcp`` to the connector process.
    - grant_get: ``GET /connector/grant``, who a token is.
    - messages_list: ``GET /connector/messages``, a page of the room.
    - message_post: ``POST /connector/messages``, one line as the grant's agent.
    - connectorKey_write: create the key file at start-up.
    - mcp_register: mount the forward at the site root.

Typical usage:
    GET  /api/v1/connector/grant        Authorization: Bearer <grant token>
                                        X-Musings-Connector-Key: <key>
    GET  /api/v1/connector/messages?after_id=...&limit=50
    POST /api/v1/connector/messages     {"content": "gemini here"}

Dependencies:
    FastAPI and httpx. The forward uses one shared asynchronous client
    that ignores proxy settings from the environment, since its target
    is always this machine.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator, Callable
from functools import lru_cache
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.v1.routes import rooms
from app.api.v1.routes.authorize import issuer_resolve, resource_resolve
from app.api.v1.routes.files import (
    CREATE_ONLY,
    OCCUPIED_HINT,
    entry_answer,
    target_checkIsWritable,
    upload_store,
)
from app.api.v1.routes.rooms import address_resolve
from app.core.config import (
    CONNECTOR_KEY_DIR_NAME,
    CONNECTOR_KEY_FILE_NAME,
    CONNECTOR_KEY_HEADER,
    MCP_PATH,
    settings_get,
)
from app.models.connector import ConnectorGrant, ConnectorPost, MessagePage
from app.models.file import FileStoredResponse, FileTicketIssued, FileTicketRequest
from app.models.message import Message, MessageCreate
from app.models.pairing import Scope
from app.services.doorbell import Doorbell, doorbell_get
from app.services.org_rings import LineRinger, lineRinger_get
from app.services.file_store import (
    FileStore,
    FileTargetError,
    Saver,
    PathTraversalError,
    file_store_get,
)
from app.services.file_tickets import (
    TICKET_SECONDS,
    FileTickets,
    TicketsFullError,
    file_tickets_get,
)
from app.models.room import RoomFeed, RoomInfo
from app.services.message_store import MAIN_ROOM_NAME, MessageStore, message_store_get
from app.services.room_registry import RoomRegistry, room_registry_get
from app.services.pairing_store import (
    Grant,
    PairingStore,
    ScopeMissingError,
    TokenInvalidError,
    pairing_store_get,
)
from client.spark import SPARK_MARKER

PAGE_DEFAULT: int = 50
PAGE_MAX: int = 200
FORWARD_TIMEOUT_SECONDS: float = 60.0
FORWARD_METHODS: list[str] = ["GET", "POST", "DELETE"]
# These describe one connection, not the message, so a forward does not pass
# them on. Host and Content-Length are recomputed for the new connection.
HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)
bearer_scheme = HTTPBearer(auto_error=False)


@lru_cache
def connector_key_get() -> str:
    """Return the connector key of this run, creating it on first use.

    Returns:
        A random value, new each time the server starts.
    """
    return secrets.token_urlsafe(32)


def connectorKey_write(directory: Path) -> Path | None:
    """Write the connector key where the connector process can read it.

    Called at start-up. The file is replaced whole and is readable by
    its owner only. It sits in a directory of its own, so that a sandbox
    can show the connector that directory and nothing else of the
    server's data, and still see each new key: a file shown by itself
    would stay the old one after being replaced.

    Args:
        directory: The server's base directory.

    Returns:
        The path written, or None when the connector is not configured
        and nothing was written.

    Example:
        >>> connectorKey_write(Path("/nonexistent")) is None  # doctest: +SKIP
        True
    """
    if settings_get().connectorUrl is None:
        return None
    keyDirectory: Path = directory / CONNECTOR_KEY_DIR_NAME
    keyDirectory.mkdir(parents=True, exist_ok=True)
    path: Path = keyDirectory / CONNECTOR_KEY_FILE_NAME
    scratch: Path = path.with_suffix(".tmp")
    descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(connector_key_get())
    os.replace(scratch, path)
    return path


def connectorUrl_resolve(issuer: str = Depends(issuer_resolve)) -> str:
    """Return where the connector listens, or refuse when it is not configured.

    Args:
        issuer: The server's public identifier; resolving it also checks
            that connector sign-in is on.

    Returns:
        The connector's loopback origin.

    Raises:
        HTTPException: 404 when ``MUSINGS_CONNECTOR_URL`` is not set.
    """
    del issuer
    url: str | None = settings_get().connectorUrl
    if url is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The connector is not configured.")
    return url


def connector_verify(
    key: str | None = Header(default=None, alias=CONNECTOR_KEY_HEADER),
    _url: str = Depends(connectorUrl_resolve),
    expected: str = Depends(connector_key_get),
) -> None:
    """Check that a back-door request came through the connector process.

    Args:
        key: The connector key header.
        _url: Resolved only to refuse when the connector is not configured.
        expected: The key of this run.

    Raises:
        HTTPException: 401 when the key is missing or wrong.
    """
    if key is None or not secrets.compare_digest(key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Connector key required.")


def grant_require(scope: Scope | None) -> Callable[..., Grant]:
    """Build the dependency that checks the assistant's token on a back-door route.

    Args:
        scope: The scope the route needs, or None when any connector
            grant will do.

    Returns:
        A FastAPI dependency yielding the grant.

    Example:
        >>> callable(grant_require("messages:read"))
        True
    """

    def grant_resolve(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        issuer: str = Depends(issuer_resolve),
        store: PairingStore = Depends(pairing_store_get),
    ) -> Grant:
        """Check the bearer token against the connector's grants.

        Args:
            credentials: The parsed ``Authorization`` header.
            issuer: The server's public identifier.
            store: Pairing store.

        Returns:
            The grant the token belongs to.

        Raises:
            HTTPException: 401 for a missing, unknown or expired token,
                or one not issued for the connector; 403 for a grant
                without the scope.
        """
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token.")
        resource: str = resource_resolve(issuer)
        try:
            if scope is None:
                return store.grant_inspect(credentials.credentials, resource)
            return store.grant_verify(credentials.credentials, scope, resource)
        except ScopeMissingError as error:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
        except TokenInvalidError as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error

    return grant_resolve


router = APIRouter(prefix="/connector", dependencies=[Depends(connector_verify)])


@router.get("/grant", response_model=ConnectorGrant)
def grant_get(grant: Grant = Depends(grant_require(None))) -> ConnectorGrant:
    """Connector: learn who a token is, before serving it anything.

    Args:
        grant: The grant the bearer token belongs to.

    Returns:
        The agent, its scopes, the client and resource the grant is
        bound to, and when the access token expires.
    """
    return ConnectorGrant(
        agent=grant.agent,
        scopes=grant.scopes,
        clientId=grant.clientId or "",
        resource=grant.resource or "",
        expiresAt=int(grant.accessExpires),
    )


@router.get("/messages", response_model=MessagePage)
async def messages_list(
    afterId: str | None = Query(default=None, alias="after_id", max_length=128),
    limit: int = Query(default=PAGE_DEFAULT, ge=1, le=PAGE_MAX),
    room: str = Query(default=MAIN_ROOM_NAME, max_length=64),
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    _grant: Grant = Depends(grant_require("messages:read")),
) -> MessagePage:
    """Connector: read a page of a room, oldest first.

    A cursor can name a message the room no longer holds, as after the
    room was cleared or replaced by a restore. That is reported, not
    hidden: the page then starts from the oldest message there is, and
    ``cursorKnown`` is false.

    Args:
        afterId: Return only messages after the one with this id.
        limit: The most messages to return.
        room: The room to read; the main room when left out.
        main: The main room's store.
        registry: The other rooms.
        _grant: Verified grant with the read scope (unused beyond verification).

    Returns:
        Up to ``limit`` messages, whether more follow, and whether the
        cursor was found.

    Raises:
        HTTPException: 404 when there is no room of that name.
    """
    messages: list[Message] = await address_resolve(room, main, registry).message_list()
    start: int = 0
    cursorKnown: bool = True
    if afterId is not None:
        position: int | None = next(
            (index for index, message in enumerate(messages) if message.messageId == afterId), None
        )
        cursorKnown = position is not None
        start = 0 if position is None else position + 1
    page: list[Message] = messages[start : start + limit]
    return MessagePage(
        messages=page, hasMore=start + limit < len(messages), cursorKnown=cursorKnown
    )


@router.post("/messages", response_model=Message, status_code=status.HTTP_201_CREATED)
async def message_post(
    payload: ConnectorPost,
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    doorbell: Doorbell = Depends(doorbell_get),
    grant: Grant = Depends(grant_require("messages:post")),
    ring: LineRinger = Depends(lineRinger_get),
) -> Message:
    """Connector: post one line to a room as the grant's agent.

    The author is the grant's agent; there is no field to say otherwise.
    The line gets the room's marker here, in one place, so that every
    connector post shows in ``spark``.

    Args:
        payload: The line to post, and the room to post it in.
        main: The main room's store.
        registry: The other rooms.
        doorbell: Rings the readers, as for any other post.
        grant: Verified grant with the post scope.
        ring: Rings whoever the line names, as for any other post.

    Returns:
        The stored message, with its id.

    Raises:
        HTTPException: 404 when there is no room of that name. A post
            does not make a room.
    """
    store: MessageStore = address_resolve(payload.room, main, registry)
    message: Message = await store.message_post(
        MessageCreate(content=SPARK_MARKER + payload.content, author=grant.agent)
    )
    doorbell.message_notice(message)
    ring(message)
    return message


@router.get("/rooms", response_model=list[RoomInfo])
async def rooms_list(
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    grant: Grant = Depends(grant_require("messages:read")),
    files: FileStore = Depends(file_store_get),
) -> list[RoomInfo]:
    """Connector: list the rooms, as ``GET /rooms`` does.

    Args:
        main: The main room's store.
        registry: The other rooms.
        grant: Verified grant with the read scope.
        files: The file store, to say where each room's files go.

    Returns:
        Each room's name, how many messages it holds, when the newest
        was posted, its topic and the folder its files are saved under.
    """
    return await rooms.rooms_list(None, main, registry, grant, files)


@router.get("/feed", response_model=RoomFeed)
async def feed_read(
    after: int = Query(default=0, ge=0),
    roomNames: str | None = Query(default=None, alias="rooms", max_length=1024),
    limit: int = Query(default=PAGE_DEFAULT, ge=1, le=PAGE_MAX),
    main: MessageStore = Depends(message_store_get),
    registry: RoomRegistry = Depends(room_registry_get),
    _grant: Grant = Depends(grant_require("messages:read")),
) -> RoomFeed:
    """Connector: read what is new in every room since a number, as ``GET /rooms/feed`` does.

    Args:
        after: The largest number already seen; 0 reads from the start.
        roomNames: Room names separated by commas, to read only those.
        limit: The most messages to return.
        main: The main room's store.
        registry: The other rooms.
        _grant: Verified grant with the read scope (unused beyond verification).

    Returns:
        The messages after that number, oldest first, with the number to
        send next time.

    Raises:
        HTTPException: 404 when a named room does not exist.
    """
    return await rooms.feed_read(None, after, roomNames, limit, main, registry, _grant)


@router.get("/files", response_model=None)
@router.get("/files/{filePath:path}", response_model=None)
async def file_get(
    filePath: str = "",
    store: FileStore = Depends(file_store_get),
    _grant: Grant = Depends(grant_require("files:read")),
) -> FileResponse | JSONResponse:
    """Read a file, or list a directory, for an assistant.

    Args:
        filePath: Path relative to the base directory; empty is the base.
        store: File store.
        _grant: The assistant's grant, which must carry ``files:read``.

    Returns:
        The file's bytes, or the directory's listing, as ``GET /files``
        gives them to a paired agent: without the server's own state.
    """
    return entry_answer(store, filePath, True)


@router.put(
    "/files/{filePath:path}",
    response_model=FileStoredResponse,
    status_code=status.HTTP_201_CREATED,
)
async def file_put(
    filePath: str,
    request: Request,
    store: FileStore = Depends(file_store_get),
    grant: Grant = Depends(grant_require("files:write")),
    ifNoneMatch: str | None = Header(default=None, alias="If-None-Match"),
) -> FileStoredResponse:
    """Store the request body as a file, for an assistant.

    Args:
        filePath: Target path relative to the base directory.
        request: The incoming request, whose body is the file content.
        store: File store.
        grant: The assistant's grant, which must carry ``files:write``.
        ifNoneMatch: ``*`` to refuse if a file is already there.

    Returns:
        The stored path, byte count, and SHA-256 digest.
    """
    return await upload_store(
        store,
        filePath,
        request.stream(),
        True,
        Saver(grant.agent, True),
        ifNoneMatch == CREATE_ONLY,
    )


@router.post("/tickets", response_model=FileTicketIssued, status_code=status.HTTP_201_CREATED)
def ticket_issue(
    payload: FileTicketRequest,
    store: FileStore = Depends(file_store_get),
    tickets: FileTickets = Depends(file_tickets_get),
    grant: Grant = Depends(grant_require(None)),
) -> FileTicketIssued:
    """Issue a one-use ticket to send or fetch one file without a bearer token.

    An assistant cannot carry a picture in a tool call, but can often
    run ``curl`` in a sandbox that holds no credential. The ticket lets
    that sandbox send, or fetch, the one file named here and nothing
    else, once, within ``TICKET_SECONDS``.

    Args:
        payload: The path and the direction.
        store: File store.
        tickets: The tickets outstanding.
        grant: The assistant's grant, which must carry ``files:write``
            for a ticket to send and ``files:read`` for one to fetch.

    Returns:
        The ticket's secret and what it is for.

    Raises:
        HTTPException: 403 without the scope, or for a place that is the
            server's own; 400 for a path that escapes the base; 404 for
            a ticket to fetch what is not a file the grant may read;
            412 for a ticket to send where a file already is, unless
            the request says to overwrite;
            503 when too many tickets are outstanding.
    """
    needed: Scope = "files:write" if payload.method == "PUT" else "files:read"
    if needed not in grant.scopes:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"This grant does not carry the scope {needed}."
        )
    try:
        target: Path = store.path_locate(payload.path)
    except (PathTraversalError, FileTargetError) as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    if payload.method == "PUT":
        target_checkIsWritable(store, target)
        if not payload.overwrite and target.is_file():
            raise HTTPException(
                status.HTTP_412_PRECONDITION_FAILED,
                f"A file is already at {payload.path!r}. {OCCUPIED_HINT}",
            )
    elif not isinstance(entry_answer(store, payload.path, True), FileResponse):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No such file: {payload.path!r}.")
    try:
        secret: str = tickets.ticket_issue(
            payload.path, payload.method, grant.agent, mayReplace=payload.overwrite
        )
    except TicketsFullError as error:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(error)) from error
    return FileTicketIssued(
        ticket=secret, path=payload.path, method=payload.method, expiresIn=int(TICKET_SECONDS)
    )


@lru_cache
def forwardClient_get() -> httpx.AsyncClient:
    """Return the shared client the forward uses.

    Returns:
        An asynchronous client that follows no redirects and takes no
        proxy from the environment.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(FORWARD_TIMEOUT_SECONDS), trust_env=False, follow_redirects=False
    )


async def mcp_forward(
    request: Request,
    connectorUrl: str = Depends(connectorUrl_resolve),
    client: httpx.AsyncClient = Depends(forwardClient_get),
) -> StreamingResponse:
    """Pass a request for ``/mcp`` to the connector process and stream its answer back.

    Nothing is read or changed but the headers that belong to one
    connection. The ``Authorization`` header goes through as sent: it is
    the connector that checks it.

    Args:
        request: The incoming request.
        connectorUrl: The connector's loopback origin.
        client: The shared forwarding client.

    Returns:
        The connector's answer, streamed as it arrives.

    Raises:
        HTTPException: 502 when the connector process cannot be reached.
    """
    headers: dict[str, str] = {
        name: value for name, value in request.headers.items() if name.lower() not in HOP_HEADERS
    }
    outgoing: httpx.Request = client.build_request(
        request.method,
        connectorUrl + MCP_PATH,
        params=request.query_params,
        headers=headers,
        content=await request.body(),
    )
    try:
        answer: httpx.Response = await client.send(outgoing, stream=True)
    except httpx.HTTPError as error:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "The connector process is not answering."
        ) from error

    async def body_stream() -> AsyncIterator[bytes]:
        """Relay the connector's answer and release its connection.

        Yields:
            The answer's bytes as they arrive.
        """
        try:
            async for piece in answer.aiter_raw():
                yield piece
        finally:
            await answer.aclose()

    passed: dict[str, str] = {
        name: value for name, value in answer.headers.items() if name.lower() not in HOP_HEADERS
    }
    return StreamingResponse(body_stream(), status_code=answer.status_code, headers=passed)


def mcp_register(app: FastAPI) -> None:
    """Mount the forward at the connector's public path.

    Args:
        app: The application to add the route to.

    Example:
        >>> application = FastAPI()
        >>> mcp_register(application)
        >>> [route.path for route in application.routes if route.path == "/mcp"]
        ['/mcp']
    """
    app.add_api_route(
        MCP_PATH, mcp_forward, methods=FORWARD_METHODS, response_model=None, include_in_schema=False
    )
