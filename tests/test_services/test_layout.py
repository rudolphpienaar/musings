"""Tests for the layout by organisation, and for the move of a flat base directory into it."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings_get
from app.main import app_create
from app.services import message_store as ms
from app.services import org_rings
from app.services import room_registry as rr
from app.services.file_store import LEDGER_FILE_NAME, FileStore, file_store_get
from app.services.layout import (
    JOURNAL_FILE_NAME,
    LAYOUT_FILE_NAME,
    LAYOUT_VERSION,
    Layout,
    LayoutError,
    layout_migrate,
    moves_plan,
)
from app.services.message_store import MessageStore
from app.services.pairing_store import PairingStore, pairing_store_get
from app.services.room_registry import RoomRegistry
from tests.test_routes.test_users import ALL, API, user_pair

# A base directory as the server kept it before the layout: what lies where, and what it holds.
FLAT: dict[str, str] = {
    "rooms/main/current.jsonl": "main log\n",
    "rooms/main/archive/2026-12-01.jsonl": "old main\n",
    "rooms/main/topic.txt": "the main room",
    "rooms/dharma/current.jsonl": "dharma log\n",
    "rooms/dharma/saved/cut-7.jsonl": "a saved copy\n",
    "rooms/reza/current.jsonl": "reza log\n",
    "users/reza/video/transcript.txt": "hers",
    "users/reza/notes.md": "also hers",
    "preview/reel-v7.mp4": "film",
    "audio/narration/v7.mp3": "sound",
    "dot-shot-plan.adoc": "a loose file",
    ".hidden/cache": "a loose dot folder",
    "pairing-grants.json": '{"grants": []}',
    "pairing-grants.json.tmp": "half written",
    "oauth-clients.json": "{}",
    "connector/key": "secret",
    "EOT": "",
}
# Where each of those is afterwards.
MOVED: dict[str, str] = {
    "rooms/main/current.jsonl": "orgs/musings/main/current.jsonl",
    "rooms/main/archive/2026-12-01.jsonl": "orgs/musings/main/archive/2026-12-01.jsonl",
    "rooms/main/topic.txt": "orgs/musings/main/topic.txt",
    "rooms/dharma/current.jsonl": "orgs/musings/dharma/current.jsonl",
    "rooms/dharma/saved/cut-7.jsonl": "orgs/musings/dharma/saved/cut-7.jsonl",
    "rooms/reza/current.jsonl": "orgs/reza/reza/current.jsonl",
    "users/reza/video/transcript.txt": "orgs/reza/files/video/transcript.txt",
    "users/reza/notes.md": "orgs/reza/files/notes.md",
    "preview/reel-v7.mp4": "orgs/musings/files/preview/reel-v7.mp4",
    "audio/narration/v7.mp3": "orgs/musings/files/audio/narration/v7.mp3",
    "dot-shot-plan.adoc": "orgs/musings/files/dot-shot-plan.adoc",
    ".hidden/cache": "orgs/musings/files/.hidden/cache",
    "pairing-grants.json": "pairing-grants.json",
    "pairing-grants.json.tmp": "pairing-grants.json.tmp",
    "oauth-clients.json": "oauth-clients.json",
    "connector/key": "connector/key",
    "EOT": "EOT",
}


def flat_plant(base: Path) -> None:
    """Lay out a flat base directory, with a ledger that names files of both kinds."""
    for path, content in FLAT.items():
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        (base / path).write_text(content, encoding="utf-8")
    lines = [
        {"path": "preview/reel-v7.mp4", "agent": "agy-mac", "verified": True, "modifiedNs": 1},
        {"path": "users/reza/notes.md", "agent": "reza", "verified": True, "modifiedNs": 2},
        {"path": "users/ghost/x.txt", "agent": "dot", "verified": False, "modifiedNs": 3},
    ]
    text = "".join(json.dumps(line) + "\n" for line in lines) + "not json at all\n"
    (base / LEDGER_FILE_NAME).write_text(text, encoding="utf-8")


def tree_read(base: Path) -> dict[str, str]:
    """Give every file under a directory, by its path, as the digest of what it holds."""
    return {
        str(path.relative_to(base)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(base.rglob("*"))
        if path.is_file()
    }


def test_a_flat_base_directory_is_moved_whole_and_nothing_in_it_is_changed(tmp_path: Path) -> None:
    """Every file is where the layout says, byte for byte, with its date; the server's records stay put."""
    flat_plant(tmp_path)
    before = tree_read(tmp_path)
    os.utime(tmp_path / "preview" / "reel-v7.mp4", ns=(1, 1))

    report = layout_migrate(tmp_path)

    assert report.outcome == "migrated"
    after = tree_read(tmp_path)
    for old, new in MOVED.items():
        assert after[new] == before[old], old
    extras = {LAYOUT_FILE_NAME, f"orgs/musings/files/{LEDGER_FILE_NAME}", f"orgs/reza/files/{LEDGER_FILE_NAME}"}
    assert set(after) == set(MOVED.values()) | extras
    assert not (tmp_path / "rooms").exists() and not (tmp_path / "users").exists()
    assert not (tmp_path / JOURNAL_FILE_NAME).exists()
    assert (tmp_path / "orgs/musings/files/preview/reel-v7.mp4").stat().st_mtime_ns == 1
    marker = json.loads((tmp_path / LAYOUT_FILE_NAME).read_text())
    assert marker["layout"] == LAYOUT_VERSION
    assert {"source": "rooms/reza", "target": "orgs/reza/reza"} in marker["moves"]
    assert {"source": "users/reza", "target": "orgs/reza/files"} in marker["moves"]
    assert [(move.source, move.target) for move in report.moves] == [
        (each["source"], each["target"]) for each in marker["moves"]
    ]


