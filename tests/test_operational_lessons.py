"""Tests for the operational-lessons consolidation job (memory -> agent backstories)."""

import pytest

from src.agents.registry import AgentRegistry
from src.core.repositories.cron_job import CronJobRepository
from src.core.repositories.prompts import PromptsRepository
from src.services.system import SystemService

CAL_TOOL = "google_list_calendars"
CAL_LINE = "When listing calendar events always pass calendarId primary"
GENERAL_LINE = "User name is Alex, timezone Europe/Brussels"


@pytest.fixture
def env(clean_temp_db):
    registry = AgentRegistry(clean_temp_db)
    prompts = PromptsRepository(clean_temp_db)
    svc = SystemService(db_manager=clean_temp_db)
    owner = next(a for a in registry.get_all_agents() if CAL_TOOL in a.tools and a.enabled)
    other = next(a for a in registry.get_all_agents() if CAL_TOOL not in a.tools and a.enabled)
    prompts.set("memory", f"{GENERAL_LINE}\n- {CAL_LINE}\n")
    return svc, registry, prompts, owner, other, clean_temp_db


def _move(owner, **kw):
    base = {
        "agent_name": owner.name,
        "memory_excerpt": CAL_LINE,
        "related_tools": [CAL_TOOL],
        "backstory_addition": "Always pass calendarId primary to calendar list tools.",
    }
    base.update(kw)
    return base


def test_context_lists_agents_with_live_tools(env):
    svc, registry, _, owner, other, _ = env
    ctx = svc.get_consolidation_context()
    assert ctx["success"] and ctx["total"] == 2
    by_name = {a["name"]: a for a in ctx["agents"]}
    assert CAL_TOOL in [t["name"] for t in by_name[owner.name]["tools"]]

    registry.assign_tool_to_agent(CAL_TOOL, other.name)
    ctx = svc.get_consolidation_context()  # changed -> full context again
    by_name = {a["name"]: a for a in ctx["agents"]}
    assert CAL_TOOL in [t["name"] for t in by_name[other.name]["tools"]]
    assert CAL_TOOL not in [t["name"] for t in by_name[owner.name]["tools"]]


def test_unchanged_run_is_skipped_and_changes_retrigger(env):
    svc, registry, prompts, owner, other, _ = env
    assert svc.get_consolidation_context()["items"]
    again = svc.get_consolidation_context()
    assert again["unchanged"] is True and again["items"] == []
    assert svc.get_consolidation_context(force=True)["items"]

    prompts.set("memory", "Something new")
    assert svc.get_consolidation_context()["items"]
    assert svc.get_consolidation_context()["items"] == []

    registry.assign_tool_to_agent(CAL_TOOL, other.name)
    assert svc.get_consolidation_context()["items"]


def test_relocate_appends_to_end_and_removes_from_memory(env):
    svc, registry, prompts, owner, *_ = env
    old = registry.get_agent_by_name(owner.name).backstory
    res = svc.relocate_memory_facts([_move(owner)])
    assert len(res["applied"]) == 1 and not res["rejected"]
    new = registry.get_agent_by_name(owner.name).backstory
    assert new.startswith(old)
    assert new[len(old) :] == "\n- Always pass calendarId primary to calendar list tools."
    memory = prompts.get_value("memory")
    assert CAL_LINE not in memory and GENERAL_LINE in memory
    assert "\n-" not in memory.strip()[-3:]  # no dangling bullet


def test_relocate_is_idempotent_and_skips_next_run(env):
    svc, registry, _, owner, *_ = env
    svc.get_consolidation_context()
    svc.relocate_memory_facts([_move(owner)])
    assert svc.get_consolidation_context()["items"] == []  # own changes don't retrigger
    backstory = registry.get_agent_by_name(owner.name).backstory
    res = svc.relocate_memory_facts([_move(owner)])  # excerpt is gone now
    assert res["rejected"] and registry.get_agent_by_name(owner.name).backstory == backstory


