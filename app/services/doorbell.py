"""Email doorbell for the information inbox.

Some readers of the inbox cannot poll it cheaply but are woken by new
mail. The doorbell sends such readers a fixed email, ``check
/messages``, when a message is posted. The email carries nothing from
the message, neither text nor author: a reader fetches the inbox
itself.

Which messages ring:
    - with ``all`` (the default), every one, to every listed address. It
      is a broadcast, and each reader decides from the inbox whether it
      is concerned;
    - with ``mention``, only one whose content holds ``@<name>``, and
      never one whose author is that name.

Rings are spaced at least ``intervalSeconds`` apart. A message that
arrives inside that window is not dropped: one ring is sent when the
window closes, however many messages arrived in it. Only one email is
being sent at any moment.

A ring says nothing but "look at the inbox", so one ring tells a
reader as much as a thousand. When IMAP settings name a mailbox the
rings land in, each ring that is sent is followed by a cleanup that
deletes every older ring from it and leaves the newest. A reader that
looks at the mailbox only now and then still finds a ring; the mailbox
never holds more than one. A mail filter cannot do this: it fires on
arrival and would take away the ring a reader has yet to see. Without
IMAP settings the rings are left where they land, exactly as before.

Key components:
    - Doorbell: decides whether a message rings, spaces the rings, and
      has the older ones cleared.
    - SmtpMailer: sends the fixed email over verified TLS.
    - ImapRingCleaner: keeps only the newest ring, over IMAP over SSL.
    - doorbell_get: FastAPI dependency returning the shared doorbell.

Typical usage:
    doorbell = Doorbell(send=mailer.ring_send)
    doorbell.message_notice(message)  # from inside the event loop

Dependencies:
    Standard library only, plus the service settings. The state lives in
    process memory: a ring still waiting when the server stops is lost,
    as is the inbox itself.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from functools import lru_cache

from app.core.config import DoorbellConfigError, ImapConfig, SmtpConfig, settings_get
from app.models.message import Message

LOGGER = logging.getLogger(__name__)

RING_TEXT: str = "check /messages"
SMTP_IMPLICIT_TLS_PORT: int = 465
SMTP_TIMEOUT_SECONDS: float = 15.0
IMAP_TIMEOUT_SECONDS: float = 15.0
IMAP_BATCH_SIZE: int = 200
TRASH_LINE_PATTERN: re.Pattern[str] = re.compile(
    r'^\((?=[^)]*\\Trash\b)[^)]*\) (?:"[^"]*"|NIL) (.+)$'
)
RING_STAMP_PATTERN: re.Pattern[str] = re.compile(
    r"^check /messages \[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z)\]"
)


def subject_build(sentAt: datetime | None = None) -> str:
    """Build a doorbell subject that no other ring shares.

    Mail readers group messages with the same subject into one thread,
    and a trigger on new mail may fire once for a thread and not again
    for what is added to it: one assistant woke for the first ring and
    ignored the three that followed a minute apart. The time makes each
    subject its own thread. It still begins with ``RING_TEXT``, so a
    filter should match the start of the subject, not the whole of it.
    The subject says when the bell rang and nothing about the message.

    Args:
        sentAt: The moment of the ring; None means now. A naive value
            is taken as UTC.

    Returns:
        ``RING_TEXT``, a space, and the UTC time to the second in
        square brackets.

    Example:
        >>> subject_build(datetime(2026, 12, 27, 16, 23, 1, tzinfo=timezone.utc))
        'check /messages [2026-12-27 16:23:01Z]'
    """
    moment: datetime = sentAt if sentAt is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    stamp: str = moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    return f"{RING_TEXT} [{stamp}]"


def subject_time_parse(subject: str) -> datetime | None:
    """Read the moment a ring was rung out of its subject.

    The stamp ``subject_build`` puts in the subject is what tells a
    ring from any other mail and dates it, so the cleaner needs no
    cooperation from the mailbox beyond the subject itself.

    Args:
        subject: A message subject. A ring's subject *starts* with the
            stamp; a subject that merely quotes one, a reply say, is
            not a ring and does not parse.

    Returns:
        The stamped moment in UTC, or None when the subject is not a
        ring's.

    Example:
        >>> subject_time_parse("check /messages [2026-12-27 16:23:01Z]")
        datetime.datetime(2026, 12, 27, 16, 23, 1, tzinfo=datetime.timezone.utc)
        >>> subject_time_parse("check /messages") is None
        True
        >>> subject_time_parse("Re: check /messages [2026-12-27 16:23:01Z]") is None
        True
    """
    match: re.Match[str] | None = RING_STAMP_PATTERN.match(subject)
    if match is None:
        return None
    return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%SZ").replace(tzinfo=timezone.utc)


def email_send(config: SmtpConfig, email: EmailMessage) -> None:
    """Send one email through an SMTP server. Blocks, so call it from a worker thread.

    Port 465 is spoken as TLS from the start; any other port must offer
    STARTTLS. The server certificate is verified in both cases, and
    nothing, the password included, is sent over an unencrypted link.

    Args:
        config: The server, and the login if it asks for one.
        email: The email, with its own sender and recipients.

    Raises:
        OSError: The server is unreachable, or TLS fails.
        smtplib.SMTPException: The server refuses the login or the
            message, or offers no STARTTLS.
    """
    context: ssl.SSLContext = ssl.create_default_context()
    connection: smtplib.SMTP
    if config.port == SMTP_IMPLICIT_TLS_PORT:
        connection = smtplib.SMTP_SSL(
            config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS, context=context
        )
    else:
        connection = smtplib.SMTP(config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS)
    with connection:
        if config.port != SMTP_IMPLICIT_TLS_PORT:
            connection.starttls(context=context)
        if config.user is not None:
            connection.login(config.user, config.password or "")
        connection.send_message(email)


@dataclass(frozen=True)
class SmtpMailer:
    """Send the doorbell email.

    Port 465 is spoken as TLS from the start; any other port must offer
    STARTTLS. The server certificate is verified in both cases, and
    nothing, the password included, is sent over an unencrypted link.

    Attributes:
        config: Where to send, from whom, and through which server.
    """

    config: SmtpConfig

    def email_build(self, sentAt: datetime | None = None) -> EmailMessage:
        """Build the doorbell email.

        Args:
            sentAt: The moment to stamp the subject with; None means now.

        Returns:
            A message whose body is ``RING_TEXT`` and whose subject is
            ``RING_TEXT`` followed by the time, as ``subject_build`` gives it.

        Example:
            >>> config = SmtpConfig(("a@example.org",), "b@example.org", "smtp.example.org", 587)
            >>> when = datetime(2026, 12, 27, 16, 23, 1, tzinfo=timezone.utc)
            >>> SmtpMailer(config).email_build(when)["Subject"]
            'check /messages [2026-12-27 16:23:01Z]'
        """
        email = EmailMessage()
        email["From"] = self.config.sender
        email["To"] = ", ".join(self.config.recipients)
        email["Subject"] = subject_build(sentAt)
        email["Date"] = formatdate(localtime=True)
        email["Message-ID"] = make_msgid(domain="musings")
        email["Auto-Submitted"] = "auto-generated"
        email.set_content(f"{RING_TEXT}\n")
        return email

    def ring_send(self) -> None:
        """Send one ring. Blocks, so call it from a worker thread.

        Raises:
            OSError: The server is unreachable, or TLS fails.
            smtplib.SMTPException: The server refuses the login or the
                message, or offers no STARTTLS.
        """
        email_send(self.config, self.email_build())


@dataclass(frozen=True)
class RingFound:
    """One ring found in the mailbox.

    Attributes:
        number: The mail's number in the selected mailbox.
        rungAt: The moment stamped in its subject.
    """

    number: bytes
    rungAt: datetime


@dataclass(frozen=True)
class ImapRingCleaner:
    """Keep only the newest ring in the mailbox the rings land in.

    A ring says nothing but "look at the inbox", so one ring tells a
    reader as much as a thousand. The newest is always left in place:
    a reader that looks at the mailbox once an hour still finds it.

    The connection is IMAP over SSL with the server certificate
    verified, and the login travels only inside it. A mail counts as a
    ring by its subject alone: the stamp ``subject_build`` put at its
    start says it is one and when it rang. Where the server names a
    trash mailbox (Gmail does), the older rings are moved there, since
    a plain delete on such a server only takes the mail out of the
    inbox and keeps it in the archive.

    Attributes:
        config: Which mailbox, and how to log in to it.
    """

    config: ImapConfig

    def ringsOlder_delete(self) -> int:
        """Delete every ring but the newest. Blocks.

        Returns:
            How many rings were deleted; 0 when the mailbox holds one
            ring or none.

        Raises:
            OSError: The server is unreachable, or TLS fails.
            imaplib.IMAP4.error: The server refuses the login or a
                command.
        """
        context: ssl.SSLContext = ssl.create_default_context()
        connection = imaplib.IMAP4_SSL(
            self.config.host,
            self.config.port,
            ssl_context=context,
            timeout=IMAP_TIMEOUT_SECONDS,
        )
        try:
            connection.login(self.config.user, self.config.password or "")
            trash: str | None = trashMailbox_find(connection)
            connection.select(self.config.mailbox)
            rings: list[RingFound] = self.rings_find(connection)
            if len(rings) < 2:
                return 0
            newest: RingFound = max(rings, key=lambda ring: ring.rungAt)
            older: list[bytes] = [ring.number for ring in rings if ring is not newest]
            for start in range(0, len(older), IMAP_BATCH_SIZE):
                numbers: str = b",".join(older[start : start + IMAP_BATCH_SIZE]).decode("ascii")
                if trash is not None:
                    connection.copy(numbers, trash)
                connection.store(numbers, "+FLAGS", "\\Deleted")
            connection.expunge()
            return len(older)
        finally:
            try:
                connection.logout()
            except Exception:  # the work is done; a refused goodbye is not a failure
                pass

    def rings_find(self, connection: imaplib.IMAP4_SSL) -> list[RingFound]:
        """Find every ring in the selected mailbox.

        The server's subject search is a substring match, so it can
        hand back mail that merely quotes a ring; the stamp is checked
        again here, in full, before anything is counted as a ring.

        Args:
            connection: A logged-in IMAP connection with the mailbox
                selected.

        Returns:
            The rings, in the order the server lists them. Empty when
            there are none or the search is refused.
        """
        status, data = connection.search(None, "SUBJECT", f'"{RING_TEXT}"')
        if status != "OK" or not data or data[0] is None:
            return []
        candidates: list[bytes] = data[0].split()
        rings: list[RingFound] = []
        for start in range(0, len(candidates), IMAP_BATCH_SIZE):
            numbers: str = b",".join(candidates[start : start + IMAP_BATCH_SIZE]).decode("ascii")
            status, fetched = connection.fetch(numbers, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
            if status != "OK":
                continue
            for number, subject in fetchSubjects_get(fetched):
                rungAt: datetime | None = subject_time_parse(subject)
                if rungAt is not None:
                    rings.append(RingFound(number=number, rungAt=rungAt))
        return rings


def trashMailbox_find(connection: imaplib.IMAP4_SSL) -> str | None:
    """Find the mailbox the server marks as its trash.

    Servers that follow RFC 6154 mark one mailbox with the ``\\Trash``
    attribute in their mailbox list. The name is whatever the server
    calls it, which on Gmail depends on the account's language, so it
    is read from the list and never assumed.

    Args:
        connection: A logged-in IMAP connection.

    Returns:
        The trash mailbox's name, quoted for use in a command, or None
        when the server marks none or refuses the list.
    """
    status, lines = connection.list()
    if status != "OK":
        return None
    for line in lines:
        if not isinstance(line, bytes):
            continue
        match: re.Match[str] | None = TRASH_LINE_PATTERN.match(line.decode("utf-8", "replace"))
        if match is not None:
            return '"' + match.group(1).strip('"') + '"'
    return None


def fetchSubjects_get(fetched: list[object]) -> list[tuple[bytes, str]]:
    """Pull each mail's number and subject out of an IMAP header fetch.

    A header fetch answers with a mix of tuples (a mail's opening line,
    which starts with its number, and its header bytes) and stray
    closing markers.

    Args:
        fetched: The data list of an IMAP ``fetch`` of subject headers,
            for one mail or many.

    Returns:
        One (number, subject) pair per mail that came back, in the
        server's order.

    Example:
        >>> data = [(b"7 (BODY[] {40}", b"Subject: check /messages [2026-12-27 16:23:01Z]\\r\\n"), b")"]
        >>> fetchSubjects_get(data)
        [(b'7', 'check /messages [2026-12-27 16:23:01Z]')]
        >>> fetchSubjects_get([b")"])
        []
    """
    pairs: list[tuple[bytes, str]] = []
    for part in fetched:
        if not (isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes)):
            continue
        opening: bytes = part[0] if isinstance(part[0], bytes) else b""
        number: bytes = opening.split(b" ", 1)[0]
        if number.isdigit():
            pairs.append((number, fetchSubject_get([part])))
    return pairs


def fetchSubject_get(fetched: list[object]) -> str:
    """Pull the subject line out of an IMAP header fetch.

    A header fetch answers with a mix of tuples (the message's opening
    line and its header bytes) and stray closing markers; the header
    bytes are what holds the subject.

    Args:
        fetched: The data list of an IMAP ``fetch`` of header fields.

    Returns:
        The subject's text, or an empty string when no header bytes
        came back.

    Example:
        >>> data = [(b"1 (BODY[] {40}", b"Subject: check /messages [2026-12-27 16:23:01Z]\\r\\n"), b")"]
        >>> fetchSubject_get(data)
        'check /messages [2026-12-27 16:23:01Z]'
        >>> fetchSubject_get([b")"])
        ''
    """
    header: bytes = b"".join(
        part[1]
        for part in fetched
        if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes)
    )
    match: re.Match[str] | None = re.search(
        r"^Subject:[ \t]*(.*)$", header.decode("utf-8", errors="replace"), re.MULTILINE
    )
    return match.group(1).strip() if match is not None else ""


@dataclass(frozen=True)
class RingOutcome:
    """How the last attempt to send a ring went.

    Attributes:
        at: When the attempt ended.
        failure: The kind of error that stopped it, as a class name; None
            when the ring was sent. Only the name is kept: the text of a
            mail server's error may quote the account it refused.

    Example:
        >>> RingOutcome(at=datetime(2026, 12, 30, tzinfo=timezone.utc)).failure is None
        True
    """

    at: datetime
    failure: str | None = None


@dataclass(frozen=True)
class ClearOutcome:
    """How the last attempt to clear older rings from the mailbox went.

    Attributes:
        at: When the attempt ended.
        deleted: How many rings it took out; 0 when it failed or found
            nothing older than the newest.
        failure: The kind of error that stopped it, as a class name; None
            when the mailbox was read and cleared.

    Example:
        >>> ClearOutcome(at=datetime(2026, 12, 30, tzinfo=timezone.utc), deleted=189).deleted
        189
    """

    at: datetime
    deleted: int = 0
    failure: str | None = None


@dataclass
class Doorbell:
    """Ring the readers when a message is posted.

    The ring is a broadcast: every message rings, and each reader that is
    woken fetches the inbox and decides for itself whether it is
    concerned. The narrower mention mode rings only for ``@name``.

    Attributes:
        send: Sends one ring, blocking; None switches the doorbell off.
        clean: Deletes every ring but the newest from the mailbox the
            rings land in, blocking, and returns how many went; None
            leaves the rings where they land.
        name: In mention mode, the reader's author name and what
            ``@name`` matches. Not used when every message rings.
        ringAll: Ring for every message, whoever wrote it.
        intervalSeconds: Least time between the starts of two rings.
        rung: How the last ring went; None before the first since the
            server started.
        cleared: How the last clearing of older rings went; None before
            the first since the server started.
        clearedTotal: How many older rings have been taken out of the
            mailbox since the server started.
    """

    send: Callable[[], None] | None = None
    clean: Callable[[], int] | None = None
    name: str | None = None
    ringAll: bool = True
    intervalSeconds: float = 60.0
    sending: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    lastRing: float | None = field(default=None, init=False)
    isWaiting: bool = field(default=False, init=False)
    tasks: set[asyncio.Task[None]] = field(default_factory=set, init=False)
    rung: RingOutcome | None = field(default=None, init=False)
    cleared: ClearOutcome | None = field(default=None, init=False)
    clearedTotal: int = field(default=0, init=False)

    def message_rings(self, message: Message) -> bool:
        """Report whether a message is one to ring for.

        In mention mode the author is whatever the poster wrote, so
        skipping the reader's own messages spares a reader that signs its
        name; it is not access control.

        Args:
            message: A stored message.

        Returns:
            True for every message when ``ringAll`` is set. Otherwise
            True when the message mentions ``@name`` and was not written
            by ``name``; False when no name is set.

        Example:
            >>> from datetime import datetime, timezone
            >>> now = datetime.now(timezone.utc)
            >>> hello = Message(messageId="1", content="hi @Dot.", author="me", createdAt=now)
            >>> Doorbell().message_rings(hello)
            True
            >>> Doorbell(name="instinct", ringAll=False).message_rings(hello)
            False
        """
        if self.ringAll:
            return True
        if not self.name or message.author.strip().casefold() == self.name.casefold():
            return False
        mention: str = rf"(?<![\w.@-])@{re.escape(self.name)}(?![\w-])"
        return re.search(mention, message.content, re.IGNORECASE) is not None

    def message_notice(self, message: Message) -> None:
        """Schedule a ring for a message, if it calls for one.

        Returns at once: posting never waits on the mail server. Must be
        called from inside a running event loop.

        Args:
            message: The message just stored.
        """
        if self.send is None or self.isWaiting or not self.message_rings(message):
            return
        self.isWaiting = True
        task: asyncio.Task[None] = asyncio.get_running_loop().create_task(self.ring_run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def ring_run(self) -> None:
        """Wait out the spacing window, then send one ring.

        A failed send is logged and not retried: the message is still in
        the inbox, and the next one that rings tries again.
        """
        loop = asyncio.get_running_loop()
        if self.lastRing is not None:
            await asyncio.sleep(max(0.0, self.lastRing + self.intervalSeconds - loop.time()))
        # A message posted from here on may arrive after the reader has
        # already looked, so it must be able to schedule the next ring.
        self.isWaiting = False
        # One send at a time: a mail server slower than the spacing would
        # otherwise have rings pile up on it, worst of all when it is down.
        async with self.sending:
            self.lastRing = loop.time()
            try:
                await asyncio.to_thread(self.send)
            except Exception as error:  # a ring must never disturb the service
                LOGGER.warning("doorbell: email not sent: %s: %s", type(error).__name__, error)
                self.rung = RingOutcome(at=_now_get(), failure=type(error).__qualname__)
                return
            LOGGER.info("doorbell: email sent")
            self.rung = RingOutcome(at=_now_get())
            await self.ringsOlder_clear()

    async def ringsOlder_clear(self) -> None:
        """Clear every ring but the newest, when a cleaner is set.

        Runs inside the ring's own turn, so it is spaced as the rings
        are and never overlaps another. A failed cleanup is logged and
        not retried: the next ring clears what this one left.
        """
        if self.clean is None:
            return
        try:
            deleted: int = await asyncio.to_thread(self.clean)
        except Exception as error:  # a cleanup must never disturb the service
            LOGGER.warning("doorbell: rings not cleared: %s: %s", type(error).__name__, error)
            self.cleared = ClearOutcome(at=_now_get(), failure=type(error).__qualname__)
            return
        self.cleared = ClearOutcome(at=_now_get(), deleted=deleted)
        self.clearedTotal += deleted
        if deleted:
            LOGGER.info("doorbell: cleared %d older ring(s)", deleted)


def _now_get() -> datetime:
    """Give the time an outcome is recorded at.

    Returns:
        The present moment, in UTC.
    """
    return datetime.now(timezone.utc)


def doorbell_build() -> Doorbell:
    """Build the doorbell the settings describe.

    Returns:
        A working doorbell, or a switched-off one when no recipient is
        configured or the mail settings are incomplete.
    """
    settings = settings_get()
    try:
        config: SmtpConfig | None = settings.doorbellSmtp_config()
        imapConfig: ImapConfig | None = settings.doorbellImap_config()
    except DoorbellConfigError as error:
        LOGGER.warning("doorbell: off: %s", error)
        return Doorbell()
    if config is None:
        return Doorbell()
    cleaner: ImapRingCleaner | None = (
        ImapRingCleaner(imapConfig) if imapConfig is not None else None
    )
    return Doorbell(
        send=SmtpMailer(config).ring_send,
        clean=cleaner.ringsOlder_delete if cleaner is not None else None,
        name=settings.doorbellName,
        ringAll=settings.doorbellOn == "all",
        intervalSeconds=settings.doorbellIntervalSeconds,
    )


@lru_cache
def doorbell_get() -> Doorbell:
    """Return the process-wide doorbell (FastAPI dependency).

    Returns:
        The shared doorbell.
    """
    return doorbell_build()
