"""Async task dispatcher for parallel sub-task execution.

The ``AsyncTaskDispatcher`` lets the main conversation handler spawn
independent sub-tasks that run concurrently.  Each dispatched task
receives its own ``handle_message`` call, giving it full access to
skill selection, planning, and tool execution.

Typical flow
------------
1. Main handler calls ``dispatch(description, context, skill)`` → returns *task_id*.
2. A background asyncio.Task runs ``handle_message`` for the description.
   If *skill* is provided, the sub-task is pinned to that specialist's
   context-prompt and tool set, bypassing keyword-based skill selection.
3. The caller uses ``wait_for_tasks`` (LLM tool) to block until all
   dispatched tasks finish, then retrieves their results.
4. The main loop refuses to return a final response while any sub-tasks
   are still running, guaranteeing no tasks are left unmonitored.
5. Each sub-task is persisted to the ``agent_tasks`` table via the
   optional ``AgentTaskRepository`` so state survives restarts and is
   visible in the admin UI.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.core import concurrency
from src.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class AsyncTask:
    """Represents a single dispatched background task."""

    task_id: str
    description: str
    skill: Optional[str] = None  # pinned specialist skill name, if any
    # Explicit tool names requested for this sub-task.  When set (and no skill
    # is pinned), the sub-task runs as a focused worker with exactly these
    # tools instead of deriving its tool set from keyword-selected skills.
    tools: Optional[List[str]] = None
    status: str = "running"  # running | completed | failed
    result: str = ""
    error: str = ""
    tools_executed: List[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    # Parent conversation this sub-task belongs to — used to re-attach
    # finished-but-uncollected results on a later turn.
    conversation_id: str = ""
    # True once the task's terminal result has been surfaced back to the
    # parent conversation (either collected by wait_for_tasks/get_task_result
    # or re-attached on a subsequent turn).  Prevents reporting it twice.
    reported: bool = False
    # Parent turn's SSE event callback, if any — sub-task tool events are
    # forwarded through it (tagged with this task's id/skill). Not serialized.
    _event_callback: Optional[Callable[[dict], Awaitable[None]]] = field(
        default=None, repr=False, compare=False
    )
    # The underlying asyncio.Task — used by wait_for(); excluded from dict output.
    _asyncio_task: Optional[asyncio.Task] = field(default=None, repr=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize task state for returning to the LLM."""
        return {
            "task_id": self.task_id,
            "description": self.description,
            "status": self.status,
            **({"skill": self.skill} if self.skill else {}),
            **({"tools": self.tools} if self.tools else {}),
            # Only include result / error when relevant to reduce token waste
            **({"result": self.result} if self.status == "completed" else {}),
            **({"error": self.error} if self.status == "failed" else {}),
            "tools_executed": self.tools_executed,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }


