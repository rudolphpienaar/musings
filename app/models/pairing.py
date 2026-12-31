"""Wire models for message-only device pairing.

Pairing gives an agent that must not hold the service token a narrow
credential of its own. These models are the requests and answers of the
``/oauth`` and ``/pairing`` routes. Their wire names are those of the
OAuth device grant (RFC 8628) and token answers (RFC 6749):
``device_code``, ``user_code``, ``access_token`` and the rest. In Python
the fields are lowerCamelCase like every other model here. The
``/oauth`` endpoints take form-encoded requests, so ``PairRequest``,
``PairPoll`` and ``PairRefresh`` check values read from a form.

Key components:
    - PairRequest: a device asks to be paired as an agent with scopes.
    - PairApproval: the administrator approves one pending request.
    - PairPoll: the device asks whether its request was approved.
    - PairRefresh: the device trades its renewal token for new tokens.
    - PairStarted: what a device gets back when it starts.
    - PairTokens: the tokens a paired device holds.
    - PairGrant: one grant as the administrator sees it.
    - PairStatus: a one-word outcome of an administrator's step.
    - OAuthError: the standard error answer of the ``/oauth`` endpoints.
    - ClientCreate, ClientInfo, ClientCreated: registering a connector.
    - ServerMetadata, ResourceMetadata: the two discovery documents.

Typical usage:
    request = PairRequest(agent="dot", scopes=frozenset({"messages:read"}))
    answer = PairStarted(deviceCode=..., userCode=..., expiresIn=300, interval=3)
    answer.model_dump(by_alias=True)

Dependencies:
    Pydantic v2. No I/O.
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

Scope = Literal[
    "messages:read", "messages:post", "rooms:manage", "files:read", "files:write", "server:admin"
]
# What a device may ask for, and an approval give: every scope but the administrator's.
AskScope = Literal["messages:read", "messages:post", "rooms:manage", "files:read", "files:write"]
# The scope of one who administers the server from a paired device: makes organisations,
# moves rooms, and admits agents anywhere. No device may ask for it and no approval gives
# it; the holder of the service token adds it to a grant that exists.
ADMIN_SCOPE: Scope = "server:admin"
# What the owner of an organisation may give an agent it admits, and no more.
AGENT_SCOPES: tuple[Scope, ...] = ("messages:read", "messages:post")
AGENT_FILE_SCOPES: tuple[Scope, ...] = ("files:read", "files:write")

AGENT_PATTERN: str = r"^[a-z0-9][a-z0-9._-]{0,62}$"
# A user's name is an agent's name with no dot in it, so that it can follow
# ``/spark/`` in the address of the web client without being taken for one of
# the page's files.
USER_PATTERN: str = r"^[a-z0-9][a-z0-9_-]{0,62}$"
USER_CODE_PATTERN: str = r"^[0-9A-F]{10}$"
SECRET_PATTERN: str = r"^[A-Za-z0-9_-]+$"
SECRET_MAX_LENGTH: int = 128
REDIRECT_MAX_LENGTH: int = 512
REDIRECT_MAX_COUNT: int = 5
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
ALL_SCOPES: tuple[Scope, ...] = (
    "messages:read",
    "messages:post",
    "rooms:manage",
    "files:read",
    "files:write",
)
# What a connector's sign-in may carry. A connector has no tool that manages
# a room or reads a file, so the scopes that let a grant do so are not offered
# to one, and a connector that asks for every scope it is told of asks for no
# more than before.
CONNECTOR_SCOPES: tuple[Scope, ...] = (
    "messages:read",
    "messages:post",
    "files:read",
    "files:write",
)


def redirectUri_check(value: str) -> str:
    """Check an address a sign-in may return to.

    Args:
        value: The redirect address as given.

    Returns:
        The same address, unchanged: it is later compared character for
        character with what a client sends.

    Raises:
        ValueError: When it is not an absolute ``https`` address (``http``
            is allowed for loopback only), carries a fragment or
            credentials, or is longer than ``REDIRECT_MAX_LENGTH``.

    Example:
        >>> redirectUri_check("https://example.org/oauth/callback")
        'https://example.org/oauth/callback'
    """
    parts = urlsplit(value)
    isLoopback: bool = parts.hostname in LOOPBACK_HOSTS
    if (
        len(value) > REDIRECT_MAX_LENGTH
        or parts.scheme not in ("https", "http")
        or (parts.scheme == "http" and not isLoopback)
        or not parts.hostname
        or parts.fragment
        or parts.username
        or parts.password
    ):
        raise ValueError("A redirect address must be an absolute https URL with no fragment.")
    return value


class PairRequest(BaseModel):
    """A device asks to be paired as a named agent.

    Attributes:
        agent: Author name the device will post under once approved.
        scopes: What it asks to do: read messages, post them, manage
            rooms, read files, write files, or any of these together.

    Example:
        >>> PairRequest(agent="dot", scopes=["messages:read"]).agent
        'dot'
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    agent: str = Field(pattern=AGENT_PATTERN)
    scopes: frozenset[AskScope] = Field(min_length=1, max_length=len(ALL_SCOPES))


