"""The connector's client for the main server's connector routes.

Everything the connector does, it does by asking the main server, and
every question carries two things: the bearer token the assistant sent,
and the connector key. The token is the authority. The main server
checks, on each call, that it belongs to a grant issued for the
connector and holding the scope the call needs. The key only shows the
call came through this process. This module holds no token between
calls and makes no decision of its own; a refusal from the main server
is passed up as it is.

The key is read from its file for each call. The main server writes a
new key every time it starts, and reading it late means the connector
keeps working across a restart of the main server without one of its
own.

Key components:
    - CoreRefusal: the main server said no, with its status and reason.
    - CoreUnreachable: the main server could not be asked.
    - CoreClient: grant lookup, the rooms, and the saved files.

Typical usage:
    core = CoreClient("https://musings.example.org:8888/api/v1", Path("/srv/musings/connector/key"))
    grant = await core.grant_get(token)
    page = await core.messages_list(token, afterId=None, limit=50)

Dependencies:
    httpx and the wire models of ``app.models``. The main server must be
    reachable at the given address; for ``https`` its certificate is
    verified, against ``caFile`` when one is named.
"""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import TypeVar
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError

from app.core.config import CONNECTOR_KEY_HEADER
from app.models.connector import ConnectorGrant, MessagePage
from app.models.file import DirectoryListing, FileStoredResponse, FileTicketIssued
from app.models.message import Message
from app.models.room import RoomFeed, RoomInfo

CORE_TIMEOUT_SECONDS: float = 15.0
ModelT = TypeVar("ModelT", ConnectorGrant, MessagePage, Message)
HTTP_ERROR_FLOOR: int = 400
ENTRY_HEADER: str = "X-Musings-Entry"
HTTP_CONFLICT: int = 409
HTTP_TOO_LARGE: int = 413


ROOM_LIST: TypeAdapter[list[RoomInfo]] = TypeAdapter(list[RoomInfo])


class CoreRefusal(Exception):
    """The main server refused a call.

    Attributes:
        statusCode: The HTTP status it answered with.
        reason: Its explanation, fit to show a caller.

    Example:
        >>> CoreRefusal(403, "This grant may not post.").statusCode
        403
    """

    def __init__(self, statusCode: int, reason: str) -> None:
        """Record the refusal.

        Args:
            statusCode: The HTTP status of the answer.
            reason: The main server's explanation.
        """
        super().__init__(reason)
        self.statusCode: int = statusCode
        self.reason: str = reason


class CoreUnreachable(Exception):
    """The main server could not be asked, or did not answer sensibly.

    Example:
        >>> str(CoreUnreachable("The room is not answering."))
        'The room is not answering.'
    """


