"""Tests for the email doorbell."""

from __future__ import annotations

import asyncio
import imaplib
import re
import smtplib
import ssl
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import DoorbellConfigError, ImapConfig, MusingsSettings, SmtpConfig
from app.models.message import Message
from app.services.doorbell import (
    RING_TEXT,
    Doorbell,
    ImapRingCleaner,
    SmtpMailer,
    doorbell_get,
    subject_build,
    subject_time_parse,
)


def message_make(content: str, author: str = "rudolph") -> Message:
    """Build a stored message."""
    return Message(
        messageId="m", content=content, author=author, createdAt=datetime.now(timezone.utc)
    )


@pytest.mark.parametrize(
    ("content", "author", "rings"),
    [
        ("[spark] @instinct are you there?", "rudolph", True),
        ("thanks, @Instinct.", "muse", True),
        ("instinct without the at sign", "rudolph", False),
        ("write to someone@instinct", "rudolph", False),
        ("@instinctive is another word", "rudolph", False),
        ("@instinct talking to itself", "instinct", False),
        ("@instinct talking to itself", " Instinct ", False),
    ],
)
def test_mention_rule(content: str, author: str, rings: bool) -> None:
    """In mention mode only a mention by someone else rings."""
    doorbell = Doorbell(name="instinct", ringAll=False)
    assert doorbell.message_rings(message_make(content, author)) is rings


def test_broadcast_is_the_default_and_rings_for_everyone() -> None:
    """With nothing chosen every message rings, whoever wrote it and whatever it says."""
    doorbell = Doorbell()
    assert doorbell.message_rings(message_make("anything"))
    assert doorbell.message_rings(message_make("no mention at all", "instinct"))


def test_mention_mode_without_a_name_never_rings() -> None:
    """A mention rule with nothing to look for matches nothing, not everything."""
    assert not Doorbell(ringAll=False).message_rings(message_make("@ anyone"))


def test_sends_never_overlap_when_mail_is_slower_than_the_spacing() -> None:
    """A slow mail server gets one ring at a time, and the last message still rings."""
    import time

    active: list[int] = [0]
    peak: list[int] = [0]
    rings: list[float] = []

    def send() -> None:
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        time.sleep(0.25)
        rings.append(time.monotonic())
        active[0] -= 1

    posted: list[float] = []

    async def scenario() -> None:
        doorbell = Doorbell(send=send, intervalSeconds=0.05)
        for _ in range(12):
            doorbell.message_notice(message_make("burst"))
            await asyncio.sleep(0.06)
        posted.append(time.monotonic())
        await asyncio.sleep(0.9)

    asyncio.run(scenario())
    assert peak[0] == 1
    assert rings and rings[-1] > posted[0]


def test_burst_is_spaced_and_the_tail_is_not_lost() -> None:
    """One ring at once, then one more for everything inside the window."""
    rings: list[float] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        doorbell = Doorbell(
            send=lambda: rings.append(loop.time()), ringAll=True, intervalSeconds=0.3
        )
        doorbell.message_notice(message_make("one"))
        await asyncio.sleep(0.05)
        for text in ("two", "three", "four"):
            doorbell.message_notice(message_make(text))
        await asyncio.sleep(0.6)

    asyncio.run(scenario())
    assert len(rings) == 2
    assert rings[1] - rings[0] >= 0.29


def test_message_during_a_slow_send_rings_again() -> None:
    """A message posted while an email is going out gets a ring of its own."""
    import time

    rings: list[int] = []

    def send() -> None:
        time.sleep(0.2)
        rings.append(1)

    async def scenario() -> None:
        doorbell = Doorbell(send=send, ringAll=True, intervalSeconds=0.3)
        doorbell.message_notice(message_make("one"))
        await asyncio.sleep(0.05)
        doorbell.message_notice(message_make("two"))
        await asyncio.sleep(0.8)

    asyncio.run(scenario())
    assert len(rings) == 2


def test_failed_send_does_not_fail_the_post(test_client, auth_headers, caplog) -> None:
    """A mail server that is down costs a log line, not the message."""

    def send() -> None:
        raise OSError("no route to mail server")

    doorbell = Doorbell(send=send, name="instinct", ringAll=False)
    test_client.app.dependency_overrides[doorbell_get] = lambda: doorbell

    posted = test_client.post(
        "/api/v1/messages", json={"content": "@instinct hello"}, headers=auth_headers
    )
    assert posted.status_code == 201
    test_client.get("/api/v1/messages", headers=auth_headers)
    for _ in range(100):
        if "email not sent" in caplog.text:
            break
        test_client.get("/api/v1/health")
    assert "no route to mail server" in caplog.text


