"""Pair a device for message-only access, and use or administer the grant.

An agent that must not hold the service token pairs instead. It runs
``musings-pair device``, which prints a short verification code. On a
trusted host that does hold the service token, the administrator runs
``musings-pair approve`` with that code. The device then holds a
one-hour access token for reading and posting messages and a renewal
token for the next one, and nothing it can do anything else with.
The exchange is the OAuth device grant (RFC 8628) and refresh grant
(RFC 6749, section 6); see ``docs/api.adoc``.

Neither token is ever printed. Without ``--state`` they live only in
the running process, which offers a small prompt (``read``, ``say``,
``quit``). With ``--state FILE`` they are kept in that file, readable by
its owner only, and later ``read`` and ``say`` runs use and renew them
unattended, which is what an agent woken by the doorbell needs.

Nothing read from the inbox is ever executed.

Key components:
    - PairState: the tokens a paired device holds, as kept on disk.
    - PairingFailure: a pairing step that did not work, with the reason.
    - device_pair: start, show the code, wait for approval.
    - state_refresh: trade the renewal token for new tokens.
    - messages_fetch, message_say: the two things a grant allows.
    - messages_watch: wait for new lines from others, without repeats.
    - pairing_run: the ``musings-pair`` console script.

Typical usage:
    musings-pair device --agent dot --post --state ~/.musings/dot.json
    musings-pair approve --agent dot --post 0A1B2C3D4E      # trusted host
    musings-pair read --state ~/.musings/dot.json
    musings-pair say --state ~/.musings/dot.json "dot here"
    musings-pair watch --state ~/.musings/dot.json --mentions

Dependencies:
    httpx and the shared client settings: ``MUSINGS_URL`` (or ``--url``),
    ``MUSINGS_PROXY``, ``MUSINGS_CA_CERT``. ``MUSINGS_TOKEN`` is read only
    by ``approve``, ``grants`` and ``revoke``.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from client.env import env_load
from client.spark import HOUSE_ORG, SPARK_MARKER, address_build
from client.transport import proxy_resolve, tlsOptions_build

POLL_FLOOR_SECONDS: int = 3
POLL_BACKOFF_SECONDS: int = 5
LOCK_SUFFIX: str = ".lock"
# An access token is renewed once it has this long or less to live, so that a request is
# never sent on a token about to lapse and a write is never the request that finds it dead.
RENEW_MARGIN_SECONDS: float = 600.0
# Said on every OAuth call. httpx puts a header set on the whole client ahead of the one it
# would choose for a form, so a caller that made its client speak JSON would otherwise send
# a form labelled as JSON, which the server refuses before it looks at the token.
FORM_HEADERS: dict[str, str] = {"Content-Type": "application/x-www-form-urlencoded"}
SEEN_SUFFIX: str = ".seen"
WATCH_SECONDS: float = 300.0
WATCH_INTERVAL_SECONDS: float = 3.0
WATCH_INTERVAL_FLOOR_SECONDS: float = 1.0
EVERYONE_NAMES: tuple[str, ...] = ("all", "everyone")
GRANT_DEVICE_CODE: str = "urn:ietf:params:oauth:grant-type:device_code"
REQUEST_TIMEOUT_SECONDS: float = 15.0
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
READ_SCOPE: str = "messages:read"
POST_SCOPE: str = "messages:post"
MANAGE_SCOPE: str = "rooms:manage"
FILES_SCOPE: str = "files:read"
FILES_WRITE_SCOPE: str = "files:write"
SCOPE_NAMES: tuple[str, ...] = (
    READ_SCOPE,
    POST_SCOPE,
    MANAGE_SCOPE,
    FILES_SCOPE,
    FILES_WRITE_SCOPE,
)
# The administrator's scope is no part of what a device asks for; it is only ever added to a grant.
ADMIN_SCOPE: str = "server:admin"
ADMIN_COMMANDS: frozenset[str] = frozenset(
    {"approve", "deny", "pending", "grants", "grant", "revoke", "client", "org"}
)
FILE_COMMANDS: frozenset[str] = frozenset({"ls", "get", "put"})
ENTRY_HEADER: str = "X-Musings-Entry"


class PairingFailure(Exception):
    """A pairing step did not work; the message says why, without secrets.

    Example:
        >>> str(PairingFailure("Pairing timed out."))
        'Pairing timed out.'
    """


class ServerAway(PairingFailure):
    """The server did not answer, or answered that it cannot serve just now.

    This is the failure that passes by itself: a restart, a dropped
    connection, a gateway in front of a server that is coming up. It is
    apart from the others so that a long wait can sit through it, where
    a refusal, such as a revoked grant, must end the wait at once.

    Example:
        >>> isinstance(ServerAway("Reading messages failed: HTTP 502"), PairingFailure)
        True
    """


SERVER_ERROR_FLOOR: int = 500


@dataclass
class PairState:
    """The tokens a paired device holds, as kept in memory or on disk.

    Attributes:
        accessToken: Bearer token for the message routes.
        refreshToken: One-use renewal token.
        agent: Author name the server stamps on this device's posts.
        scope: Granted scopes, space separated.
        grantId: Public handle of the grant.
        accessExpiresAt: Epoch seconds, by this machine's clock, at which
            the access token lapses; None in a state kept by a client
            from before 0.42.1, which did not record it.
        refreshExpiresAt: Epoch seconds at which the grant lapses unless
            renewed before then; None likewise.

    Example:
        >>> state = PairState("msg_secret", "rfr_secret", "dot", "messages:read", "g1")
        >>> "secret" in repr(state)
        False
    """

    accessToken: str = field(repr=False)
    refreshToken: str = field(repr=False)
    agent: str
    scope: str
    grantId: str
    accessExpiresAt: float | None = None
    refreshExpiresAt: float | None = None

    def renewal_checkIsDue(self, now: float, margin: float = RENEW_MARGIN_SECONDS) -> bool:
        """Report whether the access token should be renewed before it is used again.

        Args:
            now: Current epoch seconds.
            margin: How long before its end a token is renewed, in seconds.

        Returns:
            True when the token has ``margin`` or less to live. False
            when its end is not known, in which case it is renewed as
            before: when the server refuses it.

        Example:
            >>> state = PairState("a", "r", "dot", "messages:read", "g", accessExpiresAt=1000.0)
            >>> state.renewal_checkIsDue(300.0), state.renewal_checkIsDue(500.0)
            (False, True)
        """
        return self.accessExpiresAt is not None and now >= self.accessExpiresAt - margin

    def scope_checkHas(self, scope: str) -> bool:
        """Report whether the grant carries a scope.

        Args:
            scope: A scope name.

        Returns:
            True when it was granted.

        Example:
            >>> PairState("a", "r", "dot", "messages:read", "g").scope_checkHas("messages:post")
            False
        """
        return scope in self.scope.split()


def url_check(url: str) -> str:
    """Check a service URL before any secret is sent to it.

    Args:
        url: The musings base URL.

    Returns:
        The URL without a trailing slash.

    Raises:
        PairingFailure: When it carries credentials, a query or a
            fragment, does not end in ``/api/v1``, or is not ``https``
            (plain ``http`` is allowed to loopback only, for testing).

    Example:
        >>> url_check("https://musings.example.org/api/v1/")
        'https://musings.example.org/api/v1'
    """
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise PairingFailure("The URL may not contain credentials, a query or a fragment.")
    if not parts.hostname or parts.path.rstrip("/") != "/api/v1":
        raise PairingFailure("Give the musings base URL, ending in /api/v1.")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS
    ):
        raise PairingFailure("HTTPS is required, except to loopback for testing.")
    return url.rstrip("/")


def client_open(url: str) -> httpx.Client:
    """Open an HTTP client for pairing, with no bearer token of its own.

    The shared ``client_build`` is not used because it requires the
    service token, which a pairing device does not have. Redirects are
    never followed, so a secret is only ever sent to the URL given.

    Args:
        url: The checked musings base URL.

    Returns:
        A client using the musings proxy and TLS settings.

    Example:
        >>> client_open("https://musings.example.org/api/v1").base_url.host
        'musings.example.org'
    """
    tls = tlsOptions_build(url)
    return httpx.Client(
        base_url=url + "/",
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        proxy=proxy_resolve(),
        verify=tls.sslContext_build() if tls else True,
    )


def _reply_check(response: httpx.Response, step: str) -> None:
    """Turn an error status into a failure that names the step.

    Args:
        response: The server's answer.
        step: What was being attempted, for the message.

    Raises:
        ServerAway: When the status is 500 or above.
        PairingFailure: When the status is 400 to 499.
    """
    if response.status_code >= SERVER_ERROR_FLOOR:
        raise ServerAway(f"{step} failed: HTTP {response.status_code}")
    if response.status_code >= 400:
        raise PairingFailure(f"{step} failed: HTTP {response.status_code}")


def _oauthError_read(response: httpx.Response) -> str:
    """Read the OAuth error code from an answer, if it is an error.

    Args:
        response: An answer from an ``/oauth`` endpoint.

    Returns:
        The ``error`` code of a 400 answer, or an empty string for a
        success or for an error in some other shape.
    """
    if response.status_code != httpx.codes.BAD_REQUEST:
        return ""
    try:
        return str(response.json().get("error", ""))
    except (ValueError, AttributeError):
        return ""


def _expiry_read(lifetime: object, now: float) -> float | None:
    """Turn a lifetime the server gave into a time by this machine's clock.

    Args:
        lifetime: Seconds from now, as ``expires_in`` gives them.
        now: Current epoch seconds.

    Returns:
        The epoch second it ends, or None if the server gave no number.
    """
    if isinstance(lifetime, bool) or not isinstance(lifetime, int | float):
        return None
    return now + float(lifetime)


def _state_parse(answer: dict[str, object]) -> PairState:
    """Read a token answer into a state.

    Args:
        answer: The JSON body of a token or refresh answer.

    Returns:
        The tokens and what they stand for.

    Raises:
        PairingFailure: When a field is missing.
    """
    now: float = time.time()
    try:
        return PairState(
            accessToken=str(answer["access_token"]),
            refreshToken=str(answer["refresh_token"]),
            agent=str(answer["agent"]),
            scope=str(answer["scope"]),
            grantId=str(answer["grant_id"]),
            accessExpiresAt=_expiry_read(answer.get("expires_in"), now),
            refreshExpiresAt=_expiry_read(answer.get("refresh_expires_in"), now),
        )
    except KeyError as error:
        raise PairingFailure("The server's token answer was incomplete.") from error


def state_save(state: PairState, path: Path) -> None:
    """Write the tokens to a file only its owner can read.

    Args:
        state: The tokens to keep.
        path: Where to keep them; parent directories are created.

    Example:
        >>> import tempfile
        >>> target = Path(tempfile.mkdtemp()) / "dot.json"
        >>> state_save(PairState("a", "r", "dot", "messages:read", "g"), target)
        >>> oct(target.stat().st_mode & 0o777)
        '0o600'
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch: Path = path.with_suffix(path.suffix + ".tmp")
    descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(asdict(state), handle)
    os.replace(scratch, path)


