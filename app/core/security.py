"""Bearer-token authentication for protected routes.

A single shared token is the v1 authentication scheme: the server
compares the ``Authorization: Bearer <token>`` header against the
``MUSINGS_TOKEN`` environment variable using a constant-time compare.
The message routes alone also accept an access token from a device
pairing grant (see ``app.services.pairing_store``), when pairing is
switched on. Every other protected route takes the service token only.

A grant may be confined to one organisation, which the grant calls its
``home``. Such a grant is held there twice over: ``home_check`` refuses
every path that is not a room route, its own organisation's routes or a
file route, and the routes themselves find its rooms and files in its
own organisation and nowhere else. The grant whose agent is named as
the organisation is that organisation's owner, and may make rooms in it
whether or not it carries the scope for managing rooms. Everything else
that scope allows, an owner needs the scope for like anyone.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import API_PREFIX, settings_get
from app.models.pairing import ADMIN_SCOPE, Scope
from app.services.pairing_store import (
    Grant,
    PairingStore,
    ScopeMissingError,
    TokenInvalidError,
    pairing_store_get,
)

bearer_scheme = HTTPBearer(auto_error=False)

# What an owner must be able to do before owning counts for anything: say something.
OWNER_NEEDS_SCOPE: Scope = "messages:post"


def grant_checkIsOwner(grant: Grant | None) -> bool:
    """Say whether a caller owns the organisation it is confined to.

    Args:
        grant: None for the service token; the grant of a paired agent.

    Returns:
        True for a grant confined to the organisation named as its
        agent is, which is a user's own grant. False for the service
        token, which is confined to nothing and may do everything.

    Example:
        >>> owner = Grant("g1", "reza", ["messages:post"], "a", 1.0, "r", 2.0, home="reza")
        >>> grant_checkIsOwner(owner), grant_checkIsOwner(None)
        (True, False)
    """
    return grant is not None and grant.home is not None and grant.home == grant.agent


def token_verify(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> str:
    """Verify the request bearer token against the configured token.

    Args:
        credentials: Parsed ``Authorization`` header, if present.

    Returns:
        The verified token string.

    Raises:
        HTTPException: 401 when the header is missing, is not a bearer
            token, or does not match the configured token.
    """
    settings = settings_get()
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token.",
        )
    if not secrets.compare_digest(
        credentials.credentials.encode("utf-8"),
        settings.musingsToken.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid bearer token.",
        )
    return credentials.credentials


def message_verify(scope: Scope, owner: bool = False) -> Callable[..., Grant | None]:
    """Build the dependency that guards one message route.

    The message routes are the only ones a paired agent may use. Each
    accepts the service token, as before, or an access token from a
    pairing grant that carries the scope the route needs.

    Args:
        scope: The scope a paired agent must hold for the route.
        owner: Whether the owner of an organisation is let through
            without the scope, so long as it may post. The route that
            makes a room asks for this, and no other.

    Returns:
        A FastAPI dependency. It yields None for the service token, whose
        holder keeps the old behaviour of naming its own author, and the
        grant for a paired agent, whose author the server stamps.

    Example:
        >>> callable(message_verify("messages:read"))
        True
    """

    def grant_resolve(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        store: PairingStore = Depends(pairing_store_get),
    ) -> Grant | None:
        """Check the bearer token against the service token, then the grants.

        Args:
            request: The request, whose path a confined grant is held to.
            credentials: The parsed ``Authorization`` header.
            store: Pairing store.

        Returns:
            None for the service token; the grant for a paired agent.

        Raises:
            HTTPException: 401 for a missing, unknown or expired token;
                403 for a paired token without the scope, unless the
                route lets an owner through and the grant owns its
                organisation; 404 for a confined grant outside its home.
        """
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token.")
        settings = settings_get()
        if secrets.compare_digest(
            credentials.credentials.encode("utf-8"), settings.musingsToken.encode("utf-8")
        ):
            return None
        if not settings.pairingEnabled:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid bearer token.")
        try:
            grant: Grant = store.grant_verify(credentials.credentials, scope)
        except ScopeMissingError as error:
            # An owner makes rooms in its own organisation, where the check below holds it.
            asking: Grant = store.grant_inspect(credentials.credentials)
            isAdmitted: bool = (
                owner and grant_checkIsOwner(asking) and OWNER_NEEDS_SCOPE in asking.scopes
            )
            if not isAdmitted:
                raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
            grant = asking
        except TokenInvalidError as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error
        if grant.home is not None:
            # The path as the router matched it, so that no spelling of it is read two ways.
            home_check(grant.home, request.method, str(request.scope["path"]))
        return grant

    return grant_resolve


def grant_checkIsAdmin(grant: Grant | None) -> bool:
    """Say whether a caller administers the server.

    Args:
        grant: None for the service token; the grant of a paired agent.

    Returns:
        True for the service token, and for a grant that sees the whole
        server and has been given the administrator's scope.

    Example:
        >>> grant_checkIsAdmin(None)
        True
        >>> grant_checkIsAdmin(Grant("g1", "dot", ["messages:read"], "a", 1.0, "r", 2.0))
        False
    """
    return grant is None or (grant.home is None and ADMIN_SCOPE in grant.scopes)


def admin_verify(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    store: PairingStore = Depends(pairing_store_get),
) -> Grant | None:
    """Guard a route that is the administrator's (FastAPI dependency).

    Args:
        credentials: The parsed ``Authorization`` header.
        store: Pairing store.

    Returns:
        None for the service token; the grant of a paired administrator.

    Raises:
        HTTPException: 401 for a missing, unknown or expired token; 403
            for a grant that does not administer the server.

    Example:
        >>> try:
        ...     admin_verify(None, PairingStore())
        ... except HTTPException as error:
        ...     print(error.status_code)
        401
    """
    grant: Grant | None = caller_resolve(credentials, store)
    if not grant_checkIsAdmin(grant):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an administrator may do that.")
    return grant


def caller_resolve(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    store: PairingStore = Depends(pairing_store_get),
) -> Grant | None:
    """Say who is asking, whatever the route needs of them (FastAPI dependency).

    The routes that find a room ask this, so that a confined grant's
    rooms are looked for in its own organisation. It checks the token
    and no scope: the route's own ``message_verify`` does that.

    Args:
        credentials: The parsed ``Authorization`` header.
        store: Pairing store.

    Returns:
        None for the service token; the grant for a paired agent.

    Raises:
        HTTPException: 401 for a missing, unknown or expired token.

    Example:
        >>> try:
        ...     caller_resolve(None, PairingStore())
        ... except HTTPException as error:
        ...     print(error.status_code)
        401
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token.")
    settings = settings_get()
    if secrets.compare_digest(
        credentials.credentials.encode("utf-8"), settings.musingsToken.encode("utf-8")
    ):
        return None
    if not settings.pairingEnabled:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid bearer token.")
    try:
        return store.grant_inspect(credentials.credentials)
    except TokenInvalidError as error:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error


