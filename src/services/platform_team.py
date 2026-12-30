"""Team channel for instances on the platform (managed or connected), through the ``platform`` MCP server.

A managed instance cannot link WhatsApp or Slack. Its team channel is a tool of the
``platform`` MCP server configured on the instance; this module calls that server's
``team_list_members`` and ``team_post_message`` tools for code paths that are not model tool
calls (scheduled delivery, ``notify_owner`` fallback).
"""

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from src.services.platform_connect import is_connected
from src.utils.settings import settings_truthy

UNAVAILABLE = "The team channel is not available on this instance."

SERVER_ID = "platform"
POST_TOOL = "team_post_message"
MEMBERS_TOOL = "team_list_members"

_service: Optional[Any] = None


def bind(mcp_service: Any) -> None:
    """Give this module the McpService that holds the ``platform`` server."""
    global _service
    _service = mcp_service


def enabled(settings_repo: Any) -> bool:
    on_platform = os.getenv("MANAGED_API_KEY") or is_connected(settings_repo)
    if not settings_repo or not on_platform or _service is None:
        return False
    if not settings_truthy(settings_repo.get(f"mcp.{SERVER_ID}.enabled")):
        return False
    cfg = _service.get_server(SERVER_ID)
    return cfg is not None and any(t.name == POST_TOOL for t in cfg.discovered_tools)


def _run(coro_factory) -> Any:
    """Run a coroutine from sync code, which may itself be inside a running loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_factory())).result()


def _call(settings_repo: Any, tool: str, arguments: dict) -> dict[str, Any]:
    if not enabled(settings_repo):
        return {"success": False, "error": UNAVAILABLE}
    try:
        out = _run(lambda: _service.execute_tool(f"mcp_{SERVER_ID}_{tool}", arguments))
    except Exception as e:
        return {"success": False, "error": f"Team channel request failed: {e}"}
    text = out.get("text", "")
    if out.get("isError"):
        # the text is a message the model can act on (e.g. the valid emails)
        return {"success": False, "error": text or "The team channel refused the request"}
    try:
        return {"success": True, "data": json.loads(text)}
    except ValueError:
        return {"success": False, "error": "Unexpected answer from the team channel"}


def list_members(settings_repo: Any) -> dict[str, Any]:
    result = _call(settings_repo, MEMBERS_TOOL, {})
    if not result["success"]:
        return result
    people = [m for m in result["data"].get("members", []) if m.get("kind") == "person"]
    return {"success": True, "members": people}


def check_mention(settings_repo: Any, mention: str | None) -> str | None:
    """Why a notify_team call with this mention would fail, or None when it would work."""
    if not enabled(settings_repo):
        return UNAVAILABLE
    if not mention:
        return None
    result = list_members(settings_repo)
    if not result["success"]:
        return result["error"]
    emails = [m["email"] for m in result["members"]]
    if mention.strip().lstrip("@").lower() not in {e.lower() for e in emails}:
        return f"No teammate '{mention}'. Team members: {', '.join(emails)}"
    return None


def post(settings_repo: Any, message: str, mention: str | None = None) -> dict[str, Any]:
    result = _call(settings_repo, POST_TOOL, {"message": message, "mention": mention})
    if not result["success"]:
        return result
    who = result["data"].get("mentioned")
    return {
        "success": True,
        "channel": "team",
        "message": f"Posted to #team{f' (mentioned {who})' if who else ''}.",
    }
