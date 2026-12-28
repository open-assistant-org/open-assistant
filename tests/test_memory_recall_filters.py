"""Tests for the memory_recall date/conversation/channel filters and raw matches.

Covers the quick-fix that makes 'as we discussed yesterday' and 'in conversation
XYZ we discussed ...' answerable:
- when/date_from/date_to resolved in the user's timezone (not UTC)
- conversation_id / channel restriction
- per-keyword hit counts and raw matching messages returned
- LIKE wildcard escaping and loud failure on unrecognized time phrases
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.core.repositories.conversation import ConversationRepository
from src.services.system import SystemService


class _TzSettings:
    """Minimal settings stand-in exposing only user.timezone."""

    def __init__(self, tz_name: str):
        self.tz_name = tz_name

    def get_config_with_fallback(self, key, default=None):
        return self.tz_name if key == "user.timezone" else default


def _msg(db, conversation_id, role, content, timestamp, is_internal=0):
    conn = db.get_connection()
    conn.execute(
        """INSERT INTO messages (message_id, conversation_id, role, content, timestamp, is_internal)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (str(uuid4()), conversation_id, role, content, timestamp, is_internal),
    )
    conn.commit()
    conn.close()


def _conv(db, conversation_id, channel="webui", metadata=None):
    ConversationRepository(db).create(
        conversation_id=conversation_id,
        channel=channel,
        contact_identifier="u1",
        metadata=metadata,
    )


