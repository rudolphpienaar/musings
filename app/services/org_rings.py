"""Rings an organisation's owner sets, to call an agent that is not listening.

The server cannot start an agent. An agent hears a room only while a
process of its own is waiting on it, and an agent whose session has ended
hears nothing. A ring is the server reaching out when such an agent is
named in a room: an email to an address, or a POST to a web address. The
owner of an organisation sets a ring for an agent of theirs, since only
they know where that agent lives and what can wake it there.

A ring is sent when a line in one of the organisation's rooms names the
agent with ``@name``, or names everyone with ``@all``, and the agent may
be in that room. A line the agent wrote itself does not ring it. Rings to
one target are spaced, and an organisation has a daily count it cannot
pass, so that a busy room is not a flood of mail from this server.

A web ring goes to an address the owner chose, which makes this server a
caller of whatever is named. It therefore calls ``https`` only, refuses a
name that resolves to any address that is not a public one, connects to
the very address it checked, and follows no redirect.

Key components:
    - Ring: one way to reach one agent, with how its last sending went.
    - RingOutcome: how a sending went.
    - OrgRings: the rings of every organisation, kept on disk by organisation.
    - address_check: refuse a web address that is not a public ``https`` one.
    - webRing_send: POST one ring to a web address, to the address that was checked.
    - emailRing_build: the email one ring is.
    - names_find: who a line names.
    - org_rings_get: the process-wide rings (FastAPI dependency).
    - lineRinger_get: what a route calls with a stored line (FastAPI dependency).

Typical usage:
    rings = org_rings_get()
    rings.ring_set("reza", "sol", "web", "https://example.org/hooks/sol")
    rings.message_notice(message, lambda agent: True)

    # In a route that stores a line:
    ring: LineRinger = Depends(lineRinger_get)
    ring(message)

Dependencies:
    FastAPI for the dependencies. The email ring sends through the SMTP
    server of the doorbell's settings, with ``doorbell.email_send``. Rings are kept as ``rings.json`` in the
    organisation's own folder, readable by the server's user only, since
    a web address may carry a secret.
"""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from fastapi import Depends

from app import __version__
from app.core.config import SmtpConfig
from app.models.message import Message
from app.services.doorbell import email_send
from app.services.pairing_store import PairingStore, pairing_store_get

LOGGER = logging.getLogger(__name__)

RingKind = Literal["email", "web"]
LineRinger = Callable[[Message], None]

RINGS_FILE_NAME: str = "rings.json"
EVERYONE_NAME: str = "all"
WEB_TIMEOUT_SECONDS: float = 10.0
WEB_PORT_DEFAULT: int = 443
LINE_CHARACTERS_MAX: int = 2000
TARGET_CHARACTERS_MAX: int = 2000
RINGS_PER_ORG_MAX: int = 32
EMAIL_PATTERN: re.Pattern[str] = re.compile(r"[^@\s<>,;]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}")
MENTION_PATTERN: re.Pattern[str] = re.compile(r"(?<![\w.@-])@([A-Za-z0-9][A-Za-z0-9_-]*)")
SECONDS_PER_DAY: int = 24 * 3600


class RingError(ValueError):
    """Raised when a ring cannot be set as asked, with the reason to show the owner.

    Example:
        >>> try:
        ...     address_check("http://example.org/hook")
        ... except RingError as error:
        ...     print(error)
        A web ring is sent to an https address only.
    """


@dataclass(frozen=True)
class RingOutcome:
    """How one sending of a ring went.

    Attributes:
        at: When it was tried.
        failure: The kind of error, or None when it was sent.

    Example:
        >>> RingOutcome(at=datetime(2027, 1, 1, tzinfo=timezone.utc)).failure is None
        True
    """

    at: datetime
    failure: str | None = None


