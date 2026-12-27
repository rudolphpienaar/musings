"""Tests for the room's log: surviving a restart, archives, saves and restores."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.models.message import MessageCreate
from app.services.message_store import (
    MessageStore,
    RoomExistsError,
    RoomNameError,
    RoomUnkeptError,
    RoomUnknownError,
)


def say(store: MessageStore, content: str, author: str = "muse") -> str:
    """Post one message and return its id."""
    return asyncio.run(store.message_post(MessageCreate(content=content, author=author))).messageId


def room(store: MessageStore) -> list[str]:
    """Return the room's visible contents."""
    return [message.content for message in asyncio.run(store.message_list())]


def test_the_room_survives_a_restart_with_authors_ids_and_order(tmp_path: Path) -> None:
    """A second store on the same directory finds the conversation as it was left."""
    first = MessageStore(tmp_path)
    ids = [say(first, "one", "rudolph"), say(first, "two", "muse"), say(first, "three", "dot")]
    before = asyncio.run(first.message_list())

    again = MessageStore(tmp_path)
    after = asyncio.run(again.message_list())
    assert after == before
    assert [message.messageId for message in after] == ids
    assert [message.author for message in after] == ["rudolph", "muse", "dot"]
    say(again, "four")
    assert room(MessageStore(tmp_path)) == ["one", "two", "three", "four"]


def test_a_pop_is_a_mark_in_the_log_and_stays_popped_after_a_restart(tmp_path: Path) -> None:
    """A taken message leaves the room but not the record."""
    store = MessageStore(tmp_path)
    taken = say(store, "take me")
    say(store, "keep me")
    assert asyncio.run(store.message_pop(taken)).content == "take me"
    assert asyncio.run(store.message_pop(taken)) is None
    assert room(MessageStore(tmp_path)) == ["keep me"]
    logged = (tmp_path / "current.jsonl").read_text().splitlines()
    assert [json.loads(line)["op"] for line in logged] == ["post", "post", "pop"]
    assert "take me" in logged[0]


def test_clearing_archives_the_room_instead_of_destroying_it(tmp_path: Path) -> None:
    """After a clear the room is empty, and what was in it can be brought back."""
    store = MessageStore(tmp_path)
    say(store, "one")
    say(store, "two")
    cleared, archive = asyncio.run(store.room_clear())
    assert cleared == 2 and archive is not None
    assert room(store) == [] and room(MessageStore(tmp_path)) == []
    assert (tmp_path / "archive" / f"{archive}.jsonl").is_file()
    assert asyncio.run(store.room_restore(archive)) == (2, None)
    assert room(store) == ["one", "two"]


def test_clearing_an_empty_room_archives_nothing(tmp_path: Path) -> None:
    """There is no pile of empty archives from clearing twice."""
    store = MessageStore(tmp_path)
    assert asyncio.run(store.room_clear()) == (0, None)
    say(store, "one")
    asyncio.run(store.room_clear())
    assert asyncio.run(store.room_clear()) == (0, None)
    assert len(list((tmp_path / "archive").iterdir())) == 1


def test_two_clears_in_one_second_get_two_archives(tmp_path: Path) -> None:
    """Archive names never collide, so neither room is overwritten."""
    store = MessageStore(tmp_path)
    say(store, "first room")
    _, first = asyncio.run(store.room_clear())
    say(store, "second room")
    _, second = asyncio.run(store.room_clear())
    assert first != second
    asyncio.run(store.room_restore(first))
    assert room(store) == ["first room"]


def test_messages_clear_still_reports_a_count(tmp_path: Path) -> None:
    """The older call keeps its answer; it archives now too."""
    store = MessageStore(tmp_path)
    say(store, "one")
    assert asyncio.run(store.messages_clear()) == 1
    assert len(asyncio.run(store.rooms_list())) == 1


def test_saving_snapshots_the_room_and_the_room_carries_on(tmp_path: Path) -> None:
    """A save holds the room as it was then; later lines are not in it."""
    store = MessageStore(tmp_path)
    say(store, "one")
    entry = asyncio.run(store.room_save("before-the-demo"))
    assert (entry.name, entry.kind, entry.messageCount) == ("before-the-demo", "saved", 1)
    say(store, "two")
    assert room(store) == ["one", "two"]

    restored, archive = asyncio.run(store.room_restore("before-the-demo"))
    assert restored == 1 and archive is not None
    assert room(store) == ["one"]
    assert room(MessageStore(tmp_path)) == ["one"]
    # The room that was replaced is not lost either.
    asyncio.run(store.room_restore(archive))
    assert room(store) == ["one", "two"]