class AsyncTaskDispatcher:
    """
    Dispatches sub-tasks that execute asynchronously in the background.

    Each sub-task is a full ``handle_message`` invocation — it gets its own
    skill selection, planning loop, and stuck detection, identical to a
    top-level user request.  When *skill* is provided, the sub-task is
    pinned to that specialist's context-prompt and tool set instead of
    re-running keyword-based skill selection.

    Sub-tasks can themselves dispatch further sub-tasks, enabling arbitrary
    depth of parallel work.

    The ``wait_for`` coroutine is used by the ``wait_for_tasks`` inline tool
    handler to properly block until a set of tasks has finished (with an
    optional timeout), after which the main loop can collect results and
    respond to the user.

    Task state is persisted to the ``agent_tasks`` table when a
    ``task_repo`` is provided, making sub-task progress visible after
    restarts.
    """

    def __init__(self, handle_message_fn: Callable, task_repo=None) -> None:
        """
        Args:
            handle_message_fn: Async callable with the signature::

                handle_message(
                    message: str,
                    channel: str = "subtask",
                    pinned_skill: Optional[str] = None,
                    requested_tools: Optional[List[str]] = None,
                ) -> dict

            Typically ``MessageHandler.handle_message`` bound to an instance.

            task_repo: Optional ``AgentTaskRepository`` instance.  When
                provided, each dispatched task is persisted to the
                ``agent_tasks`` database table.
        """
        self._handle_message = handle_message_fn
        self._task_repo = task_repo
        self._tasks: Dict[str, AsyncTask] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def dispatch(
        self,
        description: str,
        context: str = "",
        skill: Optional[str] = None,
        conversation_id: Optional[str] = None,
        event_callback: Optional[Callable[[dict], Awaitable[None]]] = None,
        tools: Optional[List[str]] = None,
    ) -> str:
        """
        Dispatch *description* as an async sub-task.

        Args:
            description: Self-contained instruction for the sub-task.
            context: Optional context from the parent conversation (e.g.
                earlier results, user preferences).
            skill: Optional specialist skill name to pin for this sub-task.
                When set, the sub-task uses only that skill's context-prompt
                and tools rather than running keyword-based skill selection.
            conversation_id: Parent conversation ID, used when persisting the
                task record to the ``agent_tasks`` table.
            event_callback: Optional SSE callback of the parent turn. When given,
                the sub-task's ``tool_call`` / ``tool_result`` / ``tool_progress``
                events are forwarded (tagged with ``subtask_id`` and ``skill``),
                bracketed by ``subtask_start`` / ``subtask_end``.
            tools: Optional explicit list of tool names the sub-task needs.
                When set (and no skill is pinned), the sub-task runs as a
                focused worker with exactly these tools instead of deriving
                its tool set from keyword-selected skills.

        Returns:
            A short *task_id* string (8 hex chars).  Pass this to
            ``wait_for_tasks`` or ``get_task_result`` to monitor progress.
        """
        task_id = uuid.uuid4().hex[:8]
        message = description
        if context:
            message = f"Context from parent task:\n{context}\n\nTask: {description}"

        task = AsyncTask(
            task_id=task_id,
            description=description,
            skill=skill,
            tools=tools or None,
            conversation_id=conversation_id or "",
        )
        task._event_callback = event_callback
        self._tasks[task_id] = task

        # Fan-out depth guard: stop sub-tasks that dispatch sub-tasks from
        # recursing without bound and exhausting the thread pool.  The current
        # execution's depth is 0 for a top-level request; the child we're about
        # to spawn runs one level deeper.
        child_depth = concurrency.current_subtask_depth() + 1
        if child_depth > concurrency.MAX_SUBTASK_DEPTH:
            task.status = "failed"
            task.error = (
                f"Maximum sub-task fan-out depth ({concurrency.MAX_SUBTASK_DEPTH}) reached; "
                "perform this work inline instead of dispatching another sub-task."
            )
            task.completed_at = datetime.now(timezone.utc)
            task.reported = False
            logger.warning(
                f"Refused sub-task {task_id} at depth {child_depth} "
                f"(max {concurrency.MAX_SUBTASK_DEPTH}): {description[:100]}"
            )
            self._persist_final(task)
            return task_id

        # Persist the task record so state survives restarts and is visible
        # in the admin UI.
        if self._task_repo:
            try:
                self._task_repo.create_task(
                    task_id=task_id,
                    conversation_id=conversation_id or "",
                    agent_name=skill or "auto",
                    action="dispatch_task",
                    parameters={
                        "description": description,
                        "context": context,
                        "skill": skill,
                        "tools": tools,
                    },
                    status="running",
                )
            except Exception as exc:
                logger.warning(f"Failed to persist sub-task {task_id} to DB: {exc}")

        asyncio_task = asyncio.create_task(
            self._run(task, message, task_id, child_depth), name=f"subtask-{task_id}"
        )
        task._asyncio_task = asyncio_task

        logger.info(
            f"Dispatched sub-task {task_id} [depth={child_depth}]"
            + (f" [skill={skill}]" if skill else "")
            + f": {description[:100]}"
        )
        return task_id

    def get_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        Return current status and (when done) result for *task_id*.

        Marks the task as reported once it has reached a terminal state so it
        is not re-surfaced by :meth:`collect_unreported`.

        Returns ``None`` if the task ID is unknown.
        """
        task = self._tasks.get(task_id)
        if task is None:
            return None
        if task.status != "running":
            task.reported = True
        return task.to_dict()

    def get_running_tasks(self) -> List[Dict[str, Any]]:
        """Return status dicts for all tasks that are still running."""
        return [t.to_dict() for t in self._tasks.values() if t.status == "running"]

    def list_tasks(self) -> List[Dict[str, Any]]:
        """Return status dicts for every tracked task (useful for debugging)."""
        return [t.to_dict() for t in self._tasks.values()]

    def collect_unreported(self, conversation_id: str) -> List[Dict[str, Any]]:
        """Return finished-but-unreported sub-tasks for *conversation_id*.

        A sub-task outlives the wait window that the coordinator gave it (or
        the coordinator hit its iteration budget and returned early).  Its
        result would otherwise be stranded in the background.  Calling this at
        the start of a new turn lets the handler surface those results instead
        of silently dropping them.  Returned tasks are marked *reported* so
        they are only surfaced once.
        """
        collected: List[Dict[str, Any]] = []
        for task in self._tasks.values():
            if (
                task.conversation_id == conversation_id
                and task.status in ("completed", "failed")
                and not task.reported
            ):
                task.reported = True
                collected.append(task.to_dict())
        return collected

    def get_running_for_conversation(self, conversation_id: str) -> List[Dict[str, Any]]:
        """Return status dicts for running sub-tasks of *conversation_id*."""
        return [
            t.to_dict()
            for t in self._tasks.values()
            if t.conversation_id == conversation_id and t.status == "running"
        ]

    def cancel_all_for_conversation(self, conversation_id: str) -> List[str]:
        """Cancel every running sub-task that belongs to *conversation_id*.

        Each in-flight asyncio.Task is cancelled (best-effort) and the
        :class:`AsyncTask` record is immediately marked ``"cancelled"`` so
        callers don't have to wait for the asyncio cancellation to propagate.

        Args:
            conversation_id: The parent conversation whose tasks should stop.

        Returns:
            List of *task_id* strings that were cancelled.
        """
        cancelled_ids: List[str] = []
        for task in self._tasks.values():
            if task.conversation_id == conversation_id and task.status == "running":
                if task._asyncio_task is not None and not task._asyncio_task.done():
                    task._asyncio_task.cancel()
                task.status = "cancelled"
                task.error = "Cancelled by /cancel command."
                task.completed_at = datetime.now(timezone.utc)
                task.reported = True
                cancelled_ids.append(task.task_id)
                self._persist_final(task)
                logger.info(f"Cancelled sub-task {task.task_id} for conversation {conversation_id}")
        return cancelled_ids

    async def wait_for(
        self,
        task_ids: List[str],
        timeout: float = 900,
        poll_interval: float = 15.0,
        progress_callback: Optional[Callable[[Dict[str, int]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """
        Await a set of tasks and return their status dicts.

        The wait polls at ``poll_interval`` so it can emit progress updates
        (via ``progress_callback``) while long-running sub-tasks are still
        working, rather than going silent for the whole ``timeout``.  Tasks
        that are still running when ``timeout`` elapses are **not** cancelled —
        they keep running in the background and can be collected later with
        :meth:`get_status` or :meth:`collect_unreported`.

        Args:
            task_ids: List of task IDs to wait for.  Pass an empty list to
                wait for *all* currently-running tasks.
            timeout: Maximum seconds to wait before returning.  Tasks still
                running at timeout keep ``status="running"`` in the result.
            poll_interval: Seconds between progress checks/callbacks.
            progress_callback: Optional async callback invoked after each poll
                with a counts dict ``{"completed", "failed", "running"}``.

        Returns:
            Mapping of task_id → status dict for every requested task.
        """
        if not task_ids:
            task_ids = [t.task_id for t in self._tasks.values() if t.status == "running"]

        if not task_ids:
            return {}

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        while True:
            pending_handles = [
                task._asyncio_task
                for tid in task_ids
                if (task := self._tasks.get(tid))
                and task._asyncio_task is not None
                and not task._asyncio_task.done()
            ]

            remaining = deadline - loop.time()
            if not pending_handles or remaining <= 0:
                break

            try:
                await asyncio.wait(pending_handles, timeout=min(poll_interval, remaining))
            except Exception as exc:
                logger.warning(f"wait_for encountered an error while waiting: {exc}")
                break

            # Emit a progress update if some tasks are still working.
            if progress_callback:
                counts = self._counts(task_ids)
                if counts["running"]:
                    try:
                        await progress_callback(counts)
                    except Exception as cb_exc:  # noqa: BLE001
                        # Progress callbacks are best-effort; a failure must
                        # not abort the wait or propagate to callers.
                        logger.debug("wait_for progress_callback raised: %s", cb_exc)

        # Mark terminal tasks as reported — the caller is collecting them now.
        results: Dict[str, Any] = {}
        for tid in task_ids:
            task = self._tasks.get(tid)
            if task is None:
                continue
            if task.status != "running":
                task.reported = True
            results[tid] = task.to_dict()
        return results

    def _counts(self, task_ids: List[str]) -> Dict[str, int]:
        """Return completed/failed/running counts for *task_ids*."""
        counts = {"completed": 0, "failed": 0, "running": 0}
        for tid in task_ids:
            task = self._tasks.get(tid)
            if task and task.status in counts:
                counts[task.status] += 1
        return counts

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _persist_final(self, task: AsyncTask) -> None:
        """Best-effort persistence of a task's terminal state to the DB."""
        if not self._task_repo:
            return
        try:
            db_result = (
                {"response": task.result, "tools_executed": task.tools_executed}
                if task.status == "completed"
                else None
            )
            self._task_repo.update_task_status(
                task_id=task.task_id,
                status=task.status,
                completed_at=task.completed_at,
                result=db_result,
                error_message=task.error or None,
            )
        except Exception as exc:
            logger.debug(f"Sub-task {task.task_id}: failed to persist final state to DB: {exc}")

    # Event types a sub-task may forward to the parent's stream. Text events
    # (text_delta / text_reset / iteration_start) are deliberately excluded so
    # they cannot corrupt the parent's draft bubble.
    _FORWARDED_EVENT_TYPES = frozenset(
        {"tool_call", "tool_result", "tool_progress", "subtask_start", "subtask_end"}
    )

    def _make_event_forwarder(self, task: AsyncTask) -> Callable[[dict], Awaitable[None]]:
        """Return a callback that tags and forwards sub-task events to the parent stream."""

        async def forward(event: dict) -> None:
            callback = task._event_callback
            if callback is None or event.get("type") not in self._FORWARDED_EVENT_TYPES:
                return
            try:
                await callback({**event, "subtask_id": task.task_id, "skill": task.skill})
            except Exception as exc:  # noqa: BLE001 - never break the sub-task
                logger.debug(f"Sub-task {task.task_id}: event forward failed: {exc}")

        return forward

    async def _run(self, task: AsyncTask, message: str, task_id: str, depth: int) -> None:
        """Execute the task and record the outcome.

        Runs under the shared sub-task semaphore so background fan-out cannot
        occupy every LLM worker thread and starve interactive requests.  The
        ``subtask_depth`` context variable is set to this task's own depth so
        any further sub-tasks it dispatches are correctly depth-limited.
        """
        # Bound how many sub-tasks execute concurrently.  A task waiting here
        # still reports status="running", which is accurate: it is queued.
        async with concurrency.get_subtask_semaphore():
            depth_token = concurrency.subtask_depth.set(depth)
            started_at = datetime.now(timezone.utc)

            # Mark started_at now that the task is actually running (it may have
            # queued on the semaphore first).
            if self._task_repo:
                try:
                    self._task_repo.update_task_status(
                        task_id=task_id, status="running", started_at=started_at
                    )
                except Exception as exc:
                    logger.debug(f"Sub-task {task_id}: failed to update started_at in DB: {exc}")

            forward = self._make_event_forwarder(task)
            await forward({"type": "subtask_start", "description": task.description[:200]})
            try:
                extra_kwargs: Dict[str, Any] = {}
                if task._event_callback is not None:
                    extra_kwargs["event_callback"] = forward
                result = await self._handle_message(
                    message=message,
                    channel="subtask",
                    pinned_skill=task.skill,
                    requested_tools=task.tools,
                    **extra_kwargs,
                )
                task.status = "completed"
                task.result = result.get("response", "")
                task.tools_executed = result.get("tools_executed", [])
            except Exception as exc:
                logger.error(
                    f"Sub-task {task.task_id} failed: {exc}",
                    exc_info=True,
                )
                task.status = "failed"
                task.error = str(exc)
            finally:
                task.completed_at = datetime.now(timezone.utc)
                concurrency.subtask_depth.reset(depth_token)
                await forward({"type": "subtask_end", "status": task.status})
                tool_count = len(task.tools_executed)
                logger.info(
                    f"Sub-task {task.task_id} {task.status}"
                    + (f" ({tool_count} tools executed)" if tool_count else "")
                )
                self._persist_final(task)