def home_check(home: str, method: str, path: str) -> None:
    """Hold a confined grant to its home, whatever route it has reached.

    Every route a grant may use passes through ``message_verify``, so
    this one check covers them all, and a route added later is closed to
    a confined grant until it is named here. What is allowed: the list
    of rooms and the feed, which their routes cut down to its
    organisation; making a room, which its route allows an owner; any
    route of one room, whose room is looked for in its organisation
    alone; the list of organisations, cut down likewise; anything under
    its own organisation; the file routes, which take its paths as lying
    under its own folder; and asking for a link to one of those files.

    The room routes are let through on their shape, not on the room's
    name, since an organisation may now have several rooms. What keeps
    them to the organisation is that each finds its room through
    ``room_resolve``, which a test holds every one of them to.

    Args:
        home: The organisation the grant is confined to.
        method: The request's method.
        path: The request's path, with the API's prefix.

    Raises:
        HTTPException: 404 for anything outside its home, as if it were
            not there.

    Example:
        >>> home_check("reza", "GET", "/api/v1/rooms/studio/messages")
        >>> home_check("reza", "GET", "/api/v1/orgs/reza/rooms")
        >>> home_check("reza", "GET", "/api/v1/orgs/musings/rooms")
        Traceback (most recent call last):
        ...
        fastapi.exceptions.HTTPException: 404: Not found.
    """
    parts: list[str] = (
        path.removeprefix(API_PREFIX).strip("/").split("/") if path.startswith(API_PREFIX) else []
    )
    isRooms: bool = parts[:1] == ["rooms"]
    isOrgs: bool = parts[:1] == ["orgs"]
    if isRooms and len(parts) == 1 and method in ("GET", "POST"):
        return
    if isRooms and parts[1:] == ["feed"]:
        return
    if isRooms and len(parts) >= 3:
        return
    if isOrgs and len(parts) == 1 and method == "GET":
        return
    if isOrgs and len(parts) >= 2 and parts[1] == home:
        return
    if parts[:1] in (["files"], ["save"]):
        return
    if parts == ["links"] and method == "POST":
        return
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