@dataclass
class Ring:
    """One way to reach one agent of an organisation.

    Attributes:
        org: The organisation whose owner set it.
        agent: Who it calls, by the name they are named under.
        kind: ``email`` or ``web``.
        target: The address: an email address, or an ``https`` address.
        last: How its last sending went; None before the first since the
            server started.

    Example:
        >>> Ring("reza", "sol", "web", "https://example.org/hooks/s3cret?k=1").target_mask()
        'https://example.org/…'
    """

    org: str
    agent: str
    kind: RingKind
    target: str
    last: RingOutcome | None = None
    lastSent: float | None = field(default=None, repr=False)
    isWaiting: bool = field(default=False, repr=False)

    def target_mask(self) -> str:
        """Give the target as it may be shown back, without what could be a secret.

        A web address often carries its own key in its path or its
        query, so only where it goes is shown. An email address is
        shown whole.

        Returns:
            The email address, or the scheme and host of a web address.

        Example:
            >>> Ring("reza", "sol", "email", "sol@example.org").target_mask()
            'sol@example.org'
        """
        if self.kind == "email":
            return self.target
        parts: SplitResult = urlsplit(self.target)
        return f"{parts.scheme}://{parts.netloc}/…"


def names_find(content: str) -> set[str]:
    """Find who a line names with ``@``.

    Args:
        content: The line.

    Returns:
        The names, in lower case, without the ``@``. ``all`` is among
        them when the line names everyone.

    Example:
        >>> sorted(names_find("@Sol and @thor, not me@example.org; @all look"))
        ['all', 'sol', 'thor']
    """
    return {name.casefold() for name in MENTION_PATTERN.findall(content)}


def email_check(address: str) -> str:
    """Refuse what is not one plain email address.

    Args:
        address: What the owner gave.

    Returns:
        The address, stripped.

    Raises:
        RingError: When it is not one address, which also keeps a
            header from being written through it.

    Example:
        >>> email_check(" sol@example.org ")
        'sol@example.org'
    """
    cleaned: str = address.strip()
    if EMAIL_PATTERN.fullmatch(cleaned) is None:
        raise RingError("An email ring needs one email address.")
    return cleaned


def addresses_resolve(host: str, port: int) -> list[str]:
    """Find the addresses a host name stands for, and refuse any that is not public.

    Every address the name resolves to must be a public one. A name
    that resolves to this machine, to a private network or to a cloud's
    metadata address, even among others, is refused whole.

    Args:
        host: The host of the web address.
        port: Its port.

    Returns:
        The addresses, public every one.

    Raises:
        RingError: When the name does not resolve, or any address it
            resolves to is not public.

    Example:
        >>> try:
        ...     addresses_resolve("127.0.0.1", 443)
        ... except RingError as error:
        ...     print(error)
        A web ring is sent to a public address only.
    """
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise RingError("That web address has a host that cannot be found.") from error
    addresses: list[str] = list(dict.fromkeys(str(each[4][0]) for each in found))
    if not addresses or not all(ipaddress.ip_address(each).is_global for each in addresses):
        raise RingError("A web ring is sent to a public address only.")
    return addresses


def address_check(target: str) -> SplitResult:
    """Refuse a web address that is not a plain ``https`` one.

    Whether its host is public is asked when a ring is sent, by
    ``addresses_resolve``, and again each time, since a name can be
    pointed elsewhere after it was accepted.

    Args:
        target: What the owner gave.

    Returns:
        The address, taken apart.

    Raises:
        RingError: When it is not ``https``, names no host, carries a
            login, or is longer than an address should be.

    Example:
        >>> address_check("https://example.org/hooks/sol").hostname
        'example.org'
    """
    if len(target) > TARGET_CHARACTERS_MAX or any(each.isspace() for each in target):
        raise RingError("That is not a web address.")
    parts: SplitResult = urlsplit(target)
    if parts.scheme != "https":
        raise RingError("A web ring is sent to an https address only.")
    if not parts.hostname or parts.username is not None or parts.password is not None:
        raise RingError("That is not a web address a ring can be sent to.")
    try:
        _ = parts.port
    except ValueError as error:
        raise RingError("That web address has a port that is not one.") from error
    return parts


class _PinnedConnection(http.client.HTTPSConnection):
    """An HTTPS connection made to one address that was checked, under the host's own name.

    The certificate is verified against the host name, and the name is
    not resolved a second time, so the address that was judged public
    is the one that is called.

    Attributes:
        pinned: The address to connect to.
    """

    def __init__(self, host: str, port: int, pinned: str) -> None:
        """Remember the address to connect to.

        Args:
            host: The host name, for the certificate and the request.
            port: The port.
            pinned: The address the name was resolved to and checked.
        """
        super().__init__(host, port, timeout=WEB_TIMEOUT_SECONDS, context=ssl.create_default_context())
        self.pinned: str = pinned

    def connect(self) -> None:  # noqa: D102 - the base class's, with one address in place of a lookup
        raw: socket.socket = socket.create_connection((self.pinned, self.port), WEB_TIMEOUT_SECONDS)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)  # type: ignore[attr-defined]  # noqa: E501 - http.client keeps its context here


