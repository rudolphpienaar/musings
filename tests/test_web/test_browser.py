"""The web client in a real browser, against a real server: sign in, read, say, move, leave."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.config import settings_get
from client.spark import Room
from tests.conftest import TEST_TOKEN, LiveServer

DRIVER = Path(__file__).resolve().parent / "browser.mjs"
BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome")


def test_a_browser_signs_in_by_pairing_and_takes_part_in_the_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Everything a reader does, done in Chromium and checked against the server."""
    node = shutil.which("node")
    browser = next((found for found in map(shutil.which, BROWSERS) if found), None)
    if node is None or browser is None:
        pytest.skip("needs node and a Chromium-family browser")
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    admin = live_server.client()
    assert admin.post("/rooms", json={"name": "sketches"}).status_code == 201
    Room(admin, "muse").line_say("said before the browser joined")
    Room(admin, "muse", roomName="sketches").line_say("first sketch is up")
    admin.post(
        "/messages", json={"author": "agy", "content": "a job result, not a line of the room"}
    )

    origin = live_server.url.removesuffix("/api/v1")
    ran = subprocess.run(
        [node, str(DRIVER), browser, str(tmp_path / "profile"), origin, TEST_TOKEN],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert ran.returncode == 0, ran.stderr[-3000:]
    report = json.loads(ran.stdout.strip().splitlines()[-1])
    if report.get("unstarted"):
        pytest.skip("the browser did not start; nothing was learned about the page")
    assert report["problems"] == [], report

    assert report["pillBeforeName"] == 0 and report["pillForBadName"] == 0
    code = report["command"].split(" ")[2]
    assert report["command"] == f"musings-pair approve {code} --agent rudolph --post"
    assert report["waitingMark"] == "breathing"

    assert report["firstLines"] == ["said before the browser joined"]
    assert report["seats"] == ["main", "sketches"] and report["currentSeat"] == "main"
    assert report["whoami"] == "rudolph"
    assert report["unreadAtFirst"] == [], "what was there before the first visit is not unread"
    assert report["sendPillWhenEmpty"] == 0 and report["sendPillWhenTyped"] == 1
    assert report["inputAfterSend"] == ""
    said = [each for each in Room(admin, "x").lines_list() if each.author == "rudolph"]
    assert [each.text for each in said] == ["typed in the browser"]

    assert report["mention"] == "@rudolph look at this"
    assert report["unreadLater"] == ["main:0", "sketches:1"]
    assert report["title"].startswith("(1) spark")
    assert report["sketchLines"] == ["first sketch is up", "a second sketch"]
    assert report["newRule"] is True

    assert "may not manage rooms" in report["commandNotice"]
    assert report["plainPills"] == ["/who", "/rooms", "/room", "/timer", "/help"]
    assert report["plainBarred"] == ["/save NAME", "/history", "/restore NAME", "/clear"]
    assert report["linesAreOnlySpeech"] is True, "a command's answer is never among the lines"
    assert report["whoOpen"].startswith("/who:") and report["whoOpen"] != "/who:0"
    assert report["whoClosedByItsOwnPill"] is True
    assert all(each.text != "/clear" for each in Room(admin, "x", roomName="sketches").lines_list())
    assert report["gutterAway"] == "away" and report["gutterBack"] == "shown"
    assert report["roomAfterReload"] == "main"
    assert report["overflow"] == {"1280": 0, "1024": 0, "882": 0, "412": 0}
    assert report["phoneSeatShowsNumber"] is True
    assert report["signOutAsks"] is True
    assert report["grantKept"] is None and report["nameRemembered"] == "rudolph"

    assert report["mayAtFirst"] == ["read and say:true", "also manage rooms:false"]
    code = report["manageCommand"].split(" ")[2]
    assert report["manageCommand"] == f"musings-pair approve {code} --agent rudolph --post --manage"
    assert report["managerPills"] == [
        "/who", "/rooms", "/room", "/save", "/history", "/clear", "/timer", "/help",
    ]  # fmt: skip
    assert report["openAtFirst"] == "/who"
    assert report["gutterHoldsOnlyRooms"] is True
    assert report["roomPillBeforeName"] == 0
    assert report["roomPillForKnown"] == ["go"]
    assert report["roomPillForNew"] == ["make the room:act"]
    assert report["seatsWithNew"] == ["main", "sketches", "drafts"]
    assert "Empty the room drafts?" in report["clearQuestion"]
    assert report["keptAfterCancel"] is True and report["typedClearAsksFirst"] is True
    assert sorted(report["copyNames"])[-1] == "keep" and len(report["copyNames"]) == 2
    assert report["overflowWithCopies"] == 0 and report["panelShownOnPhone"] is True
    assert "Replace the room drafts with the copy keep?" in report["restoreQuestion"]
    assert report["timerSet"] == (
        "After 300 seconds of quiet the timer says: keep going Set by rudolph; 0 of 5 nudges unanswered."
    )
    assert report["timerOff"] == "This room has no timer."
    assert report["timerPillBeforeText"] == 0
    assert report["managerBarred"] == 0 and report["helpLists"] == 10
    drafts = Room(admin, "x", roomName="drafts").lines_list()
    assert [each.text for each in drafts] == ["a line worth keeping"]
    assert all(each.text[:1] != "/" for each in Room(admin, "x").lines_list())
    assert admin.get("/rooms/drafts/timer").json()["active"] is False
    kept = admin.get("/rooms/main/timer").json()
    assert (kept["active"], kept["seconds"], kept["text"], kept["set_by"]) == (
        True,
        90,
        "still there?",
        "rudolph",
    )
