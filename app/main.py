"""Musings application entry point.

Run with uvicorn, for example::

    MUSINGS_TOKEN=<token> uvicorn app.main:app --host 127.0.0.1 --port 8000

Or with the installed console script, which listens on the port of
``MUSINGS_URL`` (default 8000) and, by default, on loopback only::

    MUSINGS_TOKEN=<token> musings-server

The token is required: the settings object raises at import time when
``MUSINGS_TOKEN`` is unset, so the service cannot start unprotected.

``--public`` listens on every interface instead of loopback, which is
what a router port forward or a LAN client needs to reach the server.
It is a flag rather than a setting on purpose: exposing the service is
a decision to make visibly, at startup, not one to inherit from a file.
``--host`` and ``--port`` remain as explicit overrides for odd cases.

``--with-poller`` additionally runs a job poller inside this process,
for single-machine use where the rendezvous and the execution host are
the same box. It changes the security posture: the server host becomes
the execution target, and whoever holds the token can run commands
here. Without the flag the server only ever relays; execution requires
someone to deliberately start ``musings-poller`` elsewhere.

Transport follows the scheme of ``MUSINGS_URL``: ``https`` makes the
server terminate TLS with ``MUSINGS_TLS_CERT`` and ``MUSINGS_TLS_KEY``,
and ``MUSINGS_TLS_CLIENT_CA`` additionally demands a client certificate
on every connection. Listening beyond loopback over plain ``http`` is
refused unless ``--insecure`` is also given, so a bearer token crossing
a network in the clear is, like execution, something typed on purpose.

``--log-level`` sets how much the console says: ``quiet``, ``info`` (the
default) or ``debug``. The startup banner prints at every level.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import uvicorn
import uvicorn.config
from fastapi import FastAPI

from app import __version__
from app.api.v1.router import api_router
from app.api.v1.routes.authorize import wellKnown_register
from app.api.v1.routes.connector import connectorKey_write, mcp_register
from app.api.v1.routes.system import health_get
from app.core.config import (
    API_PREFIX,
    DoorbellConfigError,
    LOOPBACK_HOSTS,
    TlsConfigError,
    settings_get,
)
from app.services.doorbell import doorbell_get
from app.models.message import Message
from app.services.org_rings import LineRinger, OrgRings, lineRinger_get, org_rings_get
from app.services.pairing_store import pairing_store_get
from app.services.layout import (
    HOUSE_ORG_NAME,
    LAYOUT_FILE_NAME,
    Layout,
    LayoutReport,
    layout_migrate,
)
from app.services.message_store import MAIN_ROOM_NAME, MessageStore, message_store_get
from app.services.room_registry import address_parse, room_registry_get
from app.services.room_timers import room_timers_get
from app.services.rush_store import rush_store_get
from client.transport import client_build
from app.webpage import web_register


@dataclass(frozen=True)
class LogPlan:
    """What one ``--log-level`` choice means for each logger involved.

    Attributes:
        rootLevel: Level of the root logger, which musings' own loggers and
            the in-process poller inherit.
        httpxLevel: Level of the ``httpx`` logger. Its INFO line per request
            repeats, for the in-process poller, what uvicorn already logs.
        uvicornLevel: Level name handed to uvicorn as ``log_level``; it
            governs uvicorn's start, stop and error lines.
        accessLog: Whether uvicorn logs one line per request.

    Example:
        >>> LOG_PLANS["quiet"].accessLog
        False
    """

    rootLevel: int
    httpxLevel: int
    uvicornLevel: str
    accessLog: bool


LOG_LEVEL_DEFAULT: str = "info"
LOG_PLANS: dict[str, LogPlan] = {
    "quiet": LogPlan(
        rootLevel=logging.WARNING, httpxLevel=logging.WARNING, uvicornLevel="info", accessLog=False
    ),
    "info": LogPlan(
        rootLevel=logging.INFO, httpxLevel=logging.WARNING, uvicornLevel="info", accessLog=True
    ),
    "debug": LogPlan(
        rootLevel=logging.DEBUG, httpxLevel=logging.DEBUG, uvicornLevel="debug", accessLog=True
    ),
}


def logging_apply(level: str) -> LogPlan:
    """Set the root and ``httpx`` loggers for a ``--log-level`` choice.

    uvicorn configures its own loggers when it starts, so its part of the
    plan is returned for the caller to pass to ``uvicorn.run``.

    Args:
        level: One of the keys of ``LOG_PLANS``: ``quiet``, ``info`` or ``debug``.

    Returns:
        The plan applied, carrying the two values uvicorn needs.

    Raises:
        ValueError: If ``level`` is not a key of ``LOG_PLANS``.

    Example:
        >>> logging_apply("info").uvicornLevel
        'info'
    """
    if level not in LOG_PLANS:
        raise ValueError(f"unknown log level {level!r}; expected one of {sorted(LOG_PLANS)}")
    plan: LogPlan = LOG_PLANS[level]
    logging.getLogger().setLevel(plan.rootLevel)
    logging.getLogger("httpx").setLevel(plan.httpxLevel)
    return plan


LOG_TIME_FORMAT: str = "%Y-%m-%d %H:%M:%S"
LOG_ROOT_FORMAT: str = "%(levelname)s:     %(asctime)s %(name)s: %(message)s"


def uvicornLogConfig_build() -> dict[str, object]:
    """Build uvicorn's logging configuration with a time on every line.

    uvicorn's own configuration prints ``INFO:     message`` with no time,
    which makes a console that has run for a day unreadable as a record.
    This is that configuration with the time placed after the level, the
    same position musings' own lines carry it in.

    Returns:
        A copy of ``uvicorn.config.LOGGING_CONFIG`` in which the default
        and access formatters put ``LOG_TIME_FORMAT`` after the level
        prefix. uvicorn's own dictionary is left untouched.

    Example:
        >>> config = uvicornLogConfig_build()
        >>> config["formatters"]["access"]["datefmt"]
        '%Y-%m-%d %H:%M:%S'
    """
    config: dict[str, object] = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for formatter in config["formatters"].values():
        formatter["fmt"] = formatter["fmt"].replace(
            "%(levelprefix)s ", "%(levelprefix)s %(asctime)s ", 1
        )
        formatter["datefmt"] = LOG_TIME_FORMAT
    return config


logging.basicConfig(level=logging.INFO, format=LOG_ROOT_FORMAT, datefmt=LOG_TIME_FORMAT)
logging_apply(LOG_LEVEL_DEFAULT)


PRESENCE_SWEEP_SECONDS = 15.0


async def presence_sweep_loop() -> None:
    """Log rush executors that fall silent, even when nobody submits.

    The store notices a lost executor only when asked, so this task
    asks every ``PRESENCE_SWEEP_SECONDS`` for the lifetime of the app.
    The server log then carries the executor timeline on its own,
    which is the evidence needed when an executor keeps dying on a
    machine whose logs you cannot see.
    """
    while True:
        await asyncio.sleep(PRESENCE_SWEEP_SECONDS)
        rush_store_get().presence_sweep()


TIMERS_LOOK_SECONDS = 1.0


def _room_find(name: str) -> MessageStore | None:
    """Return a room's store by the one word its timer is kept under.

    Args:
        name: The room's name, or ``ORG/NAME``.

    Returns:
        Its store, or None if there is no such room.
    """
    if name == MAIN_ROOM_NAME:
        return message_store_get()
    asked = address_parse(name)
    return room_registry_get().room_get(asked.name, asked.org)


async def room_timers_loop() -> None:
    """Run the rooms' timers for the lifetime of the app.

    Every ``TIMERS_LOOK_SECONDS`` each timer is looked at, and one whose
    room has been quiet for its time says its line there. A fault in one
    look is logged and the next look happens anyway, since a timer that
    dies silently is worse than one that misses a second.
    """
    while True:
        await asyncio.sleep(TIMERS_LOOK_SECONDS)
        try:
            said: list[Message] = await room_timers_get().timers_run(_room_find, doorbell_get())
            # A timer's line that names an agent calls it as any line does,
            # which is how a room wakes an agent that is not listening.
            ring: LineRinger = lineRinger_get(org_rings_get(), pairing_store_get())
            for nudge in said:
                ring(nudge)
        except Exception:  # noqa: BLE001 -- the loop must outlive any one look's fault
            logging.getLogger(__name__).exception("A look at the room timers failed.")


@asynccontextmanager
async def app_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run the presence sweeper for as long as the app serves.

    The connector key is written here too, before the first request, so
    that the connector process finds this run's key when it needs it. And
    the room is loaded from its log, so that a restart finds the
    conversation where it was left.

    Before any of that the base directory is put into the layout by
    organisation, which moves a flat one into it the first time and is
    nothing after.

    Args:
        app: The application being served.

    Yields:
        Nothing; the sweeper runs until the app shuts down.

    Raises:
        LayoutError: When the base directory is in a state the migration
            will not touch. The server does not start.
    """
    report: LayoutReport = layout_migrate(settings_get().musingsBaseDir)
    if report.outcome == "migrated":
        logging.getLogger(__name__).warning(
            "Moved the base directory into the layout by organisation: %d renames, "
            "recorded in %s.",
            len(report.moves),
            LAYOUT_FILE_NAME,
        )
    layout = Layout(settings_get().musingsBaseDir)
    connectorKey_write(settings_get().musingsBaseDir)
    message_store_get().log_open(layout.roomDir_get(HOUSE_ORG_NAME, MAIN_ROOM_NAME))
    room_registry_get().orgs_open(layout.orgsDir, HOUSE_ORG_NAME)
    rings: OrgRings = org_rings_get()
    rings.smtp = settings_get().ringSmtp_config()
    rings.intervalSeconds = settings_get().ringIntervalSeconds
    rings.dailyMax = settings_get().ringDailyMax
    rings.rings_open(layout.orgsDir)
    sweeper = asyncio.create_task(presence_sweep_loop())
    timers = asyncio.create_task(room_timers_loop())
    try:
        yield
    finally:
        sweeper.cancel()
        timers.cancel()


