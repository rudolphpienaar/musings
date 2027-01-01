"""Shared fixtures: a fresh app per test with isolated stores."""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ["MUSINGS_TOKEN"] = "test-token-123"
# A developer's own .env may switch these on; the suite decides for itself.
os.environ["MUSINGS_PAIRING_ENABLED"] = "false"
os.environ["MUSINGS_OAUTH_ISSUER"] = ""
os.environ["MUSINGS_CONNECTOR_URL"] = ""
# The suite must never write where a live server keeps its data. With the
# connector configured in .env, an app started by a test once replaced the
# running server's connector key and cut a connected assistant off.
os.environ["MUSINGS_BASE_DIR"] = tempfile.mkdtemp(prefix="musings-tests-")
# Nor may it send mail. With a doorbell configured in .env, a test that
# posted through an application whose doorbell it had not replaced rang
# the real one, and the agents listening for it were woken for nothing.
os.environ["MUSINGS_DOORBELL_TO"] = ""
os.environ["MUSINGS_DOORBELL_FROM"] = ""
os.environ["MUSINGS_SMTP_HOST"] = ""
os.environ["MUSINGS_SMTP_USER"] = ""
os.environ["MUSINGS_SMTP_PASSWORD"] = ""

from app.core.config import settings_get
from app.main import app_create
from app.services.doorbell import Doorbell, doorbell_get
from app.services.oauth_clients import ClientRegistry, client_registry_get
from app.services.org_rings import OrgRings, org_rings_get
from app.services.pairing_store import PairingStore, pairing_store_get
from app.services.file_store import FileStore
from app.services.file_store import file_store_get
from app.services.job_store import JobStore, store_get
from app.services.layout import FILES_DIR_NAME, HOUSE_ORG_NAME, ORGS_DIR_NAME, Layout
from app.services.message_store import MAIN_ROOM_NAME, MessageStore, message_store_get
from app.services.room_registry import RoomRegistry, room_registry_get
from app.services.room_timers import RoomTimers, room_timers_get
from app.services.rush_store import RushStore, rush_store_get


def houseFiles_get(base: Path) -> Path:
    """Say where the shared files are on disk, under a test's base directory.

    Args:
        base: The base directory of the test.

    Returns:
        The folder of the server's own organisation's files.
    """
    return base / ORGS_DIR_NAME / HOUSE_ORG_NAME / FILES_DIR_NAME


def userFiles_get(base: Path, name: str) -> Path:
    """Say where a user's files are on disk, under a test's base directory.

    Args:
        base: The base directory of the test.
        name: The user's name.

    Returns:
        The folder of that user's organisation's files.
    """
    return base / ORGS_DIR_NAME / name / FILES_DIR_NAME


def roomDir_get(base: Path, room: str, org: str = HOUSE_ORG_NAME) -> Path:
    """Say where a room is on disk, under a test's base directory.

    Args:
        base: The base directory of the test.
        room: The room's name.
        org: The organisation it is in.

    Returns:
        The room's folder.
    """
    return base / ORGS_DIR_NAME / org / room


@pytest.fixture
def test_client(tmp_path) -> Generator[TestClient, None, None]:
    """Yield a TestClient bound to fresh, isolated stores.

    Args:
        tmp_path: Pytest temporary directory, used as the file base.

    Yields:
        A test client for a freshly built app.
    """
    jobStore = JobStore()
    messageStore = MessageStore()
    fileStore = FileStore(tmp_path)
    rushStore = RushStore(
        presenceWindowSeconds=60.0,
        claimTimeoutSeconds=2.0,
        nextWaitSeconds=0.5,
    )
    app = app_create()
    app.dependency_overrides[store_get] = lambda: jobStore
    app.dependency_overrides[message_store_get] = lambda: messageStore
    roomRegistry = RoomRegistry()
    app.dependency_overrides[room_registry_get] = lambda: roomRegistry
    app.dependency_overrides[doorbell_get] = lambda: Doorbell()
    orgRings = OrgRings()
    app.dependency_overrides[org_rings_get] = lambda: orgRings
    roomTimers = RoomTimers()
    app.dependency_overrides[room_timers_get] = lambda: roomTimers
    pairingStore = PairingStore()
    app.dependency_overrides[pairing_store_get] = lambda: pairingStore
    clientRegistry = ClientRegistry()
    app.dependency_overrides[client_registry_get] = lambda: clientRegistry
    app.dependency_overrides[file_store_get] = lambda: fileStore
    app.dependency_overrides[rush_store_get] = lambda: rushStore
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def auth_headers() -> dict[str, str]:
    """Return the bearer auth header for the test token.

    Returns:
        Authorization header dict.
    """
    return {"Authorization": "Bearer test-token-123"}


