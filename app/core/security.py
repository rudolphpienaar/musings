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

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings_get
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
        credentials.credentials.encode("utf-8"), settings.musingsToken.encode("utf-8"),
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
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        store: PairingStore = Depends(pairing_store_get),
    ) -> Grant | None:
        """Check the bearer token against the service token, then the grants.

        Args:
            credentials: The parsed ``Authorization`` header.
            store: Pairing store.

        Returns:
            None for the service token; the grant for a paired agent.

        Raises:
            HTTPException: 401 for a missing, unknown or expired token;
                403 for a paired token without the scope.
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
            return store.grant_verify(credentials.credentials, scope)
        except ScopeMissingError as error:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
        except TokenInvalidError as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error

    return grant_resolve