REVISION_TIMEOUT_SECONDS: float = 2.0


def revision_read(checkout: Path | None = None) -> str | None:
    """Read the short git revision of the checkout the server runs from.

    The banner shows it so that a server run from a working tree, as an
    editable install is, says exactly which commit it is serving.

    Args:
        checkout: Directory to ask git about; None means the directory
            holding this package's source.

    Returns:
        The abbreviated commit hash of ``HEAD``, or None when the source is
        not inside a git checkout, git is not installed, or git does not
        answer within ``REVISION_TIMEOUT_SECONDS``.

    Example:
        >>> revision_read(Path("/"))  # doctest: +SKIP
    """
    directory: Path = checkout if checkout is not None else Path(__file__).resolve().parent
    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=REVISION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    revision: str = completed.stdout.strip()
    if completed.returncode != 0 or not revision:
        return None
    return revision


def app_create() -> FastAPI:
    """Create and configure the FastAPI application.

    Returns:
        The configured application.
    """
    app = FastAPI(title="musings", version=__version__, lifespan=app_lifespan)
    # Read once, here: the checkout can move to another commit while the
    # process keeps serving the code it loaded at start.
    app.state.revision = revision_read()
    app.include_router(api_router, prefix=API_PREFIX)
    app.get("/")(health_get)
    wellKnown_register(app)
    mcp_register(app)
    web_register(app)
    return app


