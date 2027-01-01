"""The web client in a real browser, against a real server: sign in, read, say, move, leave."""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.config import settings_get
from app.services.doorbell import Doorbell, doorbell_get
from client.spark import Room, parts_split
from tests.conftest import TEST_TOKEN, LiveServer, houseFiles_get, userFiles_get

DRIVER = Path(__file__).resolve().parent / "browser.mjs"
CLIP = Path(__file__).resolve().parent / "tiny.webm"
BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome")

STORYBOARD = (
    "# Harbor\n\n"
    "A **bold** beat. [site](https://example.org/x) [bad](javascript:window.planted=2)\n\n"
    '<b>inline</b> <img src=x onerror="window.planted=1">\n\n'
    "<script>window.planted=3</script>\n\n"
    "| beat | picture |\n|---|---|\n| 1 | clouds |\n\n"
    "![the scene](out/scene%201.png)\n\n"
    "![elsewhere](https://example.org/a.png)\n"
)
NOTES = (
    "= Notes\n\nA *strong* word.\n\n|===\n|a |b\n\n|1 |2\n|===\n\n"
    '++++\n<script>window.planted=4</script>\n<img src=x onerror="window.planted=5">\n++++\n'
)


def png_build(width: int, height: int) -> bytes:
    """Build a small black PNG, so that the browser has a real picture to decode."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        """Frame one PNG chunk with its length and checksum."""
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = (b"\0" + b"\0" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


PNG_TWO_BY_ONE = png_build(2, 1)


def test_a_browser_signs_in_by_pairing_and_takes_part_in_the_room(
    live_server: LiveServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Everything a reader does, done in Chromium and checked against the server."""
    node = shutil.which("node")
    browser = next((found for found in map(shutil.which, BROWSERS) if found), None)
    if node is None or browser is None:
        pytest.skip("needs node and a Chromium-family browser")
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    cleared = itertools.chain([3], itertools.repeat(0))
    doorbell = Doorbell(send=lambda: None, clean=lambda: next(cleared), intervalSeconds=0.0)
    live_server.app.dependency_overrides[doorbell_get] = lambda: doorbell
    admin = live_server.client()
    assert admin.post("/rooms", json={"name": "sketches"}).status_code == 201
    Room(admin, "muse").line_say("said before the browser joined")
    Room(admin, "muse", roomName="sketches").line_say("first sketch is up")
    admin.post(
        "/messages", json={"author": "agy", "content": "a job result, not a line of the room"}
    )

    (houseFiles_get(tmp_path) / "harbor" / "out").mkdir(parents=True)
    saved = admin.put(
        "/files/harbor/storyboard.md",
        content=STORYBOARD.encode("utf-8"),
        headers={"X-Musings-Agent": "muse"},
    )
    assert saved.status_code == 201
    (houseFiles_get(tmp_path) / "harbor" / "out" / "scene 1.png").write_bytes(PNG_TWO_BY_ONE)
    (houseFiles_get(tmp_path) / "harbor" / "notes.adoc").write_text(NOTES, encoding="utf-8")
    (houseFiles_get(tmp_path) / "plates").mkdir()
    (houseFiles_get(tmp_path) / "plates" / "plate-1.png").write_bytes(PNG_TWO_BY_ONE)
    (houseFiles_get(tmp_path) / "harbor" / "out" / "take3.mp4").write_bytes(b"\0" * (3 * 1024 * 1024))
    (houseFiles_get(tmp_path) / "harbor" / "out" / "pack.zip").write_bytes(b"PK" + b"\0" * 2046)
    (houseFiles_get(tmp_path) / "harbor" / "out" / "clip.webm").write_bytes(CLIP.read_bytes())
    (tmp_path / "pairing-grants.json").write_text("{}", encoding="utf-8")
    (tmp_path / "connector").mkdir(exist_ok=True)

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
    assert [readout[:3] for readout in report["status"]] == [
        ["doorbell", "rang just now", "good"],
        ["mailbox", "3 older rings cleared, last checked just now", "good"],
    ], "what the server did in the background is at the foot of the page"
    assert {readout[3] for readout in report["status"]} == {"rgb(127, 217, 247)"}
    assert report["statusBesideSignOut"] is True
    assert report["unreadAtFirst"] == [], "what was there before the first visit is not unread"
    assert report["sendPillWhenEmpty"] == 0 and report["sendPillWhenTyped"] == 1
    assert report["inputAfterSend"] == ""
    assert report["fieldCutsNothing"] == -1, "the field itself must not cut what is pasted into it"
    assert report["tooLong"] == {
        "kept": 32004,
        "pills": ["send in 2 parts"],
        "note": "32,004 characters; one line holds 32,000. Nothing is cut: it goes as 2 lines, marked (1/2) to (2/2).",
    }
    assert report["tooLongStaysOnEnter"] == 32004, "Enter alone must not turn one text into several lines"
    assert report["inputAfterParts"] == ""
    assert report["longLine"] == {"length": 4999, "pills": 1, "note": "4,999 characters"}
    assert report["noteGoneAfterSend"] is True
    said = [each for each in Room(admin, "x").lines_list() if each.author == "rudolph"]
    longLine = ("long " * 1000).strip()
    inParts = parts_split(("long " * 6401).strip())
    assert len(inParts) == 2
    assert [each.text for each in said] == [
        "typed in the browser",
        "first of two\nsecond of two",
        *inParts,
        longLine,
    ], "the page splits a text as the terminal client does, in order, and a long line arrives whole"

    assert report["mention"] == "@rudolph look at this"
    assert report["longName"] == {"sameHeight": True, "width": "14ch"}, "a long name is not broken in two"
    blocks = report["blocks"]
    assert blocks["authors"] == ["muse", "muse", "dot"] and blocks["runs"] == ["leads", "follows", "leads"]
    assert blocks["nameShown"] == ["visible", "hidden", "visible"], "a run names its speaker once"
    assert blocks["gapAbove"] == [True, False, True], "space falls where the speaker changes"
    assert blocks["edgeIsNameShade"] == [True, True, True] and blocks["speakersDiffer"] is True
    assert blocks["called"] == ["@muse"] and blocks["calledIsMuseShade"] is True, "only one who has spoken is drawn in a color"
    assert blocks["text"] == "thanks @muse. and @nobody, and @all", "the text itself is as it was written"
    assert blocks["kept"]["muse"] != blocks["kept"]["dot"], "the colors given are kept for the next visit"
    assert report["unreadLater"] == ["main:0", "sketches:1"]
    assert report["title"].startswith("(1) spark")
    assert report["sketchLines"] == ["first sketch is up", "a second sketch"]
    assert report["newRule"] is True

    assert "may not manage rooms" in report["commandNotice"]
    assert report["plainPills"] == ["/who", "/rooms", "/room", "/topic", "/timer", "/look", "/help"]
    rest = {"controls": "in", "expanded": "false", "pills": False, "answer": False}
    assert report["foldedAtRest"] == rest, "at rest there is the page; its commands are behind the title"
    assert report["foldedOut"] == {"controls": "out", "expanded": "true", "pills": True, "answer": True}
    assert report["keptOut"] == "true" and report["foldedAway"] == rest and report["keptAway"] == "false"
    assert report["labelCase"] == "uppercase" and report["commandCase"] == "none"
    assert report["pillShape"] is True and report["pageOutline"] == "1px"
    out = {"hidden": False, "expanded": "true", "controls": "out", "shown": True}
    assert report["earAtRest"] == "false"
    assert report["earOpens"] == {"command": "who", **out}, "the corner brings the panel out with who is here at first"
    assert "transform" in report["panelUnfolds"], "the panel swings in on a hinge"
    assert report["rowSwingsShut"] is True, "the row is still in the page while it swings shut"
    assert report["ghostWhileShutting"] == {"title": "/look", "inert": True, "shown": True}
    assert report["earCloses"] == {"command": "", "hidden": True, "expanded": "false", "controls": "out", "shown": False}
    assert report["earBringsBack"] == {"command": "look", **out}, "the corner brings back what the panel last held"
    assert report["earClearOfLines"] is True
    assert report["keptAfterCommand"] == "false", "only a press on the title is kept as the reader's choice"
    assert report["plainEdgeInShortRoom"] is True, "a ruler that measures nothing is not drawn"
    assert report["scaleAtFoot"]["on"] == "lines" and report["scaleAtFoot"]["to"] > 99.5
    assert 0 < report["scaleAtFoot"]["from"] < report["scaleAtFoot"]["to"]
    assert report["scaleAtTop"]["from"] == 0 and report["scaleAtTop"]["to"] < 100
    assert report["rulerDrawn"] is True
    assert report["plainBarred"] == [
        "/save NAME",
        "/history",
        "/restore NAME",
        "/clear",
        "/files PATH",
    ]
    assert report["linesAreOnlySpeech"] is True, "a command's answer is never among the lines"
    assert report["whoOpen"].startswith("/who:") and report["whoOpen"] != "/who:0"
    assert report["whoClosedByItsOwnPill"] is True
    answers = dict(each.split(":", 1) for each in report["whoAnswers"])
    assert answers["rudolph"] == "-:", "the reader is not awaited by the reader"
    assert all(each.endswith(":-:") for each in report["whoAnswersElsewhere"]), "nothing said there, nobody awaited"
    assert answers["muse"].startswith("answered:answered in ") and answers["dot"].startswith("answered:answered in ")
    assert all(each.text != "/clear" for each in Room(admin, "x", roomName="sketches").lines_list())
    assert report["gutterAway"] == "away" and report["gutterBack"] == "shown"
    assert report["roomAfterReload"] == "main"
    first, chosen = report["lookAtFirst"], report["lookChosen"]
    assert first["set"] == ["rule", "normal", "chart", "normal"], "nothing is chosen until the reader chooses"
    assert first["pressed"] == ["thin rule", "normal", "chart", "normal"] and first["kept"] is None
    assert first["wash"] == "rgba(0, 0, 0, 0)" and first["gap"] == "14px" and first["size"] == "15px"
    assert first["face"] == "JetBrains Mono"
    assert chosen["set"] == ["block", "roomy", "plain", "large"]
    assert chosen["pressed"] == ["tinted block", "roomy", "plain", "large"], "the choice in force is the one marked"
    assert chosen["wash"] != "rgba(0, 0, 0, 0)" and chosen["wash"] != chosen["washOther"], "each speaker's own hue"
    assert chosen["words"] == "rgb(223, 245, 253)", "the words on a wash keep their full strength"
    assert chosen["gap"] == "30px" and chosen["size"] == "17.25px"
    assert chosen["face"] == "Roboto" and report["lookFaceLoaded"] is True, "the plain face is shipped, not hoped for"
    assert json.loads(chosen["kept"]) == {"speakers": "block", "space": "roomy", "face": "plain", "size": "large"}
    assert report["lookAfterReload"] == ["block", "roomy", "plain", "large"], "the look is kept for the next visit"
    assert report["lookSizeBack"] == "15px"
    assert report["overflow"] == {"1280": 0, "1024": 0, "882": 0, "412": 0}
    assert report["phoneSeatShowsNumber"] is True
    assert report["signOutAsks"] is True
    assert report["statusWhileAsked"] == "none", "the question has the foot to itself"
    assert report["grantKept"] is None and report["nameRemembered"] == "rudolph"

    assert report["mayAtFirst"] == ["manage rooms:false", "browse files:false"]
    assert report["mayOnceSet"] == ["manage rooms:true", "browse files:true"]
    code = report["manageCommand"].split(" ")[2]
    assert (
        report["manageCommand"]
        == f"musings-pair approve {code} --agent rudolph --post --manage --files"
    )
    assert report["managerPills"] == [
        "/who", "/rooms", "/room", "/save", "/history", "/clear", "/topic", "/timer", "/files", "/look", "/help",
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
    assert report["topicHiddenBefore"] is True and report["topicHiddenAfter"] is True
    assert report["topicShown"] == "plan the harbor demo"
    assert report["timerOfTopic"].startswith("After 120 seconds of quiet the timer speaks of the room's topic.")
    assert report["topicFormValue"] == "plan the harbor demo"
    assert report["topicFormPills"] == ["clear the topic"], "nothing to set until the text differs"
    assert report["managerBarred"] == 0 and report["helpLists"] == 20
    drafts = Room(admin, "x", roomName="drafts").lines_list()
    assert [each.text for each in drafts] == [
        "a line worth keeping",
        "rudolph set the topic: plan the harbor demo",
        "rudolph cleared the topic.",
    ]
    assert all(each.text[:1] != "/" for each in Room(admin, "x").lines_list())
    assert admin.get("/rooms/drafts/timer").json()["active"] is False
    kept = admin.get("/rooms/main/timer").json()
    assert (kept["active"], kept["seconds"], kept["text"], kept["set_by"]) == (
        True,
        90,
        "still there?",
        "rudolph",
    )

    assert report["sayIsTextArea"] == "TEXTAREA"
    assert report["twoLinesTyped"] == "first of two\nsecond of two"
    assert report["heightTwoLines"] > report["heightEmpty"] == report["heightAfterSend"]
    assert report["userNameFixed"] is True
    assert report["userCommand"].startswith("musings-pair approve ") and report["userCommand"].endswith(
        " --agent reza --post --files --user"
    )
    assert report["userApprovedPlain"] == 400, "a page that asked to be confined is not let in unconfined"
    assert report["userSeats"] == ["reza"] and report["userSeesLines"] == ["hello from reza"]
    assert report["userStatus"] == [True, 0], "a user held to one room is not shown the server's status"
    assert set(report["userTree"]) == {"for-reza.txt"}, "her folder is the top, and holds only what is hers"
    assert report["userStyled"] == report["ownerStyled"], "the user's page found its style sheet"
    assert "main" in report["ownerSeatsAfter"] and "reza" in report["ownerSeatsAfter"]
    assert (userFiles_get(tmp_path, "reza") / "for-reza.txt").read_text() == "made for reza"
    rezaLines = [each for each in Room(admin, "muse", roomName="reza").lines_list()]
    assert [(each.author, each.text) for each in rezaLines] == [("reza", "hello from reza")]
    assert report["userMadeSeats"] == ["reza", "studio"], "an owner makes a room without leave to manage rooms"
    assert report["userOrgHeads"] == [], "one who sees a single organisation is not shown its name over the rooms"
    assert report["userBackLines"] == ["hello from reza"], "the room on show is hers again, with its own lines only"
    assert report["ownerOrgHeads"] == ["+musings", "+reza"]
    assert report["ownerSeatsGrouped"][-2:] == ["reza", "studio"], "her rooms stand together, last"
    assert report["agentScope"] == "messages:post messages:read", "asked for more; an owner gives reading and posting"
    assert report["agentRooms"] == ["reza/studio"] and report["agentOutside"] == 404
    assert report["agentRow"].startswith("sol") and "studio" in report["agentRow"]
    assert report["agentRoomsWidened"] == ["reza/reza", "reza/studio"], "one press lets her agent into every room"
    assert report["agentRoomsHeld"] == ["reza/studio"], "and /place holds it to the rooms named again"
    assert "sol" in report["ringRow"] and "web to https://hooks.example.org/…" in report["ringRow"]
    assert "s3cret" not in report["ringRow"], "the part of a web address that may be a secret is not shown"
    assert report["ringsAfter"] is True, "the press on its row takes a ring away"
    assert report["agentAfter"] == 401, "a dismissed agent's grant stops at once"
    studioLines = [each for each in Room(admin, "muse", roomName="reza/studio").lines_list()]
    assert [(each.author, each.text) for each in studioLines] == [("reza", "in the studio")]
    from app import __version__ as serverVersion

    assert report["serverShown"].endswith(f"  v{serverVersion}")
    assert report["stalledWhileUnseen"] is True, "with its timers stopped the page cannot have moved on"
    assert "harbor" in report["treeAtTop"] and "harbor/" in report["paneAtTop"]
    assert not {"rooms", "connector", "pairing-grants.json", "oauth-clients.json"} & set(report["treeAtTop"])
    assert report["linesHiddenWhileBrowsing"] is True and report["filesPillIsOpen"] == "true"
    assert [each for each in report["treeWithBranch"] if each.startswith("harbor")] == [
        "harbor",
        "harbor/out",
        "harbor/notes.adoc",
        "harbor/storyboard.md",
    ], "an open branch shows its folders, then its files"
    assert report["twistOpensWithoutSelecting"] is True and report["treeBranchShut"] is True
    assert report["paneOfFolder"] == ["out/", "notes.adoc", "storyboard.md"]
    assert report["paneSavers"] == ["", "", "muse (unverified)"], "the token's holder only says who it is"
    assert report["trail"] == "files/harbor"
    assert report["docLaidOut"] == {
        "heading": "Harbor",
        "bold": ["bold", "inline"],
        "cells": ["beat", "picture", "1", "clouds"],
        "links": [["https://example.org/x", "_blank", "noopener noreferrer"]],
        "pictures": [["blob:", "the scene", 2]],
        "notLoaded": ["[picture: x]", "[picture: elsewhere]"],
        "textOfBadLink": True,
    }, "Markdown is laid out; only this server's pictures load, and only links to a site are links"
    assert report["textShown"] == STORYBOARD and report["fileIsCurrentInTree"] == "harbor/storyboard.md"
    assert report["sourceTurnsBack"] is True
    assert report["markupIsNotRun"] is True, "nothing a saved document holds runs as script"
    assert report["adocLaidOut"] == {
        "heading": "Notes",
        "bold": ["strong"],
        "cells": ["a", "b", "1", "2"],
        "markup": "asciidoc",
        "clean": True,
    }
    assert report["escapeGoesBack"] is True and report["backPillGoesBack"] is True
    assert report["pictureFrom"] == "blob:"
    assert report["trailToPicture"] == "files/harbor/out/scene 1.png"
    assert report["archiveMeta"] == "2.0 kB"
    assert report["filmSource"] == "/api/v1/links/SECRET/clip.webm", "the player is given a link, not the bytes"
    assert report["filmSeconds"] == 2 and report["filmKept"] is True
    assert report["downloadedBytes"] == CLIP.stat().st_size, "the browser itself saved the whole file"
    assert report["filmBroken"].startswith("This could not be played here")
    assert report["filmMeta"] == "3.0 MB"
    assert report["overflowWithFile"] == 0
    assert report["narrowShowsOneColumn"] is True and report["narrowTurnsToTree"] is True
    assert report["stateIsNotInTheTree"] is True and report["filesPillClosesIt"] is True
    assert report["seesWhatWasSavedMeanwhile"] is True and report["reloadRefreshesTheTree"] is True
    assert report["refusedFiles"] == ["pairing-grants.json", "rooms"]
    assert report["fileChips"] == ["plates/plate-1.png", "harbor/notes.adoc"]
    assert report["fileThumbs"] == ["plates/plate-1.png:true"], "only the picture is shown small"
    assert report["thumbBox"] == {"width": 144, "height": 96, "atFoot": True}, (
        "a picture that arrives keeps its box, so a reader at the foot stays there"
    )
    assert report["missingStaysText"] == ["plates/missing.png"], "a path with no file behind it is not offered"
    assert report["chipLineReadsAsWritten"].startswith("new plate at plates/plate-1.png, notes in harbor/notes.adoc;")
    assert report["chipOpened"] == "plates/plate-1.png"