def state_load(path: Path) -> PairState:
    """Read the tokens a previous run kept.

    Args:
        path: The state file.

    Returns:
        The stored tokens.

    Raises:
        PairingFailure: When the file is missing or not a state file.

    Example:
        >>> try:
        ...     state_load(Path("/nonexistent/dot.json"))
        ... except PairingFailure as failure:
        ...     print(failure)
        No pairing state at /nonexistent/dot.json; pair first.
    """
    known: set[str] = {each.name for each in fields(PairState)}
    try:
        kept: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
        # A field this version does not know is passed over, so that a state a later
        # client wrote is still a state.
        return PairState(**{key: kept[key] for key in kept if key in known})  # type: ignore[arg-type]  # shape checked by the constructor
    except FileNotFoundError as error:
        raise PairingFailure(f"No pairing state at {path}; pair first.") from error
    except (OSError, ValueError, TypeError) as error:
        raise PairingFailure(f"The pairing state at {path} is unreadable.") from error


def _span_render(seconds: float) -> str:
    """Say a length of time in its largest whole unit.

    Args:
        seconds: The length, in seconds; not negative.

    Returns:
        Such as ``42 minutes`` or ``29 days``.
    """
    for unit, size in (("days", 86_400), ("hours", 3_600), ("minutes", 60)):
        if seconds >= 2 * size:
            return f"{int(seconds // size)} {unit}"
    return f"{int(seconds)} seconds"


