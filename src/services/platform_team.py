"""Team channel of the hosting platform, for managed instances.

A managed instance cannot link WhatsApp or Slack. The platform pushes ``team.enabled`` and
``team.api_url`` into the settings and the instance calls it back with its managed key to
list the team and post to the team channel, optionally mentioning one teammate by email.
"""

import os
from typing import Any, Dict, Optional

import httpx

from src.utils.settings import settings_truthy

UNAVAILABLE = "The team channel is not available on this instance."


def _api_url(settings_repo: Any) -> Optional[str]:
    if not settings_repo or not os.getenv("MANAGED_API_KEY"):
        return None
    if not settings_truthy(settings_repo.get("team.enabled")):
        return None
    return settings_repo.get("team.api_url") or None


def enabled(settings_repo: Any) -> bool:
    return _api_url(settings_repo) is not None


def _call(
    settings_repo: Any, method: str, path: str, body: Optional[dict] = None
) -> Dict[str, Any]:
    url = _api_url(settings_repo)
    if not url:
        return {"success": False, "error": UNAVAILABLE}
    try:
        r = httpx.request(
            method,
            f"{url}{path}",
            json=body,
            headers={"X-Managed-Key": os.environ["MANAGED_API_KEY"]},
            timeout=10,
        )
    except httpx.HTTPError as e:
        return {"success": False, "error": f"Team channel request failed: {e}"}
    if r.status_code >= 400:
        # 422 carries a message the model can act on (e.g. the valid emails)
        detail = (
            r.json().get("detail")
            if r.headers.get("content-type", "").startswith("application/json")
            else None
        )
        return {"success": False, "error": detail or f"Team channel returned {r.status_code}"}
    return {"success": True, "data": r.json()}


def list_members(settings_repo: Any) -> Dict[str, Any]:
    result = _call(settings_repo, "GET", "/team/members")
    return {"success": True, "members": result["data"]} if result["success"] else result


def post(settings_repo: Any, message: str, mention: Optional[str] = None) -> Dict[str, Any]:
    result = _call(
        settings_repo, "POST", "/team/messages", {"content": message, "mention": mention}
    )
    if not result["success"]:
        return result
    who = result["data"].get("mentioned")
    return {
        "success": True,
        "channel": "team",
        "message": f"Posted to #team{f' (mentioned {who})' if who else ''}.",
    }
