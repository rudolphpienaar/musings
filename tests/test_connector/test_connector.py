"""Gate 1: a generic MCP client against a real server and a real connector.

Everything here runs over real sockets. The main server listens on one
loopback port and forwards ``/mcp``; the connector listens on another;
the client is the MCP SDK's own, with nothing of this project in it.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import anyio
import httpx
import pytest

pytest.importorskip("mcp")

import httpx2  # noqa: E402 - only present with the mcp extra, checked above
import uvicorn  # noqa: E402
from mcp import Client  # noqa: E402

from app.api.v1.routes import connector as routes  # noqa: E402
from app.core.config import CONNECTOR_KEY_HEADER, MusingsSettings, settings_get  # noqa: E402
from app.services import pairing_store as ps  # noqa: E402
from connector import main as connector_main  # noqa: E402
from connector.main import ConnectorSettings, application_build, settings_load  # noqa: E402
from tests.conftest import (  # noqa: E402
    TEST_TOKEN,
    LiveServer,
    houseFiles_get,
    userFiles_get,
)
from tests.test_routes.test_signin import (  # noqa: E402
    approve,
    authorize,
    code_read,
    exchange,
    landing,
    register,
    waiting,
)

ResultT = TypeVar("ResultT")
ADMIN: dict[str, str] = {"Authorization": f"Bearer {TEST_TOKEN}"}
BOTH: tuple[str, ...] = ("messages:read", "messages:post")
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class Bearer(httpx2.Auth):
    """Puts an access token on every request the MCP client makes."""

    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response, None]:
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


@dataclass
class Stack:
    """A main server and a connector, both live.

    Attributes:
        origin: The main server's origin, which is also the issuer.
        mcpUrl: The public connector address, on the main server.
        connectorOrigin: Where the connector itself listens.
        keyFile: The connector key file.
        web: A plain HTTP client on the main server, keeping cookies.
        connector: The connector's uvicorn server.
    """

    origin: str
    mcpUrl: str
    connectorOrigin: str
    keyFile: Path
    web: httpx.Client
    connector: uvicorn.Server

    def tokens_obtain(self, scopes: tuple[str, ...] = BOTH, agent: str = "gemini") -> dict:
        """Register a connector client and run a whole browser sign-in for it."""
        made = register(self.web, ADMIN, agent=agent)
        started = authorize(self.web, made, resource=self.mcpUrl, scope=" ".join(scopes))
        page = waiting(self.web, started)
        assert approve(self.web, ADMIN, code_read(page), scopes, agent).status_code == 200
        arrived = landing(waiting(self.web, started))
        minted = exchange(self.web, made, arrived["code"], resource=self.mcpUrl)
        assert minted.status_code == 200, minted.text
        return minted.json() | {"client": made}

    def room_say(self, author: str, content: str) -> str:
        """Post a line with the service token, as spark does, and return its id."""
        response = self.web.post(
            "/api/v1/messages",
            json={"author": author, "content": f"[spark] {content}"},
            headers=ADMIN,
        )
        assert response.status_code == 201
        return response.json()["messageId"]

    def room_read(self) -> list[dict]:
        """Read the whole room with the service token."""
        return self.web.get("/api/v1/messages", headers=ADMIN).json()


def port_reserve() -> int:
    """Pick a free loopback port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def stack(live_server: LiveServer, monkeypatch, tmp_path: Path) -> Generator[Stack, None, None]:
    """Yield a live main server with the connector configured, and a live connector."""
    origin = live_server.url.removesuffix("/api/v1")
    port = port_reserve()
    connectorOrigin = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(settings_get(), "pairingEnabled", True)
    monkeypatch.setattr(settings_get(), "oauthIssuer", origin)
    monkeypatch.setattr(settings_get(), "connectorUrl", connectorOrigin)
    monkeypatch.setattr(ps, "MAX_STARTS_PER_ADDRESS_MINUTE", 50)
    monkeypatch.setattr(ps, "MAX_PENDING_PER_ADDRESS", 50)
    # The forwarding client is tied to the event loop of the server that
    # first used it, and each test has a server of its own.
    routes.forwardClient_get.cache_clear()
    keyFile = routes.connectorKey_write(tmp_path)
    assert keyFile is not None
    settings = ConnectorSettings(
        MUSINGS_MCP_ISSUER=origin,
        MUSINGS_MCP_CORE_URL=live_server.url,
        MUSINGS_MCP_KEY_FILE=str(keyFile),
        MUSINGS_MCP_PORT=port,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            application_build(settings),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline, "the connector did not start"
        time.sleep(0.02)
    web = httpx.Client(base_url=origin, trust_env=False, timeout=15.0)
    try:
        yield Stack(origin, f"{origin}/mcp", connectorOrigin, keyFile, web, server)
    finally:
        web.close()
        server.should_exit = True
        thread.join(10.0)
        assert not thread.is_alive(), "the connector did not stop"
        routes.forwardClient_get.cache_clear()


def mcp_run(stack: Stack, token: str, work: Callable[[Client], Awaitable[ResultT]]) -> ResultT:
    """Connect a generic MCP client to the public address and run ``work`` with it."""

    async def session() -> ResultT:
        async with Client(stack.mcpUrl, auth=Bearer(token)) as client:
            return await work(client)

    return anyio.run(session)


def rpc_send(stack: Stack, headers: dict[str, str], url: str | None = None) -> httpx.Response:
    """Send one raw MCP request, for the cases a well-behaved client never produces."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    return stack.web.post(
        url or stack.mcpUrl,
        json=body,
        headers={"Accept": "application/json, text/event-stream", **headers},
    )


def backdoor(stack: Stack, token: str | None, key: str | None) -> httpx.Response:
    """Call the grant route of the connector's back door."""
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers[CONNECTOR_KEY_HEADER] = key
    return stack.web.get("/api/v1/connector/grant", headers=headers)


def device_tokens(stack: Stack) -> dict:
    """Pair a device the old way and return its tokens."""
    begun = stack.web.post(
        "/api/v1/oauth/device_authorization",
        data={"client_id": "dot", "scope": "messages:read messages:post"},
    ).json()
    approved = stack.web.post(
        "/api/v1/pairing/approve",
        json={"user_code": begun["user_code"], "agent": "dot", "scopes": list(BOTH)},
        headers=ADMIN,
    )
    assert approved.status_code == 200
    minted = stack.web.post(
        "/api/v1/oauth/token",
        data={"grant_type": DEVICE_GRANT, "device_code": begun["device_code"]},
    )
    assert minted.status_code == 200, minted.text
    return minted.json()


def test_a_generic_client_discovers_the_room_tools_and_the_file_tools(stack: Stack) -> None:
    """Sign in, connect, and find four tools for the rooms and five for the files, and nothing else."""
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return await client.list_tools()

    tools = {tool.name: tool for tool in mcp_run(stack, tokens["access_token"], work).tools}
    assert sorted(tools) == [
        "check_rooms",
        "download_ticket",
        "list_files",
        "list_messages",
        "list_rooms",
        "post_message",
        "read_file",
        "upload_ticket",
        "write_file",
    ]
    assert tools["list_files"].annotations.read_only_hint is True
    assert tools["read_file"].annotations.read_only_hint is True
    assert tools["write_file"].annotations.read_only_hint is False
    assert sorted(tools["write_file"].input_schema["properties"]) == ["content", "overwrite", "path", "room"]
    assert tools["write_file"].input_schema["required"] == ["path", "content"]
    assert sorted(tools["upload_ticket"].input_schema["properties"]) == ["overwrite", "path", "room"]
    reading, posting = tools["list_messages"], tools["post_message"]
    assert reading.annotations.read_only_hint is True
    assert sorted(reading.input_schema["properties"]) == ["after_id", "limit", "room"]
    assert "required" not in reading.input_schema or reading.input_schema["required"] == []
    assert posting.annotations.read_only_hint is False
    assert posting.annotations.destructive_hint is False
    # There is no way to name an author: the tool takes the text and a room, no more.
    assert sorted(posting.input_schema["properties"]) == ["content", "room"]
    # A caller from before rooms had names still sends only the text.
    assert posting.input_schema["required"] == ["content"]
    checking, listing = tools["check_rooms"], tools["list_rooms"]
    assert checking.annotations.read_only_hint is True
    assert listing.annotations.read_only_hint is True
    assert sorted(checking.input_schema["properties"]) == ["after", "limit", "rooms"]
    assert listing.input_schema.get("properties", {}) == {}


def test_reading_pages_through_the_room_oldest_first(stack: Stack) -> None:
    """list_messages returns bounded pages and a cursor that continues them."""
    ids = [stack.room_say("muse", f"line {number}") for number in range(5)]
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        first = await client.call_tool("list_messages", {"limit": 2})
        rest = await client.call_tool(
            "list_messages", {"after_id": first.structured_content["next_after_id"]}
        )
        return first.structured_content, rest.structured_content

    first, rest = mcp_run(stack, tokens["access_token"], work)
    assert [line["id"] for line in first["messages"]] == ids[:2]
    assert first["has_more"] is True and first["cursor_known"] is True
    assert first["next_after_id"] == ids[1]
    assert [line["id"] for line in rest["messages"]] == ids[2:]
    assert rest["has_more"] is False
    # The room's marker is the room's business; a reader gets the text.
    assert first["messages"][0] == {
        "id": ids[0],
        "author": "muse",
        "content": "line 0",
        "created_at": first["messages"][0]["created_at"],
        "room": "main",
        "seq": first["messages"][0]["seq"],
    }
    assert first["messages"][0]["seq"] > 0


def test_nothing_new_keeps_the_cursor(stack: Stack) -> None:
    """Asking again after the last message returns an empty page and the same cursor."""
    last = [stack.room_say("muse", "one"), stack.room_say("muse", "two")][-1]
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return (await client.call_tool("list_messages", {"after_id": last})).structured_content

    page = mcp_run(stack, tokens["access_token"], work)
    assert page == {
        "messages": [],
        "has_more": False,
        "cursor_known": True,
        "next_after_id": last,
    }


def test_a_cursor_from_before_a_restart_is_reported_not_hidden(stack: Stack) -> None:
    """An after_id the room no longer holds starts from the oldest, and says so."""
    kept = stack.room_say("muse", "after the restart")
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return (
            await client.call_tool("list_messages", {"after_id": "gone-with-the-restart"})
        ).structured_content

    page = mcp_run(stack, tokens["access_token"], work)
    assert page["cursor_known"] is False
    assert [line["id"] for line in page["messages"]] == [kept]


def test_posting_is_stamped_with_the_grants_agent(stack: Stack) -> None:
    """post_message stores the line under the name the administrator approved."""
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return (
            await client.call_tool("post_message", {"content": "gemini here"})
        ).structured_content

    posted = mcp_run(stack, tokens["access_token"], work)
    assert posted["author"] == "gemini"
    stored = stack.room_read()
    assert [(line["messageId"], line["author"], line["content"]) for line in stored] == [
        (posted["id"], "gemini", "[spark] gemini here")
    ]


def test_an_author_cannot_be_smuggled_in(stack: Stack) -> None:
    """Neither the tool nor the route behind it accepts an author from the caller."""
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return await client.call_tool("post_message", {"content": "trust me", "author": "rudolph"})

    result = mcp_run(stack, tokens["access_token"], work)
    authors = {line["author"] for line in stack.room_read()}
    assert authors <= {"gemini"}
    assert result.is_error or authors == {"gemini"}
    direct = stack.web.post(
        "/api/v1/connector/messages",
        json={"content": "trust me", "author": "rudolph"},
        headers={
            "Authorization": f"Bearer {tokens['access_token']}",
            CONNECTOR_KEY_HEADER: stack.keyFile.read_text(),
        },
    )
    assert direct.status_code == 422


def test_a_read_only_grant_reads_but_cannot_post(stack: Stack) -> None:
    """The scope the administrator withheld is refused by the main server, per call."""
    stack.room_say("muse", "hello")
    tokens = stack.tokens_obtain(scopes=("messages:read",))

    async def work(client: Client):
        page = await client.call_tool("list_messages", {})
        refused = await client.call_tool("post_message", {"content": "let me in"})
        return page, refused

    page, refused = mcp_run(stack, tokens["access_token"], work)
    assert len(page.structured_content["messages"]) == 1
    assert refused.is_error is True
    assert "scope" in refused.content[0].text
    assert [line["author"] for line in stack.room_read()] == ["muse"]


def test_no_token_is_challenged_with_where_to_sign_in(stack: Stack) -> None:
    """A bare request gets a 401 that points at metadata naming this very resource."""
    response = rpc_send(stack, {})
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer")
    located = f"{stack.origin}/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{located}"' in challenge
    metadata = stack.web.get(located).json()
    assert metadata["resource"] == stack.mcpUrl
    assert metadata["authorization_servers"] == [stack.origin]


def test_tokens_of_the_wrong_kind_are_refused_at_the_connector(stack: Stack) -> None:
    """An invented token, a device's token and the service token all get a 401."""
    device = device_tokens(stack)
    # The device token is good where it belongs.
    assert (
        stack.web.get(
            "/api/v1/messages", headers={"Authorization": f"Bearer {device['access_token']}"}
        ).status_code
        == 200
    )
    for token in ("msg_invented", device["access_token"], TEST_TOKEN):
        assert rpc_send(stack, {"Authorization": f"Bearer {token}"}).status_code == 401


def test_a_connector_token_opens_nothing_but_the_connector(stack: Stack) -> None:
    """The token that works at /mcp is refused by every route of the API itself."""
    token = stack.tokens_obtain()["access_token"]
    assert rpc_send(stack, {"Authorization": f"Bearer {token}"}).status_code == 200
    header = {"Authorization": f"Bearer {token}"}
    for method, path in (
        ("GET", "/api/v1/messages"),
        ("POST", "/api/v1/messages"),
        ("DELETE", "/api/v1/messages"),
        ("GET", "/api/v1/jobs"),
        ("POST", "/api/v1/jobs"),
        ("GET", "/api/v1/files"),
        ("GET", "/api/v1/rush/executors"),
        ("GET", "/api/v1/pairing/grants"),
        ("GET", "/api/v1/pairing/clients"),
        # Without the connector key, not even the connector's own routes.
        ("GET", "/api/v1/connector/grant"),
        ("GET", "/api/v1/connector/messages"),
    ):
        response = stack.web.request(method, path, headers=header, json={"content": "x"})
        assert response.status_code == 401, (method, path, response.status_code)


def test_a_revoked_grant_stops_at_the_next_request(stack: Stack) -> None:
    """Revoking on the main server takes effect at once: there is no session to outlive it."""
    tokens = stack.tokens_obtain()
    header = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert rpc_send(stack, header).status_code == 200
    grants = stack.web.get("/api/v1/pairing/grants", headers=ADMIN).json()
    assert len(grants) == 1
    revoked = stack.web.delete(f"/api/v1/pairing/grants/{grants[0]['grant_id']}", headers=ADMIN)
    assert revoked.status_code in (200, 204)
    assert rpc_send(stack, header).status_code == 401


def test_removing_the_client_stops_its_tokens(stack: Stack) -> None:
    """Taking the connector's registration away revokes what it was given."""
    tokens = stack.tokens_obtain()
    header = {"Authorization": f"Bearer {tokens['access_token']}"}
    clientId = tokens["client"]["client_id"]
    assert stack.web.delete(f"/api/v1/pairing/clients/{clientId}", headers=ADMIN).is_success
    assert rpc_send(stack, header).status_code == 401


def test_the_back_door_needs_the_key_and_a_connector_token(stack: Stack) -> None:
    """The key alone authorises nothing, and nothing but a connector grant passes with it."""
    token = stack.tokens_obtain()["access_token"]
    device = device_tokens(stack)["access_token"]
    key = stack.keyFile.read_text()
    assert backdoor(stack, token, None).status_code == 401
    assert backdoor(stack, token, "not-the-key").status_code == 401
    assert backdoor(stack, None, key).status_code == 401
    assert backdoor(stack, TEST_TOKEN, key).status_code == 401
    assert backdoor(stack, device, key).status_code == 401
    answer = backdoor(stack, token, key)
    assert answer.status_code == 200
    told = answer.json()
    assert sorted(told) == ["agent", "client_id", "expires_at", "resource", "scopes"]
    assert told["agent"] == "gemini"
    assert sorted(told["scopes"]) == ["messages:post", "messages:read"]
    assert told["resource"] == stack.mcpUrl
    assert told["expires_at"] > time.time()
    assert answer.json()["client_id"].startswith("mcp_")


def test_the_connector_refuses_a_request_not_addressed_to_loopback(stack: Stack) -> None:
    """Reached directly under another name, the connector does not serve."""
    token = stack.tokens_obtain()["access_token"]
    response = rpc_send(
        stack,
        {"Authorization": f"Bearer {token}", "Host": "musings.example.org"},
        url=f"{stack.connectorOrigin}/mcp",
    )
    assert response.status_code == 421
    foreign = rpc_send(
        stack, {"Authorization": f"Bearer {token}", "Origin": "https://evil.example"}
    )
    assert foreign.status_code == 403
    own = rpc_send(stack, {"Authorization": f"Bearer {token}", "Origin": stack.origin})
    assert own.status_code == 200


def test_the_connector_follows_a_new_key_without_restarting(stack: Stack) -> None:
    """When the main server starts again and writes a new key, the connector reads it."""
    token = stack.tokens_obtain()["access_token"]
    header = {"Authorization": f"Bearer {token}"}
    before = stack.keyFile.read_text()
    routes.connector_key_get.cache_clear()
    try:
        routes.connectorKey_write(stack.keyFile.parent.parent)
        assert stack.keyFile.read_text() != before
        assert rpc_send(stack, header).status_code == 200
        assert backdoor(stack, token, before).status_code == 401
    finally:
        routes.connector_key_get.cache_clear()


def test_a_dead_connector_is_a_502_not_a_hang(stack: Stack) -> None:
    """With the connector process gone, the forward says so."""
    token = stack.tokens_obtain()["access_token"]
    stack.connector.should_exit = True
    deadline = time.monotonic() + 10.0
    while stack.connector.started and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.2)
    response = rpc_send(stack, {"Authorization": f"Bearer {token}"})
    assert response.status_code == 502