class FakeSmtp:
    """Stand-in for ``smtplib.SMTP`` that records the conversation."""

    calls: list[tuple] = []

    def __init__(self, host: str, port: int, **kwargs: object) -> None:
        self.calls.append(("connect", host, port))

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *args: object) -> None:
        self.calls.append(("close",))

    def starttls(self, context: ssl.SSLContext) -> None:
        self.calls.append(("starttls", context.verify_mode, context.check_hostname))

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", user, password))

    def send_message(self, email) -> None:
        self.calls.append(("send", email["To"], email["Subject"], email.get_content()))


def test_mailer_uses_verified_tls_before_login(monkeypatch) -> None:
    """STARTTLS with verification comes first, and the email is the fixed text."""
    FakeSmtp.calls = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    SmtpMailer(
        SmtpConfig(
            ("to@example.org", "two@example.org"), "from@example.org", "smtp.example.org", 587, "u", "p"
        )
    ).ring_send()
    assert FakeSmtp.calls == [
        ("connect", "smtp.example.org", 587),
        ("starttls", ssl.CERT_REQUIRED, True),
        ("login", "u", "p"),
        ("send", "to@example.org, two@example.org", SUBJECT_SHAPE, "check /messages\n"),
        ("close",),
    ]


def settings_make(monkeypatch, **variables: str) -> MusingsSettings:
    """Build settings from exactly the given doorbell variables."""
    for key, value in variables.items():
        monkeypatch.setenv(key, value)
    return MusingsSettings(_env_file=None)


def test_off_without_a_recipient(monkeypatch) -> None:
    """No recipient, no doorbell."""
    monkeypatch.delenv("MUSINGS_DOORBELL_TO", raising=False)
    assert settings_make(monkeypatch).doorbellSmtp_config() is None


def test_incomplete_settings_are_refused(monkeypatch) -> None:
    """A recipient without a server is a mistake, said out loud."""
    monkeypatch.delenv("MUSINGS_SMTP_HOST", raising=False)
    settings = settings_make(monkeypatch, MUSINGS_DOORBELL_TO="to@example.org")
    with pytest.raises(DoorbellConfigError):
        settings.doorbellSmtp_config()


def test_password_is_not_shown(monkeypatch) -> None:
    """Neither the settings nor the mail settings built from them print the password."""
    settings = settings_make(
        monkeypatch,
        MUSINGS_DOORBELL_TO="to@example.org",
        MUSINGS_SMTP_HOST="smtp.example.org",
        MUSINGS_SMTP_USER="bell@example.org",
        MUSINGS_SMTP_PASSWORD="hunter2-secret",
    )
    assert "hunter2-secret" not in repr(settings)
    config = settings.doorbellSmtp_config()
    assert config is not None and config.password == "hunter2-secret"
    assert "hunter2-secret" not in repr(config)


def test_recipients_are_a_comma_separated_list(monkeypatch) -> None:
    """Several addresses are split and trimmed; stray commas add none."""
    settings = settings_make(
        monkeypatch,
        MUSINGS_DOORBELL_TO=" one@example.org, two@example.org ,,",
        MUSINGS_SMTP_HOST="smtp.example.org",
        MUSINGS_DOORBELL_FROM="bell@example.org",
    )
    config = settings.doorbellSmtp_config()
    assert config is not None
    assert config.recipients == ("one@example.org", "two@example.org")
    assert settings.doorbellOn == "all"


def test_mention_mode_needs_a_name(monkeypatch) -> None:
    """Asking for mentions without saying whose is refused at start-up."""
    monkeypatch.delenv("MUSINGS_DOORBELL_NAME", raising=False)
    settings = settings_make(
        monkeypatch,
        MUSINGS_DOORBELL_TO="to@example.org",
        MUSINGS_SMTP_HOST="smtp.example.org",
        MUSINGS_DOORBELL_FROM="bell@example.org",
        MUSINGS_DOORBELL_ON="mention",
    )
    with pytest.raises(DoorbellConfigError, match="MUSINGS_DOORBELL_NAME"):
        settings.doorbellSmtp_config()


class _Shape:
    """Equal to any string a pattern matches in full, for comparing a stamped subject."""

    def __init__(self, pattern: str) -> None:
        self.pattern = re.compile(pattern)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and self.pattern.fullmatch(other) is not None

    def __repr__(self) -> str:
        return f"<matches {self.pattern.pattern}>"


