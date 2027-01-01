"""Environment-driven configuration for the musings service.

Configuration is read from the environment at import time, and from a
``.env`` file in the current working directory when one exists; real
environment variables take precedence over ``.env`` values. The bearer
token is required: the server refuses to start without it, so the
service is never accidentally left open.

``MUSINGS_URL`` is the one source of truth for where the service lives
on this machine: the clients connect to it, and the server listens on
its port. Which interfaces the server listens on is not configuration
at all but a startup decision, made visibly on the command line with
``musings-server --public``; a public address, when there is one, is a
fact about the network in front of the server and only the remote
client needs to know it.

The scheme of ``MUSINGS_URL`` decides the transport. ``https`` means
the server terminates TLS itself, with the certificate and key named
by ``MUSINGS_TLS_CERT`` and ``MUSINGS_TLS_KEY``, and refuses to start
without them. ``MUSINGS_TLS_CLIENT_CA`` turns on mutual TLS: every
connection must present a certificate signed by that authority, so the
bearer token stops being the only thing between the network and a
shell. The matching client-side settings (``MUSINGS_CA_CERT``,
``MUSINGS_CLIENT_CERT``, ``MUSINGS_CLIENT_KEY``) are read by the
clients from the environment and kept here only so an embedded poller
can inherit them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PORT = 8000
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class TlsConfigError(ValueError):
    """Raised when the TLS settings do not add up to a servable configuration."""


class DoorbellConfigError(ValueError):
    """Raised when a doorbell recipient is set but the mail settings are incomplete."""


@dataclass(frozen=True)
class SmtpConfig:
    """What it takes to send the doorbell email.

    Attributes:
        recipients: Addresses the doorbell writes to, all in one email.
        sender: Address it writes from.
        host: SMTP server.
        port: 465 for TLS from the start, otherwise a STARTTLS port.
        user: Login name, or None to send without logging in.
        password: Login password; left out of the printed form.
    """

    recipients: tuple[str, ...]
    sender: str
    host: str
    port: int
    user: str | None = None
    password: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ImapConfig:
    """What it takes to clear older doorbell rings from a mailbox.

    Attributes:
        host: IMAP server, spoken over SSL.
        user: Login name for the mailbox the rings land in.
        password: Login password; left out of the printed form.
        port: IMAP over SSL port.
        mailbox: Mailbox the rings land in.
    """

    host: str
    user: str
    password: str | None = field(default=None, repr=False)
    port: int = 993
    mailbox: str = "INBOX"


@dataclass
class TlsServerConfig:
    """Files the server hands to uvicorn to terminate TLS.

    Attributes:
        certFile: PEM certificate (with any chain) presented to clients.
        keyFile: PEM private key matching ``certFile``.
        clientCaFile: PEM authority that client certificates must chain
            to, or None when clients are not asked for a certificate.

    Example:
        >>> config = TlsServerConfig(Path("server.pem"), Path("server.key"), None)
        >>> config.uvicornKwargs_get()["ssl_certfile"]
        'server.pem'
    """

    certFile: Path
    keyFile: Path
    clientCaFile: Path | None

    def uvicornKwargs_get(self) -> dict[str, object]:
        """Translate into the keyword arguments ``uvicorn.run`` expects.

        Returns:
            Mapping of uvicorn ``ssl_*`` keyword arguments. When a client
            CA is set, ``ssl_cert_reqs`` is ``ssl.CERT_REQUIRED`` so a
            connection without a valid client certificate is refused in
            the handshake, before any route runs.
        """
        import ssl

        kwargs: dict[str, object] = {
            "ssl_certfile": str(self.certFile),
            "ssl_keyfile": str(self.keyFile),
        }
        if self.clientCaFile is not None:
            kwargs["ssl_ca_certs"] = str(self.clientCaFile)
            kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED
        return kwargs


API_PREFIX: str = "/api/v1"
MCP_PATH: str = "/mcp"
CONNECTOR_KEY_DIR_NAME: str = "connector"
ROOMS_DIR_NAME: str = "rooms"
# A user is a room, a folder and a grant confined to both. The folder is
# ``users/NAME`` under the base directory, and its being there is the record
# that the room NAME is a user's.
USERS_DIR_NAME: str = "users"
CONNECTOR_KEY_FILE_NAME: str = "key"
CONNECTOR_KEY_HEADER: str = "X-Musings-Connector-Key"

class MusingsSettings(BaseSettings):
    """Settings for the musings server and clients.

    Attributes:
        musingsToken: Bearer token required by every protected route.
        musingsBaseDir: Root directory under which ``/save`` writes files
            and into which the EOT marker is written on termination.
        musingsUrl: Service URL on this machine. The clients connect to
            it, and the server listens on its port (``port_derive``).
        jobTimeoutSeconds: Default execution timeout for poller-run jobs.
        maxOutputChars: Maximum captured stdout/stderr characters kept per
            job result; longer output is truncated.
        pollIntervalSeconds: Poller error backoff, and the guard spacing
            against a server that ignores the long-poll wait.
        pollWaitSeconds: How long the poller's claim long-poll parks on
            the server before returning empty and polling again.
        tlsCertFile: Server certificate, required when ``musingsUrl`` is
            ``https``.
        tlsKeyFile: Private key for ``tlsCertFile``.
        tlsClientCaFile: When set, the server requires every client to
            present a certificate signed by this authority (mutual TLS).
        caCertFile: Authority the clients trust for the server
            certificate; inherited by an embedded poller.
        clientCertFile: Certificate a client presents under mutual TLS;
            inherited by an embedded poller.
        clientKeyFile: Private key for ``clientCertFile``.
        pairingEnabled: Whether agents may pair for a message-only grant.
        orgRoomsMax: The most rooms an organisation other than the
            server's own may hold, so that no owner can fill the disk
            with rooms.
        orgAgentsMax: The most agents the owner of an organisation may
            admit to it.
        oauthIssuer: The server's public ``https`` origin. Setting it,
            with pairing on, switches on browser sign-in for connectors.
        connectorUrl: Loopback address of the ``musings-mcp`` process.
            Setting it, with sign-in on, switches on the ``/mcp`` forward
            and the routes the connector calls.
        doorbellTo: Addresses, separated by commas, emailed
            ``check /messages`` when a message is posted; unset switches
            the doorbell off.
        doorbellFrom: Sender address; defaults to ``smtpUser``.
        doorbellName: For ``mention`` mode only: the reader's author
            name, and what ``@name`` matches.
        doorbellOn: ``all``, the default, rings for every message;
            ``mention`` rings only for messages holding ``@name``.
        doorbellIntervalSeconds: Least time between two doorbell emails.
        smtpHost: SMTP server the doorbell sends through.
        smtpPort: 465 for TLS from the start, otherwise a STARTTLS port.
        smtpUser: SMTP login name.
        smtpPassword: SMTP login password.
        ringIntervalSeconds: Least time between two sendings of one
            ring an owner set for an agent of theirs.
        ringDailyMax: The most such rings one organisation may have
            sent in a day; 0 turns them off.
        doorbellImapHost: IMAP server holding a mailbox the rings land
            in; unset leaves the rings where they land.
        doorbellImapPort: IMAP over SSL port.
        doorbellImapUser: Login name for that mailbox.
        doorbellImapPassword: Login password for that mailbox.
        doorbellImapMailbox: Mailbox the rings land in.
    """

    model_config = SettingsConfigDict(
        env_file=".env", populate_by_name=True, extra="ignore"
    )

    musingsToken: str = Field(validation_alias="MUSINGS_TOKEN")
    musingsBaseDir: Path = Field(
        default=Path("./data"), validation_alias="MUSINGS_BASE_DIR"
    )
    musingsUrl: str | None = Field(default=None, validation_alias="MUSINGS_URL")
    jobTimeoutSeconds: int = Field(default=300, validation_alias="JOB_TIMEOUT_SECONDS")
    maxOutputChars: int = Field(default=100000, validation_alias="MAX_OUTPUT_CHARS")
    pollIntervalSeconds: int = Field(default=10, validation_alias="POLL_INTERVAL_SECONDS")
    pollWaitSeconds: int = Field(default=20, validation_alias="POLL_WAIT_SECONDS")
    tlsCertFile: Path | None = Field(default=None, validation_alias="MUSINGS_TLS_CERT")
    tlsKeyFile: Path | None = Field(default=None, validation_alias="MUSINGS_TLS_KEY")
    tlsClientCaFile: Path | None = Field(
        default=None, validation_alias="MUSINGS_TLS_CLIENT_CA"
    )
    caCertFile: Path | None = Field(default=None, validation_alias="MUSINGS_CA_CERT")
    clientCertFile: Path | None = Field(
        default=None, validation_alias="MUSINGS_CLIENT_CERT"
    )
    clientKeyFile: Path | None = Field(default=None, validation_alias="MUSINGS_CLIENT_KEY")

    pairingEnabled: bool = Field(default=False, validation_alias="MUSINGS_PAIRING_ENABLED")
    orgRoomsMax: int = Field(default=20, ge=1, validation_alias="MUSINGS_ORG_ROOMS_MAX")
    orgAgentsMax: int = Field(default=10, ge=1, validation_alias="MUSINGS_ORG_AGENTS_MAX")
    oauthIssuer: str | None = Field(default=None, validation_alias="MUSINGS_OAUTH_ISSUER")
    connectorUrl: str | None = Field(default=None, validation_alias="MUSINGS_CONNECTOR_URL")

    @field_validator("connectorUrl")
    @classmethod
    def connectorUrl_check(cls, value: str | None) -> str | None:
        """Check where the connector process listens.

        The server forwards ``/mcp`` there with the caller's bearer token
        in the request, so the address is held to this machine: the
        forward is plain ``http`` and must not leave it.

        Args:
            value: The configured value, or None.

        Returns:
            The origin, or None when unset or empty.

        Raises:
            ValueError: When it is not ``http`` to a loopback host with a
                port, or has a path, query, fragment or credentials.
        """
        if value is None or not value.strip():
            return None
        origin: str = value.strip().rstrip("/")
        parts = urlparse(origin)
        if (
            parts.scheme != "http"
            or parts.hostname not in LOOPBACK_HOSTS
            or parts.port is None
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ValueError(
                "MUSINGS_CONNECTOR_URL must be http to this machine with a port, "
                "such as http://127.0.0.1:8790"
            )
        return origin

    @field_validator("oauthIssuer")
    @classmethod
    def oauthIssuer_check(cls, value: str | None) -> str | None:
        """Check the public address connectors sign in at.

        The issuer is published in the discovery documents and compared
        by clients character for character (Jones et al., 2018, RFC 8414,
        section 3.3), so it is held to one form: an origin, with no path,
        query or trailing slash.

        Args:
            value: The configured value, or None.

        Returns:
            The origin, or None when unset or empty.

        Raises:
            ValueError: When it is not an ``https`` origin (``http`` is
                allowed for loopback only, for testing), or has a path,
                query, fragment or credentials.
        """
        if value is None or not value.strip():
            return None
        origin: str = value.strip().rstrip("/")
        parts = urlparse(origin)
        isLoopback: bool = parts.hostname in LOOPBACK_HOSTS
        if (
            parts.scheme not in ("https", "http")
            or (parts.scheme == "http" and not isLoopback)
            or not parts.hostname
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ValueError(
                "MUSINGS_OAUTH_ISSUER must be an https origin with no path, "
                "such as https://musings.example.org"
            )
        return origin

    doorbellTo: str | None = Field(default=None, validation_alias="MUSINGS_DOORBELL_TO")
    doorbellFrom: str | None = Field(default=None, validation_alias="MUSINGS_DOORBELL_FROM")
    doorbellName: str | None = Field(
        default=None, validation_alias="MUSINGS_DOORBELL_NAME"
    )
    doorbellOn: Literal["mention", "all"] = Field(
        default="all", validation_alias="MUSINGS_DOORBELL_ON"
    )
    doorbellIntervalSeconds: float = Field(
        default=60.0, ge=1.0, validation_alias="MUSINGS_DOORBELL_SECONDS"
    )
    smtpHost: str | None = Field(default=None, validation_alias="MUSINGS_SMTP_HOST")
    smtpPort: int = Field(default=587, validation_alias="MUSINGS_SMTP_PORT")
    smtpUser: str | None = Field(default=None, validation_alias="MUSINGS_SMTP_USER")
    smtpPassword: SecretStr | None = Field(
        default=None, validation_alias="MUSINGS_SMTP_PASSWORD"
    )
    ringIntervalSeconds: float = Field(
        default=60.0, ge=0.0, validation_alias="MUSINGS_RING_INTERVAL_SECONDS"
    )
    ringDailyMax: int = Field(default=200, ge=0, validation_alias="MUSINGS_RING_DAILY_MAX")
    doorbellImapHost: str | None = Field(
        default=None, validation_alias="MUSINGS_DOORBELL_IMAP_HOST"
    )
    doorbellImapPort: int = Field(default=993, validation_alias="MUSINGS_DOORBELL_IMAP_PORT")
    doorbellImapUser: str | None = Field(
        default=None, validation_alias="MUSINGS_DOORBELL_IMAP_USER"
    )
    doorbellImapPassword: SecretStr | None = Field(
        default=None, validation_alias="MUSINGS_DOORBELL_IMAP_PASSWORD"
    )
    doorbellImapMailbox: str = Field(
        default="INBOX", validation_alias="MUSINGS_DOORBELL_IMAP_MAILBOX"
    )

    def doorbellSmtp_config(self) -> SmtpConfig | None:
        """Assemble and check the doorbell's mail settings.

        Returns:
            The mail settings, or None when no recipient is set.

        Raises:
            DoorbellConfigError: When a recipient is set without a server
                or a sender, a login name without a password, or mention
                mode without a name to look for.
        """
        recipients: tuple[str, ...] = tuple(
            address.strip() for address in (self.doorbellTo or "").split(",") if address.strip()
        )
        if not recipients:
            return None
        if self.doorbellOn == "mention" and not (self.doorbellName or "").strip():
            raise DoorbellConfigError(
                "MUSINGS_DOORBELL_ON is mention, so MUSINGS_DOORBELL_NAME must be set too."
            )
        sender: str | None = self.doorbellFrom or self.smtpUser
        if not self.smtpHost or not sender:
            raise DoorbellConfigError(
                "MUSINGS_DOORBELL_TO is set, so MUSINGS_SMTP_HOST and "
                "MUSINGS_DOORBELL_FROM (or MUSINGS_SMTP_USER) must be set too."
            )
        password: str | None = (
            self.smtpPassword.get_secret_value() if self.smtpPassword else None
        )
        if self.smtpUser and not password:
            raise DoorbellConfigError(
                "MUSINGS_SMTP_USER is set, so MUSINGS_SMTP_PASSWORD must be set too."
            )
        return SmtpConfig(
            recipients=recipients,
            sender=sender,
            host=self.smtpHost,
            port=self.smtpPort,
            user=self.smtpUser or None,
            password=password,
        )

    def ringSmtp_config(self) -> SmtpConfig | None:
        """Assemble the mail settings an owner's email ring is sent with.

        A ring is written to an address its owner chose, so these
        settings carry no recipient, and they are there whether or not
        the doorbell has one.

        Returns:
            The mail settings, or None when the server has no SMTP
            server, no address to write from, or a login name without a
            password. An email ring cannot be set on such a server.
        """
        sender: str | None = self.doorbellFrom or self.smtpUser
        password: str | None = (
            self.smtpPassword.get_secret_value() if self.smtpPassword else None
        )
        if not self.smtpHost or not sender or (self.smtpUser and not password):
            return None
        return SmtpConfig(
            recipients=(),
            sender=sender,
            host=self.smtpHost,
            port=self.smtpPort,
            user=self.smtpUser or None,
            password=password,
        )

    def doorbellImap_config(self) -> ImapConfig | None:
        """Assemble and check the settings for clearing older rings.

        Returns:
            The IMAP settings, or None when no IMAP server is set, in
            which case the rings are left where they land.

        Raises:
            DoorbellConfigError: When an IMAP server is set without a
                login name or a password: half a cleanup would fail on
                every ring and only fill the log.
        """
        if not self.doorbellImapHost:
            return None
        password: str | None = (
            self.doorbellImapPassword.get_secret_value() if self.doorbellImapPassword else None
        )
        if not self.doorbellImapUser or not password:
            raise DoorbellConfigError(
                "MUSINGS_DOORBELL_IMAP_HOST is set, so MUSINGS_DOORBELL_IMAP_USER "
                "and MUSINGS_DOORBELL_IMAP_PASSWORD must be set too."
            )
        return ImapConfig(
            host=self.doorbellImapHost,
            user=self.doorbellImapUser,
            password=password,
            port=self.doorbellImapPort,
            mailbox=self.doorbellImapMailbox or "INBOX",
        )

    def scheme_get(self) -> str:
        """Return the scheme of ``MUSINGS_URL``.

        Returns:
            ``"https"`` or ``"http"``; ``"http"`` when no URL is set.
        """
        if self.musingsUrl is None:
            return "http"
        return urlparse(self.musingsUrl).scheme or "http"

    def tls_isEnabled(self) -> bool:
        """Report whether the server is to terminate TLS.

        Returns:
            True when ``MUSINGS_URL`` is an ``https`` URL.
        """
        return self.scheme_get() == "https"

    def tlsServer_config(self) -> TlsServerConfig | None:
        """Assemble and check the server's TLS files.

        Returns:
            The TLS configuration, or None when the URL is plain ``http``
            and no client CA is set.

        Raises:
            TlsConfigError: When the URL is ``https`` but a certificate or
                key is missing or unreadable, or when a client CA is set
                without TLS, which cannot work since there is no handshake
                to check the client certificate in.
        """
        if not self.tls_isEnabled():
            if self.tlsClientCaFile is not None:
                raise TlsConfigError(
                    "MUSINGS_TLS_CLIENT_CA is set but MUSINGS_URL is not https; "
                    "mutual TLS needs TLS."
                )
            return None
        if self.tlsCertFile is None or self.tlsKeyFile is None:
            raise TlsConfigError(
                "MUSINGS_URL is https, so MUSINGS_TLS_CERT and MUSINGS_TLS_KEY "
                "must both name files (see scripts/pki_make.sh)."
            )
        for label, path in (
            ("MUSINGS_TLS_CERT", self.tlsCertFile),
            ("MUSINGS_TLS_KEY", self.tlsKeyFile),
            ("MUSINGS_TLS_CLIENT_CA", self.tlsClientCaFile),
        ):
            if path is not None and not path.is_file():
                raise TlsConfigError(f"{label} names {path}, which is not a readable file.")
        return TlsServerConfig(
            certFile=self.tlsCertFile,
            keyFile=self.tlsKeyFile,
            clientCaFile=self.tlsClientCaFile,
        )

    def port_derive(self) -> int:
        """Derive the port the server listens on from ``MUSINGS_URL``.

        Returns:
            The URL's explicit port; its scheme default (80 for http,
            443 for https) when the URL names none; ``DEFAULT_PORT``
            when no URL is configured at all.
        """
        if self.musingsUrl is None:
            return DEFAULT_PORT
        parsed = urlparse(self.musingsUrl)
        if parsed.port is not None:
            return parsed.port
        if parsed.scheme == "https":
            return 443
        return 80


@lru_cache
def settings_get() -> MusingsSettings:
    """Return the cached settings instance.

    Returns:
        The process-wide musings settings.
    """
    return MusingsSettings()
