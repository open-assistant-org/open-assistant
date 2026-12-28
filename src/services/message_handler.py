"""Message handler service for skills-based LLM orchestration."""

import asyncio
import json
import os
import re
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.core.concurrency import run_llm_blocking
from src.core.llm_client import LLMClient, LLMConfig
from src.core.repositories.skill import SkillRepository
from src.core.tool_events import bind_emitter
from src.core.tools.executor import ToolExecutor
from src.core.tools.registry import get_tool_registry
from src.core.transparency_logger import transparency_logger
from src.core.turn_context import bind_turn
from src.core.usage_source import source_for_message, usage_source
from src.models.skill import Skill
from src.services import running_turns
from src.services.completion_gate import (
    STALL_WINDOW,
    build_extension_nudge,
    build_gate_prompt,
    build_wrapup_reason,
    normalize_verdict,
    parse_verdict_content,
    pending_step_descriptions,
    plan_signature,
    should_extend,
)
from src.services.conversation import ConversationService
from src.services.memory import MemoryService
from src.services.plan_helpers import (
    deserialize_messages,
    handle_revise_plan,
    serialize_messages,
)
from src.services.async_task_dispatcher import AsyncTaskDispatcher
from src.services.planner import Planner, PlanTracker
from src.services.settings import SettingsService
from src.services.tool_trace import (
    RECALL_TOOL_DEF,
    RECALL_TOOL_NAME,
    TRACE_KEY,
    build_tool_trace,
    expand_history,
)
from src.utils.json_utils import try_repair_json
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Extra iterations granted to the coordinator purely for sub-task coordination
# (dispatch_task / wait_for_tasks).  These tools shouldn't consume the same
# budget as real work — otherwise the coordinator exhausts its iterations while
# waiting on slow sub-tasks and returns before their results are collected.
MAX_COORDINATION_ITERATIONS = 20

# Only the final reply (the one without tool calls) reaches the user. Text the
# model writes alongside tool calls, or in a reply a nudge rejects, is a draft
# that is withdrawn (text_reset) and never stored. The model has to be told so,
# otherwise it later writes "delivered in my replies above" for content the
# user never saw.
UNSEEN_NOTICE = (
    "The user has NOT seen your previous message; only your final reply is shown "
    "to them, so it must restate all results in full."
)

# Added to the ask_user result when a suspended run resumes: the replayed
# history still holds drafts the user never saw.
RESUME_NOTICE = (
    "The user has only seen the message that asked this question. Anything else "
    "you wrote earlier in this task was not shown to them; restate it in full in "
    "your final reply if it is still relevant. If the answer is not a reply to "
    "your question, treat it as a new request."
)

# Added to the system prompt of scheduled runs when they may ask questions.
SCHEDULED_ASK_USER_NOTE = (
    "\n\n## Scheduled run\n"
    "This is a scheduled task: nobody is watching it live. If you cannot continue "
    "well without a decision or information from the user, call ask_user. The run "
    "pauses until the user answers, then continues right here with their answer and "
    "everything you have done so far. Use ask_user for questions rather than "
    "sending them a message, and only ask when it really matters."
)

# Tools that create or change scheduled tasks: when one is offered, the assistant
# is writing prompts that a scheduled run will follow.
SCHEDULING_TOOLS = frozenset({"create_cron_job", "update_cron_job", "schedule_task"})

# Added to the system prompt of chats that can create or change scheduled tasks,
# when scheduled runs may ask questions. Without it the assistant doesn't know a run
# can pause, and writes "reply with the question" steps the user never sees.
SCHEDULING_ASK_USER_NOTE = (
    "\n\n## Scheduled tasks that need the user's input\n"
    "Scheduled runs (cron jobs and one-time tasks) can pause and ask the user a "
    "question with ask_user. The run waits in its own conversation (the hosted chat "
    "app lists it and notifies the user), and their answer resumes it with "
    "everything it did so far. A plain reply from a scheduled run just stays in that "
    "run's conversation: nobody is told about it.\n"
    "When a job or task needs a decision or information from the user:\n"
    "- In the step or prompt that needs the input, tell the run to call ask_user "
    "with the question (and options, if it has some), then to continue with the "
    "answer. Never tell it not to call ask_user.\n"
    "- Leave delivery_channel empty. There is no 'webui' delivery channel; only a "
    "run without one is listed in the chat app for the user to answer.\n"
    "- In a recipe, make the step that asks the last step: each step runs in its "
    "own conversation and later steps do not wait for the answer."
)

# A text-only reply at least this long, given after a plan nudge already fired,
# is accepted as the answer instead of nudging again.
SUBSTANTIVE_REPLY_CHARS = 200


