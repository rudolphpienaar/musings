"""Tests for connector sign-in: authorization code, PKCE, clients and discovery."""

from __future__ import annotations

import base64
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.config import MusingsSettings, settings_get
from app.services import pairing_store as ps
from app.services.oauth_clients import ClientRegistry, client_registry_get
from app.services.pairing_store import PairingStore, challenge_derive

BASE = "/api/v1/pairing"
OAUTH = "/api/v1/oauth"
MESSAGES = "/api/v1/messages"
ISSUER = "https://musings.example.org"
RESOURCE = f"{ISSUER}/mcp"
CALLBACK = "https://connector.example.org/oauth/callback"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = challenge_derive(VERIFIER)
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


@pytest.fixture
def signin(monkeypatch, test_client, tmp_path) -> PairingStore:
    """Switch connector sign-in on, with stores that keep their state in temp files."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(settings_get(), "oauthIssuer", ISSUER)
    monkeypatch.setattr(ps, "MAX_STARTS_PER_ADDRESS_MINUTE", 50)
    monkeypatch.setattr(ps, "MAX_PENDING_PER_ADDRESS", 50)
    store = PairingStore(path=tmp_path / "grants.json")
    registry = ClientRegistry(path=tmp_path / "clients.json")
    test_client.app.dependency_overrides[ps.pairing_store_get] = lambda: store
    test_client.app.dependency_overrides[client_registry_get] = lambda: registry
    return store


def register(client, auth, agent="gemini", redirects=(CALLBACK,), public=False) -> dict:
    """Register a connector and return the answer, secret included."""
    response = client.post(
        f"{BASE}/clients",
        json={"agent": agent, "redirect_uris": list(redirects), "public": public},
        headers=auth,
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def authorize(client, made: dict, **changes):
    """Open a sign-in in the browser, without following redirects."""
    query = {
        "response_type": "code",
        "client_id": made["client_id"],
        "redirect_uri": CALLBACK,
        "scope": "messages:read messages:post",
        "state": "state-123",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    }
    query.update(changes)
    query = {key: value for key, value in query.items() if value is not None}
    return client.get(f"{OAUTH}/authorize", params=query, follow_redirects=False)


def waiting(client, started):
    """Load the page a started sign-in was sent to."""
    return client.get(started.headers["location"], follow_redirects=False)


def code_read(page) -> str:
    """Read the verification code off the waiting page."""
    found = re.search(r"Verification code: ([0-9A-F]{10})", page.text)
    assert found, page.text
    return found.group(1)


def approve(client, auth, code: str, scopes=("messages:read", "messages:post"), agent="gemini"):
    """Approve a verification code as the administrator."""
    return client.post(
        f"{BASE}/approve",
        json={"user_code": code, "agent": agent, "scopes": list(scopes)},
        headers=auth,
    )


def landing(response) -> dict[str, str]:
    """Check a redirect goes to the registered callback, and return its parameters."""
    assert response.status_code == 302
    parts = urlsplit(response.headers["location"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == CALLBACK
    return {key: values[0] for key, values in parse_qs(parts.query).items()}


def exchange(client, made: dict, authorizationCode: str, **changes):
    """Exchange an authorization code at the token endpoint."""
    form = {
        "grant_type": "authorization_code",
        "code": authorizationCode,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
        "client_id": made["client_id"],
        "client_secret": made.get("client_secret"),
        "resource": RESOURCE,
    }
    form.update(changes)
    return client.post(
        f"{OAUTH}/token", data={key: value for key, value in form.items() if value is not None}
    )


def signed_in(client, auth, made: dict, scopes=("messages:read", "messages:post")) -> dict:
    """Run a whole sign-in and return the token answer."""
    started = authorize(client, made)
    page = waiting(client, started)
    assert approve(client, auth, code_read(page), scopes, made["agent"]).status_code == 200
    arrived = landing(waiting(client, started))
    minted = exchange(client, made, arrived["code"])
    assert minted.status_code == 200, minted.text
    return minted.json()


def bearer(tokens: dict) -> dict[str, str]:
    """Build the Authorization header for an access token."""
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def test_signin_is_off_without_an_issuer(test_client, monkeypatch) -> None:
    """With pairing on but no issuer, nothing of the sign-in is advertised."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    assert test_client.get(f"{OAUTH}/authorize").status_code == 404
    assert test_client.get(f"{OAUTH}/authorize/wait").status_code == 404
    assert test_client.get("/.well-known/oauth-authorization-server").status_code == 404
    assert test_client.get("/.well-known/oauth-protected-resource").status_code == 404


