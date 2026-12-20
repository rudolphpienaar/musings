"""Tests for the server entry point's exposure and TLS gating."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import logging
import re
import subprocess

import pytest

from app.core.config import settings_get
from app import __version__
from app.main import (
    LOG_PLANS,
    SPLASH_ART,
    logging_apply,
    uvicornLogConfig_build,
    pollerUrl_derive,
    revision_read,
    server_run,
    splash_render,
)


@pytest.fixture
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture ``uvicorn.run`` keyword arguments instead of serving."""
    calls: list[dict[str, object]] = []

    def run_fake(app: object, **kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setattr("app.main.uvicorn.run", run_fake)
    return calls


@pytest.fixture
def fresh_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Generator[None, None, None]:
    """Clear the settings cache and the TLS variables around each test.

    Also runs from an empty directory, so a real ``.env`` in the
    repository root cannot leak its TLS setup into these tests.
    """
    monkeypatch.chdir(tmp_path)
    for name in (
        "MUSINGS_URL",
        "MUSINGS_TLS_CERT",
        "MUSINGS_TLS_KEY",
        "MUSINGS_TLS_CLIENT_CA",
    ):
        monkeypatch.delenv(name, raising=False)
    settings_get.cache_clear()
    yield
    settings_get.cache_clear()


def test_loopback_plain_http_is_allowed(
    uvicorn_calls: list[dict[str, object]], fresh_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default loopback listener needs no TLS and no flag."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    server_run([])
    assert uvicorn_calls[0]["host"] == "127.0.0.1"
    assert "ssl_certfile" not in uvicorn_calls[0]


def test_public_plain_http_is_refused(
    uvicorn_calls: list[dict[str, object]], fresh_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listening beyond loopback in the clear is refused without --insecure."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    with pytest.raises(SystemExit) as excinfo:
        server_run(["--public"])
    assert excinfo.value.code == 2
    assert uvicorn_calls == []


def test_public_plain_http_with_insecure_is_allowed(
    uvicorn_calls: list[dict[str, object]], fresh_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--insecure accepts the cleartext exposure on purpose."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    server_run(["--public", "--insecure"])
    assert uvicorn_calls[0]["host"] == "0.0.0.0"


def test_https_without_files_is_refused(
    uvicorn_calls: list[dict[str, object]], fresh_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An https URL with no certificate is a startup error, even on loopback."""
    monkeypatch.setenv("MUSINGS_URL", "https://127.0.0.1:8443/api/v1")
    with pytest.raises(SystemExit):
        server_run([])
    assert uvicorn_calls == []


def test_public_https_passes_tls_files_to_uvicorn(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With TLS configured, --public needs no --insecure and uvicorn gets the files."""
    for name in ("server.pem", "server.key"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    monkeypatch.setenv("MUSINGS_URL", "https://127.0.0.1:8443/api/v1")
    monkeypatch.setenv("MUSINGS_TLS_CERT", str(tmp_path / "server.pem"))
    monkeypatch.setenv("MUSINGS_TLS_KEY", str(tmp_path / "server.key"))
    server_run(["--public"])
    call = uvicorn_calls[0]
    assert call["host"] == "0.0.0.0"
    assert call["port"] == 8443
    assert call["ssl_certfile"] == str(tmp_path / "server.pem")
    assert "ssl_ca_certs" not in call


def test_poller_url_defaults_to_loopback_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """A public hostname that resolves off-box is replaced by 127.0.0.1."""
    monkeypatch.setattr(
        "app.main.socket.getaddrinfo",
        lambda host, port: [(None, None, None, None, ("73.167.233.252", 0))],
    )
    url = pollerUrl_derive("https://musings.example.org:8888/api/v1", 8888, "https")
    assert url == "https://127.0.0.1:8888/api/v1"


def test_poller_url_keeps_hostname_that_resolves_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An /etc/hosts override keeps the name, so a public certificate verifies."""
    monkeypatch.setattr(
        "app.main.socket.getaddrinfo",
        lambda host, port: [(None, None, None, None, ("127.0.0.1", 0))],
    )
    url = pollerUrl_derive("https://musings.example.org:8888/api/v1", 8888, "https")
    assert url == "https://musings.example.org:8888/api/v1"


def test_poller_url_without_configured_url() -> None:
    """With no MUSINGS_URL at all the poller dials plain loopback."""
    assert pollerUrl_derive(None, 8000, "http") == "http://127.0.0.1:8000/api/v1"


def test_poller_url_unresolvable_name_falls_back() -> None:
    """A name that does not resolve is not trusted to be loopback."""
    url = pollerUrl_derive("https://no-such-host.invalid:8888/api/v1", 8888, "https")
    assert url == "https://127.0.0.1:8888/api/v1"


def test_splash_names_the_service_and_its_version() -> None:
    """The banner carries the figlet name, the version and the address."""
    banner = splash_render("9.8.7", "https://0.0.0.0:8443", False)
    assert SPLASH_ART.strip("\n") in banner
    assert banner.splitlines()[-1] == "  version 9.8.7   listening on https://0.0.0.0:8443"


def test_splash_says_when_a_poller_runs_in_process() -> None:
    """An in-process poller makes this host an execution target, so it is announced."""
    assert "poller: in process" in splash_render("9.8.7", "http://127.0.0.1:8000", True)
    assert "poller" not in splash_render("9.8.7", "http://127.0.0.1:8000", False)


def test_splash_art_has_no_trailing_whitespace_and_fits_a_terminal() -> None:
    """The lettering stays inside 80 columns and carries no stray spaces."""
    for line in SPLASH_ART.splitlines():
        assert line == line.rstrip()
        assert len(line) <= 80


def test_server_prints_the_splash_before_serving(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Starting the server prints the banner, on stderr, with the real version."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    monkeypatch.setattr("app.main.revision_read", lambda: "abc1234")
    server_run([])
    captured = capsys.readouterr()
    assert SPLASH_ART.strip("\n") in captured.err
    assert f"version {__version__} (abc1234)   listening on http://127.0.0.1:8000" in captured.err
    assert captured.out == ""
    assert len(uvicorn_calls) == 1


def test_refused_start_prints_no_splash(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refused start shows only its error, not a banner for a server that never ran."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    with pytest.raises(SystemExit):
        server_run(["--public"])
    assert "version" not in capsys.readouterr().err
    assert uvicorn_calls == []


def test_splash_shows_the_revision_beside_the_version() -> None:
    """A known revision follows the version in parentheses; an unknown one is left out."""
    withRevision = splash_render("9.8.7", "http://127.0.0.1:8000", False, "abc1234")
    assert withRevision.splitlines()[-1].startswith("  version 9.8.7 (abc1234)   listening")
    assert "(" not in splash_render("9.8.7", "http://127.0.0.1:8000", False).splitlines()[-1]


def test_revision_is_the_short_hash_of_a_checkout(tmp_path: Path) -> None:
    """Inside a git checkout the revision is what git reports for HEAD."""
    environment = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    for arguments in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "first"]):
        subprocess.run(["git", "-C", str(tmp_path), *arguments], check=True, env=environment)
    expected = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "--short", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert expected
    assert revision_read(tmp_path) == expected


def test_revision_is_none_outside_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory that is not a git checkout has no revision."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert revision_read(tmp_path) is None


def test_revision_is_none_when_git_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a git executable the banner simply has no revision."""
    monkeypatch.setenv("PATH", str(tmp_path))
    assert revision_read() is None


def test_revision_is_none_when_git_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A git that hangs past the time limit costs the start nothing but the revision."""

    def run_hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=0.0)

    monkeypatch.setattr("app.main.subprocess.run", run_hang)
    assert revision_read() is None


@pytest.fixture
def logging_levels() -> Generator[None, None, None]:
    """Put the root and httpx logger levels back after a test changes them."""
    root = logging.getLogger()
    httpxLogger = logging.getLogger("httpx")
    saved = (root.level, httpxLogger.level)
    yield
    root.setLevel(saved[0])
    httpxLogger.setLevel(saved[1])


def test_default_log_level_is_info_with_request_lines(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    logging_levels: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no flag the server logs each request, and httpx does not repeat the poller's."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    server_run([])
    assert uvicorn_calls[0]["log_level"] == "info"
    assert uvicorn_calls[0]["access_log"] is True
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("httpx").level == logging.WARNING


def test_quiet_drops_request_lines_but_keeps_start_and_stop(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    logging_levels: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--log-level quiet turns the access log off and raises musings' loggers to warning."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    server_run(["--log-level", "quiet"])
    assert uvicorn_calls[0]["access_log"] is False
    assert uvicorn_calls[0]["log_level"] == "info"
    assert logging.getLogger().level == logging.WARNING
    assert not logging.getLogger("musings.rush").isEnabledFor(logging.INFO)
    assert "version" in capsys.readouterr().err


def test_debug_opens_every_logger(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    logging_levels: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--log-level debug asks uvicorn, httpx and musings for their debug output."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    server_run(["--log-level", "debug"])
    assert uvicorn_calls[0]["log_level"] == "debug"
    assert uvicorn_calls[0]["access_log"] is True
    assert logging.getLogger().level == logging.DEBUG
    assert logging.getLogger("httpx").isEnabledFor(logging.DEBUG)


def test_unknown_log_level_is_refused_by_the_parser(
    uvicorn_calls: list[dict[str, object]], fresh_settings: None, logging_levels: None
) -> None:
    """A level outside the three choices is a usage error, and nothing starts."""
    with pytest.raises(SystemExit) as refusal:
        server_run(["--log-level", "loud"])
    assert refusal.value.code == 2
    assert uvicorn_calls == []


def test_logging_apply_rejects_an_unknown_level(logging_levels: None) -> None:
    """Called directly with a name that is not a plan, it raises instead of guessing."""
    with pytest.raises(ValueError, match="unknown log level"):
        logging_apply("loud")


def test_log_plans_are_the_three_documented_levels() -> None:
    """The flag offers exactly quiet, info and debug."""
    assert sorted(LOG_PLANS) == ["debug", "info", "quiet"]


def test_uvicorn_lines_carry_a_time_after_the_level() -> None:
    """Both uvicorn formats put the date and time straight after the level prefix."""
    formatters = uvicornLogConfig_build()["formatters"]
    assert formatters["default"]["fmt"] == "%(levelprefix)s %(asctime)s %(message)s"
    assert formatters["access"]["fmt"].startswith("%(levelprefix)s %(asctime)s %(client_addr)s")
    assert {formatter["datefmt"] for formatter in formatters.values()} == {"%Y-%m-%d %H:%M:%S"}


def test_building_the_log_config_leaves_uvicorns_own_untouched() -> None:
    """The timed configuration is a copy; uvicorn's module-level default is not edited."""
    import uvicorn.config

    before = repr(uvicorn.config.LOGGING_CONFIG)
    uvicornLogConfig_build()
    assert repr(uvicorn.config.LOGGING_CONFIG) == before
    assert "asctime" not in before


def test_a_formatted_access_line_reads_level_time_then_request() -> None:
    """Rendered through uvicorn's own formatter, an access line starts INFO: date time address."""
    from uvicorn.logging import AccessFormatter

    access = uvicornLogConfig_build()["formatters"]["access"]
    formatter = AccessFormatter(fmt=access["fmt"], datefmt=access["datefmt"], use_colors=False)
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/api/v1/messages", "1.1", 200),
        None,
    )
    line = formatter.format(record)
    assert re.fullmatch(
        r"INFO:\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} 127\.0\.0\.1:5000 - "
        r'"GET /api/v1/messages HTTP/1\.1" 200 OK',
        line,
    )


def test_the_server_hands_uvicorn_the_timed_log_config(
    uvicorn_calls: list[dict[str, object]],
    fresh_settings: None,
    logging_levels: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting the server passes the timed configuration, at every log level."""
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:8000/api/v1")
    for level in ("quiet", "info", "debug"):
        server_run(["--log-level", level])
    assert [call["log_config"] for call in uvicorn_calls] == [uvicornLogConfig_build()] * 3


def test_musings_own_lines_carry_the_same_time() -> None:
    """Lines from musings' loggers and httpx use the level, then the same time format."""
    from app.main import LOG_ROOT_FORMAT, LOG_TIME_FORMAT

    formatter = logging.Formatter(LOG_ROOT_FORMAT, LOG_TIME_FORMAT)
    record = logging.LogRecord("musings.rush", logging.INFO, __file__, 1, "hello", None, None)
    assert re.fullmatch(
        r"INFO:     \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} musings\.rush: hello",
        formatter.format(record),
    )