SUBJECT_SHAPE = _Shape(r"check /messages \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z\]")


def test_each_ring_has_a_subject_of_its_own_that_starts_the_same() -> None:
    """Two rings a minute apart must not share a subject, or a mail reader threads them."""
    first = subject_build(datetime(2026, 12, 27, 15, 47, 35, tzinfo=timezone.utc))
    second = subject_build(datetime(2026, 12, 27, 15, 48, 34, tzinfo=timezone.utc))
    assert first == "check /messages [2026-12-27 15:47:35Z]"
    assert first != second
    assert first.startswith(RING_TEXT + " ") and second.startswith(RING_TEXT + " ")
    assert subject_build() == SUBJECT_SHAPE


def test_the_subject_carries_the_time_in_utc_and_nothing_of_the_message() -> None:
    """A local or naive time is written as UTC; the body stays the fixed text."""
    eastern = timezone(timedelta(hours=-5))
    assert subject_build(datetime(2026, 12, 27, 11, 23, 1, tzinfo=eastern)).endswith("[2026-12-27 16:23:01Z]")
    assert subject_build(datetime(2026, 12, 27, 16, 23, 1)).endswith("[2026-12-27 16:23:01Z]")
    config = SmtpConfig(("a@example.org",), "b@example.org", "smtp.example.org", 587)
    email = SmtpMailer(config).email_build()
    assert email.get_content() == "check /messages\n"
    assert email["Subject"] == SUBJECT_SHAPE


def test_the_stamp_in_a_subject_reads_back_as_its_moment() -> None:
    """The cleaner dates a ring by the stamp the ring itself carries."""
    rungAt = datetime(2026, 12, 27, 16, 23, 1, tzinfo=timezone.utc)
    assert subject_time_parse(subject_build(rungAt)) == rungAt
    assert subject_time_parse("Re: check /messages [2026-12-27 16:23:01Z]") is None
    assert subject_time_parse("check /messages") is None
    assert subject_time_parse("Your receipt for December") is None


class FakeImap:
    """Stand-in for ``imaplib.IMAP4_SSL`` holding a small mailbox."""

    calls: list[tuple] = []
    mailbox: dict[bytes, str] = {}
    folders: list[bytes] = []

    def __init__(self, host: str, port: int, **kwargs: object) -> None:
        context = kwargs["ssl_context"]
        self.calls.append(("connect", host, port, context.verify_mode, context.check_hostname))

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.calls.append(("login", user, password))
        return "OK", [b"logged in"]

    def list(self) -> tuple[str, list[bytes]]:
        return "OK", list(self.folders)

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.calls.append(("select", mailbox))
        return "OK", [str(len(self.mailbox)).encode()]

    def search(self, charset: object, *criteria: str) -> tuple[str, list[bytes]]:
        self.calls.append(("search", criteria))
        return "OK", [b" ".join(self.mailbox)]

    def fetch(self, numbers: str, query: str) -> tuple[str, list]:
        self.calls.append(("fetch", numbers))
        data: list = []
        for number in numbers.encode().split(b","):
            header = f"Subject: {self.mailbox[number]}\r\n".encode()
            opening = b"%s (BODY[HEADER.FIELDS (SUBJECT)] {%d}" % (number, len(header))
            data += [(opening, header), b")"]
        return "OK", data

    def copy(self, numbers: str, mailbox: str) -> tuple[str, list[bytes]]:
        self.calls.append(("copy", numbers, mailbox))
        return "OK", [b"copied"]

    def store(self, numbers: str, flags: str, value: str) -> tuple[str, list[bytes]]:
        self.calls.append(("store", numbers, flags, value))
        return "OK", [b"stored"]

    def expunge(self) -> tuple[str, list[bytes]]:
        self.calls.append(("expunge",))
        return "OK", []

    def logout(self) -> tuple[str, list[bytes]]:
        self.calls.append(("logout",))
        return "BYE", [b"bye"]


GMAIL_FOLDERS: list[bytes] = [
    b'(\\HasNoChildren) "/" "INBOX"',
    b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
    b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"',
    b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
]


def cleaner_make() -> ImapRingCleaner:
    """Build the cleaner the tests drive against the fake mailbox."""
    return ImapRingCleaner(ImapConfig("imap.example.org", "reader@example.org", "app-password"))


