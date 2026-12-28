"""Usage attribution and the content-free ``/managed/diagnostics`` endpoints."""

import asyncio
import json
import types
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import managed
from src.core.concurrency import run_llm_blocking
from src.core.database import DatabaseManager
from src.core.usage_recorder import UsageRecorder, usage_recorder
from src.core.usage_source import (
    SCHEDULED_JOB,
    UsageSource,
    get_usage_source,
    source_for_message,
    usage_source,
)
from src.services.diagnostics import DiagnosticsService, scrub_error
from src.services.message_handler import MessageHandler

SECRET = "PRIVATE-CONTENT-MARKER"


@pytest.fixture
def db(tmp_path):
    manager = DatabaseManager(str(tmp_path / "assistant.db"))
    manager.init_database()
    UsageRecorder.set_db(manager)
    yield manager
    UsageRecorder.clear()


def _run(db, sql, *params):
    conn = db.get_connection()
    conn.execute(sql, params)
    conn.commit()


def _usage(tokens=100):
    return types.SimpleNamespace(prompt_tokens=tokens, completion_tokens=10, total_tokens=None)


def _record(tokens=100):
    usage_recorder.record(_usage(tokens), provider="openrouter", model="m")


def _window():
    now = datetime.now(timezone.utc)
    return now - timedelta(hours=1), now + timedelta(hours=1)


def _add_job(db, job_id="cron-1", name="Nightly scan"):
    _run(
        db,
        "INSERT INTO cron_jobs (job_id, name, cron_expression, job_type, prompt) "
        "VALUES (?, ?, '0 2 * * *', 'prompt', ?)",
        job_id,
        name,
        SECRET,
    )


def _add_run(db, job_id, status, result=None, error=None):
    now = datetime.utcnow()
    _run(
        db,
        "INSERT INTO job_executions (job_id, job_type, started_at, completed_at, status, "
        "result, error_message) VALUES (?, 'cron', ?, ?, ?, ?, ?)",
        job_id,
        (now - timedelta(seconds=5)).isoformat(),
        now.isoformat(),
        status,
        json.dumps(result) if result else None,
        error,
    )


def test_usage_is_grouped_by_source_and_named(db):
    _add_job(db)
    with usage_source(SCHEDULED_JOB, "cron-1"):
        _record(500)
        _record(500)
    with usage_source("chat"):
        _record(50)
    _record(5)

    rows = DiagnosticsService(db).usage(*_window())["rows"]

    by_source = {r["source"]: r for r in rows}
    assert by_source["scheduled_job"]["source_name"] == "Nightly scan"
    assert by_source["scheduled_job"]["calls"] == 2
    assert by_source["scheduled_job"]["prompt_tokens"] == 1000
    assert by_source["chat"]["total_tokens"] == 60
    assert by_source["background"]["calls"] == 1


def test_failed_calls_keep_their_source(db):
    with usage_source("chat"):
        usage_recorder.record_failure(provider="openrouter", model="m")
    row = DiagnosticsService(db).usage(*_window())["rows"][0]
    assert (row["source"], row["failed_calls"]) == ("chat", 1)


def test_llm_threads_and_subtasks_inherit_the_source():
    async def current():
        return get_usage_source()

    async def scenario():
        with usage_source(SCHEDULED_JOB, "cron-1"):
            return await run_llm_blocking(get_usage_source), await asyncio.create_task(current())

    in_thread, in_task = asyncio.run(scenario())
    assert in_thread == in_task == UsageSource(SCHEDULED_JOB, "cron-1")
    assert get_usage_source() is None


@pytest.mark.parametrize(
    "channel,metadata,expected",
    [
        ("webui", None, UsageSource("chat")),
        ("slack", {}, UsageSource("slack")),
        ("system", {"source": "cron_job", "job_id": "j"}, UsageSource("scheduled_job", "j")),
        ("whatsapp", {"source": "future_task", "task_id": "t"}, UsageSource("future_task", "t")),
    ],
)
def test_source_for_message(channel, metadata, expected):
    assert source_for_message(channel, metadata) == expected


def test_handle_message_binds_the_source_and_subtasks_keep_it():
    handler = MessageHandler.__new__(MessageHandler)
    seen = []

    async def fake(message, conversation_id, channel, *rest):
        seen.append(get_usage_source())
        if channel == "webui":
            await handler.handle_message("sub", channel="subtask")
        return {}

    handler._handle_message = fake
    asyncio.run(handler.handle_message("hi"))

    assert seen == [UsageSource("chat"), UsageSource("chat")]
    assert get_usage_source() is None


def test_runs_carry_errors_and_failed_recipe_steps_but_no_results(db):
    _add_job(db)
    _add_run(db, "cron-1", "success", result={"response": SECRET})
    _add_run(
        db,
        "cron-1",
        "success",
        result={
            "results": [
                {"step": 1, "status": "success", "result": SECRET},
                {"step": 2, "status": "failed", "error": "401 for bob@example.com"},
            ]
        },
    )
    _add_run(db, "cron-1", "failed", error="boom")
    since = datetime.now(timezone.utc) - timedelta(days=1)

    service = DiagnosticsService(db)
    failed = service.job_runs(since, status="failed")["runs"]

    assert len(service.job_runs(since)["runs"]) == 3
    assert len(failed) == 2
    assert {"step": 2, "error": "401 for <email>"} in failed[0]["failed_steps"] + failed[1][
        "failed_steps"
    ]
    assert SECRET not in json.dumps(service.job_runs(since))
    assert SECRET not in json.dumps(service.jobs())


def test_tool_activity_counts_without_arguments(db):
    for success, error in ((1, None), (0, "token=abc https://x.test/a?key=1")):
        _run(
            db,
            "INSERT INTO audit_log (timestamp, event_type, service_name, action, details, "
            "success, error_message) VALUES (?, 'tool_execution', 'gmail', 'gmail_search', ?, ?, ?)",
            datetime.utcnow().isoformat(),
            json.dumps({"arguments": SECRET}),
            success,
            error,
        )
    result = DiagnosticsService(db).tool_activity(datetime.now(timezone.utc) - timedelta(days=1))

    tool = result["tools"][0]
    assert (tool["calls"], tool["failures"]) == (2, 1)
    assert tool["last_error"] == "token=abc https://x.test/a?<query>"
    assert SECRET not in json.dumps(result)


def test_scrub_error_removes_secrets_and_cuts():
    text = scrub_error("Bearer abc.def sk-or-v1-0123456789abcdef " + "word " * 200)
    assert "abc.def" not in text and "0123456789" not in text
    assert len(text) == 300


def test_endpoints_need_the_managed_key(db, monkeypatch):
    monkeypatch.setattr(managed, "_MANAGED_API_KEY", "k")
    app = FastAPI()
    app.state.db_manager = db
    app.include_router(managed.router)
    client = TestClient(app)
    params = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"}

    assert client.get("/managed/diagnostics/usage", params=params).status_code == 401
    key = {"X-Managed-Key": "k"}
    assert client.get("/managed/diagnostics/usage", params=params, headers=key).status_code == 200
    for path in ("jobs", "job-runs", "tool-activity"):
        assert client.get(f"/managed/diagnostics/{path}", headers=key).status_code == 200
    params["to"] = "2027-01-01T00:00:00Z"
    assert client.get("/managed/diagnostics/usage", params=params, headers=key).status_code == 400