class PairApproval(PairRequest):
    """The administrator approves one pending request.

    The agent and scopes are repeated on purpose: approval states who is
    being let in and for what, and must agree with what was asked.

    Attributes:
        userCode: The verification code the device displayed.
        home: Make the agent a user: give it a room and a folder of its
            own name, and confine the grant to them.
        admin: Let the device administer the server: its grant carries
            ``server:admin`` beside the scopes approved. Not with ``home``.

    Example:
        >>> PairApproval(agent="dot", scopes=["messages:read"], user_code="0A1B2C3D4E").userCode
        '0A1B2C3D4E'
    """

    userCode: str = Field(pattern=USER_CODE_PATTERN, alias="user_code")
    home: bool = False
    admin: bool = False


class PairPoll(BaseModel):
    """The device asks whether its request has been approved.

    Attributes:
        deviceCode: The secret only the starting device holds.

    Example:
        >>> PairPoll(device_code="a" * 43).deviceCode == "a" * 43
        True
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    deviceCode: str = Field(
        min_length=43, max_length=43, pattern=SECRET_PATTERN, alias="device_code"
    )


class PairRefresh(BaseModel):
    """The device trades its renewal token for a new pair of tokens.

    Attributes:
        refreshToken: The renewal token from the last token answer.

    Example:
        >>> PairRefresh(refresh_token="rfr_abcdefgh").refreshToken
        'rfr_abcdefgh'
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    refreshToken: str = Field(
        min_length=8, max_length=SECRET_MAX_LENGTH, pattern=SECRET_PATTERN, alias="refresh_token"
    )


class PairStarted(BaseModel):
    """What a device gets back when it starts a pairing.

    Attributes:
        deviceCode: Secret the device keeps and polls with.
        userCode: Code the device shows a person, who approves it.
        verificationUri: Where a person is told how approval is given.
        expiresIn: Seconds until the request lapses unapproved.
        interval: Least seconds between two polls.

    Example:
        >>> started = PairStarted(
        ...     deviceCode="d", userCode="U", verificationUri="https://h/api/v1/oauth/device",
        ...     expiresIn=300, interval=3,
        ... )
        >>> sorted(started.model_dump(by_alias=True))
        ['device_code', 'expires_in', 'interval', 'user_code', 'verification_uri']
    """

    model_config = ConfigDict(populate_by_name=True)

    deviceCode: str = Field(serialization_alias="device_code")
    userCode: str = Field(serialization_alias="user_code")
    verificationUri: str = Field(serialization_alias="verification_uri")
    expiresIn: int = Field(serialization_alias="expires_in")
    interval: int


