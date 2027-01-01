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

A connector cannot show a person a code and poll, so it signs in with
the authorization code grant instead (Hardt, 2012, RFC 6749, section
4.1) with PKCE (Sakimura et al., 2015, RFC 7636). The store treats that
as the same pending request with one difference: approval yields a
one-use authorization code, bound to the client, its redirect address,
its PKCE challenge and the resource, and the code is exchanged for the
tokens. Such a grant names its client and its resource (Campbell et
al., 2020, RFC 8707), renews only for that client, and is refused
anywhere but at that resource.

Key components:
    - PairingStore: pending requests and grants, with every operation.
    - Grant: one approved agent, as stored.
    - SignIn, SignInOutcome: a connector's browser sign-in and where it stands.
    - AuthorizationCode: a code waiting to be exchanged, with what it is bound to.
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

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from typing import Literal
from functools import lru_cache
from pathlib import Path

from app.core.config import settings_get
from app.models.pairing import ADMIN_SCOPE, AGENT_FILE_SCOPES, AGENT_SCOPES, Scope

LOGGER = logging.getLogger(__name__)

PAIR_SECONDS: int = 300
ACCESS_SECONDS: int = 3600
REFRESH_SECONDS: int = 30 * 24 * 3600
INTERVAL_SECONDS: int = 3
RECOLLECT_SECONDS: float = 60.0
MAX_PENDING: int = 64
MAX_PENDING_PER_ADDRESS: int = 3
MAX_GRANTS: int = 256
MAX_STARTS_PER_MINUTE: int = 20
MAX_STARTS_PER_ADDRESS_MINUTE: int = 5
RATE_WINDOW_SECONDS: float = 60.0
GRANTS_FILE_NAME: str = "pairing-grants.json"
ACCESS_PREFIX: str = "msg_"
REFRESH_PREFIX: str = "rfr_"
CODE_PREFIX: str = "mac_"
CODE_SECONDS: int = 60
CODE_MEMORY_SECONDS: int = 600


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


class PairingDeniedError(PairingError):
    """The administrator refused the request."""


class CodeInvalidError(PairingError):
    """The authorization code is unknown, expired, used, or does not fit the request."""


class TokenInvalidError(PairingError):
    """The token is unknown, expired or revoked."""


class ScopeMissingError(PairingError):
    """The token is good but does not carry the scope the route needs."""


