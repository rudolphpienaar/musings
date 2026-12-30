"""Tests for the status route: what the server reports about its background work."""

from __future__ import annotations

import asyncio
import imaplib
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.services.doorbell import Doorbell, doorbell_get
from app.services.status import statusItems_build
from tests.test_routes.test_users import user_pair

API = "/api/v1"
SECRET = "someone@example.org app-password-0000"


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn pairing on for the test."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)


def doorbell_ring(doorbell: Doorbell, times: int = 1) -> Doorbell:
    """Have a doorbell ring ``times`` times, each followed by its clearing, and return it."""

    async def scenario() -> None:
        for _ in range(times):
            await doorbell.ring_run()

    asyncio.run(scenario())
    return doorbell


def status_read(client: TestClient, headers: dict[str, str], doorbell: Doorbell) -> list[dict]:
    """Ask the route for its readouts, with ``doorbell`` as the server's own."""
    client.app.dependency_overrides[doorbell_get] = lambda: doorbell
    response = client.get(f"{API}/status", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_status_needs_a_token(test_client: TestClient) -> None:
    """Unlike health and version, the status is not public."""
    assert test_client.get(f"{API}/status").status_code == 401
    wrong = {"Authorization": "Bearer not-the-token"}
    assert test_client.get(f"{API}/status", headers=wrong).status_code == 401


def test_a_doorbell_that_is_off_is_one_plain_readout(test_client: TestClient, auth_headers) -> None:
    """With no doorbell configured there is nothing to say about a mailbox."""
    assert status_read(test_client, auth_headers, Doorbell()) == [
        {"key": "doorbell", "label": "doorbell", "value": "off", "tone": "plain", "at": None}
    ]


def test_a_doorbell_that_has_not_rung_says_so(test_client: TestClient, auth_headers) -> None:
    """The outcomes live in memory, so a restarted server has none to show and does not pretend to."""
    withCleaner = Doorbell(send=lambda: None, clean=lambda: 0)
    assert [
        (item["value"], item["tone"], item["at"])
        for item in status_read(test_client, auth_headers, withCleaner)
    ] == [
        ("on, not rung since the server started", "plain", None),
        ("not cleared yet since the server started", "plain", None),
    ]
    noCleaner = Doorbell(send=lambda: None)
    assert status_read(test_client, auth_headers, noCleaner)[1]["value"] == (
        "not cleared: no mailbox login is set"
    )


def test_a_ring_and_its_clearing_are_reported_with_their_times(
    test_client: TestClient, auth_headers
) -> None:
    """After rings are sent the readouts say so, count what was cleared in all, and carry the moment."""
    counts = iter([189, 1, 0])
    before = datetime.now(timezone.utc)
    doorbell = doorbell_ring(
        Doorbell(send=lambda: None, clean=lambda: next(counts), intervalSeconds=0.0), times=3
    )
    ring, mailbox = status_read(test_client, auth_headers, doorbell)

    assert (ring["key"], ring["value"], ring["tone"]) == ("doorbell", "rang", "good")
    assert (mailbox["key"], mailbox["tone"]) == ("mailbox", "good")
    assert mailbox["value"] == "190 older rings cleared, last checked"
    for item in (ring, mailbox):
        assert before <= datetime.fromisoformat(item["at"]) <= datetime.now(timezone.utc)


def test_one_cleared_ring_is_counted_in_the_singular() -> None:
    """The count reads as a person would say it."""
    doorbell = doorbell_ring(Doorbell(send=lambda: None, clean=lambda: 1))
    assert statusItems_build(doorbell)[1].value == "1 older ring cleared, last checked"


def test_a_failed_ring_is_bad_and_names_only_the_kind_of_error(
    test_client: TestClient, auth_headers
) -> None:
    """The text of a mail server's error may quote the account, so it never reaches a reader."""

    def send_fail() -> None:
        raise ConnectionRefusedError(SECRET)

    doorbell = doorbell_ring(Doorbell(send=send_fail, clean=lambda: 5))
    ring, mailbox = status_read(test_client, auth_headers, doorbell)

    assert (ring["value"], ring["tone"]) == ("ring not sent (ConnectionRefusedError)", "bad")
    assert ring["at"] is not None
    assert mailbox["value"] == "not cleared yet since the server started"
    assert "example.org" not in str([ring, mailbox])


def test_a_failed_clearing_is_bad_while_the_ring_stays_good(
    test_client: TestClient, auth_headers
) -> None:
    """A mailbox that refuses the login is reported; the ring that was sent still counts as sent."""

    def clean_fail() -> int:
        raise imaplib.IMAP4.error(SECRET)

    doorbell = doorbell_ring(Doorbell(send=lambda: None, clean=clean_fail))
    ring, mailbox = status_read(test_client, auth_headers, doorbell)

    assert (ring["value"], ring["tone"]) == ("rang", "good")
    assert (mailbox["value"], mailbox["tone"]) == ("not cleared (IMAP4.error)", "bad")
    assert "example.org" not in str([ring, mailbox])


def test_a_later_success_replaces_an_earlier_failure() -> None:
    """The readout is the last outcome, not a history; what was cleared before is still counted."""
    outcomes = iter([4, imaplib.IMAP4.error("refused"), 2])

    def clean_step() -> int:
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    doorbell = Doorbell(send=lambda: None, clean=clean_step, intervalSeconds=0.0)
    doorbell_ring(doorbell, times=2)
    assert statusItems_build(doorbell)[1].tone == "bad"
    doorbell_ring(doorbell)
    mailbox = statusItems_build(doorbell)[1]
    assert (mailbox.value, mailbox.tone) == ("6 older rings cleared, last checked", "good")


def test_a_paired_reader_sees_the_status_and_one_who_may_not_read_does_not(
    test_client: TestClient, auth_headers, paired
) -> None:
    """The status is for whoever may read the room: the read scope opens it, and nothing less."""
    reader = user_pair(test_client, auth_headers, "dot", ["messages:read"], home=False)
    poster = user_pair(test_client, auth_headers, "scribe", ["messages:post"], home=False)

    assert status_read(test_client, reader, Doorbell())[0]["value"] == "off"
    assert test_client.get(f"{API}/status", headers=poster).status_code == 403


def test_a_confined_grant_is_not_shown_the_status(
    test_client: TestClient, auth_headers, paired
) -> None:
    """A user held to one room is answered as if the route were not there."""
    reza = user_pair(test_client, auth_headers, "reza", ["messages:read", "messages:post"])
    assert test_client.get(f"{API}/status", headers=reza).status_code == 404
