"""Bearer-token authentication for protected routes.

A single shared token is the v1 authentication scheme: the server
compares the ``Authorization: Bearer <token>`` header against the
``MUSINGS_TOKEN`` environment variable using a constant-time compare.
The message routes alone also accept an access token from a device
pairing grant (see ``app.services.pairing_store``), when pairing is
switched on. Every other protected route takes the service token only.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import API_PREFIX, settings_get
from app.models.pairing import Scope
from app.services.pairing_store import (
    Grant,
    PairingStore,
    ScopeMissingError,
    TokenInvalidError,
    pairing_store_get,
)

bearer_scheme = HTTPBearer(auto_error=False)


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


def message_verify(scope: Scope) -> Callable[..., Grant | None]:
    """Build the dependency that guards one message route.

    The message routes are the only ones a paired agent may use. Each
    accepts the service token, as before, or an access token from a
    pairing grant that carries the scope the route needs.

    Args:
        scope: The scope a paired agent must hold for the route.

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
                403 for a paired token without the scope, or for a
                confined grant that asks to make a room; 404 for a
                confined grant outside its home.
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
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
        except TokenInvalidError as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error
        if grant.home is not None:
            # The path as the router matched it, so that no spelling of it is read two ways.
            home_check(grant.home, request.method, str(request.scope["path"]))
        return grant

    return grant_resolve


def home_check(home: str, method: str, path: str) -> None:
    """Hold a confined grant to its home, whatever route it has reached.

    Every route a grant may use passes through ``message_verify``, so
    this one check covers them all, and a route added later is closed to
    a confined grant until it is named here. What is allowed: the list
    of rooms and the feed, which their routes cut down to the one room;
    anything under the grant's own room; the file routes, which take its
    paths as lying under its own folder; and asking for a link to one of
    those files.

    Args:
        home: The user the grant is confined to.
        method: The request's method.
        path: The request's path, with the API's prefix.

    Raises:
        HTTPException: 403 when it asks to make a room; 404 for anything
            else outside its home, as if it were not there.

    Example:
        >>> home_check("reza", "GET", "/api/v1/rooms/reza/messages")
        >>> home_check("reza", "GET", "/api/v1/rooms/main/messages")
        Traceback (most recent call last):
        ...
        fastapi.exceptions.HTTPException: 404: Not found.
    """
    parts: list[str] = (
        path.removeprefix(API_PREFIX).strip("/").split("/") if path.startswith(API_PREFIX) else []
    )
    isRooms: bool = parts[:1] == ["rooms"]
    if isRooms and len(parts) == 1 and method == "GET":
        return
    if isRooms and parts[1:] == ["feed"]:
        return
    if isRooms and len(parts) >= 3 and parts[1] == home:
        return
    if parts[:1] in (["files"], ["save"]):
        return
    if parts == ["links"] and method == "POST":
        return
    if isRooms and len(parts) == 1:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This grant may not make rooms.")
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
