"""Tests for the UPnP port-mapping tool, against a stand-in router."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from app import portmap
from app.portmap import (
    ControlPoint,
    PortmapError,
    controlPoint_fetch,
    controlPoint_parse,
    location_parse,
    mapping_add,
    mapping_delete,
    mappings_list,
    portmap_run,
)

SERVICE = "urn:schemas-upnp-org:service:WANIPConnection:1"
DESCRIPTION = f"""<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <device>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:Layer3Forwarding:1</serviceType>
        <controlURL>/upnp/control/Layer3</controlURL>
      </service>
    </serviceList>
    <deviceList><device><serviceList>
      <service>
        <serviceType>{SERVICE}</serviceType>
        <controlURL>/upnp/control/WAN</controlURL>
      </service>
    </serviceList></device></deviceList>
  </device>
</root>"""
FAULT = (
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
    "<detail><UPnPError><errorCode>{code}</errorCode>"
    "<errorDescription>{text}</errorDescription></UPnPError></detail>"
    "</s:Fault></s:Body></s:Envelope>"
)
LEASE_GRANTED = 86400


class _Router(BaseHTTPRequestHandler):
    """A stand-in gateway: one description and a table of mappings."""

    table: ClassVar[dict[tuple[int, str], dict[str, str]]] = {}
    actions: ClassVar[list[str]] = []

    def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler calls do_GET by name
        """Serve the device description."""
        self._reply_send(200, DESCRIPTION)

    def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler calls do_POST by name
        """Apply one SOAP action to the table."""
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        action = self.headers["SOAPAction"].strip('"').split("#")[1]
        self.actions.append(action)
        fields = dict(re.findall(r"<(New\w+)>([^<]*)</\1>", body))
        if action == "AddPortMapping":
            key = (int(fields["NewExternalPort"]), fields["NewProtocol"])
            held = self.table.get(key)
            if held and held["NewInternalClient"] != fields["NewInternalClient"]:
                self._reply_send(500, FAULT.format(code=718, text="ConflictInMappingEntry"))
                return
            self.table[key] = {**fields, "NewLeaseDuration": str(LEASE_GRANTED)}
            self._answer_send(action, {})
        elif action == "DeletePortMapping":
            key = (int(fields["NewExternalPort"]), fields["NewProtocol"])
            if key not in self.table:
                self._reply_send(500, FAULT.format(code=714, text="NoSuchEntryInArray"))
                return
            del self.table[key]
            self._answer_send(action, {})
        else:
            entries = list(self.table.values())
            index = int(fields["NewPortMappingIndex"])
            if index >= len(entries):
                self._reply_send(500, FAULT.format(code=713, text="SpecifiedArrayIndexInvalid"))
                return
            self._answer_send(action, entries[index])

    def _answer_send(self, action: str, fields: dict[str, str]) -> None:
        """Send a SOAP response carrying the given output arguments."""
        inner = "".join(f"<{name}>{value}</{name}>" for name, value in fields.items())
        self._reply_send(
            200,
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            f'<u:{action}Response xmlns:u="{SERVICE}">{inner}</u:{action}Response>'
            "</s:Body></s:Envelope>",
        )

    def _reply_send(self, status: int, text: str) -> None:
        """Send one XML reply."""
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 -- base signature
        """Keep the test output quiet."""


@pytest.fixture
def location() -> Iterator[str]:
    """Run the stand-in router and yield its description URL."""
    _Router.table = {}
    _Router.actions = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Router)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/desc.xml"
    finally:
        server.shutdown()
        server.server_close()


def test_location_is_read_from_an_ssdp_reply() -> None:
    """The LOCATION header is found whatever its case; a reply without one gives None."""
    reply = "HTTP/1.1 200 OK\r\nSERVER: x\r\nLOCATION: http://10.0.0.1:49152/d.xml\r\n\r\n"
    assert location_parse(reply) == "http://10.0.0.1:49152/d.xml"
    assert location_parse("HTTP/1.1 200 OK\r\nSERVER: x\r\n\r\n") is None


def test_description_yields_the_wan_service_not_the_first_service() -> None:
    """The WAN connection service is picked, and its control URL made absolute."""
    point = controlPoint_parse(DESCRIPTION, "http://10.0.0.1:49152/desc.xml")
    assert point == ControlPoint("http://10.0.0.1:49152/upnp/control/WAN", SERVICE)


def test_description_url_base_wins_over_location() -> None:
    """A URLBase in the description is what a relative control URL resolves against."""
    based = DESCRIPTION.replace("<device>", "<URLBase>http://192.168.1.1:5000/</URLBase><device>", 1)
    point = controlPoint_parse(based, "http://10.0.0.1:49152/desc.xml")
    assert point.controlUrl == "http://192.168.1.1:5000/upnp/control/WAN"


@pytest.mark.parametrize("description", ["<root></root>", "not xml at all"])
def test_description_without_a_wan_service_is_an_error(description: str) -> None:
    """A description that is malformed or lacks the service raises, never guesses."""
    with pytest.raises(PortmapError):
        controlPoint_parse(description, "http://10.0.0.1/desc.xml")


def test_description_url_must_be_http() -> None:
    """A file or https URL is refused before anything is opened."""
    with pytest.raises(PortmapError, match="must be http"):
        controlPoint_fetch("file:///etc/passwd")


def test_add_list_delete_round_trip(location: str) -> None:
    """A mapping added is listed with the lease the router granted, then removed."""
    point = controlPoint_fetch(location)
    assert mappings_list(point) == []
    mapping_add(point, externalPort=443, internalPort=8888, client="10.0.0.230")
    listed = mappings_list(point)
    assert [mapping.line_render() for mapping in listed] == [
        "443/TCP -> 10.0.0.230:8888  lease 86400 s  musings"
    ]
    mapping_delete(point, 443)
    assert mappings_list(point) == []


def test_adding_again_refreshes_without_duplicating(location: str) -> None:
    """Repeating an add, as the timer does, leaves one mapping."""
    point = controlPoint_fetch(location)
    for _ in range(3):
        mapping_add(point, externalPort=443, internalPort=8888, client="10.0.0.230")
    assert len(mappings_list(point)) == 1


def test_router_fault_carries_its_code_and_text(location: str) -> None:
    """A refusal surfaces the router's own error, not a bare HTTP 500."""
    point = controlPoint_fetch(location)
    mapping_add(point, externalPort=443, internalPort=8888, client="10.0.0.230")
    with pytest.raises(PortmapError, match="718 ConflictInMappingEntry"):
        mapping_add(point, externalPort=443, internalPort=8888, client="10.0.0.99")
    with pytest.raises(PortmapError, match="714 NoSuchEntryInArray"):
        mapping_delete(point, 80)


