"""What caused the LLM calls running right now: a chat, a channel, a scheduled job.

The usage recorder writes this next to every ``llm_consumption`` row, so a day's tokens can
be broken down by cause (``/managed/diagnostics/usage``). The binding follows the running
task into everything it starts, including sub-tasks and worker threads.
"""

import contextvars
from contextlib import contextmanager
from typing import Iterator, NamedTuple, Optional

CHAT = "chat"
SCHEDULED_JOB = "scheduled_job"
FUTURE_TASK = "future_task"


class UsageSource(NamedTuple):
    kind: str
    ref: Optional[str] = None  # job or task id


_current: contextvars.ContextVar[Optional[UsageSource]] = contextvars.ContextVar(
    "usage_source", default=None
)


@contextmanager
def usage_source(kind: str, ref: Optional[str] = None) -> Iterator[None]:
    """Attribute the LLM calls made inside this block to ``kind``."""
    token = _current.set(UsageSource(kind, ref))
    try:
        yield
    finally:
        _current.reset(token)


def get_usage_source() -> Optional[UsageSource]:
    return _current.get()


def source_for_message(channel: str, metadata: Optional[dict]) -> UsageSource:
    """The source of a ``handle_message`` call that isn't a sub-task."""
    meta = metadata or {}
    if meta.get("source") == "cron_job":
        return UsageSource(SCHEDULED_JOB, meta.get("job_id"))
    if meta.get("source") == "future_task":
        return UsageSource(FUTURE_TASK, meta.get("task_id"))
    return UsageSource(CHAT if channel == "webui" else channel)