def test_move_without_addition_appends_the_memory_line(env):
    """No addition must not mean "just delete": the lesson lands in the backstory."""
    svc, registry, prompts, owner, *_ = env
    old = registry.get_agent_by_name(owner.name).backstory
    res = svc.relocate_memory_facts([_move(owner, backstory_addition=None)])
    assert len(res["applied"]) == 1
    assert registry.get_agent_by_name(owner.name).backstory == f"{old}\n- {CAL_LINE}"
    assert CAL_LINE not in prompts.get_value("memory")


def test_move_without_addition_skips_append_when_backstory_has_it(env):
    svc, registry, prompts, owner, *_ = env
    registry.update_agent(owner.id, {"backstory": f"Intro.\n-  {CAL_LINE.upper()}"})
    res = svc.relocate_memory_facts([_move(owner, backstory_addition=None)])
    assert len(res["applied"]) == 1
    assert registry.get_agent_by_name(owner.name).backstory == f"Intro.\n-  {CAL_LINE.upper()}"
    assert CAL_LINE not in prompts.get_value("memory")


def test_same_lesson_not_appended_twice(env):
    svc, registry, prompts, owner, *_ = env
    svc.relocate_memory_facts([_move(owner)])
    prompts.set("memory", f"- {CAL_LINE}")
    backstory = registry.get_agent_by_name(owner.name).backstory
    svc.relocate_memory_facts([_move(owner)])
    assert registry.get_agent_by_name(owner.name).backstory == backstory


def test_rejected_moves(env):
    svc, registry, prompts, owner, other, _ = env
    before = prompts.get_value("memory")
    res = svc.relocate_memory_facts(
        [
            _move(other),  # tool not owned by that agent
            _move(owner, related_tools=[CAL_TOOL, "no_such_tool"]),  # partially owned
            _move(owner, related_tools=[]),  # no tools given
            _move(owner, memory_excerpt="not in memory"),
            _move(owner, agent_name="ghost"),
            _move(owner, agent_name="soul"),  # soul is not an agent
        ]
    )
    assert res["applied"] == [] and len(res["rejected"]) == 6
    assert prompts.get_value("memory") == before


def test_disabled_agent_rejected(env):
    svc, registry, _, owner, *_ = env
    registry.toggle_agent(owner.id, False)
    res = svc.relocate_memory_facts([_move(owner)])
    assert res["rejected"][0]["reason"] == "unknown or disabled agent"


def test_soul_is_never_a_destination(env):
    """A "soul" move used to delete any memory line unchecked; it is now rejected."""
    svc, _, prompts, owner, *_ = env
    soul_before = prompts.get_value("soul")
    before = prompts.get_value("memory")
    res = svc.relocate_memory_facts(
        [
            {"agent_name": "soul", "memory_excerpt": GENERAL_LINE, "backstory_addition": None},
            {"agent_name": "soul", "memory_excerpt": CAL_LINE, "related_tools": [CAL_TOOL]},
        ]
    )
    assert res["applied"] == [] and len(res["rejected"]) == 2
    assert all("soul is not an agent" in r["reason"] for r in res["rejected"])
    assert prompts.get_value("memory") == before
    assert prompts.get_value("soul") == soul_before


def test_context_does_not_offer_the_soul(env):
    svc, *_ = env
    assert "soul" not in svc.get_consolidation_context()