app = app_create()


def host_isLoopback(host: str) -> bool:
    """Report whether a host name resolves only to loopback addresses.

    Args:
        host: Host name or address as written in a URL.

    Returns:
        True for the literal loopback names and for any name whose
        every resolved address is loopback (an ``/etc/hosts`` entry
        pointing a public name at this machine, for instance); False
        otherwise, and False when the name does not resolve at all.
    """
    if host in LOOPBACK_HOSTS:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(
        address.startswith("127.") or address == "::1" for address in addresses
    )


def pollerUrl_derive(musingsUrl: str | None, port: int, scheme: str) -> str:
    """Pick the address the embedded poller dials.

    The poller shares the server's process, so it should always reach
    the server over loopback and never through the network in front
    of it, which fails on routers without NAT loopback. Under a public
    certificate, though, the hostname matters: a certificate issued
    for ``musings.example.org`` does not verify against ``127.0.0.1``.
    So when ``MUSINGS_URL`` names a host that resolves to loopback on
    this machine (typically via an ``/etc/hosts`` entry), the poller
    keeps that hostname; otherwise it dials ``127.0.0.1``.

    Args:
        musingsUrl: The configured ``MUSINGS_URL``, or None.
        port: Port the server listens on.
        scheme: ``"http"`` or ``"https"``.

    Returns:
        The base URL for the embedded poller, ending in ``/api/v1``.
    """
    host = "127.0.0.1"
    if musingsUrl is not None:
        urlHost = urlparse(musingsUrl).hostname
        if urlHost and host_isLoopback(urlHost):
            host = urlHost
    return f"{scheme}://{host}:{port}/api/v1"


