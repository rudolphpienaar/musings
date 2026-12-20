"""Ask the LAN's router, over UPnP, to forward a public port to this host.

A musings server behind a home router is reachable from outside only on
the ports the router forwards. This module adds, lists and removes such
forwards by speaking the UPnP Internet Gateway Device protocol to the
router, so a forward can be made from the server host itself with no
login to the router's admin page. It exists because some clients sit
behind an egress proxy that passes only port 443, while the server
listens on an unprivileged port: a forward from public 443 to that port
serves them with no change to the server.

Routers commonly cap the lifetime of such a mapping (a day is typical)
and forget it on reboot, so the add is meant to be repeated from a
timer. Adding a mapping that already exists refreshes it.

Key components:
    - ControlPoint: where and how the router takes port-mapping calls.
    - PortMapping: one forward as the router reports it.
    - PortmapError: any failure to find or command the router.
    - location_discover: find the router's description URL by SSDP.
    - controlPoint_fetch: read that description into a ControlPoint.
    - mapping_add, mapping_delete, mappings_list: the three operations.
    - portmap_run: the ``musings-portmap`` console script.

Typical usage:
    point = controlPoint_fetch(location_discover())
    mapping_add(point, externalPort=443, internalPort=8888, client="10.0.0.230")

Dependencies:
    Standard library only. Assumes a router with UPnP enabled that offers
    a ``WANIPConnection`` or ``WANPPPConnection`` service, version 1 or 2,
    and an IPv4 LAN.
"""

from __future__ import annotations

import argparse
import socket
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree
from xml.sax.saxutils import escape

SSDP_ADDRESS: str = "239.255.255.250"
SSDP_PORT: int = 1900
SSDP_TARGET: str = "urn:schemas-upnp-org:device:InternetGatewayDevice:1"
SSDP_WAIT_SECONDS: float = 4.0
SSDP_ATTEMPTS: int = 2
HTTP_TIMEOUT_SECONDS: float = 30.0
SERVICE_PREFIXES: tuple[str, ...] = (
    "urn:schemas-upnp-org:service:WANIPConnection:",
    "urn:schemas-upnp-org:service:WANPPPConnection:",
)
LISTING_LIMIT: int = 256
DEFAULT_DESCRIPTION: str = "musings"
SOAP_ENVELOPE: str = (
    '<?xml version="1.0"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    '<s:Body><u:{action} xmlns:u="{service}">{arguments}</u:{action}></s:Body>'
    "</s:Envelope>"
)


class PortmapError(Exception):
    """The router could not be found, or refused or failed a request.

    Example:
        >>> str(PortmapError("no UPnP gateway answered"))
        'no UPnP gateway answered'
    """


@dataclass(frozen=True)
class ControlPoint:
    """Where and how the router takes port-mapping calls.

    Attributes:
        controlUrl: Absolute URL that SOAP requests are posted to.
        serviceType: The service's URN, which names the SOAP namespace.

    Example:
        >>> ControlPoint("http://10.0.0.1:49152/ctl", SERVICE_PREFIXES[0] + "1").controlUrl
        'http://10.0.0.1:49152/ctl'
    """

    controlUrl: str
    serviceType: str


@dataclass(frozen=True)
class PortMapping:
    """One forward as the router reports it.

    Attributes:
        externalPort: Public port on the router.
        protocol: ``TCP`` or ``UDP``.
        client: LAN address the port is forwarded to.
        internalPort: Port on that address.
        leaseSeconds: Seconds until the router drops the mapping; 0 means
            it does not expire.
        description: Label the mapping was created with.

    Example:
        >>> PortMapping(443, "TCP", "10.0.0.230", 8888, 86400, "musings").line_render()
        '443/TCP -> 10.0.0.230:8888  lease 86400 s  musings'
    """

    externalPort: int
    protocol: str
    client: str
    internalPort: int
    leaseSeconds: int
    description: str

    def line_render(self) -> str:
        """Render the mapping as one line for a listing.

        Returns:
            The ports, target, lease and description, in that order.

        Example:
            >>> PortMapping(80, "TCP", "10.0.0.2", 8080, 0, "acme").line_render()
            '80/TCP -> 10.0.0.2:8080  lease permanent  acme'
        """
        lease: str = f"{self.leaseSeconds} s" if self.leaseSeconds else "permanent"
        target: str = f"{self.client}:{self.internalPort}"
        return f"{self.externalPort}/{self.protocol} -> {target}  lease {lease}  {self.description}"


