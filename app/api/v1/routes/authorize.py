"""Browser sign-in for connectors: the OAuth authorization code grant.

A connector, such as an assistant's custom MCP app, cannot show a
person a short code and poll for approval the way a paired device does.
It sends the person's browser here instead, with the authorization code
grant of OAuth 2.0 (Hardt, 2012, RFC 6749, section 4.1) and PKCE
(Sakimura et al., 2015, RFC 7636). This is the flow the MCP
authorization specification (revision 2025-11-25) requires of a server.

What is musings' own is the approval. A conventional authorization
server asks the person to log in and press a button. This one has no
logins and puts no credential in a browser. The page shows a short
code, and the administrator approves that code from a trusted host with
``musings-pair approve``, exactly as for a paired device. The page
waits, and once the code is approved it sends the browser back to the
connector with a one-use authorization code. The connector exchanges
that at ``/oauth/token``.

The two discovery documents are here as well: authorization server
metadata (Jones et al., 2018, RFC 8414) and protected resource metadata
(Jones et al., 2025, RFC 9728). A connector reads them to learn where
to sign in.

All of it answers 404 unless pairing is on and ``MUSINGS_OAUTH_ISSUER``
names the server's public address.

Key components:
    - signin_start: ``GET /oauth/authorize``.
    - signin_wait: ``GET /oauth/authorize/wait``, the page that waits.
    - serverMetadata_get, resourceMetadata_get: the discovery documents.
    - issuer_resolve, resource_resolve: the two public identifiers.
    - wellKnown_register: mount the discovery documents at the site root.

Typical usage:
    GET /api/v1/oauth/authorize?response_type=code&client_id=mcp_...&redirect_uri=...
        &code_challenge=...&code_challenge_method=S256&state=...&resource=...
    (the administrator runs: musings-pair approve --agent gemini --post CODE)
    -> 302 to the redirect address with ?code=...&state=...&iss=...

Dependencies:
    FastAPI, the pairing store, the client registry. The pages are plain
    HTML with no script, style or outside resource, and refresh
    themselves with a ``meta`` element.
"""

from __future__ import annotations

import html
import re
from typing import get_args
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.config import API_PREFIX, MCP_PATH, settings_get
from app.models.pairing import ALL_SCOPES, ResourceMetadata, Scope, ServerMetadata
from app.services import pairing_store
from app.services.oauth_clients import (
    ClientRegistry,
    ClientUnknownError,
    OAuthClient,
    client_registry_get,
)
from app.services.pairing_store import (
    PairingBusyError,
    PairingStore,
    PairingUnknownError,
    PairStart,
    SignIn,
    SignInOutcome,
    pairing_store_get,
    secret_digest,
)

UNKNOWN_ADDRESS: str = "unknown"
COOKIE_PREFIX: str = "musings_signin_"
REQUEST_ID_LENGTH: int = 16
REQUEST_ID_PATTERN: re.Pattern[str] = re.compile(r"^[0-9a-f]{16}$")
CHALLENGE_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
# The value is the client's own and is only echoed back. Gemini's is 1,134
# characters, so the limit is there to bound a request, not to shape one.
STATE_MAX_LENGTH: int = 4096
REFRESH_SECONDS: int = 3
OAUTH_PATH: str = f"{API_PREFIX}/oauth"
PAGE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


class SignInRefusal(Exception):
    """A sign-in request that is refused, and the OAuth error that says why.

    Attributes:
        code: The registered error code, such as ``invalid_scope``.
        description: A sentence for a person reading a log.

    Example:
        >>> SignInRefusal("invalid_scope", "Unknown scope.").code
        'invalid_scope'
    """

    def __init__(self, code: str, description: str) -> None:
        """Record the error code and its description.

        Args:
            code: The registered error code.
            description: A sentence for a person reading a log.
        """
        super().__init__(description)
        self.code: str = code
        self.description: str = description


def issuer_resolve() -> str:
    """Return the server's public identifier, or refuse when sign-in is off.

    Returns:
        The issuer: the ``https`` origin from ``MUSINGS_OAUTH_ISSUER``.

    Raises:
        HTTPException: 404 when pairing is off or no issuer is set, so a
            server without connector sign-in does not advertise it.
    """
    settings = settings_get()
    if not settings.pairingEnabled or settings.oauthIssuer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connector sign-in is disabled.")
    return settings.oauthIssuer


