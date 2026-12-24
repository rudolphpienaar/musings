"""Message-only grants for agents that must not hold the service token.

The service token is a shell credential. An agent that only needs to
read and post messages should never be handed it. Pairing gives such an
agent a grant of its own: it starts a request and shows a person a short
verification code, the administrator approves that code with the service
token on a trusted host, and the agent's own process then collects a
one-hour access token that works on ``GET`` and ``POST /messages`` and
nowhere else. No token passes through a chat.

With the access token comes a renewal token, good for one use, that buys
the next pair without a new approval, so an agent woken while nobody is
at the keyboard can still read. A renewal token presented a second time
means it was copied, and the whole grant is revoked.

Grants are kept on disk, as digests only, so they survive a restart.
Requests still waiting for approval live in memory and do not.

This is the state behind the OAuth device grant (Denniss et al., 2019,
RFC 8628) that the routes speak, with refresh token rotation as the
OAuth security practice recommends it (Lodderstedt et al., 2025,
RFC 9700, section 4.14). The store knows nothing of the wire format, so
a second way of approving a grant can be added in front of it.

Key components:
    - PairingStore: pending requests and grants, with every operation.
    - Grant: one approved agent, as stored.
    - TokenSet: raw tokens, handed out once and never stored.
    - PairingError and its subclasses: what can be refused.
    - pairing_store_get: FastAPI dependency returning the shared store.

Typical usage:
    store = PairingStore(path=Path("data/pairing-grants.json"))
    started = store.pairing_start("dot", frozenset({"messages:read"}), "203.0.113.9")
    store.pairing_approve(started.userCode, "dot", frozenset({"messages:read"}))
    tokens = store.pairing_redeem(started.deviceCode)
    grant = store.grant_verify(tokens.accessToken, "messages:read")

Dependencies:
    Standard library and the pairing models. Every method takes the
    store's lock; the routes run in worker threads, so it is a thread
    lock. One server process only: two would not see each other's
    pending requests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from app.core.config import settings_get
from app.models.pairing import Scope

LOGGER = logging.getLogger(__name__)

PAIR_SECONDS: int = 300
ACCESS_SECONDS: int = 3600
REFRESH_SECONDS: int = 30 * 24 * 3600
INTERVAL_SECONDS: int = 3
MAX_PENDING: int = 64
MAX_PENDING_PER_ADDRESS: int = 3
MAX_GRANTS: int = 256
MAX_STARTS_PER_MINUTE: int = 20
MAX_STARTS_PER_ADDRESS_MINUTE: int = 5
RATE_WINDOW_SECONDS: float = 60.0
GRANTS_FILE_NAME: str = "pairing-grants.json"
ACCESS_PREFIX: str = "msg_"
REFRESH_PREFIX: str = "rfr_"


class PairingError(Exception):
    """A pairing step was refused.

    Example:
        >>> isinstance(PairingUnknownError("gone"), PairingError)
        True
    """


class PairingBusyError(PairingError):
    """Too many requests, or a poll that came too soon."""


class PairingUnknownError(PairingError):
    """No such pending request or grant; it may have expired or been used."""


class PairingMismatchError(PairingError):
    """The approval names another agent or more scopes than were asked for."""


class PairingApprovedError(PairingError):
    """The request was approved already."""


class TokenInvalidError(PairingError):
    """The token is unknown, expired or revoked."""


class ScopeMissingError(PairingError):
    """The token is good but does not carry the scope the route needs."""


@dataclass
class PendingPair:
    """A request waiting for approval, held in memory only.

    Attributes:
        userCode: Verification code shown to a person.
        agent: Author name asked for.
        scopes: Scopes asked for.
        address: Network address the request came from.
        expires: Epoch seconds after which the request lapses.
        approvedScopes: Scopes granted, once approved.
        lastPoll: Epoch seconds of the device's last poll.
    """

    userCode: str
    agent: str
    scopes: frozenset[Scope]
    address: str
    expires: float
    approvedScopes: frozenset[Scope] | None = None
    lastPoll: float | None = None


@dataclass
class Grant:
    """One approved agent, as stored. Holds digests, never tokens.

    Attributes:
        grantId: Public handle, used to revoke the grant.
        agent: Author name stamped on the agent's posts.
        scopes: What the agent may do, sorted.
        accessDigest: Digest of the current access token.
        accessExpires: Epoch seconds the access token stops working.
        refreshDigest: Digest of the current renewal token.
        refreshExpires: Epoch seconds the renewal token stops working.
        spentDigest: Digest of the renewal token last traded in; seeing it
            again means it was copied.

    Example:
        >>> Grant("g1", "dot", ["messages:read"], "a", 1.0, "r", 2.0).agent
        'dot'
    """

    grantId: str
    agent: str
    scopes: list[str]
    accessDigest: str
    accessExpires: float
    refreshDigest: str
    refreshExpires: float
    spentDigest: str | None = None


@dataclass(frozen=True)
class PairStart:
    """The two codes of a new request.

    Attributes:
        deviceCode: Secret for the device to poll with.
        userCode: Code for a person to approve.

    Example:
        >>> PairStart("device-secret", "0A1B2C3D4E").userCode
        '0A1B2C3D4E'
    """

    deviceCode: str = field(repr=False)
    userCode: str


@dataclass(frozen=True)
class TokenSet:
    """Raw tokens for one grant, handed out once and never stored.

    Attributes:
        accessToken: Bearer token for the message routes.
        refreshToken: One-use renewal token.
        grant: The grant they belong to.

    Example:
        >>> grant = Grant("g1", "dot", ["messages:read"], "a", 1.0, "r", 2.0)
        >>> "secret" in repr(TokenSet("secret", "secret", grant))
        False
    """

    accessToken: str = field(repr=False)
    refreshToken: str = field(repr=False)
    grant: Grant


def secret_digest(value: str) -> str:
    """Digest a secret for storage and lookup.

    The secrets are 256 random bits, so a plain hash is enough: there is
    nothing to guess that a slow hash would slow down.

    Args:
        value: A device code or token.

    Returns:
        Its SHA-256 digest in hexadecimal.

    Example:
        >>> len(secret_digest("anything"))
        64
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class PairingStore:
    """Pending pairing requests and the grants they turn into.

    Attributes:
        path: File the grants are kept in, or None to keep them in memory.
        pending: Requests awaiting approval, by device-code digest.
        grants: Grants by grant id.

    Example:
        >>> store = PairingStore()
        >>> scopes = frozenset({"messages:read"})
        >>> started = store.pairing_start("dot", scopes, "203.0.113.9")
        >>> store.pairing_approve(started.userCode, "dot", scopes)
        >>> tokens = store.pairing_redeem(started.deviceCode)
        >>> store.grant_verify(tokens.accessToken, "messages:read").agent
        'dot'
    """

    def __init__(self, path: Path | None = None) -> None:
        """Create the store and load any grants already on disk.

        Args:
            path: File to keep grants in; None keeps them in memory only.
        """
        self.path: Path | None = path
        self.pending: dict[str, PendingPair] = {}
        self.grants: dict[str, Grant] = {}
        self._starts: deque[tuple[float, str]] = deque()
        self._lock = threading.Lock()
        self._grants_load()

    def _grants_load(self) -> None:
        """Read the grants file, if there is one.

        A file that cannot be read or parsed is reported and ignored: the
        agents pair again, which is safer than guessing at its contents.
        """
        if self.path is None or not self.path.is_file():
            return
        try:
            stored: list[dict[str, object]] = json.loads(self.path.read_text(encoding="utf-8"))
            self.grants = {item["grantId"]: Grant(**item) for item in stored}  # type: ignore[arg-type]  # shape checked by the constructor
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOGGER.warning("pairing: grants file %s ignored: %s", self.path, error)
            self.grants = {}

    def _grants_save(self) -> None:
        """Write the grants file, replacing it whole, readable by its owner only."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch: Path = self.path.with_suffix(".tmp")
        descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump([asdict(grant) for grant in self.grants.values()], handle)
        os.replace(scratch, self.path)

    def _stale_prune(self, now: float) -> None:
        """Drop lapsed requests, dead grants and old rate-limit entries.

        Args:
            now: Current epoch seconds.
        """
        self.pending = {key: pair for key, pair in self.pending.items() if pair.expires > now}
        live: dict[str, Grant] = {
            key: grant for key, grant in self.grants.items() if grant.refreshExpires > now
        }
        if len(live) != len(self.grants):
            self.grants = live
            self._grants_save()
        while self._starts and self._starts[0][0] <= now - RATE_WINDOW_SECONDS:
            self._starts.popleft()

    def _tokens_mint(self, grant: Grant, now: float) -> TokenSet:
        """Give a grant a fresh access and renewal token, and save it.

        Args:
            grant: The grant to renew; its digests and expiries change.
            now: Current epoch seconds.

        Returns:
            The raw tokens, which exist nowhere else.
        """
        accessToken: str = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refreshToken: str = REFRESH_PREFIX + secrets.token_urlsafe(32)
        grant.accessDigest = secret_digest(accessToken)
        grant.accessExpires = now + ACCESS_SECONDS
        grant.refreshDigest = secret_digest(refreshToken)
        grant.refreshExpires = now + REFRESH_SECONDS
        self._grants_save()
        return TokenSet(accessToken=accessToken, refreshToken=refreshToken, grant=grant)

    def pairing_start(self, agent: str, scopes: frozenset[Scope], address: str) -> PairStart:
        """Open a request to be paired.

        Anyone can call this, so it is bounded: in all, per minute, and
        per network address, so that one caller cannot use up the room.

        Args:
            agent: Author name asked for.
            scopes: Scopes asked for.
            address: Network address of the caller.

        Returns:
            The device code and the verification code.

        Raises:
            PairingBusyError: When a limit is reached.

        Example:
            >>> started = PairingStore().pairing_start("dot", frozenset({"messages:read"}), "a")
            >>> len(started.userCode)
            10
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            fromAddress: int = sum(1 for _, origin in self._starts if origin == address)
            waiting: int = sum(1 for pair in self.pending.values() if pair.address == address)
            if (
                len(self.pending) >= MAX_PENDING
                or len(self._starts) >= MAX_STARTS_PER_MINUTE
                or fromAddress >= MAX_STARTS_PER_ADDRESS_MINUTE
                or waiting >= MAX_PENDING_PER_ADDRESS
            ):
                raise PairingBusyError("Pairing capacity reached; retry later.")
            self._starts.append((now, address))
            deviceCode: str = secrets.token_urlsafe(32)
            taken: set[str] = {pair.userCode for pair in self.pending.values()}
            userCode: str = secrets.token_hex(5).upper()
            while userCode in taken:
                userCode = secrets.token_hex(5).upper()
            self.pending[secret_digest(deviceCode)] = PendingPair(
                userCode=userCode,
                agent=agent,
                scopes=scopes,
                address=address,
                expires=now + PAIR_SECONDS,
            )
            return PairStart(deviceCode=deviceCode, userCode=userCode)

    def pairing_approve(self, userCode: str, agent: str, scopes: frozenset[Scope]) -> None:
        """Approve a pending request. The caller has proved it is the administrator.

        Args:
            userCode: Verification code the device displayed.
            agent: Agent being let in; must be the one that was asked for.
            scopes: Scopes granted; no more than were asked for.

        Raises:
            PairingUnknownError: When no pending request has that code.
            PairingApprovedError: When it was approved already.
            PairingMismatchError: When the agent or scopes do not fit.

        Example:
            >>> store = PairingStore()
            >>> started = store.pairing_start("dot", frozenset({"messages:read"}), "a")
            >>> store.pairing_approve(started.userCode, "dot", frozenset({"messages:read"}))
        """
        with self._lock:
            self._stale_prune(time.time())
            pair: PendingPair | None = next(
                (item for item in self.pending.values() if item.userCode == userCode), None
            )
            if pair is None:
                raise PairingUnknownError("Pairing expired or unknown.")
            if pair.approvedScopes is not None:
                raise PairingApprovedError("Pairing already approved.")
            if agent != pair.agent or not scopes.issubset(pair.scopes):
                raise PairingMismatchError("Agent/scopes do not match the pending request.")
            pair.approvedScopes = scopes

    def pairing_redeem(self, deviceCode: str) -> TokenSet | None:
        """Collect the tokens for an approved request, once.

        Args:
            deviceCode: The secret returned to the device when it started.

        Returns:
            The tokens, or None while the request is still unapproved.

        Raises:
            PairingUnknownError: When the request lapsed or was collected.
            PairingBusyError: When polled sooner than ``INTERVAL_SECONDS``
                after the last poll, or the grant table is full.

        Example:
            >>> store = PairingStore()
            >>> started = store.pairing_start("dot", frozenset({"messages:read"}), "a")
            >>> store.pairing_redeem(started.deviceCode) is None
            True
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            key: str = secret_digest(deviceCode)
            pair: PendingPair | None = self.pending.get(key)
            if pair is None:
                raise PairingUnknownError("Pairing expired, used, or unknown.")
            if pair.lastPoll is not None and now - pair.lastPoll < INTERVAL_SECONDS:
                raise PairingBusyError("Poll slower.")
            pair.lastPoll = now
            if pair.approvedScopes is None:
                return None
            if len(self.grants) >= MAX_GRANTS:
                raise PairingBusyError("Grant capacity reached; retry later.")
            grant = Grant(
                grantId=secrets.token_hex(16),
                agent=pair.agent,
                scopes=sorted(pair.approvedScopes),
                accessDigest="",
                accessExpires=0.0,
                refreshDigest="",
                refreshExpires=0.0,
            )
            self.grants[grant.grantId] = grant
            del self.pending[key]
            return self._tokens_mint(grant, now)

    def tokens_refresh(self, refreshToken: str) -> TokenSet:
        """Trade a renewal token for a new pair of tokens.

        The token traded in stops working. If one already traded in is
        presented again, two parties hold it, and the grant is revoked.

        Args:
            refreshToken: The renewal token from the last token answer.

        Returns:
            New access and renewal tokens for the same grant.

        Raises:
            TokenInvalidError: When the token is unknown, expired, revoked
                or was used before.

        Example:
            >>> store = PairingStore()
            >>> scopes = frozenset({"messages:read"})
            >>> started = store.pairing_start("dot", scopes, "a")
            >>> store.pairing_approve(started.userCode, "dot", scopes)
            >>> first = store.pairing_redeem(started.deviceCode)
            >>> second = store.tokens_refresh(first.refreshToken)
            >>> second.accessToken != first.accessToken
            True
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            digest: str = secret_digest(refreshToken)
            for grant in list(self.grants.values()):
                if grant.spentDigest is not None and secrets.compare_digest(
                    grant.spentDigest, digest
                ):
                    del self.grants[grant.grantId]
                    self._grants_save()
                    LOGGER.warning(
                        "pairing: renewal token reused; grant %s (%s) revoked",
                        grant.grantId,
                        grant.agent,
                    )
                    raise TokenInvalidError("Invalid or expired renewal token.")
                if secrets.compare_digest(grant.refreshDigest, digest):
                    grant.spentDigest = digest
                    return self._tokens_mint(grant, now)
            raise TokenInvalidError("Invalid or expired renewal token.")

    def grant_verify(self, token: str, scope: Scope) -> Grant:
        """Check an access token against a scope.

        Args:
            token: The bearer token presented.
            scope: The scope the route needs.

        Returns:
            The grant the token belongs to.

        Raises:
            TokenInvalidError: When the token is unknown, expired or revoked.
            ScopeMissingError: When the grant lacks the scope.

        Example:
            >>> try:
            ...     PairingStore().grant_verify("msg_nothing", "messages:read")
            ... except TokenInvalidError as error:
            ...     print(error)
            Invalid or expired bearer token.
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            digest: str = secret_digest(token)
            for grant in self.grants.values():
                if secrets.compare_digest(grant.accessDigest, digest):
                    if grant.accessExpires <= now:
                        break
                    if scope not in grant.scopes:
                        raise ScopeMissingError("Insufficient message scope.")
                    return grant
            raise TokenInvalidError("Invalid or expired bearer token.")

    def grant_revoke(self, grantId: str) -> None:
        """Revoke a grant; its access and renewal tokens stop at once.

        Args:
            grantId: The grant's public handle.

        Raises:
            PairingUnknownError: When there is no such grant.

        Example:
            >>> try:
            ...     PairingStore().grant_revoke("missing")
            ... except PairingUnknownError as error:
            ...     print(error)
            Grant not found.
        """
        with self._lock:
            self._stale_prune(time.time())
            if grantId not in self.grants:
                raise PairingUnknownError("Grant not found.")
            del self.grants[grantId]
            self._grants_save()

    def grants_list(self) -> list[Grant]:
        """List the live grants, for the administrator.

        Returns:
            The grants, oldest first. They hold digests, not tokens.

        Example:
            >>> PairingStore().grants_list()
            []
        """
        with self._lock:
            self._stale_prune(time.time())
            return list(self.grants.values())


@lru_cache
def pairing_store_get() -> PairingStore:
    """Return the process-wide pairing store (FastAPI dependency).

    Returns:
        The shared store, keeping its grants under the service base
        directory.
    """
    return PairingStore(path=settings_get().musingsBaseDir / GRANTS_FILE_NAME)
