"""Opt-in JSON device pairing; this is not a complete OAuth server."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings_get
from app.core.security import token_verify
from app.services.pairing_store import (
    INTERVAL_SECONDS, PairingStore, Scope, pairing_store_get,
)


def pairing_enabled() -> None:
    if not settings_get().pairingEnabled:
        raise HTTPException(404, "Device pairing is disabled.")


router = APIRouter(prefix="/pairing", dependencies=[Depends(pairing_enabled)])
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    scopes: frozenset[Scope] = Field(min_length=1, max_length=2)


class Approval(PairRequest):
    user_code: str = Field(pattern=r"^[0-9A-F]{10}$")


class Poll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_code: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")


@router.post("/start", status_code=201)
def start(payload: PairRequest, store: PairingStore = Depends(pairing_store_get)):
    return JSONResponse(
        store.start(payload.agent, payload.scopes), status_code=201, headers=NO_STORE,
    )


@router.post("/approve", dependencies=[Depends(token_verify)])
def approve(payload: Approval, store: PairingStore = Depends(pairing_store_get)):
    store.approve(payload.user_code, payload.agent, payload.scopes)
    return JSONResponse({"status": "approved"}, headers=NO_STORE)


@router.post("/token")
def token(payload: Poll, store: PairingStore = Depends(pairing_store_get)):
    result = store.poll(payload.device_code)
    if result is None:
        return JSONResponse(
            {"status": "pending", "interval": INTERVAL_SECONDS},
            status_code=202, headers=NO_STORE,
        )
    return JSONResponse(result, headers=NO_STORE)


@router.delete("/grants/{grant_id}", dependencies=[Depends(token_verify)])
def revoke(grant_id: str, store: PairingStore = Depends(pairing_store_get)):
    store.revoke(grant_id)
    return JSONResponse({"status": "revoked"}, headers=NO_STORE)