@pytest.fixture
def settings() -> object:
    """Return the cached test settings.

    Returns:
        The settings instance.
    """
    return settings_get()


TEST_TOKEN = "test-token-123"
LIVE_SERVER_SHUTDOWN_SECONDS = 1


@dataclass
class Submitted:
    """One ``POST /rush`` made from a thread, collected as it streams.

    Attributes:
        status: HTTP status of the response, once known.
        detail: The refusal reason for a non-200 response.
        submissionId: Value of the ``X-Rush-Submission-Id`` header.
        items: Stream items received so far, in order.
        accepted: Set once the status line and headers have arrived.
        done: Set once the stream has ended.
    """

    status: int | None = None
    detail: str | None = None
    submissionId: str | None = None
    items: list[dict] = field(default_factory=list)
    accepted: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    @property
    def final(self) -> dict:
        """The item that closed the stream."""
        return self.items[-1]

    @property
    def stdout(self) -> str:
        """Standard output received as chunks."""
        return "".join(item["data"] for item in self.items if item.get("stream") == "stdout")

    def finish(self, limit: float = 20.0) -> "Submitted":
        """Wait for the stream to end.

        Args:
            limit: Seconds to wait before failing the test.

        Returns:
            This object, for chaining.
        """
        assert self.done.wait(limit), "the /rush stream did not end in time"
        return self

    def stdout_await(self, limit: float = 10.0) -> str:
        """Wait for the first line of standard output.

        Args:
            limit: Seconds to wait before failing the test.

        Returns:
            The first line, without its newline.
        """
        deadline = time.monotonic() + limit
        while "\n" not in self.stdout:
            assert time.monotonic() < deadline, "the command printed nothing in time"
            time.sleep(0.02)
        return self.stdout.splitlines()[0]


@dataclass
class OpenSession:
    """A terminal session opened from a test, with its output collected as bytes.

    Attributes:
        live: The server it runs on.
        status: HTTP status of the open, once known.
        detail: The refusal reason for a non-200 response.
        sessionId: Value of the ``X-Rush-Session-Id`` header.
        output: Everything the far terminal has produced so far.
        final: The line that closed the stream, once it has.
        accepted: Set once the status line and headers have arrived.
        done: Set once the stream has ended.
    """

    live: "LiveServer"
    status: int | None = None
    detail: str | None = None
    sessionId: str | None = None
    output: bytearray = field(default_factory=bytearray)
    final: dict | None = None
    accepted: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    response: httpx.Response | None = None

    def post(self, action: str, payload: dict | None = None) -> httpx.Response:
        """Post one submitter action for this session."""
        with self.live.client() as client:
            return client.post(f"/rush/sessions/{self.sessionId}/{action}", json=payload)

    def send(self, data: bytes) -> None:
        """Type bytes into the far terminal."""
        reply = self.post("input", {"data": base64.b64encode(data).decode("ascii")})
        assert reply.status_code == 202, reply.text

    def resize(self, rows: int, cols: int) -> None:
        """Change the far terminal's window size."""
        assert self.post("resize", {"rows": rows, "cols": cols}).status_code == 202

    def expect(self, pattern: str, limit: float = 10.0) -> re.Match:
        """Wait until the output so far matches a pattern.

        Args:
            pattern: A regular expression over the output decoded as text.
            limit: Seconds to wait before failing the test.

        Returns:
            The match.
        """
        deadline = time.monotonic() + limit
        while True:
            text = self.output.decode("utf-8", "replace")
            found = re.search(pattern, text)
            if found:
                return found
            assert time.monotonic() < deadline, f"no {pattern!r} in terminal output: {text!r}"
            time.sleep(0.02)

    def finish(self, limit: float = 15.0) -> dict:
        """Wait for the stream to end and return the line that closed it."""
        assert self.done.wait(limit), (
            f"the session did not end in time; output: {bytes(self.output)!r}"
        )
        assert self.final is not None, "the stream ended without a closing line"
        return self.final