def test_signin_is_off_without_pairing(test_client, monkeypatch) -> None:
    """An issuer alone does not switch it on either."""
    monkeypatch.setattr(settings_get(), "oauthIssuer", ISSUER)
    assert test_client.get("/.well-known/oauth-authorization-server").status_code == 404
    assert test_client.get(f"{OAUTH}/authorize").status_code == 404


def test_discovery_documents_name_the_endpoints_and_the_resource(test_client, signin) -> None:
    """A client finds the issuer, both endpoints, S256 and the resource it must ask for."""
    server = test_client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == ISSUER
    assert server["authorization_endpoint"] == f"{ISSUER}/api/v1/oauth/authorize"
    assert server["token_endpoint"] == f"{ISSUER}/api/v1/oauth/token"
    assert server["device_authorization_endpoint"] == f"{ISSUER}/api/v1/oauth/device_authorization"
    assert server["response_types_supported"] == ["code"]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert set(server["grant_types_supported"]) == {
        "authorization_code",
        "refresh_token",
        DEVICE_GRANT,
    }
    assert server["scopes_supported"] == ["messages:read", "messages:post", "files:read", "files:write"]
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        resource = test_client.get(path).json()
        assert resource["resource"] == RESOURCE
        assert resource["authorization_servers"] == [ISSUER]
        assert resource["bearer_methods_supported"] == ["header"]


def test_whole_signin_ends_in_a_grant_bound_to_the_client_and_resource(
    test_client, auth_headers, signin
) -> None:
    """Browser, code on a page, approval from the admin host, callback, exchange, grant."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made)
    assert started.status_code == 303
    assert started.headers["cache-control"] == "no-store"
    cookie = started.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "/api/v1/oauth/authorize" in cookie

    page = waiting(test_client, started)
    assert page.status_code == 200
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "<script" not in page.text and "http-equiv=\"refresh\"" in page.text
    assert "musings-pair approve --agent gemini --post" in page.text
    assert "connector.example.org" in page.text
    code = code_read(page)
    assert waiting(test_client, started).status_code == 200

    assert approve(test_client, auth_headers, code).json() == {"status": "approved"}
    arrived = landing(waiting(test_client, started))
    assert arrived["state"] == "state-123" and arrived["iss"] == ISSUER
    assert set(arrived) == {"code", "state", "iss"}

    minted = exchange(test_client, made, arrived["code"])
    assert minted.status_code == 200
    assert minted.headers["cache-control"] == "no-store"
    tokens = minted.json()
    assert tokens["token_type"] == "Bearer" and tokens["agent"] == "gemini"
    assert tokens["scope"] == "messages:post messages:read"
    listed = test_client.get(f"{BASE}/grants", headers=auth_headers).json()
    assert [(g["agent"], g["client_id"], g["resource"]) for g in listed] == [
        ("gemini", made["client_id"], RESOURCE)
    ]
    assert signin.grant_verify(tokens["access_token"], "messages:post", RESOURCE).agent == "gemini"


def test_a_connector_token_is_refused_on_every_direct_route(
    test_client, auth_headers, signin
) -> None:
    """A token issued for the connector's address works there only, not on the API itself."""
    made = register(test_client, auth_headers)
    tokens = signed_in(test_client, auth_headers, made)
    headers = bearer(tokens)
    assert test_client.get(MESSAGES, headers=headers).status_code == 401
    assert test_client.post(MESSAGES, json={"content": "x"}, headers=headers).status_code == 401
    for method, path in (
        ("get", "/api/v1/jobs"),
        ("get", "/api/v1/rush/executors"),
        ("get", "/api/v1/files"),
        ("get", f"{BASE}/grants"),
        ("get", f"{BASE}/clients"),
        ("delete", MESSAGES),
    ):
        assert getattr(test_client, method)(path, headers=headers).status_code == 401


