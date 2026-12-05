"""Team channel for managed instances: client, notify_owner/list_team_members, delivery."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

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

    def test_notify_owner_falls_back_to_team_when_nothing_else_is_on(
        self, executor, managed, platform
    ):
        result = executor._handle_notify_owner({"message": "hi"})
        assert result == {"success": True, "channel": "team", "message": "Posted to #team."}

    @pytest.mark.asyncio
    async def test_notify_team_tags_one_teammate(self, executor, managed, platform):
        result = await executor.execute_tool(
            "notify_team", {"message": "Invoice overdue", "mention": "ada@x.io"}
        )
        assert result["success"] is True
        assert result["result"]["message"] == "Posted to #team (mentioned ada@x.io)."
        assert json.loads(platform[0].content) == {
            "content": "Invoice overdue",
            "mention": "ada@x.io",
        }

    @pytest.mark.asyncio
    async def test_notify_team_without_platform_fails_clearly(self, executor, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        result = await executor.execute_tool("notify_team", {"message": "hi"})
        assert result["result"]["error"] == platform_team.UNAVAILABLE

    def test_gating(self, executor, managed):
        def names(values):
            return {t.name for t in executor.registry.list_tools(_repo(values), enabled_only=True)}

        assert {"notify_owner", "notify_team", "list_team_members"} <= names(ON)
        assert not {"notify_team", "list_team_members"} & names({"whatsapp.enabled": True})

    def test_team_tools_hidden_without_managed_key(self, executor, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        names = {t.name for t in executor.registry.list_tools(_repo(ON), enabled_only=True)}
        assert not {"notify_owner", "notify_team", "list_team_members"} & names

    def test_team_tools_are_not_assigned_to_any_agent(self):
        """Left unassigned on purpose: they are assigned to an agent as needed."""
        migrations = Path(__file__).resolve().parents[1] / "src" / "core" / "migrations"
        sql = " ".join(f.read_text() for f in migrations.glob("*.sql"))
        assert "notify_team" not in sql and "list_team_members" not in sql


class TestScheduledDelivery:
    @pytest.mark.asyncio
    async def test_cron_delivers_to_team_when_no_contact_is_configured(self, managed, platform):
        from src.services.cron_job import CronJobService

        svc = CronJobService.__new__(CronJobService)
        svc._whatsapp_service = MagicMock(settings_repo=_repo(ON))
        svc._slack_service = None
        await svc._deliver_response("team", "team", "weekly report", MagicMock())
        assert json.loads(platform[0].content)["content"] == "weekly report"


class TestTaggingFromAJob:
    """'When you run X on Tuesdays, send a message tagging Ada' as a recipe."""

    STEPS = [
        {"order": 1, "description": "Run X", "prompt_template": "Run X", "stores_as": "report"},
        {
            "order": 2,
            "description": "Tag Ada in the team channel",
            "tool_name": "notify_team",
            "tool_parameters": {"mention": "ada@x.io"},
            "uses_variable": "report",
            "variable_as_param": "message",
        },
    ]

    @pytest.fixture
    def executor(self):
        import src.core.tools.definitions as definitions
        import src.core.tools.registry as reg_module

        original = reg_module._registry
        reg_module._registry = reg_module.ToolRegistry()
        try:
            definitions.initialize_all_tools()
            jobs = MagicMock()
            jobs.create_job.side_effect = lambda **kw: {
                "name": kw["name"],
                "job_id": "j1",
                "cron_expression": kw["cron_expression"],
                "job_type": "prompt",
                "enabled": True,
            }
            yield ToolExecutor(
                whatsapp_service=MagicMock(settings_repo=_repo(ON)),
                system_service=MagicMock(),
                cron_job_service=jobs,
            )
        finally:
            reg_module._registry = original

    async def _create(self, executor, steps):
        result = await executor.execute_tool(
            "create_cron_job",
            {"name": "X on Tuesdays", "cron_expression": "0 9 * * 2", "steps": steps},
        )
        return result["result"]

    @pytest.mark.asyncio
    async def test_job_with_a_teammate_is_saved(self, executor, managed, platform):
        assert (await self._create(executor, self.STEPS))["job_id"] == "j1"

    @pytest.mark.asyncio
    async def test_job_with_an_unknown_teammate_is_rejected_with_the_team(
        self, executor, managed, platform
    ):
        steps = [self.STEPS[0], {**self.STEPS[1], "tool_parameters": {"mention": "mike@x.io"}}]
        result = await self._create(executor, steps)
        assert "Job not saved: No teammate 'mike@x.io'" in result["error"]
        assert "ada@x.io" in result["error"]
        executor.cron_job_service.create_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_job_is_rejected_when_the_team_channel_is_off(self, executor, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        result = await self._create(executor, self.STEPS)
        assert result["error"] == f"Job not saved: {platform_team.UNAVAILABLE}"

    @pytest.mark.asyncio
    async def test_recipe_posts_the_result_and_tags_the_teammate(self, executor, managed, platform):
        from src.services.cron_job import CronJobService

        svc = CronJobService.__new__(CronJobService)
        svc._tool_executor = executor
        svc._whatsapp_service = svc._slack_service = None
        svc._message_handler = MagicMock()

        async def answer(**kwargs):
            return {
                "response": "X is done: 3 invoices",
                "skills_used": [],
                "tools_executed": [],
                "iterations": 1,
                "stuck_detected": False,
            }

        svc._message_handler.handle_message.side_effect = answer
        job = {"job_id": "j1", "name": "X on Tuesdays", "steps": self.STEPS}
        out = await svc._run_recipe_job(job, MagicMock())
        assert [r["status"] for r in out["results"]] == ["success", "success"], out
        posted = json.loads(platform[-1].content)
        assert posted == {"content": "X is done: 3 invoices", "mention": "ada@x.io"}