def resource_resolve(issuer: str) -> str:
    """Return the identifier of the one resource tokens are issued for.

    Args:
        issuer: The server's public identifier.

    Returns:
        The connector's public address, which is its resource identifier
        (Campbell et al., 2020, RFC 8707, section 2).

    Example:
        >>> resource_resolve("https://musings.example.org")
        'https://musings.example.org/mcp'
    """
    return issuer + MCP_PATH


def serverMetadata_build(issuer: str) -> ServerMetadata:
    """Describe this authorization server to a client.

    Args:
        issuer: The server's public identifier.

    Returns:
        The metadata document, with every endpoint as a full address.

    Example:
        >>> serverMetadata_build("https://m.example.org").tokenEndpoint
        'https://m.example.org/api/v1/oauth/token'
    """
    return ServerMetadata(
        issuer=issuer,
        authorizationEndpoint=f"{issuer}{OAUTH_PATH}/authorize",
        tokenEndpoint=f"{issuer}{OAUTH_PATH}/token",
        deviceAuthorizationEndpoint=f"{issuer}{OAUTH_PATH}/device_authorization",
    )


def redirect_build(redirectUri: str, parameters: dict[str, str]) -> str:
    """Add parameters to a redirect address, keeping any it already has.

    Args:
        redirectUri: The registered redirect address.
        parameters: What to add to its query.

    Returns:
        The address to send the browser to.

    Example:
        >>> redirect_build("https://e.org/cb?tenant=1", {"code": "abc"})
        'https://e.org/cb?tenant=1&code=abc'
    """
    parts = urlsplit(redirectUri)
    query: list[tuple[str, str]] = parse_qsl(parts.query, keep_blank_values=True)
    query.extend(parameters.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def page_render(title: str, paragraphs: list[str], refreshUrl: str | None = None) -> HTMLResponse:
    """Build one of the sign-in pages.

    Every value is escaped, and the page loads nothing from anywhere:
    no script, no style sheet, no image.

    Args:
        title: The page's heading.
        paragraphs: Its text, one paragraph each; a paragraph starting
            with four spaces is shown as preformatted text.
        refreshUrl: An address to reload after ``REFRESH_SECONDS``, for
            the page that waits.

    Returns:
        The page, with headers that forbid caching, framing and referrers.

    Example:
        >>> page_render("Sign-in expired", ["Start again."]).status_code
        200
    """
    refresh: str = (
        ""
        if refreshUrl is None
        else f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}; url={html.escape(refreshUrl)}">'
    )
    body: str = "".join(
        f"<pre>{html.escape(text.strip())}</pre>"
        if text.startswith("    ")
        else f"<p>{html.escape(text)}</p>"
        for text in paragraphs
    )
    document: str = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f"{refresh}<title>musings: {html.escape(title)}</title></head>"
        f"<body><h1>{html.escape(title)}</h1>{body}</body></html>"
    )
    return HTMLResponse(document, headers=PAGE_HEADERS)


def _scopes_parse(scope: str | None) -> frozenset[Scope]:
    """Read the ``scope`` parameter of a sign-in.

    Args:
        scope: Space-separated scope names, or None.

    Returns:
        The scopes asked for; every supported scope when none is named,
        which the administrator may still narrow at approval.

    Raises:
        SignInRefusal: ``invalid_scope`` for a name that is not a scope.
    """
    if scope is None or not scope.split():
        return frozenset(ALL_SCOPES)
    names: list[str] = scope.split()
    known: tuple[str, ...] = get_args(Scope)
    if any(name not in known for name in names):
        raise SignInRefusal("invalid_scope", "scope must be messages:read, messages:post, or both.")
    return frozenset(name for name in ALL_SCOPES if name in names)


