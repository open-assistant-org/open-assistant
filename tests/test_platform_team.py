"""Team channel for managed instances: client, notify_owner/list_team_members, delivery."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.core.tools.executor import ToolExecutor
from src.services import platform_team

ON = {"mcp.platform.enabled": True}


def _repo(values):
    repo = MagicMock()
    repo.get.side_effect = lambda k: values.get(k)
    return repo


class FakeMcp:
    """Stands in for McpService: the ``platform`` server with its two team tools."""

    def __init__(self):
        self.calls = []

    def get_server(self, server_id):
        if server_id != "platform":
            return None
        tools = [SimpleNamespace(name=n) for n in ("team_list_members", "team_post_message")]
        return SimpleNamespace(discovered_tools=tools)

    async def execute_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if tool_name.endswith("team_list_members"):
            members = [{"kind": "person", "name": "Ada", "email": "ada@x.io"}]
            members.append({"kind": "assistant", "name": "Writer", "id": "assistant:3"})
            return {"text": json.dumps({"members": members})}
        if arguments.get("mention") == "nobody@x.io":
            return {"text": "No teammate. Team members: ada@x.io", "isError": True}
        return {
            "text": json.dumps({"posted": True, "id": 5, "mentioned": arguments.get("mention")})
        }


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv("MANAGED_API_KEY", "k")


@pytest.fixture
def platform(monkeypatch):
    """Bind a fake platform server; returns the recorded (tool, arguments) calls."""
    fake = FakeMcp()
    monkeypatch.setattr(platform_team, "_service", fake)
    return fake.calls


def _register_platform_tools(registry):
    from src.core.tools.registry import Tool, ToolSchema

    for name in ("team_post_message", "team_list_members"):
        schema = ToolSchema(name=f"mcp_platform_{name}", description="", parameters={})
        registry.register(Tool(schema=schema, service_name="mcp_platform"))


class TestClient:
    def test_disabled_without_managed_key_or_server(self, monkeypatch, platform):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        assert not platform_team.enabled(_repo(ON))
        monkeypatch.setenv("MANAGED_API_KEY", "k")
        assert not platform_team.enabled(_repo({}))
        assert platform_team.post(_repo({}), "hi")["error"] == platform_team.UNAVAILABLE
        monkeypatch.setattr(platform_team, "_service", None)
        assert not platform_team.enabled(_repo(ON))

    def test_list_and_post_call_the_servers_tools(self, managed, platform):
        members = platform_team.list_members(_repo(ON))["members"]
        assert [m["email"] for m in members] == ["ada@x.io"]  # people only
        result = platform_team.post(_repo(ON), "done", "ada@x.io")
        assert result == {
            "success": True,
            "channel": "team",
            "message": "Posted to #team (mentioned ada@x.io).",
        }
        assert platform[-1] == (
            "mcp_platform_team_post_message",
            {"message": "done", "mention": "ada@x.io"},
        )

    def test_unknown_mention_returns_the_servers_hint(self, managed, platform):
        result = platform_team.post(_repo(ON), "hi", "nobody@x.io")
        assert result["success"] is False and "ada@x.io" in result["error"]

    def test_a_failing_server_is_reported_not_raised(self, managed, monkeypatch, platform):
        async def boom(tool_name, arguments):
            raise RuntimeError("connection refused")

        monkeypatch.setattr(platform_team._service, "execute_tool", boom)
        result = platform_team.post(_repo(ON), "hi")
        assert result == {
            "success": False,
            "error": "Team channel request failed: connection refused",
        }

    @pytest.mark.asyncio
    async def test_works_from_inside_a_running_loop(self, managed, platform):
        assert platform_team.post(_repo(ON), "hi")["success"] is True


class TestTools:
    @pytest.fixture
    def executor(self, platform):
        import src.core.tools.definitions as definitions
        import src.core.tools.registry as reg_module

        original = reg_module._registry
        reg_module._registry = reg_module.ToolRegistry()
        try:
            definitions.initialize_all_tools()
            _register_platform_tools(reg_module._registry)
            yield ToolExecutor(
                whatsapp_service=MagicMock(settings_repo=_repo(ON)),
                mcp_service=platform_team._service,
            )
        finally:
            reg_module._registry = original

    def test_notify_owner_falls_back_to_team_when_nothing_else_is_on(
        self, executor, managed, platform
    ):
        result = executor._handle_notify_owner({"message": "hi"})
        assert result == {"success": True, "channel": "team", "message": "Posted to #team."}

    @pytest.mark.asyncio
    async def test_the_old_notify_team_name_still_posts(self, executor, managed, platform):
        result = await executor.execute_tool(
            "notify_team", {"message": "Invoice overdue", "mention": "ada@x.io"}
        )
        assert result["success"] is True
        assert platform[0] == (
            "mcp_platform_team_post_message",
            {"message": "Invoice overdue", "mention": "ada@x.io"},
        )

    def test_the_team_tools_come_from_the_server_not_built_in(self, executor, managed):
        names = {t.name for t in executor.registry.list_tools(_repo(ON), enabled_only=True)}
        assert {"mcp_platform_team_post_message", "mcp_platform_team_list_members"} <= names
        assert not {"notify_team", "list_team_members"} & names
        off = {t.name for t in executor.registry.list_tools(_repo({}), enabled_only=True)}
        assert not {n for n in off if n.startswith("mcp_platform_")}

    def test_notify_owner_needs_the_team_channel_to_be_on(self, executor, monkeypatch):
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        names = {t.name for t in executor.registry.list_tools(_repo(ON), enabled_only=True)}
        assert "notify_owner" not in names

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
        assert platform[0][1]["message"] == "weekly report"


class TestTaggingFromAJob:
    """'When you run X on Tuesdays, send a message tagging Ada' as a recipe."""

    STEPS = [
        {"order": 1, "description": "Run X", "prompt_template": "Run X", "stores_as": "report"},
        {
            "order": 2,
            "description": "Tag Ada in the team channel",
            "tool_name": "mcp_platform_team_post_message",
            "tool_parameters": {"mention": "ada@x.io"},
            "uses_variable": "report",
            "variable_as_param": "message",
        },
    ]

    @pytest.fixture
    def executor(self, platform):
        import src.core.tools.definitions as definitions
        import src.core.tools.registry as reg_module

        original = reg_module._registry
        reg_module._registry = reg_module.ToolRegistry()
        try:
            definitions.initialize_all_tools()
            _register_platform_tools(reg_module._registry)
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
                mcp_service=platform_team._service,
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
        assert platform[-1][1] == {"message": "X is done: 3 invoices", "mention": "ada@x.io"}