def webRing_send(target: str, body: bytes) -> None:
    """POST one ring to a web address. Blocks, so call it from a worker thread.

    Args:
        target: The ``https`` address.
        body: The JSON to send.

    Raises:
        RingError: When the address is not one a ring may be sent to,
            or what answers is not a success. A redirect is not
            followed and counts as not a success.
        OSError: When it cannot be reached, or TLS fails.

    Example:
        >>> try:
        ...     webRing_send("https://127.0.0.1/hook", b"{}")
        ... except RingError as error:
        ...     print(error)
        A web ring is sent to a public address only.
    """
    parts: SplitResult = address_check(target)
    host: str = parts.hostname or ""
    port: int = parts.port or WEB_PORT_DEFAULT
    pinned: str = addresses_resolve(host, port)[0]
    path: str = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    connection = _PinnedConnection(host, port, pinned)
    try:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": f"musings-ring/{__version__}",
        }
        connection.request("POST", path, body=body, headers=headers)
        answer: http.client.HTTPResponse = connection.getresponse()
        answer.read(1024)
        if not 200 <= answer.status < 300:
            raise RingError(f"The web address answered {answer.status}.")
    finally:
        connection.close()


def emailRing_build(ring: Ring, message: Message, sender: str) -> EmailMessage:
    """Build the email one ring is.

    Args:
        ring: The ring; its target is who the email goes to.
        message: The line that named the agent.
        sender: The address the server writes from.

    Returns:
        An email saying who was named, where and by whom, with the line.

    Example:
        >>> said = Message(
        ...     messageId="1", content="@sol the proofs are in", author="reza",
        ...     createdAt=datetime(2027, 1, 1, tzinfo=timezone.utc), room="council", org="reza",
        ... )
        >>> email = emailRing_build(Ring("reza", "sol", "email", "sol@example.org"), said, "m@example.org")
        >>> email["Subject"], email["To"]
        ('musings: sol is named in reza/council by reza', 'sol@example.org')
    """
    email = EmailMessage()
    email["From"] = sender
    email["To"] = ring.target
    email["Subject"] = f"musings: {ring.agent} is named in {message.org}/{message.room} by {message.author}"
    email["Date"] = formatdate(localtime=True)
    email["Message-ID"] = make_msgid(domain="musings")
    email["Auto-Submitted"] = "auto-generated"
    email.set_content(
        f"{ring.agent} is named in the room {message.org}/{message.room} by {message.author}:\n\n"
        f"{message.content[:LINE_CHARACTERS_MAX]}\n\n"
        f"This is a ring the owner of the organisation {ring.org} set on a musings server. "
        "The owner can turn it off in the room with /ring.\n"
    )
    return email


def webRing_build(ring: Ring, message: Message) -> bytes:
    """Build the JSON one web ring carries.

    Args:
        ring: The ring.
        message: The line that named the agent.

    Returns:
        The agent named, where and by whom, the line, and its place in
        the room, as UTF-8 JSON.

    Example:
        >>> said = Message(
        ...     messageId="1", content="@sol go", author="reza", seq=7,
        ...     createdAt=datetime(2027, 1, 1, tzinfo=timezone.utc), room="council", org="reza",
        ... )
        >>> json.loads(webRing_build(Ring("reza", "sol", "web", "https://example.org/"), said))["room"]
        'council'
    """
    return json.dumps(
        {
            "event": "named",
            "agent": ring.agent,
            "org": message.org,
            "room": message.room,
            "author": message.author,
            "content": message.content[:LINE_CHARACTERS_MAX],
            "message_id": message.messageId,
            "seq": message.seq,
            "at": message.createdAt.isoformat(),
        }
    ).encode()


def _now_get() -> datetime:
    """Give the time an outcome is recorded at.

    Returns:
        The present moment, in UTC.
    """
    return datetime.now(timezone.utc)