class PairTokens(BaseModel):
    """The tokens a paired device holds.

    Attributes:
        accessToken: Bearer token for ``GET`` and ``POST /messages``.
        tokenType: Always ``Bearer``.
        expiresIn: Seconds the access token lasts.
        refreshToken: Renewal token, good for one use, that buys the next
            pair of tokens without a new approval.
        refreshExpiresIn: Seconds the renewal token lasts if unused.
        scope: The granted scopes, space separated.
        agent: The author name the server stamps on this device's posts.
        grantId: Public handle of the grant, used to revoke it.

    Example:
        >>> tokens = PairTokens(
        ...     accessToken="msg_a", expiresIn=3600, refreshToken="rfr_b",
        ...     refreshExpiresIn=86400, scope="messages:read", agent="dot", grantId="g1",
        ... )
        >>> tokens.model_dump(by_alias=True)["token_type"]
        'Bearer'
    """

    model_config = ConfigDict(populate_by_name=True)

    accessToken: str = Field(serialization_alias="access_token")
    tokenType: Literal["Bearer"] = Field(default="Bearer", serialization_alias="token_type")
    expiresIn: int = Field(serialization_alias="expires_in")
    refreshToken: str = Field(serialization_alias="refresh_token")
    refreshExpiresIn: int = Field(serialization_alias="refresh_expires_in")
    scope: str
    agent: str
    grantId: str = Field(serialization_alias="grant_id")


class PairGrant(BaseModel):
    """One grant as the administrator sees it: no digests, no tokens.

    Attributes:
        grantId: Public handle, used to revoke the grant.
        agent: Author name stamped on the agent's posts.
        scopes: What the agent may do.
        renewableUntil: Epoch seconds at which the grant lapses unless
            its device renews before then.
        clientId: The registered client the grant was given to, or None
            for a paired device.
        resource: The resource the grant's tokens are for, or None for a
            paired device.
        home: The organisation the grant is confined to, or None for a
            grant that sees the whole server.
        rooms: The rooms an admitted agent is held to, or None.
        admittedBy: Who admitted the agent, for one an owner admitted.

    Example:
        >>> grant = PairGrant(grantId="g1", agent="dot", scopes=["messages:read"], renewableUntil=9.0)
        >>> grant.model_dump(by_alias=True)["grant_id"]
        'g1'
    """

    model_config = ConfigDict(populate_by_name=True)

    grantId: str = Field(serialization_alias="grant_id")
    agent: str
    scopes: list[str]
    renewableUntil: float = Field(serialization_alias="renewable_until")
    clientId: str | None = Field(default=None, serialization_alias="client_id")
    resource: str | None = None
    home: str | None = None
    rooms: list[str] | None = None
    admittedBy: str | None = Field(default=None, serialization_alias="admitted_by")


class PairPending(BaseModel):
    """One request waiting for approval, as the administrator sees it.

    This is the administrator's own view of what is being asked, so that
    an approval does not rest on a command line the asker sent.

    Attributes:
        userCode: The verification code to approve or deny.
        agent: The name asked for.
        scopes: What it asks to do, sorted.
        wantsHome: Whether it asked to be a user, confined to a room and
            folder of its own name. It can then be approved no other way.
        kind: ``device`` for a device or browser pairing, ``connector``
            for a connector's sign-in.
        address: The network address the request came from.
        expiresIn: Seconds until the request lapses.
        isApproved: Whether it is approved already and waits only to be
            collected.

    Example:
        >>> pending = PairPending(
        ...     userCode="0A1B2C3D4E", agent="reza", scopes=["messages:read"], wantsHome=True,
        ...     kind="device", address="203.0.113.7", expiresIn=540, isApproved=False,
        ... )
        >>> pending.model_dump(by_alias=True)["wants_home"]
        True
    """

    model_config = ConfigDict(populate_by_name=True)

    userCode: str = Field(serialization_alias="user_code")
    agent: str
    scopes: list[str]
    wantsHome: bool = Field(serialization_alias="wants_home")
    kind: Literal["device", "connector"]
    address: str
    expiresIn: int = Field(serialization_alias="expires_in")
    isApproved: bool = Field(serialization_alias="approved")


