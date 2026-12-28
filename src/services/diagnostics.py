"""Content-free diagnostics for the platform's administrators (``/managed/diagnostics``).

Answers "why did usage spike" and "why did a job fail" without exposing what anyone said.
Every query names the columns it returns: no message text, prompts, job results or tool
arguments are selected. Error messages can quote content, so they are scrubbed and cut.
"""

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.core.database import DatabaseManager
from src.core.repositories.base import BaseRepository

MAX_ERROR_CHARS = 300
MAX_USAGE_ROWS = 2000
MAX_RUNS = 500

_SCRUB = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"(https?://[^\s?#'\"]+)[?#][^\s'\"]*"), r"\1?<query>"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer <secret>"),
    (re.compile(r"\b(?:sk|pk|rk|xox[abpr]|ghp|gho|oat|oapat)[-_][\w-]{8,}"), "<secret>"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+"), "<secret>"),
    (re.compile(r"\b(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{32,}\b"), "<secret>"),
)


def scrub_error(message: Any) -> Optional[str]:
    """One short line of an error, without addresses, query strings or key-like strings."""
    if not message:
        return None
    text = " ".join(str(message).split())
    for pattern, replacement in _SCRUB:
        text = pattern.sub(replacement, text)
    return text if len(text) <= MAX_ERROR_CHARS else text[: MAX_ERROR_CHARS - 1] + "…"


def _sql_time(value: datetime) -> str:
    """A timestamp as SQLite's ``datetime()`` writes it, in UTC."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _duration_seconds(started: Any, completed: Any) -> Optional[float]:
    try:
        delta = datetime.fromisoformat(str(completed)) - datetime.fromisoformat(str(started))
    except (TypeError, ValueError):
        return None
    return round(delta.total_seconds(), 1)


def _failed_steps(result: Any) -> List[Dict[str, Any]]:
    """The steps of a recipe run that failed. A recipe carries on past them, so the run
    itself can read "success"."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return []
    return [
        {"step": step.get("step"), "error": scrub_error(step.get("error"))}
        for step in data["results"]
        if isinstance(step, dict) and step.get("status") == "failed"
    ]