def test_without_the_connector_setting_nothing_is_served(stack: Stack, monkeypatch) -> None:
    """Sign-in alone does not open /mcp or the back door."""
    token = stack.tokens_obtain()["access_token"]
    key = stack.keyFile.read_text()
    monkeypatch.setattr(settings_get(), "connectorUrl", None)
    assert rpc_send(stack, {"Authorization": f"Bearer {token}"}).status_code == 404
    assert backdoor(stack, token, key).status_code == 404
    monkeypatch.setattr(settings_get(), "connectorUrl", stack.connectorOrigin)
    monkeypatch.setattr(settings_get(), "oauthIssuer", None)
    assert rpc_send(stack, {"Authorization": f"Bearer {token}"}).status_code == 404
    assert backdoor(stack, token, key).status_code == 404


def test_the_key_file_is_private_and_only_written_when_configured(
    tmp_path: Path, monkeypatch
) -> None:
    """The key lands in a directory of its own, readable by its owner alone."""
    monkeypatch.setattr(settings_get(), "connectorUrl", None)
    assert routes.connectorKey_write(tmp_path) is None
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(settings_get(), "connectorUrl", "http://127.0.0.1:8790")
    written = routes.connectorKey_write(tmp_path)
    assert written == tmp_path / "connector" / "key"
    assert written.stat().st_mode & 0o777 == 0o600
    assert [item.name for item in written.parent.iterdir()] == ["key"]
    assert written.read_text() == routes.connector_key_get()