def poller_thread_start(port: int, scheme: str) -> threading.Thread:
    """Start an in-process job poller against this server.

    The poller runs in a daemon thread, so it dies with the server
    process, and it dials the server over HTTP exactly as an external
    ``musings-poller`` would: same claim endpoint, same presence
    stamp, same atomic claiming. It dials loopback on the bound port
    (see ``pollerUrl_derive`` for how the hostname is chosen), never a
    public address: it shares the server's process, so loopback is
    always reachable, whereas the network in front of the server fails
    on routers without NAT loopback. It waits for the server
    to answer its health route before entering the poll loop, so
    startup order does not matter.

    Under TLS the poller is a client like any other: it verifies the
    server against ``MUSINGS_CA_CERT`` and, when the server demands a
    client certificate, presents ``MUSINGS_CLIENT_CERT``. Those are
    taken from the settings so a ``.env``-configured server needs no
    exports, and the server certificate must therefore name
    ``127.0.0.1`` among its subject alternative names.

    Args:
        port: Port the server listens on.
        scheme: ``"http"`` or ``"https"``, matching how the server listens.

    Returns:
        The started daemon thread.
    """
    settings = settings_get()
    # The poller reads its target, token, and trust files from the
    # environment; the URL is forced to loopback for the reason above.
    os.environ.setdefault("MUSINGS_TOKEN", settings.musingsToken)
    for name, path in (
        ("MUSINGS_CA_CERT", settings.caCertFile),
        ("MUSINGS_CLIENT_CERT", settings.clientCertFile),
        ("MUSINGS_CLIENT_KEY", settings.clientKeyFile),
    ):
        if path is not None:
            os.environ.setdefault(name, str(path))
    os.environ["MUSINGS_URL"] = pollerUrl_derive(settings.musingsUrl, port, scheme)

    def poller_delayed_run() -> None:
        """Wait for the server to come up, then run the poll loop."""
        # Imported here so the server does not pull hostlib unless the
        # flag is used.
        from client.poller import poller_run

        deadline = time.monotonic() + 15.0
        with client_build(timeout=2.0) as client:
            while time.monotonic() < deadline:
                try:
                    client.get("/health")
                    break
                except httpx.HTTPError:
                    time.sleep(0.25)
        poller_run([])

    thread = threading.Thread(
        target=poller_delayed_run, name="musings-poller", daemon=True
    )
    thread.start()
    return thread


SPLASH_ART: str = r"""
                         _
   ____ ___  __  _______(_)___  ____ ______
  / __ `__ \/ / / / ___/ / __ \/ __ `/ ___/
 / / / / / / /_/ (__  ) / / / / /_/ (__  )
/_/ /_/ /_/\__,_/____/_/_/ /_/\__, /____/
                             /____/
"""