def fakeImap_fill(monkeypatch, mailbox: dict[bytes, str], folders: list[bytes]) -> None:
    """Put a mailbox behind ``imaplib.IMAP4_SSL`` for one test."""
    FakeImap.calls = []
    FakeImap.mailbox = mailbox
    FakeImap.folders = folders
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)


def test_cleaner_keeps_the_newest_ring_and_trashes_the_older_ones(monkeypatch) -> None:
    """Only rings go, the newest stays wherever it sits, and other mail is left alone."""
    fakeImap_fill(
        monkeypatch,
        {
            b"1": "check /messages [2026-12-27 16:20:01Z]",
            b"2": "check /messages [2026-12-27 16:30:01Z]",
            b"3": "check /messages [2026-12-27 16:23:01Z]",
            b"4": "Your receipt for December",
            b"5": "Re: check /messages [2026-12-27 16:40:01Z]",
        },
        GMAIL_FOLDERS,
    )
    assert cleaner_make().ringsOlder_delete() == 2
    assert FakeImap.calls[0] == ("connect", "imap.example.org", 993, ssl.CERT_REQUIRED, True)
    assert ("login", "reader@example.org", "app-password") in FakeImap.calls
    assert ("select", "INBOX") in FakeImap.calls
    assert ("copy", "1,3", '"[Gmail]/Trash"') in FakeImap.calls
    assert ("store", "1,3", "+FLAGS", "\\Deleted") in FakeImap.calls
    assert FakeImap.calls.index(("copy", "1,3", '"[Gmail]/Trash"')) < FakeImap.calls.index(
        ("store", "1,3", "+FLAGS", "\\Deleted")
    )
    assert ("expunge",) in FakeImap.calls
    assert FakeImap.calls[-1] == ("logout",)


def test_cleaner_on_a_server_without_a_trash_mailbox_deletes_in_place(monkeypatch) -> None:
    """No mailbox marked as trash means a plain delete and no copy."""
    fakeImap_fill(
        monkeypatch,
        {
            b"1": "check /messages [2026-12-27 16:20:01Z]",
            b"2": "check /messages [2026-12-27 16:30:01Z]",
        },
        [b'(\\HasNoChildren) "." "INBOX"'],
    )
    assert cleaner_make().ringsOlder_delete() == 1
    assert not [call for call in FakeImap.calls if call[0] == "copy"]
    assert ("store", "1", "+FLAGS", "\\Deleted") in FakeImap.calls


@pytest.mark.parametrize(
    "mailbox",
    [
        {},
        {b"1": "check /messages [2026-12-27 16:30:01Z]"},
        {b"1": "check /messages [2026-12-27 16:30:01Z]", b"2": "Lunch on Friday?"},
    ],
)
def test_cleaner_never_deletes_the_only_ring(monkeypatch, mailbox: dict[bytes, str]) -> None:
    """One ring or none: nothing is copied, marked or expunged."""
    fakeImap_fill(monkeypatch, mailbox, GMAIL_FOLDERS)
    assert cleaner_make().ringsOlder_delete() == 0
    assert not [call for call in FakeImap.calls if call[0] in ("copy", "store", "expunge")]
    assert FakeImap.calls[-1] == ("logout",)


def test_cleaner_reads_a_large_mailbox_in_batches(monkeypatch) -> None:
    """Hundreds of rings cost a few commands, not one per ring, and one ring is left."""
    mailbox = {
        str(n).encode(): f"check /messages [2026-12-27 {n // 60:02d}:{n % 60:02d}:00Z]"
        for n in range(1, 451)
    }
    fakeImap_fill(monkeypatch, mailbox, GMAIL_FOLDERS)
    assert cleaner_make().ringsOlder_delete() == 449
    assert len([call for call in FakeImap.calls if call[0] == "fetch"]) == 3
    stored = ",".join(call[1] for call in FakeImap.calls if call[0] == "store").split(",")
    assert len(stored) == 449 and "450" not in stored


def test_each_ring_sent_is_followed_by_one_cleanup() -> None:
    """A ring clears the older ones; a ring that fails to send clears nothing."""
    cleaned: list[int] = []
    sent: list[int] = []

    def send() -> None:
        sent.append(1)
        if len(sent) == 2:
            raise OSError("smtp down")

    async def scenario() -> None:
        doorbell = Doorbell(send=send, clean=lambda: cleaned.append(1) or 3, intervalSeconds=0.05)
        for _ in range(3):
            doorbell.message_notice(message_make("one"))
            await asyncio.sleep(0.2)

    asyncio.run(scenario())
    assert len(sent) == 3
    assert len(cleaned) == 2