def test_each_organisation_is_given_the_ledger_lines_about_its_own_files(tmp_path: Path) -> None:
    """A user's lines go with the user's files, renamed; the rest, and what cannot be read, stay."""
    flat_plant(tmp_path)
    layout_migrate(tmp_path)
    house = (tmp_path / "orgs/musings/files" / LEDGER_FILE_NAME).read_text().splitlines()
    hers = (tmp_path / "orgs/reza/files" / LEDGER_FILE_NAME).read_text().splitlines()
    assert [json.loads(line)["path"] for line in house[:2]] == ["preview/reel-v7.mp4", "users/ghost/x.txt"]
    assert house[2] == "not json at all"
    assert [json.loads(line) for line in hers] == [
        {"path": "notes.md", "agent": "reza", "verified": True, "modifiedNs": 2}
    ]


def test_moving_twice_moves_once(tmp_path: Path) -> None:
    """A base directory already in the layout is left exactly as it is."""
    flat_plant(tmp_path)
    layout_migrate(tmp_path)
    once = tree_read(tmp_path)
    assert layout_migrate(tmp_path).outcome == "current"
    assert tree_read(tmp_path) == once


def test_a_new_base_directory_is_made_in_the_layout_with_nothing_to_move(tmp_path: Path) -> None:
    """An empty base, and one not there yet, start in the layout."""
    for base in (tmp_path / "empty", tmp_path / "not" / "there"):
        (tmp_path / "empty").mkdir(exist_ok=True)
        report = layout_migrate(base)
        assert (report.outcome, report.moves) == ("fresh", [])
        assert json.loads((base / LAYOUT_FILE_NAME).read_text())["layout"] == LAYOUT_VERSION
        assert (base / "orgs" / "musings" / "files").is_dir()


