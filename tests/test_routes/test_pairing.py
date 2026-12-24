"""Message-only pairing and security boundary regression tests."""

from __future__ import annotations

import pytest
from types import SimpleNamespace

from app.core.config import settings_get
from app.services import pairing_store as ps


BASE = "/api/v1/pairing"
MESSAGES = "/api/v1/messages"


@pytest.fixture
def paired_store(monkeypatch, test_client):
    settings = settings_get()
    monkeypatch.setattr(settings, "pairingEnabled", True)
    store = ps.PairingStore()
    test_client.app.dependency_overrides[ps.pairing_store_get] = lambda: store
    return store


def start(client, scopes=("messages:read", "messages:post"), name="dot"):
    response = client.post(f"{BASE}/start", json={"agent": name, "scopes": scopes})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def approve(client, code, auth, scopes=("messages:read", "messages:post"), name="dot"):
    return client.post(
        f"{BASE}/approve",
        json={"user_code": code, "agent": name, "scopes": scopes},
        headers=auth,
    )


def token(client, code):
    return client.post(f"{BASE}/token", json={"device_code": code})


def pair(client, auth, scopes=("messages:read", "messages:post"), name="dot"):
    pending = start(client, scopes, name)
    assert approve(client, pending["user_code"], auth, scopes, name).status_code == 200
    minted = token(client, pending["device_code"])
    assert minted.status_code == 200
    assert minted.headers["cache-control"] == "no-store"
    return minted.json()


def bearer(grant):
    return {"Authorization": "Bearer " + grant["access_token"]}


def test_off_by_default(test_client, monkeypatch):
    monkeypatch.setattr(settings_get(), "pairingEnabled", False)
    assert test_client.post(f"{BASE}/start", json={
        "agent": "dot", "scopes": ["messages:read"],
    }).status_code == 404


def test_scoped_pairing_roundtrip(test_client, auth_headers, paired_store):
    grant = pair(test_client, auth_headers)
    headers = bearer(grant)
    response = test_client.post(MESSAGES, headers=headers, json={
        "content": "[spark] reply from dot", "author": "rudolph",
    })
    assert response.status_code == 201
    assert response.json()["author"] == "dot"
    assert test_client.get(MESSAGES, headers=headers).json()[0]["author"] == "dot"
    assert test_client.get(MESSAGES, headers=auth_headers).status_code == 200
    # No message mutation or privileged route accepts a paired credential.
    assert test_client.delete(MESSAGES, headers=headers).status_code == 401
    assert test_client.delete(
        f"{MESSAGES}/{response.json()['messageId']}", headers=headers,
    ).status_code == 401
    for path in ("/jobs", "/rush/executors", "/files"):
        response2 = test_client.get("/api/v1" + path, headers=headers)
        assert response2.status_code == 401, (path, response2.status_code)
    assert test_client.post("/api/v1/eot", headers=headers, json={"confirm": "EOT"}).status_code == 401
    assert test_client.post("/api/v1/jobs", headers=headers, json={}).status_code == 401
    assert test_client.post("/api/v1/rush", headers=headers, json={}).status_code == 401
    assert test_client.post("/api/v1/save", headers=headers, json={}).status_code == 401


def test_read_only_and_independent_revoke(test_client, auth_headers, paired_store):
    read = pair(test_client, auth_headers, ("messages:read",))
    other = pair(test_client, auth_headers, name="duet")
    assert test_client.get(MESSAGES, headers=bearer(read)).status_code == 200
    assert test_client.post(MESSAGES, headers=bearer(read), json={"content": "no"}).status_code == 403
    url = f"{BASE}/grants/{read['grant_id']}"
    assert test_client.delete(url, headers=bearer(read)).status_code == 401
    assert test_client.delete(url, headers=auth_headers).status_code == 200
    assert test_client.get(MESSAGES, headers=bearer(read)).status_code == 401
    assert test_client.get(MESSAGES, headers=bearer(other)).status_code == 200


def test_approval_code_not_device_credential(test_client, auth_headers, paired_store, monkeypatch):
    pending = start(test_client, ("messages:read",))
    code = pending["device_code"]
    assert token(test_client, code).status_code == 202
    assert token(test_client, code).status_code == 429
    assert token(test_client, pending["user_code"]).status_code == 422
    assert approve(test_client, pending["user_code"], {}, ("messages:read",)).status_code == 401
    assert approve(test_client, pending["user_code"], auth_headers, name="duet").status_code == 400
    assert approve(test_client, pending["user_code"], auth_headers).status_code == 400
    assert approve(test_client, pending["user_code"], auth_headers, ("messages:read",)).status_code == 200
    assert approve(test_client, pending["user_code"], auth_headers, ("messages:read",)).status_code == 409
    monkeypatch.setattr(ps, "INTERVAL_SECONDS", 0)
    assert token(test_client, code).status_code == 200
    assert token(test_client, code).status_code == 404


def test_limits_and_expiry(test_client, auth_headers, paired_store, monkeypatch):
    monkeypatch.setattr(ps, "MAX_STARTS_PER_MINUTE", 2)
    assert test_client.post(f"{BASE}/start", json={"agent": "dot", "scopes": ["jobs:submit"]}).status_code == 422
    pending = start(test_client)
    grant = pair(test_client, auth_headers)
    assert test_client.post(f"{BASE}/start", json={"agent": "dot", "scopes": ["messages:read"]}).status_code == 429
    now = ps.time.monotonic()
    monkeypatch.setattr(ps, "time", SimpleNamespace(monotonic=lambda: now + ps.TOKEN_SECONDS + 1))
    assert token(test_client, pending["device_code"]).status_code == 404
    assert test_client.get(MESSAGES, headers=bearer(grant)).status_code == 401
