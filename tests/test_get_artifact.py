"""Tests for the coordinator's get_artifact tool (read back a stored artifact)."""

import json

import pytest

from src.services.system import SystemService


@pytest.fixture
def svc(clean_temp_db, tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    return SystemService(db_manager=clean_temp_db)


def _store(svc, tmp_path, name, data: bytes, **kwargs):
    src = tmp_path / name
    src.write_bytes(data)
    result = svc.store_artifact(source_path=str(src), **kwargs)
    assert result["success"], result
    return result["artifact_id"]


def test_get_artifact_returns_text_content(svc, tmp_path):
    aid = _store(svc, tmp_path, "page.html", b"<h1>Hello</h1>", title="Greeting")
    result = svc.get_artifact(aid)
    assert result["success"] is True
    assert result["content"] == "<h1>Hello</h1>"
    assert result["truncated"] is False
    assert result["title"] == "Greeting"
    assert result["filepath"].endswith("page.html")
    assert result["link"] is None  # private


def test_get_artifact_public_includes_link(svc, tmp_path):
    aid = _store(svc, tmp_path, "r.md", b"# hi", make_public=True)
    assert svc.get_artifact(aid)["link"].endswith(f"/artifact/{aid}")


def test_get_artifact_truncates(svc, tmp_path):
    aid = _store(svc, tmp_path, "big.txt", b"a" * 1000)
    result = svc.get_artifact(aid, max_chars=100)
    assert len(result["content"]) == 100
    assert result["truncated"] is True


def test_get_artifact_binary_returns_metadata_only(svc, tmp_path):
    aid = _store(svc, tmp_path, "doc.pdf", b"%PDF-1.4\x00\x01\x02binary")
    result = svc.get_artifact(aid)
    assert result["success"] is True
    assert result["content"] is None
    assert result["filepath"].endswith("doc.pdf")


def test_get_artifact_unknown_id(svc):
    result = svc.get_artifact("does-not-exist")
    assert result["success"] is False
    assert "not found" in result["error"].lower()


def test_coordinator_has_get_artifact_after_migrations(clean_temp_db):
    conn = clean_temp_db.get_connection()
    try:
        row = conn.execute(
            "SELECT tools FROM agent_definitions WHERE name='coordinator'"
        ).fetchone()
    finally:
        conn.close()
    if row is not None:  # coordinator is seeded by migrations/defaults
        assert "get_artifact" in json.loads(row[0])
