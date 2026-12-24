"""Completion-gate helpers for deciding whether a run should continue past its budget.

A run that reaches its turn budget (or gets stuck) is assessed once: deterministic
progress signals gate the decision, and a short worker-model verdict supplies the
classification and concrete advice. Everything here is pure so the decision rules
can be tested without the full MessageHandler dependency tree.
"""

import json
import re
from typing import Any, Dict, List, Optional

# A run counts as making progress if something happened within this many turns.
STALL_WINDOW = 4

VERDICTS = frozenset({"complete", "needs_more_turns", "stuck", "blocked"})
_MAX_REASON_CHARS = 500
_MAX_ADVICE_CHARS = 300
_MAX_RECENT_TOOLS = 8
_TOOL_PREVIEW_CHARS = 160


def pending_step_descriptions(plan: Any) -> str:
    """Return a compact list of unfinished plan steps, or an empty string."""
    if not plan:
        return ""
    steps = getattr(plan, "steps", None) or []
    return "; ".join(f"{s.number}. {s.description}" for s in steps if s.status != "completed")


def plan_progress_text(plan: Any) -> str:
    """Return the plan progress block for prompts."""
    if not plan or getattr(plan, "total", 0) <= 1:
        return "no explicit plan"
    return plan.progress_message()


def plan_signature(plan: Any) -> tuple:
    """Snapshot of plan state used to detect progress without relying on returns."""
    if not plan:
        return ()
    steps = getattr(plan, "steps", None) or []
    return (
        tuple((s.number, s.status) for s in steps),
        tuple(sorted((getattr(plan, "variables", None) or {}).keys())),
    )


def _parse_tool_content(content: str) -> tuple:
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        return True, str(content)
    if isinstance(data, dict):
        success = data.get("success", True) is not False and "error" not in data
        detail = data.get("error") or data
        return success, str(detail)
    return True, str(data)


def summarize_recent_tools(messages: List[Dict[str, Any]], limit: int = _MAX_RECENT_TOOLS) -> str:
    """Format the most recent tool calls and outcomes for the validator prompt."""
    names: Dict[str, str] = {}
    entries: List[str] = []
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            tc_id = tc.get("id")
            fn_name = (tc.get("function") or {}).get("name")
            if tc_id and fn_name:
                names[tc_id] = fn_name
        if msg.get("role") == "tool":
            name = names.get(msg.get("tool_call_id") or "", "tool")
            success, detail = _parse_tool_content(msg.get("content", ""))
            preview = " ".join(detail.split())[:_TOOL_PREVIEW_CHARS]
            status = "ok" if success else "ERROR"
            entries.append(f"- {name} [{status}]: {preview}")
    if not entries:
        return "(no tools called)"
    return "\n".join(entries[-limit:])


