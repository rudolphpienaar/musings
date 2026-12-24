"""Bearer-token authentication for protected routes.

A single shared token is the v1 authentication scheme: the server
compares the ``Authorization: Bearer <token>`` header against the
``MUSINGS_TOKEN`` environment variable using a constant-time compare.
The separate message_verify dependency also accepts opt-in message-only grants.
All other protected routes continue using the legacy token.
"""

from __future__ import annotations

import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings_get
from app.services.pairing_store import MessageGrant, PairingStore, Scope, pairing_store_get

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


def message_verify(scope: Scope):
    """Return a dependency checking one explicit message scope.

    None signals the legacy client, preserving its existing author behavior.
    Paired principals may only be used by GET/POST /messages.
    """
    def verify(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        store: PairingStore = Depends(pairing_store_get),
    ) -> MessageGrant | None:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(401, "Missing bearer token.")
        settings = settings_get()
        if secrets.compare_digest(
            credentials.credentials.encode("utf-8"), settings.musingsToken.encode("utf-8"),
        ):
            return None
        if not settings.pairingEnabled:
            raise HTTPException(401, "Invalid bearer token.")
        return store.verify(credentials.credentials, scope)

    return verify
