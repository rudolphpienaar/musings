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

Typical usage:
    request = PairRequest(agent="dot", scopes=frozenset({"messages:read"}))
    answer = PairStarted(deviceCode=..., userCode=..., expiresIn=300, interval=3)
    answer.model_dump(by_alias=True)

Dependencies:
    Pydantic v2. No I/O.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Scope = Literal["messages:read", "messages:post"]

AGENT_PATTERN: str = r"^[a-z0-9][a-z0-9._-]{0,62}$"
USER_CODE_PATTERN: str = r"^[0-9A-F]{10}$"
SECRET_PATTERN: str = r"^[A-Za-z0-9_-]+$"
SECRET_MAX_LENGTH: int = 128


class PairRequest(BaseModel):
    """A device asks to be paired as a named agent.

    Attributes:
        agent: Author name the device will post under once approved.
        scopes: What it asks to do: read messages, post them, or both.

    Example:
        >>> PairRequest(agent="dot", scopes=["messages:read"]).agent
        'dot'
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    agent: str = Field(pattern=AGENT_PATTERN)
    scopes: frozenset[Scope] = Field(min_length=1, max_length=2)


class PairApproval(PairRequest):
    """The administrator approves one pending request.

    The agent and scopes are repeated on purpose: approval states who is
    being let in and for what, and must agree with what was asked.

    Attributes:
        userCode: The verification code the device displayed.

    Example:
        >>> PairApproval(agent="dot", scopes=["messages:read"], user_code="0A1B2C3D4E").userCode
        '0A1B2C3D4E'
    """

    userCode: str = Field(pattern=USER_CODE_PATTERN, alias="user_code")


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


class PairStatus(BaseModel):
    """A one-word outcome of an administrator's step.

    Attributes:
        status: ``approved`` or ``revoked``.

    Example:
        >>> PairStatus(status="approved").model_dump()
        {'status': 'approved'}
    """

    status: Literal["approved", "revoked"]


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