def test_the_admin_may_grant_less_than_was_asked(test_client, auth_headers, signin) -> None:
    """Approving read only yields a grant that cannot post."""
    made = register(test_client, auth_headers)
    tokens = signed_in(test_client, auth_headers, made, scopes=("messages:read",))
    assert tokens["scope"] == "messages:read"
    assert signin.grant_verify(tokens["access_token"], "messages:read", RESOURCE).agent == "gemini"
    with pytest.raises(ps.ScopeMissingError):
        signin.grant_verify(tokens["access_token"], "messages:post", RESOURCE)


def test_approval_must_name_the_clients_agent_and_no_more_scope(
    test_client, auth_headers, signin
) -> None:
    """The admin cannot approve the code as another agent, or with more than was asked."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made, scope="messages:read")
    code = code_read(waiting(test_client, started))
    assert approve(test_client, auth_headers, code, agent="dot").status_code == 400
    assert approve(test_client, auth_headers, code).status_code == 400
    assert approve(test_client, auth_headers, code, scopes=("messages:read",)).status_code == 200


def test_an_unknown_client_or_redirect_gets_a_page_and_no_redirect(
    test_client, auth_headers, signin
) -> None:
    """Where the return address cannot be trusted, nothing is sent to it."""
    made = register(test_client, auth_headers)
    cases = (
        {"client_id": "mcp_0000000000000000"},
        {"redirect_uri": "https://evil.example.org/oauth/callback"},
        {"redirect_uri": CALLBACK + "/"},
        {"redirect_uri": CALLBACK + "?x=1"},
        {"redirect_uri": None},
    )
    for change in cases:
        refused = authorize(test_client, made, **change)
        assert refused.status_code == 400, change
        assert "location" not in refused.headers
        assert "not registered" in refused.text
    assert signin.pending == {}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"scope": "jobs:submit"}, "invalid_scope"),
        ({"resource": "https://other.example.org/mcp"}, "invalid_target"),
        ({"state": "s" * 5000}, "invalid_request"),
    ],
)
def test_a_faulty_request_from_a_known_client_is_reported_to_it(
    test_client, auth_headers, signin, change, error
) -> None:
    """Other faults go back to the registered callback as an OAuth error, with no code."""
    made = register(test_client, auth_headers)
    arrived = landing(authorize(test_client, made, **change))
    assert arrived["error"] == error and "code" not in arrived
    assert arrived["iss"] == ISSUER
    assert signin.pending == {}


def test_scope_and_resource_may_be_left_out(test_client, auth_headers, signin) -> None:
    """Without scope the request is for both; without resource, for the connector's address."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made, scope=None, resource=None, state=None)
    page = waiting(test_client, started)
    assert "messages:post, messages:read" in page.text
    assert approve(test_client, auth_headers, code_read(page)).status_code == 200
    arrived = landing(waiting(test_client, started))
    assert set(arrived) == {"code", "iss"}
    tokens = exchange(test_client, made, arrived["code"], resource=None).json()
    assert signin.grant_verify(tokens["access_token"], "messages:read", RESOURCE).resource == RESOURCE


