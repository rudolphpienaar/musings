"""Tests for read links: one file, fetched without a token, until the link lapses."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.services.file_tickets import LINK_SECONDS, FileTickets, file_tickets_get
from tests.conftest import houseFiles_get
from tests.test_routes.test_users import user_pair

API = "/api/v1"
FILM = bytes(range(256)) * 40


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn pairing on for the test."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)


@pytest.fixture
def tickets(test_client: TestClient) -> FileTickets:
    """Give the app tickets of its own, so that no test sees another's."""
    held = FileTickets()
    test_client.app.dependency_overrides[file_tickets_get] = lambda: held
    return held


def file_put(client: TestClient, headers: dict[str, str], path: str, content: bytes) -> None:
    """Save ``content`` at ``path`` with the service token."""
    saved = client.put(f"{API}/files/{path}", content=content, headers=headers)
    assert saved.status_code == 201, saved.text


def link_ask(client: TestClient, headers: dict[str, str], path: str) -> dict:
    """Ask for a link to ``path`` and return what was issued."""
    issued = client.post(f"{API}/links", json={"path": path}, headers=headers)
    assert issued.status_code == 201, issued.text
    return issued.json()


def test_a_link_fetches_the_file_with_no_token(test_client: TestClient, auth_headers, tickets) -> None:
    """The address alone is enough, and it names the file for whoever saves it."""
    file_put(test_client, auth_headers, "preview/reel v7.mp4", FILM)
    issued = link_ask(test_client, auth_headers, "preview/reel v7.mp4")

    assert issued["path"] == "preview/reel v7.mp4" and issued["expiresIn"] == int(LINK_SECONDS)
    assert issued["plays"] is True
    assert issued["url"].startswith(f"{API}/links/") and issued["url"].endswith("/reel%20v7.mp4")
    fetched = test_client.get(issued["url"])
    assert fetched.status_code == 200 and fetched.content == FILM
    assert fetched.headers["content-type"] == "video/mp4"
    assert fetched.headers["content-disposition"].startswith("inline")
    assert "reel" in fetched.headers["content-disposition"]


