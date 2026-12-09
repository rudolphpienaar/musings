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
