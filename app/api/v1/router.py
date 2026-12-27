"""Aggregate router for API v1."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.routes import (
    authorize,
    connector,
    files,
    jobs,
    messages,
    pairing,
    room,
    rooms,
    rush,
    rush_sessions,
    system,
)

api_router = APIRouter()
api_router.include_router(jobs.router)
api_router.include_router(files.router)
api_router.include_router(messages.router)
api_router.include_router(room.router)
api_router.include_router(rooms.router)
api_router.include_router(pairing.router)
api_router.include_router(authorize.router)
api_router.include_router(connector.router)
api_router.include_router(system.router)
api_router.include_router(rush_sessions.router)
api_router.include_router(rush.router)