class DiagnosticsService(BaseRepository):
    """Read-only queries behind the diagnostics endpoints."""

    def __init__(self, db_manager: DatabaseManager):
        super().__init__(db_manager)

    def usage(self, start: datetime, end: datetime, step: str = "hour") -> Dict[str, Any]:
        """Token usage between two times, per bucket, model and source."""
        bucket = "%Y-%m-%dT%H:00Z" if step == "hour" else "%Y-%m-%d"
        rows = self.fetch_all(
            """
            SELECT
                strftime(?, timestamp) AS bucket,
                model,
                COALESCE(json_extract(metadata, '$.source'),
                         CASE WHEN json_extract(metadata, '$.compacted')
                              THEN 'compacted' ELSE 'background' END) AS source,
                json_extract(metadata, '$.source_id') AS source_id,
                COUNT(*) AS calls,
                SUM(CASE WHEN json_extract(metadata, '$.failed') THEN 1 ELSE 0 END)
                    AS failed_calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM llm_consumption
            WHERE datetime(timestamp) >= ? AND datetime(timestamp) < ?
              AND NOT COALESCE(json_extract(metadata, '$.baseline'), 0)
            GROUP BY 1, 2, 3, 4
            ORDER BY total_tokens DESC
            LIMIT ?
            """,
            (bucket, _sql_time(start), _sql_time(end), MAX_USAGE_ROWS + 1),
        )
        truncated = len(rows) > MAX_USAGE_ROWS
        rows = rows[:MAX_USAGE_ROWS]
        names = self._job_names()
        for row in rows:
            row["source_name"] = names.get(row["source_id"]) if row["source_id"] else None
        rows.sort(key=lambda r: (r["bucket"], -r["total_tokens"]))
        return {"step": step, "rows": rows, "truncated": truncated}

    def jobs(self) -> Dict[str, Any]:
        """Scheduled jobs and one-time tasks: names and schedules, never their prompts."""
        jobs = self.fetch_all("""
            SELECT job_id, name, cron_expression, enabled, job_type, tool_name, delivery_channel,
                   last_run_at, next_run_at, created_at, updated_at,
                   CASE WHEN json_valid(steps) THEN json_array_length(steps) END AS step_count
            FROM cron_jobs ORDER BY name
            """)
        for job in jobs:
            job["enabled"] = bool(job["enabled"])
        tasks = self.fetch_all("""
            SELECT task_id, name, scheduled_time, job_type, tool_name, status, error_message,
                   created_at, completed_at
            FROM future_tasks ORDER BY scheduled_time DESC LIMIT 100
            """)
        for task in tasks:
            task["error_message"] = scrub_error(task["error_message"])
        return {"cron_jobs": jobs, "future_tasks": tasks}

    def job_runs(
        self,
        since: datetime,
        status: Optional[str] = None,
        job_id: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Runs since a time, newest first. ``status="failed"`` also finds runs that were
        recorded as successful but had a failed recipe step."""
        conditions = ["datetime(e.started_at) >= ?"]
        params: List[Any] = [_sql_time(since)]
        if job_id:
            conditions.append("e.job_id = ?")
            params.append(job_id)
        if status == "failed":
            conditions.append(
                "(e.status IN ('failed', 'cancelled') OR (json_valid(e.result) AND EXISTS ("
                "SELECT 1 FROM json_each(e.result, '$.results') AS s "
                "WHERE json_extract(s.value, '$.status') = 'failed')))"
            )
        elif status:
            conditions.append("e.status = ?")
            params.append(status)
        limit = max(1, min(limit, MAX_RUNS))
        rows = self.fetch_all(
            f"""
            SELECT e.job_id, e.job_type, e.started_at, e.completed_at, e.status,
                   e.error_message, e.result, COALESCE(c.name, f.name) AS job_name
            FROM job_executions e
            LEFT JOIN cron_jobs c ON e.job_id = c.job_id AND e.job_type = 'cron'
            LEFT JOIN future_tasks f ON e.job_id = f.task_id AND e.job_type = 'future_task'
            WHERE {" AND ".join(conditions)}
            ORDER BY e.started_at DESC
            LIMIT ?
            """,
            tuple(params) + (limit + 1,),
        )
        runs = [
            {
                "job_id": row["job_id"],
                "job_type": row["job_type"],
                "job_name": row["job_name"],
                "status": row["status"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                "duration_seconds": _duration_seconds(row["started_at"], row["completed_at"]),
                "error": scrub_error(row["error_message"]),
                "failed_steps": _failed_steps(row["result"]),
            }
            for row in rows[:limit]
        ]
        return {"runs": runs, "truncated": len(rows) > limit}

    def tool_activity(self, since: datetime) -> Dict[str, Any]:
        """Calls and failures per tool since a time, with the latest error. No arguments."""
        rows = self.fetch_all(
            """
            SELECT service_name, action,
                   COUNT(*) AS calls,
                   SUM(CASE WHEN success THEN 0 ELSE 1 END) AS failures,
                   MAX(timestamp) AS last_at,
                   MAX(CASE WHEN success THEN NULL ELSE timestamp END) AS last_failure_at
            FROM audit_log
            WHERE datetime(timestamp) >= ?
            GROUP BY service_name, action
            ORDER BY failures DESC, calls DESC
            LIMIT 200
            """,
            (_sql_time(since),),
        )
        for row in rows:
            row["last_error"] = None
            if row["last_failure_at"]:
                latest = self.fetch_one(
                    "SELECT error_message FROM audit_log WHERE timestamp = ? AND action IS ? "
                    "AND NOT success LIMIT 1",
                    (row["last_failure_at"], row["action"]),
                )
                row["last_error"] = scrub_error(latest and latest["error_message"])
        return {"tools": rows}

    def _job_names(self) -> Dict[str, str]:
        rows = self.fetch_all(
            "SELECT job_id AS id, name FROM cron_jobs "
            "UNION ALL SELECT task_id AS id, name FROM future_tasks"
        )
        return {row["id"]: row["name"] for row in rows}
