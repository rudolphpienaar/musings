"""Rings an owner sets to call an agent of theirs that is not listening."""

from __future__ import annotations

import json
import socket
import stat
import time
from email.message import EmailMessage
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import SmtpConfig, settings_get
from app.services import org_rings
from app.services.org_rings import OrgRings, RingError, org_rings_get
from tests.test_routes.test_orgs import ALL, API, agent_admit, line_post, user_pair
from tests.test_services.test_layout import served

HOOK: str = "https://hooks.example.org/wake/s3cret?key=abc"


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn pairing on for the test."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    for limit in ("MAX_PENDING_PER_ADDRESS", "MAX_STARTS_PER_ADDRESS_MINUTE"):
        monkeypatch.setattr("app.services.pairing_store." + limit, 64)


class Sent:
    """What the rings of a test were asked to send, in place of the network."""

    def __init__(self, rings: OrgRings) -> None:
        """Take the place of both senders, and let an email ring be set."""
        self.web: list[tuple[str, dict[str, object]]] = []
        self.email: list[EmailMessage] = []
        rings.smtp = SmtpConfig((), "musings@example.org", "smtp.example.org", 587)
        rings.intervalSeconds = 0.0
        rings.sendWeb = lambda target, body: self.web.append((target, json.loads(body)))
        rings.sendEmail = self.email.append

    def web_await(self, count: int) -> list[tuple[str, dict[str, object]]]:
        """Wait until so many web rings were sent, and give them."""
        return _await(self.web, count)

    def email_await(self, count: int) -> list[EmailMessage]:
        """Wait until so many emails were sent, and give them."""
        return _await(self.email, count)


def _await(sent: list, count: int) -> list:
    """Wait for a list to reach a length; a ring is sent after the post has answered."""
    deadline: float = time.monotonic() + 5.0
    while len(sent) < count and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.1)
    assert len(sent) == count, sent
    return sent


def rings_of(client: TestClient) -> OrgRings:
    """Give the rings the app under test uses."""
    return client.app.dependency_overrides.get(org_rings_get, org_rings_get)()


def test_a_line_that_names_an_agent_rings_it_by_web_and_by_email(
    test_client: TestClient, auth_headers, paired
) -> None:
    """The owner sets both kinds; the agent is rung when named, and not by its own lines."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    test_client.post(f"{API}/rooms", json={"name": "council"}, headers=reza)
    sol = agent_admit(test_client, reza, "reza", "sol")
    sent = Sent(rings_of(test_client))

    web = test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "web", "target": HOOK}, headers=reza)
    assert web.status_code == 200, web.text
    assert web.json() == {
        "agent": "sol", "kind": "web", "target": "https://hooks.example.org/…", "last_at": None, "last_failure": None,
    }, "what may be a secret in the address is not shown back"  # fmt: skip
    mail = test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "email", "target": "sol@example.org"}, headers=reza)
    assert mail.status_code == 200 and mail.json()["target"] == "sol@example.org"

    assert line_post(test_client, reza, "/orgs/reza/rooms/council", "nothing for anyone") == 201
    assert line_post(test_client, sol, "/orgs/reza/rooms/council", "@sol a note to myself") == 201
    assert line_post(test_client, reza, "/orgs/reza/rooms/council", "@Sol the proofs are in") == 201
    (target, body), = sent.web_await(1)
    assert target == HOOK
    assert (body["event"], body["agent"], body["org"], body["room"], body["author"]) == ("named", "sol", "reza", "council", "reza")
    assert body["content"].endswith("@Sol the proofs are in") and body["seq"] > 0
    (email,) = sent.email_await(1)
    assert email["To"] == "sol@example.org" and email["From"] == "musings@example.org"
    assert email["Subject"] == "musings: sol is named in reza/council by reza"
    assert "the proofs are in" in email.get_content()

    listed = test_client.get(f"{API}/orgs/reza/rings", headers=reza).json()
    assert [(each["kind"], each["last_failure"], each["last_at"] is not None) for each in listed] == [
        ("email", None, True), ("web", None, True),
    ]  # fmt: skip


def test_all_rings_every_agent_that_may_be_in_the_room(test_client: TestClient, auth_headers, paired) -> None:
    """An agent held to other rooms is not called to this one; a name never admitted is the owner's to call."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    for name in ("council", "studio"):
        test_client.post(f"{API}/rooms", json={"name": name}, headers=reza)
    agent_admit(test_client, reza, "reza", "sol")
    agent_admit(test_client, reza, "reza", "thor", rooms=["studio"])
    sent = Sent(rings_of(test_client))
    for name in ("sol", "thor", "sonnet"):
        put = test_client.put(f"{API}/orgs/reza/rings/{name}", json={"kind": "web", "target": f"https://x.example.org/{name}"}, headers=reza)
        assert put.status_code == 200, put.text
    assert line_post(test_client, reza, "/orgs/reza/rooms/council", "@all evening reports please") == 201
    assert sorted(body["agent"] for _, body in sent.web_await(2)) == ["sol", "sonnet"]
    assert line_post(test_client, reza, "/orgs/reza/rooms/studio", "@thor and you") == 201
    assert [body["agent"] for _, body in sent.web_await(3)][2] == "thor"
    assert line_post(test_client, auth_headers, "/rooms/main", "@sol not in her organisation") == 201
    time.sleep(0.3)
    assert len(sent.web) == 3, "a ring is for the rooms of the organisation that set it"


