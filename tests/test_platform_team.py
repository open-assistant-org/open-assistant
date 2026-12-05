"""Team channel for managed instances: client, notify_owner/list_team_members, delivery, migration."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from src.core.database import DatabaseManager
from src.core.tools.executor import ToolExecutor
from src.services import platform_team

URL = "https://platform.test/api/instance-link/abc"
ON = {"team.enabled": True, "team.api_url": URL}


def _repo(values):
    repo = MagicMock()
    repo.get.side_effect = lambda k: values.get(k)
    return repo


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv("MANAGED_API_KEY", "k")


@pytest.fixture
def platform(monkeypatch):
    """Route the client's HTTP calls to a fake platform; returns the recorded requests."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/team/members"):
            return httpx.Response(200, json=[{"id": 1, "name": "Ada", "email": "ada@x.io"}])
        body = json.loads(request.content)
        if body.get("mention") == "nobody@x.io":
            return httpx.Response(422, json={"detail": "No teammate. Team members: ada@x.io"})
        return httpx.Response(201, json={"id": 5, "mentioned": body.get("mention")})

    transport = httpx.MockTransport(handler)
    real = httpx.request
    monkeypatch.setattr(
        platform_team.httpx,
        "request",
        lambda method, url, **kw: httpx.Client(transport=transport).request(method, url, **kw),
    )
    assert real  # the patch only affects platform_team
    return seen


class TestClient:
    def test_disabled_without_managed_key_or_settings(self, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        assert not platform_team.enabled(_repo(ON))
        monkeypatch.setenv("MANAGED_API_KEY", "k")
        assert not platform_team.enabled(_repo({}))
        assert platform_team.post(_repo({}), "hi")["error"] == platform_team.UNAVAILABLE

    def test_list_and_post_send_the_key(self, managed, platform):
        assert platform_team.list_members(_repo(ON))["members"][0]["email"] == "ada@x.io"
        result = platform_team.post(_repo(ON), "done", "ada@x.io")
        assert result == {
            "success": True,
            "channel": "team",
            "message": "Posted to #team (mentioned ada@x.io).",
        }
        assert all(r.headers["X-Managed-Key"] == "k" for r in platform)

    def test_unknown_mention_returns_platform_hint(self, managed, platform):
        result = platform_team.post(_repo(ON), "hi", "nobody@x.io")
        assert result["success"] is False and "ada@x.io" in result["error"]

    def test_malformed_error_body_is_reported_not_raised(self, managed, monkeypatch):
        transport = httpx.MockTransport(
            lambda r: httpx.Response(
                502, content=b"<html>", headers={"content-type": "application/json"}
            )
        )
        monkeypatch.setattr(
            platform_team.httpx,
            "request",
            lambda method, url, **kw: httpx.Client(transport=transport).request(method, url, **kw),
        )
        result = platform_team.post(_repo(ON), "hi")
        assert result == {"success": False, "error": "Team channel returned 502"}


class TestTools:
    @pytest.fixture
    def executor(self):
        import src.core.tools.definitions as definitions
        import src.core.tools.registry as reg_module

        original = reg_module._registry
        reg_module._registry = reg_module.ToolRegistry()
        try:
            definitions.initialize_all_tools()
            yield ToolExecutor(whatsapp_service=MagicMock(settings_repo=_repo(ON)))
        finally:
            reg_module._registry = original

    def test_notify_owner_defaults_to_team_when_nothing_else_is_on(
        self, executor, managed, platform
    ):
        result = executor._handle_notify_owner({"message": "hi", "mention": "ada@x.io"})
        assert result["success"] and "mentioned ada@x.io" in result["message"]

    def test_explicit_team_channel_without_platform_fails_clearly(self, executor, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        result = executor._handle_notify_owner({"message": "hi", "channel": "team"})
        assert result["error"] == platform_team.UNAVAILABLE

    def test_gating(self, executor):
        def names(values):
            return {t.name for t in executor.registry.list_tools(_repo(values), enabled_only=True)}

        assert {"notify_owner", "list_team_members"} <= names(ON)
        assert "list_team_members" not in names({"whatsapp.enabled": True})


class TestScheduledDelivery:
    @pytest.mark.asyncio
    async def test_cron_delivers_to_team_when_no_contact_is_configured(self, managed, platform):
        from src.services.cron_job import CronJobService

        svc = CronJobService.__new__(CronJobService)
        svc._whatsapp_service = MagicMock(settings_repo=_repo(ON))
        svc._slack_service = None
        await svc._deliver_response("team", "team", "weekly report", MagicMock())
        assert json.loads(platform[0].content)["content"] == "weekly report"


def test_migration_teaches_the_communication_agent(test_db_path):
    db = DatabaseManager(str(test_db_path))
    db.init_database()
    conn = sqlite3.connect(test_db_path)
    tools, keywords, backstory = conn.execute(
        "SELECT tools, intent_keywords, backstory FROM agent_definitions WHERE name='communication'"
    ).fetchone()
    assert "list_team_members" in tools and '"teammate"' in keywords
    assert "channel='team'" in backstory and "list_team_members" in backstory
    # Running it again changes nothing
    sql = Path("src/core/migrations/067_team_channel_tools.sql").read_text()
    conn.executescript(sql)
    assert (
        conn.execute("SELECT tools FROM agent_definitions WHERE name='communication'")
        .fetchone()[0]
        .count("list_team_members")
        == 1
    )