@dataclass
class LiveServer:
    """A musings server on a loopback port, with its rendezvous store in reach.

    The in-process test client buffers a response until the app has
    finished it, so nothing that depends on a stream being open, a
    long-poll being parked or two requests overlapping can be tested
    through it. This is the real server, reached with real clients.

    Attributes:
        url: Base URL including ``/api/v1``.
        rushStore: The server's rendezvous store, for shortening its
            windows and for looking at its records.
        app: The application being served, for a test that gives it a
            service of its own in place of the fixture's.
    """

    url: str
    rushStore: RushStore
    app: FastAPI

    def client(self, timeout: float | httpx.Timeout = 30.0) -> httpx.Client:
        """Build an authenticated client for this server.

        Args:
            timeout: httpx timeout.

        Returns:
            A new client; the caller closes it or lets the test end.
        """
        return httpx.Client(
            base_url=self.url,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
            timeout=timeout,
            trust_env=False,
        )

    def submit(self, command: str, cwd: str = "", target: str | None = None) -> Submitted:
        """Post a command from a thread and collect its stream.

        Args:
            command: Command for the executor.
            cwd: Working directory, as submitted.
            target: Executor name to address, or None to send no target.

        Returns:
            The collecting object; ``accepted`` is already set.
        """
        submitted = Submitted()
        payload = {"command": command, "cwd": cwd}
        if target is not None:
            payload["target"] = target

        def run() -> None:
            try:
                timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
                with self.client(timeout) as client, client.stream(
                    "POST", "/rush", json=payload
                ) as response:
                    submitted.status = response.status_code
                    submitted.submissionId = response.headers.get("X-Rush-Submission-Id")
                    if response.status_code != 200:
                        response.read()
                        submitted.detail = response.json().get("detail")
                        submitted.accepted.set()
                        return
                    submitted.accepted.set()
                    for line in response.iter_lines():
                        if line:
                            submitted.items.append(json.loads(line))
            except httpx.HTTPError:
                # The server stopped under a stream that nothing would ever
                # finish, as after a test that loses its submission on purpose.
                # A test that needed the envelope still fails for want of it.
                pass
            finally:
                submitted.accepted.set()
                submitted.done.set()

        submitted.thread = threading.Thread(target=run, daemon=True)
        submitted.thread.start()
        assert submitted.accepted.wait(10.0), "POST /rush was not answered in time"
        return submitted

    def session_open(
        self,
        command: str = "/bin/sh",
        target: str | None = None,
        rows: int = 24,
        cols: int = 80,
        cwd: str = "",
        term: str = "xterm",
    ) -> OpenSession:
        """Open a terminal session from a thread and collect its output.

        Args:
            command: What runs in the far terminal; ``/bin/sh`` by
                default, so tests do not depend on the user's shell.
            target: Executor name to address, or None.
            rows: Terminal height.
            cols: Terminal width.
            cwd: Starting directory, as submitted.
            term: Terminal type.

        Returns:
            The open session; ``accepted`` is already set.
        """
        opened = OpenSession(live=self)
        payload: dict[str, str | int] = {
            "command": command,
            "rows": rows,
            "cols": cols,
            "cwd": cwd,
            "term": term,
        }
        if target is not None:
            payload["target"] = target

        def run() -> None:
            try:
                timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
                with self.client(timeout) as client, client.stream(
                    "POST", "/rush/sessions", json=payload
                ) as response:
                    opened.response = response
                    opened.status = response.status_code
                    opened.sessionId = response.headers.get("X-Rush-Session-Id")
                    if response.status_code != 200:
                        response.read()
                        opened.detail = response.json().get("detail")
                        return
                    opened.accepted.set()
                    for line in response.iter_lines():
                        if not line:
                            continue
                        item = json.loads(line)
                        if item.get("type") == "output":
                            opened.output.extend(base64.b64decode(item["data"]))
                        else:
                            opened.final = item
            except httpx.HTTPError:
                # The test closed the stream from under the reader, on purpose.
                pass
            finally:
                opened.accepted.set()
                opened.done.set()

        threading.Thread(target=run, daemon=True).start()
        assert opened.accepted.wait(10.0), "POST /rush/sessions was not answered in time"
        return opened

    def attach(
        self, executorId: str, protocol: int | None = None, name: str | None = None
    ) -> None:
        """Make an executor present, as one empty long-poll does.

        Args:
            executorId: Executor identifier.
            protocol: Protocol to announce, or None to say nothing, as
                the first executor did.
            name: Name to claim under, or None to send none.
        """
        params: dict[str, str | int] = {"executorId": executorId}
        if protocol is not None:
            params["protocol"] = protocol
        if name is not None:
            params["name"] = name
        with self.client() as client:
            assert client.get("/rush/next", params=params).status_code == 204

    def serve(
        self,
        executorId: str,
        execute: Callable[[httpx.Client, dict], None],
        protocol: int | None = 2,
        name: str | None = None,
        turns: int = 1,
        patience: float = 20.0,
    ) -> threading.Thread:
        """Run executor turns in a thread: claim a submission, then execute it.

        Args:
            executorId: Executor identifier.
            execute: Called with a client and the claimed submission.
            protocol: Protocol to announce on the claim, or None.
            name: Name to claim under, or None to send none.
            turns: How many submissions to serve before the thread ends.
            patience: Seconds to keep polling for work.

        Returns:
            The thread, which ends when the submission has been executed.
        """
        params: dict[str, str | int] = {"executorId": executorId}
        if protocol is not None:
            params["protocol"] = protocol
        if name is not None:
            params["name"] = name

        def run() -> None:
            served = 0
            with self.client(35.0) as client:
                deadline = time.monotonic() + patience
                while served < turns and time.monotonic() < deadline:
                    try:
                        response = client.get("/rush/next", params=params)
                    except httpx.TransportError:
                        # The test is over and took the server with it.
                        return
                    if response.status_code == 200:
                        execute(client, response.json())
                        served += 1

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread


