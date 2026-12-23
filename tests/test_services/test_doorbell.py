"""Tests for the email doorbell."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from datetime import datetime, timezone

import pytest

from app.core.config import DoorbellConfigError, MusingsSettings, SmtpConfig
from app.models.message import Message
from app.services.doorbell import Doorbell, SmtpMailer, doorbell_get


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
    """By default only a mention by someone else rings."""
    assert Doorbell().message_rings(message_make(content, author)) is rings


def test_ring_all_still_skips_own_messages() -> None:
    """With every message ringing, the reader's own still does not."""
    doorbell = Doorbell(ringAll=True)
    assert doorbell.message_rings(message_make("anything"))
    assert not doorbell.message_rings(message_make("anything", "instinct"))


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

    doorbell = Doorbell(send=send)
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
        SmtpConfig("to@example.org", "from@example.org", "smtp.example.org", 587, "u", "p")
    ).ring_send()
    assert FakeSmtp.calls == [
        ("connect", "smtp.example.org", 587),
        ("starttls", ssl.CERT_REQUIRED, True),
        ("login", "u", "p"),
        ("send", "to@example.org", "check /messages", "check /messages\n"),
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
    """The settings object does not print the password."""
    settings = settings_make(monkeypatch, MUSINGS_SMTP_PASSWORD="hunter2-secret")
    assert "hunter2-secret" not in repr(settings)