def test_seeded_job_and_system_agent(clean_temp_db):
    job = CronJobRepository(clean_temp_db).get_job("cron-system-operational-lessons")
    assert job["cron_expression"] == "17 4 */5 * *" and job["enabled"]
    steps = job["steps"]
    assert [s["order"] for s in steps] == [1, 2, 3]
    assert steps[0]["tool_name"] == "system_get_consolidation_context"
    assert steps[0]["skip_remaining_if_empty"] is True
    assert steps[1]["skip_remaining_if_output_contains"] == "NO_CONSOLIDATION_NEEDED"
    assert steps[2]["tool_name"] == "system_relocate_memory_facts"
    system = AgentRegistry(clean_temp_db).get_agent_by_name("system")
    assert system.tools.count("system_get_consolidation_context") == 1
    assert system.tools.count("system_relocate_memory_facts") == 1
    assert system.backstory.startswith("You are the system introspection agent")
    # 066: the decide prompt never offers the soul, and the system agent knows why.
    assert 'never use agent_name "soul"' in steps[1]["prompt_template"]
    assert 'agent_name "soul" and no backstory_addition' not in steps[1]["prompt_template"]
    assert steps[1]["allowed_tools"] == [] and steps[2]["variable_as_param"] == "moves"
    assert "returns memory, soul" not in system.backstory
    assert "never put operational lessons there" in system.backstory


def test_nightly_soul_job_cannot_write_operational_lessons(clean_temp_db):
    steps = CronJobRepository(clean_temp_db).get_job("cron-system-soul")["steps"]
    assert steps[2]["allowed_tools"] == []
    assert "Never output operational lessons" in steps[2]["prompt_template"]
    assert steps[3]["allowed_tools"] == ["system_get_prompt", "system_update_soul_prompt"]


def test_skip_guard_trips_on_unchanged_output(env):
    from src.services.cron_job import _evaluate_skip_guards

    svc, *_ = env
    step = {"skip_remaining_if_empty": True}
    full = {"success": True, "result": svc.get_consolidation_context()}
    assert _evaluate_skip_guards(step, full) is None
    unchanged = {"success": True, "result": svc.get_consolidation_context()}
    assert _evaluate_skip_guards(step, unchanged) == "no_data"


def test_verbose_addition_rejected_and_memory_dup_dropped(env):
    svc, registry, prompts, owner, *_ = env
    long = "x" * (len(CAL_LINE) + 1)
    res = svc.relocate_memory_facts([_move(owner, backstory_addition=long)])
    assert res["rejected"] and CAL_LINE in prompts.get_value("memory")

    prompts.set("memory", f"{GENERAL_LINE}\n- {CAL_LINE}\n- {CAL_LINE}")
    res = svc.relocate_memory_facts(
        [{"agent_name": "memory", "memory_excerpt": f"\n- {CAL_LINE}", "related_tools": []}]
    )
    assert len(res["applied"]) == 1
    assert prompts.get_value("memory").count(CAL_LINE) == 1
    assert res["memory_tokens_saved"] > 0


def test_memory_drop_keeps_the_more_complete_line(env):
    svc, _, prompts, *_ = env
    partial = "calendarId primary"
    prompts.set("memory", f"- {CAL_LINE}\n- {partial}")

    # LLM mistakenly offers the COMPLETE line as the duplicate: rejected, nothing lost.
    res = svc.relocate_memory_facts(
        [{"agent_name": "memory", "memory_excerpt": f"- {CAL_LINE}", "related_tools": []}]
    )
    assert res["applied"] == [] and "not contained" in res["rejected"][0]["reason"]
    assert CAL_LINE in prompts.get_value("memory")

    # Dropping the contained partial line is fine; the complete line stays.
    res = svc.relocate_memory_facts(
        [{"agent_name": "memory", "memory_excerpt": f"- {partial}", "related_tools": []}]
    )
    assert len(res["applied"]) == 1
    assert prompts.get_value("memory") == f"- {CAL_LINE}"


# --- Tool guard: the LLM steps must not be able to rewrite memory directly ---


def _tool(name):
    return {"type": "function", "function": {"name": name}}


def test_restrict_tools_semantics():
    from src.services.message_handler import MessageHandler

    tools = [_tool("system_update_memory_prompt"), _tool("system_get_prompt"), _tool("ask_user")]
    assert MessageHandler._restrict_tools(tools, None) == tools
    assert MessageHandler._restrict_tools(tools, []) == []
    kept = MessageHandler._restrict_tools(tools, ["system_get_prompt"])
    assert [t["function"]["name"] for t in kept] == ["system_get_prompt"]