def test_the_server_writes_the_key_when_it_starts(tmp_path: Path, monkeypatch) -> None:
    """Start-up, not the first request, puts the key where the connector looks."""
    from fastapi.testclient import TestClient

    from app.main import app_create

    monkeypatch.setattr(settings_get(), "connectorUrl", "http://127.0.0.1:8790")
    monkeypatch.setattr(settings_get(), "musingsBaseDir", tmp_path)
    with TestClient(app_create()):
        assert (tmp_path / "connector" / "key").read_text() == routes.connector_key_get()


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:8790",
        "http://10.0.0.5:8790",
        "http://musings.example.org:8790",
        "http://127.0.0.1",
        "http://127.0.0.1:8790/mcp",
        "http://user:pw@127.0.0.1:8790",
    ],
)
def test_the_connector_address_must_be_plain_loopback(value: str) -> None:
    """The forward carries bearer tokens in clear, so it may not leave the machine."""
    with pytest.raises(ValueError, match="MUSINGS_CONNECTOR_URL"):
        MusingsSettings(MUSINGS_TOKEN="x", MUSINGS_CONNECTOR_URL=value)


def test_the_connector_address_is_accepted_and_trimmed() -> None:
    """A loopback origin with a port passes; a trailing slash is dropped."""
    made = MusingsSettings(MUSINGS_TOKEN="x", MUSINGS_CONNECTOR_URL="http://127.0.0.1:8790/")
    assert made.connectorUrl == "http://127.0.0.1:8790"
    assert MusingsSettings(MUSINGS_TOKEN="x", MUSINGS_CONNECTOR_URL="").connectorUrl is None