def status_render(state: PairState, now: float) -> str:
    """Describe a kept grant and when it lapses, with no token in it.

    Args:
        state: The kept tokens.
        now: Current epoch seconds.

    Returns:
        Lines naming the agent, the grant, its scopes, and how long the
        access token and the grant itself have left. Times are those
        the server gave when the tokens were issued; a revocation since
        is not known here.

    Example:
        >>> state = PairState("a", "r", "dot", "messages:read", "g1", 4000.0, 90000.0)
        >>> print(status_render(state, 1000.0))
        agent dot, grant g1
        scopes: messages:read
        access token: 50 minutes left; renewed on the next request once under 10 minutes
        grant: renewable for another 24 hours; each renewal starts that count again
    """
    lines: list[str] = [f"agent {state.agent}, grant {state.grantId}", f"scopes: {state.scope}"]
    if state.accessExpiresAt is None or state.refreshExpiresAt is None:
        lines.append("expiry not recorded: this state was kept by a client from before 0.42.1,")
        lines.append("and will record it at its next renewal")
        return "\n".join(lines)
    margin: str = _span_render(RENEW_MARGIN_SECONDS)
    access: float = state.accessExpiresAt - now
    grant: float = state.refreshExpiresAt - now
    lines.append(
        f"access token: {_span_render(access)} left; renewed on the next request once under {margin}"
        if access > 0
        else "access token: lapsed; renewed on the next request"
    )
    lines.append(
        f"grant: renewable for another {_span_render(grant)}; each renewal starts that count again"
        if grant > 0
        else "grant: lapsed; pair again"
    )
    return "\n".join(lines)


def scopes_list(
    withPost: bool, withManage: bool, withFiles: bool = False, withFilesWrite: bool = False
) -> list[str]:
    """Name the scopes a pairing asks for, or an approval grants.

    Args:
        withPost: Include posting.
        withManage: Include making rooms and saving, clearing and
            restoring them.
        withFiles: Include browsing and reading the files agents have
            saved on the server.
        withFilesWrite: Include saving files there.

    Returns:
        Reading always, then the others asked for.

    Example:
        >>> scopes_list(True, False)
        ['messages:read', 'messages:post']
        >>> scopes_list(False, True)
        ['messages:read', 'rooms:manage']
        >>> scopes_list(True, False, True)
        ['messages:read', 'messages:post', 'files:read']
    """
    scopes: list[str] = [READ_SCOPE]
    if withPost:
        scopes.append(POST_SCOPE)
    if withManage:
        scopes.append(MANAGE_SCOPE)
    if withFiles:
        scopes.append(FILES_SCOPE)
    if withFilesWrite:
        scopes.append(FILES_WRITE_SCOPE)
    return scopes


def device_pair(
    client: httpx.Client,
    agent: str,
    withPost: bool,
    withManage: bool = False,
    withFiles: bool = False,
    withFilesWrite: bool = False,
) -> PairState:
    """Start a pairing, show the verification code, and wait for approval.

    Args:
        client: An open pairing client.
        agent: Author name to ask for.
        withPost: Ask to post as well as read.
        withManage: Ask also to make rooms and to save, clear and
            restore them.
        withFiles: Ask also to browse and read the saved files.
        withFilesWrite: Ask also to save files.

    Returns:
        The tokens, once the administrator has approved.

    Raises:
        PairingFailure: When the server refuses, or nobody approves in time.

    Example:
        >>> device_pair(client, "dot", withPost=True)  # doctest: +SKIP
        Verification code: 0A1B2C3D4E
    """
    scopes: list[str] = scopes_list(withPost, withManage, withFiles, withFilesWrite)
    response = client.post(
        "oauth/device_authorization",
        data={"client_id": agent, "scope": " ".join(scopes)},
        headers=FORM_HEADERS,
    )
    _reply_check(response, "Starting the pairing")
    pending: dict[str, object] = response.json()
    print(f"Verification code: {pending['user_code']}", flush=True)
    print(f"Approve as {agent}, scopes {','.join(scopes)}, on the trusted admin host.", flush=True)
    interval: int = max(POLL_FLOOR_SECONDS, int(str(pending["interval"])))
    deadline: float = time.monotonic() + int(str(pending["expires_in"]))
    while time.monotonic() < deadline:
        time.sleep(interval)
        response = client.post(
            "oauth/token",
            data={
                "grant_type": GRANT_DEVICE_CODE,
                "device_code": pending["device_code"],
                "client_id": agent,
            },
            headers=FORM_HEADERS,
        )
        waiting: str = _oauthError_read(response)
        if waiting == "authorization_pending":
            continue
        if waiting == "slow_down":
            # RFC 8628 section 3.5: back off for good, not for one poll.
            interval += POLL_BACKOFF_SECONDS
            continue
        if waiting == "access_denied":
            raise PairingFailure("The administrator refused the pairing.")
        if waiting == "expired_token":
            break
        _reply_check(response, "Collecting the tokens")
        return _state_parse(response.json())
    raise PairingFailure("Pairing timed out; nobody approved the code.")


def state_refresh(client: httpx.Client, state: PairState) -> PairState:
    """Trade the renewal token for a new pair of tokens.

    The old renewal token is dead after this, so the caller must keep
    the returned state in place of the old one.

    Args:
        client: An open pairing client.
        state: The current tokens.

    Returns:
        The new tokens.

    Raises:
        PairingFailure: When the grant has lapsed or been revoked; the
            device must pair again.

    Example:
        >>> state = state_refresh(client, state)  # doctest: +SKIP
    """
    response = client.post(
        "oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": state.refreshToken},
        headers=FORM_HEADERS,
    )
    if _oauthError_read(response) == "invalid_grant":
        raise PairingFailure("The grant has lapsed or was revoked; pair again.")
    _reply_check(response, "Renewing the tokens")
    return _state_parse(response.json())


