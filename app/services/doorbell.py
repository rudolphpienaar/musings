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

A ring is *processed* once the inbox has been fetched after the ring
was sent: the reader the ring woke has seen what it announced. When
IMAP settings name a mailbox the rings land in, processed rings are
deleted from it, on the same spacing discipline as the rings
themselves. A mail filter cannot do this: it fires on arrival, before
the reader has seen anything. Without IMAP settings the rings are
left where they land, exactly as before.

Key components:
    - Doorbell: decides whether a message rings, spaces the rings, and
      retires the processed ones.
    - SmtpMailer: sends the fixed email over verified TLS.
    - ImapRingCleaner: deletes processed rings over IMAP over SSL.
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
    return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )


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
        context: ssl.SSLContext = ssl.create_default_context()
        config: SmtpConfig = self.config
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
            connection.send_message(self.email_build())


@dataclass(frozen=True)
class ImapRingCleaner:
    """Delete processed rings from the mailbox they landed in.

    The connection is IMAP over SSL with the server certificate
    verified, and the login travels only inside it. A message counts
    as a ring by its subject: the stamp ``subject_build`` put there
    says it is one and when it rang, and only rings stamped at or
    before the processed moment are deleted, so a ring whose reader
    has not fetched the inbox yet is never taken away early.

    Attributes:
        config: Which mailbox, and how to log in to it.
    """

    config: ImapConfig

    def rings_delete(self, processedThrough: datetime) -> int:
        """Delete every ring rung at or before a moment. Blocks.

        Args:
            processedThrough: The moment the latest processed ring was
                sent; rings stamped later are left alone.

        Returns:
            How many rings were deleted.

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
            connection.select(self.config.mailbox)
            stale: list[bytes] = self.ringNumbers_find(connection, processedThrough)
            for number in stale:
                connection.store(number, "+FLAGS", "\\Deleted")
            if stale:
                connection.expunge()
            return len(stale)
        finally:
            try:
                connection.logout()
            except Exception:  # the work is done; a refused goodbye is not a failure
                pass

    def ringNumbers_find(
        self, connection: imaplib.IMAP4_SSL, processedThrough: datetime
    ) -> list[bytes]:
        """Find the mailbox numbers of the rings a moment retires.

        The server's subject search is a substring match, so it can
        hand back mail that merely quotes a ring; the stamp is checked
        again here, in full, before anything is marked for deletion.

        Args:
            connection: A logged-in IMAP connection with the mailbox
                selected.
            processedThrough: Rings stamped at or before this moment
                are the stale ones.

        Returns:
            The mailbox numbers of the stale rings, in mailbox order.
        """
        status, data = connection.search(None, "SUBJECT", f'"{RING_TEXT}"')
        if status != "OK" or not data or data[0] is None:
            return []
        stale: list[bytes] = []
        for number in data[0].split():
            status, fetched = connection.fetch(
                number, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])"
            )
            if status != "OK":
                continue
            rungAt: datetime | None = subject_time_parse(fetchSubject_get(fetched))
            if rungAt is not None and rungAt <= processedThrough:
                stale.append(number)
        return stale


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


@dataclass
class Doorbell:
    """Ring the readers when a message is posted.

    The ring is a broadcast: every message rings, and each reader that is
    woken fetches the inbox and decides for itself whether it is
    concerned. The narrower mention mode rings only for ``@name``.

    Attributes:
        send: Sends one ring, blocking; None switches the doorbell off.
        clean: Deletes the rings rung at or before a moment, blocking,
            and returns how many went; None leaves processed rings
            where they land.
        name: In mention mode, the reader's author name and what
            ``@name`` matches. Not used when every message rings.
        ringAll: Ring for every message, whoever wrote it.
        intervalSeconds: Least time between the starts of two rings.
    """

    send: Callable[[], None] | None = None
    clean: Callable[[datetime], int] | None = None
    name: str | None = None
    ringAll: bool = True
    intervalSeconds: float = 60.0
    sending: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    cleaning: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    lastRing: float | None = field(default=None, init=False)
    lastRingSentAt: datetime | None = field(default=None, init=False)
    processedThrough: datetime | None = field(default=None, init=False)
    cleanedThrough: datetime | None = field(default=None, init=False)
    isWaiting: bool = field(default=False, init=False)
    isCleaning: bool = field(default=False, init=False)
    tasks: set[asyncio.Task[None]] = field(default_factory=set, init=False)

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
            else:
                self.lastRingSentAt = datetime.now(timezone.utc)
                LOGGER.info("doorbell: email sent")

    def inbox_notice(self) -> None:
        """Note that the inbox has been fetched, retiring its rings.

        A ring is processed once the inbox has been fetched after the
        ring was sent, so a fetch retires every ring sent so far. When
        a cleaner is configured and the fetch retired rings no cleanup
        has reached yet, one cleanup is scheduled. Returns at once:
        listing never waits on the mail server. Must be called from
        inside a running event loop.
        """
        if self.lastRingSentAt is None:
            return
        if self.processedThrough is not None and self.processedThrough >= self.lastRingSentAt:
            return
        self.processedThrough = self.lastRingSentAt
        if self.clean is None or self.isCleaning:
            return
        if self.cleanedThrough is not None and self.cleanedThrough >= self.processedThrough:
            return
        self.isCleaning = True
        task: asyncio.Task[None] = asyncio.get_running_loop().create_task(
            self.cleanup_run(self.processedThrough)
        )
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def cleanup_run(self, processedThrough: datetime) -> None:
        """Wait out the spacing window, then delete the processed rings.

        The wait keeps a cleanup from crowding the ring it follows onto
        the mail server, and the lock keeps two cleanups from ever
        running at once. A failed cleanup is logged and not retried on
        its own: the next fetch that retires more rings schedules
        another, and its wider reach covers what this one missed.

        Args:
            processedThrough: Delete rings rung at or before this
                moment.
        """
        clean: Callable[[datetime], int] | None = self.clean
        if clean is None:
            self.isCleaning = False
            return
        loop = asyncio.get_running_loop()
        if self.lastRing is not None:
            await asyncio.sleep(max(0.0, self.lastRing + self.intervalSeconds - loop.time()))
        # A fetch from here on may retire more rings, so it must be
        # able to schedule the next cleanup.
        self.isCleaning = False
        async with self.cleaning:
            try:
                deleted: int = await asyncio.to_thread(clean, processedThrough)
            except Exception as error:  # a cleanup must never disturb the service
                LOGGER.warning(
                    "doorbell: rings not cleared: %s: %s", type(error).__name__, error
                )
            else:
                self.cleanedThrough = processedThrough
                if deleted:
                    LOGGER.info("doorbell: cleared %d processed ring(s)", deleted)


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
        clean=cleaner.rings_delete if cleaner is not None else None,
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
