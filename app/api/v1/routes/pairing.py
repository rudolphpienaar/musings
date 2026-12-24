"""Pairing routes: a message-only credential without the service token.

An agent pairs with the OAuth 2.0 device authorization grant (Denniss
et al., 2019, RFC 8628). It asks ``/oauth/device_authorization`` for a
device code and a short user code, and shows a person the user code.
The administrator approves that code, proving who they are with the
service token. The agent polls ``/oauth/token`` and collects its
tokens, once. After that it renews by itself at the same endpoint with
the refresh grant (Hardt, 2012, RFC 6749, section 6).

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
    - pairing_approve: ``POST /pairing/approve``, service token.
    - grants_list: ``GET /pairing/grants``, service token.
    - grant_revoke: ``DELETE /pairing/grants/{grantId}``, service token.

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

from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError

from app.core.config import settings_get
from app.core.security import token_verify
from app.models.pairing import (
    OAuthError,
    PairApproval,
    PairGrant,
    PairPoll,
    PairRefresh,
    PairRequest,
    PairStarted,
    PairStatus,
    PairTokens,
)
from app.services import pairing_store
from app.services.pairing_store import (
    Grant,
    PairingApprovedError,
    PairingBusyError,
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


router = APIRouter(dependencies=[Depends(pairing_checkIsEnabled)])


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
    or both of ``messages:read`` and ``messages:post`` separated by a
    space.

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
            return _error_render("invalid_scope", "scope must be messages:read, messages:post, or both.")
        return _error_render("invalid_request", "client_id must be an agent name.")
    address: str = request.client.host if request.client else UNKNOWN_ADDRESS
    try:
        started: PairStart = store.pairing_start(asked.agent, asked.scopes, address)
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
    responses={400: {"model": OAuthError}},
)
async def token_issue(
    request: Request,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
) -> PairTokens | JSONResponse:
    """Device: collect tokens for an approved pairing, or renew them.

    The form's ``grant_type`` selects one of two grants. The device code
    grant (RFC 8628 section 3.4) takes ``device_code``. The refresh grant
    (RFC 6749 section 6) takes ``refresh_token``.

    Args:
        request: The form-encoded request.
        response: The response, to forbid caching.
        store: Pairing store.

    Returns:
        New access and refresh tokens; or an OAuth error with status 400.
        While polling: ``authorization_pending`` until approved,
        ``slow_down`` when polled too soon, ``expired_token`` once the
        request has lapsed or been collected. On renewal:
        ``invalid_grant`` when the refresh token is unknown, expired,
        revoked or was used before. Otherwise ``invalid_request`` or
        ``unsupported_grant_type``.
    """
    _response_seal(response)
    try:
        form: dict[str, str] = await _form_read(request)
    except FormError as error:
        return _error_render("invalid_request", str(error))
    grantType: str = form.get("grant_type", "")
    if grantType == GRANT_DEVICE_CODE:
        return _deviceCode_redeem(form, store)
    if grantType == GRANT_REFRESH:
        return _refreshToken_redeem(form, store)
    if not grantType:
        return _error_render("invalid_request", "grant_type is required.")
    return _error_render("unsupported_grant_type", "Only the device code and refresh grants.")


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
    except PairingBusyError as error:
        return _error_render("slow_down", str(error))
    if tokens is None:
        return _error_render("authorization_pending", "Not approved yet.")
    return _tokens_render(tokens)


def _refreshToken_redeem(form: dict[str, str], store: PairingStore) -> PairTokens | JSONResponse:
    """Answer the refresh grant.

    Args:
        form: The request's form fields.
        store: Pairing store.

    Returns:
        New tokens, or ``invalid_grant`` when the refresh token is dead.
    """
    try:
        renewal: PairRefresh = PairRefresh(refreshToken=form.get("refresh_token", ""))
    except ValidationError:
        return _error_render("invalid_request", "refresh_token is missing or malformed.")
    try:
        return _tokens_render(store.tokens_refresh(renewal.refreshToken))
    except TokenInvalidError as error:
        return _error_render("invalid_grant", str(error))


@router.post("/pairing/approve", response_model=PairStatus)
def pairing_approve(
    payload: PairApproval,
    response: Response,
    store: PairingStore = Depends(pairing_store_get),
    _token: str = Depends(token_verify),
) -> PairStatus:
    """Administrator: approve the request a device is showing the code for.

    Args:
        payload: The code, and the agent and scopes being granted.
        response: The response, to forbid caching.
        store: Pairing store.
        _token: Verified service token (unused beyond verification).

    Returns:
        ``approved``.

    Raises:
        HTTPException: 404 for an unknown or lapsed code, 409 when it was
            approved already, 400 when the agent or scopes do not fit.
    """
    _response_seal(response)
    try:
        store.pairing_approve(payload.userCode, payload.agent, payload.scopes)
    except PairingUnknownError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except PairingApprovedError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    except PairingMismatchError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    return PairStatus(status="approved")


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