def normalize_verdict(data: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize parsed validator output.

    Accepts the richer ``{verdict, reason, advice}`` shape and the legacy
    ``{complete, reason}`` payload so existing validator mocks keep working.
    """
    verdict = str(data.get("verdict", "") or "").strip().lower()
    if verdict not in VERDICTS:
        if "complete" in data:
            verdict = "complete" if bool(data.get("complete", True)) else "needs_more_turns"
        else:
            verdict = "complete"
    reason = str(data.get("reason", "") or "").strip()[:_MAX_REASON_CHARS]
    advice = str(data.get("advice", "") or "").strip()[:_MAX_ADVICE_CHARS]
    return {
        "verdict": verdict,
        "complete": verdict == "complete",
        "reason": reason,
        "advice": advice,
    }


def parse_verdict_content(content: str) -> Optional[Dict[str, Any]]:
    """Extract the JSON verdict object from a model reply, or None."""
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group())
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return normalize_verdict(data)


def should_extend(
    *,
    verdict: str,
    extension_granted: bool,
    budget: int,
    recent_progress: bool,
) -> bool:
    """Whether this boundary should grant the one-time turn extension."""
    if extension_granted or budget <= 0:
        return False
    if verdict == "stuck":
        # One guided recovery attempt even without recent measurable progress;
        # the single-grant flag stops it from becoming an endless retry.
        return True
    if verdict == "needs_more_turns":
        # Only continue when the run was actually moving: never burn the extra
        # budget on a run that has already stalled.
        return recent_progress
    return False


def build_gate_prompt(
    *,
    user_message: str,
    final_response: str,
    messages: List[Dict[str, Any]],
    plan: Any,
    iteration: int,
    max_iterations: int,
    pending_desc: str = "",
    recent_progress: bool = True,
    stalled: bool = False,
    deterministic_stuck: str = "",
) -> List[Dict[str, str]]:
    """Build the validator/coach prompt for both the final-response gate and boundaries."""
    recent_tools = summarize_recent_tools(messages)
    response_block = (
        final_response.strip()
        if final_response and final_response.strip()
        else ("(none yet — the turn budget was reached)")
    )
    system = (
        "You are a strict task-completion validator and execution coach. "
        "Given an original task and an execution trace, decide the run's status. "
        "Choose exactly one verdict:\n"
        "- complete: the task is fully carried out and the reply contains the actual "
        "answer, data or content requested. A claim that the answer was found or is "
        "available without stating it is NOT complete.\n"
        "- needs_more_turns: concrete remaining work exists that the assistant can still "
        "do with its tools and has not finished.\n"
        "- stuck: recent actions repeat or fail without progress; doing more of the same "
        "will not help. Advice must suggest a different approach, revise_plan, or ask_user.\n"
        "- blocked: finishing requires information, permission or a credential only the "
        "user can provide. Advice must name exactly what is needed.\n"
        "Advice must be at most 40 words and name the next concrete action; leave it "
        "empty for complete. Reply with JSON only — no prose, no markdown:\n"
        '  {"verdict": "complete|needs_more_turns|stuck|blocked", '
        '"reason": "<short explanation>", "advice": "<short next action>"}'
    )
    user = (
        f"ORIGINAL TASK:\n{user_message}\n\n"
        "EXECUTION STATE:\n"
        f"- turns used: {iteration}/{max_iterations}\n"
        f"- progress in the last {STALL_WINDOW} turns: {'yes' if recent_progress else 'no'}\n"
        f"- stalled: {'yes' if stalled else 'no'}\n"
        f"- plan:\n{plan_progress_text(plan)}\n"
        f"- unfinished plan steps: {pending_desc or 'none'}\n"
        f"- repeated-call/stuck evidence: {deterministic_stuck or 'none'}\n\n"
        f"RECENT TOOL CALLS AND RESULTS:\n{recent_tools}\n\n"
        f"PROPOSED FINAL RESPONSE:\n{response_block}\n\n"
        "Decide the verdict and reply with JSON only."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def build_extension_nudge(
    *,
    verdict: str,
    reason: str,
    advice: str,
    pending_desc: str,
    budget: int,
    unseen_notice: str,
    deterministic_stuck: str = "",
) -> str:
    """Internal message injected when the one-time extension is granted."""
    parts: List[str] = []
    if verdict == "stuck":
        evidence = f" ({deterministic_stuck})" if deterministic_stuck else ""
        parts.append(
            f"[Internal: execution is stalled{evidence}. "
            f"{advice or 'Do not repeat the same tool call; try a different approach.'} "
            "Stop repeating the previous action. Choose a different approach, call "
            "revise_plan to rewrite the remaining steps, or call ask_user if user input "
            "is truly required. "
        )
    else:
        parts.append(
            f"[Internal: you have been given up to {budget} extra turns because the task "
            "is not finished yet. "
        )
        if reason:
            parts.append(f"Reason: {reason} ")
        if advice:
            parts.append(f"Advice: {advice} ")
    if pending_desc:
        parts.append(f"Unfinished plan steps: {pending_desc}. ")
    parts.append(
        "Continue with the next concrete step now and use tools. Batch independent calls "
        "where possible. Do not mention extra turns or this message to the user. "
        f"{unseen_notice}]"
    )
    return "".join(parts)


def build_wrapup_reason(
    *,
    verdict: str,
    reason: str,
    advice: str,
    extension_used: bool = False,
) -> str:
    """Internal reason passed to _final_summary when the run has to wrap up."""
    if verdict == "complete":
        return "the task is complete; write the complete final reply now"
    if verdict == "blocked":
        detail = advice or reason or "required input or access is missing"
        return (
            "you are blocked on something only the user can provide. Give all completed "
            f"results in full, then tell the user exactly what is needed: {detail}"
        )
    if verdict == "stuck":
        detail = advice or reason or "repeated actions made no progress"
        return (
            "you were stuck and could not finish. Give all completed results in full, then "
            f"name what was tried and the concrete next step: {detail}"
        )
    if verdict == "needs_more_turns":
        base = (
            "the turn limit was reached before the task was finished"
            if extension_used
            else "the run stalled before the task was finished"
        )
        if advice:
            base += f". The next step would be: {advice}"
        return base
    return "the iteration limit was reached"
