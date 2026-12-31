"""Tests for ``musings-pair`` against a real server: pair, use, renew, revoke."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.core.config import settings_get
from app.services import pairing_store as ps
from client import pairing
from client.pairing import (
    PairingFailure,
    PairSession,
    client_open,
    pairing_run,
    state_load,
    url_check,
)
from tests.conftest import TEST_TOKEN


@pytest.fixture
def pairing_server(live_server, monkeypatch):
    """A live server with pairing on, and this process set up as its admin host."""
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(pairing, "env_load", lambda: None)
    monkeypatch.setattr(pairing, "POLL_FLOOR_SECONDS", 0)
    monkeypatch.setattr(ps, "INTERVAL_SECONDS", 0)
    monkeypatch.setenv("MUSINGS_URL", live_server.url)
    monkeypatch.setenv("MUSINGS_TOKEN", TEST_TOKEN)
    monkeypatch.delenv("MUSINGS_PROXY", raising=False)
    return live_server


def device_pairInThread(
    statePath: Path, capsys, withPost: bool = True
) -> tuple[threading.Thread, str]:
    """Start ``musings-pair device`` in a thread and return it with the code it printed."""
    arguments = ["device", "--agent", "dot", "--state", str(statePath)]
    if withPost:
        arguments.append("--post")
    thread = threading.Thread(target=pairing_run, args=(arguments,), daemon=True)
    thread.start()
    printed = ""
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        printed += capsys.readouterr().out
        found = re.search(r"Verification code: ([0-9A-F]{10})", printed)
        if found:
            return thread, found.group(1)
        time.sleep(0.02)
    raise AssertionError(f"no verification code printed: {printed!r}")


def device_pairFully(statePath: Path, capsys, withPost: bool = True) -> str:
    """Pair a device through to its state file and return everything printed."""
    thread, code = device_pairInThread(statePath, capsys, withPost)
    approval = ["approve", "--agent", "dot", code] + (["--post"] if withPost else [])
    assert pairing_run(approval) == 0
    thread.join(10.0)
    assert not thread.is_alive()
    return capsys.readouterr().out


def test_pair_then_read_and_say_without_ever_printing_a_token(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """The whole path: a code is shown, approved, and the kept grant reads and posts as dot."""
    statePath = tmp_path / "state" / "dot.json"
    printed = device_pairFully(statePath, capsys)
    state = state_load(statePath)
    assert state.agent == "dot" and state.scope == "messages:post messages:read"
    assert statePath.stat().st_mode & 0o777 == 0o600
    assert f"Paired as dot; grant {state.grantId}" in printed
    assert state.accessToken not in printed and state.refreshToken not in printed

    assert pairing_run(["say", "--state", str(statePath), "dot here, paired"]) == 0
    assert pairing_run(["read", "--state", str(statePath)]) == 0
    shown = capsys.readouterr().out
    lines = [json.loads(line) for line in shown.splitlines() if line.startswith("{")]
    assert [(line["author"], line["content"]) for line in lines] == [
        ("dot", "[spark] dot here, paired")
    ]
    assert state.accessToken not in shown


def test_an_expired_access_token_is_renewed_and_the_new_one_kept(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """An hour later ``read`` still works unattended, and the file holds the new tokens."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    before = state_load(statePath)
    later = time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert pairing_run(["read", "--state", str(statePath)]) == 0
    after = state_load(statePath)
    assert after.grantId == before.grantId
    assert after.accessToken != before.accessToken
    assert after.refreshToken != before.refreshToken
    assert pairing_run(["read", "--state", str(statePath)]) == 0