def location_parse(reply: str) -> str | None:
    """Extract the description URL from one SSDP reply.

    Args:
        reply: The reply datagram as text, header lines and all.

    Returns:
        The value of its ``LOCATION`` header, or None when it has none.

    Example:
        >>> location_parse("HTTP/1.1 200 OK\\r\\nLocation: http://10.0.0.1:5000/d.xml\\r\\n\\r\\n")
        'http://10.0.0.1:5000/d.xml'
    """
    for line in reply.splitlines():
        name, separator, value = line.partition(":")
        if separator and name.strip().lower() == "location":
            return value.strip()
    return None


def location_discover(waitSeconds: float = SSDP_WAIT_SECONDS) -> str:
    """Find the router's description URL by SSDP multicast search.

    Args:
        waitSeconds: How long to listen for a reply, in seconds.

    Returns:
        The description URL of the first gateway that answers.

    Raises:
        PortmapError: When no gateway answers in time, which usually means
            UPnP is switched off on the router.

    Example:
        >>> location_discover()  # doctest: +SKIP
        'http://10.0.0.1:49152/IGDdevicedesc_brlan0.xml'
    """
    search: bytes = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {SSDP_ADDRESS}:{SSDP_PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        f"ST: {SSDP_TARGET}\r\n\r\n"
    ).encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(waitSeconds)
        for _ in range(SSDP_ATTEMPTS):
            sock.sendto(search, (SSDP_ADDRESS, SSDP_PORT))
        try:
            while True:
                data, _sender = sock.recvfrom(4096)
                location: str | None = location_parse(data.decode(errors="replace"))
                if location:
                    return location
        except (TimeoutError, OSError) as error:
            raise PortmapError(
                "no UPnP gateway answered; is UPnP enabled on the router?"
            ) from error


def _name_strip(tag: str) -> str:
    """Drop the XML namespace from an element tag.

    Args:
        tag: Tag as ElementTree gives it, ``{namespace}name`` or ``name``.

    Returns:
        The bare element name.
    """
    return tag.rsplit("}", 1)[-1]


def _child_read(element: ElementTree.Element, name: str) -> str:
    """Read the text of a direct child, whatever its namespace.

    Args:
        element: Parent element.
        name: Bare name of the child wanted.

    Returns:
        The child's text, stripped, or an empty string when absent.
    """
    for child in element:
        if _name_strip(child.tag) == name:
            return (child.text or "").strip()
    return ""


def controlPoint_parse(description: str, location: str) -> ControlPoint:
    """Find the port-mapping service in a device description.

    Args:
        description: The router's device description XML.
        location: URL the description was fetched from; a relative control
            URL is resolved against it, or against ``URLBase`` when the
            description gives one.

    Returns:
        The control point of the first WAN connection service listed.

    Raises:
        PortmapError: When the XML is malformed or offers no such service.

    Example:
        >>> xml = (
        ...     "<root><service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1"
        ...     "</serviceType><controlURL>/ctl</controlURL></service></root>"
        ... )
        >>> controlPoint_parse(xml, "http://10.0.0.1:5000/d.xml").controlUrl
        'http://10.0.0.1:5000/ctl'
    """
    try:
        root: ElementTree.Element = ElementTree.fromstring(description)
    except ElementTree.ParseError as error:
        raise PortmapError(f"the router's description is not valid XML: {error}") from error
    base: str = _child_read(root, "URLBase") or location
    for element in root.iter():
        if _name_strip(element.tag) != "service":
            continue
        serviceType: str = _child_read(element, "serviceType")
        controlPath: str = _child_read(element, "controlURL")
        if serviceType.startswith(SERVICE_PREFIXES) and controlPath:
            return ControlPoint(controlUrl=urljoin(base, controlPath), serviceType=serviceType)
    raise PortmapError("the router's description offers no WAN connection service")


def controlPoint_fetch(location: str) -> ControlPoint:
    """Fetch the router's description and find its port-mapping service.

    Args:
        location: Description URL, from ``location_discover`` or given.

    Returns:
        The control point to send mapping requests to.

    Raises:
        PortmapError: When the URL is not ``http``, cannot be fetched, or
            describes no WAN connection service.

    Example:
        >>> controlPoint_fetch("http://10.0.0.1:49152/d.xml")  # doctest: +SKIP
        ControlPoint(controlUrl='http://10.0.0.1:49152/upnp/control/WANIPConnection0', ...)
    """
    if urlparse(location).scheme != "http":
        raise PortmapError(f"the description URL must be http, not {location!r}")
    try:
        with urllib.request.urlopen(location, timeout=HTTP_TIMEOUT_SECONDS) as reply:  # noqa: S310 -- scheme checked above
            description: str = reply.read().decode(errors="replace")
    except OSError as error:
        raise PortmapError(f"could not fetch {location}: {error}") from error
    return controlPoint_parse(description, location)