@dataclass(frozen=True)
class SignIn:
    """What a connector's browser sign-in asked for, kept until it is settled.

    Attributes:
        clientId: The registered client that started the sign-in.
        redirectUri: Where the browser is sent back, exactly as registered.
        state: The client's own correlation value, returned unchanged.
        codeChallenge: The PKCE S256 challenge (Sakimura et al., 2015, RFC 7636).
        resource: The resource the tokens are for (Campbell et al., 2020, RFC 8707).

    Example:
        >>> SignIn("mcp_1", "https://e.org/cb", "xyz", "challenge", "https://m.org/mcp").state
        'xyz'
    """

    clientId: str
    redirectUri: str
    state: str | None
    codeChallenge: str
    resource: str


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
        signIn: For a connector's browser sign-in, what it asked for;
            None for a device pairing.
        isDenied: Whether the administrator refused the request.
        isHome: Whether the approval confines the grant to the agent's
            own room and folder.
        wantsHome: Whether the device itself asked to be so confined, in
            which case it cannot be approved any other way.
        isAdmin: Whether the administrator approved it to administer the
            server: its grant then carries that scope as well.
        org: For an agent admitted by an organisation's owner, the
            organisation its grant is confined to; None otherwise.
        rooms: For such an agent, the rooms it is held to, or None for
            every room of the organisation.
        admittedBy: For such an agent, who admitted it.
    """

    userCode: str
    agent: str
    scopes: frozenset[Scope]
    address: str
    expires: float
    approvedScopes: frozenset[Scope] | None = None
    lastPoll: float | None = None
    signIn: SignIn | None = None
    isDenied: bool = False
    isHome: bool = False
    wantsHome: bool = False
    isAdmin: bool = False
    org: str | None = None
    rooms: list[str] | None = None
    admittedBy: str | None = None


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
        clientId: The registered client the grant was given to, or None
            for a device pairing.
        resource: The resource the tokens are for, or None for a device
            pairing, whose tokens are for the message routes themselves.
        home: The organisation this grant is confined to, or None for a
            grant that sees the whole server. A confined grant reads and
            posts in the rooms of that organisation only, and its files
            are that organisation's. A user's own grant is confined to
            the organisation named as the user is.
        rooms: The rooms of its organisation the grant is held to, or
            None for all of them. Only an agent admitted by an owner is
            ever so held.
        admittedBy: Who admitted the agent, for one an owner admitted;
            None for a grant the administrator approved.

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
    clientId: str | None = None
    resource: str | None = None
    home: str | None = None
    rooms: list[str] | None = None
    admittedBy: str | None = None


# What is kept of a grant beside the grants file, so that a server from before 0.42.0 can
# still read that file: it would refuse a field it does not know, and with it every grant.
MORE_FIELDS: tuple[str, ...] = ("rooms", "admittedBy")
MORE_SUFFIX: str = "-more.json"


@dataclass
class AuthorizationCode:
    """An authorization code waiting to be exchanged, held in memory only.

    Attributes:
        signIn: The sign-in it was issued for.
        agent: Author name approved.
        scopes: Scopes approved, sorted.
        expires: Epoch seconds after which it cannot be exchanged.
        forgetAt: Epoch seconds until which it is remembered, so that a
            second use can be recognised.
        grantId: The grant it was exchanged for, once it has been.
    """

    signIn: SignIn
    agent: str
    scopes: list[str]
    expires: float
    forgetAt: float
    grantId: str | None = None


@dataclass(frozen=True)
class SignInOutcome:
    """Where a connector's browser sign-in stands.

    Attributes:
        status: ``pending``, ``approved`` or ``denied``.
        userCode: The code the page shows for the administrator.
        agent: Author name asked for.
        scopes: Scopes asked for, sorted.
        signIn: What the connector asked for.
        code: With ``approved``, the authorization code, issued once.

    Example:
        >>> signIn = SignIn("mcp_1", "https://e.org/cb", None, "c", "https://m.org/mcp")
        >>> outcome = SignInOutcome("approved", "0A1B2C3D4E", "gemini", [], signIn, "secret")
        >>> "secret" in repr(outcome)
        False
    """

    status: Literal["pending", "approved", "denied"]
    userCode: str
    agent: str
    scopes: list[str]
    signIn: SignIn
    code: str | None = field(default=None, repr=False)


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
    """Raw tokens for one grant, never written to disk.

    A device's first tokens are held in memory for ``RECOLLECT_SECONDS``
    in case their answer was lost; see ``pairing_redeem``.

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