class GrantWidening(BaseModel):
    """Scopes the administrator adds to a grant that already exists.

    Attributes:
        add: The scopes to add; those the grant already has are no error.

    Example:
        >>> GrantWidening(add=["files:read", "files:write"]).add == {"files:read", "files:write"}
        True
    """

    model_config = ConfigDict(extra="forbid")

    add: frozenset[Scope] = Field(min_length=1, max_length=len(ALL_SCOPES) + 1)


class UserKnown(BaseModel):
    """Whether there is a user of a name; all that is said without a token.

    Attributes:
        name: The name asked about.
        exists: True if a user of that name has been made.

    Example:
        >>> UserKnown(name="reza", exists=False).exists
        False
    """

    name: str
    exists: bool


class PairStatus(BaseModel):
    """A one-word outcome of an administrator's step.

    Attributes:
        status: ``approved``, ``denied``, ``revoked`` or ``removed``.

    Example:
        >>> PairStatus(status="approved").model_dump()
        {'status': 'approved'}
    """

    status: Literal["approved", "denied", "revoked", "removed"]


class PairDenial(BaseModel):
    """The administrator refuses one pending request.

    Attributes:
        userCode: The verification code the device or sign-in page displayed.

    Example:
        >>> PairDenial(user_code="0A1B2C3D4E").userCode
        '0A1B2C3D4E'
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    userCode: str = Field(pattern=USER_CODE_PATTERN, alias="user_code")


class ClientCreate(BaseModel):
    """The administrator registers a connector as an OAuth client.

    Attributes:
        agent: Author name a grant to this client will post under.
        redirectUris: The exact addresses its sign-in may return to.
        isPublic: True for a client that cannot keep a secret; it then
            gets none and relies on PKCE alone.

    Example:
        >>> made = ClientCreate(agent="gemini", redirect_uris=["https://example.org/cb"])
        >>> made.isPublic
        False
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    agent: str = Field(pattern=AGENT_PATTERN)
    redirectUris: list[str] = Field(
        min_length=1, max_length=REDIRECT_MAX_COUNT, alias="redirect_uris"
    )
    isPublic: bool = Field(default=False, alias="public")

    @field_validator("redirectUris")
    @classmethod
    def redirectUris_check(cls, value: list[str]) -> list[str]:
        """Check every redirect address.

        Args:
            value: The addresses as given.

        Returns:
            The same addresses.

        Raises:
            ValueError: When one is not an acceptable redirect address.
        """
        return [redirectUri_check(item) for item in value]


class ClientInfo(BaseModel):
    """One registered client as the administrator sees it: no secret, no digest.

    Attributes:
        clientId: Public identifier the client presents.
        agent: Author name a grant to this client posts under.
        redirectUris: The exact addresses its sign-in may return to.
        isPublic: Whether the client has no secret.
        createdAt: Epoch seconds of registration.

    Example:
        >>> info = ClientInfo(clientId="mcp_1", agent="gemini", redirectUris=[], isPublic=True, createdAt=0.0)
        >>> sorted(info.model_dump(by_alias=True))
        ['agent', 'client_id', 'created_at', 'public', 'redirect_uris']
    """

    model_config = ConfigDict(populate_by_name=True)

    clientId: str = Field(serialization_alias="client_id")
    agent: str
    redirectUris: list[str] = Field(serialization_alias="redirect_uris")
    isPublic: bool = Field(serialization_alias="public")
    createdAt: float = Field(serialization_alias="created_at")


class ClientCreated(ClientInfo):
    """A new registration, with the secret that is shown this once.

    Attributes:
        clientSecret: The client secret, or None for a public client.

    Example:
        >>> made = ClientCreated(
        ...     clientId="mcp_1", agent="gemini", redirectUris=[], isPublic=False,
        ...     createdAt=0.0, clientSecret="mcs_x",
        ... )
        >>> made.model_dump(by_alias=True)["client_secret"]
        'mcs_x'
    """

    clientSecret: str | None = Field(default=None, serialization_alias="client_secret")