class MessageHandler:
    """
    Core message orchestration service.

    - Single LLM process with full context preservation
    - Skill-based context selection
    - Iterative tool calling loop with stuck detection
    - Direct tool execution
    """

    def __init__(
        self,
        skill_repo: SkillRepository,
        conversation_service: ConversationService,
        memory_service: MemoryService,
        settings_service: SettingsService,
        tool_executor: ToolExecutor,
        max_iterations: int = 15,
        max_skills_per_request: int = 5,
        task_repo=None,
    ):
        self.skill_repo = skill_repo
        self.conversation_service = conversation_service
        self.memory_service = memory_service
        self.settings_service = settings_service
        self.tool_executor = tool_executor
        self.max_iterations = max_iterations
        self.max_skills_per_request = max_skills_per_request
        self.tool_registry = get_tool_registry()

        # Dispatcher for async sub-tasks — bound to this handler instance so
        # sub-tasks share the same services and configuration.
        # task_repo (AgentTaskRepository) is optional; when present, every
        # dispatched sub-task is persisted to the agent_tasks table.
        self.async_task_dispatcher = AsyncTaskDispatcher(self.handle_message, task_repo=task_repo)

        logger.info(
            f"MessageHandler initialized (max_iterations={max_iterations}, "
            f"max_skills={max_skills_per_request})"
        )

    # Tool names for adaptive planning — injected when a plan is active.
    # dispatch_task / wait_for_tasks / get_task_result enable parallel sub-task execution.
    PLAN_TOOLS = {
        "revise_plan",
        "ask_user",
        "dispatch_task",
        "get_task_result",
        "wait_for_tasks",
    }

    @staticmethod
    async def _emit(callback: Optional[Callable[[dict], Awaitable[None]]], event: dict) -> None:
        """Fire an SSE progress event, swallowing any callback errors."""
        if callback:
            try:
                await callback(event)
            except Exception:
                pass

    @staticmethod
    def _withhold(messages: List[Dict[str, Any]], text: str, instruction: str) -> None:
        """Record a rejected reply plus the nudge, marking the reply as unseen."""
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": f"{instruction} {UNSEEN_NOTICE}"})

    @staticmethod
    async def _final_summary(
        llm_client: LLMClient,
        messages: List[Dict[str, Any]],
        reason: str,
        pending_desc: str = "",
    ) -> str:
        """Force a tool-less final reply that carries the results, not a status report."""
        prompt = (
            f"[Internal: {reason} Write your final reply to the user now. "
            "It must contain the complete answer: every result, list, draft or piece of "
            "content produced during this task, written out in full (not referenced). "
            f"{UNSEEN_NOTICE} "
        )
        if pending_desc:
            prompt += f"Then add one short line naming the steps not completed: {pending_desc}. "
        prompt += "Do NOT call tools. Do NOT repeat this message verbatim.]"
        messages.append({"role": "user", "content": prompt})
        resp = await run_llm_blocking(
            llm_client.complete,
            messages=messages,
            model_override=llm_client.config.get_worker_model(),
        )
        return (resp.choices[0].message.content if resp.choices else None) or ""

    # Minimum gap between text_delta events. Tokens arriving faster than this
    # are coalesced, which keeps the SSE frame count (each padded to ~8 KB for
    # nginx flushing) low without visibly slowing the stream.
    TEXT_DELTA_INTERVAL = 0.1

    async def _stream_llm(
        self,
        llm_client: LLMClient,
        event_callback: Callable[[dict], Awaitable[None]],
        **kwargs: Any,
    ) -> Tuple[Any, bool]:
        """Run one LLM call with streaming, emitting ``text_delta`` events.

        Returns ``(response, streamed)`` where *streamed* says whether any text
        reached the client (so the caller knows to emit ``text_reset`` if that
        text turns out not to be the final answer).
        """
        loop = asyncio.get_running_loop()
        emits: List[asyncio.Future] = []
        buffer: List[str] = []
        last_flush = 0.0
        streamed = False

        def _flush() -> None:
            nonlocal streamed
            if not buffer:
                return
            event = {"type": "text_delta", "delta": "".join(buffer)}
            buffer.clear()
            streamed = True
            # Called from the LLM worker thread: hand the event to the loop.
            # Callbacks run FIFO, so deltas keep their order.
            loop.call_soon_threadsafe(
                lambda: emits.append(asyncio.ensure_future(self._emit(event_callback, event)))
            )

        def _on_text(delta: str) -> None:
            nonlocal last_flush
            buffer.append(delta)
            now = time.monotonic()
            if now - last_flush >= self.TEXT_DELTA_INTERVAL:
                last_flush = now
                _flush()

        def _call() -> Any:
            try:
                return llm_client.stream_completion(on_text=_on_text, **kwargs)
            finally:
                _flush()

        response = await run_llm_blocking(_call)
        # The executor future resolves via the same thread-safe callback queue,
        # so every delta has been scheduled by now; wait for them to land
        # before the caller emits anything else.
        if emits:
            await asyncio.gather(*emits)
        return response, streamed

    async def handle_message(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        channel: str = "webui",
        contact_identifier: Optional[str] = None,
        max_idle_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        image_base64: Optional[str] = None,
        image_mimetype: Optional[str] = None,
        event_callback: Optional[Callable[[dict], Awaitable[None]]] = None,
        pinned_skill: Optional[str] = None,
        requested_tools: Optional[List[str]] = None,
        reply_thread_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Handle a user message, attributing its LLM usage to where it came from.

        Sub-tasks keep the source of the request that started them. See
        :meth:`_handle_message` for the arguments and the return value.
        """
        args = (
            message,
            conversation_id,
            channel,
            contact_identifier,
            max_idle_seconds,
            metadata,
            image_base64,
            image_mimetype,
            event_callback,
            pinned_skill,
            requested_tools,
            reply_thread_ts,
        )
        if channel == "subtask":
            return await self._handle_message(*args)
        with usage_source(*source_for_message(channel, metadata)):
            return await self._handle_message(*args)

    async def _handle_message(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        channel: str = "webui",
        contact_identifier: Optional[str] = None,
        max_idle_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        image_base64: Optional[str] = None,
        image_mimetype: Optional[str] = None,
        event_callback: Optional[Callable[[dict], Awaitable[None]]] = None,
        pinned_skill: Optional[str] = None,
        requested_tools: Optional[List[str]] = None,
        reply_thread_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Handle a user message through the skills-based LLM system.

        If the conversation has a suspended execution (``awaiting_input``),
        the user's message is treated as the answer and the loop is resumed
        with the full prior context preserved.

        Args:
            message: User message text
            conversation_id: Optional existing conversation ID
            channel: Message channel (webui, whatsapp, system)
            contact_identifier: Contact identifier for conversation lookup
            max_idle_seconds: Max idle time before creating new conversation
            metadata: Optional metadata dict
            image_base64: Optional base64-encoded image data for vision
            image_mimetype: Optional MIME type of the image
            reply_thread_ts: Optional Slack thread timestamp.  When set,
                out-of-band progress notifications are posted inside that
                thread instead of at the channel root.
            pinned_skill: Optional specialist skill name. When set (dispatched
                sub-tasks), keyword-based skill selection is bypassed and the
                sub-task runs with only that skill's context prompt and tools.
            requested_tools: Optional explicit list of tool names for a
                dispatched sub-task. When set (and no pinned skill), the
                sub-task runs as a focused worker: it gets exactly these
                tools (validated against the registry and enabled settings)
                and a compact worker prompt instead of full agent personas.

        Returns:
            Dictionary with response, conversation_id, skills_used,
            tools_executed, iterations, stuck_detected.
            May also contain ``pending_input`` when ``ask_user`` suspends
            execution.
        """
        logger.info(
            f"Processing message: channel={channel}, length={len(message)}, "
            f"conversation_id={conversation_id}"
        )

        try:
            # Step 1: Get or create conversation
            logger.debug("Step 1: Getting/creating conversation...")
            conversation = self.conversation_service.create_or_get_conversation(
                channel=channel,
                contact_identifier=contact_identifier,
                conversation_id=conversation_id,
                max_idle_seconds=max_idle_seconds,
            )
            conv_id = conversation["conversation_id"]
            logger.debug(f"Conversation ID: {conv_id}")

            # Step 1b: Handle /cancel command — stop all running threads,
            # clear any suspended ask_user state, and let the user continue
            # in the same conversation from a clean slate.
            if message.strip() == "/cancel":
                # A chat turn that outlived its connection stops here too
                running_turns.cancel(conv_id)
                cancelled = self.async_task_dispatcher.cancel_all_for_conversation(conv_id)
                # Clear any suspended ask_user state so the next message is
                # treated as a fresh request rather than a resumed execution.
                self._clear_suspended_state(conv_id)
                n = len(cancelled)
                if n:
                    cancel_note = (
                        f"Cancelled {n} background task{'s' if n != 1 else ''} "
                        f"({', '.join(cancelled)}). "
                    )
                else:
                    cancel_note = ""
                response_text = (
                    f"⛔ {cancel_note}All ongoing work has been stopped. "
                    "You can start a new request whenever you're ready."
                )
                self.conversation_service.add_message(
                    conversation_id=conv_id,
                    role="user",
                    content=message,
                    metadata={"source": "cancel_command"},
                )
                self.conversation_service.add_message(
                    conversation_id=conv_id,
                    role="assistant",
                    content=response_text,
                    metadata={"cancelled_tasks": cancelled},
                )
                logger.info(f"/cancel: stopped {n} task(s) in conversation {conv_id}: {cancelled}")
                return {
                    "response": response_text,
                    "conversation_id": conv_id,
                    "skills_used": [],
                    "tools_executed": [],
                    "iterations": 0,
                    "stuck_detected": False,
                    "cancelled": True,
                    "cancelled_tasks": cancelled,
                }

            # Step 1c: Handle /clear command — start a fresh conversation,
            # leaving the existing one intact as history.
            if message.strip() == "/clear":
                new_conv_id = str(uuid4())
                self.conversation_service.conversation_repo.create(
                    conversation_id=new_conv_id,
                    channel=channel,
                    contact_identifier=contact_identifier,
                )
                logger.info(
                    f"/clear: new conversation {new_conv_id} started "
                    f"(channel={channel}, previous={conv_id})"
                )
                return {
                    "response": "Conversation cleared.",
                    "conversation_id": new_conv_id,
                    "skills_used": [],
                    "tools_executed": [],
                    "iterations": 0,
                    "stuck_detected": False,
                    "cleared": True,
                }

            # Step 1d: Check for suspended execution (ask_user resumption)
            suspended_result = self._get_suspended_state(conv_id)
            if suspended_result and channel == "system":
                # A scheduled prompt is never an answer: leave the question
                # open in its own conversation and run this one in a new one.
                # Later runs for the same contact pick the newest conversation.
                waiting_id = conv_id
                conv_id = str(uuid4())
                self.conversation_service.conversation_repo.create(
                    conversation_id=conv_id,
                    channel=channel,
                    contact_identifier=contact_identifier,
                )
                suspended_result = None
                logger.info(
                    f"Conversation {waiting_id} is waiting for an answer; "
                    f"scheduled run continues in {conv_id}"
                )
            if suspended_result:
                suspended_state, suspended_msg_id = suspended_result
                logger.info("Resuming suspended execution with user's answer")
                return await self._resume_suspended_execution(
                    conv_id=conv_id,
                    user_answer=message,
                    suspended_state=suspended_state,
                    suspended_message_id=suspended_msg_id,
                    metadata=metadata,
                    channel=channel,
                    contact_identifier=contact_identifier,
                    event_callback=event_callback,
                    reply_thread_ts=reply_thread_ts,
                )

            # Step 2: Store user message
            logger.debug("Step 2: Storing user message...")
            # Count only user messages: system/transparency rows can be stored earlier.
            # Two simultaneous first messages may both pass this check; that only
            # starts a second title task, which won't overwrite an existing title.
            is_first_message = (
                channel != "subtask"
                and self.conversation_service.message_repo.count_messages(conv_id, role="user") == 0
            )
            user_msg = self.conversation_service.add_message(
                conversation_id=conv_id,
                role="user",
                content=message,
                metadata=metadata,
            )
            # Sub-tasks keep the turn they were started from
            if channel != "subtask" and user_msg.get("message_id"):
                bind_turn(conv_id, user_msg["message_id"])

            # Step 2b: Generate a short title in the background (worker model)
            if is_first_message:
                # Title what the person typed, not the file context or speaker prefix added to it
                typed = (metadata or {}).get("display_text")
                asyncio.create_task(
                    self._generate_title(
                        conv_id, typed if isinstance(typed, str) and typed else message
                    )
                )

            # Step 3: Load context (memory, soul, recent messages)
            logger.debug("Step 3: Loading context...")
            context = self._load_context(conv_id)
            logger.debug(
                f"Context loaded: memory={len(context.get('memory', ''))} chars, "
                f"soul={len(context.get('soul', ''))} chars, "
                f"recent_messages={len(context.get('recent_messages', []))}"
            )

            # Step 4: Select relevant skills.
            # When this call comes from a dispatched sub-task with a pinned
            # specialist skill, bypass keyword-based selection and use only
            # that skill's context-prompt and tools.
            logger.debug("Step 4: Selecting skills...")
            focused_worker = False
            available_requested: List[str] = []
            unavailable_requested: List[str] = []
            if pinned_skill:
                pinned = self.skill_repo.get_skill_by_name(pinned_skill)
                if pinned:
                    selected_skills = [pinned]
                    logger.info(
                        f"Sub-task pinned to specialist skill '{pinned_skill}'; "
                        "bypassing keyword selection"
                    )
                else:
                    logger.warning(
                        f"Pinned skill '{pinned_skill}' not found in DB; "
                        "falling back to keyword selection"
                    )
                    selection_message = self._contextualize_message_for_skill_selection(
                        message, context.get("recent_messages", [])
                    )
                    selected_skills = self._select_skills(
                        selection_message, conversation_id=conv_id
                    )
            elif requested_tools:
                # Focused-worker sub-task: run with exactly the requested
                # tools instead of whatever keyword-selected skills happen
                # to carry. The skills owning those tools still contribute
                # their context prompts, so admin-configured tool
                # instructions follow the tools automatically.
                focused_worker = True
                owning_skills, available_requested, unavailable_requested = (
                    self._resolve_requested_tools(requested_tools)
                )
                selected_skills = owning_skills
                logger.info(
                    f"Sub-task running as focused worker: tools={available_requested}"
                    + (f" (unavailable: {unavailable_requested})" if unavailable_requested else "")
                )
            else:
                selection_message = self._contextualize_message_for_skill_selection(
                    message, context.get("recent_messages", [])
                )
                selected_skills = self._select_skills(selection_message, conversation_id=conv_id)
            logger.debug(
                f"Selected {len(selected_skills)} skills: {[s.name for s in selected_skills]}"
            )

            # Step 5: Build system prompt
            logger.debug("Step 5: Building system prompt...")
            if focused_worker:
                system_prompt = self._build_subtask_worker_prompt(
                    message, selected_skills, available_requested, unavailable_requested
                )
            else:
                system_prompt = self._build_system_prompt(selected_skills, context)
            logger.debug(f"System prompt: {len(system_prompt)} chars")

            # Persist the system prompt once per conversation as an internal
            # transparency row (visibility only; billing-neutral). Excluded from
            # history re-sent to the LLM via the is_internal filter.
            transparency_logger.log(
                conv_id, "system_prompt", system_prompt, role="system", once=True
            )

            # Step 6: Get tools from selected skills
            logger.debug("Step 6: Getting tools...")
            if focused_worker:
                tools = self._tools_for_requested(available_requested)
            else:
                tools = self._get_tools_from_skills(selected_skills)
            allowed_tools = (metadata or {}).get("allowed_tools")
            tools = self._restrict_tools(tools, allowed_tools)
            logger.debug(f"Available tools: {len(tools)}")

            # Step 7: Get LLM client
            logger.debug("Step 7: Creating LLM client...")
            # Dispatched sub-tasks run on the configured worker model.
            llm_client = self._get_llm_client(use_worker_model=(channel == "subtask"))
            logger.debug("LLM client created")

        except Exception as e:
            logger.error(
                f"Error in message setup (step failed before LLM call): "
                f"{type(e).__name__}: {str(e)}",
                exc_info=True,
            )
            raise

        # Step 8: Optionally generate a plan for complex requests
        plan: Optional[PlanTracker] = None
        try:
            # Group threads wrap the request in a roster + transcript prompt;
            # the planner's length/verb heuristics fire on that wrapper rather
            # than on what was asked, producing plans unrelated to the request.
            if (
                channel != "group"
                and not focused_worker
                and tools
                and Planner.should_plan(message, selected_skills)
            ):
                logger.info("Complex request detected — generating plan")

                # Give the planner ALL enabled skills so it can plan across
                # skill boundaries, even when keyword matching selected a subset.
                all_enabled_skills = self.skill_repo.get_enabled_skills()

                # Pre-inject plan tools (including dispatch_task / get_task_result)
                # so the planner is aware of async delegation as an option.
                planner_tools = self._inject_plan_tools(list(tools))

                plan = await Planner.generate_plan(
                    llm_client,
                    message,
                    planner_tools,
                    skills=all_enabled_skills,
                    conversation_id=conv_id,
                )
                logger.info(f"Plan generated with {plan.total} steps")

                if plan.total > 1:
                    # The plan may reference tools from skills that weren't
                    # selected by keyword matching.  Expand the skill set,
                    # system prompt, and tool list so the execution loop has
                    # every tool and backstory the plan might need.
                    selected_skills, system_prompt, tools = self._expand_skills_for_plan(
                        plan,
                        selected_skills,
                        context,
                    )
        except Exception as e:
            # Planning is best-effort; if it fails we proceed without a plan
            logger.warning(f"Plan generation failed, proceeding without plan: {e}")

        # Inject adaptive planning + async-dispatch tools when:
        # - a multi-step plan is active, OR
        # - ≥2 skills were selected (multi-service request that may benefit
        #   from parallel fan-out even without an explicit plan), OR
        # - this is not a pinned or focused-worker sub-task (both are single
        #   focused executions that don't need to delegate further).
        should_inject_dispatch = (plan and plan.total > 1) or (
            not pinned_skill and not focused_worker and len(selected_skills) >= 2
        )
        if should_inject_dispatch:
            tools = self._inject_plan_tools(tools)
            logger.debug(
                "Injected plan+dispatch tools "
                f"(plan_steps={plan.total if plan else 0}, "
                f"skills={len(selected_skills)}, pinned={pinned_skill})"
            )

        tools, system_prompt = self._scheduled_questions(
            channel, tools, system_prompt, focused_worker
        )
        # Plan/dispatch/ask_user/recall injection above must not widen a restricted run.
        tools = self._restrict_tools(tools, allowed_tools)

        # Re-insert tool results from recent turns so follow-ups needn't re-fetch them.
        history_messages, recall_index = self._prepare_tool_replay(
            context.get("recent_messages", []), system_prompt, channel
        )
        if recall_index and not any(t["function"]["name"] == RECALL_TOOL_NAME for t in tools):
            tools = [*tools, RECALL_TOOL_DEF]

        # Step 9: Execute conversation loop
        try:
            result = await self._execute_conversation_loop(
                llm_client=llm_client,
                system_prompt=system_prompt,
                user_message=message,
                conversation_id=conv_id,
                tools=tools,
                recent_messages=context.get("recent_messages", []),
                history_messages=history_messages,
                recall_index=recall_index,
                image_base64=image_base64,
                image_mimetype=image_mimetype,
                plan=plan,
                channel=channel,
                contact_identifier=contact_identifier,
                reply_thread_ts=reply_thread_ts,
                event_callback=event_callback,
            )
        except Exception as e:
            logger.error(f"Error in conversation loop: {type(e).__name__}: {str(e)}", exc_info=True)

            # Detect image/media model mismatch (e.g. OpenRouter 404 for vision)
            error_msg = str(e)
            if "image input" in error_msg.lower() or "vision" in error_msg.lower():
                error_response = (
                    "The current model does not support image input. "
                    "Please configure a vision-capable model in Settings > LLM > Media Model "
                    "(e.g. anthropic/claude-3.5-sonnet)."
                )
            else:
                error_response = (
                    f"I encountered an error while processing your request: {type(e).__name__}: {error_msg}\n\n"
                    "Please try again or rephrase your request."
                )
            self.conversation_service.add_message(
                conversation_id=conv_id,
                role="assistant",
                content=error_response,
                metadata={"error": str(e), "error_type": type(e).__name__},
            )
            return {
                "response": error_response,
                "conversation_id": conv_id,
                "skills_used": [s.name for s in selected_skills],
                "tools_executed": [],
                "iterations": 0,
                "stuck_detected": False,
                "error": str(e),
            }

        # Step 10: Store assistant response (unless suspended for user input)
        if result.get("awaiting_input"):
            # Execution was suspended by ask_user — persist suspended state
            # and return the question to the caller without storing a final
            # assistant message.
            self._save_suspended_state(
                conv_id,
                result["suspended_state"],
                question=result["response"] or result["pending_input"]["question"],
                pending_input=result["pending_input"],
            )
            logger.info(
                f"Execution suspended for user input: {result['pending_input']['question']}"
            )
            return {
                "response": result["response"],
                "conversation_id": conv_id,
                "skills_used": [s.name for s in selected_skills],
                "tools_executed": result["tools_executed"],
                "iterations": result["iterations"],
                "stuck_detected": result["stuck_detected"],
                "pending_input": result["pending_input"],
            }

        response_metadata = {
            "skills_used": [s.name for s in selected_skills],
            "tools_executed": result["tools_executed"],
            "iterations": result["iterations"],
            "stuck_detected": result["stuck_detected"],
        }
        if "plan_steps_total" in result:
            response_metadata["plan_steps_completed"] = result["plan_steps_completed"]
            response_metadata["plan_steps_total"] = result["plan_steps_total"]
        if result.get(TRACE_KEY):
            response_metadata[TRACE_KEY] = result[TRACE_KEY]

        self.conversation_service.add_message(
            conversation_id=conv_id,
            role="assistant",
            content=result["response"],
            metadata=response_metadata,
        )

        # Auto-compaction: fire-and-forget — runs in the background after the response
        # is already stored, so it never adds latency to the user-facing turn.
        try:
            auto_compact = self.settings_service.get_config_with_fallback("llm.auto_compact", True)
            if auto_compact and self.memory_service.should_summarize(conv_id):
                asyncio.create_task(self._run_auto_compaction(conv_id, llm_client.config.model))
                logger.debug(f"Auto-compaction scheduled for conversation: {conv_id}")
        except Exception as e:
            logger.warning(f"Could not schedule auto-compaction: {e}")

        logger.info(
            f"Message processed: conversation_id={conv_id}, "
            f"skills={[s.name for s in selected_skills]}, "
            f"tools_executed={len(result['tools_executed'])}, "
            f"iterations={result['iterations']}, "
            f"stuck={result['stuck_detected']}"
        )

        return {
            "response": result["response"],
            "conversation_id": conv_id,
            "skills_used": [s.name for s in selected_skills],
            "tools_executed": result["tools_executed"],
            "iterations": result["iterations"],
            "stuck_detected": result["stuck_detected"],
        }

    async def ingest_passive_message(
        self,
        message: str,
        channel: str,
        contact_identifier: str,
        metadata: Optional[Dict[str, Any]] = None,
        max_idle_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Record a message into a conversation's history without running the
        LLM loop or producing a reply.

        Used for passively ingesting messages a channel chose not to
        respond to (e.g. Slack thread messages that don't @mention the bot
        when "Reply Only on Mention" is on) so they still become available
        as context the next time that conversation is actually handled —
        letting other participants, including other agents, post in the
        same thread.

        Returns:
            Dictionary with the conversation_id the message was recorded into.
        """
        conversation = self.conversation_service.create_or_get_conversation(
            channel=channel,
            contact_identifier=contact_identifier,
            max_idle_seconds=max_idle_seconds,
        )
        conv_id = conversation["conversation_id"]

        self.conversation_service.add_message(
            conversation_id=conv_id,
            role="user",
            content=message,
            metadata=metadata,
        )

        return {"conversation_id": conv_id}

    def _load_context(self, conversation_id: str) -> Dict[str, Any]:
        """
        Load conversation context including memory, soul, and recent messages.

        Uses PromptsRepository (via MemoryService) for soul/memory prompts.
        Recent messages are loaded via MemoryService.get_conversation_context() so
        the Context Strategy and Context Max Messages settings are respected on every turn.
        """
        # Get memory prompt from prompts table
        memory = ""
        soul = ""
        try:
            prompts_repo = self.memory_service.prompts_repo
            memory = prompts_repo.get_value("memory") or ""
            soul = prompts_repo.get_value("soul") or ""
        except Exception as e:
            logger.warning(f"Could not load prompts: {e}")

        # Get recent messages using the strategy-aware memory service so that
        # Context Strategy / Context Max Messages settings actually take effect.
        recent_messages = []
        long_term_summaries = []
        try:
            model_name = (
                self.settings_service.get_config_with_fallback("llm.model", "")
                or "anthropic/claude-3.5-sonnet"
            )
            ctx = self.memory_service.get_conversation_context(
                conversation_id=conversation_id,
                model=model_name,
                # System messages (long-term summaries) are injected separately by
                # _build_system_prompt so we exclude them here and pass them alongside.
                include_system_message=False,
                include_message_meta=True,
            )
            recent_messages = [
                m for m in ctx.get("messages", []) if m.get("role") in ("user", "assistant")
            ]
            # Collect long-term summaries so _build_system_prompt can inject them.
            long_term_summaries = self.memory_service.memory_repo.get_by_type(
                conversation_id, "long_term"
            )
        except Exception as e:
            logger.warning(f"Strategy-aware context load failed, falling back: {e}")
            try:
                history = self.conversation_service.message_repo.get_recent_messages(
                    conversation_id, count=50
                )
                recent_messages = history if isinstance(history, list) else []
            except Exception as e2:
                logger.warning(f"Fallback context load also failed: {e2}")

        return {
            "memory": memory,
            "soul": soul,
            "recent_messages": recent_messages,
            "long_term_summaries": long_term_summaries,
        }

    def _cfg_int(self, key: str, default: int) -> int:
        """Read an int setting, falling back to *default* on anything unusable."""
        try:
            value = self.settings_service.get_config_with_fallback(key, default)
            if isinstance(value, bool):
                return default
            return int(value) if isinstance(value, (int, float, str)) else default
        except (TypeError, ValueError):
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self.settings_service.get_config_with_fallback(key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return value if isinstance(value, bool) else default

    def _prepare_tool_replay(
        self,
        recent_messages: List[Dict[str, Any]],
        system_prompt: str,
        channel: str,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, str]]:
        """Build history messages with recent tool results re-inserted.

        Returns ``(history_messages, recall_index)``. ``history_messages`` is None
        when the feature is off or there is nothing to replay, in which case the
        caller builds plain-text history exactly as before.
        """
        if channel == "subtask" or not recent_messages:
            return None, {}
        if not self._cfg_bool("llm.tool_context_replay", False):
            return None, {}
        if not any(
            isinstance(m.get("metadata"), dict) and m["metadata"].get(TRACE_KEY)
            for m in recent_messages
        ):
            return None, {}
        try:
            budget = self._cfg_int("llm.history_tool_trace_max_chars", 24000)
            try:
                # Never let replayed tool output push the prompt past the context budget.
                used = (
                    len(system_prompt) + sum(len(m.get("content") or "") for m in recent_messages)
                ) // 4
                budget = min(budget, max(0, self.memory_service._get_max_tokens() - used) * 4)
            except (TypeError, ValueError, AttributeError) as e:
                logger.debug(f"Context budget unavailable, using the plain char budget: {e}")
            history, recall_index, stats = expand_history(
                recent_messages,
                full_turns=self._cfg_int("llm.history_tool_turns", 1),
                trace_budget_chars=budget,
            )
        except Exception as e:
            logger.warning(f"Tool trace replay failed, using plain history: {e}")
            return None, {}
        logger.info(
            f"Tool replay: {stats['full_turns']} full turn(s), {stats['digest_turns']} digest "
            f"turn(s), ~{stats['chars'] // 4} tokens added (budget {budget} chars)"
        )
        return history, recall_index

    def _select_skills(self, message: str, conversation_id: Optional[str] = None) -> List[Skill]:
        """
        Select relevant skills based on message intent, augmented with any skills
        that were active in prior turns of this conversation (sticky skills).

        Uses keyword matching against intent_keywords, sorted by priority.
        Falls back to top N skills by priority if no matches.
        """
        skills = self.skill_repo.get_skills_by_keywords(
            message, max_skills=self.max_skills_per_request
        )
        if not skills:
            logger.warning("No skills returned from repository")

        if conversation_id:
            # Persist any skill that matched by keyword immediately — so subsequent
            # messages in the same conversation keep the skill's tools available
            # even if the user's follow-up doesn't repeat the trigger word.
            for skill in skills:
                if skill.matches_intent(message):
                    self._persist_active_skill(conversation_id, skill.name)

            # Merge sticky skills accumulated during this conversation so tools
            # established in earlier messages remain available without re-triggering
            # their intent keywords.
            conv = self.conversation_service.conversation_repo.get_by_id(conversation_id)
            meta = (conv or {}).get("metadata") or {}
            active_names = set(meta.get("active_skills", []))
            if active_names:
                current_names = {s.name for s in skills}
                for skill in self.skill_repo.get_enabled_skills():
                    if skill.name in active_names and skill.name not in current_names:
                        skills.append(skill)
                        logger.debug("Sticky skill re-added: %s", skill.name)

        return skills

    def _find_skill_for_tool(self, tool_name: str) -> Optional[str]:
        """Return the name of the enabled skill that owns tool_name, or None."""
        for skill in self.skill_repo.get_enabled_skills():
            if tool_name in (skill.tools or []):
                return skill.name
        return None

    def _persist_active_skill(self, conversation_id: str, skill_name: str) -> None:
        """Add skill_name to the conversation's active_skills set and persist it."""
        conv = self.conversation_service.conversation_repo.get_by_id(conversation_id)
        meta = dict((conv or {}).get("metadata") or {})
        active = set(meta.get("active_skills", []))
        if skill_name not in active:
            active.add(skill_name)
            meta["active_skills"] = list(active)
            self.conversation_service.conversation_repo.update_metadata(conversation_id, meta)
            logger.debug(
                "Persisted active skill '%s' for conversation %s", skill_name, conversation_id
            )

    _CONTINUATION_PHRASES: frozenset = frozenset(
        {
            "go on",
            "continue",
            "yes",
            "ok",
            "sure",
            "proceed",
            "do it",
            "go ahead",
            "next",
            "and?",
            "more",
            "keep going",
            "alright",
            "sounds good",
            "perfect",
            "great",
            "done",
            "ok then",
            "go on then",
            "carry on",
            "then",
            "and then",
            "what else",
            "yep",
            "yup",
            "please",
            "ok do it",
        }
    )

    def _contextualize_message_for_skill_selection(
        self,
        message: str,
        recent_messages: List[Dict[str, Any]],
    ) -> str:
        """
        Enrich a short continuation message with recent history for skill matching.

        When users send brief follow-ups ("go on then", "yes", "continue") the
        keyword matcher finds no intent signals in the current message and falls
        back to priority ordering.  This method detects those cases and builds
        an enriched string from the last three user messages so that the original
        task's intent keywords are present for matching.  The original message is
        preserved everywhere else (storage, LLM context, display).
        """
        stripped = message.strip()
        if len(stripped) >= 50:
            return message

        msg_lower = stripped.lower()
        is_continuation = any(phrase in msg_lower for phrase in self._CONTINUATION_PHRASES)
        if not is_continuation:
            return message

        prior_user_texts: List[str] = []
        for msg in reversed(recent_messages):
            if msg.get("role") == "user" and msg.get("content", "").strip() != stripped:
                prior_user_texts.append(msg["content"])
                if len(prior_user_texts) == 3:
                    break

        if not prior_user_texts:
            return message

        enriched = " ".join([stripped] + prior_user_texts)
        logger.debug(
            f"Enriched continuation message for skill selection "
            f"({len(stripped)} → {len(enriched)} chars)"
        )
        return enriched

    def _expand_skills_for_plan(
        self,
        plan: PlanTracker,
        already_selected: List[Skill],
        context: Dict[str, Any],
    ) -> Tuple[List[Skill], str, List[Dict[str, Any]]]:
        """Expand the active skill set so the execution loop covers the full plan.

        A generated plan may reference tools from skills that keyword matching
        did not select.  This method loads all enabled skills, merges them with
        the already-selected set (preserving order/priority), then rebuilds the
        system prompt and tool list.

        Args:
            plan: The generated execution plan.
            already_selected: Skills selected by keyword matching.
            context: Conversation context (memory, soul, etc.).

        Returns:
            Tuple of (expanded_skills, new_system_prompt, new_tools).
        """
        all_enabled = self.skill_repo.get_enabled_skills()

        # Merge: start with keyword-selected skills (higher relevance),
        # then append any enabled skills that weren't already selected.
        selected_names = {s.name for s in already_selected}
        expanded = list(already_selected)
        for skill in all_enabled:
            if skill.name not in selected_names:
                expanded.append(skill)

        logger.info(
            f"Expanded skills for plan execution: {len(already_selected)} → {len(expanded)} skills"
        )

        new_system_prompt = self._build_system_prompt(expanded, context)
        new_tools = self._get_tools_from_skills(expanded)
        return expanded, new_system_prompt, new_tools

    def _build_system_prompt(self, skills: List[Skill], context: Dict[str, Any]) -> str:
        """Build system prompt from skill contexts and conversation context."""
        base_prompt = """You are a helpful AI assistant with access to various tools and integrations.

        CRITICAL INSTRUCTIONS:
        1. ALWAYS use your tools to answer questions - NEVER guess or make up information
        2. Be thorough and complete - don't stop until the task is fully done
        3. If you need clarification, ask the user directly
        4. Always cite your sources (which email, file, URL, etc.)
        5. For multi-step tasks, follow the plan provided and work through each step in order. After completing each step, move on to the next without stopping early.
        6. When you need to apply the same action to many items (label emails, move files, etc.), use batch_tool with the tool name and list of argument sets — this is much more efficient than calling the tool one-by-one.
        7. When each item needs multiple sequential steps (e.g. fetch an email then create a Notion page for each one), use loop_tool with a list of steps and items — this runs the full pipeline per item without extra round-trips.
        8. If a tool call fails, try alternative approaches or ask for help
        9. When browsing: after browse_url, use browse_action with ref IDs to click/type. The browser session persists between calls so you can navigate across pages.
        10. When a tool returns a result with a "file" key, the full data was too large for context and has been saved to that path. Pass the file path as context to python_agent (or as context_path to create_html when building an HTML page) — do not try to read or process it inline. When asking python_agent to write output files (charts, reports, HTML), tell it to write to the directory containing that file — do NOT use /app/tmp.
        11. The user only sees your final reply (the one without tool calls). Text you write alongside tool calls, and any reply you are asked to revise, is never shown. Put every result in the final reply in full, and never refer to "above", "earlier" or "my previous replies" for content the final reply does not repeat.

        """

        base_prompt += self._temporal_context()
        base_prompt += (
            "# Past conversations\n"
            "You can search your own past conversations. When the user refers to an earlier "
            'discussion (e.g. "as we discussed yesterday" or "in the conversation about X"), '
            "use memory_recall — pass 'when' (e.g. 'yesterday', 'last week') or "
            "'date_from'/'date_to' for the period, plus keyword 'query' terms that would appear "
            "in those messages; it returns the matching messages as evidence plus a synthesised "
            "answer. To inspect a period or a specific conversation, use "
            "system_get_conversation_text (supports 'since'/'until', 'conversation_id' and a "
            "keyword 'query'). Do not claim you don't remember without checking these tools "
            "first. You can also pass memory_recall to dispatch_task sub-tasks via its 'tools' "
            "parameter if a worker needs past context.\n\n"
        )

        # Add memory if available
        if context.get("memory"):
            base_prompt += f"# Memory\n{context['memory']}\n\n"

        # Add long-term conversation summaries produced by auto-compaction
        long_term = context.get("long_term_summaries") or []
        if long_term:
            base_prompt += "# Previous Conversation Summaries\n"
            for entry in reversed(long_term):  # oldest first
                summary_text = entry.get("content", {}).get("summary", "")
                if summary_text:
                    base_prompt += f"{summary_text}\n\n"

        # Add soul if available
        if context.get("soul"):
            base_prompt += f"# Personality\n{context['soul']}\n\n"

        # Add skill-specific contexts
        if skills:
            base_prompt += "# Available Skills and Tools\n\n"
            for skill in skills:
                base_prompt += f"## {skill.display_name}\n"
                base_prompt += f"{skill.context_prompt}\n\n"

        return base_prompt

    def _temporal_context(self) -> str:
        """Current date/time lines for system prompts, in the user's timezone."""
        user_tz_name = self.settings_service.get_config_with_fallback("user.timezone", "UTC")
        try:
            user_tz = ZoneInfo(user_tz_name)
        except Exception:
            logger.warning(f"Invalid timezone '{user_tz_name}', falling back to UTC")
            user_tz = timezone.utc
        current_time = datetime.now(user_tz).strftime("%Y-%m-%d %H:%M:%S")
        first_day = self.settings_service.get_config_with_fallback(
            "user.first_day_of_week", "Monday"
        )
        return (
            f"Current date and time: {current_time} (timezone: {user_tz_name})\n"
            f"First day of the week: {first_day}\n\n"
        )

    # Meta-tools that are always available regardless of skill selection.
    # These operate on other tools rather than a specific integration.
    ALWAYS_AVAILABLE_TOOLS = {"batch_tool", "loop_tool"}

    def _inject_plan_tools(self, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Add revise_plan and ask_user tools to the tool list when a plan is active."""
        settings_repo = self.settings_service.settings_repo
        all_tools = self.tool_registry.get_openai_tools(settings_repo)
        plan_tool_defs = [t for t in all_tools if t["function"]["name"] in self.PLAN_TOOLS]
        # Avoid duplicates
        existing_names = {t["function"]["name"] for t in tools}
        for pt in plan_tool_defs:
            if pt["function"]["name"] not in existing_names:
                tools.append(pt)
        return tools

    def _scheduled_questions(
        self,
        channel: str,
        tools: List[Dict[str, Any]],
        system_prompt: str,
        focused_worker: bool = False,
    ) -> tuple[List[Dict[str, Any]], str]:
        """With ``automations.ask_user`` on: scheduled runs get ask_user, and chats
        that can create or change scheduled tasks learn how those runs ask."""
        if not self._cfg_bool("automations.ask_user", False):
            return tools, system_prompt
        if focused_worker:
            # Focused workers never ask the user questions (their prompt says
            # so); the scheduling notes would contradict that instruction.
            return tools, system_prompt
        if channel == "system":
            return self._with_ask_user(tools), system_prompt + SCHEDULED_ASK_USER_NOTE
        if any(t["function"]["name"] in SCHEDULING_TOOLS for t in tools):
            return tools, system_prompt + SCHEDULING_ASK_USER_NOTE
        return tools, system_prompt

    @staticmethod
    def _restrict_tools(
        tools: List[Dict[str, Any]], allowed: Optional[List[str]]
    ) -> List[Dict[str, Any]]:
        """Keep only the allowed tools. ``None`` = unrestricted, ``[]`` = no tools."""
        if allowed is None:
            return tools
        allowed_set = set(allowed)
        return [t for t in tools if t["function"]["name"] in allowed_set]

    def _with_ask_user(self, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Add the ask_user tool to *tools* if it isn't there yet."""
        if any(t["function"]["name"] == "ask_user" for t in tools):
            return tools
        all_tools = self.tool_registry.get_openai_tools(self.settings_service.settings_repo)
        ask = [t for t in all_tools if t["function"]["name"] == "ask_user"]
        return [*tools, *ask]

    def _resolve_requested_tools(
        self, requested_tools: List[str]
    ) -> Tuple[List[Skill], List[str], List[str]]:
        """Resolve explicitly requested tool names for a dispatched sub-task.

        Returns ``(owning_skills, available, unavailable)``. A tool is
        available when it exists in the registry *and* is enabled in settings
        (the same filter applied to every tool list). Every enabled skill
        that lists a requested tool contributes its context prompt to the
        worker prompt, so instructions an admin configured for an agent
        follow that agent's tools into the sub-task.
        """
        settings_repo = self.settings_service.settings_repo
        enabled_names = {
            schema.name
            for schema in self.tool_registry.list_tools(settings_repo, enabled_only=True)
        }
        available = [t for t in requested_tools if t in enabled_names]
        unavailable = [t for t in requested_tools if t not in enabled_names]

        owning: Dict[str, Skill] = {}
        wanted = set(available)
        for skill in self.skill_repo.get_enabled_skills():
            if skill.tools and wanted.intersection(skill.tools) and skill.name not in owning:
                owning[skill.name] = skill
        return list(owning.values()), available, unavailable

    def _tools_for_requested(self, available_requested: List[str]) -> List[Dict[str, Any]]:
        """Build the OpenAI tool list for a focused-worker sub-task."""
        settings_repo = self.settings_service.settings_repo
        all_tools = self.tool_registry.get_openai_tools(settings_repo)
        wanted = set(available_requested) | self.ALWAYS_AVAILABLE_TOOLS
        return [tool for tool in all_tools if tool["function"]["name"] in wanted]

    def _build_subtask_worker_prompt(
        self,
        goal: str,
        skills: List[Skill],
        available_tools: List[str],
        unavailable_tools: List[str],
    ) -> str:
        """Compact system prompt for a focused-worker sub-task.

        Unlike :meth:`_build_system_prompt` this carries no memory, soul, or
        unrelated agent personas — only the goal, execution rules, the
        date/time context, and the context prompts of the skills that own the
        requested tools.
        """
        prompt = (
            "You are a focused task worker executing one step of a larger task. "
            "There is no interactive user on this channel — complete the goal "
            "below autonomously.\n\n"
            "RULES:\n"
            "1. Use the tools provided to accomplish the goal — never invent results.\n"
            "2. When you need to apply the same action to many items, use batch_tool "
            "(one call per item) or loop_tool (a pipeline of calls per item).\n"
            '3. If a tool returns a result with a "file" key, the data was offloaded '
            "to that path — pass the path to follow-up tool calls instead of processing "
            "it inline.\n"
            "4. If a tool call fails, adjust the approach and retry; report persistent "
            "failures honestly.\n"
            "5. Do not ask questions and do not dispatch further sub-tasks. If blocked, "
            "report what you completed and what is missing.\n"
            "6. Your final reply (the one without tool calls) is the only thing returned "
            "to the coordinator — include the complete result in full, never a status "
            "update.\n"
            "7. Stay within the goal — do not perform unrelated work.\n\n"
            f"Tools available for this step: {', '.join(available_tools)}\n\n"
        )
        prompt += self._temporal_context()
        if skills:
            prompt += "# Instructions for the tools you are using\n\n"
            for skill in skills:
                prompt += f"## {skill.display_name}\n{skill.context_prompt}\n\n"
        if unavailable_tools:
            prompt += (
                f"NOTE: The coordinator also requested tools that are not available and "
                f"were not provided: {', '.join(unavailable_tools)}. Accomplish as much of "
                "the goal as possible with the tools above and state clearly in your final "
                "reply which parts could not be done and why.\n\n"
            )
        prompt += f"# Goal\n{goal.strip()}\n"
        return prompt

    def _get_tools_from_skills(self, skills: List[Skill]) -> List[Dict[str, Any]]:
        """Get tool definitions from selected skills in OpenAI format."""
        # Collect all unique tool names from skills
        tool_names = set()
        for skill in skills:
            logger.debug(f"Skill '{skill.name}' tools: {skill.tools}")
            tool_names.update(skill.tools)

        logger.debug(f"Total unique tool names: {len(tool_names)}")

        # Get settings repo to filter enabled tools
        settings_repo = self.settings_service.settings_repo

        # Get all available tools in OpenAI format
        all_tools = self.tool_registry.get_openai_tools(settings_repo)
        logger.debug(f"Registry has {len(all_tools)} total tools")

        # Filter to only include tools from selected skills, plus meta-tools
        # that are always available (e.g. batch_tool).
        filtered_tools = [
            tool
            for tool in all_tools
            if tool["function"]["name"] in tool_names
            or tool["function"]["name"] in self.ALWAYS_AVAILABLE_TOOLS
        ]
        logger.debug(f"Filtered to {len(filtered_tools)} tools for selected skills")

        if not filtered_tools and tool_names:
            logger.warning(
                f"No matching tools in registry for skill tool names: {tool_names}. "
                f"Available: {[t['function']['name'] for t in all_tools]}"
            )

        return filtered_tools

    async def _send_progress_notification(
        self,
        channel: str,
        contact_identifier: Optional[str],
        message: str,
        reply_thread_ts: Optional[str] = None,
    ) -> None:
        """Send a progress notification back to the originating channel.

        - whatsapp: sends directly to the contact's phone number.
        - slack: sends to the channel extracted from the contact_identifier.
          The Slack contact_identifier is ``{channel_id}`` when "Reply in
          Thread" is off and ``{channel_id}:{thread_ts}`` when it is on, so
          taking the part before the first ``:`` yields the channel in both
          cases.  When *reply_thread_ts* is set the update is posted inside
          that thread rather than at the channel root, keeping sub-task
          progress with the exchange that triggered it.
        - webui / subtask / anything else: no-op — the user is watching
          synchronously or it is an internal sub-task.

        Failures are logged at DEBUG level and never propagate, so a
        misconfigured integration cannot break the wait_for_tasks flow.
        """
        try:
            if channel == "whatsapp" and contact_identifier:
                whatsapp_service = self.tool_executor.services.get("whatsapp")
                if whatsapp_service:
                    whatsapp_service.send_message(phone_number=contact_identifier, message=message)
            elif channel == "slack" and contact_identifier:
                slack_service = self.tool_executor.services.get("slack")
                if slack_service:
                    slack_channel_id = contact_identifier.split(":")[0]
                    slack_service.send_message(
                        channel=slack_channel_id,
                        message=message,
                        thread_ts=reply_thread_ts,
                    )
            # webui / subtask: user is watching synchronously — no notification needed
        except Exception as exc:
            logger.debug(f"_send_progress_notification ({channel}): {exc}")

    def _get_llm_client(self, use_worker_model: bool = False) -> LLMClient:
        """Get LLM client configured from settings.

        With ``use_worker_model`` (dispatched sub-tasks) the configured
        ``llm.worker_model`` becomes the primary model; without one set the
        main model is used unchanged.
        """
        llm_config = LLMConfig.from_settings(self.settings_service)
        if use_worker_model:
            llm_config = llm_config.model_copy(update={"model": llm_config.get_worker_model()})

        logger.debug(
            f"LLM config: provider={llm_config.provider}, model={llm_config.model}, "
            f"media_model={llm_config.media_model}, worker_model={llm_config.worker_model}, "
            f"base_url={llm_config.base_url}"
        )

        return LLMClient(llm_config)

    async def _execute_conversation_loop(
        self,
        llm_client: LLMClient,
        system_prompt: str,
        user_message: str,
        conversation_id: str,
        tools: List[Dict[str, Any]],
        recent_messages: Optional[List[Dict[str, Any]]] = None,
        # History with tool traces re-inserted (see _prepare_tool_replay); when given
        # it replaces the plain-text conversion of recent_messages.
        history_messages: Optional[List[Dict[str, Any]]] = None,
        # ref -> stored result for tool calls summarised in history; served by the
        # recall_tool_result tool.
        recall_index: Optional[Dict[str, str]] = None,
        image_base64: Optional[str] = None,
        image_mimetype: Optional[str] = None,
        plan: Optional[PlanTracker] = None,
        # Channel context — used to send progress notifications back to the
        # originating channel (WhatsApp/Slack) during wait_for_tasks.
        channel: str = "webui",
        contact_identifier: Optional[str] = None,
        # Slack thread to post progress updates into.  None means post at the
        # channel root (or the channel has no notion of threads).
        reply_thread_ts: Optional[str] = None,
        # Channel the run first started on; kept across ask_user pauses (a
        # scheduled run is still one after the user answers from the web UI).
        origin_channel: Optional[str] = None,
        # Resume parameters — when provided, skip message-building preamble
        resume_messages: Optional[List[Dict[str, Any]]] = None,
        resume_iteration: int = 0,
        resume_tools_executed: Optional[List[str]] = None,
        resume_tool_call_history: Optional[deque] = None,
        resume_plan_nudge_count: int = 0,
        resume_trace_start: int = 0,
        resume_effective_max_iterations: int = 0,
        resume_extension_granted: bool = False,
        resume_last_progress_iteration: int = 0,
        # Optional callback for streaming progress events to the caller
        event_callback: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """
        Execute iterative conversation loop with tool calling.

        If a *plan* is provided the loop injects progress context between
        iterations so the LLM can stay on track across many tool calls.

        When *resume_messages* is provided the message-building preamble is
        skipped and the loop picks up from the given state (used by
        ``_resume_suspended_execution``).

        Returns dict with: response, tools_executed, iterations,
        stuck_detected, plan_steps_completed, plan_steps_total.
        """
        if resume_messages is not None:
            # Resuming from a suspended execution — use provided state directly
            messages = resume_messages
            tools_executed = resume_tools_executed if resume_tools_executed is not None else []
            tool_call_history = (
                resume_tool_call_history
                if resume_tool_call_history is not None
                else deque(maxlen=10)
            )
            iteration = resume_iteration
            plan_nudge_count = resume_plan_nudge_count
            trace_start = resume_trace_start
            stuck_detected = False
            extension_granted = resume_extension_granted
            last_progress_iteration = max(resume_last_progress_iteration, resume_iteration)
            # Image handling only applies to fresh starts; on resume the media
            # model is irrelevant (and raw image data is already stripped), but
            # the variable must still exist for the loop below.
            model_for_media = None
        else:
            extension_granted = False
            last_progress_iteration = 0
            # Fresh start — build messages from scratch
            messages = [{"role": "system", "content": system_prompt}]

            # Include prior conversation history for context
            # recent_messages includes the current user message (stored in step 2)
            added_count = 0
            if history_messages is not None:
                messages.extend(history_messages)
                added_count = len(history_messages)
            elif recent_messages:
                for msg in recent_messages:
                    role = msg.get("role")
                    content = msg.get("content", "")
                    if role in ("user", "assistant") and content:
                        messages.append({"role": role, "content": content})
                        added_count += 1

            if added_count == 0:
                # No valid history messages found, add the current user message directly
                messages.append({"role": "user", "content": user_message})
                logger.debug("No conversation history, using direct user message")
            else:
                logger.debug(f"Loaded {added_count} messages from conversation history")

            # Safety check: ensure the last message is from the user
            if messages[-1].get("role") != "user":
                logger.warning(
                    f"Last message role is '{messages[-1].get('role')}', expected 'user'. "
                    "Appending current user message."
                )
                messages.append({"role": "user", "content": user_message})

            # If a plan was generated, inject it right after the user message so
            # the LLM knows the intended execution order.
            if plan and plan.total > 1:
                plan.start()
                plan_guidance = (
                    "I've broken this request into a step-by-step plan. "
                    "Please execute each step in order:\n\n"
                    f"{plan.raw_plan}\n\n"
                    "Work through the steps one at a time. After completing "
                    "each step, move to the next.\n\n"
                    "ADAPTIVE PLANNING: If a step fails or returns unexpected results, "
                    "you can use revise_plan to adjust the remaining steps. "
                    "If you need clarification from the user, call ask_user to pause and ask."
                )
                if plan.has_iterative_steps:
                    plan_guidance += (
                        "\n\nIMPORTANT: Some steps need to be applied to multiple items. "
                        "Use batch_tool when each item only needs one tool call (same action, "
                        "different args). Use loop_tool when each item needs multiple sequential "
                        "steps (a pipeline of tools per item). Both avoid unnecessary round-trips."
                    )
                messages.append({"role": "user", "content": plan_guidance})

            # Re-attach any sub-tasks that finished in the background after a
            # previous turn already returned (e.g. they outran the wait window
            # or the coordinator hit its iteration budget). Surfacing them here
            # means their results are never silently lost. Skipped for sub-task
            # channels to avoid re-injecting into nested loops.
            if channel != "subtask":
                unreported = self.async_task_dispatcher.collect_unreported(conversation_id)
                if unreported:
                    lines = []
                    for t in unreported:
                        if t.get("status") == "completed":
                            lines.append(
                                f"- Sub-task {t['task_id']} ({t.get('description', '')[:80]}) "
                                f"completed:\n{t.get('result', '')}"
                            )
                        else:
                            lines.append(
                                f"- Sub-task {t['task_id']} ({t.get('description', '')[:80]}) "
                                f"failed: {t.get('error', '')}"
                            )
                    reattach_msg = (
                        "[Background sub-tasks from an earlier turn have since finished. "
                        "Incorporate these results if they are relevant to the user's current "
                        "message:]\n" + "\n\n".join(lines)
                    )
                    messages.append({"role": "user", "content": reattach_msg})
                    logger.info(
                        f"Re-attached {len(unreported)} finished sub-task(s) "
                        f"to conversation {conversation_id}"
                    )

            # Log message summary for debugging
            logger.debug(
                f"Final message list: {len(messages)} messages. "
                f"Last user msg: {messages[-1].get('content', '')[:80]}..."
            )

            # If image data is provided, convert the last user message to multimodal format
            model_for_media = None
            if image_base64 and image_mimetype:
                messages = self._inject_image_into_messages(messages, image_base64, image_mimetype)
                logger.debug("Injected image data into last user message (multimodal format)")
                model_for_media = llm_client.config.get_media_model()
                if model_for_media != llm_client.config.model:
                    logger.info(f"Using media model {model_for_media} for image processing")

            # Everything appended to `messages` from here on belongs to this turn.
            trace_start = len(messages)

            # Track tool calls for stuck detection
            tool_call_history = deque(maxlen=10)
            tools_executed = []
            iteration = 0
            stuck_detected = False
            plan_nudge_count = 0

        def _turn_trace() -> List[Dict[str, Any]]:
            # Sub-task results already reach the parent turn; don't store them twice.
            if channel == "subtask":
                return []
            return build_tool_trace(
                messages,
                trace_start,
                self._cfg_int("llm.history_tool_result_max_chars", 8000),
            )

        max_plan_nudges = 3
        max_validation_nudges = 2
        max_running_tasks_nudges = 2
        validation_nudge_count = 0
        running_tasks_nudge_count = 0
        # Last substantive answer a plan nudge rejected (never shown to the user).
        best_withheld = ""

        # Give iterative plans more room to finish
        effective_max_iterations = self.max_iterations
        if plan and plan.has_iterative_steps:
            effective_max_iterations = max(self.max_iterations, 25)
            max_plan_nudges = 5
            logger.debug(
                f"Iterative plan detected: max_iterations={effective_max_iterations}, "
                f"max_nudges={max_plan_nudges}"
            )
        if resume_messages is not None and resume_effective_max_iterations > 0:
            effective_max_iterations = max(
                effective_max_iterations, resume_effective_max_iterations
            )

        turn_extension_budget = max(0, min(self._cfg_int("llm.turn_extension_budget", 15), 50))

        # Text from the previous LLM call that the client is showing as a
        # draft. It's withdrawn (text_reset) once the loop moves past it — a
        # preamble before tool calls, or an answer a nudge rejected.
        draft_streamed = False

        while True:
            if iteration >= effective_max_iterations:
                if draft_streamed:
                    await self._emit(event_callback, {"type": "text_reset"})
                    draft_streamed = False
                boundary = await self._handle_completion_boundary(
                    llm_client=llm_client,
                    user_message=user_message,
                    messages=messages,
                    plan=plan,
                    iteration=iteration,
                    effective_max_iterations=effective_max_iterations,
                    last_progress_iteration=last_progress_iteration,
                    extension_granted=extension_granted,
                    extension_budget=turn_extension_budget,
                )
                if boundary["extend"]:
                    extension_granted = True
                    effective_max_iterations = iteration + turn_extension_budget
                    plan_nudge_count = 0
                    messages.append({"role": "user", "content": boundary["nudge"]})
                    logger.info(
                        f"Granted {turn_extension_budget} extra turn(s) at iteration "
                        f"{iteration} ({boundary['verdict']}: {boundary['reason']})"
                    )
                    continue
                reason = build_wrapup_reason(
                    verdict=boundary["verdict"],
                    reason=boundary["reason"],
                    advice=boundary["advice"],
                )
                logger.warning(f"Turn budget exhausted ({effective_max_iterations}): {reason}")
                final_response = await self._final_summary(
                    llm_client,
                    messages,
                    reason,
                    pending_step_descriptions(plan),
                )
                return self._build_result(
                    final_response, tools_executed, iteration, stuck_detected, plan, _turn_trace()
                )

            iteration += 1
            logger.debug(f"Iteration {iteration}/{self.max_iterations}")
            if draft_streamed:
                await self._emit(event_callback, {"type": "text_reset"})
                draft_streamed = False
            await self._emit(event_callback, {"type": "iteration_start", "iteration": iteration})

            # Surface plan variables once they've been populated by the guardrail.
            # Only inject from iteration 2 onward (variables don't exist until tools run).
            if plan and plan.variables and iteration > 1:
                from src.utils.tmp import get_tmp_dir

                _var_lines = "\n".join(f"  {k}: {v}" for k, v in plan.variables.items())
                _var_msg = (
                    "[Plan data — files produced by previous steps]\n"
                    f"{_var_lines}\n"
                    "Pass these paths to python_agent when a step needs to process this data. "
                    f"Tell python_agent to write output files to {get_tmp_dir()} — do NOT use /app/tmp."
                )
                if not any("[Plan data" in m.get("content", "") for m in messages[-4:]):
                    messages.append({"role": "user", "content": _var_msg})

            # Use media model only on the first call when image is present
            media_override = model_for_media if iteration == 1 else None

            # After the vision model handled iteration 1, strip raw image data
            # from messages so the main model (which may not support multimodal
            # input) doesn't choke on image_url content in later iterations.
            if iteration == 2 and model_for_media and model_for_media != llm_client.config.model:
                messages = self._strip_images_from_messages(messages)
                logger.debug("Stripped image data from messages for main-model iterations")

            # Call LLM (with tools if available, without if none)
            logger.debug(f"Calling LLM with {len(messages)} messages and {len(tools)} tools")
            if event_callback:
                response, draft_streamed = await self._stream_llm(
                    llm_client,
                    event_callback,
                    messages=messages,
                    tools=tools or None,
                    model_override=media_override,
                )
            elif tools:
                response = await run_llm_blocking(
                    llm_client.complete_with_tools,
                    messages=messages,
                    tools=tools,
                    model_override=media_override,
                )
            else:
                response = await run_llm_blocking(
                    llm_client.complete, messages=messages, model_override=media_override
                )

            # Extract response message
            response_message = response.choices[0].message if response.choices else None

            # Check if LLM wants to call tools
            if not response_message or not response_message.tool_calls:
                final_response = (response_message.content if response_message else None) or ""

                # If the current step was iterative, the LLM stopping tool
                # calls means it finished the iteration — advance past it.
                if (
                    plan
                    and plan.current_step
                    and plan.current_step.requires_iteration
                    and plan.current_step.status == "in_progress"
                ):
                    plan.complete_current()
                    last_progress_iteration = iteration
                    logger.debug("Completed iterative plan step (LLM stopped calling tools)")

                # If the plan still has pending steps, nudge the LLM to continue
                # instead of accepting this as the final response.
                if (
                    plan
                    and plan.total > 1
                    and plan.current_step
                    and plan.current_step.status != "completed"
                ):
                    plan_nudge_count += 1
                    pending = [s for s in plan.steps if s.status in ("pending", "in_progress")]
                    pending_desc = "; ".join(f"{s.number}. {s.description}" for s in pending)
                    if plan_nudge_count > max_plan_nudges:
                        logger.warning(
                            f"Plan nudge limit ({max_plan_nudges}) reached, "
                            "returning response to user"
                        )
                        # Prefer a real answer the model already wrote over a
                        # worker-model rewrite of it.
                        if len(final_response.strip()) < SUBSTANTIVE_REPLY_CHARS and best_withheld:
                            final_response = best_withheld
                        if len(final_response.strip()) >= SUBSTANTIVE_REPLY_CHARS:
                            return self._build_result(
                                final_response,
                                tools_executed,
                                iteration,
                                stuck_detected,
                                plan,
                                _turn_trace(),
                            )
                        messages.append({"role": "assistant", "content": final_response})
                        final_response = (
                            await self._final_summary(
                                llm_client,
                                messages,
                                "the plan was not completed.",
                                pending_desc,
                            )
                            or final_response
                        )
                        return self._build_result(
                            final_response,
                            tools_executed,
                            iteration,
                            stuck_detected,
                            plan,
                            _turn_trace(),
                        )
                    elif (
                        plan_nudge_count > 1
                        and len(final_response.strip()) >= SUBSTANTIVE_REPLY_CHARS
                        and not plan.has_iterative_steps
                    ):
                        # The model keeps answering without tools: the plan does
                        # not fit the request. Accept the answer rather than
                        # replacing it with a summary.
                        logger.info(
                            f"Accepting substantive reply with {len(pending)} plan steps "
                            "pending (plan does not match the request)"
                        )
                        return self._build_result(
                            final_response,
                            tools_executed,
                            iteration,
                            stuck_detected,
                            plan,
                            _turn_trace(),
                        )
                    else:
                        if len(final_response.strip()) >= SUBSTANTIVE_REPLY_CHARS:
                            best_withheld = final_response
                        logger.info(
                            f"LLM stopped with {len(pending)} plan steps remaining, "
                            f"nudging to continue ({plan_nudge_count}/{max_plan_nudges})"
                        )
                        self._withhold(
                            messages,
                            final_response,
                            "You still have unfinished steps in the plan: "
                            f"{pending_desc}. "
                            "Continue executing the next step using the available tools. "
                            "If these steps do not fit what the user asked, call revise_plan "
                            "to remove them, or reply with the complete answer instead.",
                        )
                        continue

                # Safeguard: refuse to return while sub-tasks are still running.
                # Nudge the LLM to call wait_for_tasks to collect all results first.
                # After max_running_tasks_nudges attempts, allow the final response so
                # we don't spin forever when a background task is genuinely slow.
                running_tasks = self.async_task_dispatcher.get_running_tasks()
                if running_tasks and running_tasks_nudge_count < max_running_tasks_nudges:
                    running_ids = [t["task_id"] for t in running_tasks]
                    running_tasks_nudge_count += 1
                    logger.info(
                        f"{len(running_tasks)} sub-task(s) still running when LLM tried "
                        f"to return a final response: {running_ids}. "
                        f"Nudging to wait ({running_tasks_nudge_count}/{max_running_tasks_nudges})."
                    )
                    self._withhold(
                        messages,
                        final_response,
                        f"[Internal: {len(running_tasks)} sub-task(s) are still running: "
                        f"{running_ids}. Call wait_for_tasks to collect their results "
                        "before providing the final response to the user. "
                        "Do NOT repeat this message verbatim.]",
                    )
                    continue
                elif running_tasks:
                    running_ids = [t["task_id"] for t in running_tasks]
                    logger.warning(
                        f"Running-tasks nudge limit ({max_running_tasks_nudges}) reached with "
                        f"{len(running_tasks)} sub-task(s) still running: {running_ids}. "
                        "Allowing final response — tasks will surface via collect_unreported."
                    )

                # Self-validation: before accepting the final response, ask the
                # worker model whether the original task is actually complete.
                # Only fires when budget allows a follow-up iteration.
                if (
                    validation_nudge_count < max_validation_nudges
                    and iteration < effective_max_iterations - 1
                ):
                    validation = await self._validate_response(
                        llm_client=llm_client,
                        user_message=user_message,
                        final_response=final_response,
                        messages=messages,
                        plan=plan,
                        iteration=iteration,
                        max_iterations=effective_max_iterations,
                        recent_progress=(iteration - last_progress_iteration) < STALL_WINDOW,
                        stalled=(iteration - last_progress_iteration) >= STALL_WINDOW,
                        pending_desc=pending_step_descriptions(plan),
                    )
                    if not validation["complete"]:
                        validation_nudge_count += 1
                        logger.info(
                            f"Response validator flagged incomplete response "
                            f"({validation_nudge_count}/{max_validation_nudges}): "
                            f"{validation['reason']}"
                        )
                        advice = validation.get("advice") or ""
                        advice_text = f"Advice: {advice} " if advice else ""
                        self._withhold(
                            messages,
                            final_response,
                            "[Internal: A validation check found the response incomplete. "
                            f"Reason: {validation['reason']} {advice_text}"
                            "You must provide the actual answer, data, or content directly "
                            "in your response — do NOT say you have found it or that it is "
                            "available. State the answer explicitly and completely. "
                            "If you cannot continue without the user, call ask_user with one "
                            "specific question. Do NOT repeat this message verbatim.]",
                        )
                        continue

                # If the response is still empty after all validation nudges are
                # exhausted, make one explicit fallback call with a summary of
                # completed tools so the LLM can write a meaningful answer.
                if not final_response.strip():
                    logger.warning(
                        "Final response is empty after validation nudges exhausted; "
                        "making explicit completion call"
                    )
                    tools_summary = ", ".join(tools_executed) if tools_executed else "none"
                    messages.append({"role": "assistant", "content": ""})
                    final_response = (
                        await self._final_summary(
                            llm_client,
                            messages,
                            "your response was empty. "
                            f"The following tools were already executed: {tools_summary}.",
                        )
                        or final_response
                    )

                logger.debug(f"Conversation complete in {iteration} iterations")
                return self._build_result(
                    final_response, tools_executed, iteration, stuck_detected, plan, _turn_trace()
                )

            # LLM wants to call tools - add its message to conversation.
            # Ensure content is a string (not None) for Gemini compatibility.
            # response_message is guaranteed non-None here (None case handled above).
            assert response_message is not None
            assistant_msg = response_message.model_dump()
            if assistant_msg.get("content") is None:
                assistant_msg["content"] = ""
            messages.append(assistant_msg)

            # Execute all tool calls
            tool_results = []
            ask_user_pending = None  # set if ask_user is called
            for tool_call in response_message.tool_calls:
                tool_name = tool_call.function.name
                tool_call_id = tool_call.id

                # Parse arguments
                raw_args = tool_call.function.arguments or "{}"
                try:
                    arguments = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    repaired = try_repair_json(raw_args, hint=exc)
                    if repaired is not None:
                        logger.debug(
                            "Repaired malformed JSON arguments for tool '%s' (original error: %s)",
                            tool_name,
                            exc,
                        )
                        arguments = repaired
                    else:
                        logger.warning(
                            "Failed to parse arguments for tool '%s' "
                            "(JSONDecodeError at pos %d: %s) — raw: %r",
                            tool_name,
                            exc.pos,
                            exc.msg,
                            raw_args[:200],
                        )
                        hint = (
                            f"JSON parse error at position {exc.pos}: {exc.msg}. "
                            "Ensure all string values are properly JSON-escaped "
                            '(newlines as \\n, backslashes as \\\\, quotes as \\"). '
                            "Re-emit the tool call with valid JSON."
                        )
                        tool_results.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "content": json.dumps({"success": False, "error": hint}),
                            }
                        )
                        tools_executed.append(tool_name)
                        continue

                # ----------------------------------------------------------
                # Handle recall_tool_result: serve a stored earlier tool result
                # ----------------------------------------------------------
                if tool_name == RECALL_TOOL_NAME:
                    ref = str(arguments.get("ref", ""))
                    stored = (recall_index or {}).get(ref)
                    content = (
                        {"ref": ref, "result": stored}
                        if stored is not None
                        else {
                            "error": f"Unknown ref '{ref}'. Use a ref from the earlier "
                            "tool-call notes, or call the original tool again."
                        }
                    )
                    if stored is not None:
                        last_progress_iteration = iteration
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(content),
                        }
                    )
                    tools_executed.append(tool_name)
                    continue

                # ----------------------------------------------------------
                # Handle ask_user: suspend execution and return to caller
                # ----------------------------------------------------------
                if tool_name == "ask_user":
                    logger.info(f"ask_user called: {arguments.get('question', '')[:100]}")
                    ask_user_pending = {
                        "tool_call_id": tool_call_id,
                        "arguments": arguments,
                    }
                    # Provide a tool result so the message sequence stays valid,
                    # but we'll return early after this loop.
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(
                                {
                                    "status": "awaiting_user_response",
                                    "message": "Execution paused. Waiting for user response.",
                                }
                            ),
                        }
                    )
                    continue

                # ----------------------------------------------------------
                # Handle revise_plan: update the PlanTracker in place
                # ----------------------------------------------------------
                if tool_name == "revise_plan" and plan:
                    logger.info(f"revise_plan called: action={arguments.get('action')}")
                    revision_result = self._handle_revise_plan(plan, arguments)
                    if revision_result.get("success"):
                        last_progress_iteration = iteration
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(revision_result),
                        }
                    )
                    tools_executed.append(tool_name)
                    continue

                # ----------------------------------------------------------
                # Handle dispatch_task: spawn an async sub-task
                # ----------------------------------------------------------
                if tool_name == "dispatch_task":
                    description = arguments.get("description", "")
                    context = arguments.get("context", "")
                    skill_name = arguments.get("skill") or None
                    requested_tool_names = arguments.get("tools") or None
                    if requested_tool_names is not None:
                        if not isinstance(requested_tool_names, list) or not all(
                            isinstance(t, str) for t in requested_tool_names
                        ):
                            requested_tool_names = None
                        else:
                            requested_tool_names = [t for t in requested_tool_names if t.strip()]
                    # Coordination shouldn't eat into the work budget (see
                    # MAX_COORDINATION_ITERATIONS).
                    effective_max_iterations = min(
                        effective_max_iterations + 1,
                        self.max_iterations + MAX_COORDINATION_ITERATIONS,
                    )
                    logger.info(
                        f"dispatch_task called: {description[:100]}"
                        + (f" [skill={skill_name}]" if skill_name else "")
                        + (f" [tools={requested_tool_names}]" if requested_tool_names else "")
                    )
                    task_id = self.async_task_dispatcher.dispatch(
                        description,
                        context,
                        skill=skill_name,
                        conversation_id=conversation_id,
                        event_callback=event_callback,
                        tools=requested_tool_names,
                    )
                    last_progress_iteration = iteration
                    skill_note = (
                        f" It will run as the '{skill_name}' specialist." if skill_name else ""
                    )
                    if requested_tool_names and not skill_name:
                        skill_note += (
                            f" It will run as a focused worker with tools: "
                            f"{', '.join(requested_tool_names)}."
                        )
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(
                                {
                                    "task_id": task_id,
                                    "status": "running",
                                    "skill": skill_name,
                                    "message": (
                                        f"Sub-task dispatched with ID '{task_id}'.{skill_note} "
                                        f"Call get_task_result(task_id='{task_id}') "
                                        "to check progress and retrieve the result."
                                    ),
                                }
                            ),
                        }
                    )
                    tools_executed.append(tool_name)
                    continue

                # ----------------------------------------------------------
                # Handle get_task_result: retrieve sub-task status / result
                # ----------------------------------------------------------
                if tool_name == "get_task_result":
                    task_id = arguments.get("task_id", "")
                    logger.info(f"get_task_result called: task_id={task_id}")
                    status = self.async_task_dispatcher.get_status(task_id)
                    if status is None:
                        content = {
                            "error": f"Unknown task_id '{task_id}'. "
                            "Make sure you use the exact ID returned by dispatch_task."
                        }
                    else:
                        content = status
                        last_progress_iteration = iteration
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(content),
                        }
                    )
                    tools_executed.append(tool_name)
                    continue

                # ----------------------------------------------------------
                # Handle wait_for_tasks: await sub-tasks, notify channel
                # ----------------------------------------------------------
                if tool_name == "wait_for_tasks":
                    requested_ids = arguments.get("task_ids") or []
                    timeout = float(arguments.get("timeout_seconds", 900))
                    progress_message = arguments.get(
                        "progress_message",
                        "Working on background tasks, please wait…",
                    )

                    # Coordinating sub-tasks shouldn't burn the main iteration
                    # budget — otherwise the coordinator runs out of iterations
                    # while waiting and returns before slow tasks are collected.
                    effective_max_iterations = min(
                        effective_max_iterations + 1,
                        self.max_iterations + MAX_COORDINATION_ITERATIONS,
                    )

                    # Determine which tasks we're waiting for
                    if not requested_ids:
                        requested_ids = [
                            t["task_id"] for t in self.async_task_dispatcher.get_running_tasks()
                        ]

                    logger.info(
                        f"wait_for_tasks: waiting for {len(requested_ids)} task(s): "
                        f"{requested_ids} (timeout={timeout}s)"
                    )

                    # Notify the originating channel that work is in progress.
                    # Skipped for webui (user is watching) and subtask (internal).
                    if requested_ids:
                        await self._send_progress_notification(
                            channel=channel,
                            contact_identifier=contact_identifier,
                            message=f"⏳ {progress_message}",
                            reply_thread_ts=reply_thread_ts,
                        )

                    # Emit periodic progress while long-running tasks work, so
                    # the wait doesn't go silent for minutes at a time.
                    async def _wait_progress(counts: Dict[str, int]) -> None:
                        done = counts["completed"] + counts["failed"]
                        total = done + counts["running"]
                        await self._emit(
                            event_callback,
                            {
                                "type": "subtask_progress",
                                "completed": counts["completed"],
                                "failed": counts["failed"],
                                "running": counts["running"],
                            },
                        )
                        if done:
                            await self._send_progress_notification(
                                channel=channel,
                                contact_identifier=contact_identifier,
                                message=f"⏳ Sub-tasks: {done}/{total} finished, "
                                f"{counts['running']} still working…",
                                reply_thread_ts=reply_thread_ts,
                            )

                    # Block until all requested tasks finish (or timeout). Tasks
                    # still running at timeout are NOT cancelled — they keep
                    # going and are collected later via get_task_result or
                    # re-attached automatically on the next turn.
                    results = await self.async_task_dispatcher.wait_for(
                        task_ids=requested_ids,
                        timeout=timeout,
                        progress_callback=_wait_progress if requested_ids else None,
                    )
                    last_progress_iteration = iteration

                    # Build completion summary and notify channel
                    completed = sum(1 for r in results.values() if r.get("status") == "completed")
                    failed = sum(1 for r in results.values() if r.get("status") == "failed")
                    still_running = sum(1 for r in results.values() if r.get("status") == "running")
                    parts = [f"{completed} completed"]
                    if failed:
                        parts.append(f"{failed} failed")
                    if still_running:
                        # These are NOT dead — they exceeded the wait window and
                        # keep running in the background.
                        parts.append(f"{still_running} still running in background")
                    summary = "✅ Sub-tasks: " + ", ".join(parts)

                    if requested_ids:
                        await self._send_progress_notification(
                            channel=channel,
                            contact_identifier=contact_identifier,
                            message=summary,
                            reply_thread_ts=reply_thread_ts,
                        )

                    guidance = ""
                    if still_running:
                        guidance = (
                            " Sub-tasks still running are NOT failed — they are continuing in "
                            "the background. Either call wait_for_tasks again (optionally with a "
                            "larger timeout_seconds) to keep waiting, or proceed with the results "
                            "you have; the remaining results will be surfaced automatically once "
                            "they finish."
                        )

                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(
                                {"tasks": results, "summary": summary + guidance}
                            ),
                        }
                    )
                    tools_executed.append(tool_name)
                    continue

                # Track for stuck detection
                _call_key = (tool_name, json.dumps(arguments, sort_keys=True))
                _is_repeat_call = _call_key in tool_call_history
                tool_call_history.append(_call_key)
                tools_executed.append(tool_name)

                # Emit tool_call event before execution — send only the first
                # two args, each truncated, so the stream stays lightweight.
                _args_preview = {
                    k: (str(v)[:120] + "…" if len(str(v)) > 120 else v)
                    for k, v in list(arguments.items())[:2]
                }
                await self._emit(
                    event_callback,
                    {
                        "type": "tool_call",
                        "tool": tool_name,
                        "call_id": tool_call_id,
                        "args": _args_preview,
                    },
                )

                # Bind a per-call emitter so long-running tools can report
                # progress (tool_progress events) on this turn's SSE stream.
                async def _tool_emit(event: dict, _cb=event_callback, _cid=tool_call_id) -> None:
                    await self._emit(_cb, {**event, "call_id": _cid})

                # Execute tool
                logger.info(f"Executing tool: {tool_name}")
                with bind_emitter(_tool_emit if event_callback else None):
                    result = await self.tool_executor.execute_tool(
                        tool_name=tool_name,
                        arguments=arguments,
                        tool_call_id=tool_call_id,
                        iteration=iteration,
                    )

                # --- Tool result size guardrail ---
                # Offload oversized payloads to TMP_DIR so they don't clog the context
                # window. The compact pointer includes schema + one sample record so the
                # LLM can instruct python_agent precisely without loading the data inline.
                # Configurable via the "Max Tool Output Chars" setting (llm.tool_output_max_chars),
                # which falls back to the TOOL_RESULT_OFFLOAD_THRESHOLD env var, then to the
                # default ~300K chars (~75K tokens) sized for 200K-context models.
                _OFFLOAD_THRESHOLD = int(
                    self.settings_service.get_config_with_fallback(
                        "llm.tool_output_max_chars", 300000
                    )
                )
                if "file" not in result:
                    _raw = json.dumps(result)
                    if len(_raw) > _OFFLOAD_THRESHOLD:
                        from src.utils.tmp import get_tmp_dir

                        _tmp = get_tmp_dir()
                        _var_key = f"{tool_name}_result"
                        _out = _tmp / f"{_var_key}_{uuid4().hex[:8]}.json"
                        _out.write_text(_raw, encoding="utf-8")
                        _first = next(
                            (v[0] for v in result.values() if isinstance(v, list) and v), None
                        )
                        _record_count = next(
                            (len(v) for v in result.values() if isinstance(v, list)), None
                        )
                        logger.info(
                            "Tool '%s' result offloaded (%d chars) → %s",
                            tool_name,
                            len(_raw),
                            _out,
                        )
                        result = {
                            "file": str(_out),
                            "record_count": _record_count,
                            "schema": list(_first.keys()) if isinstance(_first, dict) else None,
                            "sample": _first,
                            "note": (
                                f"Response too large for context ({len(_raw):,} chars). "
                                f"Full data saved to {_out}. "
                                "Pass this path to python_agent to process the data, or as context_path to create_html."
                            ),
                        }
                        if plan is not None:
                            plan.variables[_var_key] = str(_out)
                        last_progress_iteration = iteration

                # Track which skill this tool belongs to and persist it as active
                # so it remains available in subsequent messages without re-matching keywords.
                _skill_owner = self._find_skill_for_tool(tool_name)
                if _skill_owner:
                    self._persist_active_skill(conversation_id, _skill_owner)

                # Emit tool_result event
                _result_summary = json.dumps(result)[:200]
                _tool_success = "error" not in result and result.get("success", True) is not False
                if _tool_success and not _is_repeat_call:
                    last_progress_iteration = iteration
                await self._emit(
                    event_callback,
                    {
                        "type": "tool_result",
                        "tool": tool_name,
                        "call_id": tool_call_id,
                        "success": _tool_success,
                        "summary": _result_summary,
                    },
                )

                # Format result as tool response message
                result_content = json.dumps(result)
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": result_content,
                    }
                )

            # Add tool results to conversation
            messages.extend(tool_results)

            # ----------------------------------------------------------
            # If ask_user was called, suspend the loop
            # ----------------------------------------------------------
            if ask_user_pending:
                suspended_state = {
                    "messages": self._serialize_messages(messages),
                    "tools_executed": tools_executed,
                    "iteration": iteration,
                    "plan": plan.to_dict() if plan else None,
                    "tool_call_history": list(tool_call_history),
                    "plan_nudge_count": plan_nudge_count,
                    "trace_start": trace_start,
                    "effective_max_iterations": effective_max_iterations,
                    "extension_granted": extension_granted,
                    "last_progress_iteration": last_progress_iteration,
                    "ask_user_tool_call_id": ask_user_pending["tool_call_id"],
                    "origin_channel": origin_channel or channel,
                }
                question = ask_user_pending["arguments"].get("question", "")
                options = ask_user_pending["arguments"].get("options")
                context_text = ask_user_pending["arguments"].get("context", "")
                # Text written in the same turn as the ask_user call (often the
                # actual results) would otherwise be withdrawn as a draft.
                preamble = ((response_message.content if response_message else None) or "").strip()
                response_text = "\n\n".join(p for p in (preamble, context_text, question) if p)

                return {
                    "response": response_text,
                    "tools_executed": tools_executed,
                    "iterations": iteration,
                    "stuck_detected": stuck_detected,
                    "awaiting_input": True,
                    "pending_input": {
                        "question": question,
                        "options": options,
                        "context": context_text,
                    },
                    "suspended_state": suspended_state,
                    **(
                        {
                            "plan_steps_completed": plan.completed_count,
                            "plan_steps_total": plan.total,
                        }
                        if plan and plan.total > 1
                        else {}
                    ),
                }

            # Advance plan progress after successful tool execution
            if plan and tool_results:
                _plan_sig = plan_signature(plan)
                advanced = plan.advance()
                if plan_signature(plan) != _plan_sig:
                    last_progress_iteration = iteration
                if advanced:
                    logger.debug(f"Plan advanced to step {advanced.number}: {advanced.description}")
                elif not plan.current_step:
                    logger.debug("All plan steps completed")

            # ----------------------------------------------------------
            # Adaptive reflection: check if the LLM should re-evaluate
            # the plan based on the latest tool results.
            # ----------------------------------------------------------
            if plan and plan.total > 1 and plan.current_step:
                if Planner.should_reflect(tool_results, plan):
                    reflection_prompt = Planner.build_reflection_prompt(plan, tool_results)
                    messages.append({"role": "user", "content": reflection_prompt})
                    logger.info("Injected plan reflection checkpoint")

            # Check if stuck
            if self._is_stuck(tool_call_history):
                logger.warning(f"Stuck detected at iteration {iteration}")
                stuck_detected = True
                last_key = tool_call_history[-1] if tool_call_history else ()
                stuck_evidence = f"repeated call: {last_key[0] if last_key else 'tool'}"
                boundary = await self._handle_completion_boundary(
                    llm_client=llm_client,
                    user_message=user_message,
                    messages=messages,
                    plan=plan,
                    iteration=iteration,
                    effective_max_iterations=effective_max_iterations,
                    last_progress_iteration=last_progress_iteration,
                    extension_granted=extension_granted,
                    extension_budget=turn_extension_budget,
                    deterministic_stuck=stuck_evidence,
                )
                if boundary["extend"]:
                    extension_granted = True
                    effective_max_iterations = iteration + turn_extension_budget
                    plan_nudge_count = 0
                    tool_call_history.clear()
                    messages.append({"role": "user", "content": boundary["nudge"]})
                    logger.info(
                        f"Granted {turn_extension_budget} recovery turn(s) at iteration "
                        f"{iteration} ({boundary['verdict']}: {boundary['reason']})"
                    )
                    continue
                if draft_streamed:
                    await self._emit(event_callback, {"type": "text_reset"})
                    draft_streamed = False
                reason = build_wrapup_reason(
                    verdict=boundary["verdict"],
                    reason=boundary["reason"],
                    advice=boundary["advice"],
                )
                final_response = await self._final_summary(
                    llm_client,
                    messages,
                    reason,
                    pending_step_descriptions(plan),
                )
                return self._build_result(
                    final_response, tools_executed, iteration, True, plan, _turn_trace()
                )

    @staticmethod
    def _build_result(
        response: str,
        tools_executed: List[str],
        iterations: int,
        stuck_detected: bool,
        plan: Optional[PlanTracker] = None,
        tool_trace: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Build the standard result dict, including plan metadata when available."""
        result: Dict[str, Any] = {
            "response": response,
            "tools_executed": tools_executed,
            "iterations": iterations,
            "stuck_detected": stuck_detected,
        }
        if tool_trace:
            result[TRACE_KEY] = tool_trace
        if plan and plan.total > 1:
            result["plan_steps_completed"] = plan.completed_count
            result["plan_steps_total"] = plan.total
        return result

    # ------------------------------------------------------------------
    # Response self-validation
    # ------------------------------------------------------------------

    @staticmethod
    async def _validate_response(
        llm_client: LLMClient,
        user_message: str,
        final_response: str,
        messages: List[Dict[str, Any]],
        plan: Optional[PlanTracker] = None,
        iteration: int = 0,
        max_iterations: int = 0,
        recent_progress: bool = True,
        stalled: bool = False,
        pending_desc: str = "",
        deterministic_stuck: str = "",
    ) -> Dict[str, Any]:
        """Ask the worker model whether the proposed response completes the task.

        Returns a normalized verdict dict with ``verdict``, ``complete``,
        ``reason``, ``advice`` and ``available``. Defaults to complete on any
        parsing or API failure so a broken validator never blocks a legitimate
        response; ``available`` is False so boundary decisions do not grant
        more turns on that basis.
        """
        prompt_messages = build_gate_prompt(
            user_message=user_message,
            final_response=final_response,
            messages=messages,
            plan=plan,
            iteration=iteration,
            max_iterations=max_iterations,
            pending_desc=pending_desc,
            recent_progress=recent_progress,
            stalled=stalled,
            deterministic_stuck=deterministic_stuck,
        )
        try:
            resp = await run_llm_blocking(
                llm_client.complete,
                messages=prompt_messages,
                model_override=llm_client.config.get_worker_model(),
                max_tokens=220,
            )
            content = (resp.choices[0].message.content or "").strip()
            verdict = parse_verdict_content(content)
            if verdict is not None:
                verdict["available"] = True
                return verdict
            logger.warning("Response validation returned no parseable JSON")
        except Exception as exc:
            logger.warning(f"Response validation call failed, assuming complete: {exc}")

        return {
            "verdict": "complete",
            "complete": True,
            "reason": "",
            "advice": "",
            "available": False,
        }

    async def _handle_completion_boundary(
        self,
        *,
        llm_client: LLMClient,
        user_message: str,
        messages: List[Dict[str, Any]],
        plan: Optional[PlanTracker],
        iteration: int,
        effective_max_iterations: int,
        last_progress_iteration: int,
        extension_granted: bool,
        extension_budget: int,
        deterministic_stuck: str = "",
    ) -> Dict[str, Any]:
        """Assess a run at its turn budget or a detected loop.

        Returns {"extend": True, "nudge", ...} when a one-time extension should
        be granted, otherwise {"extend": False, "verdict", "reason", "advice"}
        to let the caller wrap up with actionable instructions.
        """
        pending_desc = pending_step_descriptions(plan)
        recent_progress = (iteration - last_progress_iteration) < STALL_WINDOW
        validation = await self._validate_response(
            llm_client=llm_client,
            user_message=user_message,
            final_response="",
            messages=messages,
            plan=plan,
            iteration=iteration,
            max_iterations=effective_max_iterations,
            recent_progress=recent_progress,
            stalled=not recent_progress,
            pending_desc=pending_desc,
            deterministic_stuck=deterministic_stuck,
        )
        verdict_info = normalize_verdict(validation)
        verdict = verdict_info["verdict"]
        available = validation.get("available", True)
        if deterministic_stuck and verdict not in ("stuck", "blocked"):
            verdict = "stuck"
            verdict_info["verdict"] = "stuck"
        elif not available:
            # A failed validator call must not frame a cut-off run as complete.
            verdict = "needs_more_turns"
            verdict_info["verdict"] = "needs_more_turns"

        extend = available and should_extend(
            verdict=verdict,
            extension_granted=extension_granted,
            budget=extension_budget,
            recent_progress=recent_progress,
        )
        if extend:
            nudge = build_extension_nudge(
                verdict=verdict,
                reason=verdict_info["reason"],
                advice=verdict_info["advice"],
                pending_desc=pending_desc,
                budget=extension_budget,
                unseen_notice=UNSEEN_NOTICE,
                deterministic_stuck=deterministic_stuck,
            )
            return {
                "extend": True,
                "verdict": verdict,
                "reason": verdict_info["reason"],
                "advice": verdict_info["advice"],
                "nudge": nudge,
            }
        return {
            "extend": False,
            "verdict": verdict,
            "reason": verdict_info["reason"],
            "advice": verdict_info["advice"],
        }

    # ------------------------------------------------------------------
    # Adaptive planning helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _handle_revise_plan(plan: PlanTracker, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a revise_plan tool call by mutating the PlanTracker."""
        return handle_revise_plan(plan, arguments)

    # ------------------------------------------------------------------
    # ask_user suspension / resumption helpers
    # ------------------------------------------------------------------

    def _get_suspended_state(self, conversation_id: str) -> Optional[Tuple[Dict[str, Any], str]]:
        """Check if a conversation has a suspended execution awaiting user input.

        Returns a tuple of (suspended_state_dict, message_id) or None.
        """
        try:
            history = self.conversation_service.message_repo.get_recent_messages(
                conversation_id, count=5
            )
            if not history:
                return None
            for msg in reversed(history):
                meta = msg.get("metadata")
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (json.JSONDecodeError, TypeError):
                        meta = None
                if isinstance(meta, dict) and meta.get("suspended_state"):
                    return meta["suspended_state"], msg.get("message_id", "")
        except Exception as e:
            logger.warning(f"Could not check for suspended state: {e}")
        return None

    def _clear_suspended_state(self, conversation_id: str) -> bool:
        """Clear any suspended ask_user state for *conversation_id*.

        Replaces the ``suspended_state`` key in the most-recent suspended
        message's metadata with ``{"cancelled": True}`` so that subsequent
        messages are treated as fresh requests rather than resumed executions.

        Returns True if a suspended state was found and cleared, False otherwise.
        """
        try:
            history = self.conversation_service.message_repo.get_recent_messages(
                conversation_id, count=5
            )
            if not history:
                return False
            for msg in reversed(history):
                meta = msg.get("metadata")
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (json.JSONDecodeError, TypeError):
                        meta = None
                if isinstance(meta, dict) and meta.get("suspended_state"):
                    msg_id = msg.get("message_id", "")
                    if msg_id:
                        self.conversation_service.message_repo.update_metadata(
                            msg_id, {"cancelled": True}
                        )
                        logger.info(f"Cleared suspended state for conversation {conversation_id}")
                    return True
        except Exception as e:
            logger.warning(f"Could not clear suspended state: {e}")
        return False

    def _save_suspended_state(
        self,
        conversation_id: str,
        suspended_state: Dict[str, Any],
        question: str = "",
        pending_input: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Persist suspended execution state as an assistant message with metadata.

        Returns the message_id of the created message so it can be cleared
        after resumption.
        """
        content = question or "I have a question for you..."
        msg = self.conversation_service.add_message(
            conversation_id=conversation_id,
            role="assistant",
            content=content,
            # pending_input is what a client needs to show the question again after a reload
            metadata={"suspended_state": suspended_state, "pending_input": pending_input},
        )
        return msg.get("message_id", "")

    async def _resume_suspended_execution(
        self,
        conv_id: str,
        user_answer: str,
        suspended_state: Dict[str, Any],
        suspended_message_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        channel: str = "webui",
        contact_identifier: Optional[str] = None,
        event_callback: Optional[Callable[[dict], Awaitable[None]]] = None,
        reply_thread_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resume a suspended execution with the user's answer.

        Restores the full message history and plan state, injects the
        user's answer as the tool result for the original ``ask_user``
        call, and continues the conversation loop.
        """
        # Store the user's answer as a message
        answer_msg = self.conversation_service.add_message(
            conversation_id=conv_id,
            role="user",
            content=user_answer,
            metadata=metadata,
        )
        if answer_msg.get("message_id"):
            bind_turn(conv_id, answer_msg["message_id"])

        # Restore state
        messages = self._deserialize_messages(suspended_state.get("messages", []))
        tools_executed = suspended_state.get("tools_executed", [])
        iteration = suspended_state.get("iteration", 0)
        plan = None
        if suspended_state.get("plan"):
            plan = PlanTracker.from_dict(suspended_state["plan"])
        tool_call_history = deque(
            [tuple(x) for x in suspended_state.get("tool_call_history", [])],
            maxlen=10,
        )
        plan_nudge_count = suspended_state.get("plan_nudge_count", 0)
        effective_max_iterations = suspended_state.get("effective_max_iterations", 0)
        extension_granted = bool(suspended_state.get("extension_granted", False))
        last_progress_iteration = suspended_state.get("last_progress_iteration", 0)

        # Find and update the ask_user tool result with the user's answer
        ask_user_tc_id = suspended_state.get("ask_user_tool_call_id")
        if ask_user_tc_id:
            for msg in messages:
                if msg.get("role") == "tool" and msg.get("tool_call_id") == ask_user_tc_id:
                    msg["content"] = json.dumps(
                        {
                            "status": "user_responded",
                            "user_answer": user_answer,
                            "note": RESUME_NOTICE,
                        }
                    )
                    break

        # Rebuild tools and LLM client
        selected_skills = self._select_skills(
            # Use the original user message from the first user message in history
            next(
                (m.get("content", "") for m in messages if m.get("role") == "user"),
                user_answer,
            )
        )
        tools = self._get_tools_from_skills(selected_skills)
        if plan and plan.total > 1:
            tools = self._inject_plan_tools(tools)
        origin_channel = suspended_state.get("origin_channel") or channel
        if origin_channel == "system" and self._cfg_bool("automations.ask_user", False):
            tools = self._with_ask_user(tools)
        llm_client = self._get_llm_client()

        # Continue the conversation loop from where we left off
        result = await self._execute_conversation_loop(
            llm_client=llm_client,
            system_prompt="",
            user_message=user_answer,
            conversation_id=conv_id,
            tools=tools,
            plan=plan,
            channel=channel,
            contact_identifier=contact_identifier,
            reply_thread_ts=reply_thread_ts,
            resume_messages=messages,
            resume_iteration=iteration,
            resume_tools_executed=tools_executed,
            resume_tool_call_history=tool_call_history,
            resume_plan_nudge_count=plan_nudge_count,
            resume_effective_max_iterations=effective_max_iterations,
            resume_extension_granted=extension_granted,
            resume_last_progress_iteration=last_progress_iteration,
            origin_channel=origin_channel,
            resume_trace_start=suspended_state.get("trace_start", 0),
            event_callback=event_callback,
        )

        # Clear the suspended state from the original message to prevent
        # stale re-detection.
        if suspended_message_id:
            try:
                self.conversation_service.message_repo.update_metadata(
                    suspended_message_id, {"resumed": True}
                )
            except Exception as e:
                logger.warning(f"Could not clear suspended state metadata: {e}")

        # Handle the result (might suspend again)
        if result.get("awaiting_input"):
            self._save_suspended_state(
                conv_id,
                result["suspended_state"],
                question=result["response"] or result["pending_input"]["question"],
                pending_input=result["pending_input"],
            )
            return {
                "response": result["response"],
                "conversation_id": conv_id,
                "skills_used": [s.name for s in selected_skills],
                "tools_executed": result["tools_executed"],
                "iterations": result["iterations"],
                "stuck_detected": result["stuck_detected"],
                "pending_input": result["pending_input"],
            }

        # Store final response
        response_metadata = {
            "skills_used": [s.name for s in selected_skills],
            "tools_executed": result["tools_executed"],
            "iterations": result["iterations"],
            "stuck_detected": result["stuck_detected"],
        }
        if "plan_steps_total" in result:
            response_metadata["plan_steps_completed"] = result["plan_steps_completed"]
            response_metadata["plan_steps_total"] = result["plan_steps_total"]
        if result.get(TRACE_KEY):
            response_metadata[TRACE_KEY] = result[TRACE_KEY]

        self.conversation_service.add_message(
            conversation_id=conv_id,
            role="assistant",
            content=result["response"],
            metadata=response_metadata,
        )

        # Auto-compaction after resumed turn (same pattern as handle_message)
        try:
            auto_compact = self.settings_service.get_config_with_fallback("llm.auto_compact", True)
            if auto_compact and self.memory_service.should_summarize(conv_id):
                asyncio.create_task(self._run_auto_compaction(conv_id, llm_client.config.model))
                logger.debug(f"Auto-compaction scheduled for conversation: {conv_id}")
        except Exception as e:
            logger.warning(f"Could not schedule auto-compaction: {e}")

        return {
            "response": result["response"],
            "conversation_id": conv_id,
            "skills_used": [s.name for s in selected_skills],
            "tools_executed": result["tools_executed"],
            "iterations": result["iterations"],
            "stuck_detected": result["stuck_detected"],
        }

    @staticmethod
    def _serialize_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Serialize messages for suspension storage."""
        return serialize_messages(messages)

    @staticmethod
    def _deserialize_messages(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Restore messages from suspension storage."""
        return deserialize_messages(data)

    def _is_stuck(self, tool_call_history: deque) -> bool:
        """
        Detect if the LLM is stuck in a loop.

        Detection criteria:
        1. Same tool + same args called 3+ times consecutively
        2. Same (tool, args) pair appears 5+ times in last 10 calls

        Calling the same tool with *different* arguments (e.g. labelling
        different emails) is legitimate iteration, not a stuck loop.
        """
        if len(tool_call_history) < 3:
            return False

        history = list(tool_call_history)

        # Check for consecutive repeats (same tool + same args)
        if len(history) >= 3:
            last_three = history[-3:]
            if len(set(last_three)) == 1:
                logger.debug(f"Stuck: same call repeated 3 times: {last_three[0][0]}")
                return True

        # Check for same (tool + args) pair called many times.
        # This checks the full tuple, so same tool with different args
        # (legitimate iteration) won't trigger it.
        if len(history) >= 7:
            call_counts = Counter(history[-10:])
            most_common_call, count = call_counts.most_common(1)[0]
            if count >= 5:
                logger.debug(
                    f"Stuck: identical call '{most_common_call[0]}' repeated {count} times"
                )
                return True

        return False

    @staticmethod
    def _strip_images_from_messages(
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Strip image_url content parts from messages, keeping only text.

        Called before iteration 2+ when a separate media model handled the
        image on iteration 1, so the main model (which may not support
        multimodal input) receives text-only messages.
        """
        result = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [p.get("text", "") for p in content if p.get("type") == "text"]
                text = " ".join(t for t in text_parts if t).strip()
                result.append({**msg, "content": text or "[image]"})
            else:
                result.append(msg)
        return result

    @staticmethod
    def _inject_image_into_messages(
        messages: List[Dict[str, Any]],
        image_base64: str,
        image_mimetype: str,
    ) -> List[Dict[str, Any]]:
        """
        Convert the last user message to multimodal format with an image.

        Replaces the simple string content of the final user message with the
        OpenAI vision format so that models with vision capabilities can
        process the image alongside the text.
        """
        result = list(messages)

        # Find the last user message and convert to multimodal
        for i in range(len(result) - 1, -1, -1):
            if result[i].get("role") == "user":
                text_content = result[i].get("content", "")
                if isinstance(text_content, list):
                    # Already multimodal - append the image
                    parts = list(text_content)
                else:
                    parts = [{"type": "text", "text": text_content or "What's in this image?"}]

                # Strip codec params from mime type
                base_mime = image_mimetype.split(";")[0].strip()

                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{base_mime};base64,{image_base64}",
                        },
                    }
                )
                result[i] = {**result[i], "content": parts}
                break

        return result

    async def _generate_title(self, conversation_id: str, first_message: str) -> None:
        """Fire-and-forget: title a new conversation. Failures are swallowed."""
        try:
            await asyncio.to_thread(
                self.conversation_service.set_initial_title, conversation_id, first_message
            )
        except Exception as e:
            logger.warning(f"Title generation failed for {conversation_id}: {e}")

    async def _run_auto_compaction(self, conversation_id: str, model: str) -> None:
        """Fire-and-forget background task that compresses conversation history.

        Called after a turn completes when should_summarize() returns True.
        Uses the worker model via MemoryService. Failures are swallowed so
        they never surface to the user.
        """
        try:
            logger.info(f"Auto-compaction triggered for conversation: {conversation_id}")
            await asyncio.to_thread(
                self.memory_service.compress_conversation,
                conversation_id,
                None,  # target_tokens: let compress_conversation use its default (70% of max)
                model,
            )
            logger.info(f"Auto-compaction completed for conversation: {conversation_id}")
        except Exception as e:
            logger.warning(f"Auto-compaction failed for {conversation_id}: {e}")