class CoreClient:
    """Asks the main server to check a token and act for it.

    Attributes:
        baseUrl: The main server's API address, including ``/api/v1``.
        keyFile: Where the main server writes the connector key.

    Example:
        >>> core = CoreClient("http://127.0.0.1:8888/api/v1", Path("/tmp/key"))
        >>> core.baseUrl
        'http://127.0.0.1:8888/api/v1'
    """

    def __init__(self, baseUrl: str, keyFile: Path, caFile: Path | None = None) -> None:
        """Prepare the client. Nothing is sent until a call is made.

        Args:
            baseUrl: The main server's API address, including ``/api/v1``.
            keyFile: Where the main server writes the connector key.
            caFile: PEM authority to verify an ``https`` main server
                against, or None for the system trust store.
        """
        self.baseUrl: str = baseUrl.rstrip("/")
        self.keyFile: Path = keyFile
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(caFile)) if caFile is not None else True
        )
        # The address is this installation's own server, so no proxy from the
        # environment applies, and a redirect would only ever be a mistake.
        self._client: httpx.AsyncClient = httpx.AsyncClient(
            timeout=CORE_TIMEOUT_SECONDS, verify=verify, trust_env=False, follow_redirects=False
        )

    def _key_read(self) -> str:
        """Read the connector key of the main server's current run.

        Returns:
            The key.

        Raises:
            CoreUnreachable: When the key file is missing or unreadable.
        """
        try:
            return self.keyFile.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise CoreUnreachable("The connector key is not readable.") from error

    async def _request_send(
        self,
        method: str,
        path: str,
        token: str,
        params: dict[str, str] | None = None,
        body: dict[str, str | bool] | None = None,
        content: bytes | None = None,
        isCreateOnly: bool = False,
    ) -> httpx.Response:
        """Send one call to the main server and refuse on its refusal.

        Args:
            method: HTTP method.
            path: Route under ``/connector``.
            token: The assistant's bearer token, passed on unchanged.
            params: Query parameters, if any.
            body: JSON body, if any.
            content: Raw body, if any, in place of a JSON one.
            isCreateOnly: Ask that a write apply only if nothing is there.

        Returns:
            The successful answer.

        Raises:
            CoreRefusal: When the main server answers with an error status.
            CoreUnreachable: When it cannot be reached, or the key file
                cannot be read.
        """
        headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            CONNECTOR_KEY_HEADER: self._key_read(),
        }
        if isCreateOnly:
            headers["If-None-Match"] = "*"
        try:
            response: httpx.Response = await self._client.request(
                method,
                f"{self.baseUrl}/connector{path}",
                headers=headers,
                params=params,
                json=body,
                content=content,
            )
        except httpx.HTTPError as error:
            raise CoreUnreachable("The room is not answering.") from error
        if response.status_code >= HTTP_ERROR_FLOOR:
            raise CoreRefusal(response.status_code, _reason_read(response))
        return response

    async def grant_get(self, token: str) -> ConnectorGrant:
        """Ask who a token is.

        Args:
            token: The assistant's bearer token.

        Returns:
            The grant the token belongs to.

        Raises:
            CoreRefusal: 401 when the token is not a live connector grant's.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> grant = await core.grant_get(token)  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send("GET", "/grant", token)
        return _answer_parse(ConnectorGrant, response)

    async def messages_list(
        self, token: str, afterId: str | None, limit: int, room: str = "main"
    ) -> MessagePage:
        """Read a page of a room, oldest first.

        Args:
            token: The assistant's bearer token.
            afterId: Return only messages after the one with this id.
            limit: The most messages to return.
            room: The room to read.

        Returns:
            The page.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without the read scope,
                422 for a limit out of range.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> page = await core.messages_list(token, None, 50)  # doctest: +SKIP
        """
        params: dict[str, str] = {"limit": str(limit), "room": room}
        if afterId is not None:
            params["after_id"] = afterId
        response: httpx.Response = await self._request_send(
            "GET", "/messages", token, params=params
        )
        return _answer_parse(MessagePage, response)

    async def message_post(self, token: str, content: str, room: str = "main") -> Message:
        """Post one line to a room as the token's agent.

        Args:
            token: The assistant's bearer token.
            content: The line.
            room: The room to post in.

        Returns:
            The stored message.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without the post scope,
                422 for a line that is empty or too long.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> message = await core.message_post(token, "gemini here")  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send(
            "POST", "/messages", token, body={"content": content, "room": room}
        )
        return _answer_parse(Message, response)

    async def rooms_list(self, token: str) -> list[RoomInfo]:
        """List the rooms.

        Args:
            token: The assistant's bearer token.

        Returns:
            Each room, the main one first.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without the read scope.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> rooms = await core.rooms_list(token)  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send("GET", "/rooms", token)
        try:
            return ROOM_LIST.validate_json(response.content)
        except ValidationError as error:
            raise CoreUnreachable(
                "The room gave an answer the connector does not understand."
            ) from error

    async def feed_read(
        self, token: str, after: int, rooms: list[str] | None, limit: int
    ) -> RoomFeed:
        """Read what is new since a number, in every room or in some.

        Args:
            token: The assistant's bearer token.
            after: The largest number already seen; 0 reads from the start.
            rooms: Only these rooms; None or empty reads every room.
            limit: The most messages to return.

        Returns:
            The messages and the number to send next time.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without the read scope,
                404 for a room that does not exist.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> feed = await core.feed_read(token, 41, None, 50)  # doctest: +SKIP
        """
        params: dict[str, str] = {"after": str(after), "limit": str(limit)}
        if rooms:
            params["rooms"] = ",".join(rooms)
        response: httpx.Response = await self._request_send("GET", "/feed", token, params=params)
        return _answer_parse(RoomFeed, response)

    async def directory_list(self, token: str, path: str) -> DirectoryListing:
        """List a directory of the saved files.

        Args:
            token: The assistant's bearer token.
            path: The directory, relative to the base; empty for the top.

        Returns:
            What it holds, without the server's own state.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without ``files:read``,
                404 when nothing is there, 409 when the path is a file.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> listing = await core.directory_list(token, "harbor")  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send("GET", _filesPath_build(path), token)
        if response.headers.get(ENTRY_HEADER) != "directory":
            raise CoreRefusal(HTTP_CONFLICT, f"{path!r} is a file, not a directory.")
        return _answer_parse(DirectoryListing, response)

    async def file_read(self, token: str, path: str, limit: int) -> bytes:
        """Read a saved file whole, if it is small enough to hand to an assistant.

        The size is learned from the answer's headers before any of the
        body is taken, so a large file costs nothing to refuse.

        Args:
            token: The assistant's bearer token.
            path: The file, relative to the base.
            limit: The most bytes to read.

        Returns:
            The file's bytes.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without ``files:read``,
                404 when nothing is there, 409 when the path is a
                directory, 413 when the file is larger than ``limit``.
            CoreUnreachable: When the main server cannot be asked, or
                the key file cannot be read.

        Example:
            >>> text = await core.file_read(token, "harbor/notes.md", 4096)  # doctest: +SKIP
        """
        headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            CONNECTOR_KEY_HEADER: self._key_read(),
        }
        url: str = f"{self.baseUrl}/connector{_filesPath_build(path)}"
        try:
            async with self._client.stream("GET", url, headers=headers) as response:
                if response.status_code >= HTTP_ERROR_FLOOR:
                    await response.aread()
                    raise CoreRefusal(response.status_code, _reason_read(response))
                if response.headers.get(ENTRY_HEADER) == "directory":
                    raise CoreRefusal(HTTP_CONFLICT, f"{path!r} is a directory, not a file.")
                size: int = int(response.headers.get("Content-Length", "0"))
                if size > limit:
                    raise CoreRefusal(
                        HTTP_TOO_LARGE, f"{path!r} is {size} bytes; at most {limit} are read here."
                    )
                return await response.aread()
        except httpx.HTTPError as error:
            raise CoreUnreachable("The room is not answering.") from error

    async def file_write(
        self, token: str, path: str, content: bytes, mayReplace: bool = False
    ) -> FileStoredResponse:
        """Save bytes as a file, replacing what was there only if told it may.

        Args:
            token: The assistant's bearer token.
            path: Where to save, relative to the base.
            content: The file's bytes.
            mayReplace: Whether a file already at the path is replaced.

        Returns:
            The stored path, byte count and SHA-256 digest.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without ``files:write``
                or for a place that is the server's own, 400 for a path
                that escapes the base, 409 when the target is a directory,
                412 when a file is there and ``mayReplace`` is false.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> stored = await core.file_write(token, "gemini/a.md", b"hello")  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send(
            "PUT", _filesPath_build(path), token, content=content, isCreateOnly=not mayReplace
        )
        return _answer_parse(FileStoredResponse, response)

    async def ticket_create(
        self, token: str, path: str, method: str, mayReplace: bool = False
    ) -> FileTicketIssued:
        """Ask for a one-use ticket to send or fetch one file without a token.

        Args:
            token: The assistant's bearer token.
            path: The file, relative to the base.
            method: ``PUT`` to send it, ``GET`` to fetch it.
            mayReplace: For sending: whether a file already there is replaced.

        Returns:
            The ticket's secret and how long it lasts.

        Raises:
            CoreRefusal: 401 for a bad token, 403 without the scope the
                direction needs or for a place that is the server's own,
                404 for a ticket to fetch what is not there, 412 for one
                to send where a file is and ``mayReplace`` is false.
            CoreUnreachable: When the main server cannot be asked.

        Example:
            >>> ticket = await core.ticket_create(token, "gemini/a.png", "PUT")  # doctest: +SKIP
        """
        response: httpx.Response = await self._request_send(
            "POST",
            "/tickets",
            token,
            body={"path": path, "method": method, "overwrite": mayReplace},
        )
        return _answer_parse(FileTicketIssued, response)

    async def client_close(self) -> None:
        """Close the connection pool.

        Example:
            >>> await core.client_close()  # doctest: +SKIP
        """
        await self._client.aclose()


def _filesPath_build(path: str) -> str:
    """Build the back-door route for a path among the saved files.

    Args:
        path: The path, relative to the base; empty for the top.

    Returns:
        The route, each part of the path escaped.
    """
    parts: list[str] = [quote(part, safe="") for part in path.split("/") if part]
    return "/files" + "".join(f"/{part}" for part in parts)


def _reason_read(response: httpx.Response) -> str:
    """Take the main server's explanation out of an error answer.

    Args:
        response: An answer with an error status.

    Returns:
        The ``detail`` text when the answer has one, else a plain
        sentence naming the status.
    """
    try:
        detail: object = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    return f"The room refused the request (status {response.status_code})."


def _answer_parse(model: type[ModelT], response: httpx.Response) -> ModelT:
    """Validate a successful answer into its model.

    Args:
        model: The model the route answers with.
        response: The answer.

    Returns:
        The validated model.

    Raises:
        CoreUnreachable: When the body is not what the route promises,
            which means something other than the main server answered.
    """
    try:
        return model.model_validate_json(response.content)
    except ValidationError as error:
        raise CoreUnreachable(
            "The room gave an answer the connector does not understand."
        ) from error
