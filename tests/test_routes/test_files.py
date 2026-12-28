"""Tests for the file-save route."""

from __future__ import annotations


def test_save_and_traversal(test_client, auth_headers, tmp_path) -> None:
    """Nested saves succeed; escapes are rejected with 400."""
    saved = test_client.post(
        "/api/v1/save",
        json={"dir": "job-1/output", "file": "report.txt", "content": "hello"},
        headers=auth_headers,
    )
    assert saved.status_code == 201
    assert saved.json()["path"] == "job-1/output/report.txt"
    assert saved.json()["bytesWritten"] == 5

    escape = test_client.post(
        "/api/v1/save",
        json={"dir": "../escape", "file": "evil.txt", "content": "x"},
        headers=auth_headers,
    )
    assert escape.status_code == 400

    absolute = test_client.post(
        "/api/v1/save",
        json={"dir": "/tmp", "file": "evil.txt", "content": "x"},
        headers=auth_headers,
    )
    assert absolute.status_code == 400

    separator = test_client.post(
        "/api/v1/save",
        json={"dir": "", "file": "sub/evil.txt", "content": "x"},
        headers=auth_headers,
    )
    assert separator.status_code == 400


def test_save_requires_auth(test_client) -> None:
    """Unauthenticated saves are rejected with 401."""
    response = test_client.post(
        "/api/v1/save", json={"dir": "", "file": "a.txt", "content": "x"}
    )
    assert response.status_code == 401


BINARY_PAYLOAD: bytes = bytes(range(256)) * 512


def test_files_put_get_roundtrip(test_client, auth_headers, tmp_path) -> None:
    """Raw bytes survive a PUT and GET unchanged, with a matching digest."""
    import hashlib

    stored = test_client.put(
        "/api/v1/files/run/out/scene1.png", content=BINARY_PAYLOAD, headers=auth_headers
    )
    assert stored.status_code == 201
    assert stored.json() == {
        "path": "run/out/scene1.png",
        "bytesWritten": len(BINARY_PAYLOAD),
        "sha256": hashlib.sha256(BINARY_PAYLOAD).hexdigest(),
    }
    assert (tmp_path / "run" / "out" / "scene1.png").read_bytes() == BINARY_PAYLOAD

    fetched = test_client.get("/api/v1/files/run/out/scene1.png", headers=auth_headers)
    assert fetched.status_code == 200
    assert fetched.content == BINARY_PAYLOAD
    assert fetched.headers["content-type"] == "image/png"


def test_files_put_overwrites_and_leaves_no_partial(test_client, auth_headers, tmp_path) -> None:
    """A second PUT replaces the file, and no temporary file remains."""
    test_client.put("/api/v1/files/a.bin", content=b"first", headers=auth_headers)
    test_client.put("/api/v1/files/a.bin", content=b"second", headers=auth_headers)
    assert (tmp_path / "a.bin").read_bytes() == b"second"
    assert [entry.name for entry in tmp_path.iterdir()] == ["a.bin"]


def test_files_listing(test_client, auth_headers) -> None:
    """A directory path returns a sorted JSON listing, as does the base."""
    test_client.put("/api/v1/files/run/b.png", content=b"12345", headers=auth_headers)
    test_client.put("/api/v1/files/run/a.json", content=b"{}", headers=auth_headers)
    test_client.put("/api/v1/files/run/sub/c.txt", content=b"x", headers=auth_headers)

    listing = test_client.get("/api/v1/files/run", headers=auth_headers)
    assert listing.status_code == 200
    body = listing.json()
    assert body["path"] == "run"
    assert [(e["name"], e["kind"], e["bytes"]) for e in body["entries"]] == [
        ("a.json", "file", 2),
        ("b.png", "file", 5),
        ("sub", "dir", 0),
    ]
    assert body["entries"][0]["modifiedAt"].endswith("+00:00")

    for rootUrl in ("/api/v1/files", "/api/v1/files/"):
        root = test_client.get(rootUrl, headers=auth_headers)
        assert root.status_code == 200
        assert root.json()["path"] == ""
        assert [e["name"] for e in root.json()["entries"]] == ["run"]


