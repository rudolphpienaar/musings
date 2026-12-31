"""Tests for path resolution and the file store."""

from __future__ import annotations

import pytest

from app.services.file_store import (
    FileStore,
    PathTraversalError,
    path_resolve,
    relativePath_resolve,
)
from tests.conftest import houseFiles_get


def test_path_resolve_nested(tmp_path) -> None:
    """Nested dirs under the base resolve cleanly."""
    resolved = path_resolve(tmp_path, "a/b", "c.txt")
    assert str(resolved).endswith("a/b/c.txt")


def test_path_resolve_rejects_escapes(tmp_path) -> None:
    """Parent escapes, absolute dirs, and separator file names fail."""
    with pytest.raises(PathTraversalError):
        path_resolve(tmp_path, "../out", "x.txt")
    with pytest.raises(PathTraversalError):
        path_resolve(tmp_path, "/tmp", "x.txt")
    with pytest.raises(PathTraversalError):
        path_resolve(tmp_path, "", "sub/x.txt")
    with pytest.raises(PathTraversalError):
        path_resolve(tmp_path, "", "..")


def test_file_save_roundtrip(tmp_path) -> None:
    """Saved content reads back, and the path is recorded."""
    store = FileStore(tmp_path)
    outcome = store.file_save("job-1", "a.txt", "hello")
    assert outcome.path == "job-1/a.txt"
    assert outcome.bytesWritten == 5
    assert (houseFiles_get(tmp_path) / "job-1" / "a.txt").read_text() == "hello"
    assert store.saved_list() == ["job-1/a.txt"]


def test_relative_path_resolve(tmp_path) -> None:
    """Nested paths resolve under the base, and empty means the base."""
    assert relativePath_resolve(tmp_path, "a/b/c.png") == tmp_path.resolve() / "a/b/c.png"
    assert relativePath_resolve(tmp_path, "") == tmp_path.resolve()


def test_relative_path_resolve_rejects_escapes(tmp_path) -> None:
    """Parent components, absolute paths, and outward symlinks fail."""
    (tmp_path / "link").symlink_to(tmp_path.parent)
    for escapePath in ("../x", "a/../../x", "/etc/passwd", "link/x"):
        with pytest.raises(PathTraversalError):
            relativePath_resolve(tmp_path, escapePath)


def test_file_write_is_atomic_on_failure(tmp_path) -> None:
    """An interrupted stream leaves the old file intact and no partial."""
    import asyncio

    store = FileStore(tmp_path)

    async def chunks_good():
        yield b"old"

    async def chunks_broken():
        yield b"new-but-incomple"
        raise ConnectionError("client went away")

    asyncio.run(store.file_write("a.bin", chunks_good()))
    with pytest.raises(ConnectionError):
        asyncio.run(store.file_write("a.bin", chunks_broken()))
    assert (houseFiles_get(tmp_path) / "a.bin").read_bytes() == b"old"
    assert [entry.name for entry in houseFiles_get(tmp_path).iterdir()] == ["a.bin"]
    assert store.saved_list() == ["a.bin"]


def test_entry_find_and_entry_list(tmp_path) -> None:
    """Existing entries are found and listed; missing ones raise."""
    store = FileStore(tmp_path)
    (houseFiles_get(tmp_path) / "run").mkdir(parents=True)
    (houseFiles_get(tmp_path) / "run" / "a.txt").write_text("abc")
    listing = store.entry_list(store.entry_find("run"))
    assert listing.path == "run"
    assert [(e.name, e.kind, e.bytes) for e in listing.entries] == [("a.txt", "file", 3)]
    with pytest.raises(FileNotFoundError):
        store.entry_find("run/missing")
