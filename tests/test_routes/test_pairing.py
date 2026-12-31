"""Tests for device pairing: the grant boundary, renewal, storage and limits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import settings_get
from app.services import pairing_store as ps
from app.services.pairing_store import PairingStore, TokenInvalidError

BASE = "/api/v1/pairing"
OAUTH = "/api/v1/oauth"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MESSAGES = "/api/v1/messages"
BOTH = ("messages:read", "messages:post")
READ_ONLY = ("messages:read",)


@pytest.fixture
def paired_store(monkeypatch, test_client, tmp_path) -> PairingStore:
    """Switch pairing on, with a fresh store that keeps its grants in a temp file."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(ps, "MAX_STARTS_PER_ADDRESS_MINUTE", 50)
    monkeypatch.setattr(ps, "MAX_PENDING_PER_ADDRESS", 50)
    store = PairingStore(path=tmp_path / "grants.json")
    test_client.app.dependency_overrides[ps.pairing_store_get] = lambda: store
    return store


def begin(client, name: str, scope: str):
    """Send a device authorization request and return the raw answer."""
    return client.post(f"{OAUTH}/device_authorization", data={"client_id": name, "scope": scope})


def renew(client, refreshToken: str):
    """Send the refresh grant and return the raw answer."""
    return client.post(
        f"{OAUTH}/token", data={"grant_type": "refresh_token", "refresh_token": refreshToken}
    )


def start(client, scopes=BOTH, name="dot") -> dict:
    """Start a pairing and return the answer."""
    response = begin(client, name, " ".join(scopes))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def approve(client, code, auth, scopes=BOTH, name="dot"):
    """Approve a verification code."""
    return client.post(
        f"{BASE}/approve",
        json={"user_code": code, "agent": name, "scopes": scopes},
        headers=auth,
    )


def token(client, code):
    """Poll for the tokens."""
    return client.post(f"{OAUTH}/token", data={"grant_type": DEVICE_GRANT, "device_code": code})


def pair(client, auth, scopes=BOTH, name="dot") -> dict:
    """Run a whole pairing and return the token answer."""
    pending = start(client, scopes, name)
    assert approve(client, pending["user_code"], auth, scopes, name).status_code == 200
    minted = token(client, pending["device_code"])
    assert minted.status_code == 200
    assert minted.headers["cache-control"] == "no-store"
    return minted.json()


def bearer(grant: dict) -> dict[str, str]:
    """Build the header for a grant's access token."""
    return {"Authorization": "Bearer " + grant["access_token"]}