def _signIn_parse(request: Request, client: OAuthClient, redirectUri: str, issuer: str) -> SignIn:
    """Check the rest of a sign-in request, once its client and redirect are known.

    Args:
        request: The sign-in request.
        client: The registered client.
        redirectUri: Its redirect address, already matched.
        issuer: The server's public identifier.

    Returns:
        What the sign-in asked for.

    Raises:
        SignInRefusal: With the OAuth error to send back to the client.
    """
    query = request.query_params
    if query.get("response_type") != "code":
        raise SignInRefusal("unsupported_response_type", "Only response_type=code.")
    challenge: str = query.get("code_challenge", "")
    if query.get("code_challenge_method") != "S256" or not CHALLENGE_PATTERN.match(challenge):
        raise SignInRefusal("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    state: str | None = query.get("state")
    if state is not None and len(state) > STATE_MAX_LENGTH:
        raise SignInRefusal("invalid_request", "state is too long.")
    resource: str = resource_resolve(issuer)
    if query.get("resource", resource) != resource:
        raise SignInRefusal("invalid_target", f"resource must be {resource}.")
    return SignIn(
        clientId=client.clientId,
        redirectUri=redirectUri,
        state=state,
        codeChallenge=challenge,
        resource=resource,
    )


def _refusal_redirect(redirectUri: str, state: str | None, issuer: str, refusal: SignInRefusal) -> RedirectResponse:
    """Send the browser back to the client with an error (RFC 6749, section 4.1.2.1).

    Args:
        redirectUri: The registered redirect address.
        state: The client's correlation value, if it sent one.
        issuer: The server's public identifier.
        refusal: The error to report.

    Returns:
        The redirect.
    """
    parameters: dict[str, str] = {
        "error": refusal.code,
        "error_description": refusal.description,
        "iss": issuer,
    }
    if state is not None:
        parameters["state"] = state
    return RedirectResponse(
        redirect_build(redirectUri, parameters), status.HTTP_302_FOUND, headers=PAGE_HEADERS
    )


def _client_match(registry: ClientRegistry, clientId: str, redirectUri: str) -> OAuthClient | None:
    """Find the client a sign-in names, if its redirect address is registered for it.

    Args:
        registry: Client registry.
        clientId: The ``client_id`` of the request.
        redirectUri: The ``redirect_uri`` of the request.

    Returns:
        The client, or None when it is unknown or the address is not one
        of its registered ones, compared character for character.
    """
    try:
        client: OAuthClient = registry.client_get(clientId)
    except ClientUnknownError:
        return None
    return client if redirectUri in client.redirectUris else None


router = APIRouter()


@router.get("/oauth/authorize", response_class=HTMLResponse, response_model=None)
def signin_start(
    request: Request,
    issuer: str = Depends(issuer_resolve),
    store: PairingStore = Depends(pairing_store_get),
    registry: ClientRegistry = Depends(client_registry_get),
) -> Response:
    """Connector's browser: start a sign-in (RFC 6749, section 4.1.1).

    The query carries ``response_type=code``, ``client_id``,
    ``redirect_uri``, ``code_challenge`` with
    ``code_challenge_method=S256``, and optionally ``scope``, ``state``
    and ``resource``.

    Args:
        request: The sign-in request, also the caller's address.
        issuer: The server's public identifier.
        store: Pairing store.
        registry: Client registry.

    Returns:
        A redirect to the page that waits for approval. An unknown
        client or a redirect address that is not registered for it gets
        an error page with status 400 and no redirect, since the address
        cannot be trusted. Any other fault is reported to the client by
        a redirect carrying ``error``.
    """
    query = request.query_params
    redirectUri: str = query.get("redirect_uri", "")
    client: OAuthClient | None = _client_match(registry, query.get("client_id", ""), redirectUri)
    if client is None:
        page: HTMLResponse = page_render(
            "Sign-in refused",
            [
                "This sign-in names a client or a return address that is not registered here.",
                "Nothing was sent anywhere. The administrator registers a connector with "
                "musings-pair client add, giving its exact return address.",
            ],
        )
        page.status_code = status.HTTP_400_BAD_REQUEST
        return page
    try:
        scopes: frozenset[Scope] = _scopes_parse(query.get("scope"))
        signIn: SignIn = _signIn_parse(request, client, redirectUri, issuer)
        address: str = request.client.host if request.client else UNKNOWN_ADDRESS
        try:
            started: PairStart = store.pairing_start(client.agent, scopes, address, signIn)
        except PairingBusyError as error:
            raise SignInRefusal("temporarily_unavailable", str(error)) from error
    except SignInRefusal as refusal:
        return _refusal_redirect(redirectUri, query.get("state"), issuer, refusal)
    requestId: str = secret_digest(started.deviceCode)[:REQUEST_ID_LENGTH]
    answer = RedirectResponse(
        f"{OAUTH_PATH}/authorize/wait?request={requestId}",
        status.HTTP_303_SEE_OTHER,
        headers=PAGE_HEADERS,
    )
    # The secret that can collect the authorization code stays in a cookie
    # the page's address does not reveal, so a copied link is not enough.
    answer.set_cookie(
        COOKIE_PREFIX + requestId,
        started.deviceCode,
        max_age=pairing_store.PAIR_SECONDS,
        path=f"{OAUTH_PATH}/authorize",
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )
    return answer


@router.get("/oauth/authorize/wait", response_class=HTMLResponse, response_model=None)
def signin_wait(
    request: Request,
    issuer: str = Depends(issuer_resolve),
    store: PairingStore = Depends(pairing_store_get),
) -> Response:
    """Connector's browser: wait for the administrator, then go back to the client.

    Args:
        request: The request, carrying ``request`` and its cookie.
        issuer: The server's public identifier.
        store: Pairing store.

    Returns:
        While unapproved, a page showing the code to approve, which
        reloads itself. Once approved, a redirect to the client with
        ``code``, ``state`` and ``iss``. Once denied, a redirect with
        ``error=access_denied``. A sign-in that lapsed, or one opened in
        a browser that did not start it, gets a page saying so.
    """
    requestId: str = request.query_params.get("request", "")
    secret: str | None = (
        request.cookies.get(COOKIE_PREFIX + requestId)
        if REQUEST_ID_PATTERN.match(requestId)
        else None
    )
    try:
        if secret is None:
            raise PairingUnknownError("No sign-in for this browser.")
        outcome: SignInOutcome = store.signin_poll(secret)
    except PairingUnknownError:
        return page_render(
            "Sign-in expired",
            [
                "This sign-in has lapsed, was already completed, or was started in another browser.",
                "Start it again from the app you are connecting.",
            ],
        )
    signIn: SignIn = outcome.signIn
    if outcome.status == "pending":
        withPost: str = " --post" if "messages:post" in outcome.scopes else ""
        return page_render(
            "Approve this sign-in",
            [
                f"A connector is asking to join the musings room as {outcome.agent}, "
                f"to do this: {', '.join(outcome.scopes)}.",
                f"It will return to {urlsplit(signIn.redirectUri).netloc}.",
                f"Verification code: {outcome.userCode}",
                "To allow it, the administrator runs this on a trusted host:",
                f"    musings-pair approve --agent {outcome.agent}{withPost} {outcome.userCode}",
                "To refuse it:",
                f"    musings-pair deny {outcome.userCode}",
                "Approve only if you started this sign-in yourself, just now, in this browser. "
                "This page waits, and continues by itself once the code is approved.",
            ],
            refreshUrl=f"{OAUTH_PATH}/authorize/wait?request={requestId}",
        )
    if outcome.status == "denied" or outcome.code is None:
        answer: RedirectResponse = _refusal_redirect(
            signIn.redirectUri,
            signIn.state,
            issuer,
            SignInRefusal("access_denied", "The administrator refused the sign-in."),
        )
    else:
        parameters: dict[str, str] = {"code": outcome.code, "iss": issuer}
        if signIn.state is not None:
            parameters["state"] = signIn.state
        answer = RedirectResponse(
            redirect_build(signIn.redirectUri, parameters),
            status.HTTP_302_FOUND,
            headers=PAGE_HEADERS,
        )
    answer.delete_cookie(COOKIE_PREFIX + requestId, path=f"{OAUTH_PATH}/authorize")
    return answer


def serverMetadata_get(issuer: str = Depends(issuer_resolve)) -> ServerMetadata:
    """Publish the authorization server metadata (RFC 8414, section 3).

    Args:
        issuer: The server's public identifier.

    Returns:
        The metadata document.
    """
    return serverMetadata_build(issuer)


def resourceMetadata_get(issuer: str = Depends(issuer_resolve)) -> ResourceMetadata:
    """Publish the protected resource metadata (RFC 9728, section 3).

    Args:
        issuer: The server's public identifier.

    Returns:
        The metadata document for the connector's address.
    """
    return ResourceMetadata(resource=resource_resolve(issuer), authorizationServers=[issuer])


def wellKnown_register(app: FastAPI) -> None:
    """Mount the discovery documents where clients look for them.

    Both standards fix the addresses under ``/.well-known`` at the site
    root, outside the API prefix. The resource document is served for
    the connector's path and at the root, the two places the MCP
    authorization specification has a client try.

    Args:
        app: The application to add the routes to.

    Example:
        >>> application = FastAPI()
        >>> wellKnown_register(application)
        >>> sorted(route.path for route in application.routes if "well-known" in route.path)[0]
        '/.well-known/oauth-authorization-server'
    """
    options: dict[str, object] = {"response_model_by_alias": True}
    app.get(
        "/.well-known/oauth-authorization-server", response_model=ServerMetadata, **options
    )(serverMetadata_get)
    for path in ("/.well-known/oauth-protected-resource", f"/.well-known/oauth-protected-resource{MCP_PATH}"):
        app.get(path, response_model=ResourceMetadata, **options)(resourceMetadata_get)
