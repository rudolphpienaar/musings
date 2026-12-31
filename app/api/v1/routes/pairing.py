"""Pairing routes: a message-only credential without the service token.

An agent pairs with the OAuth 2.0 device authorization grant (Denniss
et al., 2019, RFC 8628). It asks ``/oauth/device_authorization`` for a
device code and a short user code, and shows a person the user code.
The administrator approves that code, proving who they are with the
service token. The agent polls ``/oauth/token`` and collects its
tokens, once. After that it renews by itself at the same endpoint with
the refresh grant (Hardt, 2012, RFC 6749, section 6).

A connector signs in through a browser instead (see ``authorize``), and
brings the authorization code it was given to the same ``/oauth/token``
endpoint. A connector is a registered client; the administrator
registers it through ``/pairing/clients``.

The two ``/oauth`` endpoints speak the standard wire format: form
encoded requests, the standard JSON answers and error codes. That is
deliberate. A browser sign-in for connectors can later be put in front
of the same token endpoint and the same grants without a second
protocol. Two things are specific to musings. ``client_id`` is the
agent's name, the author the server will stamp on what it posts. And
approval is not a web page: the administrator approves from a trusted
host, through ``/pairing/approve``, so ``verification_uri`` leads to a
page that only says so.

The ``/oauth`` endpoints take no bearer token: the caller has none yet,
or is presenting the very secret being exchanged. They are bounded in
the store instead. Everything here answers 404 unless
``MUSINGS_PAIRING_ENABLED`` is set.

Key components:
    - device_authorize: ``POST /oauth/device_authorization``.
    - device_page: ``GET /oauth/device``, the ``verification_uri``.
    - token_issue: ``POST /oauth/token``, device code and refresh grants.
    - pairing_approve, pairing_deny: ``POST /pairing/approve`` and ``/pairing/deny``, service token.
    - client_register, clients_list, client_remove: ``/pairing/clients``, service token.
    - grants_list: ``GET /pairing/grants``, service token.
    - grant_revoke: ``DELETE /pairing/grants/{grantId}``, service token.
    - grant_widen: ``POST /pairing/grants/{grantId}/scopes``, service token.

Typical usage:
    POST /api/v1/oauth/device_authorization   client_id=dot&scope=messages:read
    POST /api/v1/pairing/approve              {"user_code": "...", "agent": "dot", ...}
    POST /api/v1/oauth/token                  grant_type=urn:ietf:params:oauth:grant-type:device_code&device_code=...

Dependencies:
    FastAPI, the pairing store and models. Form bodies are parsed with
    the standard library, so no multipart package is needed. Answers
    carry ``Cache-Control: no-store`` as RFC 6749 section 5.1 requires.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
from urllib.parse import parse_qs, unquote_plus

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError

from app.core.config import settings_get
from app.core.security import token_verify
from app.models.pairing import (
    REDIRECT_MAX_LENGTH,
    USER_PATTERN,
    ClientCreate,
    ClientCreated,
    ClientInfo,
    GrantWidening,
    OAuthError,
    PairApproval,
    PairDenial,
    PairGrant,
    PairPending,
    PairPoll,
    PairRefresh,
    PairRequest,
    PairStarted,
    PairStatus,
    PairTokens,
    UserKnown,
)
from app.services import pairing_store
from app.services.file_store import FileStore, file_store_get
from app.services.layout import FILES_DIR_NAME, HOUSE_ORG_NAME
from app.services.message_store import MAIN_ROOM_NAME, RoomNameError, name_check
from app.services.room_registry import RoomRef, RoomRegistry, room_registry_get
from app.services.oauth_clients import (
    ClientCredentials,
    ClientError,
    ClientLimitError,
    ClientRegistry,
    ClientUnknownError,
    OAuthClient,
    client_registry_get,
)
from app.services.pairing_store import (
    CodeInvalidError,
    Grant,
    PairingApprovedError,
    PairingBusyError,
    PairingDeniedError,
    PairingMismatchError,
    PairingStore,
    PairingUnknownError,
    PairStart,
    TokenInvalidError,
    TokenSet,
    pairing_store_get,
)

UNKNOWN_ADDRESS: str = "unknown"
FORM_MEDIA_TYPE: str = "application/x-www-form-urlencoded"
FORM_MAX_BYTES: int = 4096
GRANT_DEVICE_CODE: str = "urn:ietf:params:oauth:grant-type:device_code"
GRANT_REFRESH: str = "refresh_token"
GRANT_CODE: str = "authorization_code"
SECRET_FIELD_MAX_LENGTH: int = 128
BASIC_PREFIX: str = "basic "
VERIFIER_MIN_LENGTH: int = 43
VERIFIER_MAX_LENGTH: int = 128
NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store", "Pragma": "no-cache"}
DEVICE_PAGE_TEXT: str = (
    "musings device pairing\n\n"
    "There is nothing to do on this page. A pairing is approved by the\n"
    "administrator, on a host that holds the service token:\n\n"
    "    musings-pair approve --agent <agent> [--post] <code>\n\n"
    "Approve only a code that your own agent has just shown you.\n"
)


class FormError(Exception):
    """A request body that is not the form the endpoint takes."""


class ClientAuthError(Exception):
    """A caller at the token endpoint that did not prove which client it is."""


def pairing_checkIsEnabled() -> None:
    """Refuse every pairing route unless pairing is switched on.

    Raises:
        HTTPException: 404 when ``MUSINGS_PAIRING_ENABLED`` is not set, so
            a server without pairing does not advertise the routes.
    """
    if not settings_get().pairingEnabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device pairing is disabled.")


def _response_seal(response: Response) -> None:
    """Mark an answer as not to be stored by anything in between.

    Args:
        response: The response being built.
    """
    response.headers.update(NO_STORE_HEADERS)


def _error_render(
    code: str, description: str, statusCode: int = status.HTTP_400_BAD_REQUEST
) -> JSONResponse:
    """Build an OAuth error answer.

    Args:
        code: The registered error code, such as ``invalid_grant``.
        description: A sentence for a person reading a log.
        statusCode: HTTP status; 400 unless the code calls for another.

    Returns:
        A JSON response in the shape of RFC 6749 section 5.2.
    """
    body: OAuthError = OAuthError(error=code, errorDescription=description)
    return JSONResponse(
        body.model_dump(by_alias=True), status_code=statusCode, headers=NO_STORE_HEADERS
    )


async def _form_read(request: Request) -> dict[str, str]:
    """Read a small form-encoded body into single values.

    Args:
        request: The incoming request.

    Returns:
        Each field's value by name. A field sent twice keeps its first
        value, except that RFC 6749 forbids repeats, so they are refused.

    Raises:
        FormError: When the body is not form encoded, is too large, is
            not UTF-8, or repeats a field.
    """
    mediaType: str = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mediaType != FORM_MEDIA_TYPE:
        raise FormError(f"The body must be {FORM_MEDIA_TYPE}.")
    raw: bytes = await request.body()
    if len(raw) > FORM_MAX_BYTES:
        raise FormError("The body is too large.")
    try:
        fields: dict[str, list[str]] = parse_qs(
            raw.decode("utf-8"), keep_blank_values=True, strict_parsing=bool(raw)
        )
    except ValueError as error:
        raise FormError("The body is not a valid form.") from error
    if any(len(values) != 1 for values in fields.values()):
        raise FormError("A parameter may be given once only.")
    return {name: values[0] for name, values in fields.items()}


def _client_identify(
    request: Request, form: dict[str, str], registry: ClientRegistry, isRequired: bool
) -> OAuthClient | None:
    """Work out which registered client is calling the token endpoint.

    A client proves itself with HTTP Basic or with ``client_id`` and
    ``client_secret`` in the form (RFC 6749, section 2.3.1). A public
    client sends ``client_id`` alone. A paired device is not a
    registered client: it sends no credentials, or an agent name the
    registry does not know, and is then no client at all.

    Args:
        request: The token request, for its ``Authorization`` header.
        form: The request's form fields.
        registry: Client registry.
        isRequired: Whether the grant can only be used by a registered client.

    Returns:
        The authenticated client, or None for a caller that is not a
        registered client when one is not required.

    Raises:
        ClientAuthError: When credentials are malformed or wrong, or a
            client is required and none is named.
    """
    clientId: str = form.get("client_id", "")
    secret: str | None = form.get("client_secret")
    header: str = request.headers.get("authorization", "")
    isBasic: bool = header.lower().startswith(BASIC_PREFIX)
    if isBasic:
        try:
            decoded: str = base64.b64decode(header[len(BASIC_PREFIX) :], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as error:
            raise ClientAuthError("Malformed Basic credentials.") from error
        name, separator, password = decoded.partition(":")
        if not separator or (clientId and clientId != unquote_plus(name)):
            raise ClientAuthError("Malformed Basic credentials.")
        clientId, secret = unquote_plus(name), unquote_plus(password)
    try:
        return registry.client_authenticate(clientId, secret)
    except ClientUnknownError as error:
        if isRequired or isBasic or secret is not None:
            raise ClientAuthError("Client authentication failed.") from error
        return None
    except ClientError as error:
        raise ClientAuthError("Client authentication failed.") from error


def _tokens_render(tokens: TokenSet) -> PairTokens:
    """Shape a token set as the wire answer.

    Args:
        tokens: Raw tokens and their grant.

    Returns:
        The answer a device receives.
    """
    grant: Grant = tokens.grant
    return PairTokens(
        accessToken=tokens.accessToken,
        expiresIn=pairing_store.ACCESS_SECONDS,
        refreshToken=tokens.refreshToken,
        refreshExpiresIn=pairing_store.REFRESH_SECONDS,
        scope=" ".join(grant.scopes),
        agent=grant.agent,
        grantId=grant.grantId,
    )


def _client_render(client: OAuthClient) -> ClientInfo:
    """Shape a registered client as the administrator sees it.

    Args:
        client: The stored registration.

    Returns:
        The client without its secret digest.
    """
    return ClientInfo(
        clientId=client.clientId,
        agent=client.agent,
        redirectUris=client.redirectUris,
        isPublic=client.isPublic,
        createdAt=client.createdAt,
    )


# The names a user cannot have: the main room's, which is everyone's, the word
# that follows ``/rooms/`` in the path of the feed,
# and the two names the layout on disk keeps: the server's own organisation, and
# the folder of an organisation's files.
USER_NAMES_RESERVED: frozenset[str] = frozenset(
    {MAIN_ROOM_NAME, "feed", HOUSE_ORG_NAME, FILES_DIR_NAME}
)

router = APIRouter(dependencies=[Depends(pairing_checkIsEnabled)])


def userName_checkIsValid(name: str) -> bool:
    """Decide whether a name can be a user's.

    Args:
        name: The name asked for.

    Returns:
        True if it is an agent's name with no dot in it, can be a room's
        name, and is not one of the reserved ones.

    Example:
        >>> userName_checkIsValid("reza"), userName_checkIsValid("main"), userName_checkIsValid("a.b")
        (True, False, False)
    """
    if name in USER_NAMES_RESERVED or re.fullmatch(USER_PATTERN, name) is None:
        return False
    try:
        name_check(name)
    except RoomNameError:
        return False
    return True


@router.get("/users/{name}", response_model=UserKnown)
def user_find(
    name: str,
    response: Response,
    files: FileStore = Depends(file_store_get),
) -> UserKnown:
    """Say whether there is a user of a name. Needs no token.

    The web client asks this before anyone has signed in, to tell a new
    user from one coming back. It gives away that a name is in use and
    nothing more; the name is in the address the user was given.

    Args:
        name: The name, from the path.
        response: The response, to forbid caching.
        files: The file store, whose ``users`` folder is the record.

    Returns:
        The name, and whether a user of it has been made. A name that
        could not be a user's is answered as not existing.

    Example:
        >>> from pathlib import Path
        >>> user_find("reza", Response(), FileStore(Path("/nonexistent"))).exists
        False
    """
    _response_seal(response)
    isKnown: bool = userName_checkIsValid(name) and bool(files.roomFolder_find(name))
    return UserKnown(name=name, exists=isKnown)


@router.post(
    "/oauth/device_authorization",
    response_model=PairStarted,
    responses={400: {"model": OAuthError}, 429: {"model": OAuthError}},
)
async def device_authorize(
    request: Request,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
) -> PairStarted | JSONResponse:
    """Device: ask to be paired (RFC 8628 section 3.1).

    The form carries ``client_id``, the agent's name, and ``scope``, one
    or more of ``messages:read``, ``messages:post``, ``rooms:manage``,
    ``files:read`` and ``files:write``
    separated by a
    space. With ``home=true`` the device asks to be a user: confined to
    a room and folder of its own name. It can then be approved in no
    other way, so a slip in the approval cannot give it more.

    Args:
        request: The form-encoded request, also the caller's address.
        response: The response, to forbid caching.
        store: Pairing store.

    Returns:
        The device code, user code, where approval happens, and how long
        and how often to poll; or an OAuth error: ``invalid_request`` for
        a malformed form or agent name, ``invalid_scope`` for an unknown
        scope, ``temporarily_unavailable`` with status 429 at a limit.
    """
    _response_seal(response)
    try:
        form: dict[str, str] = await _form_read(request)
    except FormError as error:
        return _error_render("invalid_request", str(error))
    scopeNames: list[str] = form.get("scope", "").split()
    try:
        asked: PairRequest = PairRequest(agent=form.get("client_id", ""), scopes=scopeNames)
    except ValidationError as error:
        isScope: bool = any(item["loc"][:1] == ("scopes",) for item in error.errors())
        if isScope:
            return _error_render(
                "invalid_scope",
                "scope must be one or more of messages:read, messages:post, rooms:manage, "
                "files:read and files:write.",
            )
        return _error_render("invalid_request", "client_id must be an agent name.")
    wantsHome: bool = form.get("home", "") == "true"
    if wantsHome and not userName_checkIsValid(asked.agent):
        return _error_render("invalid_request", f"No user can be named {asked.agent!r}.")
    address: str = request.client.host if request.client else UNKNOWN_ADDRESS
    try:
        started: PairStart = store.pairing_start(
            asked.agent, asked.scopes, address, wantsHome=wantsHome
        )
    except PairingBusyError as error:
        return _error_render(
            "temporarily_unavailable", str(error), status.HTTP_429_TOO_MANY_REQUESTS
        )
    return PairStarted(
        deviceCode=started.deviceCode,
        userCode=started.userCode,
        verificationUri=str(request.url_for("device_page")),
        expiresIn=pairing_store.PAIR_SECONDS,
        interval=pairing_store.INTERVAL_SECONDS,
    )


@router.get("/oauth/device", response_class=PlainTextResponse)
def device_page() -> str:
    """Say where a pairing is approved; this is the ``verification_uri``.

    Returns:
        Plain text. Approval is a command on the administrator's host,
        so the page has nothing to click.
    """
    return DEVICE_PAGE_TEXT


@router.post(
    "/oauth/token",
    response_model=PairTokens,
    responses={400: {"model": OAuthError}, 401: {"model": OAuthError}},
)
async def token_issue(
    request: Request,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    registry: ClientRegistry = Depends(client_registry_get),
) -> PairTokens | JSONResponse:
    """Collect tokens for an approved pairing or sign-in, or renew them.

    The form's ``grant_type`` selects one of three grants. The device
    code grant (RFC 8628 section 3.4) takes ``device_code``. The
    authorization code grant (RFC 6749 section 4.1.3) takes ``code``,
    ``redirect_uri`` and the PKCE ``code_verifier``, from a registered
    client that proves itself. The refresh grant (RFC 6749 section 6)
    takes ``refresh_token``, and for a grant given to a registered
    client, that client's proof as well.

    Args:
        request: The form-encoded request.
        response: The response, to forbid caching.
        store: Pairing store.
        registry: Client registry.

    Returns:
        New access and refresh tokens; or an OAuth error with status 400.
        While polling: ``authorization_pending`` until approved,
        ``slow_down`` when polled too soon, ``access_denied`` when the
        administrator refused, ``expired_token`` once the request has
        lapsed or been collected. ``invalid_grant`` for an authorization
        code or refresh token that is unknown, expired, used before, or
        does not fit the request. ``invalid_client`` with status 401
        when a client fails to prove itself. Otherwise
        ``invalid_request`` or ``unsupported_grant_type``.
    """
    _response_seal(response)
    try:
        form: dict[str, str] = await _form_read(request)
    except FormError as error:
        return _error_render("invalid_request", str(error))
    grantType: str = form.get("grant_type", "")
    if grantType == GRANT_DEVICE_CODE:
        return _deviceCode_redeem(form, store)
    if grantType not in (GRANT_CODE, GRANT_REFRESH):
        if not grantType:
            return _error_render("invalid_request", "grant_type is required.")
        return _error_render(
            "unsupported_grant_type", "Only the device code, authorization code and refresh grants."
        )
    try:
        client: OAuthClient | None = _client_identify(
            request, form, registry, isRequired=grantType == GRANT_CODE
        )
    except ClientAuthError as error:
        refused: JSONResponse = _error_render(
            "invalid_client", str(error), status.HTTP_401_UNAUTHORIZED
        )
        refused.headers["WWW-Authenticate"] = 'Basic realm="musings"'
        return refused
    if grantType == GRANT_REFRESH:
        return _refreshToken_redeem(form, store, client)
    return _authorizationCode_redeem(form, store, client)


def _deviceCode_redeem(form: dict[str, str], store: PairingStore) -> PairTokens | JSONResponse:
    """Answer one poll of the device code grant.

    Args:
        form: The request's form fields.
        store: Pairing store.

    Returns:
        The tokens once approved, else the OAuth error that tells the
        device what to do next.
    """
    try:
        poll: PairPoll = PairPoll(deviceCode=form.get("device_code", ""))
    except ValidationError:
        return _error_render("invalid_request", "device_code is missing or malformed.")
    try:
        tokens: TokenSet | None = store.pairing_redeem(poll.deviceCode)
    except PairingUnknownError as error:
        return _error_render("expired_token", str(error))
    except PairingDeniedError as error:
        return _error_render("access_denied", str(error))
    except PairingBusyError as error:
        return _error_render("slow_down", str(error))
    if tokens is None:
        return _error_render("authorization_pending", "Not approved yet.")
    return _tokens_render(tokens)


def _authorizationCode_redeem(
    form: dict[str, str], store: PairingStore, client: OAuthClient | None
) -> PairTokens | JSONResponse:
    """Answer the authorization code grant.

    Args:
        form: The request's form fields.
        store: Pairing store.
        client: The authenticated client; the grant requires one.

    Returns:
        The tokens, or ``invalid_grant`` when the code is unknown,
        expired, used before, or bound to another client, redirect
        address, verifier or resource.
    """
    code: str = form.get("code", "")
    redirectUri: str = form.get("redirect_uri", "")
    verifier: str = form.get("code_verifier", "")
    isWellFormed: bool = (
        client is not None
        and 0 < len(code) <= SECRET_FIELD_MAX_LENGTH
        and 0 < len(redirectUri) <= REDIRECT_MAX_LENGTH
        and VERIFIER_MIN_LENGTH <= len(verifier) <= VERIFIER_MAX_LENGTH
        and verifier.isascii()
    )
    if client is None or not isWellFormed:
        return _error_render(
            "invalid_request", "code, redirect_uri and code_verifier are required."
        )
    try:
        tokens: TokenSet = store.code_redeem(
            code, client.clientId, redirectUri, verifier, form.get("resource")
        )
    except CodeInvalidError as error:
        return _error_render("invalid_grant", str(error))
    except PairingBusyError as error:
        return _error_render(
            "temporarily_unavailable", str(error), status.HTTP_429_TOO_MANY_REQUESTS
        )
    return _tokens_render(tokens)


def _refreshToken_redeem(
    form: dict[str, str], store: PairingStore, client: OAuthClient | None
) -> PairTokens | JSONResponse:
    """Answer the refresh grant.

    Args:
        form: The request's form fields.
        store: Pairing store.
        client: The authenticated client, or None for a paired device.

    Returns:
        New tokens, or ``invalid_grant`` when the refresh token is dead
        or belongs to another client.
    """
    try:
        renewal: PairRefresh = PairRefresh(refreshToken=form.get("refresh_token", ""))
    except ValidationError:
        return _error_render("invalid_request", "refresh_token is missing or malformed.")
    try:
        return _tokens_render(
            store.tokens_refresh(
                renewal.refreshToken, None if client is None else client.clientId
            )
        )
    except TokenInvalidError as error:
        return _error_render("invalid_grant", str(error))


@router.post("/pairing/approve", response_model=PairStatus)
async def pairing_approve(
    payload: PairApproval,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
    registry: RoomRegistry = Depends(room_registry_get),
    files: FileStore = Depends(file_store_get),
) -> PairStatus:
    """Administrator: approve the request a device is showing the code for.

    With ``home`` the agent becomes a user: an organisation of its own
    name is made if it is not there, with a room of that name and a
    folder of files, and the grant is confined to the organisation. A
    room of the user's name that the server's own organisation already
    had is moved into the user's, with all that was said in it.
    Approving a second device for the same user gives it the same
    organisation.

    Args:
        payload: The code, and the agent and scopes being granted.
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).
        registry: The rooms, for a user's room.
        files: The file store, for a user's folder.

    Returns:
        ``approved``.

    Raises:
        HTTPException: 404 for an unknown or lapsed code, 409 when it was
            approved already, 400 when the agent or scopes do not fit, or
            the agent's name cannot be a user's.
    """
    _response_seal(response)
    if payload.home and not userName_checkIsValid(payload.agent):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"No user can be named {payload.agent!r}."
        )
    try:
        store.pairing_approve(
            payload.userCode, payload.agent, payload.scopes, payload.home, payload.admin
        )
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except PairingApprovedError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    except PairingMismatchError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    if payload.home:
        registry.org_create(payload.agent)
        earlier = RoomRef(registry.house, payload.agent)
        if earlier in registry.rooms and RoomRef(payload.agent, payload.agent) not in registry.rooms:
            await registry.room_move(earlier, payload.agent)
        registry.room_create(payload.agent, payload.agent)
        files.userFolder_make(payload.agent)
    return PairStatus(status="approved")


@router.get("/pairing/pending", response_model=list[PairPending])
def pending_list(
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> list[PairPending]:
    """Administrator: list the requests waiting for approval.

    Args:
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        One entry per waiting request, oldest first: who asks, for what,
        from where, and whether it asked to be a user. Empty when nothing
        is waiting.
    """
    _response_seal(response)
    now: float = time.time()
    return [
        PairPending(
            userCode=pair.userCode,
            agent=pair.agent,
            scopes=sorted(pair.scopes),
            wantsHome=pair.wantsHome,
            kind="device" if pair.signIn is None else "connector",
            address=pair.address,
            expiresIn=max(0, int(pair.expires - now)),
            isApproved=pair.approvedScopes is not None,
        )
        for pair in store.pending_list()
    ]


@router.get("/pairing/grants", response_model=list[PairGrant])
def grants_list(
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> list[PairGrant]:
    """Administrator: list who is paired.

    Args:
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        One entry per grant, oldest first. Empty when nobody is paired.
    """
    _response_seal(response)
    return [
        PairGrant(
            grantId=grant.grantId,
            agent=grant.agent,
            scopes=grant.scopes,
            renewableUntil=grant.refreshExpires,
            clientId=grant.clientId,
            resource=grant.resource,
            home=grant.home,
            rooms=grant.rooms,
            admittedBy=grant.admittedBy,
        )
        for grant in store.grants_list()
    ]


@router.delete("/pairing/grants/{grantId}", response_model=PairStatus)
def grant_revoke(
    grantId: str,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> PairStatus:
    """Administrator: revoke one grant.

    Args:
        grantId: The grant's public handle.
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        ``revoked``.

    Raises:
        HTTPException: 404 when there is no such grant.
    """
    _response_seal(response)
    try:
        store.grant_revoke(grantId)
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    return PairStatus(status="revoked")


@router.post("/pairing/grants/{grantId}/scopes", response_model=PairGrant)
def grant_widen(
    grantId: str,
    payload: GrantWidening,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> PairGrant:
    """Administrator: add scopes to a grant that already exists.

    A pairing gives a device no more than it asked for. This is the
    other way a grant comes by a scope: the administrator, holding the
    service token and naming the grant, adds it. It is for giving agents
    that are already paired a permission that did not exist when they
    paired, without pairing each again. The grant's tokens are unchanged
    and carry the new scopes from the next request on.

    Args:
        grantId: The grant's public handle.
        payload: The scopes to add.
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        The grant as it now stands.

    Raises:
        HTTPException: 404 when there is no such grant; 400 when the
            scope cannot be given to a grant of its kind.
    """
    _response_seal(response)
    try:
        grant: Grant = store.grant_widen(grantId, payload.add)
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except PairingMismatchError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    return PairGrant(
        grantId=grant.grantId,
        agent=grant.agent,
        scopes=grant.scopes,
        renewableUntil=grant.refreshExpires,
        clientId=grant.clientId,
        resource=grant.resource,
    )


@router.post("/pairing/deny", response_model=PairStatus)
def pairing_deny(
    payload: PairDenial,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> PairStatus:
    """Administrator: refuse the request a device or sign-in page is showing the code for.

    Args:
        payload: The code.
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        ``denied``.

    Raises:
        HTTPException: 404 for an unknown or lapsed code.
    """
    _response_seal(response)
    try:
        store.pairing_deny(payload.userCode)
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    return PairStatus(status="denied")


@router.post(
    "/pairing/clients", response_model=ClientCreated, status_code=status.HTTP_201_CREATED
)
def client_register(
    payload: ClientCreate,
    response: Response,
    registry: ClientRegistry = Depends(client_registry_get),
    _token: str = Depends(token_verify),
) -> ClientCreated:
    """Administrator: register a connector as an OAuth client.

    Args:
        payload: The agent name, the redirect addresses, and whether the
            client is public.
        response: The response, to forbid caching.
        registry: Client registry.
        _token: Verified service token (unused beyond verification).

    Returns:
        The registration with its ``client_id`` and, for a confidential
        client, the ``client_secret``, which is not stored and cannot be
        shown again.

    Raises:
        HTTPException: 409 when the registry is full.
    """
    _response_seal(response)
    try:
        made: ClientCredentials = registry.client_register(
            payload.agent, payload.redirectUris, payload.isPublic
        )
    except ClientLimitError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    return ClientCreated(**_client_render(made.client).model_dump(), clientSecret=made.secret)


@router.get("/pairing/clients", response_model=list[ClientInfo])
def clients_list(
    response: Response,
    registry: ClientRegistry = Depends(client_registry_get),
    _token: str = Depends(token_verify),
) -> list[ClientInfo]:
    """Administrator: list the registered clients.

    Args:
        response: The response, to forbid caching.
        registry: Client registry.
        _token: Verified service token (unused beyond verification).

    Returns:
        One entry per client, oldest first. Empty when none is registered.
    """
    _response_seal(response)
    return [_client_render(client) for client in registry.clients_list()]


@router.delete("/pairing/clients/{clientId}", response_model=PairStatus)
def client_remove(
    clientId: str,
    response: Response,
    registry: ClientRegistry = Depends(client_registry_get),
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> PairStatus:
    """Administrator: remove a client and revoke every grant given to it.

    Args:
        clientId: The client's identifier.
        response: The response, to forbid caching.
        registry: Client registry.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        ``removed``.

    Raises:
        HTTPException: 404 when no such client is registered.
    """
    _response_seal(response)
    try:
        registry.client_remove(clientId)
    except ClientUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    store.grants_revokeByClient(clientId)
    return PairStatus(status="removed")
