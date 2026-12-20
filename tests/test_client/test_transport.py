"""Tests for the shared client factory's TLS and proxy resolution."""

from __future__ import annotations

import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from client import transport
from client.transport import proxy_resolve, tlsOptions_build


def test_http_url_ignores_tls_variables(tmp_path: Path) -> None:
    """For a plain http URL the TLS variables are not consulted at all."""
    options = tlsOptions_build(
        "http://127.0.0.1:8000/api/v1",
        {"MUSINGS_CA_CERT": str(tmp_path / "absent.pem")},
    )
    assert options is None


def test_https_without_ca_uses_system_trust() -> None:
    """With no CA named the system trust store applies; verification is never off."""
    options = tlsOptions_build("https://example.invalid/api/v1", {})
    assert options is not None
    assert options.caFile is None
    assert options.clientCert is None
    context = options.sslContext_build()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_https_pins_ca_and_presents_client_cert(tmp_path: Path) -> None:
    """A named CA becomes the verify path and a cert pair is passed through."""
    for name in ("ca.pem", "me.pem", "me.key"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    options = tlsOptions_build(
        "https://127.0.0.1:8443/api/v1",
        {
            "MUSINGS_CA_CERT": str(tmp_path / "ca.pem"),
            "MUSINGS_CLIENT_CERT": str(tmp_path / "me.pem"),
            "MUSINGS_CLIENT_KEY": str(tmp_path / "me.key"),
        },
    )
    assert options is not None
    assert options.caFile == str(tmp_path / "ca.pem")
    assert options.clientCert == (str(tmp_path / "me.pem"), str(tmp_path / "me.key"))


def test_client_cert_without_key_exits(tmp_path: Path) -> None:
    """Half a client identity is a configuration error."""
    (tmp_path / "me.pem").write_text("cert", encoding="utf-8")
    with pytest.raises(SystemExit):
        tlsOptions_build(
            "https://127.0.0.1:8443/api/v1",
            {"MUSINGS_CLIENT_CERT": str(tmp_path / "me.pem")},
        )


def test_missing_ca_file_exits(tmp_path: Path) -> None:
    """A CA path that does not exist fails before any connection is attempted."""
    with pytest.raises(SystemExit):
        tlsOptions_build(
            "https://127.0.0.1:8443/api/v1",
            {"MUSINGS_CA_CERT": str(tmp_path / "absent.pem")},
        )


def test_proxy_unset_means_direct() -> None:
    """Without MUSINGS_PROXY there is no proxy, whatever HTTPS_PROXY says."""
    assert proxy_resolve({}) is None
    assert proxy_resolve({"MUSINGS_PROXY": "  "}) is None
    assert proxy_resolve({"HTTPS_PROXY": "http://127.0.0.1:3128"}) is None


def test_proxy_url_is_passed_through() -> None:
    """A well-formed proxy URL comes back as written."""
    assert proxy_resolve({"MUSINGS_PROXY": "http://127.0.0.1:39879"}) == "http://127.0.0.1:39879"


@pytest.mark.parametrize("value", ["127.0.0.1:3128", "ftp://proxy.invalid:21", "http://"])
def test_proxy_malformed_exits(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    """A value that is not an http(s) proxy URL stops the tool with a clear message."""
    with pytest.raises(SystemExit) as raised:
        proxy_resolve({"MUSINGS_PROXY": value})
    assert raised.value.code == 2
    assert "MUSINGS_PROXY" in capsys.readouterr().err


class _RecordingProxy(BaseHTTPRequestHandler):
    """A stand-in forward proxy that records the target and answers itself."""

    targets: ClassVar[list[str]] = []

    def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler calls do_GET by name
        """Record the absolute URL asked for and reply with an empty object."""
        self.targets.append(self.path)
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 -- base signature
        """Keep the test output quiet."""


def test_client_build_goes_through_named_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """With MUSINGS_PROXY set, a request reaches the proxy, addressed to the server."""
    _RecordingProxy.targets = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingProxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(transport, "env_load", lambda: None)
        monkeypatch.setenv("MUSINGS_URL", "http://musings.invalid:8888/api/v1")
        monkeypatch.setenv("MUSINGS_TOKEN", "t")
        monkeypatch.setenv("MUSINGS_PROXY", f"http://127.0.0.1:{server.server_address[1]}")
        with transport.client_build(timeout=5.0) as client:
            assert client.get("/messages").status_code == 200
    finally:
        server.shutdown()
        server.server_close()
    assert _RecordingProxy.targets == ["http://musings.invalid:8888/api/v1/messages"]


def test_client_build_ignores_general_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTPS_PROXY and HTTP_PROXY alone never route a musings client."""
    monkeypatch.setattr(transport, "env_load", lambda: None)
    monkeypatch.setenv("MUSINGS_URL", "http://127.0.0.1:9/api/v1")
    monkeypatch.setenv("MUSINGS_TOKEN", "t")
    monkeypatch.delenv("MUSINGS_PROXY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with transport.client_build(timeout=2.0) as client:
        assert client.trust_env is False