@pytest.mark.parametrize(
    ("fault", "says"),
    [
        ("journal", "cut short"),
        ("half", "both orgs"),
        ("stray-room", "Not folders"),
        ("stray-user", "Not folders"),
        ("user-musings", "rename that user"),
        ("room-files", "rename that room"),
        ("version", "names layout 99"),
    ],
)
def test_a_base_directory_in_doubt_is_refused_and_not_touched(tmp_path: Path, fault: str, says: str) -> None:
    """Whatever the migration cannot be sure of, it names and leaves alone: nothing has moved."""
    flat_plant(tmp_path)
    if fault == "journal":
        (tmp_path / JOURNAL_FILE_NAME).write_text("{}")
    elif fault == "half":
        (tmp_path / "orgs" / "musings").mkdir(parents=True)
    elif fault == "stray-room":
        (tmp_path / "rooms" / "notes.txt").write_text("x")
    elif fault == "stray-user":
        (tmp_path / "users" / "notes.txt").write_text("x")
    elif fault == "user-musings":
        (tmp_path / "users" / "musings").mkdir()
    elif fault == "room-files":
        (tmp_path / "rooms" / "files").mkdir()
    elif fault == "version":
        (tmp_path / LAYOUT_FILE_NAME).write_text('{"layout": 99}')
    before = tree_read(tmp_path)
    with pytest.raises(LayoutError, match=says):
        layout_migrate(tmp_path)
    assert tree_read(tmp_path) == before
    assert (tmp_path / "rooms" / "main").is_dir() and (tmp_path / "users" / "reza").is_dir()


def test_the_plan_refuses_a_place_that_is_already_taken(tmp_path: Path) -> None:
    """A rename is never made onto something that is there."""
    (tmp_path / "rooms" / "main").mkdir(parents=True)
    (tmp_path / "orgs" / "musings" / "main").mkdir(parents=True)
    with pytest.raises(LayoutError, match="in the way: orgs/musings/main"):
        moves_plan(tmp_path)


def test_a_clients_path_and_its_place_on_disk_are_each_found_from_the_other(tmp_path: Path) -> None:
    """Shared files, a user's files, a room and the server's records all go there and back."""
    layout = Layout(tmp_path)
    (tmp_path / "orgs" / "reza" / "reza").mkdir(parents=True)
    for spelt, place in {
        "preview/reel.mp4": "orgs/musings/files/preview/reel.mp4",
        "users/reza/art/one.txt": "orgs/reza/files/art/one.txt",
        "users/reza": "orgs/reza/files",
        "rooms/main/current.jsonl": "orgs/musings/main/current.jsonl",
        "rooms/reza/current.jsonl": "orgs/reza/reza/current.jsonl",
        "pairing-grants.json": "pairing-grants.json",
        "connector/key": "connector/key",
        "": "orgs/musings/files",
    }.items():
        found = layout.place_find(tuple(part for part in spelt.split("/") if part))
        assert found is not None and found.path == tmp_path.resolve() / place, spelt
        assert layout.name_derive(found.path) == spelt
    assert layout.place_find(("users",)) is None and layout.place_find(("rooms",)) is None


def test_two_organisations_may_each_have_a_room_of_one_name(tmp_path: Path) -> None:
    """Rooms are known by organisation and name since 0.41.0, so the same name twice is two rooms."""
    for org in ("films", "reza"):
        (tmp_path / org / "sketches").mkdir(parents=True)
    registry = RoomRegistry()
    assert registry.orgs_open(tmp_path, "musings") == 2
    assert [ref.address for ref in registry.refs_list()] == ["films/sketches", "reza/sketches"]
    with pytest.raises(rr.RoomAmbiguousError, match="films, reza"):
        registry.room_find("sketches")
    assert registry.room_find("sketches", prefer="reza") == rr.RoomRef("reza", "sketches")


def test_the_registry_makes_a_users_room_in_the_users_organisation(tmp_path: Path) -> None:
    """A room goes into the house organisation unless another is named, and files is never a room."""
    (tmp_path / "musings" / "files").mkdir(parents=True)
    registry = RoomRegistry()
    assert registry.orgs_open(tmp_path, "musings") == 0
    registry.room_create("sketches")
    registry.room_create("reza", "reza")
    assert (tmp_path / "musings" / "sketches").is_dir() and (tmp_path / "reza" / "reza").is_dir()
    with pytest.raises(rr.RoomReservedError):
        registry.room_create("files")
    again = RoomRegistry()
    assert again.orgs_open(tmp_path, "musings") == 2 and again.names_list() == ["reza", "sketches"]


