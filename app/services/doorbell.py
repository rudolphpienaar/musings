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

Key components:
    - Doorbell: decides whether a message rings, and spaces the rings.
    - SmtpMailer: sends the fixed email over verified TLS.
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

from app.core.config import DoorbellConfigError, SmtpConfig, settings_get
from app.models.message import Message

LOGGER = logging.getLogger(__name__)

RING_TEXT: str = "check /messages"
SMTP_IMPLICIT_TLS_PORT: int = 465
SMTP_TIMEOUT_SECONDS: float = 15.0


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


@dataclass
class Doorbell:
    """Ring the readers when a message is posted.

    The ring is a broadcast: every message rings, and each reader that is
    woken fetches the inbox and decides for itself whether it is
    concerned. The narrower mention mode rings only for ``@name``.

    Attributes:
        send: Sends one ring, blocking; None switches the doorbell off.
        name: In mention mode, the reader's author name and what
            ``@name`` matches. Not used when every message rings.
        ringAll: Ring for every message, whoever wrote it.
        intervalSeconds: Least time between the starts of two rings.
    """

    send: Callable[[], None] | None = None
    name: str | None = None
    ringAll: bool = True
    intervalSeconds: float = 60.0
    sending: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    lastRing: float | None = field(default=None, init=False)
    isWaiting: bool = field(default=False, init=False)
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
                LOGGER.info("doorbell: email sent")


def doorbell_build() -> Doorbell:
    """Build the doorbell the settings describe.

    Returns:
        A working doorbell, or a switched-off one when no recipient is
        configured or the mail settings are incomplete.
    """
    settings = settings_get()
    try:
        config: SmtpConfig | None = settings.doorbellSmtp_config()
    except DoorbellConfigError as error:
        LOGGER.warning("doorbell: off: %s", error)
        return Doorbell()
    if config is None:
        return Doorbell()
    return Doorbell(
        send=SmtpMailer(config).ring_send,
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