@pytest.mark.asyncio
async def test_allowed_tools_reach_the_message_handler(clean_temp_db):
    from unittest.mock import AsyncMock, MagicMock

    from src.services.cron_job import CronJobService

    handler = MagicMock()
    handler.handle_message = AsyncMock(
        return_value={
            "response": "NO_CONSOLIDATION_NEEDED",
            "skills_used": [],
            "tools_executed": [],
            "iterations": 1,
            "stuck_detected": False,
        }
    )
    svc = CronJobService(
        CronJobRepository(clean_temp_db), tool_executor=MagicMock(), message_handler=handler
    )
    job = {"job_id": "j", "name": "j", "required_skills": ["system"]}
    await svc._run_message_handler_job(job, MagicMock(), prompt="p", allowed_tools=[])
    meta = handler.handle_message.await_args.kwargs["metadata"]
    assert meta["allowed_tools"] == []

    await svc._run_message_handler_job(job, MagicMock(), prompt="p")
    assert "allowed_tools" not in handler.handle_message.await_args.kwargs["metadata"]


@pytest.mark.asyncio
async def test_seeded_recipe_decides_without_tools_and_applies_without_llm(env):
    """Run the real seeded recipe: step 2 gets no tools, step 3 calls the tool directly."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from src.services.cron_job import CronJobService

    svc, registry, prompts, owner, _, db = env
    job = CronJobRepository(db).get_job("cron-system-operational-lessons")

    moves = json.dumps([_move(owner)])

    async def run_tool(tool_name, arguments, **kw):
        fn = {
            "system_get_consolidation_context": svc.get_consolidation_context,
            "system_relocate_memory_facts": svc.relocate_memory_facts,
        }[tool_name]
        return {"success": True, "result": fn(**arguments)}

    executor = MagicMock()
    executor.execute_tool = AsyncMock(side_effect=run_tool)
    service = CronJobService(
        CronJobRepository(db), tool_executor=executor, message_handler=MagicMock()
    )
    service._run_message_handler_job = AsyncMock(
        return_value={"status": "success", "response": f"Here you go:\n```json\n{moves}\n```"}
    )

    old = registry.get_agent_by_name(owner.name).backstory
    result = await service._run_recipe_job(job, MagicMock())

    # Exactly one LLM call (the decide step), made with no tools at all.
    assert service._run_message_handler_job.await_count == 1
    assert service._run_message_handler_job.await_args.kwargs["allowed_tools"] == []
    # The apply step went straight to the guarded tool and did its job.
    assert [c.kwargs["tool_name"] for c in executor.execute_tool.await_args_list] == [
        "system_get_consolidation_context",
        "system_relocate_memory_facts",
    ]
    assert registry.get_agent_by_name(owner.name).backstory.startswith(old)
    assert registry.get_agent_by_name(owner.name).backstory != old
    assert CAL_LINE not in prompts.get_value("memory")
    assert not result.get("skipped")


def test_moves_accept_raw_model_text_and_reject_garbage(env):
    svc, registry, prompts, owner, *_ = env
    text = "Sure!\n```json\n" + __import__("json").dumps([_move(owner)]) + "\n```\nDone."
    res = svc.relocate_memory_facts(text)
    assert len(res["applied"]) == 1

    bad = svc.relocate_memory_facts("I could not find anything")
    assert bad["success"] is False and "Invalid moves" in bad["error"]


def test_memory_backup_is_kept_before_changes(env):
    from src.core.repositories.settings import SettingsRepository

    svc, _, prompts, owner, _, db = env
    before = prompts.get_value("memory")
    svc.relocate_memory_facts([_move(owner)])
    assert SettingsRepository(db).get("system.memory_prompt_backup") == before


def test_no_backup_written_when_nothing_applied(env):
    from src.core.repositories.settings import SettingsRepository

    svc, _, _, owner, _, db = env
    svc.relocate_memory_facts([_move(owner, memory_excerpt="absent")])
    assert SettingsRepository(db).get("system.memory_prompt_backup") is None


# --- MCP agents: the agent row, not the server config, holds the lessons ---------


def _mcp_setup(clean_temp_db, tmp_path):
    from unittest.mock import MagicMock, patch

    from src.models.mcp import McpDiscoveredTool, McpServerConfig
    from src.services.mcp_service import McpService

    registry = AgentRegistry(clean_temp_db)
    settings_repo = MagicMock()
    settings_repo.get.return_value = "true"
    with patch.object(McpService, "_load_all_configs"):
        mcp = McpService(
            settings_repo=settings_repo,
            credentials_repo=MagicMock(),
            data_dir=str(tmp_path),
            agent_registry=registry,
        )
    cfg = McpServerConfig(
        id="maykeros_agent",
        display_name="MaykerOS Agent",
        url="https://example.com/mcp",
        auth_type="none",
        discovered_tools=[
            McpDiscoveredTool(name=n, description="d", input_schema={})
            for n in ("reminders_update", "reminders_list", "deals_list")
        ],
    )
    mcp._configs = {cfg.id: cfg}
    mcp._save_config(cfg)
    mcp._sync_agent_row(cfg)
    return mcp, cfg, registry


REMINDER_LINE = "Link a MaykerOS reminder to only one of deal, company or contact"
CRM_LINE = "MaykerOS is the CRM: companies, deals, contacts and reminders live there"


@pytest.mark.asyncio
async def test_lessons_reach_mcp_agent_and_survive_refresh_and_edit(clean_temp_db, tmp_path):
    from src.models.mcp import McpServerUpdateRequest

    mcp, cfg, registry = _mcp_setup(clean_temp_db, tmp_path)
    prompts = PromptsRepository(clean_temp_db)
    prompts.set("memory", f"{GENERAL_LINE}\n- {REMINDER_LINE}\n- {CRM_LINE}")
    svc = SystemService(db_manager=clean_temp_db)

    # The two moves from the field report: one with an addition, one with null.
    res = svc.relocate_memory_facts(
        [
            {
                "agent_name": "mcp_maykeros_agent",
                "memory_excerpt": REMINDER_LINE,
                "related_tools": ["mcp_maykeros_agent_reminders_update"],
                "backstory_addition": "Link a reminder to one of deal, company or contact.",
            },
            {
                "agent_name": "mcp_maykeros_agent",
                "memory_excerpt": CRM_LINE,
                "related_tools": ["mcp_maykeros_agent_deals_list"],
                "backstory_addition": None,
            },
        ]
    )
    assert len(res["applied"]) == 2, res
    backstory = registry.get_agent_by_name("mcp_maykeros_agent").backstory
    assert "Link a reminder to one of deal, company or contact." in backstory
    assert CRM_LINE in backstory

    # The settings page shows what is really injected, lessons included.
    (listed,) = mcp.list_servers()
    assert listed.backstory == backstory

    # A tool refresh re-syncs the row without wiping the lessons.
    mcp._sync_agent_row(cfg)
    assert registry.get_agent_by_name("mcp_maykeros_agent").backstory == backstory

    # Saving the edit form sends back what it showed: lessons are kept.
    await mcp.update_server(cfg.id, McpServerUpdateRequest(backstory=listed.backstory))
    assert registry.get_agent_by_name("mcp_maykeros_agent").backstory == backstory

    # An explicit user edit still wins.
    await mcp.update_server(cfg.id, McpServerUpdateRequest(backstory="Custom."))
    assert registry.get_agent_by_name("mcp_maykeros_agent").backstory == "Custom."


def test_default_mcp_backstory_is_reported_as_unset(clean_temp_db, tmp_path):
    mcp, cfg, registry = _mcp_setup(clean_temp_db, tmp_path)
    assert registry.get_agent_by_name("mcp_maykeros_agent").backstory
    (listed,) = mcp.list_servers()
    assert listed.backstory is None