def test_a_saved_room_leaves_out_what_was_popped(tmp_path: Path) -> None:
    """A save is the room as a reader sees it."""
    store = MessageStore(tmp_path)
    gone = say(store, "taken")
    say(store, "kept")
    asyncio.run(store.message_pop(gone))
    assert asyncio.run(store.room_save("tidy")).messageCount == 1


def test_restored_messages_keep_their_ids(tmp_path: Path) -> None:
    """A reader's cursor from before still means the same message after a restore."""
    store = MessageStore(tmp_path)
    ids = [say(store, "one"), say(store, "two")]
    asyncio.run(store.room_save("kept"))
    asyncio.run(store.room_clear())
    asyncio.run(store.room_restore("kept"))
    assert [message.messageId for message in asyncio.run(store.message_list())] == ids


def test_a_saved_name_is_not_overwritten(tmp_path: Path) -> None:
    """Saving twice under one name is refused, so the first save is safe."""
    store = MessageStore(tmp_path)
    say(store, "one")
    asyncio.run(store.room_save("demo"))
    say(store, "two")
    with pytest.raises(RoomExistsError):
        asyncio.run(store.room_save("demo"))
    asyncio.run(store.room_restore("demo"))
    assert room(store) == ["one"]


@pytest.mark.parametrize(
    "name", ["", "../escape", "a/b", ".hidden", "-dash", "with space", "x" * 65, "semi;colon"]
)
def test_names_that_could_leave_the_directory_are_refused(tmp_path: Path, name: str) -> None:
    """A room name is a file name and nothing more."""
    store = MessageStore(tmp_path)
    with pytest.raises(RoomNameError):
        asyncio.run(store.room_save(name))
    with pytest.raises(RoomNameError):
        asyncio.run(store.room_restore(name))
    assert sorted(item.name for item in tmp_path.iterdir()) == ["archive", "saved"]


def test_restoring_an_unknown_name_changes_nothing(tmp_path: Path) -> None:
    """A wrong name must not archive the current room on its way to failing."""
    store = MessageStore(tmp_path)
    say(store, "one")
    with pytest.raises(RoomUnknownError):
        asyncio.run(store.room_restore("never-saved"))
    assert room(store) == ["one"]
    assert asyncio.run(store.rooms_list()) == []


def test_the_listing_has_saves_and_archives_newest_first(tmp_path: Path) -> None:
    """History shows both kinds, with how much each holds."""
    store = MessageStore(tmp_path)
    say(store, "one")
    asyncio.run(store.room_save("early"))
    say(store, "two")
    _, archive = asyncio.run(store.room_clear())
    listed = asyncio.run(store.rooms_list())
    assert {(entry.name, entry.kind, entry.messageCount) for entry in listed} == {
        ("early", "saved", 1),
        (archive, "archive", 2),
    }
    assert listed[0].savedAt >= listed[1].savedAt


def test_a_torn_last_line_does_not_cost_the_room(tmp_path: Path) -> None:
    """A server stopped mid-write leaves half a line; the rest still loads."""
    store = MessageStore(tmp_path)
    say(store, "one")
    say(store, "two")
    with open(tmp_path / "current.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"op": "post", "message": {"messageId": "x", "cont')
    again = MessageStore(tmp_path)
    assert room(again) == ["one", "two"]
    say(again, "three")
    assert room(MessageStore(tmp_path))[-1] == "three"


def test_a_store_in_memory_behaves_as_before_and_keeps_nothing(tmp_path: Path) -> None:
    """Without a directory there is no log, and history says so plainly."""
    store = MessageStore()
    say(store, "one")
    assert room(store) == ["one"]
    assert asyncio.run(store.room_clear()) == (1, None)
    for refused in (store.room_save("x"), store.room_restore("x"), store.rooms_list()):
        with pytest.raises(RoomUnkeptError):
            asyncio.run(refused)
    assert list(tmp_path.iterdir()) == []


def test_opening_a_log_on_the_shared_store_loads_what_is_there(tmp_path: Path) -> None:
    """The server's store starts in memory and is given its directory at start-up."""
    say(MessageStore(tmp_path), "from the last run")
    store = MessageStore()
    assert store.log_open(tmp_path) == 1
    assert room(store) == ["from the last run"]