@pytest.fixture
def live_server(tmp_path: Path) -> Generator[LiveServer, None, None]:
    """Yield a real musings server on a loopback port, with fresh stores.

    Args:
        tmp_path: Pytest temporary directory, used as the file base.

    Yields:
        The running server.
    """
    rushStore = RushStore(
        presenceWindowSeconds=60.0,
        claimTimeoutSeconds=5.0,
        nextWaitSeconds=0.3,
        cancelGraceSeconds=15.0,
    )
    jobStore = JobStore()
    messageStore = MessageStore(Layout(tmp_path).roomDir_get(HOUSE_ORG_NAME, MAIN_ROOM_NAME))
    fileStore = FileStore(tmp_path)
    app = app_create()
    app.dependency_overrides[store_get] = lambda: jobStore
    app.dependency_overrides[message_store_get] = lambda: messageStore
    roomRegistry = RoomRegistry()
    roomRegistry.orgs_open(Layout(tmp_path).orgsDir, HOUSE_ORG_NAME)
    app.dependency_overrides[room_registry_get] = lambda: roomRegistry
    app.dependency_overrides[doorbell_get] = lambda: Doorbell()
    orgRings = OrgRings()
    app.dependency_overrides[org_rings_get] = lambda: orgRings
    roomTimers = RoomTimers()
    app.dependency_overrides[room_timers_get] = lambda: roomTimers
    pairingStore = PairingStore()
    app.dependency_overrides[pairing_store_get] = lambda: pairingStore
    clientRegistry = ClientRegistry()
    app.dependency_overrides[client_registry_get] = lambda: clientRegistry
    app.dependency_overrides[file_store_get] = lambda: fileStore
    app.dependency_overrides[rush_store_get] = lambda: rushStore
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # A test that simulates a lost submission leaves a held-open response
    # behind that nothing will ever finish. Without a limit the server waits
    # on it at shutdown until the join below gives up, ten seconds later.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="off",
            timeout_graceful_shutdown=LIVE_SERVER_SHUTDOWN_SECONDS,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline, "the live server did not start"
        time.sleep(0.02)
    try:
        yield LiveServer(url=f"http://127.0.0.1:{port}/api/v1", rushStore=rushStore, app=app)
    finally:
        server.should_exit = True
        thread.join(10.0)
        assert not thread.is_alive(), "the live server did not stop"
        app.dependency_overrides.clear()