def test_a_room_cannot_take_the_name_kept_for_an_organisations_files(test_client: TestClient, auth_headers) -> None:
    """Asking for the room files is refused, and is not answered with the main room as asking for main is."""
    refused = test_client.post(f"{API}/rooms", json={"name": "files"}, headers=auth_headers)
    assert refused.status_code == 422 and "files" in refused.json()["detail"]
    assert test_client.post(f"{API}/rooms", json={"name": "main"}, headers=auth_headers).status_code == 200
    assert [room["name"] for room in test_client.get(f"{API}/rooms", headers=auth_headers).json()] == ["main"]


def served(base: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Build the real application over a base directory, as a new process would find it."""
    monkeypatch.setattr(settings_get(), "musingsBaseDir", base)
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(ms, "MESSAGE_STORE", MessageStore())
    monkeypatch.setattr(rr, "ROOM_REGISTRY", RoomRegistry())
    monkeypatch.setattr(org_rings, "ORG_RINGS", org_rings.OrgRings())
    app = app_create()
    pairing = PairingStore(path=base / "pairing-grants.json")
    files = FileStore(base)
    app.dependency_overrides[pairing_store_get] = lambda: pairing
    app.dependency_overrides[file_store_get] = lambda: files
    return TestClient(app)


def flat_restore(base: Path) -> None:
    """Put a base directory back as the server kept it before the layout.

    This is the flat layout written out by hand: rooms under ``rooms``, a
    user's files under ``users/NAME``, the shared files loose at the top,
    and one ledger for all of them.
    """
    orgs = base / "orgs"
    ledger: list[str] = []
    for org in sorted(orgs.iterdir()):
        for folder in sorted(org.iterdir()):
            if folder.name != "files":
                (base / "rooms").mkdir(exist_ok=True)
                folder.rename(base / "rooms" / folder.name)
                continue
            own = folder / LEDGER_FILE_NAME
            if own.exists():
                for line in own.read_text().splitlines():
                    item = json.loads(line)
                    if org.name != "musings":
                        item["path"] = f"users/{org.name}/{item['path']}"
                    ledger.append(json.dumps(item))
                own.unlink()
            if org.name == "musings":
                for child in sorted(folder.iterdir()):
                    child.rename(base / child.name)
                folder.rmdir()
            else:
                (base / "users").mkdir(exist_ok=True)
                folder.rename(base / "users" / org.name)
        org.rmdir()
    orgs.rmdir()
    (base / LEDGER_FILE_NAME).write_text("".join(line + "\n" for line in ledger))
    (base / LAYOUT_FILE_NAME).unlink()


def test_a_server_started_on_a_flat_base_directory_serves_all_of_it_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    """Rooms, files, who saved them, and a user's grant made before the move: every address answers as it did."""
    asMuse = auth_headers | {"X-Musings-Agent": "muse"}
    with served(tmp_path, monkeypatch) as first:
        reza = user_pair(first, auth_headers, "reza", ALL)
        first.post(f"{API}/rooms", json={"name": "sketches"}, headers=auth_headers)
        first.post(f"{API}/messages", json={"content": "house line"}, headers=auth_headers)
        first.post(f"{API}/rooms/sketches/messages", json={"content": "a sketch"}, headers=auth_headers)
        first.post(f"{API}/rooms/reza/messages", json={"content": "hers"}, headers=reza)
        assert first.put(f"{API}/files/preview/reel.bin", content=b"film", headers=asMuse).status_code == 201
        assert first.put(f"{API}/files/art/one.txt", content=b"mine", headers=reza).status_code == 201
        given = first.put(f"{API}/rooms/reza/files/for-reza.txt", content=b"given", headers=asMuse)
        assert given.status_code == 201

    flat_restore(tmp_path)
    assert (tmp_path / "rooms" / "reza" / "current.jsonl").is_file()
    assert (tmp_path / "users" / "reza" / "art" / "one.txt").read_bytes() == b"mine"
    assert (tmp_path / "preview" / "reel.bin").read_bytes() == b"film"
    assert not (tmp_path / "orgs").exists()

    for run in ("the run that moves it", "the run after"):
        with served(tmp_path, monkeypatch) as again:
            assert json.loads((tmp_path / LAYOUT_FILE_NAME).read_text())["layout"] == LAYOUT_VERSION, run
            assert not (tmp_path / "rooms").exists() and not (tmp_path / "users").exists()
            assert (tmp_path / "orgs/reza/reza/current.jsonl").is_file()
            assert (tmp_path / "orgs/reza/files/art/one.txt").read_bytes() == b"mine"
            assert (tmp_path / "orgs/musings/files/preview/reel.bin").read_bytes() == b"film"
            assert (tmp_path / "orgs/musings/sketches/current.jsonl").is_file()

            def said(room: str, headers: dict[str, str]) -> list[str]:
                page = again.get(f"{API}/rooms/{room}/messages", headers=headers)
                assert page.status_code == 200, (run, room, page.text)
                return [message["content"] for message in page.json()]

            def named(path: str, headers: dict[str, str]) -> dict[str, tuple[str | None, bool]]:
                listing = again.get(f"{API}/files/{path}".rstrip("/"), headers=headers)
                assert listing.status_code == 200, (run, path, listing.text)
                return {
                    entry["name"]: (entry["savedBy"], entry["savedByVerified"])
                    for entry in listing.json()["entries"]
                }

            assert said("main", auth_headers) == ["house line"]
            assert said("sketches", auth_headers) == ["a sketch"]
            assert said("reza", auth_headers) == ["hers"]
            rooms = {room["name"]: room["files_home"] for room in again.get(f"{API}/rooms", headers=auth_headers).json()}
            assert rooms == {"main": "", "reza": "users/reza", "sketches": ""}

            assert again.get(f"{API}/files/preview/reel.bin", headers=auth_headers).content == b"film"
            assert again.get(f"{API}/files/users/reza/art/one.txt", headers=auth_headers).content == b"mine"
            assert again.get(f"{API}/rooms/reza/files/for-reza.txt", headers=auth_headers).content == b"given"
            log = again.get(f"{API}/files/rooms/main/current.jsonl", headers=auth_headers)
            assert log.status_code == 200 and "house line" in log.text
            assert again.get(f"{API}/files/pairing-grants.json", headers=auth_headers).status_code == 200
            top = named("", auth_headers)
            assert {"preview", "users", "rooms", "pairing-grants.json", LAYOUT_FILE_NAME} <= set(top)
            assert "orgs" not in top
            assert set(named("users", auth_headers)) == {"reza"}
            assert set(named("rooms", auth_headers)) == {"main", "reza", "sketches"}
            assert named("preview", auth_headers) == {"reel.bin": ("muse", False)}
            assert named("users/reza/art", auth_headers) == {"one.txt": ("reza", True)}

            assert [room["name"] for room in again.get(f"{API}/rooms", headers=reza).json()] == ["reza"]
            assert said("reza", reza) == ["hers"]
            assert again.get(f"{API}/rooms/main/messages", headers=reza).status_code == 404
            assert named("", reza) == {"art": (None, False), "for-reza.txt": ("muse", False)}
            assert named("art", reza) == {"one.txt": ("reza", True)}
            assert again.get(f"{API}/files/art/one.txt", headers=reza).content == b"mine"
            for outside in ("preview/reel.bin", "users/reza/art/one.txt", "rooms/main/current.jsonl", "orgs"):
                assert again.get(f"{API}/files/{outside}", headers=reza).status_code == 404, (run, outside)
            assert again.get(f"{API}/users/reza").json() == {"name": "reza", "exists": True}