def test_recall_returns_raw_matches_and_keyword_hits(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "user", "let's deploy the new build", "2026-12-20T10:00:00")
    _msg(clean_temp_db, "c1", "assistant", "sure, deploy planned for Friday", "2026-12-20T10:01:00")
    _msg(clean_temp_db, "c1", "assistant", "nothing relevant here", "2026-12-20T10:02:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["deploy"], question="when is the deploy?")

    assert res["success"] is True
    assert res["matched_conversations"] == 1
    assert res["keyword_hits"]["deploy"] == 2
    match = res["matches"][0]
    assert match["conversation_id"] == "c1"
    assert match["channel"] == "webui"
    flagged = [m for m in match["matching_messages"] if m["keyword_match"]]
    assert len(flagged) == 2
    assert all("deploy" in m["content"].lower() for m in flagged)
    assert flagged[0]["role"] == "user"
    assert flagged[0]["timestamp"] == "2026-12-20T10:00:00"


def test_recall_date_range_restricts_window(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "user", "old news about deploys", "2026-01-05T09:00:00")
    _msg(clean_temp_db, "c1", "user", "fresh deploy talk", "2026-12-27T09:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(
        query=["deploy"],
        question="what did we say?",
        date_from="2026-12-01",
        date_to="2026-12-28",
    )

    assert res["success"] is True
    assert res["keyword_hits"]["deploy"] == 1
    contents = [m["content"] for m in res["matches"][0]["matching_messages"]]
    assert contents == ["fresh deploy talk"]


def test_recall_when_yesterday_uses_utc_day_bounds(clean_temp_db):
    _conv(clean_temp_db, "c1")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    yesterday = (now - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    older = (now - timedelta(days=10)).replace(hour=12, minute=0, second=0, microsecond=0)
    _msg(clean_temp_db, "c1", "user", "deploy chat", yesterday.isoformat())
    _msg(clean_temp_db, "c1", "user", "deploy chat", older.isoformat())

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(
        query=["deploy"], question="what did we discuss yesterday?", when="yesterday"
    )

    assert res["success"] is True
    assert res["keyword_hits"]["deploy"] == 1
    assert res["matches"][0]["matching_messages"][0]["timestamp"].startswith(
        yesterday.date().isoformat()
    )


def test_recall_when_yesterday_respects_user_timezone(clean_temp_db):
    # Auckland is UTC+13 in December: its local day starts 13h before UTC midnight.
    tz_name = "Pacific/Auckland"
    tz = __import__("zoneinfo").ZoneInfo(tz_name)
    _conv(clean_temp_db, "c1")

    now_local = datetime.now(tz)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_noon_local = today_start_local - timedelta(days=1) + timedelta(hours=12)
    today_one_local = today_start_local + timedelta(hours=1)
    # Both instants are 'yesterday' or 'today' by UTC calendar in most hours —
    # only the tz-aware window separates them.
    _msg(
        clean_temp_db,
        "c1",
        "user",
        "deploy chat",
        yesterday_noon_local.astimezone(timezone.utc).replace(tzinfo=None).isoformat(),
    )
    _msg(
        clean_temp_db,
        "c1",
        "user",
        "deploy chat",
        today_one_local.astimezone(timezone.utc).replace(tzinfo=None).isoformat(),
    )

    svc = SystemService(db_manager=clean_temp_db, settings_service=_TzSettings(tz_name))
    res = svc.recall_conversation_memory(
        query=["deploy"], question="what did we discuss yesterday?", when="yesterday"
    )

    assert res["success"] is True
    assert res["keyword_hits"]["deploy"] == 1
    assert res["matches"][0]["matching_messages"][0]["timestamp"].startswith(
        yesterday_noon_local.astimezone(timezone.utc).date().isoformat()
    )


def test_recall_conversation_id_restricts(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _conv(clean_temp_db, "c2")
    _msg(clean_temp_db, "c1", "user", "deploy plan alpha", "2026-12-20T10:00:00")
    _msg(clean_temp_db, "c2", "user", "deploy plan beta", "2026-12-21T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(
        query=["deploy"], question="what was the plan?", conversation_id="c2"
    )

    assert res["success"] is True
    assert res["matched_conversations"] == 1
    assert res["matches"][0]["conversation_id"] == "c2"
    assert res["keyword_hits"]["deploy"] == 1


def test_recall_channel_restricts(clean_temp_db):
    _conv(clean_temp_db, "c-web", channel="webui")
    _conv(clean_temp_db, "c-wa", channel="whatsapp")
    _msg(clean_temp_db, "c-web", "user", "deploy the widget", "2026-12-20T10:00:00")
    _msg(clean_temp_db, "c-wa", "user", "deploy the gadget", "2026-12-21T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["deploy"], question="what?", channel="whatsapp")

    assert res["success"] is True
    assert [m["conversation_id"] for m in res["matches"]] == ["c-wa"]


def test_recall_escapes_like_wildcards(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "user", "we are at 100 percent now", "2026-12-20T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["100%"], question="what progress?")

    assert res["success"] is True
    assert res["keyword_hits"]["100%"] == 0
    assert res["matches"] == []


def test_recall_unrecognized_when_fails_loudly(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "user", "deploy chat", "2026-12-20T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(
        query=["deploy"], question="what?", when="sometime last spring"
    )

    assert res["success"] is False
    assert "sometime last spring" in res["error"]


def test_recall_reports_empty_results(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "user", "completely unrelated", "2026-12-20T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["zebra", "deploy"], question="what?")

    assert res["success"] is True
    assert res["matched_conversations"] == 0
    assert res["matches"] == []
    assert res["keyword_hits"] == {"zebra": 0, "deploy": 0}


def test_recall_excludes_internal_rows(clean_temp_db):
    _conv(clean_temp_db, "c1")
    _msg(clean_temp_db, "c1", "assistant", "deploy plan", "2026-12-20T10:00:00", is_internal=1)

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["deploy"], question="what?")

    assert res["success"] is True
    assert res["keyword_hits"]["deploy"] == 0


def test_recall_title_taken_from_metadata(clean_temp_db):
    _conv(clean_temp_db, "c1", metadata={"title": "Deploy planning"})
    _msg(clean_temp_db, "c1", "user", "deploy plan alpha", "2026-12-20T10:00:00")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.recall_conversation_memory(query=["deploy"], question="what?")

    assert res["matches"][0]["title"] == "Deploy planning"