class ServerMetadata(BaseModel):
    """Authorization server metadata (Jones et al., 2018, RFC 8414, section 2).

    Attributes:
        issuer: The server's identifier, an ``https`` origin.
        authorizationEndpoint: Where a browser sign-in starts.
        tokenEndpoint: Where codes and renewal tokens are exchanged.
        deviceAuthorizationEndpoint: Where a device pairing starts (RFC 8628, section 4).
        responseTypesSupported: Only ``code``.
        grantTypesSupported: Authorization code, refresh and device code.
        codeChallengeMethodsSupported: Only ``S256``.
        tokenEndpointAuthMethodsSupported: How a client proves itself.
        scopesSupported: The scopes a grant may carry.
        issParameterSupported: The redirect carries ``iss`` (RFC 9207).

    Example:
        >>> ServerMetadata(
        ...     issuer="https://m.org", authorizationEndpoint="a", tokenEndpoint="t",
        ...     deviceAuthorizationEndpoint="d",
        ... ).model_dump(by_alias=True)["code_challenge_methods_supported"]
        ['S256']
    """

    model_config = ConfigDict(populate_by_name=True)

    issuer: str
    authorizationEndpoint: str = Field(serialization_alias="authorization_endpoint")
    tokenEndpoint: str = Field(serialization_alias="token_endpoint")
    deviceAuthorizationEndpoint: str = Field(serialization_alias="device_authorization_endpoint")
    responseTypesSupported: list[str] = Field(
        default=["code"], serialization_alias="response_types_supported"
    )
    grantTypesSupported: list[str] = Field(
        default=[
            "authorization_code",
            "refresh_token",
            "urn:ietf:params:oauth:grant-type:device_code",
        ],
        serialization_alias="grant_types_supported",
    )
    codeChallengeMethodsSupported: list[str] = Field(
        default=["S256"], serialization_alias="code_challenge_methods_supported"
    )
    tokenEndpointAuthMethodsSupported: list[str] = Field(
        default=["client_secret_basic", "client_secret_post", "none"],
        serialization_alias="token_endpoint_auth_methods_supported",
    )
    scopesSupported: list[str] = Field(
        default=list(CONNECTOR_SCOPES), serialization_alias="scopes_supported"
    )
    issParameterSupported: bool = Field(
        default=True, serialization_alias="authorization_response_iss_parameter_supported"
    )


class ResourceMetadata(BaseModel):
    """Protected resource metadata (Jones et al., 2025, RFC 9728, section 2).

    Attributes:
        resource: The protected resource's identifier, the connector's address.
        authorizationServers: The issuers whose tokens it accepts.
        scopesSupported: The scopes it understands.
        bearerMethodsSupported: Only the ``Authorization`` header.
        resourceName: A name a person can read.

    Example:
        >>> ResourceMetadata(
        ...     resource="https://m.org/mcp", authorizationServers=["https://m.org"],
        ... ).model_dump(by_alias=True)["bearer_methods_supported"]
        ['header']
    """

    model_config = ConfigDict(populate_by_name=True)

    resource: str
    authorizationServers: list[str] = Field(serialization_alias="authorization_servers")
    scopesSupported: list[str] = Field(
        default=list(CONNECTOR_SCOPES), serialization_alias="scopes_supported"
    )
    bearerMethodsSupported: list[str] = Field(
        default=["header"], serialization_alias="bearer_methods_supported"
    )
    resourceName: str = Field(default="musings room", serialization_alias="resource_name")


class OAuthError(BaseModel):
    """An error answer from an ``/oauth`` endpoint (RFC 6749, section 5.2).

    Attributes:
        error: The registered code, such as ``authorization_pending``,
            ``slow_down``, ``expired_token`` or ``invalid_grant``.
        errorDescription: A sentence for a person reading a log.

    Example:
        >>> OAuthError(error="slow_down", errorDescription="Poll slower.").model_dump(by_alias=True)
        {'error': 'slow_down', 'error_description': 'Poll slower.'}
    """

    model_config = ConfigDict(populate_by_name=True)

    error: str
    errorDescription: str = Field(serialization_alias="error_description")