def test_denial_returns_access_denied_and_no_code(test_client, auth_headers, signin) -> None:
    """A refused sign-in goes back to the client as an error; the code is then dead."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made)
    code = code_read(waiting(test_client, started))
    denied = test_client.post(f"{BASE}/deny", json={"user_code": code}, headers=auth_headers)
    assert denied.json() == {"status": "denied"}
    arrived = landing(waiting(test_client, started))
    assert arrived["error"] == "access_denied" and arrived["state"] == "state-123"
    assert "code" not in arrived
    assert approve(test_client, auth_headers, code).status_code == 404
    assert "expired" in waiting(test_client, started).text
    assert test_client.post(f"{BASE}/deny", json={"user_code": code}).status_code == 401


def test_denying_a_device_pairing_tells_the_device(test_client, auth_headers, signin) -> None:
    """The device grant gets the standard access_denied, once."""
    pending = test_client.post(
        f"{OAUTH}/device_authorization", data={"client_id": "dot", "scope": "messages:read"}
    ).json()
    test_client.post(f"{BASE}/deny", json={"user_code": pending["user_code"]}, headers=auth_headers)
    poll = {"grant_type": DEVICE_GRANT, "device_code": pending["device_code"]}
    assert test_client.post(f"{OAUTH}/token", data=poll).json()["error"] == "access_denied"
    assert test_client.post(f"{OAUTH}/token", data=poll).json()["error"] == "expired_token"


def test_only_the_browser_that_started_can_collect_the_code(
    test_client, auth_headers, signin
) -> None:
    """The page address alone, without the cookie, shows nothing and yields nothing."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made)
    code = code_read(waiting(test_client, started))
    assert approve(test_client, auth_headers, code).status_code == 200
    address = started.headers["location"]
    test_client.cookies.clear()
    stranger = test_client.get(address, follow_redirects=False)
    assert stranger.status_code == 200 and "location" not in stranger.headers
    assert "expired" in stranger.text and code not in stranger.text
    assert test_client.get(f"{OAUTH}/authorize/wait?request=zz", follow_redirects=False).status_code == 200