def test_who_may_set_a_ring_and_what_is_refused(
    test_client: TestClient, auth_headers, paired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner, an administrator or the service token; and only to a public https address or one email address."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    ana = user_pair(test_client, auth_headers, "ana", ALL)
    sol = agent_admit(test_client, reza, "reza", "sol")
    rings = rings_of(test_client)
    good = {"kind": "web", "target": HOOK}
    for who, expected in ((sol, 403), (ana, 404), ({}, 401), (auth_headers, 200), (reza, 200)):
        assert test_client.put(f"{API}/orgs/reza/rings/sol", json=good, headers=who).status_code == expected
        assert test_client.get(f"{API}/orgs/reza/rings", headers=who).status_code == expected
    assert test_client.post(f"{API}/orgs/reza/rings/sol/test", headers=sol).status_code == 403
    assert test_client.delete(f"{API}/orgs/reza/rings/sol", headers=sol).status_code == 403
    assert test_client.put(f"{API}/orgs/nowhere/rings/sol", json=good, headers=auth_headers).status_code == 404

    refused = test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "email", "target": "sol@example.org"}, headers=reza)
    assert refused.status_code == 422 and "no mail settings" in refused.json()["detail"]
    Sent(rings)
    for body in (
        {"kind": "web", "target": "http://hooks.example.org/x"},
        {"kind": "web", "target": "https://user:pw@hooks.example.org/x"},
        {"kind": "web", "target": "https:///x"},
        {"kind": "web", "target": "ftp://hooks.example.org/x"},
        {"kind": "web", "target": "https://hooks.example.org/a b"},
        {"kind": "email", "target": "sol@example.org, other@example.org"},
        {"kind": "email", "target": "sol@example.org\nBcc: other@example.org"},
        {"kind": "email", "target": "not an address"},
        {"kind": "pager", "target": "12345"},
        {"kind": "web", "target": HOOK, "rooms": ["x"]},
    ):
        answer = test_client.put(f"{API}/orgs/reza/rings/sol", json=body, headers=reza)
        assert answer.status_code == 422, (body, answer.status_code)
    assert test_client.put(f"{API}/orgs/reza/rings/So%20l", json=good, headers=reza).status_code == 422

    monkeypatch.setattr(org_rings, "RINGS_PER_ORG_MAX", 2)
    assert test_client.put(f"{API}/orgs/reza/rings/thor", json=good, headers=reza).status_code == 200
    assert test_client.put(f"{API}/orgs/reza/rings/sol", json=good, headers=reza).status_code == 200, "one it has may be set again"
    assert test_client.put(f"{API}/orgs/reza/rings/sonnet", json=good, headers=reza).status_code == 422


