"""Models for adaptive planning tools (revise_plan, ask_user, dispatch_task, get_task_result)."""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

# Names of built-in specialist skills that can be pinned via dispatch_task.
# Keep this in sync with the agent_definitions table seed data.
SPECIALIST_SKILL_NAMES = [
    "research",
    "communication",
    "writer",
    "file_handler",
    "planner",
    "navigator",
    "browser",
    "system",
]


class RevisePlanRequest(BaseModel):
    """Request to revise the remaining steps in the current execution plan.

    Called by the LLM during a plan checkpoint when it determines
    the original plan needs adjustment based on intermediate results.
    """

    action: Literal["replace_remaining", "add_step", "remove_step", "skip_current"] = Field(
        description=(
            "The revision action to perform. One of: "
            "'replace_remaining' (replace all pending steps with new ones), "
            "'add_step' (insert one step after a given step number), "
            "'remove_step' (remove a pending step by number), "
            "'skip_current' (mark current step as skipped and move on)."
        )
    )
    new_steps: Optional[List[str]] = Field(
        default=None,
        description=(
            "For 'replace_remaining': list of new step descriptions to replace "
            "all pending steps. For 'add_step': a single-item list with the "
            "new step description."
        ),
    )
    step_number: Optional[int] = Field(
        default=None,
        description=(
            "For 'add_step': the step number after which to insert. "
            "For 'remove_step': the step number to remove."
        ),
    )
    reason: str = Field(description="Brief explanation of why the plan is being revised.")


class AskUserRequest(BaseModel):
    """Request to pause execution and ask the user a question.

    The LLM calls this tool when it needs clarification or a decision
    from the user before it can proceed with the plan.  Execution is
    suspended and the question is returned to the client.
    """

    question: str = Field(description="The question to ask the user. Should be clear and specific.")
    options: Optional[List[str]] = Field(
        default=None,
        description=(
            "Optional list of suggested answer choices. "
            "The user can still provide a free-form answer."
        ),
    )
    context: Optional[str] = Field(
        default=None,
        description=(
            "Brief context about why this question is being asked, "
            "so the user understands what the assistant is working on."
        ),
    )


class DispatchTaskRequest(BaseModel):
    """Request to dispatch an async sub-task.

    The sub-task runs independently with its own planning loop and tool
    access.  The caller receives a task_id immediately and can poll with
    get_task_result to retrieve the outcome.

    When ``skill`` is provided the sub-task is pinned to that specialist:
    it receives only that skill's context prompt and tools, bypassing
    keyword-based skill selection.  This is the recommended way to delegate
    work to a named specialist (e.g. 'research', 'writer').
    """

    description: str = Field(
        description=(
            "Self-contained instruction for the sub-task. Include what data sources "
            "to query, which tools to use, and what output is expected. The sub-task "
            "has no access to the parent conversation history, so be explicit."
        )
    )
    context: str = Field(
        default="",
        description=(
            "Optional context from the current conversation to pass to the sub-task "
            "(e.g. user preferences, intermediate results that inform this work). "
            "For large data, pass the FILE PATH of a saved tool result rather than inlining "
            "it — the sub-task can hand that path to tools such as create_html (context_path) "
            "or python_agent."
        ),
    )
    skill: Optional[str] = Field(
        default=None,
        description=(
            "Name of the specialist skill to run this sub-task as. "
            "When set, the sub-task uses only that skill's context prompt and tools, "
            "bypassing keyword-based skill selection. "
            f"Available specialists: {', '.join(SPECIALIST_SKILL_NAMES)}. "
            "Omit to let the sub-task perform its own automatic skill selection."
        ),
    )
    tools: Optional[List[str]] = Field(
        default=None,
        description=(
            "Minimal list of tool names this sub-task needs. When provided, the "
            "sub-task runs as a focused worker: it gets exactly these tools (plus "
            "batch_tool/loop_tool) and a compact task prompt — no agent personas. "
            "You may name ANY enabled tool in this assistant's registry, including "
            "tools you don't have yourself (e.g. 'python_execute' for a compute step, "
            "'create_html' for a report). Prefer this over omitting tools whenever "
            "the work is mechanical execution rather than open-ended research."
        ),
    )


class GetTaskResultRequest(BaseModel):
    """Request to retrieve the status and result of a dispatched sub-task."""

    task_id: str = Field(description="The task ID returned by dispatch_task.")


class WaitForTasksRequest(BaseModel):
    """Request to block until a set of dispatched sub-tasks have finished.

    Sends a progress notification back to the originating channel (WhatsApp
    or Slack) when the wait starts and a completion summary when all tasks
    have resolved.  No external notification is sent for webui requests —
    the user is watching the UI synchronously.
    """

    task_ids: Optional[List[str]] = Field(
        default=None,
        description=(
            "List of task IDs to wait for.  Omit (or pass an empty list) to "
            "wait for ALL currently-running sub-tasks."
        ),
    )
    timeout_seconds: int = Field(
        default=900,
        description=(
            "Maximum seconds to wait before returning.  A single sub-task is a "
            "full agent loop and can take several minutes, so keep this "
            "generous (the default is 900s / 15 min). Tasks still running at "
            "timeout are NOT cancelled — they keep running in the background "
            "and are reported with status 'running'; you can wait again or let "
            "their results be surfaced automatically on a later turn."
        ),
    )
    progress_message: str = Field(
        default="Working on background tasks, please wait…",
        description=(
            "Human-readable message sent back to the originating channel when "
            "the wait begins, so the user knows the assistant is still working."
        ),
    )