def test_a_link_answers_again_and_gives_the_part_asked_for(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """A player asks for a film a piece at a time, and a downloader resumes; neither spends the link."""
    file_put(test_client, auth_headers, "reel.mp4", FILM)
    url = link_ask(test_client, auth_headers, "reel.mp4")["url"]

    whole = test_client.get(url)
    assert whole.headers["accept-ranges"] == "bytes"
    part = test_client.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == FILM[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(FILM)}"
    rest = test_client.get(url, headers={"Range": f"bytes={len(FILM) - 10}-"})
    assert rest.status_code == 206 and rest.content == FILM[-10:]
    assert test_client.get(url).content == FILM


def test_a_link_lapses(test_client: TestClient, auth_headers, tickets, monkeypatch) -> None:
    """After its time the address answers as if it had never been."""
    file_put(test_client, auth_headers, "reel.mp4", FILM)
    url = link_ask(test_client, auth_headers, "reel.mp4")["url"]
    assert test_client.get(url).status_code == 200

    later = __import__("time").time() + LINK_SECONDS + 1
    monkeypatch.setattr("app.services.file_tickets.time.time", lambda: later)
    assert test_client.get(url).status_code == 404


def test_an_unknown_link_and_a_one_use_ticket_are_not_links(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """A guessed secret opens nothing, and a ticket for one fetch cannot be used as a link, nor a link as a ticket."""
    file_put(test_client, auth_headers, "reel.mp4", FILM)
    assert test_client.get(f"{API}/links/not-a-secret/reel.mp4").status_code == 404

    once = tickets.ticket_issue("reel.mp4", "GET", "dot")
    assert test_client.get(f"{API}/links/{once}/reel.mp4").status_code == 404
    assert test_client.get(f"{API}/tickets/{once}").status_code == 200, "the ticket was left unspent"

    secret = link_ask(test_client, auth_headers, "reel.mp4")["url"].split("/")[-2]
    assert test_client.get(f"{API}/tickets/{secret}").status_code == 404
    assert test_client.put(f"{API}/tickets/{secret}", content=b"x").status_code == 404
    assert test_client.get(f"{API}/files/reel.mp4", headers=auth_headers).content == FILM


def test_the_name_in_the_address_does_not_choose_the_file(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """The secret says which file; another name on the end fetches the same one and no other."""
    file_put(test_client, auth_headers, "reel.mp4", FILM)
    file_put(test_client, auth_headers, "other.txt", b"another file")
    secret = link_ask(test_client, auth_headers, "reel.mp4")["url"].split("/")[-2]
    assert test_client.get(f"{API}/links/{secret}/other.txt").content == FILM


def test_only_sound_and_film_are_served_for_showing(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """A page of markup or a drawing with script, opened on the page's own origin, could take its grant."""
    page = b"<script>window.planted = 1</script>"
    for path in ("notes.html", "drawing.svg", "sheet.pdf", "noending", "film.mp4.html"):
        file_put(test_client, auth_headers, path, page)
        issued = link_ask(test_client, auth_headers, path)
        fetched = test_client.get(issued["url"])
        assert issued["plays"] is False, path
        assert fetched.headers["content-type"] == "application/octet-stream", path
        assert fetched.headers["content-disposition"].startswith("attachment"), path
    for path, kind in (("a.webm", "video/webm"), ("b.MP3", "audio/mpeg"), ("c.wav", "audio/wav")):
        file_put(test_client, auth_headers, path, FILM)
        fetched = test_client.get(link_ask(test_client, auth_headers, path)["url"])
        assert fetched.headers["content-type"] == kind
        assert fetched.headers["content-disposition"].startswith("inline")


def test_every_answer_of_a_link_is_sandboxed_and_not_sniffed(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """Whatever the file holds, the browser is told to give it no script, no origin and no second guess."""
    file_put(test_client, auth_headers, "reel.mp4", b"<html><script>1</script>")
    url = link_ask(test_client, auth_headers, "reel.mp4")["url"]
    for fetched in (test_client.get(url), test_client.get(url, headers={"Range": "bytes=0-3"})):
        assert fetched.headers["x-content-type-options"] == "nosniff"
        assert fetched.headers["content-security-policy"].startswith("sandbox;")
        assert fetched.headers["referrer-policy"] == "no-referrer"
        assert "no-store" in fetched.headers["cache-control"]


def test_download_serves_even_a_film_for_saving(
    test_client: TestClient, auth_headers, tickets
) -> None:
    """The same link saves the file when asked to, under the file's own name."""
    file_put(test_client, auth_headers, "preview/reel.mp4", FILM)
    url = link_ask(test_client, auth_headers, "preview/reel.mp4")["url"]
    saved = test_client.get(f"{url}?download=1")
    assert saved.content == FILM and saved.headers["content-type"] == "application/octet-stream"
    assert saved.headers["content-disposition"] == 'attachment; filename="reel.mp4"'


def test_a_link_is_issued_only_for_a_file_the_caller_may_read(
    test_client: TestClient, auth_headers, tickets, paired, tmp_path
) -> None:
    """No token, no scope, no such file, a folder, a way out of the base, the server's own state: no link."""
    file_put(test_client, auth_headers, "harbor/plan.md", b"plan")
    (tmp_path / "pairing-grants.json").write_text("{}", encoding="utf-8")
    body = {"path": "harbor/plan.md"}

    assert test_client.post(f"{API}/links", json=body).status_code == 401
    poster = user_pair(test_client, auth_headers, "scribe", ["messages:read", "messages:post"], home=False)
    assert test_client.post(f"{API}/links", json=body, headers=poster).status_code == 403
    reader = user_pair(test_client, auth_headers, "dot", ["messages:read", "files:read"], home=False)
    assert test_client.post(f"{API}/links", json=body, headers=reader).status_code == 201

    for path, expected in (
        ("harbor/missing.md", 404),
        ("harbor", 404),
        ("../outside.txt", 400),
        ("/etc/passwd", 400),
        ("pairing-grants.json", 404),
    ):
        for headers in (auth_headers, reader):
            refused = test_client.post(f"{API}/links", json={"path": path}, headers=headers)
            assert refused.status_code == expected, (path, refused.text)
    assert tickets.tickets and all(held.path == "harbor/plan.md" for held in tickets.tickets.values())


def test_a_confined_users_link_reaches_their_own_folder_and_nothing_else(
    test_client: TestClient, auth_headers, tickets, paired
) -> None:
    """A user's paths lie under their folder, for a link as for a read; another's file is not there to link."""
    file_put(test_client, auth_headers, "harbor/plan.md", b"everyone's plan")
    file_put(test_client, auth_headers, "users/reza/song.mp3", b"reza's song")
    reza = user_pair(test_client, auth_headers, "reza", ["messages:read", "files:read"])

    issued = link_ask(test_client, reza, "song.mp3")
    assert issued["path"] == "song.mp3" and test_client.get(issued["url"]).content == b"reza's song"
    for path, expected in (("harbor/plan.md", 404), ("../../harbor/plan.md", 400), ("users/reza/song.mp3", 404)):
        refused = test_client.post(f"{API}/links", json={"path": path}, headers=reza)
        assert refused.status_code == expected, (path, refused.text)
    assert test_client.get(f"{API}/links", headers=reza).status_code in (404, 405)


def test_a_link_stops_answering_when_the_file_is_gone(
    test_client: TestClient, auth_headers, tickets, tmp_path
) -> None:
    """The link names a path, not a copy: when the file goes, so does what the link fetched."""
    file_put(test_client, auth_headers, "reel.mp4", FILM)
    url = link_ask(test_client, auth_headers, "reel.mp4")["url"]
    (houseFiles_get(tmp_path) / "reel.mp4").unlink()
    assert test_client.get(url).status_code == 404
