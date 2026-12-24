"""Tests for the completion gate and one-time turn extension."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.config import SETTING_DEFINITIONS, ConfigCategory
from src.services.completion_gate import (
    build_extension_nudge,
    build_gate_prompt,
    build_wrapup_reason,
    normalize_verdict,
    parse_verdict_content,
    pending_step_descriptions,
    should_extend,
    summarize_recent_tools,
)
from src.services.message_handler import MessageHandler
from src.services.planner import PlanStep, PlanTracker

TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]


def _verdict(verdict, reason="", advice="", available=True):
    return {
        "verdict": verdict,
        "complete": verdict == "complete",
        "reason": reason,
        "advice": advice,
        "available": available,
    }


def _tcall(name, arguments, call_id):
    import json

    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def _handler(max_iterations=2, extension_budget=15):
    h = object.__new__(MessageHandler)
    h.settings_service = MagicMock()
    h.settings_service.get_config_with_fallback.side_effect = lambda key, default=None: {
        "llm.turn_extension_budget": extension_budget
    }.get(key, default)
    h.memory_service = MagicMock()
    h.memory_service._get_max_tokens.return_value = 100_000
    h.max_iterations = max_iterations
    h.async_task_dispatcher = MagicMock()
    h.async_task_dispatcher.collect_unreported.return_value = []
    h.async_task_dispatcher.get_running_tasks.return_value = []
    h.tool_executor = MagicMock()
    h.tool_executor.execute_tool = AsyncMock(return_value={"ok": True})
    h._find_skill_for_tool = lambda name: None
    h._validate_response = AsyncMock(return_value=_verdict("complete"))
    return h


def _llm(*turns, final_summary="Partial summary."):
    """Mock LLM replaying (text_chunks, tool_calls) per streaming call."""
    client = MagicMock()
    client.config.model = "m"
    client.config.get_media_model.return_value = "m"
    client.config.get_worker_model.return_value = "m"
    queue = list(turns)

    def _dump_tc(tc):
        return {
            "id": tc.id,
            "type": "function",
            "function": {"name": tc.function.name, "arguments": tc.function.arguments},
        }

    def _stream(on_text, **kwargs):
        if not queue:
            raise AssertionError("unexpected extra LLM call")
        chunks, tool_calls = queue.pop(0)
        for c in chunks:
            on_text(c)

        class _Msg(SimpleNamespace):
            def model_dump(self):
                return {
                    "role": "assistant",
                    "content": self.content,
                    "tool_calls": [_dump_tc(tc) for tc in (self.tool_calls or [])] or None,
                }

        message = _Msg(content="".join(chunks) or None, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client.stream_completion.side_effect = _stream
    client.complete.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=final_summary))]
    )
    return client


async def _run(handler, llm, events=None, **kwargs):
    events = events if events is not None else []

    async def _cb(event):
        events.append(event)

    return await handler._execute_conversation_loop(
        llm_client=llm,
        system_prompt="sys",
        user_message="q",
        conversation_id="conv",
        tools=TOOLS,
        recent_messages=[{"role": "user", "content": "q"}],
        event_callback=_cb,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Completion-gate helper unit tests
# ---------------------------------------------------------------------------


class TestCompletionGateHelpers:
    def test_normalize_legacy_payload(self):
        result = normalize_verdict({"complete": False, "reason": "missing data"})
        assert result["verdict"] == "needs_more_turns"
        assert result["complete"] is False
        assert result["reason"] == "missing data"

    def test_normalize_new_payload(self):
        result = normalize_verdict(
            {"verdict": "blocked", "reason": "no key", "advice": "ask for API key"}
        )
        assert result["verdict"] == "blocked"
        assert result["complete"] is False
        assert result["advice"] == "ask for API key"

    def test_parse_verdict_content_extracts_json_from_prose(self):
        parsed = parse_verdict_content(
            'Here you go:\n{"verdict": "stuck", "reason": "loop", "advice": "try another tool"}'
        )
        assert parsed["verdict"] == "stuck"
        assert parsed["advice"] == "try another tool"

    def test_parse_verdict_content_rejects_non_json(self):
        assert parse_verdict_content("not json") is None

    def test_should_extend(self):
        base = {"extension_granted": False, "budget": 15, "recent_progress": True}
        assert should_extend(verdict="needs_more_turns", **base) is True
        assert (
            should_extend(verdict="needs_more_turns", **{**base, "recent_progress": False}) is False
        )
        assert should_extend(verdict="stuck", **base) is True
        assert should_extend(verdict="stuck", **{**base, "recent_progress": False}) is True
        assert should_extend(verdict="blocked", **base) is False
        assert should_extend(verdict="complete", **base) is False
        assert (
            should_extend(verdict="needs_more_turns", **{**base, "extension_granted": True})
            is False
        )
        assert should_extend(verdict="needs_more_turns", **{**base, "budget": 0}) is False

    def test_pending_step_descriptions(self):
        plan = PlanTracker(
            steps=[
                PlanStep(number=1, description="fetch", status="completed"),
                PlanStep(number=2, description="label", status="in_progress"),
                PlanStep(number=3, description="post", status="pending"),
            ]
        )
        assert pending_step_descriptions(plan) == "2. label; 3. post"
        assert pending_step_descriptions(None) == ""

    def test_summarize_recent_tools_marks_errors(self):
        messages = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": '{"success": false, "error": "boom"}',
            },
        ]
        summary = summarize_recent_tools(messages)
        assert "lookup [ERROR]" in summary
        assert "boom" in summary

    def test_gate_prompt_includes_context(self):
        plan = PlanTracker(steps=[PlanStep(number=1, description="finish report")])
        prompt = build_gate_prompt(
            user_message="make a report",
            final_response="",
            messages=[{"role": "user", "content": "make a report"}],
            plan=plan,
            iteration=4,
            max_iterations=4,
            pending_desc="1. finish report",
            recent_progress=False,
            stalled=True,
            deterministic_stuck="repeated call: lookup",
        )
        text = "\n".join(m["content"] for m in prompt)
        assert "make a report" in text
        assert "turns used: 4/4" in text
        assert "finish report" in text
        assert "repeated call: lookup" in text
        assert "stalled: yes" in text

    def test_build_extension_nudge(self):
        nudge = build_extension_nudge(
            verdict="needs_more_turns",
            reason="one step left",
            advice="call lookup with q=b",
            pending_desc="2. label emails",
            budget=15,
            unseen_notice="UNSEEN",
        )
        assert "15 extra turns" in nudge
        assert "call lookup with q=b" in nudge
        assert "2. label emails" in nudge
        assert "UNSEEN" in nudge

    def test_build_extension_nudge_stuck(self):
        nudge = build_extension_nudge(
            verdict="stuck",
            reason="loop",
            advice="use a different tool",
            pending_desc="",
            budget=15,
            unseen_notice="UNSEEN",
            deterministic_stuck="repeated call: lookup",
        )
        assert "stalled" in nudge
        assert "repeated call: lookup" in nudge
        assert "use a different tool" in nudge

    def test_build_wrapup_reason(self):
        assert "complete" in build_wrapup_reason(verdict="complete", reason="", advice="")
        blocked = build_wrapup_reason(
            verdict="blocked", reason="missing key", advice="ask for the API key"
        )
        assert "blocked" in blocked and "ask for the API key" in blocked
        stuck = build_wrapup_reason(verdict="stuck", reason="loop", advice="try another tool")
        assert "stuck" in stuck and "try another tool" in stuck
        stopped = build_wrapup_reason(verdict="needs_more_turns", reason="", advice="next step")
        assert "turn limit" in stopped and "next step" in stopped


class TestTurnExtensionSetting:
    def test_setting_definition(self):
        d = SETTING_DEFINITIONS["llm.turn_extension_budget"]
        assert d.category == ConfigCategory.LLM
        assert d.ui_widget == "number"
        assert d.default_value == 15
        assert d.min_value == 0 and d.max_value == 50
        assert d.env_var_name == "LLM_TURN_EXTENSION_BUDGET"


# ---------------------------------------------------------------------------
# Validator parsing
# ---------------------------------------------------------------------------


class TestValidatorParsing:
    @pytest.mark.asyncio
    async def test_parses_new_verdict(self):
        llm = MagicMock()
        llm.config.get_worker_model.return_value = "m"
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"verdict": "needs_more_turns", "reason": "step 2 left", '
                        '"advice": "call lookup"}'
                    )
                )
            ]
        )
        with patch(
            "src.services.message_handler.run_llm_blocking", AsyncMock(return_value=response)
        ):
            result = await MessageHandler._validate_response(llm, "task", "resp", [])
        assert result["verdict"] == "needs_more_turns"
        assert result["complete"] is False
        assert result["advice"] == "call lookup"
        assert result["available"] is True

    @pytest.mark.asyncio
    async def test_failure_marks_unavailable(self):
        llm = MagicMock()
        llm.config.get_worker_model.return_value = "m"
        with patch(
            "src.services.message_handler.run_llm_blocking",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            result = await MessageHandler._validate_response(llm, "task", "resp", [])
        assert result["complete"] is True
        assert result["available"] is False


# ---------------------------------------------------------------------------
# Loop integration
# ---------------------------------------------------------------------------


class TestTurnExtensionLoop:
    @pytest.mark.asyncio
    async def test_extension_continues_then_finishes(self):
        h = _handler(max_iterations=2)
        h._validate_response = AsyncMock(
            side_effect=[
                _verdict("needs_more_turns", reason="one step remains", advice="call lookup"),
                _verdict("complete"),
            ]
        )
        llm = _llm(
            ([""], [_tcall("lookup", {"q": "a"}, "c1")]),
            ([""], [_tcall("lookup", {"q": "b"}, "c2")]),
            (["All", " done."], None),
        )
        events = []
        result = await _run(h, llm, events)
        assert result["response"] == "All done."
        assert result["iterations"] == 3
        assert h._validate_response.await_args_list[0].kwargs["iteration"] == 2
        third_call = llm.stream_completion.call_args_list[2].kwargs["messages"]
        assert any("extra turns" in (m.get("content") or "") for m in third_call)

    @pytest.mark.asyncio
    async def test_extension_disabled_by_zero_budget(self):
        h = _handler(max_iterations=2, extension_budget=0)
        h._validate_response = AsyncMock(
            return_value=_verdict(
                "needs_more_turns", reason="one step remains", advice="call lookup"
            )
        )
        llm = _llm(
            ([""], [_tcall("lookup", {"q": "a"}, "c1")]),
            ([""], [_tcall("lookup", {"q": "b"}, "c2")]),
            final_summary="Stopped at limit.",
        )
        result = await _run(h, llm)
        assert result["response"] == "Stopped at limit."
        assert result["iterations"] == 2
        assert h._validate_response.await_count == 1

    @pytest.mark.asyncio
    async def test_extension_is_granted_only_once(self):
        h = _handler(max_iterations=2, extension_budget=2)
        h._validate_response = AsyncMock(
            return_value=_verdict("needs_more_turns", reason="still working", advice="keep going")
        )
        llm = _llm(
            ([""], [_tcall("lookup", {"q": "a"}, "c1")]),
            ([""], [_tcall("lookup", {"q": "b"}, "c2")]),
            ([""], [_tcall("lookup", {"q": "c"}, "c3")]),
            ([""], [_tcall("lookup", {"q": "d"}, "c4")]),
            final_summary="Partial summary.",
        )
        result = await _run(h, llm)
        assert result["response"] == "Partial summary."
        assert result["iterations"] == 4
        assert h._validate_response.await_count == 2

    @pytest.mark.asyncio
    async def test_blocked_does_not_extend_and_asks_user(self):
        h = _handler(max_iterations=2)
        h._validate_response = AsyncMock(
            return_value=_verdict(
                "blocked", reason="missing API key", advice="ask the user for the API key"
            )
        )
        llm = _llm(
            ([""], [_tcall("lookup", {"q": "a"}, "c1")]),
            ([""], [_tcall("lookup", {"q": "b"}, "c2")]),
            final_summary="I need your API key.",
        )
        result = await _run(h, llm)
        assert result["response"] == "I need your API key."
        assert result["iterations"] == 2
        assert h._validate_response.await_count == 1
        summary_messages = llm.complete.call_args_list[0].kwargs["messages"]
        assert "ask the user for the API key" in summary_messages[-1]["content"]

    @pytest.mark.asyncio
    async def test_unavailable_validator_does_not_extend(self):
        h = _handler(max_iterations=2)
        h._validate_response = AsyncMock(return_value=_verdict("complete", available=False))
        llm = _llm(
            ([""], [_tcall("lookup", {"q": "a"}, "c1")]),
            ([""], [_tcall("lookup", {"q": "b"}, "c2")]),
            final_summary="Best effort answer.",
        )
        result = await _run(h, llm)
        assert result["response"] == "Best effort answer."
        assert result["iterations"] == 2
        assert h._validate_response.await_count == 1
        summary_messages = llm.complete.call_args_list[0].kwargs["messages"]
        assert "turn limit was reached" in summary_messages[-1]["content"]
        assert "task is complete" not in summary_messages[-1]["content"]

    @pytest.mark.asyncio
    async def test_stalled_run_without_progress_does_not_extend(self):
        h = _handler(max_iterations=5)
        h.tool_executor.execute_tool = AsyncMock(return_value={"success": False, "error": "boom"})
        h._validate_response = AsyncMock(
            return_value=_verdict("needs_more_turns", reason="still working", advice="keep going")
        )
        turns = [([""], [_tcall("lookup", {"q": f"q{i}"}, f"c{i}")]) for i in range(5)]
        llm = _llm(*turns, final_summary="Partial results only.")
        result = await _run(h, llm)
        assert result["response"] == "Partial results only."
        assert result["iterations"] == 5
        assert h._validate_response.await_count == 1
        kwargs = h._validate_response.await_args_list[0].kwargs
        assert kwargs["recent_progress"] is False
        assert kwargs["stalled"] is True

    @pytest.mark.asyncio
    async def test_stuck_gets_one_recovery_attempt(self):
        h = _handler(max_iterations=6)
        h._validate_response = AsyncMock(
            side_effect=[
                _verdict("stuck", reason="repeating lookup", advice="stop repeating lookup"),
                _verdict("complete"),
            ]
        )
        same = _tcall("lookup", {"q": "a"}, "c1")
        llm = _llm(
            ([""], [same]),
            ([""], [same]),
            ([""], [same]),
            (["Here is the answer."], None),
        )
        result = await _run(h, llm)
        assert result["response"] == "Here is the answer."
        assert result["iterations"] == 4
        assert result["stuck_detected"] is True
        first = h._validate_response.await_args_list[0].kwargs
        assert "repeated call: lookup" in first["deterministic_stuck"]
        fourth_call = llm.stream_completion.call_args_list[3].kwargs["messages"]
        assert any("stalled" in (m.get("content") or "") for m in fourth_call)

    @pytest.mark.asyncio
    async def test_second_stuck_wraps_up(self):
        h = _handler(max_iterations=10)
        h._validate_response = AsyncMock(
            return_value=_verdict("stuck", reason="repeating lookup", advice="try another tool")
        )
        same = _tcall("lookup", {"q": "a"}, "c1")
        turns = [([""], [same]) for _ in range(5)] + [(["Still checking..."], [same])]
        llm = _llm(*turns, final_summary="Could not finish.")
        events = []
        result = await _run(h, llm, events)
        assert result["response"] == "Could not finish."
        assert result["iterations"] == 6
        assert h._validate_response.await_count == 2
        # The streamed preamble of the stuck iteration is withdrawn before wrap-up.
        assert any(e["type"] == "text_reset" for e in events)
        last_delta = max(i for i, e in enumerate(events) if e["type"] == "text_delta")
        assert any(e["type"] == "text_reset" for e in events[last_delta + 1 :])

    @pytest.mark.asyncio
    async def test_resume_preserves_extension_state(self):
        h = _handler(max_iterations=5)
        h._validate_response = AsyncMock(return_value=_verdict("complete"))
        llm = _llm((["Resumed answer."], None))
        result = await _run(
            h,
            llm,
            resume_messages=[{"role": "user", "content": "q"}],
            resume_iteration=10,
            resume_effective_max_iterations=30,
            resume_extension_granted=True,
            resume_last_progress_iteration=10,
            resume_trace_start=0,
        )
        assert result["response"] == "Resumed answer."
        assert result["iterations"] == 11

    @pytest.mark.asyncio
    async def test_suspend_state_keeps_extension_fields(self):
        h = _handler(max_iterations=5)
        llm = _llm(
            ([""], [_tcall("ask_user", {"question": "Which file?"}, "c1")]),
        )
        result = await _run(
            h,
            llm,
            resume_messages=[{"role": "user", "content": "q"}],
            resume_iteration=10,
            resume_effective_max_iterations=30,
            resume_extension_granted=True,
            resume_last_progress_iteration=10,
            resume_trace_start=0,
        )
        assert result["awaiting_input"] is True
        state = result["suspended_state"]
        assert state["effective_max_iterations"] == 30
        assert state["extension_granted"] is True
        assert state["last_progress_iteration"] >= 10