def test_without_a_cleaner_a_ring_is_only_sent() -> None:
    """With no cleaner configured the doorbell behaves exactly as before."""
    sent: list[int] = []

    async def scenario() -> None:
        doorbell = Doorbell(send=lambda: sent.append(1), intervalSeconds=0.05)
        doorbell.message_notice(message_make("one"))
        await asyncio.sleep(0.2)

    asyncio.run(scenario())
    assert sent == [1]


def test_a_failed_cleanup_is_logged_and_the_post_still_stands(
    test_client, auth_headers, caplog
) -> None:
    """A mailbox that refuses the cleanup costs a log line, not the service."""

    def clean() -> int:
        raise OSError("no route to imap server")

    doorbell = Doorbell(send=lambda: None, clean=clean, intervalSeconds=0.05)
    test_client.app.dependency_overrides[doorbell_get] = lambda: doorbell

    posted = test_client.post("/api/v1/messages", json={"content": "hello"}, headers=auth_headers)
    assert posted.status_code == 201
    for _ in range(100):
        if "rings not cleared" in caplog.text:
            break
        test_client.get("/api/v1/messages", headers=auth_headers)
    assert "no route to imap server" in caplog.text
    again = test_client.post(
        "/api/v1/messages", json={"content": "still here"}, headers=auth_headers
    )
    assert again.status_code == 201


def test_reading_the_inbox_is_not_what_clears_a_ring(test_client, auth_headers) -> None:
    """Reads never reach the mailbox: only a ring that was sent schedules a cleanup."""
    cleaned: list[int] = []
    doorbell = Doorbell(
        send=lambda: None, clean=lambda: cleaned.append(1) or 0, intervalSeconds=0.05
    )
    test_client.app.dependency_overrides[doorbell_get] = lambda: doorbell

    for _ in range(20):
        assert test_client.get("/api/v1/messages", headers=auth_headers).status_code == 200
    assert cleaned == []


def test_imap_cleaner_is_off_without_a_host(monkeypatch) -> None:
    """No IMAP server, no cleaner; processed rings are left where they land."""
    monkeypatch.delenv("MUSINGS_DOORBELL_IMAP_HOST", raising=False)
    assert settings_make(monkeypatch).doorbellImap_config() is None


def test_imap_settings_must_be_complete(monkeypatch) -> None:
    """An IMAP server without a login is a mistake, said out loud."""
    monkeypatch.delenv("MUSINGS_DOORBELL_IMAP_PASSWORD", raising=False)
    settings = settings_make(
        monkeypatch,
        MUSINGS_DOORBELL_IMAP_HOST="imap.example.org",
        MUSINGS_DOORBELL_IMAP_USER="bell@example.org",
    )
    with pytest.raises(DoorbellConfigError, match="MUSINGS_DOORBELL_IMAP_PASSWORD"):
        settings.doorbellImap_config()


def test_imap_config_hides_its_password(monkeypatch) -> None:
    """The IMAP settings build with defaults, and neither print shows the password."""
    settings = settings_make(
        monkeypatch,
        MUSINGS_DOORBELL_IMAP_HOST="imap.example.org",
        MUSINGS_DOORBELL_IMAP_USER="bell@example.org",
        MUSINGS_DOORBELL_IMAP_PASSWORD="hunter2-secret",
    )
    config = settings.doorbellImap_config()
    assert config is not None
    assert config.password == "hunter2-secret"
    assert config.port == 993 and config.mailbox == "INBOX"
    assert "hunter2-secret" not in repr(config)


def test_the_suite_cannot_ring_a_live_doorbell(monkeypatch) -> None:
    """Whatever a developer's .env says, an application started by a test sends no mail."""
    from fastapi.testclient import TestClient

    from app.main import app_create

    settings = MusingsSettings()
    assert not settings.doorbellTo and not settings.smtpHost and not settings.smtpUser

    attempts: list[str] = []

    class Refused:
        def __init__(self, *args: object, **kwargs: object) -> None:
            attempts.append("connect")
            raise AssertionError("a test tried to reach a mail server")

    monkeypatch.setattr(smtplib, "SMTP", Refused)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Refused)
    with TestClient(app_create()) as client:
        posted = client.post(
            "/api/v1/messages",
            json={"content": "said in a test"},
            headers={"Authorization": "Bearer test-token-123"},
        )
        assert posted.status_code == 201
        time.sleep(0.5)
    assert attempts == []
