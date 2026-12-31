"""One-use tickets that let a file be sent or fetched without a bearer token.

An assistant that reaches the server through the MCP connector cannot
carry a picture in a tool call: the bytes would have to pass through
the model as text. It can usually run ``curl`` in a sandbox of its own,
but that sandbox holds no credential, and should hold none. A ticket
closes the gap. The assistant asks, with its grant, for a ticket to one
named path; the answer is a secret good for one request to that path,
for a few minutes. Whoever presents the secret may send, or fetch, that
one file and nothing else.

A browser has the same gap in another place. The page holds a grant,
but the browser's own downloader and its video player make their
requests without it, and they make several: a player asks for a film a
piece at a time, and a downloader asks again to resume. A link is a
ticket for them: it fetches one file, as often as asked, until it
lapses.

Key components:
    - FileTicket: one ticket: its path, its direction, who asked, when it lapses.
    - FileTickets: the tickets outstanding, in memory. ``ticket_redeem`` spends
      a ticket; ``link_read`` reads a link and leaves it standing.
    - TicketUnknownError: the secret names no live ticket of that direction.
    - TicketsFullError: too many tickets are outstanding.
    - file_tickets_get: the process-wide registry, as a FastAPI dependency.

Typical usage:
    secret = tickets.ticket_issue("gemini/harbor.png", "PUT", "gemini")
    ticket = tickets.ticket_redeem(secret, "PUT")

Dependencies:
    Standard library only. Tickets are kept in memory and die with the
    process; a ticket is short-lived by design, so nothing is lost.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Literal

TICKET_SECONDS: float = 600.0
# A link outlasts a ticket: a film is watched, and a large file fetched over a slow path, for longer than
# one request takes. Only a request's start is checked, so a transfer under way when the link lapses ends well.
LINK_SECONDS: float = 1800.0
TICKETS_MAX: int = 256
TICKET_BYTES: int = 32

TicketMethod = Literal["PUT", "GET", "LINK"]


class TicketUnknownError(Exception):
    """The secret names no live ticket of the direction asked for."""


class TicketsFullError(Exception):
    """Too many tickets are outstanding; one must lapse or be used first."""


@dataclass(frozen=True)
class FileTicket:
    """Leave to send or fetch one file, once.

    Attributes:
        path: The file, relative to the base directory.
        method: ``PUT`` to send it, ``GET`` to fetch it, each once;
            ``LINK`` to fetch it as often as asked until it lapses.
        agent: The agent whose grant asked for the ticket.
        expiresAt: Epoch seconds after which the ticket is dead.
        mayReplace: For a ticket to send: whether it may replace a file
            already at the path.

    Example:
        >>> FileTicket("gemini/a.png", "PUT", "gemini", 1.0).method
        'PUT'
    """

    path: str
    method: TicketMethod
    agent: str
    expiresAt: float
    mayReplace: bool = False


class FileTickets:
    """The tickets outstanding, keyed by a digest of their secret.

    Attributes:
        tickets: The live tickets by the SHA-256 of their secret, so a
            dump of memory holds nothing that can be presented.

    Example:
        >>> tickets = FileTickets()
        >>> secret = tickets.ticket_issue("gemini/a.png", "PUT", "gemini")
        >>> tickets.ticket_redeem(secret, "PUT").path
        'gemini/a.png'
    """

    def __init__(self) -> None:
        """Start with no tickets."""
        self.tickets: dict[str, FileTicket] = {}
        self._lock = threading.Lock()

    def ticket_issue(
        self,
        path: str,
        method: TicketMethod,
        agent: str,
        now: float | None = None,
        mayReplace: bool = False,
    ) -> str:
        """Issue a ticket for one path: for one request, or as a link for many.

        Args:
            path: The file, relative to the base directory. The caller
                has already checked that the agent may reach it.
            method: ``PUT`` to send it or ``GET`` to fetch it, once,
                within ``TICKET_SECONDS``; ``LINK`` to fetch it any
                number of times within ``LINK_SECONDS``.
            agent: The agent whose grant is asking.
            now: Current epoch seconds; the clock when left out.
            mayReplace: Whether a ticket to send may replace a file.

        Returns:
            The secret to present. It is not kept and cannot be shown again.

        Raises:
            TicketsFullError: When ``TICKETS_MAX`` tickets are outstanding.

        Example:
            >>> len(FileTickets().ticket_issue("a.txt", "GET", "dot")) > 40
            True
        """
        moment: float = time.time() if now is None else now
        with self._lock:
            self._stale_prune(moment)
            if len(self.tickets) >= TICKETS_MAX:
                raise TicketsFullError("Too many file tickets are outstanding; try again shortly.")
            secret: str = secrets.token_urlsafe(TICKET_BYTES)
            self.tickets[_secret_digest(secret)] = FileTicket(
                path=path,
                method=method,
                agent=agent,
                expiresAt=moment + (LINK_SECONDS if method == "LINK" else TICKET_SECONDS),
                mayReplace=mayReplace,
            )
            return secret

    def ticket_redeem(
        self, secret: str, method: TicketMethod, now: float | None = None
    ) -> FileTicket:
        """Use a ticket up and say what it allows.

        Args:
            secret: What ``ticket_issue`` returned.
            method: The direction of the request presenting it.
            now: Current epoch seconds; the clock when left out.

        Returns:
            The ticket, which is spent by this call.

        Raises:
            TicketUnknownError: When the secret is unknown, lapsed, used
                before, or for the other direction. A ticket presented
                for the wrong direction is left as it was.

        Example:
            >>> tickets = FileTickets()
            >>> secret = tickets.ticket_issue("a.txt", "GET", "dot")
            >>> _ = tickets.ticket_redeem(secret, "GET")
            >>> try:
            ...     tickets.ticket_redeem(secret, "GET")
            ... except TicketUnknownError as error:
            ...     print(error)
            The ticket is unknown, used or lapsed.
        """
        moment: float = time.time() if now is None else now
        with self._lock:
            self._stale_prune(moment)
            key: str = _secret_digest(secret)
            ticket: FileTicket | None = self.tickets.get(key)
            if ticket is None or ticket.method != method:
                raise TicketUnknownError("The ticket is unknown, used or lapsed.")
            del self.tickets[key]
            return ticket

    def link_read(self, secret: str, now: float | None = None) -> FileTicket:
        """Say what a link allows, and leave it standing for the next request.

        Args:
            secret: What ``ticket_issue`` returned for a ``LINK``.
            now: Current epoch seconds; the clock when left out.

        Returns:
            The link's ticket, which this call does not spend.

        Raises:
            TicketUnknownError: When the secret is unknown or lapsed, or
                names a one-use ticket, which is left as it was.

        Example:
            >>> tickets = FileTickets()
            >>> secret = tickets.ticket_issue("reel.mp4", "LINK", "rudolph")
            >>> tickets.link_read(secret).path == tickets.link_read(secret).path == "reel.mp4"
            True
        """
        moment: float = time.time() if now is None else now
        with self._lock:
            self._stale_prune(moment)
            ticket: FileTicket | None = self.tickets.get(_secret_digest(secret))
            if ticket is None or ticket.method != "LINK":
                raise TicketUnknownError("The link is unknown or has lapsed.")
            return ticket

    def _stale_prune(self, now: float) -> None:
        """Drop the tickets that have lapsed.

        Args:
            now: Current epoch seconds.
        """
        self.tickets = {
            key: ticket for key, ticket in self.tickets.items() if ticket.expiresAt > now
        }


def _secret_digest(secret: str) -> str:
    """Digest a ticket's secret for use as its key.

    Args:
        secret: The secret as issued.

    Returns:
        Its SHA-256, in hex.
    """
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


FILE_TICKETS = FileTickets()


def file_tickets_get() -> FileTickets:
    """Return the process-wide tickets (FastAPI dependency).

    Returns:
        The shared registry of tickets.
    """
    return FILE_TICKETS
