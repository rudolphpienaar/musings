"""Registered OAuth clients: who may start a sign-in, and where it may end.

A connector, such as an assistant's custom MCP app, signs in with the
OAuth authorization code grant. Before it can, the administrator
registers it here. A registration says three things: the agent name the
connector will post under, the exact addresses its sign-in may return
to, and, for a client that can keep one, a secret it proves itself with
at the token endpoint.

Registration is by hand on purpose. The MCP authorization
specification (revision 2025-11-25) puts pre-registered credentials
first in the order a client tries, and makes dynamic registration
optional. An open registration endpoint would let anyone name a
redirect address, and the redirect address is where the authorization
code is sent.

The device grant does not use this registry. A device names its agent
in ``client_id`` and is approved by its code alone.

Key components:
    - OAuthClient: one registration, as stored. Holds a digest, never a secret.
    - ClientCredentials: a new registration with its secret, shown once.
    - ClientRegistry: register, look up, authenticate, list and remove.
    - client_registry_get: FastAPI dependency returning the shared registry.

Typical usage:
    registry = ClientRegistry(path=Path("data/oauth-clients.json"))
    made = registry.client_register("gemini", ["https://example.org/callback"], isPublic=False)
    client = registry.client_authenticate(made.client.clientId, made.secret)

Dependencies:
    Standard library only. Clients are kept as JSON in a file readable by
    its owner only. Every method takes the registry's lock.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from app.core.config import settings_get
from app.services.pairing_store import secret_digest

LOGGER = logging.getLogger(__name__)

CLIENTS_FILE_NAME: str = "oauth-clients.json"
CLIENT_ID_PREFIX: str = "mcp_"
CLIENT_SECRET_PREFIX: str = "mcs_"
MAX_CLIENTS: int = 64


class ClientError(Exception):
    """A client operation that cannot be carried out."""


class ClientUnknownError(ClientError):
    """No client is registered under that id."""


class ClientRefusedError(ClientError):
    """The client did not prove itself: a wrong or missing secret."""


class ClientLimitError(ClientError):
    """The registry is full."""


@dataclass
class OAuthClient:
    """One registered client, as stored.

    Attributes:
        clientId: Public identifier the client presents.
        agent: Author name a grant to this client posts under.
        redirectUris: The exact addresses a sign-in may return to.
        secretDigest: Digest of the client secret, or None for a public
            client, which has no secret and relies on PKCE alone.
        createdAt: Epoch seconds of registration.

    Example:
        >>> OAuthClient("mcp_1", "gemini", ["https://example.org/cb"], None, 0.0).isPublic
        True
    """

    clientId: str
    agent: str
    redirectUris: list[str]
    secretDigest: str | None
    createdAt: float

    @property
    def isPublic(self) -> bool:
        """Whether the client has no secret."""
        return self.secretDigest is None


@dataclass(frozen=True)
class ClientCredentials:
    """A new registration and its secret, which exists nowhere else.

    Attributes:
        client: The stored registration.
        secret: The client secret, or None for a public client.

    Example:
        >>> client = OAuthClient("mcp_1", "gemini", ["https://example.org/cb"], "d", 0.0)
        >>> "hunter2" in repr(ClientCredentials(client, "hunter2"))
        False
    """

    client: OAuthClient
    secret: str | None = field(repr=False)


class ClientRegistry:
    """The registered OAuth clients.

    Attributes:
        path: File the clients are kept in, or None to keep them in memory.
        clients: Clients by client id.

    Example:
        >>> registry = ClientRegistry()
        >>> made = registry.client_register("gemini", ["https://example.org/cb"], isPublic=False)
        >>> registry.client_authenticate(made.client.clientId, made.secret).agent
        'gemini'
    """

    def __init__(self, path: Path | None = None) -> None:
        """Create the registry and load any clients already on disk.

        Args:
            path: File to keep clients in; None keeps them in memory only.
        """
        self.path: Path | None = path
        self.clients: dict[str, OAuthClient] = {}
        self._lock = threading.Lock()
        self._clients_load()

    def _clients_load(self) -> None:
        """Read the clients file, if there is one.

        A file that cannot be read or parsed is reported and ignored: no
        client can then sign in until it is registered again, which is
        safer than guessing at a redirect address.
        """
        if self.path is None or not self.path.is_file():
            return
        try:
            stored: list[dict[str, object]] = json.loads(self.path.read_text(encoding="utf-8"))
            self.clients = {item["clientId"]: OAuthClient(**item) for item in stored}  # type: ignore[arg-type]  # shape checked by the constructor
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOGGER.warning("oauth: clients file %s ignored: %s", self.path, error)
            self.clients = {}

    def _clients_save(self) -> None:
        """Write the clients file, replacing it whole, readable by its owner only."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch: Path = self.path.with_suffix(".tmp")
        descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump([asdict(client) for client in self.clients.values()], handle)
        os.replace(scratch, self.path)

    def client_register(
        self, agent: str, redirectUris: list[str], isPublic: bool
    ) -> ClientCredentials:
        """Register a client. The caller has proved it is the administrator.

        Args:
            agent: Author name a grant to this client will post under.
            redirectUris: The exact addresses a sign-in may return to.
            isPublic: True for a client that cannot keep a secret.

        Returns:
            The registration and, for a confidential client, its secret.

        Raises:
            ClientLimitError: When the registry is full.

        Example:
            >>> made = ClientRegistry().client_register("gemini", ["https://e.org/cb"], True)
            >>> made.secret is None and made.client.clientId.startswith("mcp_")
            True
        """
        with self._lock:
            if len(self.clients) >= MAX_CLIENTS:
                raise ClientLimitError("Client capacity reached; remove one first.")
            secret: str | None = (
                None if isPublic else CLIENT_SECRET_PREFIX + secrets.token_urlsafe(32)
            )
            client = OAuthClient(
                clientId=CLIENT_ID_PREFIX + secrets.token_hex(8),
                agent=agent,
                redirectUris=list(redirectUris),
                secretDigest=None if secret is None else secret_digest(secret),
                createdAt=time.time(),
            )
            self.clients[client.clientId] = client
            self._clients_save()
            return ClientCredentials(client=client, secret=secret)

    def client_get(self, clientId: str) -> OAuthClient:
        """Look a client up by its id.

        Args:
            clientId: The identifier the client presented.

        Returns:
            The registration.

        Raises:
            ClientUnknownError: When no such client is registered.

        Example:
            >>> try:
            ...     ClientRegistry().client_get("mcp_missing")
            ... except ClientUnknownError as error:
            ...     print(error)
            Unknown client.
        """
        with self._lock:
            client: OAuthClient | None = self.clients.get(clientId)
            if client is None:
                raise ClientUnknownError("Unknown client.")
            return client

    def client_authenticate(self, clientId: str, secret: str | None) -> OAuthClient:
        """Check that a caller at the token endpoint is the client it names.

        A confidential client must present its secret. A public client
        must present none: a secret offered for a client that has none is
        a sign of confusion, and is refused.

        Args:
            clientId: The identifier the client presented.
            secret: The secret it presented, or None.

        Returns:
            The registration.

        Raises:
            ClientUnknownError: When no such client is registered.
            ClientRefusedError: When the secret is wrong, missing, or
                offered for a public client.

        Example:
            >>> registry = ClientRegistry()
            >>> made = registry.client_register("gemini", ["https://e.org/cb"], False)
            >>> try:
            ...     registry.client_authenticate(made.client.clientId, "wrong")
            ... except ClientRefusedError as error:
            ...     print(error)
            Client authentication failed.
        """
        client: OAuthClient = self.client_get(clientId)
        if client.secretDigest is None:
            if secret is not None:
                raise ClientRefusedError("Client authentication failed.")
            return client
        if secret is None or not secrets.compare_digest(
            client.secretDigest, secret_digest(secret)
        ):
            raise ClientRefusedError("Client authentication failed.")
        return client

    def clients_list(self) -> list[OAuthClient]:
        """List the registered clients, for the administrator.

        Returns:
            The clients, oldest first. They hold digests, not secrets.

        Example:
            >>> ClientRegistry().clients_list()
            []
        """
        with self._lock:
            return list(self.clients.values())

    def client_remove(self, clientId: str) -> None:
        """Remove a registration. No new sign-in can then start for it.

        Grants already given to the client are a separate matter: the
        caller revokes those in the pairing store.

        Args:
            clientId: The client to remove.

        Raises:
            ClientUnknownError: When no such client is registered.

        Example:
            >>> registry = ClientRegistry()
            >>> made = registry.client_register("gemini", ["https://e.org/cb"], True)
            >>> registry.client_remove(made.client.clientId)
            >>> registry.clients_list()
            []
        """
        with self._lock:
            if clientId not in self.clients:
                raise ClientUnknownError("Unknown client.")
            del self.clients[clientId]
            self._clients_save()


@lru_cache
def client_registry_get() -> ClientRegistry:
    """Return the shared client registry.

    Returns:
        The process-wide registry, kept under ``MUSINGS_BASE_DIR``.
    """
    return ClientRegistry(path=settings_get().musingsBaseDir / CLIENTS_FILE_NAME)