class OrgRings:
    """The rings of every organisation.

    Attributes:
        orgsDirectory: The folder that holds one folder for each
            organisation, or None to keep the rings in memory only.
        smtp: How to send an email ring, or None when the server has no
            mail settings, in which case an email ring cannot be set.
        intervalSeconds: Least time between two sendings of one ring.
        dailyMax: The most rings one organisation may have sent in a day.
        rings: The rings, by organisation, then by agent and kind.
        sendEmail: Sends one email, blocking. Replaced in tests.
        sendWeb: Sends one web ring, blocking. Replaced in tests.

    Example:
        >>> rings = OrgRings()
        >>> rings.ring_set("reza", "sol", "web", "https://example.org/hooks/sol").target_mask()
        'https://example.org/…'
        >>> [(each.agent, each.kind) for each in rings.rings_list("reza")]
        [('sol', 'web')]
    """

    def __init__(
        self,
        orgsDirectory: Path | None = None,
        smtp: SmtpConfig | None = None,
        intervalSeconds: float = 60.0,
        dailyMax: int = 200,
    ) -> None:
        """Start with no rings, or with those kept under a directory.

        Args:
            orgsDirectory: The folder that holds one folder for each
                organisation; None keeps the rings in memory only.
            smtp: The mail settings, whose recipients are not used.
            intervalSeconds: Least time between two sendings of one ring.
            dailyMax: The most rings one organisation may have sent in a day.
        """
        self.orgsDirectory: Path | None = orgsDirectory
        self.smtp: SmtpConfig | None = smtp
        self.intervalSeconds: float = intervalSeconds
        self.dailyMax: int = dailyMax
        self.rings: dict[str, dict[tuple[str, RingKind], Ring]] = {}
        self.sendEmail: Callable[[EmailMessage], None] = self._email_send
        self.sendWeb: Callable[[str, bytes], None] = webRing_send
        self.tasks: set[asyncio.Task[RingOutcome]] = set()
        self._sentToday: dict[str, tuple[int, int]] = {}
        if orgsDirectory is not None:
            self._rings_load(orgsDirectory)

    def rings_open(self, orgsDirectory: Path) -> int:
        """Keep the rings under a directory from now on, and read those it holds.

        Called once at start-up, as the rooms are opened.

        Args:
            orgsDirectory: The folder that holds one folder for each organisation.

        Returns:
            How many rings were found.

        Example:
            >>> import tempfile
            >>> OrgRings().rings_open(Path(tempfile.mkdtemp()))
            0
        """
        self.orgsDirectory = orgsDirectory
        self.rings = {}
        self._rings_load(orgsDirectory)
        return sum(len(held) for held in self.rings.values())

    def _rings_load(self, orgsDirectory: Path) -> None:
        """Read the rings each organisation's folder holds.

        A file that cannot be read is logged and left alone: its
        organisation has no rings until the owner sets one again.

        Args:
            orgsDirectory: The folder that holds the organisations.
        """
        if not orgsDirectory.is_dir():
            return
        for folder in sorted(each for each in orgsDirectory.iterdir() if each.is_dir()):
            path: Path = folder / RINGS_FILE_NAME
            if not path.is_file():
                continue
            try:
                kept = json.loads(path.read_text(encoding="utf-8"))
                self.rings[folder.name] = {
                    (str(each["agent"]), each["kind"]): Ring(
                        folder.name, str(each["agent"]), each["kind"], str(each["target"])
                    )
                    for each in kept
                    if each.get("kind") in ("email", "web")
                }
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                LOGGER.warning("rings: %s not read: %s", path, type(error).__name__)

    def _rings_save(self, org: str) -> None:
        """Write one organisation's rings, replacing the file whole, readable by its owner only.

        Args:
            org: The organisation.
        """
        if self.orgsDirectory is None:
            return
        folder: Path = self.orgsDirectory / org
        path: Path = folder / RINGS_FILE_NAME
        held: list[dict[str, str]] = [
            {"agent": ring.agent, "kind": ring.kind, "target": ring.target}
            for ring in self.rings_list(org)
        ]
        if not held:
            path.unlink(missing_ok=True)
            return
        folder.mkdir(parents=True, exist_ok=True)
        scratch: Path = folder / (RINGS_FILE_NAME + ".tmp")
        descriptor: int = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(held, handle, indent=2)
        os.replace(scratch, path)

    def rings_list(self, org: str) -> list[Ring]:
        """List an organisation's rings.

        Args:
            org: The organisation.

        Returns:
            Its rings, by agent and then by kind. Empty when it has none.

        Example:
            >>> OrgRings().rings_list("reza")
            []
        """
        return sorted(self.rings.get(org, {}).values(), key=lambda ring: (ring.agent, ring.kind))

    def ring_set(self, org: str, agent: str, kind: RingKind, target: str) -> Ring:
        """Set the ring of one kind for one agent, in place of the one it had.

        Args:
            org: The organisation.
            agent: Who it calls.
            kind: ``email`` or ``web``.
            target: The email address, or the ``https`` address.

        Returns:
            The ring as kept.

        Raises:
            RingError: When the target is not one a ring can be sent
                to, an email ring is asked of a server with no mail
                settings, or the organisation has as many rings as it may.

        Example:
            >>> try:
            ...     OrgRings().ring_set("reza", "sol", "email", "sol@example.org")
            ... except RingError as error:
            ...     print(error)
            This server has no mail settings, so it cannot send an email ring.
        """
        if kind == "email":
            if self.smtp is None:
                raise RingError("This server has no mail settings, so it cannot send an email ring.")
            target = email_check(target)
        else:
            address_check(target)
        held: dict[tuple[str, RingKind], Ring] = self.rings.setdefault(org, {})
        if (agent, kind) not in held and len(held) >= RINGS_PER_ORG_MAX:
            raise RingError(f"An organisation has at most {RINGS_PER_ORG_MAX} rings.")
        ring = Ring(org, agent, kind, target)
        held[agent, kind] = ring
        self._rings_save(org)
        return ring

    def ring_drop(self, org: str, agent: str, kind: RingKind | None = None) -> list[Ring]:
        """Take away an agent's rings, of one kind or of both.

        Args:
            org: The organisation.
            agent: Whose rings.
            kind: The kind to take away, or None for both.

        Returns:
            The rings taken away. Empty when there was none.

        Example:
            >>> rings = OrgRings()
            >>> _ = rings.ring_set("reza", "sol", "web", "https://example.org/")
            >>> [each.kind for each in rings.ring_drop("reza", "sol")]
            ['web']
        """
        held: dict[tuple[str, RingKind], Ring] = self.rings.get(org, {})
        gone: list[Ring] = [
            held.pop(key) for key in list(held) if key[0] == agent and kind in (None, key[1])
        ]
        if gone:
            self._rings_save(org)
        return gone

    def _email_send(self, email: EmailMessage) -> None:
        """Send one email through the server's mail settings. Blocks.

        Args:
            email: The email.

        Raises:
            RingError: When the server has no mail settings.
        """
        if self.smtp is None:
            raise RingError("This server has no mail settings.")
        email_send(self.smtp, email)

    def _day_count(self, org: str, now: float) -> bool:
        """Count one ring against an organisation's day, if the day has room.

        Args:
            org: The organisation.
            now: The present, in seconds since the epoch.

        Returns:
            True when the ring may be sent and was counted; False when
            the organisation has sent as many today as it may.
        """
        day: int = int(now // SECONDS_PER_DAY)
        counted: tuple[int, int] = self._sentToday.get(org, (day, 0))
        sent: int = counted[1] if counted[0] == day else 0
        if sent >= self.dailyMax:
            return False
        self._sentToday[org] = (day, sent + 1)
        return True

    def rings_choose(
        self, message: Message, mayRead: Callable[[str], bool]
    ) -> list[Ring]:
        """Choose the rings a line calls for.

        Args:
            message: The line just stored, which says its room and organisation.
            mayRead: Says whether an agent, by name, may be in that room.

        Returns:
            The rings of each agent the line names, or of every agent
            when it names ``all``, leaving out the one who wrote it and
            any who may not be in the room.

        Example:
            >>> rings = OrgRings()
            >>> _ = rings.ring_set("reza", "sol", "web", "https://example.org/")
            >>> said = Message(
            ...     messageId="1", content="@all look", author="reza",
            ...     createdAt=datetime(2027, 1, 1, tzinfo=timezone.utc), room="council", org="reza",
            ... )
            >>> [each.agent for each in rings.rings_choose(said, lambda agent: True)]
            ['sol']
        """
        held: list[Ring] = self.rings_list(message.org)
        if not held:
            return []
        named: set[str] = names_find(message.content)
        author: str = message.author.strip().casefold()
        return [
            ring
            for ring in held
            if (ring.agent.casefold() in named or EVERYONE_NAME in named)
            and ring.agent.casefold() != author
            and mayRead(ring.agent)
        ]

    def message_notice(self, message: Message, mayRead: Callable[[str], bool]) -> int:
        """Schedule the rings a line calls for.

        Returns at once: posting never waits on a mail server or on
        someone's web address. Must be called from inside a running
        event loop.

        Args:
            message: The line just stored.
            mayRead: Says whether an agent, by name, may be in the line's room.

        Returns:
            How many rings were scheduled. A ring already waiting its
            turn is not scheduled twice.
        """
        scheduled: int = 0
        for ring in self.rings_choose(message, mayRead):
            if ring.isWaiting:
                continue
            ring.isWaiting = True
            task: asyncio.Task[RingOutcome] = asyncio.get_running_loop().create_task(
                self.ring_run(ring, message)
            )
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            scheduled += 1
        return scheduled

    async def ring_run(self, ring: Ring, message: Message, isTest: bool = False) -> RingOutcome:
        """Wait out the spacing of one ring, then send it.

        A failed sending is logged and not tried again: the line is
        still in the room, and the next line that names the agent
        rings again.

        Args:
            ring: The ring.
            message: The line that called for it.
            isTest: Send at once, without the spacing, as the owner's
                own trial of a ring is.

        Returns:
            How the sending went.
        """
        loop = asyncio.get_running_loop()
        if not isTest and ring.lastSent is not None:
            await asyncio.sleep(max(0.0, ring.lastSent + self.intervalSeconds - loop.time()))
        ring.isWaiting = False
        ring.lastSent = loop.time()
        if not self._day_count(ring.org, _now_get().timestamp()):
            LOGGER.warning("rings: %s has sent its %d for the day", ring.org, self.dailyMax)
            ring.last = RingOutcome(at=_now_get(), failure="DailyLimit")
            return ring.last
        try:
            if ring.kind == "email":
                sender: str = self.smtp.sender if self.smtp is not None else ""
                await asyncio.to_thread(self.sendEmail, emailRing_build(ring, message, sender))
            else:
                await asyncio.to_thread(self.sendWeb, ring.target, webRing_build(ring, message))
        except Exception as error:  # a ring must never disturb the service
            LOGGER.warning(
                "rings: %s ring for %s of %s not sent: %s",
                ring.kind, ring.agent, ring.org, type(error).__name__,
            )  # fmt: skip
            ring.last = RingOutcome(at=_now_get(), failure=type(error).__qualname__)
            return ring.last
        LOGGER.info("rings: %s ring sent for %s of %s", ring.kind, ring.agent, ring.org)
        ring.last = RingOutcome(at=_now_get())
        return ring.last


ORG_RINGS = OrgRings()


def org_rings_get() -> OrgRings:
    """Return the process-wide rings (FastAPI dependency).

    They start in memory and empty. The server gives them a directory
    and its mail settings at start-up.

    Returns:
        The shared rings.
    """
    return ORG_RINGS


def lineRinger_get(
    rings: OrgRings = Depends(org_rings_get),
    pairing: PairingStore = Depends(pairing_store_get),
) -> LineRinger:
    """Give a route what it calls with a line it has stored (FastAPI dependency).

    Args:
        rings: The rings.
        pairing: The grants, which say where an agent may be.

    Returns:
        A call that schedules the rings a line calls for and returns at
        once. An agent the organisation has admitted is rung only for a
        room it may be in.

    Example:
        >>> callable(lineRinger_get(OrgRings(), PairingStore()))
        True
    """

    def line_ring(message: Message) -> None:
        """Schedule the rings of one line.

        Args:
            message: The line just stored.
        """
        rings.message_notice(
            message, lambda agent: pairing.agent_checkMayRead(agent, message.org, message.room)
        )

    return line_ring