def test_the_browsers_secret_cannot_be_polled_as_a_device_code(
    test_client, auth_headers, signin
) -> None:
    """An approved sign-in gives tokens only through the code exchange, never the device grant."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made)
    secret = started.headers["set-cookie"].split("=", 1)[1].split(";", 1)[0]
    assert approve(test_client, auth_headers, code_read(waiting(test_client, started))).status_code == 200
    poll = test_client.post(f"{OAUTH}/token", data={"grant_type": DEVICE_GRANT, "device_code": secret})
    assert poll.status_code == 400 and poll.json()["error"] == "expired_token"
    assert signin.grants == {}


def test_a_lapsed_signin_cannot_be_approved_or_completed(
    test_client, auth_headers, signin, monkeypatch
) -> None:
    """After five minutes the request is gone for the admin and the browser alike."""
    made = register(test_client, auth_headers)
    started = authorize(test_client, made)
    code = code_read(waiting(test_client, started))
    later = time.time() + ps.PAIR_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert approve(test_client, auth_headers, code).status_code == 404
    assert "expired" in waiting(test_client, started).text


def code_get(client, auth, made: dict) -> str:
    """Run a sign-in up to the callback and return the authorization code."""
    started = authorize(client, made)
    assert approve(client, auth, code_read(waiting(client, started))).status_code == 200
    return landing(waiting(client, started))["code"]


@pytest.mark.parametrize(
    "change",
    [
        {"code_verifier": "A" * 43},
        {"code_verifier": None},
        {"code_verifier": "short"},
        {"redirect_uri": "https://connector.example.org/other"},
        {"redirect_uri": None},
        {"resource": "https://other.example.org/mcp"},
        {"code": "mac_not-the-code"},
        {"code": None},
    ],
)
def test_the_code_is_bound_to_verifier_redirect_and_resource(
    test_client, auth_headers, signin, change
) -> None:
    """A code presented with anything other than what the sign-in fixed buys nothing."""
    made = register(test_client, auth_headers)
    code = code_get(test_client, auth_headers, made)
    refused = exchange(test_client, made, code, **change)
    assert refused.status_code == 400
    assert refused.json()["error"] in ("invalid_grant", "invalid_request")
    assert refused.headers["cache-control"] == "no-store"
    assert signin.grants == {}


def test_the_code_is_bound_to_its_client(test_client, auth_headers, signin) -> None:
    """Another registered client, proving itself correctly, cannot spend the code."""
    made = register(test_client, auth_headers)
    other = register(test_client, auth_headers, agent="other")
    code = code_get(test_client, auth_headers, made)
    refused = exchange(test_client, other, code)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_grant"
    assert signin.grants == {}


def test_a_client_must_prove_itself_at_the_token_endpoint(
    test_client, auth_headers, signin
) -> None:
    """A wrong, missing or misplaced secret is invalid_client with 401, and the code survives."""
    made = register(test_client, auth_headers)
    code = code_get(test_client, auth_headers, made)
    for change in (
        {"client_secret": "mcs_wrong"},
        {"client_secret": None},
        {"client_id": "mcp_0000000000000000"},
        {"client_id": None, "client_secret": None},
    ):
        refused = exchange(test_client, made, code, **change)
        assert refused.status_code == 401, change
        assert refused.json()["error"] == "invalid_client"
        assert refused.headers["www-authenticate"].startswith("Basic")
    assert exchange(test_client, made, code).status_code == 200


def test_a_client_may_prove_itself_with_http_basic(test_client, auth_headers, signin) -> None:
    """client_secret_basic works as well as the form, and a bad header is refused."""
    made = register(test_client, auth_headers)
    code = code_get(test_client, auth_headers, made)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }
    garbage = test_client.post(f"{OAUTH}/token", data=form, headers={"Authorization": "Basic !!!"})
    assert garbage.status_code == 401 and garbage.json()["error"] == "invalid_client"
    pair = f"{made['client_id']}:{made['client_secret']}".encode()
    basic = {"Authorization": "Basic " + base64.b64encode(pair).decode()}
    assert test_client.post(f"{OAUTH}/token", data=form, headers=basic).status_code == 200


def test_a_public_client_signs_in_with_pkce_alone(test_client, auth_headers, signin) -> None:
    """A client registered as public has no secret, and offering one is refused."""
    made = register(test_client, auth_headers, public=True)
    assert made["client_secret"] is None and made["public"] is True
    code = code_get(test_client, auth_headers, made)
    assert exchange(test_client, made, code, client_secret="mcs_invented").status_code == 401
    assert exchange(test_client, made, code).status_code == 200


def test_a_code_used_twice_revokes_what_it_bought(test_client, auth_headers, signin) -> None:
    """The second exchange fails and takes the first one's grant with it."""
    made = register(test_client, auth_headers)
    code = code_get(test_client, auth_headers, made)
    tokens = exchange(test_client, made, code).json()
    again = exchange(test_client, made, code)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert signin.grants == {}
    with pytest.raises(ps.TokenInvalidError):
        signin.grant_verify(tokens["access_token"], "messages:read", RESOURCE)


def test_a_code_lapses_after_a_minute(test_client, auth_headers, signin, monkeypatch) -> None:
    """An authorization code not exchanged promptly is worthless."""
    made = register(test_client, auth_headers)
    code = code_get(test_client, auth_headers, made)
    later = time.time() + ps.CODE_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert exchange(test_client, made, code).json()["error"] == "invalid_grant"


def renew(client, made: dict | None, refreshToken: str, **changes):
    """Send the refresh grant, as a registered client or as a device."""
    form = {"grant_type": "refresh_token", "refresh_token": refreshToken}
    if made is not None:
        form["client_id"] = made["client_id"]
        if made.get("client_secret"):
            form["client_secret"] = made["client_secret"]
    form.update(changes)
    return client.post(f"{OAUTH}/token", data={k: v for k, v in form.items() if v is not None})


