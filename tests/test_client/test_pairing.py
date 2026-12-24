"""Tests for ``musings-pair`` against a real server: pair, use, renew, revoke."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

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


def device_pairInThread(statePath: Path, capsys, withPost: bool = True) -> tuple[threading.Thread, str]:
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