def splash_render(version: str, address: str, withPoller: bool, revision: str | None = None) -> str:
    """Build the banner the server prints once, before it starts serving.

    The name is the ``slant`` figlet font, kept here as a literal so the
    banner needs no figlet library at run time.

    Args:
        version: Version of the running service, as in ``app.__version__``.
        address: Where the server is about to listen, as ``scheme://host:port``.
        withPoller: True when a job poller runs inside this process, which
            makes this host an execution target and is worth saying up front.
        revision: Short git revision of the running source, shown in
            parentheses after the version; None leaves it out.

    Returns:
        The banner: the name in figlet lettering, then one line with the
        version, the revision if known, and the listening address, with no
        trailing newline.

    Example:
        >>> banner = splash_render("0.3.0", "http://127.0.0.1:8000", False, "3dedc75")
        >>> banner.splitlines()[-1]
        '  version 0.3.0 (3dedc75)   listening on http://127.0.0.1:8000'
    """
    release: str = version if revision is None else f"{version} ({revision})"
    detail = f"  version {release}   listening on {address}"
    if withPoller:
        detail += "   poller: in process"
    return f"{SPLASH_ART.strip(chr(10))}\n\n{detail}"


def server_run(argv: list[str] | None = None) -> None:
    """Run the musings server with uvicorn.

    Args:
        argv: Argument list; None means sys.argv.
    """
    parser = argparse.ArgumentParser(description="Run the musings server.")
    parser.add_argument(
        "--public",
        action="store_true",
        help="Listen on every interface (0.0.0.0) instead of loopback only, "
        "so a port forward or LAN client can reach the server.",
    )
    parser.add_argument(
        "--host", default=None, help="Explicit interface to bind; overrides --public."
    )
    parser.add_argument(
        "--port", type=int, default=None, help="Explicit port; overrides MUSINGS_URL."
    )
    parser.add_argument(
        "--with-poller",
        action="store_true",
        help="Also run a job poller in this process: commands submitted "
        "to this server will execute on this host, as this user.",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Allow listening beyond loopback over plain http, sending the "
        "bearer token in the clear. Refused otherwise.",
    )
    parser.add_argument(
        "--log-level",
        choices=sorted(LOG_PLANS),
        default=LOG_LEVEL_DEFAULT,
        help="How much the console says: quiet drops the per-request lines "
        "and everything below a warning; info (the default) logs each "
        "request; debug adds uvicorn, httpx and musings debug output.",
    )
    args = parser.parse_args(argv)
    settings = settings_get()
    host = args.host or ("0.0.0.0" if args.public else "127.0.0.1")
    port = args.port or settings.port_derive()
    try:
        tlsConfig = settings.tlsServer_config()
        settings.doorbellSmtp_config()
    except (TlsConfigError, DoorbellConfigError) as error:
        print(f"musings-server: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    if tlsConfig is None and host not in LOOPBACK_HOSTS and not args.insecure:
        print(
            "musings-server: refusing to listen on "
            f"{host} over plain http; the bearer token would cross the network "
            "in the clear. Make MUSINGS_URL https (see scripts/pki_make.sh), or "
            "pass --insecure to accept that on purpose.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    scheme = "https" if tlsConfig is not None else "http"
    if args.with_poller:
        poller_thread_start(port, scheme)
    tlsKwargs = tlsConfig.uvicornKwargs_get() if tlsConfig is not None else {}
    banner = splash_render(
        __version__, f"{scheme}://{host}:{port}", args.with_poller, revision_read()
    )
    print(f"\n{banner}\n", file=sys.stderr, flush=True)
    logPlan = logging_apply(args.log_level)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=logPlan.uvicornLevel,
        access_log=logPlan.accessLog,
        log_config=uvicornLogConfig_build(),
        **tlsKwargs,
    )
