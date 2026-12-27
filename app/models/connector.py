"""Wire models of the routes the MCP connector calls on the main server.

The connector process does its work through three routes under
``/connector``. These are their requests and answers. They are kept
apart from the pairing models because they are an internal contract
between two processes of the same installation, not something a client
outside it ever sees. Field names on the wire are snake_case, as in the
OAuth routes beside them; in Python they are lowerCamelCase.

Key components:
    - ConnectorGrant: who a token is, as the connector is told.
    - MessagePage: a bounded page of the room, with its cursor's fate.
    - ConnectorPost: one line to post.

Typical usage:
    page = MessagePage(messages=[], hasMore=False, cursorKnown=True)
    page.model_dump(by_alias=True)

Dependencies:
    Pydantic v2 and the message model. No I/O.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.models.message import Message

CONTENT_MAX_LENGTH: int = 4000


class ConnectorGrant(BaseModel):
    """What the main server tells the connector about a token.

    Attributes:
        agent: Author name the grant posts under.
        scopes: What the grant may do.
        clientId: The registered client the grant was given to.
        resource: The resource the token was issued for.
        expiresAt: Epoch seconds at which the access token stops working.

    Example:
        >>> grant = ConnectorGrant(
        ...     agent="gemini", scopes=["messages:read"], clientId="mcp_1",
        ...     resource="https://m.org/mcp", expiresAt=9,
        ... )
        >>> grant.model_dump(by_alias=True)["client_id"]
        'mcp_1'
    """

    model_config = ConfigDict(populate_by_name=True)

    agent: str
    scopes: list[str]
    clientId: str = Field(alias="client_id")
    resource: str
    expiresAt: int = Field(alias="expires_at")


class MessagePage(BaseModel):
    """A bounded page of the room, oldest first.

    Attributes:
        messages: The messages of this page.
        hasMore: Whether more messages follow the last one here.
        cursorKnown: False when ``after_id`` named a message the room no
            longer holds, as after a server restart; the page then starts
            from the oldest message there is.

    Example:
        >>> MessagePage(messages=[], hasMore=False, cursorKnown=True).model_dump(by_alias=True)
        {'messages': [], 'has_more': False, 'cursor_known': True}
    """

    model_config = ConfigDict(populate_by_name=True)

    messages: list[Message]
    hasMore: bool = Field(alias="has_more")
    cursorKnown: bool = Field(alias="cursor_known")


class ConnectorPost(BaseModel):
    """One line for the room. It names no author: the grant does.

    Attributes:
        content: The text, without the room's marker, which the server adds.
        room: The room to post in; the main room when left out, which is
            what a connector from before rooms had names sends.

    Example:
        >>> ConnectorPost(content="gemini here").room
        'main'
    """

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=CONTENT_MAX_LENGTH)
    room: str = Field(default="main", min_length=1, max_length=64)