def test_two_runs_that_find_the_token_expired_do_not_reuse_the_refresh_token(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """Two runs loaded the same state; the second takes up the first's renewal, and the grant lives."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    later = time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    with client_open(pairing_server.url) as client:
        first = PairSession(client, state_load(statePath), statePath)
        second = PairSession(client, state_load(statePath), statePath)
        assert first.request_send("GET").status_code == 200
        assert second.request_send("GET").status_code == 200
        assert second.state == first.state == state_load(statePath)
        assert first.request_send("GET").status_code == 200


def test_runs_renewing_at_the_same_moment_take_turns(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """Eight runs renewing together send one refresh between them; none kills the grant."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    later = time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    statuses: list[int] = []

    def run_once() -> None:
        with client_open(pairing_server.url) as client:
            session = PairSession(client, state_load(statePath), statePath)
            statuses.append(session.request_send("GET").status_code)

    stale = state_load(statePath)
    threads = [threading.Thread(target=run_once) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15.0)
    assert statuses == [200] * 8
    assert state_load(statePath).refreshToken != stale.refreshToken
    assert pairing_run(["read", "--state", str(statePath)]) == 0


def lines_read(capsys) -> list[tuple[str, str]]:
    """Return the (author, content) of each message line printed since the last read."""
    printed = capsys.readouterr().out
    rows = [json.loads(line) for line in printed.splitlines() if line.startswith("{")]
    return [(row["author"], row["content"]) for row in rows]


def room_post(server, author: str, content: str) -> None:
    """Post a line to the room with the service token, as another participant would."""
    with server.client() as client:
        assert (
            client.post("messages", json={"content": content, "author": author}).status_code == 201
        )


def test_watch_delivers_each_new_line_once_and_never_its_own(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """A look returns what others said since the last look, and nothing twice."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    look = ["watch", "--state", str(statePath), "--timeout", "0"]
    room_post(pairing_server, "rudolph", "[spark] hello all")
    assert pairing_run(look) == 0
    assert lines_read(capsys) == [("rudolph", "[spark] hello all")]
    assert pairing_run(look) == 0
    assert lines_read(capsys) == []
    assert pairing_run(["say", "--state", str(statePath), "dot here"]) == 0
    room_post(pairing_server, "muse", "[spark] muse here")
    assert pairing_run(look) == 0
    assert lines_read(capsys) == [("muse", "[spark] muse here")]


def test_watch_with_mentions_passes_over_lines_for_others_for_good(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """Only a line calling on the agent or on everyone returns; the rest are not kept for later."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    look = ["watch", "--state", str(statePath), "--timeout", "0"]
    room_post(pairing_server, "rudolph", "[spark] @muse run the tests")
    room_post(pairing_server, "rudolph", "[spark] @Dot are you there?")
    room_post(pairing_server, "rudolph", "[spark] write to dot@example.org")
    room_post(pairing_server, "rudolph", "[spark] @everyone lunch")
    assert pairing_run([*look, "--mentions"]) == 0
    assert lines_read(capsys) == [
        ("rudolph", "[spark] @Dot are you there?"),
        ("rudolph", "[spark] @everyone lunch"),
    ]
    assert pairing_run(look) == 0
    assert lines_read(capsys) == []


def test_watch_waits_for_a_line_and_returns_when_it_comes(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """With nothing new, watch blocks; a line posted meanwhile ends the wait."""
    monkeypatch.setattr(pairing, "WATCH_INTERVAL_FLOOR_SECONDS", 0.05)
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    poster = threading.Timer(0.4, room_post, (pairing_server, "rudolph", "[spark] @dot ping"))
    poster.start()
    started = time.monotonic()
    watch = ["watch", "--state", str(statePath), "--timeout", "10", "--interval", "0.05"]
    assert pairing_run(watch) == 0
    waited = time.monotonic() - started
    poster.join()
    assert lines_read(capsys) == [("rudolph", "[spark] @dot ping")]
    assert 0.3 < waited < 5.0


def test_watch_gives_up_quietly_when_the_time_runs_out(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """Silence in the room ends in success with nothing printed."""
    monkeypatch.setattr(pairing, "WATCH_INTERVAL_FLOOR_SECONDS", 0.05)
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    started = time.monotonic()
    watch = ["watch", "--state", str(statePath), "--timeout", "0.3", "--interval", "0.05"]
    assert pairing_run(watch) == 0
    assert 0.2 < time.monotonic() - started < 3.0
    assert capsys.readouterr().out == ""


def test_watch_starts_over_after_the_room_was_emptied(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """A server restart empties the room; lines posted afterwards are still new."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    look = ["watch", "--state", str(statePath), "--timeout", "0"]
    room_post(pairing_server, "rudolph", "[spark] before")
    assert pairing_run(look) == 0
    lines_read(capsys)
    with pairing_server.client() as client:
        assert client.delete("messages").status_code == 200
    room_post(pairing_server, "rudolph", "[spark] after")
    assert pairing_run(look) == 0
    assert lines_read(capsys) == [("rudolph", "[spark] after")]


def test_a_read_only_grant_refuses_to_say(pairing_server, tmp_path: Path, capsys) -> None:
    """Without the post scope ``say`` fails here, before anything is sent."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys, withPost=False)
    assert pairing_run(["say", "--state", str(statePath), "hello"]) == 1
    assert "read-only" in capsys.readouterr().err
    assert pairing_run(["read", "--state", str(statePath)]) == 0


def test_admin_lists_and_revokes_and_the_device_is_told_to_pair_again(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """``grants`` shows the agent; after ``revoke`` the kept grant is useless."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    grantId = state_load(statePath).grantId
    assert pairing_run(["grants"]) == 0
    listing = capsys.readouterr().out
    assert grantId in listing and "dot" in listing and "messages:post,messages:read" in listing
    assert pairing_run(["revoke", grantId]) == 0
    assert capsys.readouterr().out.strip() == "revoked"
    assert pairing_run(["read", "--state", str(statePath)]) == 1
    assert "pair again" in capsys.readouterr().err


def test_admin_denies_a_code_and_the_device_stops_waiting(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """``deny`` ends a pairing: the waiting device is told and keeps no tokens."""
    statePath = tmp_path / "dot.json"
    thread, code = device_pairInThread(statePath, capsys)
    assert pairing_run(["deny", code]) == 0
    assert capsys.readouterr().out.strip() == "denied"
    thread.join(10.0)
    assert not thread.is_alive()
    assert not statePath.exists()
    assert pairing_run(["deny", code]) == 1


def test_admin_registers_lists_and_removes_a_connector(pairing_server, capsys) -> None:
    """``client add`` shows the secret once; ``list`` never does; ``remove`` ends it."""
    redirect = "https://connector.example.org/oauth/callback"
    assert pairing_run(["client", "add", "--agent", "gemini", "--redirect", redirect]) == 0
    printed = capsys.readouterr().out
    clientId = re.search(r"client_id:\s+(mcp_[0-9a-f]{16})", printed).group(1)
    secret = re.search(r"client_secret:\s+(mcs_\S+)", printed).group(1)
    assert pairing_run(["client", "list"]) == 0
    listing = capsys.readouterr().out
    assert clientId in listing and "gemini" in listing and redirect in listing
    assert secret not in listing
    assert pairing_run(["client", "remove", clientId]) == 0
    assert capsys.readouterr().out.strip() == "removed"
    assert pairing_run(["client", "list"]) == 0
    assert capsys.readouterr().out == ""
    assert pairing_run(["client", "remove", clientId]) == 1


def test_a_public_connector_gets_no_secret_and_a_bad_redirect_is_refused(
    pairing_server, capsys
) -> None:
    """``--public`` prints an id only; a plain-http redirect address is turned down."""
    redirect = "https://connector.example.org/oauth/callback"
    assert (
        pairing_run(["client", "add", "--agent", "probe", "--redirect", redirect, "--public"]) == 0
    )
    printed = capsys.readouterr().out
    assert "client_id:" in printed and "client_secret" not in printed
    bad = ["client", "add", "--agent", "probe", "--redirect", "http://connector.example.org/cb"]
    assert pairing_run(bad) == 1
    assert "HTTP 422" in capsys.readouterr().err


def test_admin_commands_need_the_service_token(pairing_server, capsys, monkeypatch) -> None:
    """Without MUSINGS_TOKEN the admin commands stop before calling the server."""
    monkeypatch.delenv("MUSINGS_TOKEN")
    assert pairing_run(["grants"]) == 1
    assert "MUSINGS_TOKEN" in capsys.readouterr().err


def test_a_wrong_code_is_refused(pairing_server, capsys) -> None:
    """Approving a code no device is showing fails plainly."""
    assert pairing_run(["approve", "--agent", "dot", "0000000000"]) == 1
    assert "HTTP 404" in capsys.readouterr().err


def test_missing_state_is_reported(pairing_server, tmp_path: Path, capsys) -> None:
    """``read`` before pairing says to pair first."""
    assert pairing_run(["read", "--state", str(tmp_path / "absent.json")]) == 1
    assert "pair first" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    [
        "http://musings.example.org/api/v1",
        "https://user:secret@musings.example.org/api/v1",
        "https://musings.example.org/api/v1?x=1",
        "https://musings.example.org/",
        "",
    ],
)
def test_secrets_are_only_sent_to_a_sound_https_url(url: str) -> None:
    """Plain http beyond loopback, embedded credentials and wrong paths are refused."""
    with pytest.raises(PairingFailure):
        url_check(url)


def test_loopback_http_is_allowed_for_testing() -> None:
    """The one plain-http exception is this machine."""
    assert url_check("http://127.0.0.1:8000/api/v1/") == "http://127.0.0.1:8000/api/v1"


def fetch_failing(monkeypatch, failures: list[Exception]):
    """Make the next reads of the room fail in turn, then work again; return the count of reads."""
    real = pairing.messages_fetch
    reads = {"count": 0}

    def fetch(session):
        reads["count"] += 1
        if failures:
            raise failures.pop(0)
        return real(session)

    monkeypatch.setattr(pairing, "messages_fetch", fetch)
    return reads


def test_watch_sits_through_a_server_restart_and_delivers_what_came_after(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """Refused connections and a 502 in the middle of a watch do not end it."""
    monkeypatch.setattr(pairing, "WATCH_INTERVAL_FLOOR_SECONDS", 0.05)
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    room_post(pairing_server, "rudolph", "[spark] @dot after the restart")
    reads = fetch_failing(
        monkeypatch,
        [
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("slow"),
            pairing.ServerAway("Reading messages failed: HTTP 502"),
        ],
    )
    watch = ["watch", "--state", str(statePath), "--timeout", "5", "--interval", "0.05"]
    assert pairing_run(watch) == 0
    captured = capsys.readouterr()
    assert [json.loads(line)["content"] for line in captured.out.splitlines()] == [
        "[spark] @dot after the restart"
    ]
    assert reads["count"] == 4
    # Said once when the server went and once when it came back, not per attempt.
    assert captured.err.count("still trying") == 1
    assert captured.err.count("the server is back") == 1
    assert "ConnectError" in captured.err


def test_watch_fails_when_the_server_is_still_away_as_the_time_runs_out(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """An outage longer than the watch is reported, not passed off as a quiet room."""
    monkeypatch.setattr(pairing, "WATCH_INTERVAL_FLOOR_SECONDS", 0.05)
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    fetch_failing(monkeypatch, [httpx.ConnectError("refused") for _ in range(1000)])
    started = time.monotonic()
    watch = ["watch", "--state", str(statePath), "--timeout", "0.4", "--interval", "0.05"]
    assert pairing_run(watch) == 1
    assert 0.2 < time.monotonic() - started < 3.0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "could not reach the server" in captured.err

    fetch_failing(monkeypatch, [pairing.ServerAway("Reading messages failed: HTTP 503")] * 1000)
    assert pairing_run(watch) == 1
    assert "HTTP 503" in capsys.readouterr().err


def test_a_single_look_does_not_wait_for_a_server_that_is_away(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """--timeout 0 looks once, as it says, and fails at once if it cannot."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    reads = fetch_failing(monkeypatch, [httpx.ConnectError("refused")])
    assert pairing_run(["watch", "--state", str(statePath), "--timeout", "0"]) == 1
    assert reads["count"] == 1


def test_watch_does_not_wait_on_a_revoked_grant(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """A refusal is final: the watch ends at once and says to pair again."""
    monkeypatch.setattr(pairing, "WATCH_INTERVAL_FLOOR_SECONDS", 0.05)
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    reads = fetch_failing(
        monkeypatch, [pairing.PairingFailure("The grant has lapsed or was revoked; pair again.")]
    )
    started = time.monotonic()
    watch = ["watch", "--state", str(statePath), "--timeout", "30", "--interval", "0.05"]
    assert pairing_run(watch) == 1
    assert time.monotonic() - started < 3.0 and reads["count"] == 1
    assert "pair again" in capsys.readouterr().err


def test_a_server_error_is_told_apart_from_a_refusal() -> None:
    """500 and above may pass by themselves; 400 to 499 will not."""
    for status in (500, 502, 503):
        with pytest.raises(pairing.ServerAway):
            pairing._reply_check(httpx.Response(status), "Reading messages")
    for status in (400, 401, 403, 404):
        with pytest.raises(pairing.PairingFailure) as refused:
            pairing._reply_check(httpx.Response(status), "Reading messages")
        assert not isinstance(refused.value, pairing.ServerAway)
    pairing._reply_check(httpx.Response(200), "Reading messages")


def test_a_paired_agent_lists_fetches_and_saves_files_once_its_grant_is_widened(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """musings-pair ls, get and put work a grant's file scopes, and grant --add gives them to it."""
    statePath = tmp_path / "state" / "dot.json"
    device_pairFully(statePath, capsys)
    state = state_load(statePath)
    args = ["--state", str(statePath)]

    assert pairing_run(["ls", *args]) == 1
    assert "files:read" in capsys.readouterr().err

    assert pairing_run(["grant", state.grantId[:6], "--add", "files:read", "files:write"]) == 0
    assert "files:read,files:write,messages:post,messages:read" in capsys.readouterr().out
    assert pairing_run(["grant", "zzzz", "--add", "files:read"]) == 1
    assert "0 grants begin with 'zzzz'" in capsys.readouterr().err

    local = tmp_path / "scene 1.png"
    local.write_bytes(b"\x89PNG-bytes")
    assert pairing_run(["put", *args, str(local), "dot/out/scene 1.png"]) == 0
    assert "dot/out/scene 1.png  10 bytes" in capsys.readouterr().out
    assert pairing_run(["ls", *args, "dot/out"]) == 0
    assert "scene 1.png" in capsys.readouterr().out
    assert pairing_run(["ls", *args]) == 0
    top = capsys.readouterr().out
    assert "dot/" in top and "rooms" not in top and "pairing-grants" not in top
    fetched = tmp_path / "back.png"
    assert pairing_run(["get", *args, "-o", str(fetched), "dot/out/scene 1.png"]) == 0
    assert fetched.read_bytes() == b"\x89PNG-bytes"
    capsys.readouterr()

    assert pairing_run(["put", *args, str(local), "dot/out/scene 1.png"]) == 1
    assert "already" in capsys.readouterr().err, "put does not replace unless told to"
    assert pairing_run(["put", *args, "--overwrite", str(local), "dot/out/scene 1.png"]) == 0
    assert pairing_run(["ls", *args, "dot/out"]) == 0
    assert "dot          scene 1.png" in capsys.readouterr().out, "ls names the saver"
    assert pairing_run(["put", *args, str(local), "rooms/main/current.jsonl"]) == 1
    assert "kept for the server's own records" in capsys.readouterr().err
    assert pairing_run(["get", *args, "dot/out"]) == 1
    assert "is a folder; use ls" in capsys.readouterr().err
    assert pairing_run(["put", *args, str(tmp_path / "absent"), "dot/x"]) == 1
    assert "Cannot read" in capsys.readouterr().err
    printed_tokens = state_load(statePath)
    assert printed_tokens.accessToken not in top


def test_approving_with_user_confines_the_device_to_a_room_and_folder_of_its_name(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """musings-pair approve --user makes the agent a user, and grants says so."""
    statePath = tmp_path / "state" / "dot.json"
    thread, code = device_pairInThread(statePath, capsys)
    assert pairing_run(["approve", "--agent", "dot", "--post", "--user", code]) == 0
    thread.join(10.0)
    assert not thread.is_alive()
    capsys.readouterr()
    assert pairing_run(["grants"]) == 0
    assert "confined to user dot" in capsys.readouterr().out
    args = ["--state", str(statePath)]
    assert pairing_run(["say", *args, "hello from home"]) == 1, "the main room is not this user's"
    capsys.readouterr()


def test_pending_lists_what_waits_and_gives_the_command_that_approves_it(
    pairing_server, tmp_path: Path, capsys
) -> None:
    """musings-pair pending shows the owner each request as the server holds it, marked when it asks for everything."""
    assert pairing_run(["pending"]) == 0
    assert "nothing is waiting for approval" in capsys.readouterr().out
    statePath = tmp_path / "state" / "dot.json"
    thread, code = device_pairInThread(statePath, capsys)
    assert pairing_run(["pending"]) == 0
    shown = capsys.readouterr().out
    assert "dot asks for the WHOLE server: messages:post,messages:read" in shown
    assert f"    musings-pair approve {code} --agent dot --post\n" in shown
    assert pairing_run(["approve", "--agent", "dot", "--post", code]) == 0
    thread.join(10.0)
    capsys.readouterr()
    assert pairing_run(["pending"]) == 0
    assert "nothing is waiting for approval" in capsys.readouterr().out


def test_admin_makes_an_organisation_and_moves_a_room_into_it(pairing_server, capsys) -> None:
    """``org add`` makes one, ``org move`` takes a room there by the word ``org list`` writes it."""
    admin = pairing_server.client()
    assert admin.post("/rooms", json={"name": "dharma"}).status_code == 201
    assert pairing_run(["org", "add", "films"]) == 0
    assert capsys.readouterr().out.strip() == "made +films"
    assert pairing_run(["org", "add", "films"]) == 0
    assert capsys.readouterr().out.strip() == "already there: +films"
    assert pairing_run(["org", "add", "files"]) == 1
    capsys.readouterr()
    assert pairing_run(["org", "move", "dharma", "films"]) == 0
    assert capsys.readouterr().out.strip() == "moved dharma to +films; it is now films/dharma"
    assert pairing_run(["org", "list"]) == 0
    listing = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert [line[0] for line in listing] == ["+musings", "main", "+films", "films/dharma"]
    assert pairing_run(["org", "move", "films/dharma", "musings"]) == 0
    assert capsys.readouterr().out.strip() == "moved films/dharma to +musings; it is now dharma"
    for room, org in (("nowhere", "films"), ("dharma", "nowhere"), ("main", "films")):
        assert pairing_run(["org", "move", room, org]) == 1, (room, org)
    assert [(room["org"], room["name"]) for room in admin.get("/rooms").json()] == [
        ("musings", "main"), ("musings", "dharma"),
    ]  # fmt: skip


def test_admin_approves_a_device_to_administer_the_server(pairing_server, tmp_path: Path, capsys) -> None:
    """``approve --admin`` gives the scope in one step; ``grant --add`` gives it to a grant that exists."""
    first = tmp_path / "first.json"
    thread, code = device_pairInThread(first, capsys)
    assert pairing_run(["approve", "--agent", "dot", "--post", "--admin", code]) == 0
    thread.join(10.0)
    capsys.readouterr()
    headers = {"Authorization": f"Bearer {state_load(first).accessToken}"}
    admin = pairing_server.client()
    assert admin.post("/orgs", json={"name": "films"}, headers=headers).status_code == 201

    second = tmp_path / "second.json"
    device_pairFully(second, capsys)
    later = {"Authorization": f"Bearer {state_load(second).accessToken}"}
    assert admin.post("/orgs", json={"name": "lab"}, headers=later).status_code == 403
    assert pairing_run(["grant", state_load(second).grantId[:8], "--add", "server:admin"]) == 0
    assert "server:admin" in capsys.readouterr().out
    assert admin.post("/orgs", json={"name": "lab"}, headers=later).status_code == 201


def test_a_token_near_its_end_is_renewed_before_the_request_and_not_by_a_refusal(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """With under ten minutes left the client renews first, so no request meets a 401; with more, it does not."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    before = state_load(statePath)
    assert before.accessExpiresAt is not None and before.refreshExpiresAt is not None
    assert before.refreshExpiresAt > before.accessExpiresAt > time.time()
    statuses: list[int] = []
    with client_open(pairing_server.url) as client:
        client.event_hooks["response"].append(lambda response: statuses.append(response.status_code))
        session = PairSession(client, state_load(statePath), statePath)
        early = time.time() + ps.ACCESS_SECONDS - pairing.RENEW_MARGIN_SECONDS - 60
        monkeypatch.setattr(ps.time, "time", lambda: early)
        assert session.request_send("GET").status_code == 200
        assert state_load(statePath) == before, "not yet due: nothing renewed"

        near = early + 120
        monkeypatch.setattr(ps.time, "time", lambda: near)
        assert session.request_send("POST", {"content": "said on time"}).status_code == 201
        after = state_load(statePath)
        assert after.refreshToken != before.refreshToken and after.grantId == before.grantId
        assert after.accessExpiresAt == pytest.approx(near + ps.ACCESS_SECONDS)
        assert 401 not in statuses, statuses
        # A second run that loaded the old state takes up the renewal and sends nothing of its own.
        other = PairSession(client, before, statePath)
        assert other.path_send("GET", "messages").status_code == 200
        assert other.state == after == state_load(statePath)


def test_a_state_from_an_older_or_a_newer_client_still_loads(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """One without the expiry times is renewed the old way and then has them; one with a field unknown here loads."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    kept = json.loads(statePath.read_text())
    old = {key: kept[key] for key in ("accessToken", "refreshToken", "agent", "scope", "grantId")}
    statePath.write_text(json.dumps(old | {"somethingLater": 1}))
    loaded = state_load(statePath)
    assert loaded.accessExpiresAt is None and not loaded.renewal_checkIsDue(time.time() + 10**9)
    assert pairing_run(["status", "--state", str(statePath)]) == 0
    assert "expiry not recorded" in capsys.readouterr().out
    later = time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    assert pairing_run(["read", "--state", str(statePath)]) == 0
    capsys.readouterr()
    assert state_load(statePath).accessExpiresAt == pytest.approx(later + ps.ACCESS_SECONDS)
    assert pairing_run(["status", "--state", str(statePath)]) == 0
    printed = capsys.readouterr().out
    assert "access token: 60 minutes left" in printed and "grant: renewable for another" in printed
    assert state_load(statePath).accessToken not in printed and state_load(statePath).refreshToken not in printed


def test_a_client_made_to_speak_json_still_renews_as_a_form(
    pairing_server, tmp_path: Path, capsys, monkeypatch
) -> None:
    """Issue #77: a JSON content type set on the whole client must not label the refresh, or the server refuses it."""
    statePath = tmp_path / "dot.json"
    device_pairFully(statePath, capsys)
    before = state_load(statePath)
    later = time.time() + ps.ACCESS_SECONDS + 1
    monkeypatch.setattr(ps.time, "time", lambda: later)
    with client_open(pairing_server.url) as client:
        client.headers["Content-Type"] = "application/json"
        session = PairSession(client, state_load(statePath), statePath)
        assert session.request_send("POST", {"content": "after the hour"}).status_code == 201
    assert state_load(statePath).refreshToken != before.refreshToken
