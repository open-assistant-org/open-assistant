"""Connect this assistant to the Open Assistant Platform, from its own settings page.

The connector refuses every request under /api/platform that arrives from the platform, so
these are only reachable on the assistant's own page.
"""

import os

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from src.services.platform_connect import ConnectError, PlatformConnect

router = APIRouter(prefix="/api/platform", tags=["platform"])


class ConnectRequest(BaseModel):
    code: str = Field(min_length=4, max_length=32)


def _connector(request: Request) -> PlatformConnect:
    if os.getenv("MANAGED_API_KEY"):
        raise HTTPException(status_code=404, detail="This assistant is run by the platform")
    connector = getattr(request.app.state, "platform_connect", None)
    if connector is None:
        raise HTTPException(status_code=503, detail="The assistant is still starting")
    return connector


@router.get("/status")
async def get_status(request: Request) -> dict:
    return _connector(request).status()


@router.post("/connect")
async def connect(body: ConnectRequest, request: Request) -> dict:
    try:
        return await _connector(request).connect(body.code)
    except ConnectError as e:
        # 502 when the platform could not be reached, so the page can offer to try again
        raise HTTPException(status_code=502 if e.reason == "network" else 400, detail=str(e)) from e


@router.post("/disconnect")
async def disconnect(request: Request) -> dict:
    connector = _connector(request)
    await connector.disconnect()
    return connector.status()