def test_files_missing_is_404(test_client, auth_headers) -> None:
    """A path with nothing behind it is a 404."""
    response = test_client.get("/api/v1/files/nope/missing.png", headers=auth_headers)
    assert response.status_code == 404


def test_files_reject_escapes(test_client, auth_headers, tmp_path) -> None:
    """Parent, absolute, and symlink escapes are 400 on both verbs."""
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret")
    (tmp_path / "link").symlink_to(tmp_path.parent)

    for escapePath in ("%2e%2e/outside-secret.txt", "a/%2e%2e/%2e%2e/x", "/etc/passwd",
                       "link/outside-secret.txt"):
        url = f"/api/v1/files/{escapePath}"
        assert test_client.get(url, headers=auth_headers).status_code == 400, escapePath
        put = test_client.put(url, content=b"evil", headers=auth_headers)
        assert put.status_code == 400, escapePath
    assert outside.read_text() == "secret"


def test_files_put_onto_directory_is_409(test_client, auth_headers) -> None:
    """A directory, the base, or a path under a file cannot be a target."""
    test_client.put("/api/v1/files/run/a.bin", content=b"x", headers=auth_headers)
    onDirectory = test_client.put("/api/v1/files/run", content=b"x", headers=auth_headers)
    assert onDirectory.status_code == 409
    onBase = test_client.put("/api/v1/files/", content=b"x", headers=auth_headers)
    assert onBase.status_code == 409
    underFile = test_client.put("/api/v1/files/run/a.bin/b", content=b"x", headers=auth_headers)
    assert underFile.status_code == 409


def test_files_require_auth(test_client) -> None:
    """Unauthenticated reads, listings, and writes are rejected with 401."""
    assert test_client.get("/api/v1/files/a.bin").status_code == 401
    assert test_client.get("/api/v1/files").status_code == 401
    assert test_client.put("/api/v1/files/a.bin", content=b"x").status_code == 401