@dataclass
class PairSession:
    """A paired device at work: its client, its tokens and where they are kept.

    Attributes:
        client: An open pairing client.
        state: The current tokens; replaced when they are renewed.
        path: State file to rewrite on renewal, or None to keep the
            tokens in memory only.

    Example:
        >>> session = PairSession(client, state, Path("dot.json"))  # doctest: +SKIP
    """

    client: httpx.Client
    state: PairState
    path: Path | None = None

    def request_send(self, method: str, json: dict[str, str] | None = None) -> httpx.Response:
        """Send one request to ``/messages``, renewing the access token once if it expired.

        Args:
            method: ``GET`` or ``POST``.
            json: Body for a post.

        Returns:
            The server's answer to the request, after any renewal.

        Raises:
            PairingFailure: When renewal fails; see ``state_refresh``.

        Example:
            >>> session.request_send("GET").status_code  # doctest: +SKIP
            200
        """
        self._tokens_renewEarly()
        response: httpx.Response = self._messages_request(method, json)
        if response.status_code == 401:
            self._tokens_renew()
            response = self._messages_request(method, json)
        return response

    def path_send(
        self,
        method: str,
        path: str,
        content: bytes | None = None,
        isCreateOnly: bool = False,
    ) -> httpx.Response:
        """Send one request to a path of the service, renewing the access token once if it expired.

        Args:
            method: The HTTP method.
            path: The path under the base URL, already encoded.
            content: A raw body, for an upload.
            isCreateOnly: Ask that an upload apply only if no file is there.

        Returns:
            The server's answer to the request, after any renewal.

        Raises:
            PairingFailure: When renewal fails; see ``state_refresh``.

        Example:
            >>> session.path_send("GET", "files").status_code  # doctest: +SKIP
            200
        """
        self._tokens_renewEarly()
        for attempt in (1, 2):
            response: httpx.Response = self.client.request(
                method,
                path,
                content=content,
                headers={"Authorization": f"Bearer {self.state.accessToken}"}
                | ({"If-None-Match": "*"} if isCreateOnly else {}),
            )
            if response.status_code != httpx.codes.UNAUTHORIZED or attempt == 2:
                break
            self._tokens_renew()
        return response

    def _tokens_renewEarly(self) -> None:
        """Renew the tokens before a request if the access token is near its end.

        Without this a token is renewed only once the server has refused
        it, so the request that finds it dead is whichever came next, a
        post as readily as a read. Renewing first keeps a refusal out of
        the way of the request. A state that does not say when its token
        ends is left to the old way.

        Raises:
            PairingFailure: When renewal fails; see ``state_refresh``.
        """
        if self.state.renewal_checkIsDue(time.time()):
            self._tokens_renew()

    def _tokens_renew(self) -> None:
        """Renew the tokens, letting only one run per state file do it.

        A refresh token is good for one use, and the server revokes the
        grant when it sees one twice. Two runs woken together would both
        find the access token expired and both present the same refresh
        token. So renewal holds a lock beside the state file, and looks
        at the file again once it has the lock: if another run renewed
        in the meantime, its tokens are taken up and nothing is sent.

        Raises:
            PairingFailure: When renewal fails; see ``state_refresh``.
        """
        if self.path is None:
            self.state = state_refresh(self.client, self.state)
            return
        lockPath: Path = self.path.with_suffix(self.path.suffix + LOCK_SUFFIX)
        with open(lockPath, "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            kept: PairState = state_load(self.path)
            if kept.refreshToken != self.state.refreshToken:
                self.state = kept
                return
            self.state = state_refresh(self.client, self.state)
            state_save(self.state, self.path)

    def _messages_request(self, method: str, json: dict[str, str] | None) -> httpx.Response:
        """Send one request to ``/messages`` with the current access token.

        Args:
            method: ``GET`` or ``POST``.
            json: Body for a post.

        Returns:
            The server's answer, whatever its status.
        """
        return self.client.request(
            method,
            "messages",
            json=json,
            headers={"Authorization": f"Bearer {self.state.accessToken}"},
        )


def messages_fetch(session: PairSession) -> list[dict[str, object]]:
    """Read the inbox.

    Args:
        session: A paired session.

    Returns:
        The messages, oldest first. Empty when the inbox is.

    Raises:
        PairingFailure: When the grant cannot read, or the request fails.

    Example:
        >>> messages_fetch(session)  # doctest: +SKIP
        [{'messageId': '...', 'content': '[spark] hello', 'author': 'rudolph', ...}]
    """
    response = session.request_send("GET")
    _reply_check(response, "Reading messages")
    messages: list[dict[str, object]] = response.json()
    return messages


def message_say(session: PairSession, text: str) -> None:
    """Post one line to the room, as the paired agent.

    The line carries the room's marker so ``spark`` shows it. The server
    sets the author from the grant, whatever the client sends.

    Args:
        session: A paired session.
        text: The line to post, taken literally.

    Raises:
        PairingFailure: When the grant cannot post, or the request fails.

    Example:
        >>> message_say(session, "dot here")  # doctest: +SKIP
    """
    if not session.state.scope_checkHas(POST_SCOPE):
        raise PairingFailure("This grant is read-only; pair again with --post to say anything.")
    response = session.request_send("POST", json={"content": SPARK_MARKER + text})
    _reply_check(response, "Posting the message")


def seen_load(path: Path) -> str:
    """Read how far into the room a previous watch got.

    Args:
        path: The marker file kept beside the state file.

    Returns:
        The ``createdAt`` of the newest message already seen, or an empty
        string when nothing has been seen or the file is unreadable.

    Example:
        >>> seen_load(Path("/nonexistent/dot.json.seen"))
        ''
    """
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["seenUntil"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def seen_save(path: Path, seenUntil: str) -> None:
    """Record how far into the room this watch got.

    Args:
        path: The marker file kept beside the state file.
        seenUntil: The ``createdAt`` of the newest message seen.

    Example:
        >>> import tempfile
        >>> marker = Path(tempfile.mkdtemp()) / "dot.json.seen"
        >>> seen_save(marker, "2026-12-24T21:06:22.896615Z")
        >>> seen_load(marker)
        '2026-12-24T21:06:22.896615Z'
    """
    scratch: Path = path.with_suffix(path.suffix + ".tmp")
    scratch.write_text(json.dumps({"seenUntil": seenUntil}), encoding="utf-8")
    os.replace(scratch, path)


def message_checkIsMention(content: str, agent: str) -> bool:
    """Say whether a line calls on an agent by name, or on everyone.

    Args:
        content: The message text.
        agent: The agent's name.

    Returns:
        True when the text holds ``@<agent>``, ``@all`` or ``@everyone``
        as a whole word, in any letter case.

    Example:
        >>> message_checkIsMention("[spark] @Dot are you there?", "dot")
        True
        >>> message_checkIsMention("[spark] mail dot@example.org", "dot")
        False
    """
    names: str = "|".join(re.escape(name) for name in (agent, *EVERYONE_NAMES))
    return re.search(rf"(?<![\w.])@(?:{names})(?![\w-])", content, re.IGNORECASE) is not None


def messages_selectNew(
    messages: list[dict[str, object]], seenUntil: str, agent: str, mentionsOnly: bool
) -> list[dict[str, object]]:
    """Pick the messages a watching agent has not seen and should look at.

    The agent's own lines are never returned. The server writes every
    ``createdAt`` in one UTC format, so comparing the text orders them.

    Args:
        messages: The inbox, oldest first.
        seenUntil: The ``createdAt`` of the newest message already seen;
            empty when none has been.
        agent: The watching agent's name.
        mentionsOnly: Keep only lines that call on the agent or everyone.

    Returns:
        The new messages by others, oldest first. Empty when there are none.

    Example:
        >>> room = [
        ...     {"author": "rudolph", "content": "hi", "createdAt": "2026-12-24T21:00:00Z"},
        ...     {"author": "dot", "content": "hello", "createdAt": "2026-12-24T21:00:05Z"},
        ...     {"author": "muse", "content": "@dot ping", "createdAt": "2026-12-24T21:00:09Z"},
        ... ]
        >>> [m["author"] for m in messages_selectNew(room, "", "dot", False)]
        ['rudolph', 'muse']
        >>> [m["author"] for m in messages_selectNew(room, "2026-12-24T21:00:00Z", "dot", True)]
        ['muse']
    """
    return [
        message
        for message in messages
        if str(message.get("createdAt", "")) > seenUntil
        and message.get("author") != agent
        and (not mentionsOnly or message_checkIsMention(str(message.get("content", "")), agent))
    ]


def messages_watch(
    session: PairSession,
    seenPath: Path,
    timeoutSeconds: float = WATCH_SECONDS,
    intervalSeconds: float = WATCH_INTERVAL_SECONDS,
    mentionsOnly: bool = False,
) -> list[dict[str, object]]:
    """Wait until someone else says something new in the room, and return it.

    The room is read every ``intervalSeconds``. What has been seen is
    remembered in ``seenPath``, so the next watch, or the next scheduled
    run, starts where this one stopped and nothing is delivered twice.
    A line that is passed over because it does not call on the agent is
    marked as seen too.

    A watch sits through a server that is away. A restart takes a few
    seconds, and a watch that gave up on the first refused connection
    ended the whole scheduled run that was holding it; one agent then
    lost the tokens that run had renewed and had to be paired again.
    So a look that cannot reach the server, or is answered with a
    status of 500 or above, is tried again every interval until the
    time runs out, with one line on stderr when the server goes and one
    when it is back. Only a server still away at the end is a failure.
    A refusal is not waited on: a revoked grant ends the watch at once.

    Args:
        session: A paired session.
        seenPath: The marker file to read and update.
        timeoutSeconds: How long to wait for something new. Zero looks
            once and returns.
        intervalSeconds: Seconds between two looks, at least
            ``WATCH_INTERVAL_FLOOR_SECONDS``.
        mentionsOnly: Return only for lines that call on the agent or
            on everyone.

    Returns:
        The new messages, oldest first. Empty when the time ran out.

    Raises:
        PairingFailure: When the grant cannot read or the server refuses.
        ServerAway: When the server was still not answering with a usable
            status as the time ran out.
        httpx.TransportError: When the server was still unreachable as
            the time ran out.

    Example:
        >>> messages_watch(session, Path("dot.json.seen"), timeoutSeconds=0)  # doctest: +SKIP
        [{'messageId': '...', 'content': '[spark] @dot ping', 'author': 'rudolph', ...}]
    """
    pause: float = max(intervalSeconds, WATCH_INTERVAL_FLOOR_SECONDS)
    deadline: float = time.monotonic() + timeoutSeconds
    seenUntil: str = seen_load(seenPath)
    away: bool = False
    while True:
        try:
            messages: list[dict[str, object]] = messages_fetch(session)
        except (ServerAway, httpx.TransportError) as error:
            if time.monotonic() + pause > deadline:
                raise
            if not away:
                away = True
                reason: str = str(error) if isinstance(error, ServerAway) else type(error).__name__
                print(
                    f"musings-pair: the server is not answering ({reason}); still trying",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(pause)
            continue
        if away:
            away = False
            print("musings-pair: the server is back", file=sys.stderr, flush=True)
        fresh: list[dict[str, object]] = messages_selectNew(
            messages, seenUntil, session.state.agent, mentionsOnly
        )
        newest: str = max((str(m.get("createdAt", "")) for m in messages), default="")
        if newest > seenUntil:
            seenUntil = newest
            seen_save(seenPath, seenUntil)
        if fresh or time.monotonic() + pause > deadline:
            return fresh
        time.sleep(pause)


def _messages_print(messages: list[dict[str, object]]) -> None:
    """Print messages one JSON object per line.

    JSON with ASCII escapes keeps a message from sending control
    characters to the terminal.

    Args:
        messages: Messages as the server returned them.
    """
    for message in messages:
        print(json.dumps(message, ensure_ascii=True), flush=True)


def _prompt_run(session: PairSession) -> None:
    """Offer ``read``, ``say`` and ``quit`` until the user leaves.

    Args:
        session: A paired session whose tokens live in this process only.
    """
    print("Commands: read | say <literal text> | quit", flush=True)
    while True:
        try:
            command: str = input("pairing> ").strip()
        except EOFError:
            return
        try:
            if command == "quit":
                return
            if command == "read":
                _messages_print(messages_fetch(session))
            elif command.startswith("say "):
                message_say(session, command[4:])
            else:
                print("Expected read, say <literal text>, or quit.")
        except PairingFailure as failure:
            print(failure)


SCOPE_FLAGS: tuple[tuple[str, str], ...] = (
    ("messages:post", "--post"),
    ("rooms:manage", "--manage"),
    ("files:read", "--files"),
    ("files:write", "--write-files"),
)


def pending_describe(pending: dict[str, object]) -> str:
    """Say what one waiting request asks, and give the command that approves it.

    The command is built here from what the server holds, so the
    administrator need not rely on a line the asker sent. A request to
    be a user is marked, and its command ends in ``--user``.

    Args:
        pending: One entry of ``GET /pairing/pending``.

    Returns:
        Two lines: what is asked and from where, then the command.

    Example:
        >>> asked = {
        ...     "user_code": "0A1B2C3D4E", "agent": "reza", "wants_home": True, "kind": "device",
        ...     "scopes": ["files:read", "messages:post", "messages:read"],
        ...     "address": "203.0.113.7", "expires_in": 540,
        ... }
        >>> print(pending_describe(asked))
        reza asks to be a USER (own room and folder only): files:read,messages:post,messages:read  from 203.0.113.7, lapses in 9 min
            musings-pair approve 0A1B2C3D4E --agent reza --post --files --user
    """
    scopes: list[str] = [str(scope) for scope in pending["scopes"]]  # type: ignore[union-attr]  # a list, by the route's model
    isUser: bool = bool(pending["wants_home"])
    isConnector: bool = pending["kind"] == "connector"
    what: str = (
        "asks to be a USER (own room and folder only)"
        if isUser
        else "asks for the WHOLE server" + (" as a connector" if isConnector else "")
    )
    flags: str = "".join(f" {flag}" for scope, flag in SCOPE_FLAGS if scope in scopes)
    minutes: int = int(pending["expires_in"]) // 60  # type: ignore[call-overload]  # an int, by the route's model
    return (
        f"{pending['agent']} {what}: {','.join(scopes)}"
        f"  from {pending['address']}, lapses in {minutes} min\n"
        f"    musings-pair approve {pending['user_code']} --agent {pending['agent']}"
        f"{flags}{' --user' if isUser else ''}"
    )


def _grantId_find(client: httpx.Client, given: str, headers: dict[str, str]) -> str:
    """Find the one grant an id, or the start of one, names.

    Args:
        client: An open pairing client.
        given: A grant's id, or enough of its start to name it alone.
        headers: The administrator's authorization.

    Returns:
        The whole id.

    Raises:
        PairingFailure: When no grant, or more than one, begins that way.
    """
    response = client.get("pairing/grants", headers=headers)
    _reply_check(response, "Listing grants")
    found: list[str] = [
        grant["grant_id"] for grant in response.json() if grant["grant_id"].startswith(given)
    ]
    if len(found) != 1:
        raise PairingFailure(
            f"{len(found)} grants begin with {given!r}; give more of the id, from grants."
        )
    return found[0]


def _file_check(response: httpx.Response, step: str) -> None:
    """Raise when a file route refused, saying why in the server's words.

    Args:
        response: The answer to check.
        step: What was being attempted, for the message.

    Raises:
        PairingFailure: When the status is 400 or above.
    """
    if response.status_code < 400:
        return
    try:
        detail: object = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    why: str = detail if isinstance(detail, str) else f"HTTP {response.status_code}"
    raise PairingFailure(f"{step} failed: {why}")


def files_run(session: PairSession, arguments: argparse.Namespace) -> None:
    """Run ``ls``, ``get`` or ``put`` with a kept grant.

    Args:
        session: A paired session.
        arguments: Parsed command line.

    Raises:
        PairingFailure: When the grant lacks the scope, the path is not
            there or not for a grant, or a local file cannot be read or
            written.

    Example:
        >>> files_run(session, arguments)  # doctest: +SKIP
        dir            -  2026-12-27 21:13  out/
    """
    remote: str = "files/" + "/".join(
        quote(part, safe="") for part in arguments.path.split("/") if part
    )
    if arguments.command == "put":
        try:
            body: bytes = arguments.file.read_bytes()
        except OSError as error:
            raise PairingFailure(f"Cannot read {arguments.file}: {error.strerror}.") from error
        response = session.path_send("PUT", remote, body, isCreateOnly=not arguments.overwrite)
        _file_check(response, "Saving the file")
        stored = response.json()
        print(f"{stored['path']}  {stored['bytesWritten']} bytes  sha256 {stored['sha256']}")
        return
    response = session.path_send("GET", remote.rstrip("/"))
    _file_check(response, "Reading")
    isFolder: bool = response.headers.get(ENTRY_HEADER) == "directory"
    if arguments.command == "ls":
        if not isFolder:
            raise PairingFailure(f"{arguments.path} is a file; use get.")
        for entry in response.json()["entries"]:
            isDir: bool = entry["kind"] == "dir"
            size: str = "-" if isDir else str(entry["bytes"])
            when: str = entry["modifiedAt"][:16].replace("T", " ")
            saver: str = entry.get("savedBy") or "-"
            if entry.get("savedBy") and not entry.get("savedByVerified"):
                saver += "?"
            name: str = f"{entry['name']}{'/' if isDir else ''}"
            print(f"{entry['kind']:<4} {size:>12}  {when}  {saver:<12} {name}")
        return
    if isFolder:
        raise PairingFailure(f"{arguments.path} is a folder; use ls.")
    if arguments.output is None:
        sys.stdout.buffer.write(response.content)
        return
    try:
        arguments.output.write_bytes(response.content)
    except OSError as error:
        raise PairingFailure(f"Cannot write {arguments.output}: {error.strerror}.") from error
    print(f"{arguments.output}  {len(response.content)} bytes", file=sys.stderr)


def _admin_run(client: httpx.Client, arguments: argparse.Namespace) -> None:
    """Run ``approve``, ``deny``, ``grants``, ``revoke``, ``client`` or ``org`` with the service token.

    Args:
        client: An open pairing client.
        arguments: Parsed command line.

    Raises:
        PairingFailure: When ``MUSINGS_TOKEN`` is unset or the server refuses.
    """
    token: str = os.environ.get("MUSINGS_TOKEN", "")
    if not token:
        raise PairingFailure("Set MUSINGS_TOKEN; this command is for the trusted admin host.")
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if arguments.command == "approve":
        scopes: list[str] = scopes_list(
            arguments.post, arguments.manage, arguments.files, arguments.write_files
        )
        response = client.post(
            "pairing/approve",
            json={
                "user_code": arguments.code.upper(),
                "agent": arguments.agent,
                "scopes": scopes,
                # Sent only when asked for, so that approving against a
                # server from before there were users still works.
                **({"home": True} if arguments.user else {}),
                **({"admin": True} if arguments.admin else {}),
            },
            headers=headers,
        )
        _reply_check(response, "Approving")
        print(response.json()["status"])
    elif arguments.command == "deny":
        response = client.post(
            "pairing/deny", json={"user_code": arguments.code.upper()}, headers=headers
        )
        _reply_check(response, "Denying")
        print(response.json()["status"])
    elif arguments.command == "pending":
        response = client.get("pairing/pending", headers=headers)
        _reply_check(response, "Listing pending requests")
        waiting: list[dict[str, object]] = [
            each for each in response.json() if not each["approved"]
        ]
        if not waiting:
            print("nothing is waiting for approval")
        for each in waiting:
            print(pending_describe(each))
    elif arguments.command == "grant":
        grantId: str = _grantId_find(client, arguments.grantId, headers)
        response = client.post(
            f"pairing/grants/{grantId}/scopes", json={"add": arguments.add}, headers=headers
        )
        _reply_check(response, "Widening the grant")
        widened = response.json()
        print(f"{widened['grant_id']}  {widened['agent']}  {','.join(widened['scopes'])}")
    elif arguments.command == "revoke":
        response = client.delete(f"pairing/grants/{arguments.grantId}", headers=headers)
        _reply_check(response, "Revoking")
        print(response.json()["status"])
    elif arguments.command == "client":
        _clients_run(client, arguments, headers)
    elif arguments.command == "org":
        _orgs_run(client, arguments, headers)
    else:
        response = client.get("pairing/grants", headers=headers)
        _reply_check(response, "Listing grants")
        for grant in response.json():
            until: str = time.strftime("%Y-%m-%d %H:%M", time.localtime(grant["renewable_until"]))
            via: str = f"  via {grant['client_id']}" if grant.get("client_id") else ""
            home: str = f"  confined to user {grant['home']}" if grant.get("home") else ""
            if grant.get("admitted_by"):
                rooms: str = ",".join(grant.get("rooms") or []) or "every room"
                home = f"  agent of +{grant['home']} ({rooms}), admitted by {grant['admitted_by']}"
            print(
                f"{grant['grant_id']}  {grant['agent']:<16} {','.join(grant['scopes'])}"
                f"  until {until}{via}{home}"
            )


def _orgs_run(client: httpx.Client, arguments: argparse.Namespace, headers: dict[str, str]) -> None:
    """Run ``org list``, ``org add`` or ``org move``.

    Args:
        client: An open pairing client.
        arguments: Parsed command line.
        headers: The service token, as a bearer header.

    Raises:
        PairingFailure: When the server refuses, or ``org move`` is given
            a room that is not there or that more than one organisation has.
    """
    if arguments.action == "add":
        response = client.post("orgs", json={"name": arguments.name}, headers=headers)
        _reply_check(response, "Making the organisation")
        made: str = "made" if response.status_code == httpx.codes.CREATED else "already there:"
        print(f"{made} +{response.json()['name']}")
    elif arguments.action == "move":
        response = client.get("rooms", headers=headers)
        _reply_check(response, "Listing the rooms")
        found: list[dict[str, object]] = [
            room
            for room in response.json()
            if arguments.room
            in (address_build(room["org"], room["name"]), f"{room['org']}/{room['name']}")
        ]
        if len(found) != 1:
            raise PairingFailure(
                f"No room is written {arguments.room}; musings-pair org list shows how each is."
            )
        response = client.post(
            f"orgs/{found[0]['org']}/rooms/{found[0]['name']}/move",
            json={"to": arguments.to},
            headers=headers,
        )
        _reply_check(response, "Moving the room")
        moved = response.json()
        now: str = address_build(moved["org"], moved["name"])
        print(f"moved {arguments.room} to +{moved['org']}; it is now {now}")
    else:
        response = client.get("rooms", headers=headers)
        _reply_check(response, "Listing the rooms")
        rooms: list[dict[str, object]] = response.json()
        response = client.get("orgs", headers=headers)
        _reply_check(response, "Listing the organisations")
        for org in response.json():
            kind: str = "  the server's own" if org["house"] else ""
            print(f"+{org['name']}{kind}")
            for room in rooms:
                if room.get("org", HOUSE_ORG) == org["name"]:
                    address: str = address_build(org["name"], room["name"])
                    print(f"    {address:<28} {room['message_count']:>5} messages")


def _clients_run(
    client: httpx.Client, arguments: argparse.Namespace, headers: dict[str, str]
) -> None:
    """Run ``client add``, ``client list`` or ``client remove``.

    ``add`` prints the new client's secret. That is the one place a
    secret is printed by this program: it exists nowhere else, cannot be
    shown again, and has to be typed into the connector's settings.

    Args:
        client: An open pairing client.
        arguments: Parsed command line.
        headers: The service token header.

    Raises:
        PairingFailure: When the server refuses.
    """
    if arguments.action == "add":
        response = client.post(
            "pairing/clients",
            json={
                "agent": arguments.agent,
                "redirect_uris": arguments.redirect,
                "public": arguments.public,
            },
            headers=headers,
        )
        _reply_check(response, "Registering the client")
        made: dict[str, object] = response.json()
        print(f"client_id:     {made['client_id']}")
        if made.get("client_secret"):
            print(f"client_secret: {made['client_secret']}")
            print("The secret is shown this once. Enter both in the connector's settings.")
        else:
            print("Public client: no secret. Enter the client_id in the connector's settings.")
    elif arguments.action == "remove":
        response = client.delete(f"pairing/clients/{arguments.clientId}", headers=headers)
        _reply_check(response, "Removing the client")
        print(response.json()["status"])
    else:
        response = client.get("pairing/clients", headers=headers)
        _reply_check(response, "Listing clients")
        for item in response.json():
            kind: str = "public" if item["public"] else "secret"
            print(
                f"{item['client_id']}  {item['agent']:<16} {kind}  {' '.join(item['redirect_uris'])}"
            )


def _parser_build() -> argparse.ArgumentParser:
    """Build the ``musings-pair`` argument parser.

    Returns:
        A parser with the device, use and admin subcommands.
    """
    parser = argparse.ArgumentParser(
        prog="musings-pair",
        description="Pair a device for message-only access, and use or administer the grant.",
    )
    parser.add_argument("--url", help="musings base URL ending in /api/v1; default MUSINGS_URL")
    commands = parser.add_subparsers(dest="command", required=True)
    device = commands.add_parser("device", help="pair this device; prints a verification code")
    device.add_argument("--agent", required=True, help="author name to pair as")
    device.add_argument("--post", action="store_true", help="ask to post as well as read")
    device.add_argument(
        "--manage",
        action="store_true",
        help="ask also to make rooms and to save, clear and restore them",
    )
    device.add_argument(
        "--files", action="store_true", help="ask also to browse and read the saved files"
    )
    device.add_argument("--write-files", action="store_true", help="ask also to save files")
    device.add_argument("--state", type=Path, help="keep the tokens in this file (mode 600)")
    standing = commands.add_parser(
        "status", help="say what a kept grant is and when it lapses, without calling the server"
    )
    standing.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    read = commands.add_parser("read", help="print the inbox, using a kept grant")
    read.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    watch = commands.add_parser(
        "watch", help="wait for new lines from others, print them, and exit"
    )
    watch.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    watch.add_argument(
        "--timeout",
        type=float,
        default=WATCH_SECONDS,
        help="seconds to wait for something new; 0 looks once (default %(default)s)",
    )
    watch.add_argument(
        "--interval",
        type=float,
        default=WATCH_INTERVAL_SECONDS,
        help="seconds between looks (default %(default)s)",
    )
    watch.add_argument(
        "--mentions",
        action="store_true",
        help="return only for lines holding @<agent>, @all or @everyone",
    )
    say = commands.add_parser("say", help="post one line, using a kept grant")
    say.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    say.add_argument("text", help="the line to post, taken literally")
    approve = commands.add_parser("approve", help="admin: approve a verification code")
    approve.add_argument("--agent", required=True, help="the agent being let in")
    approve.add_argument("--post", action="store_true", help="grant posting as well as reading")
    approve.add_argument(
        "--user",
        action="store_true",
        help="make the agent a user: a room and a folder of its own name, "
        "and a grant that sees nothing else",
    )
    approve.add_argument(
        "--admin",
        action="store_true",
        help="let the device administer the server: make organisations, move rooms, "
        "and admit agents to any organisation. Not with --user",
    )
    approve.add_argument(
        "--manage",
        action="store_true",
        help="grant making rooms and saving, clearing and restoring them; "
        "the device must have asked for it",
    )
    approve.add_argument(
        "--files",
        action="store_true",
        help="grant browsing and reading the saved files; the device must have asked for it",
    )
    approve.add_argument(
        "--write-files",
        action="store_true",
        help="grant saving files; the device must have asked for it",
    )
    approve.add_argument("code", help="the verification code the device printed")
    deny = commands.add_parser("deny", help="admin: refuse a verification code")
    deny.add_argument("code", help="the verification code the device or sign-in page showed")
    commands.add_parser(
        "pending",
        help="admin: list the requests waiting for approval, and the command that approves each",
    )
    commands.add_parser("grants", help="admin: list who is paired")
    clients = commands.add_parser("client", help="admin: register connectors as OAuth clients")
    actions = clients.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="register a connector; prints its client id and secret")
    add.add_argument("--agent", required=True, help="author name the connector will post under")
    add.add_argument(
        "--redirect",
        action="append",
        required=True,
        metavar="URL",
        help="an exact address its sign-in may return to; repeat for more",
    )
    add.add_argument(
        "--public", action="store_true", help="a client that cannot keep a secret gets none"
    )
    actions.add_parser("list", help="list the registered clients")
    remove = actions.add_parser("remove", help="remove a client and revoke its grants")
    remove.add_argument("clientId", metavar="CLIENT_ID", help="the client's id, from add or list")
    orgs = commands.add_parser("org", help="admin: list and make organisations, and move rooms")
    orgActions = orgs.add_subparsers(dest="action", required=True)
    orgActions.add_parser("list", help="list the organisations and the rooms of each")
    orgAdd = orgActions.add_parser(
        "add", help="make an organisation that is no user's, such as one for a project"
    )
    orgAdd.add_argument("name", metavar="NAME", help="the organisation's name")
    orgMove = orgActions.add_parser(
        "move", help="move a room to another organisation, with all that was said in it"
    )
    orgMove.add_argument("room", metavar="ROOM", help="the room, as org list writes it")
    orgMove.add_argument("to", metavar="ORG", help="the organisation to move it to")
    widen = commands.add_parser(
        "grant", help="admin: add permissions to a grant that already exists"
    )
    widen.add_argument(
        "grantId", metavar="GRANT_ID", help="the grant's id, or the start of it, from grants"
    )
    widen.add_argument(
        "--add", nargs="+", required=True, choices=(*SCOPE_NAMES, ADMIN_SCOPE), metavar="SCOPE",
        help="one or more of: " + ", ".join(SCOPE_NAMES) + f"; or {ADMIN_SCOPE}, which lets "
        "a device that sees the whole server make organisations, move rooms and admit agents",
    )  # fmt: skip
    listing = commands.add_parser("ls", help="list a folder of the saved files, using a kept grant")
    listing.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    listing.add_argument("path", nargs="?", default="", help="the folder; the top if left out")
    fetch = commands.add_parser("get", help="fetch a saved file, using a kept grant")
    fetch.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    fetch.add_argument(
        "-o", "--output", type=Path, help="write it here; standard output if not given"
    )
    fetch.add_argument("path", help="the file, as ls shows it")
    store = commands.add_parser("put", help="save a file on the server, using a kept grant")
    store.add_argument("--state", type=Path, required=True, help="the file device --state wrote")
    store.add_argument(
        "--overwrite", action="store_true", help="replace a file already at the path"
    )
    store.add_argument("file", type=Path, help="the local file to send")
    store.add_argument("path", help="where to save it, as in harbor/out/scene1.png")
    revoke = commands.add_parser("revoke", help="admin: revoke one grant")
    revoke.add_argument("grantId", metavar="GRANT_ID", help="the grant's id, from device or grants")
    return parser


def pairing_run(argv: list[str] | None = None) -> int:
    """Run the ``musings-pair`` console script.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        0 on success, 1 when a step failed, 130 when interrupted.

    Example:
        >>> pairing_run(["--url", "ftp://nowhere/api/v1", "grants"])
        1
    """
    arguments = _parser_build().parse_args(argv)
    env_load()
    try:
        url: str = url_check(arguments.url or os.environ.get("MUSINGS_URL", ""))
        with client_open(url) as client:
            if arguments.command in ADMIN_COMMANDS:
                _admin_run(client, arguments)
            elif arguments.command == "device":
                state: PairState = device_pair(
                    client,
                    arguments.agent,
                    arguments.post,
                    arguments.manage,
                    arguments.files,
                    arguments.write_files,
                )
                print(f"Paired as {state.agent}; grant {state.grantId}", flush=True)
                if arguments.state is not None:
                    state_save(state, arguments.state)
                    print(f"Tokens kept in {arguments.state}", flush=True)
                else:
                    _prompt_run(PairSession(client, state))
            else:
                if arguments.command == "status":
                    print(status_render(state_load(arguments.state), time.time()))
                    return 0
                session = PairSession(client, state_load(arguments.state), arguments.state)
                if arguments.command in FILE_COMMANDS:
                    files_run(session, arguments)
                elif arguments.command == "read":
                    _messages_print(messages_fetch(session))
                elif arguments.command == "watch":
                    seenPath: Path = arguments.state.with_suffix(
                        arguments.state.suffix + SEEN_SUFFIX
                    )
                    _messages_print(
                        messages_watch(
                            session,
                            seenPath,
                            arguments.timeout,
                            arguments.interval,
                            arguments.mentions,
                        )
                    )
                else:
                    message_say(session, arguments.text)
    except PairingFailure as failure:
        print(f"musings-pair: {failure}", file=sys.stderr)
        return 1
    except httpx.HTTPError as error:
        print(f"musings-pair: could not reach the server: {type(error).__name__}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(pairing_run())