def _fault_describe(body: str) -> str:
    """Pull the UPnP error out of a SOAP fault body.

    Args:
        body: The fault document as text.

    Returns:
        ``<code> <description>`` when the fault carries them, else the
        start of the body.
    """
    try:
        root: ElementTree.Element = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return body[:200]
    found: dict[str, str] = {
        _name_strip(element.tag): (element.text or "").strip() for element in root.iter()
    }
    described: str = f"{found.get('errorCode', '')} {found.get('errorDescription', '')}".strip()
    return described or body[:200]


def soap_call(
    point: ControlPoint, action: str, arguments: list[tuple[str, str]]
) -> dict[str, str]:
    """Send one SOAP action to the router and read its answer.

    Args:
        point: The router's control point.
        action: Action name, such as ``AddPortMapping``.
        arguments: Argument names and values, in the order the action
            declares them; routers reject them out of order.

    Returns:
        The answer's output arguments by name. Empty for an action that
        returns none.

    Raises:
        PortmapError: When the router answers with a fault, or cannot be
            reached, or answers with something that is not XML.

    Example:
        >>> soap_call(point, "DeletePortMapping", [...])  # doctest: +SKIP
        {}
    """
    body: str = SOAP_ENVELOPE.format(
        action=action,
        service=point.serviceType,
        arguments="".join(f"<{name}>{escape(value)}</{name}>" for name, value in arguments),
    )
    request = urllib.request.Request(  # noqa: S310 -- control URL comes from an http description
        point.controlUrl,
        data=body.encode(),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{point.serviceType}#{action}"',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as reply:  # noqa: S310 -- as above
            answer: str = reply.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        fault: str = _fault_describe(error.read().decode(errors="replace"))
        raise PortmapError(f"{action} refused by the router: {fault}") from error
    except OSError as error:
        raise PortmapError(f"{action} could not reach the router: {error}") from error
    try:
        root: ElementTree.Element = ElementTree.fromstring(answer)
    except ElementTree.ParseError as error:
        raise PortmapError(f"{action} got an answer that is not XML") from error
    for element in root.iter():
        if _name_strip(element.tag) == f"{action}Response":
            return {_name_strip(child.tag): (child.text or "").strip() for child in element}
    return {}


def mapping_add(
    point: ControlPoint,
    externalPort: int,
    internalPort: int,
    client: str,
    description: str = DEFAULT_DESCRIPTION,
    protocol: str = "TCP",
    leaseSeconds: int = 0,
) -> None:
    """Add a forward, or refresh it when it already exists.

    Args:
        point: The router's control point.
        externalPort: Public port on the router, 1 to 65535.
        internalPort: Port on ``client`` to forward to, 1 to 65535.
        client: LAN address of the host to forward to.
        description: Label stored with the mapping.
        protocol: ``TCP`` or ``UDP``.
        leaseSeconds: Lifetime asked for, in seconds; 0 asks for a
            permanent mapping. The router may grant less than asked.

    Raises:
        PortmapError: When the router refuses, for instance because the
            port is already forwarded to another host.

    Example:
        >>> mapping_add(point, 443, 8888, "10.0.0.230")  # doctest: +SKIP
    """
    soap_call(
        point,
        "AddPortMapping",
        [
            ("NewRemoteHost", ""),
            ("NewExternalPort", str(externalPort)),
            ("NewProtocol", protocol),
            ("NewInternalPort", str(internalPort)),
            ("NewInternalClient", client),
            ("NewEnabled", "1"),
            ("NewPortMappingDescription", description),
            ("NewLeaseDuration", str(leaseSeconds)),
        ],
    )


def mapping_delete(point: ControlPoint, externalPort: int, protocol: str = "TCP") -> None:
    """Remove a forward.

    Args:
        point: The router's control point.
        externalPort: Public port of the mapping to remove.
        protocol: ``TCP`` or ``UDP``.

    Raises:
        PortmapError: When the router refuses, for instance because no
            such mapping exists.

    Example:
        >>> mapping_delete(point, 443)  # doctest: +SKIP
    """
    soap_call(
        point,
        "DeletePortMapping",
        [
            ("NewRemoteHost", ""),
            ("NewExternalPort", str(externalPort)),
            ("NewProtocol", protocol),
        ],
    )


def mappings_list(point: ControlPoint) -> list[PortMapping]:
    """List the forwards the router holds that were made over UPnP.

    Forwards configured in the router's own admin page are usually not
    included; routers keep the two tables apart.

    Args:
        point: The router's control point.

    Returns:
        The mappings in the router's order. Empty when it holds none.

    Example:
        >>> mappings_list(point)  # doctest: +SKIP
        [PortMapping(externalPort=443, protocol='TCP', client='10.0.0.230', ...)]
    """
    mappings: list[PortMapping] = []
    for index in range(LISTING_LIMIT):
        try:
            entry: dict[str, str] = soap_call(
                point, "GetGenericPortMappingEntry", [("NewPortMappingIndex", str(index))]
            )
        except PortmapError:
            # The protocol has no count; a fault on the next index is how the list ends.
            break
        mappings.append(
            PortMapping(
                externalPort=int(entry.get("NewExternalPort") or 0),
                protocol=entry.get("NewProtocol", ""),
                client=entry.get("NewInternalClient", ""),
                internalPort=int(entry.get("NewInternalPort") or 0),
                leaseSeconds=int(entry.get("NewLeaseDuration") or 0),
                description=entry.get("NewPortMappingDescription", ""),
            )
        )
    return mappings


def localAddress_detect(point: ControlPoint) -> str:
    """Find this host's LAN address on the route to the router.

    Args:
        point: The router's control point; its host is the route probed.

    Returns:
        The IPv4 address this host uses to reach the router.

    Raises:
        PortmapError: When the control URL has no host or no route exists.

    Example:
        >>> localAddress_detect(point)  # doctest: +SKIP
        '10.0.0.230'
    """
    host: str | None = urlparse(point.controlUrl).hostname
    if not host:
        raise PortmapError(f"the control URL {point.controlUrl!r} has no host")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Connecting a UDP socket sends nothing; it only makes the kernel pick the route.
            sock.connect((host, SSDP_PORT))
            return str(sock.getsockname()[0])
    except OSError as error:
        raise PortmapError(f"no route to the router at {host}: {error}") from error


def _port_parse(text: str) -> int:
    """Parse a command-line port number.

    Args:
        text: The argument as typed.

    Returns:
        The port, 1 to 65535.

    Raises:
        argparse.ArgumentTypeError: When it is not a port number.
    """
    try:
        port: int = int(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number") from error
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{port} is outside 1 to 65535")
    return port


def _parser_build() -> argparse.ArgumentParser:
    """Build the ``musings-portmap`` argument parser.

    Returns:
        A parser with the ``add``, ``delete`` and ``list`` subcommands.
    """
    parser = argparse.ArgumentParser(
        prog="musings-portmap",
        description="Forward a public port on the router to this host, over UPnP.",
    )
    parser.add_argument(
        "--location",
        help="the router's UPnP description URL; found by SSDP search when not given",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="add a forward, or refresh it")
    add.add_argument("--external", type=_port_parse, required=True, help="public port")
    add.add_argument("--internal", type=_port_parse, required=True, help="port on this host")
    add.add_argument("--client", help="LAN address to forward to; this host when not given")
    add.add_argument("--description", default=DEFAULT_DESCRIPTION, help="label for the mapping")
    add.add_argument("--protocol", choices=("TCP", "UDP"), default="TCP")
    delete = commands.add_parser("delete", help="remove a forward")
    delete.add_argument("--external", type=_port_parse, required=True, help="public port")
    delete.add_argument("--protocol", choices=("TCP", "UDP"), default="TCP")
    commands.add_parser("list", help="list the forwards made over UPnP")
    return parser


def portmap_run(argv: list[str] | None = None) -> int:
    """Run the ``musings-portmap`` console script.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        0 on success, 1 when the router could not be found or refused.

    Example:
        >>> portmap_run(["add", "--external", "443", "--internal", "8888"])  # doctest: +SKIP
        443/TCP -> 10.0.0.230:8888  lease 86400 s  musings
        0
    """
    arguments = _parser_build().parse_args(argv)
    try:
        point: ControlPoint = controlPoint_fetch(arguments.location or location_discover())
        if arguments.command == "add":
            client: str = arguments.client or localAddress_detect(point)
            mapping_add(
                point,
                externalPort=arguments.external,
                internalPort=arguments.internal,
                client=client,
                description=arguments.description,
                protocol=arguments.protocol,
            )
        elif arguments.command == "delete":
            mapping_delete(point, arguments.external, arguments.protocol)
        mappings: list[PortMapping] = mappings_list(point)
    except PortmapError as error:
        print(f"musings-portmap: {error}", file=sys.stderr)
        return 1
    for mapping in mappings:
        print(mapping.line_render())
    if not mappings:
        print("no UPnP port mappings")
    return 0


if __name__ == "__main__":
    raise SystemExit(portmap_run())