def test_off_by_default(test_client, monkeypatch) -> None:
    """Without the setting the routes do not exist, and a paired-looking token is just wrong."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", False)
    for path in (f"{OAUTH}/device_authorization", f"{OAUTH}/token", f"{BASE}/approve"):
        assert test_client.post(path, json={}).status_code == 404
    assert test_client.get(f"{OAUTH}/device").status_code == 404
    assert test_client.get(MESSAGES, headers={"Authorization": "Bearer msg_x"}).status_code == 401


def test_paired_agent_reads_and_posts_under_its_own_name_only(
    test_client, auth_headers, paired_store
) -> None:
    """A grant works on the two message routes, with the author stamped, and nowhere else."""
    grant = pair(test_client, auth_headers)
    assert grant["token_type"] == "Bearer" and grant["agent"] == "dot"
    assert grant["scope"] == "messages:post messages:read"
    headers = bearer(grant)
    posted = test_client.post(
        MESSAGES, headers=headers, json={"content": "[spark] reply", "author": "rudolph"}
    )
    assert posted.status_code == 201
    assert posted.json()["author"] == "dot"
    assert test_client.get(MESSAGES, headers=headers).json()[0]["author"] == "dot"
    messageId = posted.json()["messageId"]
    assert test_client.delete(MESSAGES, headers=headers).status_code == 401
    assert test_client.delete(f"{MESSAGES}/{messageId}", headers=headers).status_code == 401
    for path in ("/jobs", "/rush/executors", "/pairing/grants", "/probe/stream"):
        assert test_client.get("/api/v1" + path, headers=headers).status_code == 401, path
    files = test_client.get("/api/v1/files", headers=headers)
    assert files.status_code == 403 and "files:read" in files.json()["detail"]
    assert test_client.put("/api/v1/files/x.txt", content=b"x", headers=headers).status_code == 403
    for path in ("/jobs", "/rush", "/rush/sessions", "/eot"):
        refused = test_client.post("/api/v1" + path, headers=headers, json={})
        assert refused.status_code == 401, path
    save = test_client.post(
        "/api/v1/save", headers=headers, json={"dir": "x", "file": "y.txt", "content": "z"}
    )
    assert save.status_code == 403 and "files:write" in save.json()["detail"]


def test_service_token_keeps_its_old_behaviour(test_client, auth_headers, paired_store) -> None:
    """With pairing on, the service token still names its own author and may pop."""
    posted = test_client.post(
        MESSAGES, headers=auth_headers, json={"content": "hello", "author": "rudolph"}
    )
    assert posted.json()["author"] == "rudolph"
    messageId = posted.json()["messageId"]
    assert test_client.delete(f"{MESSAGES}/{messageId}", headers=auth_headers).status_code == 200


def test_read_only_grant_cannot_post_and_revocation_is_per_grant(
    test_client, auth_headers, paired_store
) -> None:
    """Scopes are enforced, and revoking one agent leaves the other alone."""
    reader = pair(test_client, auth_headers, READ_ONLY)
    other = pair(test_client, auth_headers, name="duet")
    assert test_client.get(MESSAGES, headers=bearer(reader)).status_code == 200
    refused = test_client.post(MESSAGES, headers=bearer(reader), json={"content": "no"})
    assert refused.status_code == 403
    listed = test_client.get(f"{BASE}/grants", headers=auth_headers).json()
    assert [(item["agent"], item["scopes"]) for item in listed] == [
        ("dot", ["messages:read"]),
        ("duet", ["messages:post", "messages:read"]),
    ]
    # ``rooms`` and ``admitted_by`` came with an owner's agents in 0.42.0; null for every other grant.
    fields = {"grant_id", "agent", "scopes", "renewable_until", "client_id", "resource", "home", "rooms", "admitted_by"}  # fmt: skip
    assert all(item["rooms"] is None and item["admitted_by"] is None for item in listed)
    assert all(set(item) == fields for item in listed)
    assert all(item["client_id"] is None and item["resource"] is None for item in listed)
    url = f"{BASE}/grants/{reader['grant_id']}"
    assert test_client.delete(url, headers=bearer(reader)).status_code == 401
    assert test_client.delete(url, headers=auth_headers).json() == {"status": "revoked"}
    assert test_client.delete(url, headers=auth_headers).status_code == 404
    assert test_client.get(MESSAGES, headers=bearer(reader)).status_code == 401
    refresh = renew(test_client, reader["refresh_token"])
    assert refresh.status_code == 400 and refresh.json()["error"] == "invalid_grant"
    assert test_client.get(MESSAGES, headers=bearer(other)).status_code == 200


def test_the_code_a_person_sees_is_not_a_credential(
    test_client, auth_headers, paired_store, monkeypatch
) -> None:
    """Approval needs the service token and must match; tokens go once, to the device code only."""
    pending = start(test_client, READ_ONLY)
    code = pending["device_code"]
    waiting = token(test_client, code)
    assert waiting.status_code == 400 and waiting.json()["error"] == "authorization_pending"
    assert token(test_client, code).json()["error"] == "slow_down"
    assert token(test_client, pending["user_code"]).json()["error"] == "invalid_request"
    assert approve(test_client, pending["user_code"], {}, READ_ONLY).status_code == 401
    assert approve(test_client, pending["user_code"], auth_headers, name="duet").status_code == 400
    assert approve(test_client, pending["user_code"], auth_headers).status_code == 400
    assert approve(test_client, "0000000000", auth_headers, READ_ONLY).status_code == 404
    assert approve(test_client, pending["user_code"], auth_headers, READ_ONLY).status_code == 200
    assert approve(test_client, pending["user_code"], auth_headers, READ_ONLY).status_code == 409
    monkeypatch.setattr(ps, "INTERVAL_SECONDS", 0)
    assert token(test_client, code).status_code == 200
    monkeypatch.setattr(ps, "RECOLLECT_SECONDS", 0.0)
    paired_store._collected.clear()
    assert token(test_client, code).json()["error"] == "expired_token"


def test_approval_may_grant_less_than_was_asked(test_client, auth_headers, paired_store) -> None:
    """A device that asked to post can be approved to read only."""
    pending = start(test_client, BOTH)
    assert approve(test_client, pending["user_code"], auth_headers, READ_ONLY).status_code == 200
    grant = token(test_client, pending["device_code"]).json()
    assert grant["scope"] == "messages:read"
    assert test_client.post(MESSAGES, headers=bearer(grant), json={"content": "x"}).status_code == 403


def test_renewal_replaces_both_tokens(test_client, auth_headers, paired_store) -> None:
    """After renewal the new access token works and the old one does not."""
    first = pair(test_client, auth_headers)
    renewed = renew(test_client, first["refresh_token"])
    assert renewed.status_code == 200 and renewed.headers["cache-control"] == "no-store"
    second = renewed.json()
    assert second["grant_id"] == first["grant_id"] and second["agent"] == "dot"
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]
    assert test_client.get(MESSAGES, headers=bearer(second)).status_code == 200
    assert test_client.get(MESSAGES, headers=bearer(first)).status_code == 401


def test_a_renewal_token_used_twice_revokes_the_grant(
    test_client, auth_headers, paired_store, caplog
) -> None:
    """A second use means the token was copied: nobody keeps access."""
    first = pair(test_client, auth_headers)
    second = renew(test_client, first["refresh_token"]).json()
    replayed = renew(test_client, first["refresh_token"])
    assert replayed.status_code == 400 and replayed.json()["error"] == "invalid_grant"
    assert "renewal token reused" in caplog.text
    assert test_client.get(MESSAGES, headers=bearer(second)).status_code == 401
    again = renew(test_client, second["refresh_token"])
    assert again.json()["error"] == "invalid_grant"
    assert test_client.get(f"{BASE}/grants", headers=auth_headers).json() == []


def test_unknown_and_malformed_renewal_tokens(test_client, paired_store) -> None:
    """An unknown renewal token is an invalid grant; one that could not be a token, a bad request."""
    unknown = renew(test_client, "rfr_unknown")
    assert unknown.status_code == 400 and unknown.json()["error"] == "invalid_grant"
    assert unknown.headers["cache-control"] == "no-store"
    assert renew(test_client, "bad!token").json()["error"] == "invalid_request"


def test_access_expires_but_renewal_outlives_it(
    test_client, auth_headers, paired_store, monkeypatch
) -> None:
    """An hour on, the access token is dead and the renewal token still buys a new one."""
    grant = pair(test_client, auth_headers)
    later = ps.time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert test_client.get(MESSAGES, headers=bearer(grant)).status_code == 401
    renewed = renew(test_client, grant["refresh_token"])
    assert renewed.status_code == 200
    assert test_client.get(MESSAGES, headers=bearer(renewed.json())).status_code == 200


def test_an_unrenewed_grant_lapses(test_client, auth_headers, paired_store, monkeypatch) -> None:
    """Left alone past the renewal lifetime, the grant is gone altogether."""
    grant = pair(test_client, auth_headers)
    later = ps.time.time() + ps.REFRESH_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    refused = renew(test_client, grant["refresh_token"])
    assert refused.json()["error"] == "invalid_grant"
    assert paired_store.grants_list() == []


def test_an_unapproved_request_lapses(test_client, paired_store, monkeypatch) -> None:
    """A code nobody approves stops being collectable."""
    pending = start(test_client)
    later = ps.time.time() + ps.PAIR_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert token(test_client, pending["device_code"]).json()["error"] == "expired_token"


def test_grants_survive_a_restart_as_digests_only(tmp_path: Path) -> None:
    """A new store on the same file honours the grant, and the file holds no token."""
    path = tmp_path / "data" / "grants.json"
    scopes = frozenset({"messages:read"})
    first = PairingStore(path=path)
    started = first.pairing_start("dot", scopes, "203.0.113.9")
    first.pairing_approve(started.userCode, "dot", scopes)
    tokens = first.pairing_redeem(started.deviceCode)
    assert tokens is not None
    text = path.read_text(encoding="utf-8")
    assert tokens.accessToken not in text and tokens.refreshToken not in text
    assert path.stat().st_mode & 0o777 == 0o600
    assert [item["agent"] for item in json.loads(text)] == ["dot"]

    second = PairingStore(path=path)
    assert second.grant_verify(tokens.accessToken, "messages:read").agent == "dot"
    renewed = second.tokens_refresh(tokens.refreshToken)
    third = PairingStore(path=path)
    assert third.grant_verify(renewed.accessToken, "messages:read").grantId == tokens.grant.grantId
    with pytest.raises(TokenInvalidError):
        third.grant_verify(tokens.accessToken, "messages:read")

    third.grant_revoke(tokens.grant.grantId)
    assert PairingStore(path=path).grants_list() == []


def test_a_damaged_grants_file_is_ignored(tmp_path: Path, caplog) -> None:
    """A file that will not parse costs the grants, not the server."""
    path = tmp_path / "grants.json"
    path.write_text("{not json", encoding="utf-8")
    assert PairingStore(path=path).grants_list() == []
    assert "ignored" in caplog.text


def test_one_address_cannot_use_up_the_pending_table() -> None:
    """Starts are capped per address, in waiting requests and per minute; others still get in."""
    store = PairingStore()
    scopes = frozenset({"messages:read"})
    for _ in range(ps.MAX_PENDING_PER_ADDRESS):
        store.pairing_start("dot", scopes, "198.51.100.7")
    with pytest.raises(ps.PairingBusyError):
        store.pairing_start("dot", scopes, "198.51.100.7")
    assert store.pairing_start("dot", scopes, "203.0.113.9").userCode


def test_starts_are_capped_in_all(test_client, paired_store, monkeypatch) -> None:
    """Whatever the address, only so many pairings start per minute; bad scopes never start."""
    monkeypatch.setattr(ps, "MAX_STARTS_PER_MINUTE", 2)
    bad = begin(test_client, "dot", "jobs:submit")
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_scope"
    assert begin(test_client, "dot", "").json()["error"] == "invalid_scope"
    assert begin(test_client, "Dot!", "messages:read").json()["error"] == "invalid_request"
    start(test_client)
    start(test_client)
    third = begin(test_client, "dot", "messages:read")
    assert third.status_code == 429 and third.json()["error"] == "temporarily_unavailable"


def test_device_authorization_answer_is_the_standard_one(test_client, paired_store) -> None:
    """The answer carries the RFC 8628 fields, and the verification page says how to approve."""
    pending = start(test_client, READ_ONLY)
    assert set(pending) == {"device_code", "user_code", "verification_uri", "expires_in", "interval"}
    assert pending["expires_in"] == 300 and pending["interval"] == 3
    assert pending["verification_uri"].endswith("/api/v1/oauth/device")
    page = test_client.get(f"{OAUTH}/device")
    assert page.status_code == 200 and "musings-pair approve" in page.text


def test_token_endpoint_refuses_what_is_not_a_proper_form(test_client, paired_store) -> None:
    """JSON bodies, repeated fields, oversized bodies and unknown grants are refused by name."""
    asJson = test_client.post(f"{OAUTH}/token", json={"grant_type": "refresh_token"})
    assert asJson.status_code == 400 and asJson.json()["error"] == "invalid_request"
    repeated = test_client.post(
        f"{OAUTH}/token",
        content="grant_type=refresh_token&refresh_token=rfr_aaaaaaaa&refresh_token=rfr_bbbbbbbb",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert repeated.json()["error"] == "invalid_request"
    huge = test_client.post(f"{OAUTH}/token", data={"grant_type": "x" * 5000})
    assert huge.json()["error"] == "invalid_request"
    assert test_client.post(f"{OAUTH}/token", data={}).json()["error"] == "invalid_request"
    password = test_client.post(f"{OAUTH}/token", data={"grant_type": "password"})
    assert password.json()["error"] == "unsupported_grant_type"
    assert set(password.json()) == {"error", "error_description"}


def test_a_collected_code_gives_the_same_tokens_again_for_a_minute_and_not_after(
    test_client, auth_headers, monkeypatch
) -> None:
    """An answer lost on its way can be asked for again; a renewed or old one cannot."""
    from app.core.config import settings_get
    from app.services import pairing_store as ps

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(ps, "INTERVAL_SECONDS", 0)

    def code_start() -> str:
        """Start a pairing, approve it, and return its device code."""
        started = test_client.post(
            "/api/v1/oauth/device_authorization", data={"client_id": "dot", "scope": "messages:read"}
        ).json()
        approval = {"user_code": started["user_code"], "agent": "dot", "scopes": ["messages:read"]}
        assert test_client.post("/api/v1/pairing/approve", json=approval, headers=auth_headers).status_code == 200
        return started["device_code"]

    def code_collect(deviceCode: str):
        """Ask for the tokens of a device code."""
        form = {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": deviceCode}
        return test_client.post("/api/v1/oauth/token", data=form)

    first = code_start()
    tokens = code_collect(first).json()
    again = code_collect(first)
    assert again.status_code == 200 and again.json() == tokens
    assert len(test_client.get("/api/v1/pairing/grants", headers=auth_headers).json()) == 1

    renewal = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    assert test_client.post("/api/v1/oauth/token", data=renewal).status_code == 200
    assert code_collect(first).json()["error"] == "expired_token", "renewed tokens are not handed out again"

    second = code_start()
    assert code_collect(second).status_code == 200
    monkeypatch.setattr(ps, "RECOLLECT_SECONDS", 0.0)
    third = code_start()
    assert code_collect(third).status_code == 200
    assert code_collect(third).json()["error"] == "expired_token", "past the window the code is spent"

    revoked = code_start()
    monkeypatch.setattr(ps, "RECOLLECT_SECONDS", 60.0)
    granted = code_collect(revoked).json()
    assert test_client.delete(f"/api/v1/pairing/grants/{granted['grant_id']}", headers=auth_headers).status_code == 200
    assert code_collect(revoked).json()["error"] == "expired_token", "a revoked grant is not handed out again"