def test_command_adds_for_this_host_and_prints_the_table(
    location: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """``add`` without --client forwards to this host's own address on that route."""
    status = portmap_run(
        ["--location", location, "add", "--external", "443", "--internal", "8888"]
    )
    assert status == 0
    assert capsys.readouterr().out == "443/TCP -> 127.0.0.1:8888  lease 86400 s  musings\n"
    assert _Router.actions[0] == "AddPortMapping"


def test_command_list_and_delete(location: str, capsys: pytest.CaptureFixture[str]) -> None:
    """``list`` on an empty table says so; ``delete`` removes what ``add`` made."""
    assert portmap_run(["--location", location, "list"]) == 0
    assert capsys.readouterr().out == "no UPnP port mappings\n"
    arguments = ["--location", location, "add", "--external", "443", "--internal", "8888"]
    assert portmap_run(arguments) == 0
    assert portmap_run(["--location", location, "delete", "--external", "443"]) == 0
    assert capsys.readouterr().out.endswith("no UPnP port mappings\n")


def test_command_reports_a_missing_router(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no gateway answering, the command exits 1 with the reason on stderr."""

    def nothing_found() -> str:
        raise PortmapError("no UPnP gateway answered; is UPnP enabled on the router?")

    monkeypatch.setattr(portmap, "location_discover", nothing_found)
    assert portmap_run(["list"]) == 1
    assert "no UPnP gateway answered" in capsys.readouterr().err


@pytest.mark.parametrize("port", ["0", "65536", "https"])
def test_command_rejects_a_bad_port(port: str) -> None:
    """A port outside 1 to 65535, or not a number, is an argument error."""
    with pytest.raises(SystemExit) as raised:
        portmap_run(["add", "--external", port, "--internal", "8888"])
    assert raised.value.code == 2