def test_a_connector_grant_renews_only_for_its_own_client(
    test_client, auth_headers, signin
) -> None:
    """Rotation works with the client's proof; without it, or as another client, it does not."""
    made = register(test_client, auth_headers)
    other = register(test_client, auth_headers, agent="other")
    first = signed_in(test_client, auth_headers, made)
    assert renew(test_client, None, first["refresh_token"]).json()["error"] == "invalid_grant"
    assert renew(test_client, other, first["refresh_token"]).json()["error"] == "invalid_grant"
    wrong = renew(test_client, made, first["refresh_token"], client_secret="mcs_wrong")
    assert wrong.status_code == 401 and wrong.json()["error"] == "invalid_client"
    second = renew(test_client, made, first["refresh_token"])
    assert second.status_code == 200
    assert second.json()["grant_id"] == first["grant_id"]
    assert signin.grant_verify(second.json()["access_token"], "messages:read", RESOURCE)
    with pytest.raises(ps.TokenInvalidError):
        signin.grant_verify(first["access_token"], "messages:read", RESOURCE)


def test_a_replayed_connector_refresh_token_revokes_the_grant(
    test_client, auth_headers, signin
) -> None:
    """The reuse rule holds for connector grants as for devices."""
    made = register(test_client, auth_headers)
    first = signed_in(test_client, auth_headers, made)
    assert renew(test_client, made, first["refresh_token"]).status_code == 200
    assert renew(test_client, made, first["refresh_token"]).json()["error"] == "invalid_grant"
    assert signin.grants == {}


def test_device_pairing_is_untouched_by_connector_signin(test_client, auth_headers, signin) -> None:
    """A device still pairs, reads, posts and renews with no client and no resource."""
    register(test_client, auth_headers)
    pending = test_client.post(
        f"{OAUTH}/device_authorization",
        data={"client_id": "dot", "scope": "messages:read messages:post"},
    ).json()
    assert approve(test_client, auth_headers, pending["user_code"], agent="dot").status_code == 200
    tokens = test_client.post(
        f"{OAUTH}/token",
        data={"grant_type": DEVICE_GRANT, "device_code": pending["device_code"], "client_id": "dot"},
    ).json()
    posted = test_client.post(MESSAGES, json={"content": "hi", "author": "fake"}, headers=bearer(tokens))
    assert posted.status_code == 201 and posted.json()["author"] == "dot"
    assert test_client.get(MESSAGES, headers=bearer(tokens)).status_code == 200
    with pytest.raises(ps.TokenInvalidError):
        signin.grant_verify(tokens["access_token"], "messages:read", RESOURCE)
    renewed = renew(test_client, None, tokens["refresh_token"], client_id="dot")
    assert renewed.status_code == 200


def test_clients_are_listed_without_secrets_and_removal_revokes_their_grants(
    test_client, auth_headers, signin, tmp_path
) -> None:
    """The registry shows no secret, stores only a digest, and removal ends the client's access."""
    made = register(test_client, auth_headers)
    keep = register(test_client, auth_headers, agent="other")
    tokens = signed_in(test_client, auth_headers, made)
    kept = signed_in(test_client, auth_headers, keep)
    listed = test_client.get(f"{BASE}/clients", headers=auth_headers).json()
    assert [(c["client_id"], c["agent"], c["public"]) for c in listed] == [
        (made["client_id"], "gemini", False),
        (keep["client_id"], "other", False),
    ]
    assert all("client_secret" not in item for item in listed)
    stored = (tmp_path / "clients.json").read_text(encoding="utf-8")
    assert made["client_secret"] not in stored and made["client_id"] in stored
    assert (tmp_path / "clients.json").stat().st_mode & 0o777 == 0o600

    url = f"{BASE}/clients/{made['client_id']}"
    assert test_client.delete(url).status_code == 401
    assert test_client.delete(url, headers=auth_headers).json() == {"status": "removed"}
    assert test_client.delete(url, headers=auth_headers).status_code == 404
    with pytest.raises(ps.TokenInvalidError):
        signin.grant_verify(tokens["access_token"], "messages:read", RESOURCE)
    assert signin.grant_verify(kept["access_token"], "messages:read", RESOURCE).agent == "other"
    assert authorize(test_client, made).status_code == 400