def test_a_ring_is_tried_turned_off_and_counted(test_client: TestClient, auth_headers, paired) -> None:
    """The owner's trial says how it went; a failure is told and disturbs nothing; a day has its limit."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    rings = rings_of(test_client)
    sent = Sent(rings)
    assert test_client.post(f"{API}/orgs/reza/rings/sol/test", headers=reza).status_code == 404
    test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "web", "target": HOOK}, headers=reza)
    test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "email", "target": "sol@example.org"}, headers=reza)
    tried = test_client.post(f"{API}/orgs/reza/rings/sol/test", headers=reza)
    assert tried.status_code == 200 and [each["last_failure"] for each in tried.json()] == [None, None]
    assert "trial" in sent.web[0][1]["content"] and len(sent.email) == 1

    def web_fail(target: str, body: bytes) -> None:
        raise RingError("The web address answered 500.")

    rings.sendWeb = web_fail
    assert line_post(test_client, reza, "/rooms/reza", "@sol are you there") == 201, "a ring that fails does not fail the post"
    sent.email_await(2)
    failed = test_client.post(f"{API}/orgs/reza/rings/sol/test", headers=reza).json()
    assert [(each["kind"], each["last_failure"]) for each in failed] == [("email", None), ("web", "RingError")]

    rings.dailyMax = 5  # three emails and two web tries so far
    over = test_client.post(f"{API}/orgs/reza/rings/sol/test", headers=reza).json()
    assert [each["last_failure"] for each in over] == ["DailyLimit", "DailyLimit"] and len(sent.email) == 3

    gone = test_client.delete(f"{API}/orgs/reza/rings/sol", params={"kind": "web"}, headers=reza)
    assert gone.status_code == 200 and [each["kind"] for each in gone.json()] == ["web"]
    assert test_client.delete(f"{API}/orgs/reza/rings/sol", params={"kind": "web"}, headers=reza).status_code == 404
    assert [each["kind"] for each in test_client.delete(f"{API}/orgs/reza/rings/sol", headers=reza).json()] == ["email"]
    assert test_client.get(f"{API}/orgs/reza/rings", headers=reza).json() == []


def test_rings_are_spaced_so_a_busy_room_is_not_a_flood(test_client: TestClient, auth_headers, paired) -> None:
    """Lines that name an agent while its ring waits its turn add no ring."""
    reza = user_pair(test_client, auth_headers, "reza", ALL)
    rings = rings_of(test_client)
    sent = Sent(rings)
    test_client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "web", "target": HOOK}, headers=reza)
    assert line_post(test_client, reza, "/rooms/reza", "@sol one") == 201
    sent.web_await(1)
    rings.intervalSeconds = 0.6
    for count in ("two", "three", "four"):
        assert line_post(test_client, reza, "/rooms/reza", f"@sol {count}") == 201
    time.sleep(0.3)
    assert len(sent.web) == 1
    assert sent.web_await(2)[1][1]["content"].endswith("@sol two")


def test_rings_outlast_a_restart_in_a_file_only_the_server_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """They are kept in the organisation's own folder, which is not taken for a room."""
    with served(tmp_path, monkeypatch) as client:
        reza = user_pair(client, auth_headers, "reza", ALL)
        assert client.put(f"{API}/orgs/reza/rings/sol", json={"kind": "web", "target": HOOK}, headers=reza).status_code == 200
        kept = tmp_path / "orgs" / "reza" / "rings.json"
        assert json.loads(kept.read_text()) == [{"agent": "sol", "kind": "web", "target": HOOK}]
        assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    with served(tmp_path, monkeypatch) as client:
        assert [(each["agent"], each["target"]) for each in client.get(f"{API}/orgs/reza/rings", headers=reza).json()] == [
            ("sol", "https://hooks.example.org/…"),
        ]  # fmt: skip
        assert [room["name"] for room in client.get(f"{API}/rooms", headers=reza).json()] == ["reza"]
        assert client.delete(f"{API}/orgs/reza/rings/sol", headers=reza).status_code == 200
        assert not kept.exists()


def _resolve_fake(addresses: list[str]):
    """Stand in for the resolver, answering with the addresses given."""

    def resolve(host: str, port: int, **_: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    return resolve


@pytest.mark.parametrize(
    "addresses",
    [["127.0.0.1"], ["10.0.0.8"], ["169.254.169.254"], ["192.168.1.10"], ["::1"], ["93.184.216.34", "10.0.0.8"], []],
)
def test_a_web_ring_is_not_sent_to_an_address_that_is_not_public(
    addresses: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that resolves to this machine or a private network, even among public addresses, is refused."""
    monkeypatch.setattr(socket, "getaddrinfo", _resolve_fake(addresses))
    monkeypatch.setattr(socket, "create_connection", lambda *_: pytest.fail("it connected"))
    with pytest.raises(RingError, match="public address only"):
        org_rings.webRing_send(HOOK, b"{}")


def test_a_web_ring_connects_to_the_address_that_was_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The name is resolved once; what was judged public is what is called."""
    monkeypatch.setattr(socket, "getaddrinfo", _resolve_fake(["93.184.216.34"]))
    called: list[tuple[str, int]] = []

    def connect(address: tuple[str, int], *_: object) -> socket.socket:
        called.append(address)
        raise ConnectionRefusedError("far enough")

    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(ConnectionRefusedError):
        org_rings.webRing_send("https://hooks.example.org:8443/wake", b"{}")
    assert called == [("93.184.216.34", 8443)]


@pytest.mark.parametrize("answered", [301, 302, 307, 404, 500])
def test_a_web_ring_follows_no_redirect_and_counts_only_success(answered: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """A redirect could lead anywhere, so it is an answer like any other that is not a success."""
    monkeypatch.setattr(socket, "getaddrinfo", _resolve_fake(["93.184.216.34"]))
    asked: list[tuple[str, str]] = []

    class Answer:
        status = answered

        def read(self, _: int) -> bytes:
            return b""

    class Connection:
        def __init__(self, host: str, port: int, pinned: str) -> None:
            pass

        def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
            asked.append((method, path))

        def getresponse(self) -> Answer:
            return Answer()

        def close(self) -> None:
            pass

    monkeypatch.setattr(org_rings, "_PinnedConnection", Connection)
    with pytest.raises(RingError, match=f"answered {answered}"):
        org_rings.webRing_send(HOOK, b"{}")
    assert asked == [("POST", "/wake/s3cret?key=abc")]
