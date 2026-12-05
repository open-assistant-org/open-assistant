"""Team channel of the hosting platform, for managed instances.

A managed instance cannot link WhatsApp or Slack. The platform pushes ``team.enabled`` and
``team.api_url`` into the settings and the instance calls it back with its managed key to
list the team and post to the team channel, optionally mentioning one teammate by email.
"""

import os
from typing import Any

import httpx

from src.utils.settings import settings_truthy

UNAVAILABLE = "The team channel is not available on this instance."


def _api_url(settings_repo: Any) -> str | None:
    if not settings_repo or not os.getenv("MANAGED_API_KEY"):
        return None
    if not settings_truthy(settings_repo.get("team.enabled")):
        return None
    return settings_repo.get("team.api_url") or None


def enabled(settings_repo: Any) -> bool:
    return _api_url(settings_repo) is not None


def _call(settings_repo: Any, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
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
        try:
            detail = r.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        return {"success": False, "error": detail or f"Team channel returned {r.status_code}"}
    return {"success": True, "data": r.json()}


def list_members(settings_repo: Any) -> dict[str, Any]:
    result = _call(settings_repo, "GET", "/team/members")
    return {"success": True, "members": result["data"]} if result["success"] else result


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