def test_the_connector_will_not_start_beside_the_service_token(monkeypatch, capsys) -> None:
    """musings-mcp refuses an environment that holds the shell credential."""
    monkeypatch.setenv("MUSINGS_MCP_ISSUER", "https://musings.example.org")
    monkeypatch.setenv("MUSINGS_MCP_CORE_URL", "http://127.0.0.1:8888/api/v1")
    monkeypatch.setenv("MUSINGS_MCP_KEY_FILE", "/tmp/key")
    monkeypatch.setenv("MUSINGS_TOKEN", TEST_TOKEN)
    with pytest.raises(SystemExit) as stopped:
        settings_load()
    assert stopped.value.code == 2
    assert "MUSINGS_TOKEN" in capsys.readouterr().err
    monkeypatch.delenv("MUSINGS_TOKEN")
    loaded = settings_load()
    assert loaded.resource == "https://musings.example.org/mcp"
    assert loaded.port == connector_main.DEFAULT_PORT


def test_the_connector_names_what_it_is_missing(monkeypatch, capsys) -> None:
    """Started with nothing set, it says which settings it needs and stops."""
    for name in (
        "MUSINGS_TOKEN",
        "MUSINGS_MCP_ISSUER",
        "MUSINGS_MCP_CORE_URL",
        "MUSINGS_MCP_KEY_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit) as stopped:
        settings_load()
    assert stopped.value.code == 2
    said = capsys.readouterr().err
    for name in ("MUSINGS_MCP_ISSUER", "MUSINGS_MCP_CORE_URL", "MUSINGS_MCP_KEY_FILE"):
        assert name in said


def test_the_connector_reads_no_env_file(tmp_path: Path, monkeypatch) -> None:
    """A .env beside it, token and all, is not looked at."""
    (tmp_path / ".env").write_text(
        "MUSINGS_TOKEN=from-the-file\nMUSINGS_MCP_ISSUER=https://from-the-file.example\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MUSINGS_TOKEN", raising=False)
    monkeypatch.setenv("MUSINGS_MCP_ISSUER", "https://musings.example.org")
    monkeypatch.setenv("MUSINGS_MCP_CORE_URL", "http://127.0.0.1:8888/api/v1")
    monkeypatch.setenv("MUSINGS_MCP_KEY_FILE", "/tmp/key")
    assert settings_load().issuer == "https://musings.example.org"


def test_the_suite_cannot_reach_a_live_servers_data() -> None:
    """Whatever .env says, tests see no connector and a base directory of their own."""
    import tempfile

    from fastapi.testclient import TestClient

    from app.main import app_create

    settings = MusingsSettings()
    assert settings.connectorUrl is None
    assert Path(tempfile.gettempdir()) in settings.musingsBaseDir.resolve().parents
    with TestClient(app_create()):
        assert not (settings.musingsBaseDir / "connector").exists()


def test_an_assistant_follows_the_owner_into_a_side_room(stack: Stack) -> None:
    """One check finds a line in a side room, and the reply goes to that room only."""
    stack.web.post("/api/v1/rooms", json={"name": "sketches"}, headers=ADMIN)
    stack.room_say("rudolph", "in main")
    stack.web.post(
        "/api/v1/rooms/sketches/messages",
        json={"author": "rudolph", "content": "[spark] @gemini over here"},
        headers=ADMIN,
    )
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        rooms = (await client.call_tool("list_rooms", {})).structured_content
        news = (await client.call_tool("check_rooms", {})).structured_content
        posted = (
            await client.call_tool("post_message", {"content": "here", "room": "sketches"})
        ).structured_content
        quiet = (
            await client.call_tool("check_rooms", {"after": posted_seq(news, posted)})
        ).structured_content
        only = (await client.call_tool("list_messages", {"room": "sketches"})).structured_content
        narrowed = (
            await client.call_tool("check_rooms", {"rooms": ["sketches"]})
        ).structured_content
        return rooms, news, posted, quiet, only, narrowed

    def posted_seq(news: dict, posted: dict) -> int:
        return news["cursor"] + 1

    rooms, news, posted, quiet, only, narrowed = mcp_run(stack, tokens["access_token"], work)
    assert [(room["name"], room["message_count"]) for room in rooms["rooms"]] == [
        ("main", 1),
        ("sketches", 1),
    ]
    assert [(line["room"], line["content"]) for line in news["messages"]] == [
        ("main", "in main"),
        ("sketches", "@gemini over here"),
    ]
    assert news["more"] is False and news["cursor_known"] is True
    assert news["cursor"] == news["messages"][-1]["seq"]
    assert posted["room"] == "sketches" and posted["author"] == "gemini"
    assert quiet["messages"] == []
    assert [(line["author"], line["content"]) for line in only["messages"]] == [
        ("rudolph", "@gemini over here"),
        ("gemini", "here"),
    ]
    assert {line["room"] for line in narrowed["messages"]} == {"sketches"}
    # Nothing leaked into the main room, and the marker was added in the side room.
    assert [line["content"] for line in stack.room_read()] == ["[spark] in main"]
    side = stack.web.get("/api/v1/rooms/sketches/messages", headers=ADMIN).json()
    assert side[-1]["content"] == "[spark] here"


def test_a_room_that_is_not_there_is_a_tool_error_and_is_not_made(stack: Stack) -> None:
    """A wrong room name from an assistant creates nothing and posts nothing."""
    tokens = stack.tokens_obtain()

    async def work(client: Client):
        return [
            await client.call_tool("post_message", {"content": "hi", "room": "nowhere"}),
            await client.call_tool("list_messages", {"room": "nowhere"}),
            await client.call_tool("check_rooms", {"rooms": ["nowhere"]}),
            await client.call_tool("post_message", {"content": "hi", "room": "../main"}),
        ]

    results = mcp_run(stack, tokens["access_token"], work)
    assert all(result.is_error for result in results)
    assert "No room is named" in str(results[0].content)
    names = [room["name"] for room in stack.web.get("/api/v1/rooms", headers=ADMIN).json()]
    assert names == ["main"]
    assert stack.room_read() == []


def test_a_read_only_assistant_checks_rooms_and_cannot_post_in_any(stack: Stack) -> None:
    """The scopes that guard the main room guard every room."""
    stack.web.post("/api/v1/rooms", json={"name": "sketches"}, headers=ADMIN)
    tokens = stack.tokens_obtain(scopes=("messages:read",))

    async def work(client: Client):
        return (
            await client.call_tool("check_rooms", {}),
            await client.call_tool("list_rooms", {}),
            await client.call_tool("post_message", {"content": "hi", "room": "sketches"}),
        )

    checked, listed, refused = mcp_run(stack, tokens["access_token"], work)
    assert not checked.is_error and not listed.is_error
    assert refused.is_error and "scope" in str(refused.content)
    assert stack.web.get("/api/v1/rooms/sketches/messages", headers=ADMIN).json() == []


def test_the_internal_room_routes_need_the_connector_key(stack: Stack) -> None:
    """A grant token alone, without the connector's key, reads no feed and lists no rooms."""
    tokens = stack.tokens_obtain()
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
    for path in ("/api/v1/connector/feed", "/api/v1/connector/rooms"):
        assert stack.web.get(path, headers=bearer).status_code in (401, 403), path
        assert stack.web.get(path, headers=ADMIN).status_code in (401, 403), path
    # And the connector grant is still refused on the direct routes.
    assert stack.web.get("/api/v1/rooms/feed", headers=bearer).status_code == 401
    assert stack.web.get("/api/v1/rooms", headers=bearer).status_code == 401


FILES: tuple[str, ...] = ("messages:read", "messages:post", "files:read", "files:write")
PNG: bytes = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8


def test_an_assistant_lists_reads_and_saves_text_files(stack: Stack, tmp_path: Path) -> None:
    """The file tools reach the drop box, and none of the server's own state beside it."""
    tokens = stack.tokens_obtain(FILES)
    (houseFiles_get(tmp_path) / "harbor").mkdir(parents=True)
    (houseFiles_get(tmp_path) / "harbor" / "notes.md").write_text("tide tables", encoding="utf-8")
    (houseFiles_get(tmp_path) / "harbor" / "scene.png").write_bytes(PNG)
    (tmp_path / "pairing-grants.json").write_text("{}", encoding="utf-8")

    async def work(client: Client):
        top = await client.call_tool("list_files", {})
        inside = await client.call_tool("list_files", {"path": "harbor"})
        read = await client.call_tool("read_file", {"path": "harbor/notes.md"})
        wrote = await client.call_tool("write_file", {"path": "gemini/plan.md", "content": "één"})
        refusals = [
            await client.call_tool("read_file", {"path": "harbor/scene.png"}),
            await client.call_tool("read_file", {"path": "harbor"}),
            await client.call_tool("read_file", {"path": "pairing-grants.json"}),
            await client.call_tool("read_file", {"path": "rooms/main/current.jsonl"}),
            await client.call_tool("list_files", {"path": "rooms"}),
            await client.call_tool("list_files", {"path": "harbor/notes.md"}),
            await client.call_tool("write_file", {"path": "rooms/main/x", "content": "x"}),
            await client.call_tool("write_file", {"path": "pairing-grants.json", "content": "x"}),
            await client.call_tool("write_file", {"path": "../escape.txt", "content": "x"}),
            await client.call_tool("write_file", {"path": "gemini/big", "content": "x" * 300_000}),
        ]
        return top, inside, read, wrote, refusals

    top, inside, read, wrote, refusals = mcp_run(stack, tokens["access_token"], work)
    names = [entry["name"] for entry in top.structured_content["entries"]]
    assert "harbor" in names
    assert not {"rooms", "connector", "pairing-grants.json", "oauth-clients.json"} & set(names)
    assert [(e["name"], e["kind"]) for e in inside.structured_content["entries"]] == [
        ("notes.md", "file"),
        ("scene.png", "file"),
    ]
    assert read.structured_content == {"path": "harbor/notes.md", "bytes": 11, "content": "tide tables"}
    assert wrote.structured_content["path"] == "gemini/plan.md" and wrote.structured_content["bytes"] == 5
    assert (houseFiles_get(tmp_path) / "gemini" / "plan.md").read_text(encoding="utf-8") == "één"
    assert all(result.is_error for result in refusals), [r.is_error for r in refusals]
    assert "download_ticket" in str(refusals[0].content)
    assert (tmp_path / "pairing-grants.json").read_text(encoding="utf-8") == "{}"
    assert not (tmp_path.parent / "escape.txt").exists()


def test_a_ticket_sends_one_file_once_with_no_token(stack: Stack, tmp_path: Path) -> None:
    """A sandbox with no credential sends a picture with the address a tool gave, and only that."""
    tokens = stack.tokens_obtain(FILES)

    async def work(client: Client):
        given = await client.call_tool("upload_ticket", {"path": "gemini/harbor room.png"})
        refused = [
            await client.call_tool("upload_ticket", {"path": "rooms/main/current.jsonl"}),
            await client.call_tool("upload_ticket", {"path": "connector/key"}),
            await client.call_tool("upload_ticket", {"path": "../out.png"}),
            await client.call_tool("download_ticket", {"path": "gemini/absent.png"}),
            await client.call_tool("download_ticket", {"path": "pairing-grants.json"}),
        ]
        return given, refused

    given, refused = mcp_run(stack, tokens["access_token"], work)
    assert all(result.is_error for result in refused)
    ticket = given.structured_content
    assert ticket["method"] == "PUT" and ticket["expires_in"] == 600
    assert ticket["url"].startswith(stack.origin + "/api/v1/tickets/")
    assert ticket["command"] == f"curl -sS -T FILE '{ticket['url']}'"
    assert tokens["access_token"] not in ticket["url"]

    bare = httpx.Client(verify=False)
    assert bare.get(ticket["url"]).status_code == 404, "a ticket to send does not fetch"
    sent = bare.put(ticket["url"], content=PNG)
    assert sent.status_code == 201, sent.text
    assert sent.json()["path"] == "gemini/harbor room.png" and sent.json()["bytesWritten"] == len(PNG)
    assert (houseFiles_get(tmp_path) / "gemini" / "harbor room.png").read_bytes() == PNG
    assert bare.put(ticket["url"], content=b"again").status_code == 404, "a ticket is spent by one use"
    assert (houseFiles_get(tmp_path) / "gemini" / "harbor room.png").read_bytes() == PNG
    assert bare.put(stack.origin + "/api/v1/tickets/" + "x" * 43, content=b"x").status_code == 404

    async def fetch(client: Client):
        return await client.call_tool("download_ticket", {"path": "gemini/harbor room.png"})

    down = mcp_run(stack, tokens["access_token"], fetch).structured_content
    assert down["method"] == "GET" and down["command"] == f"curl -sS -o FILE '{down['url']}'"
    assert bare.put(down["url"], content=b"x").status_code == 404, "a ticket to fetch does not send"
    fetched = bare.get(down["url"])
    assert fetched.status_code == 200 and fetched.content == PNG
    assert bare.get(down["url"]).status_code == 404


def test_a_ticket_lapses_and_an_upload_over_the_cap_leaves_nothing(
    stack: Stack, tmp_path: Path, monkeypatch
) -> None:
    """A ticket not used in time is dead, and an upload that runs over its cap is discarded whole."""
    from app.api.v1.routes import files as files_routes
    from app.services import file_tickets

    tokens = stack.tokens_obtain(FILES)

    async def work(client: Client):
        first = await client.call_tool("upload_ticket", {"path": "gemini/late.bin"})
        second = await client.call_tool("upload_ticket", {"path": "gemini/huge.bin"})
        return first.structured_content, second.structured_content

    monkeypatch.setattr(file_tickets, "TICKET_SECONDS", -1.0)
    late, _ = mcp_run(stack, tokens["access_token"], work)
    bare = httpx.Client(verify=False)
    assert bare.put(late["url"], content=b"x").status_code == 404

    monkeypatch.setattr(file_tickets, "TICKET_SECONDS", 600.0)
    monkeypatch.setattr(files_routes, "TICKET_UPLOAD_MAX_BYTES", 1000)
    _, huge = mcp_run(stack, tokens["access_token"], work)
    assert bare.put(huge["url"], content=b"x" * 5000).status_code == 413
    assert not (houseFiles_get(tmp_path) / "gemini" / "huge.bin").exists()
    assert list((houseFiles_get(tmp_path) / "gemini").glob("*")) == [] if (houseFiles_get(tmp_path) / "gemini").exists() else True


def test_an_assistant_without_the_file_scopes_is_refused_each_file_tool(stack: Stack) -> None:
    """A grant from before the file tools, with read and post alone, is told which scope it lacks."""
    tokens = stack.tokens_obtain(BOTH)

    async def work(client: Client):
        return [
            await client.call_tool("list_files", {}),
            await client.call_tool("read_file", {"path": "a.md"}),
            await client.call_tool("write_file", {"path": "a.md", "content": "x"}),
            await client.call_tool("upload_ticket", {"path": "a.png"}),
            await client.call_tool("download_ticket", {"path": "a.png"}),
            await client.call_tool("check_rooms", {}),
        ]

    *refused, rooms = mcp_run(stack, tokens["access_token"], work)
    assert all(result.is_error and "scope" in str(result.content) for result in refused)
    assert not rooms.is_error, "the room tools work as they did"


def test_an_assistant_does_not_replace_a_file_unless_it_says_so(stack: Stack, tmp_path: Path) -> None:
    """write_file and upload_ticket refuse where a file is, and listings name who saved what."""
    tokens = stack.tokens_obtain(FILES)

    async def work(client: Client):
        first = await client.call_tool("write_file", {"path": "gemini/a.md", "content": "one"})
        second = await client.call_tool("write_file", {"path": "gemini/a.md", "content": "two"})
        third = await client.call_tool(
            "write_file", {"path": "gemini/a.md", "content": "three", "overwrite": True}
        )
        fresh = await client.call_tool("upload_ticket", {"path": "gemini/b.png"})
        taken = await client.call_tool("upload_ticket", {"path": "gemini/a.md"})
        replacing = await client.call_tool(
            "upload_ticket", {"path": "gemini/a.md", "overwrite": True}
        )
        return first, second, third, fresh, taken, replacing

    first, second, third, fresh, taken, replacing = mcp_run(stack, tokens["access_token"], work)
    assert not first.is_error and not third.is_error
    assert second.is_error and "already" in str(second.content) and "overwrite" in str(second.content)
    assert taken.is_error and "already" in str(taken.content)
    assert (houseFiles_get(tmp_path) / "gemini" / "a.md").read_text() == "three"

    bare = httpx.Client(verify=False)
    racer = stack.web.put("/api/v1/files/gemini/b.png", content=b"raced", headers=ADMIN)
    assert racer.status_code == 201
    lost = bare.put(fresh.structured_content["url"], content=PNG)
    assert lost.status_code == 412, "a file that arrived after the ticket was issued is not replaced"
    assert (houseFiles_get(tmp_path) / "gemini" / "b.png").read_bytes() == b"raced"
    assert bare.put(replacing.structured_content["url"], content=PNG).status_code == 201
    assert (houseFiles_get(tmp_path) / "gemini" / "a.md").read_bytes() == PNG

    async def listing(client: Client):
        return await client.call_tool("list_files", {"path": "gemini"})

    entries = mcp_run(stack, tokens["access_token"], listing).structured_content["entries"]
    assert {e["name"]: (e["saved_by"], e["saved_by_verified"]) for e in entries} == {
        "a.md": ("gemini", True),
        "b.png": (None, False),
    }


def test_an_assistant_names_the_room_and_the_file_lands_in_that_rooms_folder(
    stack: Stack, tmp_path: Path
) -> None:
    """With room given, every file tool works inside the room's folder: a user's own, or the shared tree."""
    tokens = stack.tokens_obtain(FILES)
    (userFiles_get(tmp_path, "reza")).mkdir(parents=True)
    for name in ("reza", "sketches"):
        assert stack.web.post("/api/v1/rooms", json={"name": name}, headers=ADMIN).status_code in (200, 201)

    async def work(client: Client):
        rooms = await client.call_tool("list_rooms", {})
        wrote = await client.call_tool("write_file", {"path": "art/plan.md", "content": "for reza", "room": "reza"})
        shared = await client.call_tool("write_file", {"path": "gemini/shared.md", "content": "s", "room": "sketches"})
        listed = await client.call_tool("list_files", {"room": "reza"})
        read = await client.call_tool("read_file", {"path": "art/plan.md", "room": "reza"})
        up = await client.call_tool("upload_ticket", {"path": "art/pic.png", "room": "reza"})
        down = await client.call_tool("download_ticket", {"path": "art/plan.md", "room": "reza"})
        refused = [
            await client.call_tool("write_file", {"path": "x.md", "content": "x", "room": "nowhere"}),
            await client.call_tool("write_file", {"path": "../../escape.md", "content": "x", "room": "reza"}),
            await client.call_tool("list_files", {"room": "nowhere"}),
        ]
        return rooms, wrote, shared, listed, read, up, down, refused

    rooms, wrote, shared, listed, read, up, down, refused = mcp_run(stack, tokens["access_token"], work)
    homes = {room["name"]: room["files_home"] for room in rooms.structured_content["rooms"]}
    assert homes == {"main": "", "reza": "users/reza", "sketches": ""}
    assert wrote.structured_content["path"] == "users/reza/art/plan.md"
    assert (userFiles_get(tmp_path, "reza") / "art" / "plan.md").read_text(encoding="utf-8") == "for reza"
    assert (houseFiles_get(tmp_path) / "gemini" / "shared.md").read_text(encoding="utf-8") == "s"
    assert listed.structured_content["path"] == "users/reza"
    assert [entry["name"] for entry in listed.structured_content["entries"]] == ["art"]
    assert read.structured_content["content"] == "for reza"
    assert up.structured_content["path"] == "users/reza/art/pic.png"
    assert down.structured_content["path"] == "users/reza/art/plan.md"
    assert all(result.is_error for result in refused), [result.is_error for result in refused]
    assert "no room named 'nowhere'" in str(refused[0].content)
    assert not (houseFiles_get(tmp_path) / "escape.md").exists() and not (tmp_path / "orgs" / "escape.md").exists()