def challenge_derive(codeVerifier: str) -> str:
    """Derive the PKCE S256 challenge from a verifier (RFC 7636, section 4.2).

    Args:
        codeVerifier: The verifier the client kept to itself.

    Returns:
        The unpadded URL-safe base64 of the verifier's SHA-256 digest.

    Example:
        >>> challenge_derive("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'
    """
    digest: bytes = hashlib.sha256(codeVerifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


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


def _grant_record(grant: Grant) -> dict[str, object]:
    """Put a grant in the form it is written to disk in.

    A grant that is not confined is written without ``home``, as grants
    were before there were users, so that a server from before then can
    still read a file that holds none. What 0.42.0 added to a grant is
    never written here at all, for the same reason; ``_more_record``
    gives it, for the file kept beside this one.

    Args:
        grant: The grant.

    Returns:
        Its fields by name.
    """
    record: dict[str, object] = asdict(grant)
    if grant.home is None:
        del record["home"]
    for name in MORE_FIELDS:
        del record[name]
    return record


def _more_record(grant: Grant) -> dict[str, object]:
    """Give what is kept of a grant beside the grants file.

    Args:
        grant: The grant.

    Returns:
        The fields 0.42.0 added that this grant has a value for; empty
        for a grant that has none, which is then not written.
    """
    return {name: getattr(grant, name) for name in MORE_FIELDS if getattr(grant, name) is not None}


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
        self.codes: dict[str, AuthorizationCode] = {}
        self._starts: deque[tuple[float, str]] = deque()
        self._collected: dict[str, tuple[float, TokenSet]] = {}
        self._lock = threading.Lock()
        self._grants_load()

    def _grants_load(self) -> None:
        """Read the grants file, if there is one.

        A file that cannot be read or parsed is reported and ignored: the
        agents pair again, which is safer than guessing at its contents.
        """
        if self.path is None or not self.path.is_file():
            return
        known: set[str] = {each.name for each in fields(Grant)}
        try:
            stored: list[dict[str, object]] = json.loads(self.path.read_text(encoding="utf-8"))
            # A field this version does not know is passed over, so that a file a later
            # version wrote costs no one their grant.
            self.grants = {
                item["grantId"]: Grant(**{key: item[key] for key in item if key in known})  # type: ignore[arg-type]  # shape checked by the constructor
                for item in stored
            }
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOGGER.warning("pairing: grants file %s ignored: %s", self.path, error)
            self.grants = {}
            return
        more: Path = self._more_path()
        if not more.is_file():
            return
        try:
            extra: dict[str, dict[str, object]] = json.loads(more.read_text(encoding="utf-8"))
            for grantId, values in extra.items():
                if grantId in self.grants:
                    for name in MORE_FIELDS:
                        setattr(self.grants[grantId], name, values.get(name))
        except (OSError, ValueError, TypeError, AttributeError) as error:
            # Without it an admitted agent would see more than it was given, so none is kept.
            LOGGER.warning("pairing: %s ignored, confined agents dropped: %s", more, error)
            self.grants = {
                key: grant
                for key, grant in self.grants.items()
                if grant.home is None or grant.home == grant.agent
            }

    def _more_path(self) -> Path:
        """Name the file kept beside the grants file.

        Returns:
            Its path; the store must have one of its own.
        """
        assert self.path is not None
        return self.path.with_name(self.path.stem + MORE_SUFFIX)

    def _grants_save(self) -> None:
        """Write the grants file, replacing it whole, readable by its owner only."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch: Path = self.path.with_suffix(".tmp")
        descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump([_grant_record(grant) for grant in self.grants.values()], handle)
        more: dict[str, dict[str, object]] = {
            key: _more_record(grant) for key, grant in self.grants.items() if _more_record(grant)
        }
        moreScratch: Path = self._more_path().with_suffix(".tmp")
        descriptor = os.open(moreScratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(more, handle)
        # The extra file first: a grant must never be on disk without what holds it to its rooms.
        os.replace(moreScratch, self._more_path())
        os.replace(scratch, self.path)

    def _stale_prune(self, now: float) -> None:
        """Drop lapsed requests, dead grants and old rate-limit entries.

        Args:
            now: Current epoch seconds.
        """
        self.pending = {key: pair for key, pair in self.pending.items() if pair.expires > now}
        self.codes = {key: code for key, code in self.codes.items() if code.forgetAt > now}
        live: dict[str, Grant] = {
            key: grant for key, grant in self.grants.items() if grant.refreshExpires > now
        }
        if len(live) != len(self.grants):
            self.grants = live
            self._grants_save()
        self._collected = {
            key: kept for key, kept in self._collected.items() if kept[0] > now
        }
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

    def pairing_start(
        self,
        agent: str,
        scopes: frozenset[Scope],
        address: str,
        signIn: SignIn | None = None,
        wantsHome: bool = False,
    ) -> PairStart:
        """Open a request to be paired.

        Anyone can call this, so it is bounded: in all, per minute, and
        per network address, so that one caller cannot use up the room.

        Args:
            agent: Author name asked for.
            scopes: Scopes asked for.
            address: Network address of the caller.
            signIn: For a connector's browser sign-in, what it asked for.
                The secret returned is then the browser's, to poll
                ``signin_poll`` with, and ``pairing_redeem`` refuses it.
            wantsHome: The device asks to be a user, confined to a room
                and folder of its own name.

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
                signIn=signIn,
                wantsHome=wantsHome,
            )
            return PairStart(deviceCode=deviceCode, userCode=userCode)

    def pairing_approve(
        self,
        userCode: str,
        agent: str,
        scopes: frozenset[Scope],
        isHome: bool = False,
        isAdmin: bool = False,
    ) -> None:
        """Approve a pending request. The caller has proved it is the administrator.

        Args:
            userCode: Verification code the device displayed.
            agent: Agent being let in; must be the one that was asked for.
            scopes: Scopes granted; no more than were asked for.
            isHome: Confine the grant to the agent's own room and folder.
                Only a device pairing can be so confined.
            isAdmin: Give the grant the administrator's scope as well.
                Only a device pairing that sees the whole server can
                have it.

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
            if pair is None or pair.isDenied:
                raise PairingUnknownError("Pairing expired or unknown.")
            if pair.approvedScopes is not None:
                raise PairingApprovedError("Pairing already approved.")
            if agent != pair.agent or not scopes.issubset(pair.scopes):
                raise PairingMismatchError("Agent/scopes do not match the pending request.")
            if isHome and pair.signIn is not None:
                raise PairingMismatchError("A connector's sign-in cannot be confined to a user.")
            if pair.wantsHome and not isHome:
                raise PairingMismatchError(
                    "This device asked to be a user; approve it as one (--user), or deny it."
                )
            if isAdmin and (isHome or pair.signIn is not None):
                raise PairingMismatchError(
                    "Only a device's grant that sees the whole server can administer it."
                )
            pair.approvedScopes = scopes
            pair.isHome = isHome
            pair.isAdmin = isAdmin

    def agent_admit(
        self,
        userCode: str,
        agent: str,
        org: str,
        offered: frozenset[Scope],
        rooms: list[str] | None,
        admittedBy: str,
        limit: int,
    ) -> list[str]:
        """Approve a pending request as an agent of one organisation.

        This is the approval an organisation's owner gives. The grant it
        leads to is confined to the organisation, and to the rooms named
        if any are. It carries the scopes the device asked for that the
        owner may give, and never more.

        Args:
            userCode: Verification code the device displayed.
            agent: Agent being let in; must be the one that was asked for.
            org: The organisation to confine it to.
            offered: The scopes the owner may give and chose to.
            rooms: The rooms to hold it to, or None for the whole organisation.
            admittedBy: Who is admitting it.
            limit: The most agents the organisation may have.

        Returns:
            The scopes granted, sorted.

        Raises:
            PairingUnknownError: When no pending request has that code.
            PairingApprovedError: When it was approved already.
            PairingMismatchError: When the agent does not fit, the request
                is a connector's or a user's own page, the name is one
                another part of the server already speaks under, none of
                what it asked for may be given, or the organisation has
                as many agents as it may.

        Example:
            >>> store = PairingStore()
            >>> started = store.pairing_start("sol", frozenset({"messages:read"}), "a")
            >>> store.agent_admit(started.userCode, "sol", "reza", frozenset({"messages:read"}), None, "reza", 10)
            ['messages:read']
        """
        with self._lock:
            self._stale_prune(time.time())
            pair: PendingPair | None = next(
                (item for item in self.pending.values() if item.userCode == userCode), None
            )
            if pair is None or pair.isDenied:
                raise PairingUnknownError("Pairing expired or unknown.")
            if pair.approvedScopes is not None:
                raise PairingApprovedError("Pairing already approved.")
            if agent != pair.agent:
                raise PairingMismatchError("That code was shown by a device asking under another name.")
            if pair.signIn is not None or pair.wantsHome:
                raise PairingMismatchError("Only an agent's own device pairing can be admitted.")
            if agent == org or any(
                grant.agent == agent and grant.home != org for grant in self.grants.values()
            ):
                raise PairingMismatchError(
                    f"The name {agent!r} is already spoken under elsewhere on this server; "
                    "the agent must pair under another."
                )
            agents: set[str] = {
                grant.agent
                for grant in self.grants.values()
                if grant.home == org and grant.agent != org
            }
            if agent not in agents and len(agents) >= limit:
                raise PairingMismatchError(
                    f"The organisation {org!r} has {limit} agents, which is as many as it may."
                )
            granted: frozenset[Scope] = pair.scopes & offered
            if "messages:read" not in granted:
                raise PairingMismatchError("The device asked for nothing an owner may give.")
            pair.approvedScopes = granted
            pair.org = org
            pair.rooms = rooms
            pair.admittedBy = admittedBy
            return sorted(granted)

    def pairing_deny(self, userCode: str) -> None:
        """Refuse a pending request. The caller has proved it is the administrator.

        An approval not yet collected is withdrawn as well. The request
        stays until its device or browser next asks, so that it can be
        told plainly, and then it is gone.

        Args:
            userCode: Verification code the device or page displayed.

        Raises:
            PairingUnknownError: When no pending request has that code.

        Example:
            >>> store = PairingStore()
            >>> started = store.pairing_start("dot", frozenset({"messages:read"}), "a")
            >>> store.pairing_deny(started.userCode)
        """
        with self._lock:
            self._stale_prune(time.time())
            pair: PendingPair | None = next(
                (item for item in self.pending.values() if item.userCode == userCode), None
            )
            if pair is None:
                raise PairingUnknownError("Pairing expired or unknown.")
            pair.isDenied = True
            pair.approvedScopes = None

    def pairing_redeem(self, deviceCode: str) -> TokenSet | None:
        """Collect the tokens for an approved request.

        The request is spent by the first collection. For
        ``RECOLLECT_SECONDS`` after it, the same device code is answered
        with the same tokens, as long as they have not been renewed
        since. An answer can be lost on its way, to a page being
        reloaded or a link that drops, and a device that never received
        its tokens would otherwise hold a spent code and an orphan grant.
        The device code is the device's own secret, so this gives nobody
        else anything.

        Args:
            deviceCode: The secret returned to the device when it started.

        Returns:
            The tokens, or None while the request is still unapproved.

        Raises:
            PairingUnknownError: When the request lapsed or was collected.
            PairingDeniedError: When the administrator refused it.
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
            # A browser sign-in ends in an authorization code, never in
            # tokens handed straight to whoever holds the browser's secret.
            if pair is None:
                again: TokenSet | None = self._collected.get(key, (0.0, None))[1]
                live: Grant | None = None if again is None else self.grants.get(again.grant.grantId)
                if (
                    again is not None
                    and live is not None
                    and live.refreshDigest == secret_digest(again.refreshToken)
                ):
                    return again
            if pair is None or pair.signIn is not None:
                raise PairingUnknownError("Pairing expired, used, or unknown.")
            if pair.isDenied:
                del self.pending[key]
                raise PairingDeniedError("Pairing was denied.")
            if pair.lastPoll is not None and now - pair.lastPoll < INTERVAL_SECONDS:
                raise PairingBusyError("Poll slower.")
            pair.lastPoll = now
            if pair.approvedScopes is None:
                return None
            if len(self.grants) >= MAX_GRANTS:
                raise PairingBusyError("Grant capacity reached; retry later.")
            approved: set[str] = {*pair.approvedScopes, *((ADMIN_SCOPE,) if pair.isAdmin else ())}
            grant: Grant = self._grant_create(pair.agent, sorted(approved), None)
            grant.home = pair.agent if pair.isHome else pair.org
            grant.rooms = pair.rooms
            grant.admittedBy = pair.admittedBy
            del self.pending[key]
            tokens: TokenSet = self._tokens_mint(grant, now)
            self._collected[key] = (now + RECOLLECT_SECONDS, tokens)
            return tokens

    def _grant_create(self, agent: str, scopes: list[str], signIn: SignIn | None) -> Grant:
        """Add a grant with no tokens yet; ``_tokens_mint`` gives it its first.

        Args:
            agent: Author name approved.
            scopes: Scopes approved, sorted.
            signIn: The connector sign-in it comes from, or None for a device.

        Returns:
            The new grant, already in the table.
        """
        grant = Grant(
            grantId=secrets.token_hex(16),
            agent=agent,
            scopes=scopes,
            accessDigest="",
            accessExpires=0.0,
            refreshDigest="",
            refreshExpires=0.0,
            clientId=None if signIn is None else signIn.clientId,
            resource=None if signIn is None else signIn.resource,
        )
        self.grants[grant.grantId] = grant
        return grant

    def signin_poll(self, browserSecret: str) -> SignInOutcome:
        """Report where a browser sign-in stands, issuing its code once approved.

        The first call after approval returns the authorization code and
        ends the request, so a second call finds nothing. The code is
        short-lived and good for one exchange.

        Args:
            browserSecret: The secret ``pairing_start`` returned for the
                sign-in, which only the browser that started it holds.

        Returns:
            The status, what was asked for and, once approved, the code.

        Raises:
            PairingUnknownError: When the sign-in lapsed, was settled, or
                the secret belongs to a device pairing.

        Example:
            >>> store = PairingStore()
            >>> signIn = SignIn("mcp_1", "https://e.org/cb", None, "c", "https://m.org/mcp")
            >>> started = store.pairing_start("gemini", frozenset({"messages:read"}), "a", signIn)
            >>> store.signin_poll(started.deviceCode).status
            'pending'
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            key: str = secret_digest(browserSecret)
            pair: PendingPair | None = self.pending.get(key)
            if pair is None or pair.signIn is None:
                raise PairingUnknownError("Sign-in expired, settled, or unknown.")
            asked: list[str] = sorted(pair.scopes)
            if pair.isDenied:
                del self.pending[key]
                return SignInOutcome("denied", pair.userCode, pair.agent, asked, pair.signIn)
            if pair.approvedScopes is None:
                return SignInOutcome("pending", pair.userCode, pair.agent, asked, pair.signIn)
            code: str = CODE_PREFIX + secrets.token_urlsafe(32)
            self.codes[secret_digest(code)] = AuthorizationCode(
                signIn=pair.signIn,
                agent=pair.agent,
                scopes=sorted(pair.approvedScopes),
                expires=now + CODE_SECONDS,
                forgetAt=now + CODE_MEMORY_SECONDS,
            )
            del self.pending[key]
            return SignInOutcome("approved", pair.userCode, pair.agent, asked, pair.signIn, code)

    def code_redeem(
        self,
        code: str,
        clientId: str,
        redirectUri: str,
        codeVerifier: str,
        resource: str | None = None,
    ) -> TokenSet:
        """Exchange an authorization code for tokens, once.

        The code is bound to the client, the redirect address, the PKCE
        challenge and the resource of the sign-in it came from, and all
        of them must match. A code presented a second time means it was
        copied, so the grant it bought is revoked (Hardt, 2012, RFC 6749,
        section 4.1.2).

        Args:
            code: The authorization code from the redirect.
            clientId: The client presenting it, already authenticated.
            redirectUri: The redirect address of the sign-in.
            codeVerifier: The PKCE verifier matching the sign-in's challenge.
            resource: The resource named in the token request, if any.

        Returns:
            Access and renewal tokens for a new grant.

        Raises:
            CodeInvalidError: When the code is unknown, expired, used, or
                any of the bound values does not match.
            PairingBusyError: When the grant table is full.

        Example:
            >>> try:
            ...     PairingStore().code_redeem("mac_nothing", "mcp_1", "https://e.org/cb", "v")
            ... except CodeInvalidError as error:
            ...     print(error)
            Invalid or expired authorization code.
        """
        with self._lock:
            now: float = time.time()
            self._stale_prune(now)
            entry: AuthorizationCode | None = self.codes.get(secret_digest(code))
            if entry is None:
                raise CodeInvalidError("Invalid or expired authorization code.")
            if entry.grantId is not None:
                if self.grants.pop(entry.grantId, None) is not None:
                    self._grants_save()
                    LOGGER.warning(
                        "pairing: authorization code reused; grant %s (%s) revoked",
                        entry.grantId,
                        entry.agent,
                    )
                raise CodeInvalidError("Invalid or expired authorization code.")
            signIn: SignIn = entry.signIn
            fits: bool = (
                entry.expires > now
                and clientId == signIn.clientId
                and redirectUri == signIn.redirectUri
                and resource in (None, signIn.resource)
                and secrets.compare_digest(challenge_derive(codeVerifier), signIn.codeChallenge)
            )
            if not fits:
                raise CodeInvalidError("Invalid or expired authorization code.")
            if len(self.grants) >= MAX_GRANTS:
                raise PairingBusyError("Grant capacity reached; retry later.")
            grant: Grant = self._grant_create(entry.agent, entry.scopes, signIn)
            entry.grantId = grant.grantId
            return self._tokens_mint(grant, now)

    def tokens_refresh(self, refreshToken: str, clientId: str | None = None) -> TokenSet:
        """Trade a renewal token for a new pair of tokens.

        The token traded in stops working. If one already traded in is
        presented again, two parties hold it, and the grant is revoked.
        A grant given to a registered client renews only for that client.

        Args:
            refreshToken: The renewal token from the last token answer.
            clientId: The registered client presenting it, already
                authenticated, or None for a paired device.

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
                    if grant.clientId != clientId:
                        break
                    grant.spentDigest = digest
                    return self._tokens_mint(grant, now)
            raise TokenInvalidError("Invalid or expired renewal token.")

    def grant_verify(self, token: str, scope: Scope, resource: str | None = None) -> Grant:
        """Check an access token against a scope and the resource it is used at.

        A token is good only where it was issued for (RFC 8707). A paired
        device's token is for the message routes and has no resource; a
        connector's token names the connector's address, and is refused
        on the message routes themselves.

        Args:
            token: The bearer token presented.
            scope: The scope the route needs.
            resource: The resource the caller is, or None for the message
                routes of this server.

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
                    if grant.accessExpires <= now or grant.resource != resource:
                        break
                    if scope not in grant.scopes:
                        raise ScopeMissingError(f"This grant does not carry the scope {scope}.")
                    return grant
            raise TokenInvalidError("Invalid or expired bearer token.")

    def grant_inspect(self, token: str, resource: str | None = None) -> Grant:
        """Find the grant an access token belongs to, whatever its scopes.

        Args:
            token: The bearer token presented.
            resource: The resource the caller is, or None for the message
                routes of this server.

        Returns:
            The grant the token belongs to.

        Raises:
            TokenInvalidError: When the token is unknown, expired, revoked
                or was issued for another resource.

        Example:
            >>> try:
            ...     PairingStore().grant_inspect("msg_nothing")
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
                    if grant.accessExpires <= now or grant.resource != resource:
                        break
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

    def grant_widen(self, grantId: str, scopes: frozenset[Scope]) -> Grant:
        """Add scopes to a grant; its tokens carry them from the next request on.

        Args:
            grantId: The grant's public handle.
            scopes: The scopes to add. Those it already has change nothing.

        Returns:
            The grant as it now stands.

        Raises:
            PairingUnknownError: When there is no such grant.
            PairingMismatchError: When the administrator's scope is asked
                for a grant that is confined or is a connector's, or an
                admitted agent is offered more than an owner could give.

        Example:
            >>> try:
            ...     PairingStore().grant_widen("missing", frozenset({"files:read"}))
            ... except PairingUnknownError as error:
            ...     print(error)
            Grant not found.
        """
        with self._lock:
            self._stale_prune(time.time())
            if grantId not in self.grants:
                raise PairingUnknownError("Grant not found.")
            grant: Grant = self.grants[grantId]
            isHeld: bool = grant.home is not None or grant.clientId is not None
            if ADMIN_SCOPE in scopes and isHeld:
                raise PairingMismatchError(
                    "Only a device's grant that sees the whole server can administer it."
                )
            if grant.admittedBy is not None and not set(scopes) <= {*AGENT_SCOPES, *AGENT_FILE_SCOPES}:
                raise PairingMismatchError("An admitted agent can be given reading, posting and files only.")
            grant.scopes = sorted(set(grant.scopes) | set(scopes))
            self._grants_save()
            return grant

    def agent_checkMayRead(self, agent: str, org: str, room: str) -> bool:
        """Say whether a name may be called to a room of an organisation.

        An agent the organisation admitted and held to rooms is not
        called to another. A name the organisation has admitted no one
        under is left to its owner, who may know it by other means.

        Args:
            agent: The name, in any case.
            org: The organisation.
            room: The room, by its name in the organisation.

        Returns:
            False only when grants of that name are housed in the
            organisation and every one of them is held to other rooms.

        Example:
            >>> PairingStore().agent_checkMayRead("sol", "reza", "studio")
            True
        """
        with self._lock:
            held: list[Grant] = [
                grant
                for grant in self.grants.values()
                if grant.home == org and grant.agent.casefold() == agent.casefold()
            ]
        return not held or any(grant.rooms is None or room in grant.rooms for grant in held)

    def agent_place(self, agent: str, org: str, rooms: list[str] | None) -> list[Grant]:
        """Say again which rooms an admitted agent may be in; it holds from its next request.

        Every grant the agent holds in the organisation is changed, since
        an agent admitted twice has two. Its tokens and its scopes stay
        as they are, so the agent pairs again for nothing.

        Args:
            agent: The agent, by the name it was admitted under.
            org: The organisation it was admitted to.
            rooms: The rooms to hold it to, or None for every room of the
                organisation, those made later included.

        Returns:
            The agent's grants as they now stand.

        Raises:
            PairingUnknownError: When the organisation has admitted no
                agent of that name. The owner's own grant is not one.

        Example:
            >>> try:
            ...     PairingStore().agent_place("sol", "reza", None)
            ... except PairingUnknownError as error:
            ...     print(error)
            No such agent.
        """
        with self._lock:
            self._stale_prune(time.time())
            held: list[Grant] = [
                grant
                for grant in self.grants.values()
                if grant.agent == agent and grant.home == org and grant.admittedBy is not None
            ]
            if not held:
                raise PairingUnknownError("No such agent.")
            for grant in held:
                grant.rooms = None if rooms is None else list(rooms)
            self._grants_save()
            return held

    def grants_revokeByClient(self, clientId: str) -> int:
        """Revoke every grant given to one registered client.

        Args:
            clientId: The client whose grants go.

        Returns:
            How many grants were revoked.

        Example:
            >>> PairingStore().grants_revokeByClient("mcp_missing")
            0
        """
        with self._lock:
            self._stale_prune(time.time())
            doomed: list[str] = [
                key for key, grant in self.grants.items() if grant.clientId == clientId
            ]
            for key in doomed:
                del self.grants[key]
            if doomed:
                self._grants_save()
            return len(doomed)

    def pending_list(self) -> list[PendingPair]:
        """List the requests still waiting for an answer, for the administrator.

        Returns:
            The requests that have neither lapsed nor been denied,
            oldest first. One that is approved stays in the list until
            its device collects its tokens.

        Example:
            >>> store = PairingStore()
            >>> started = store.pairing_start("dot", frozenset({"messages:read"}), "a")
            >>> [pair.agent for pair in store.pending_list()]
            ['dot']
        """
        with self._lock:
            self._stale_prune(time.time())
            return [pair for pair in self.pending.values() if not pair.isDenied]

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
