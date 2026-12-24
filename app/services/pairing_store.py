"""In-memory message-only device grants (experimental; single worker).

The human sees a verification code; the device keeps a separate secret.
Only the approved device can redeem once. Store secret digests, never
raw access tokens. Restart invalidates all pending and active grants.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from fastapi import HTTPException

Scope = Literal["messages:read", "messages:post"]
PAIR_SECONDS = 300
TOKEN_SECONDS = 3600
INTERVAL_SECONDS = 3
MAX_PENDING = 64
MAX_GRANTS = 256
MAX_STARTS_PER_MINUTE = 20


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass
class PendingPair:
    user_code: str
    agent: str
    scopes: frozenset[Scope]
    expires: float
    approved_scopes: frozenset[Scope] | None = None
    last_poll: float | None = None


@dataclass(frozen=True)
class MessageGrant:
    grant_id: str
    agent: str
    scopes: frozenset[Scope]
    expires: float


@dataclass
class PairingStore:
    pending: dict[str, PendingPair] = field(default_factory=dict, repr=False)
    grants: dict[str, MessageGrant] = field(default_factory=dict, repr=False)
    starts: deque[float] = field(default_factory=deque, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _prune(self, now: float) -> None:
        self.pending = {key: p for key, p in self.pending.items() if p.expires > now}
        self.grants = {key: g for key, g in self.grants.items() if g.expires > now}
        while self.starts and self.starts[0] <= now - 60:
            self.starts.popleft()

    def start(self, agent: str, scopes: frozenset[Scope]) -> dict:
        with self.lock:
            now = time.monotonic()
            self._prune(now)
            if len(self.pending) >= MAX_PENDING or len(self.starts) >= MAX_STARTS_PER_MINUTE:
                raise HTTPException(429, "Pairing capacity reached; retry later.")
            self.starts.append(now)
            device_code = secrets.token_urlsafe(32)
            used = {p.user_code for p in self.pending.values()}
            user_code = secrets.token_hex(5).upper()
            while user_code in used:
                user_code = secrets.token_hex(5).upper()
            self.pending[digest(device_code)] = PendingPair(
                user_code, agent, scopes, now + PAIR_SECONDS,
            )
            return {
                "device_code": device_code, "user_code": user_code,
                "expires_in": PAIR_SECONDS, "interval": INTERVAL_SECONDS,
            }

    def approve(self, user_code: str, agent: str, scopes: frozenset[Scope]) -> None:
        with self.lock:
            self._prune(time.monotonic())
            pair = next((p for p in self.pending.values() if p.user_code == user_code), None)
            if pair is None:
                raise HTTPException(404, "Pairing expired or unknown.")
            if pair.approved_scopes is not None:
                raise HTTPException(409, "Pairing already approved.")
            if agent != pair.agent or not scopes.issubset(pair.scopes):
                raise HTTPException(400, "Agent/scopes do not match the pending request.")
            pair.approved_scopes = scopes

    def poll(self, device_code: str) -> dict | None:
        with self.lock:
            now = time.monotonic()
            self._prune(now)
            key = digest(device_code)
            pair = self.pending.get(key)
            if pair is None:
                raise HTTPException(404, "Pairing expired, used, or unknown.")
            if pair.last_poll is not None and now - pair.last_poll < INTERVAL_SECONDS:
                raise HTTPException(429, "Poll slower.", headers={"Retry-After": str(INTERVAL_SECONDS)})
            pair.last_poll = now
            if pair.approved_scopes is None:
                return None
            if len(self.grants) >= MAX_GRANTS:
                raise HTTPException(429, "Grant capacity reached; retry later.")
            access_token = "msg_" + secrets.token_urlsafe(32)
            # Different namespace from device codes; identifier is not a secret.
            grant = MessageGrant(
                secrets.token_hex(16), pair.agent, pair.approved_scopes, now + TOKEN_SECONDS,
            )
            self.grants[digest(access_token)] = grant
            del self.pending[key]
            return {
                "access_token": access_token, "token_type": "Bearer",
                "expires_in": TOKEN_SECONDS, "scope": " ".join(sorted(grant.scopes)),
                "agent": grant.agent, "grant_id": grant.grant_id,
            }

    def verify(self, token: str, scope: Scope) -> MessageGrant:
        with self.lock:
            self._prune(time.monotonic())
            grant = self.grants.get(digest(token))
            if grant is None:
                raise HTTPException(401, "Invalid or expired bearer token.")
            if scope not in grant.scopes:
                raise HTTPException(403, "Insufficient message scope.")
            return grant

    def revoke(self, grant_id: str) -> None:
        with self.lock:
            self._prune(time.monotonic())
            key = next((k for k, g in self.grants.items() if g.grant_id == grant_id), None)
            if key is None:
                raise HTTPException(404, "Grant not found.")
            del self.grants[key]


@lru_cache
def pairing_store_get() -> PairingStore:
    return PairingStore()
