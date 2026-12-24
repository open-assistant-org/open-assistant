"""Focused-worker dispatch: dispatch_task(tools=[...]) sub-tasks.

A dispatched sub-task with an explicit tool list runs as a focused worker:
it gets exactly those tools (validated against the registry + enabled
settings) and a compact worker prompt, instead of deriving its tool set
from keyword-selected skills.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.tools.definitions import initialize_all_tools
from src.core.tools.registry import get_tool_registry
from src.models.plan_tools import DispatchTaskRequest
from src.models.skill import Skill
from src.services.async_task_dispatcher import AsyncTaskDispatcher
from src.services.message_handler import MessageHandler


@pytest.fixture(scope="module", autouse=True)
def _registry():
    """Populate the global tool registry once for this module."""
    initialize_all_tools()
    return get_tool_registry()


def _skill(name, tools, prompt):
    return Skill(
        id=1,
        name=name,
        display_name=name.title(),
        category="role",
        description=f"{name} agent",
        context_prompt=prompt,
        tools=tools,
        enabled=True,
        priority=9,
        intent_keywords=[],
    )


def _make_handler(skills):
    """MessageHandler with mocked services; tool registry is real."""
    skill_repo = MagicMock()
    skill_repo.get_enabled_skills.return_value = skills
    skill_repo.get_skill_by_name.side_effect = lambda name: next(
        (s for s in skills if s.name == name), None
    )

    settings_service = MagicMock()
    settings_service.get_config_with_fallback.side_effect = lambda key, default=None: default
    settings_service.settings_repo = MagicMock()
    # Every integration reports enabled so registry tools resolve in tests.
    settings_service.settings_repo.get.return_value = "true"

    handler = MessageHandler(
        skill_repo=skill_repo,
        conversation_service=MagicMock(),
        memory_service=MagicMock(),
        settings_service=settings_service,
        tool_executor=MagicMock(),
    )
    return handler


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


def test_dispatch_request_accepts_tool_list():
    req = DispatchTaskRequest(description="Do the thing", tools=["python_execute", "calculate"])
    assert req.tools == ["python_execute", "calculate"]
    assert DispatchTaskRequest(description="Do the thing").tools is None


# ---------------------------------------------------------------------------
# Tool resolution + worker prompt
# ---------------------------------------------------------------------------


def _coordinator():
    return _skill("coordinator", ["python_execute", "calculate"], "COORDINATOR_CONTEXT_PROMPT")


def test_resolve_requested_tools_maps_owners():
    handler = _make_handler(
        [
            _coordinator(),
            _skill("research", ["web_search"], "RESEARCH_CONTEXT_PROMPT"),
        ]
    )
    skills, available, unavailable = handler._resolve_requested_tools(
        ["python_execute", "web_search"]
    )
    assert available == ["python_execute", "web_search"]
    assert unavailable == []
    assert {s.name for s in skills} == {"coordinator", "research"}


def test_resolve_requested_tools_collects_all_owners():
    """Several enabled skills can list the same tool — all contribute context."""
    handler = _make_handler(
        [
            _coordinator(),
            _skill("compute", ["python_execute"], "COMPUTE_CONTEXT_PROMPT"),
        ]
    )
    skills, available, unavailable = handler._resolve_requested_tools(["python_execute"])
    assert available == ["python_execute"]
    assert unavailable == []
    assert {s.name for s in skills} == {"coordinator", "compute"}


def test_resolve_requested_tools_drops_unknown():
    handler = _make_handler([_coordinator()])
    skills, available, unavailable = handler._resolve_requested_tools(
        ["python_execute", "no_such_tool"]
    )
    assert available == ["python_execute"]
    assert unavailable == ["no_such_tool"]
    assert [s.name for s in skills] == ["coordinator"]


def test_tools_for_requested_is_minimal():
    handler = _make_handler([_coordinator()])
    tools = handler._tools_for_requested(["python_execute"])
    names = {t["function"]["name"] for t in tools}
    # Exactly the request plus the always-available meta tools.
    assert names == {"python_execute", "batch_tool", "loop_tool"}


def test_worker_prompt_is_compact_and_specific():
    handler = _make_handler([_coordinator()])
    prompt = handler._build_subtask_worker_prompt(
        goal="Compute totals from the CSV",
        skills=[_coordinator()],
        available_tools=["python_execute"],
        unavailable_tools=["no_such_tool"],
    )
    assert "# Goal\nCompute totals from the CSV" in prompt
    assert "python_execute" in prompt
    assert "COORDINATOR_CONTEXT_PROMPT" in prompt
    assert "no_such_tool" in prompt
    # No memory / soul / persona stack.
    assert "# Memory" not in prompt
    assert "# Personality" not in prompt


def test_worker_prompt_without_unavailable_tools_has_no_note():
    handler = _make_handler([_coordinator()])
    prompt = handler._build_subtask_worker_prompt(
        goal="g", skills=[], available_tools=["python_execute"], unavailable_tools=[]
    )
    assert "not available" not in prompt


def test_scheduled_ask_user_notes_skipped_for_focused_worker():
    """automations.ask_user on: focused workers get no ask_user tool and no
    scheduling notes — their prompt already forbids asking questions."""
    cron = {"type": "function", "function": {"name": "create_cron_job", "parameters": {}}}
    handler = _make_handler([_coordinator()])
    handler._cfg_bool = MagicMock(return_value=True)

    tools, prompt = handler._scheduled_questions(
        "subtask", [cron], "WORKER_PROMPT", focused_worker=True
    )
    assert prompt == "WORKER_PROMPT"
    assert not any(t["function"]["name"] == "ask_user" for t in tools)

    # Without the flag the existing behaviour is unchanged.
    _, prompt_with_note = handler._scheduled_questions("subtask", [cron], "WORKER_PROMPT")
    assert "Scheduled tasks that need the user's input" in prompt_with_note


def test_get_llm_client_prefers_worker_model_for_subtasks():
    """Subtask channel -> client built on llm.worker_model; chat channel and
    an unset worker_model keep the main model."""
    handler = _make_handler([])

    def cfg(key, default=None):
        values = {
            "llm.provider": "openrouter",
            "llm.api_key": "k",
            "llm.model": "anthropic/claude-sonnet-4.6",
            "llm.base_url": "https://openrouter.ai/api/v1",
            "llm.temperature": 0.7,
            "llm.max_tokens": 4096,
            "llm.paused": False,
            "llm.media_model": "",
            "llm.worker_model": "openai/gpt-4.1-mini",
            "llm.writer_model": "",
        }
        return values.get(key, default)

    handler.settings_service.get_config_with_fallback.side_effect = cfg

    assert handler._get_llm_client(use_worker_model=True).config.model == "openai/gpt-4.1-mini"
    assert handler._get_llm_client().config.model == "anthropic/claude-sonnet-4.6"

    # No worker model configured -> falls back to the main model.
    handler.settings_service.get_config_with_fallback.side_effect = lambda k, d=None: (
        "" if k == "llm.worker_model" else cfg(k, d)
    )
    assert handler._get_llm_client(use_worker_model=True).config.model == (
        "anthropic/claude-sonnet-4.6"
    )


# ---------------------------------------------------------------------------
# handle_message wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subtask_with_requested_tools_runs_as_focused_worker():
    handler = _make_handler([_coordinator()])
    handler._get_suspended_state = MagicMock(return_value=None)
    handler._load_context = MagicMock(
        return_value={"memory": "MEMORY", "soul": "SOUL", "recent_messages": []}
    )
    handler._generate_title = AsyncMock()
    handler._get_llm_client = MagicMock()
    handler._execute_conversation_loop = AsyncMock(
        return_value={
            "response": "done",
            "tools_executed": ["python_execute"],
            "iterations": 1,
            "stuck_detected": False,
        }
    )

    result = await handler.handle_message(
        message="Compute the totals",
        conversation_id="conv-1",
        channel="subtask",
        requested_tools=["python_execute"],
    )
    handler._get_llm_client.assert_called_once_with(use_worker_model=True)

    kwargs = handler._execute_conversation_loop.call_args.kwargs
    tool_names = {t["function"]["name"] for t in kwargs["tools"]}
    assert tool_names == {"python_execute", "batch_tool", "loop_tool"}
    # Worker prompt, not the persona stack with memory/soul.
    system_prompt = kwargs["system_prompt"]
    assert "focused task worker" in system_prompt
    assert "python_execute" in system_prompt
    assert "MEMORY" not in system_prompt
    assert "SOUL" not in system_prompt
    assert result["tools_executed"] == ["python_execute"]


@pytest.mark.asyncio
async def test_subtask_without_requested_tools_keeps_skill_selection():
    """No tools param — legacy behaviour (keyword selection) is untouched."""
    handler = _make_handler([])
    handler._get_suspended_state = MagicMock(return_value=None)
    handler._load_context = MagicMock(
        return_value={"memory": "", "soul": "", "recent_messages": []}
    )
    handler._generate_title = AsyncMock()
    handler._get_llm_client = MagicMock()
    handler._execute_conversation_loop = AsyncMock(
        return_value={
            "response": "done",
            "tools_executed": [],
            "iterations": 1,
            "stuck_detected": False,
        }
    )
    handler._select_skills = MagicMock(return_value=[])

    await handler.handle_message(
        message="Compute the totals",
        conversation_id="conv-1",
        channel="subtask",
    )

    handler._select_skills.assert_called_once()
    # Sub-tasks always run on the worker model when one is configured.
    handler._get_llm_client.assert_called_with(use_worker_model=True)


# ---------------------------------------------------------------------------
# Dispatcher pass-through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatcher_passes_tools_to_handler():
    seen = {}

    async def handler(message, channel="subtask", pinned_skill=None, requested_tools=None):
        seen["requested_tools"] = requested_tools
        seen["channel"] = channel
        return {"response": "ok", "tools_executed": []}

    d = AsyncTaskDispatcher(handler)
    tid = d.dispatch("run the numbers", tools=["python_execute"])
    await d.wait_for([tid], timeout=5)

    assert seen["channel"] == "subtask"
    assert seen["requested_tools"] == ["python_execute"]
    assert d.get_status(tid)["tools"] == ["python_execute"]


@pytest.mark.asyncio
async def test_dispatcher_without_tools_passes_none():
    seen = {}

    async def handler(message, channel="subtask", pinned_skill=None, requested_tools=None):
        seen["requested_tools"] = requested_tools
        return {"response": "ok", "tools_executed": []}

    d = AsyncTaskDispatcher(handler)
    tid = d.dispatch("just talk")
    await d.wait_for([tid], timeout=5)

    assert seen["requested_tools"] is None
    assert "tools" not in d.get_status(tid)


@pytest.mark.asyncio
async def test_dispatcher_persists_tools():
    created = []

    class _Repo:
        def create_task(self, **kwargs):
            created.append(kwargs)

        def update_task_status(self, **kwargs):
            pass

    async def handler(message, channel="subtask", pinned_skill=None, requested_tools=None):
        return {"response": "ok", "tools_executed": []}

    d = AsyncTaskDispatcher(handler, task_repo=_Repo())
    tid = d.dispatch("run the numbers", conversation_id="conv-1", tools=["python_execute"])
    await d.wait_for([tid], timeout=5)

    assert created[0]["parameters"]["tools"] == ["python_execute"]