def test_registered_clients_survive_a_restart(test_client, auth_headers, signin, tmp_path) -> None:
    """A new registry on the same file still knows the client and its secret."""
    made = register(test_client, auth_headers)
    reborn = ClientRegistry(path=tmp_path / "clients.json")
    assert reborn.client_authenticate(made["client_id"], made["client_secret"]).agent == "gemini"


@pytest.mark.parametrize(
    "redirect",
    [
        "http://connector.example.org/callback",
        "https://connector.example.org/callback#fragment",
        "https://user:pw@connector.example.org/callback",
        "connector.example.org/callback",
        "https://connector.example.org/" + "a" * 600,
    ],
)
def test_a_bad_redirect_address_cannot_be_registered(
    test_client, auth_headers, signin, redirect
) -> None:
    """Plain http beyond loopback, fragments, credentials and relative addresses are refused."""
    body = {"agent": "gemini", "redirect_uris": [redirect]}
    assert test_client.post(f"{BASE}/clients", json=body, headers=auth_headers).status_code == 422


def test_registering_needs_the_service_token(test_client, signin) -> None:
    """Clients are registered by the administrator only."""
    body = {"agent": "gemini", "redirect_uris": [CALLBACK]}
    assert test_client.post(f"{BASE}/clients", json=body).status_code == 401
    assert test_client.get(f"{BASE}/clients").status_code == 401


def test_signin_starts_are_rate_limited_like_pairings(
    test_client, auth_headers, signin, monkeypatch
) -> None:
    """One address cannot fill the table with sign-ins; the client is told to come back."""
    monkeypatch.setattr(ps, "MAX_PENDING_PER_ADDRESS", 2)
    made = register(test_client, auth_headers)
    assert authorize(test_client, made).status_code == 303
    assert authorize(test_client, made).status_code == 303
    arrived = landing(authorize(test_client, made))
    assert arrived["error"] == "temporarily_unavailable"


@pytest.mark.parametrize(
    "value",
    [
        "http://musings.example.org",
        "https://musings.example.org/api",
        "https://musings.example.org?x=1",
        "https://user:pw@musings.example.org",
        "musings.example.org",
    ],
)
def test_the_issuer_must_be_an_https_origin(monkeypatch, value) -> None:
    """A path, a query, credentials or plain http make the server refuse to start."""
    monkeypatch.setenv("MUSINGS_OAUTH_ISSUER", value)
    with pytest.raises(ValueError, match="MUSINGS_OAUTH_ISSUER"):
        MusingsSettings()


def test_the_issuer_is_normalised_and_optional(monkeypatch) -> None:
    """A trailing slash is dropped; loopback http is allowed; empty means off."""
    monkeypatch.setenv("MUSINGS_OAUTH_ISSUER", "https://musings.example.org/")
    assert MusingsSettings().oauthIssuer == "https://musings.example.org"
    monkeypatch.setenv("MUSINGS_OAUTH_ISSUER", "http://127.0.0.1:8000")
    assert MusingsSettings().oauthIssuer == "http://127.0.0.1:8000"
    monkeypatch.setenv("MUSINGS_OAUTH_ISSUER", "")
    assert MusingsSettings().oauthIssuer is None


def test_a_long_state_as_gemini_sends_is_carried_through(test_client, auth_headers, signin) -> None:
    """Gemini's state is 1,134 characters; it must come back unchanged, not be refused."""
    made = register(test_client, auth_headers)
    long = "Gm-" + "a1B2_" * 226 + "z"
    assert len(long) == 1134
    started = authorize(test_client, made, state=long)
    assert started.status_code == 303
    page = waiting(test_client, started)
    assert approve(test_client, auth_headers, code_read(page)).status_code == 200
    assert landing(waiting(test_client, started))["state"] == long