def grant_pair(test_client, auth_headers, scopes: list[str]) -> dict[str, str]:
    """Pair an agent with the scopes given and return its bearer header."""
    begun = test_client.post(
        "/api/v1/oauth/device_authorization", data={"client_id": "rudolph", "scope": " ".join(scopes)}
    ).json()
    approved = test_client.post(
        "/api/v1/pairing/approve",
        json={"user_code": begun["user_code"], "agent": "rudolph", "scopes": scopes},
        headers=auth_headers,
    )
    assert approved.status_code == 200, approved.text
    tokens = test_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": begun["device_code"],
        },
    ).json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def state_plant(tmp_path) -> None:
    """Put the server's own state, and some of an agent's files, under the base directory."""
    for path, content in (
        ("pairing-grants.json", "{}"),
        ("pairing-grants.json.part", "{}"),
        ("oauth-clients.json", "{}"),
        ("connector/key", "secret"),
        ("rooms/main/current.jsonl", "{}"),
        (".hidden", "x"),
        ("harbor/.cache/thumb", "x"),
        ("harbor/storyboard.md", "# plan"),
        ("harbor/rooms/layout.json", '{"entries": []}'),
        ("harbor/out/scene1.png", "not really a png"),
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def test_a_grant_that_may_read_files_browses_the_drop_box_and_none_of_the_servers_state(
    test_client, auth_headers, tmp_path, monkeypatch
) -> None:
    """files:read lists and opens what agents saved; what the server keeps for itself is not there."""
    from app.core.config import settings_get

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    state_plant(tmp_path)
    reader = grant_pair(test_client, auth_headers, ["messages:read", "files:read"])

    top = test_client.get("/api/v1/files", headers=reader)
    assert top.status_code == 200 and top.headers["x-musings-entry"] == "directory"
    assert [entry["name"] for entry in top.json()["entries"]] == ["harbor"]
    inside = test_client.get("/api/v1/files/harbor", headers=reader).json()
    assert [(entry["name"], entry["kind"]) for entry in inside["entries"]] == [
        ("out", "dir"),
        ("rooms", "dir"),
        ("storyboard.md", "file"),
    ], "a directory named like the server's is the agent's own below the top, and dot names are hidden"

    opened = test_client.get("/api/v1/files/harbor/storyboard.md", headers=reader)
    assert opened.status_code == 200 and opened.text == "# plan"
    assert opened.headers["x-musings-entry"] == "file"
    assert opened.headers["x-content-type-options"] == "nosniff"
    listed_alike = test_client.get("/api/v1/files/harbor/rooms/layout.json", headers=reader)
    assert listed_alike.headers["x-musings-entry"] == "file", "a JSON file is told from a listing"

    for path in (
        "pairing-grants.json",
        "pairing-grants.json.part",
        "oauth-clients.json",
        "connector",
        "connector/key",
        "rooms",
        "rooms/main/current.jsonl",
        ".hidden",
        "harbor/.cache",
        "harbor/.cache/thumb",
        "harbor/../connector/key",
        "harbor/%2e%2e/pairing-grants.json",
    ):
        refused = test_client.get(f"/api/v1/files/{path}", headers=reader)
        assert refused.status_code in (400, 404), (path, refused.status_code)
        assert "secret" not in refused.text
    assert test_client.get("/api/v1/files/no-such", headers=reader).status_code == 404

    everything = test_client.get("/api/v1/files", headers=auth_headers).json()["entries"]
    assert {"pairing-grants.json", "connector", "rooms", ".hidden"} <= {e["name"] for e in everything}
    assert test_client.get("/api/v1/files/connector/key", headers=auth_headers).text == "secret"


def test_reading_files_is_for_a_grant_that_was_given_it_and_is_not_writing(
    test_client, auth_headers, tmp_path, monkeypatch
) -> None:
    """Neither the other scopes nor files:read let a grant save, overwrite or upload."""
    from app.core.config import settings_get

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    state_plant(tmp_path)
    others = grant_pair(test_client, auth_headers, ["messages:read", "messages:post", "rooms:manage"])
    reader = grant_pair(test_client, auth_headers, ["messages:read", "files:read"])

    for path in ("/api/v1/files", "/api/v1/files/harbor/storyboard.md"):
        refused = test_client.get(path, headers=others)
        assert refused.status_code == 403 and "files:read" in refused.json()["detail"], path
    for bearer, refusal in ((reader, 403), (others, 403), ({}, 401)):
        put = test_client.put("/api/v1/files/harbor/new.txt", content=b"x", headers=bearer)
        save = test_client.post(
            "/api/v1/save", json={"dir": "harbor", "file": "new.txt", "content": "x"}, headers=bearer
        )
        assert put.status_code == refusal and save.status_code == refusal, bearer
    assert not (tmp_path / "harbor" / "new.txt").exists()
    assert test_client.put("/api/v1/files/harbor/new.txt", content=b"x", headers=auth_headers).status_code == 201


def test_every_state_file_the_server_keeps_under_the_base_is_on_the_private_list() -> None:
    """The names are taken from where each is defined, so a rename cannot uncover one."""
    from app.api.v1.routes.files import PRIVATE_NAMES
    from app.core.config import CONNECTOR_KEY_DIR_NAME, ROOMS_DIR_NAME
    from app.models.pairing import ALL_SCOPES, CONNECTOR_SCOPES
    from app.services.oauth_clients import CLIENTS_FILE_NAME
    from app.services.pairing_store import GRANTS_FILE_NAME

    assert set(PRIVATE_NAMES) == {ROOMS_DIR_NAME, CONNECTOR_KEY_DIR_NAME, GRANTS_FILE_NAME, CLIENTS_FILE_NAME}
    assert "files:read" in ALL_SCOPES and "files:read" not in CONNECTOR_SCOPES


def test_a_grant_that_may_write_files_saves_them_but_never_over_the_servers_state(
    test_client, auth_headers, tmp_path, monkeypatch
) -> None:
    """files:write saves and uploads in the drop box; the server's own places are refused, however spelled."""
    from app.core.config import settings_get

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    state_plant(tmp_path)
    writer = grant_pair(test_client, auth_headers, ["messages:read", "files:write"])

    put = test_client.put("/api/v1/files/dot/out/sketch.png", content=b"\x89PNG", headers=writer)
    assert put.status_code == 201 and put.json()["bytesWritten"] == 4
    saved = test_client.post(
        "/api/v1/save", json={"dir": "dot", "file": "notes.md", "content": "hi"}, headers=writer
    )
    assert saved.status_code == 201
    assert (tmp_path / "dot" / "out" / "sketch.png").read_bytes() == b"\x89PNG"
    assert (tmp_path / "dot" / "notes.md").read_text() == "hi"

    before = {
        path: (tmp_path / path).read_text()
        for path in ("pairing-grants.json", "oauth-clients.json", "connector/key", "rooms/main/current.jsonl")
    }
    for path in (
        "pairing-grants.json",
        "pairing-grants.json.part",
        "oauth-clients.json",
        "connector/key",
        "connector/new",
        "rooms/main/current.jsonl",
        "rooms/other/current.jsonl",
        ".profile",
        "dot/.ssh/authorized_keys",
        "dot/../connector/key",
        "dot/%2e%2e/pairing-grants.json",
    ):
        refused = test_client.put(f"/api/v1/files/{path}", content=b"owned", headers=writer)
        assert refused.status_code in (400, 403), (path, refused.status_code)
    for directory, name in (("", "pairing-grants.json"), ("connector", "key"), ("rooms/main", "x"), ("dot", ".env")):
        refused = test_client.post(
            "/api/v1/save", json={"dir": directory, "file": name, "content": "owned"}, headers=writer
        )
        assert refused.status_code in (400, 403, 422), (directory, name, refused.status_code)
    assert before == {path: (tmp_path / path).read_text() for path in before}
    assert not (tmp_path / "connector" / "new").exists() and not (tmp_path / ".profile").exists()

    assert test_client.get("/api/v1/files/dot/notes.md", headers=writer).status_code == 403, "writing is not reading"
    reader = grant_pair(test_client, auth_headers, ["messages:read", "files:read"])
    assert test_client.put("/api/v1/files/dot/x", content=b"x", headers=reader).status_code == 403
    admin = test_client.put("/api/v1/files/connector/key", content=b"rotated", headers=auth_headers)
    assert admin.status_code == 201, "the service token still writes anywhere under the base"


def test_the_administrator_adds_scopes_to_a_grant_that_already_exists(
    test_client, auth_headers, tmp_path, monkeypatch
) -> None:
    """A grant paired before a scope existed is given it in place, and its tokens carry it at once."""
    from app.core.config import settings_get

    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    agent = grant_pair(test_client, auth_headers, ["messages:read", "messages:post"])
    grantId = test_client.get("/api/v1/pairing/grants", headers=auth_headers).json()[0]["grant_id"]
    assert test_client.get("/api/v1/files", headers=agent).status_code == 403

    path = f"/api/v1/pairing/grants/{grantId}/scopes"
    widened = test_client.post(path, json={"add": ["files:read", "files:write"]}, headers=auth_headers)
    assert widened.status_code == 200, widened.text
    assert widened.json()["scopes"] == ["files:read", "files:write", "messages:post", "messages:read"]
    assert test_client.get("/api/v1/files", headers=agent).status_code == 200
    assert test_client.put("/api/v1/files/dot/a.txt", content=b"a", headers=agent).status_code == 201
    again = test_client.post(path, json={"add": ["files:read"]}, headers=auth_headers)
    assert again.json()["scopes"] == widened.json()["scopes"], "adding what it has changes nothing"

    assert test_client.post(path, json={"add": ["files:read"]}, headers=agent).status_code == 401
    assert test_client.post(path, json={"add": ["shell"]}, headers=auth_headers).status_code == 422
    assert test_client.post(path, json={"add": []}, headers=auth_headers).status_code == 422
    missing = "/api/v1/pairing/grants/nope/scopes"
    assert test_client.post(missing, json={"add": ["files:read"]}, headers=auth_headers).status_code == 404
