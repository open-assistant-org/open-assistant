"""Tests for SystemService.get_conversation_text activity filtering.

These cover the fixes that make the nightly memory/soul jobs' "is there any
activity?" probe accurate:
- internal/transparency rows (is_internal=1) are excluded
- the 'system' channel (the jobs' own scheduled runs) is excluded when no
  explicit channel is requested
- the `hours` parameter yields a true rolling window
"""

from src.core.repositories.conversation import ConversationRepository
from src.core.repositories.message import MessageRepository
from src.services.system import SystemService


def _seed(db):
    conv_repo = ConversationRepository(db)
    msg_repo = MessageRepository(db)

    # A real user conversation on the webui channel.
    conv_repo.create(conversation_id="c-user", channel="webui", contact_identifier="u1")
    msg_repo.create("c-user", "user", "hello there")
    msg_repo.create("c-user", "assistant", "hi, how can I help?")
    # A transparency/internal row inside the same conversation — must be ignored.
    msg_repo.create("c-user", "assistant", "SYSTEM PROMPT DUMP", is_internal=True)

    # The nightly job's own scheduled run, on the 'system' channel — must be
    # ignored so the job never counts itself as user activity.
    conv_repo.create(conversation_id="c-sys", channel="system", contact_identifier="cron_x")
    msg_repo.create("c-sys", "user", "nightly memory update prompt")
    msg_repo.create("c-sys", "assistant", "extracted some facts")


def test_excludes_internal_and_system_channel(clean_temp_db):
    _seed(clean_temp_db)
    svc = SystemService(db_manager=clean_temp_db)

    res = svc.get_conversation_text(hours=24)

    assert res["success"] is True
    # Only the 2 real user/assistant rows from the webui conversation.
    assert res["total_messages"] == 2
    channels = {m["channel"] for m in res["messages"]}
    assert channels == {"webui"}
    contents = [m["content"] for m in res["messages"]]
    assert "SYSTEM PROMPT DUMP" not in contents


def test_empty_when_only_system_activity(clean_temp_db):
    """A day where only the jobs themselves 'talked' reads as idle."""
    conv_repo = ConversationRepository(clean_temp_db)
    msg_repo = MessageRepository(clean_temp_db)
    conv_repo.create(conversation_id="c-sys", channel="system", contact_identifier="cron_x")
    msg_repo.create("c-sys", "assistant", "job chatter")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.get_conversation_text(hours=24)

    assert res["success"] is True
    assert res["total_messages"] == 0
    assert res["messages"] == []


def test_explicit_channel_still_filters_internal(clean_temp_db):
    _seed(clean_temp_db)
    svc = SystemService(db_manager=clean_temp_db)

    res = svc.get_conversation_text(hours=24, channel="webui")

    assert res["total_messages"] == 2
    assert all(m["channel"] == "webui" for m in res["messages"])


class _TzSettings:
    """Minimal settings stand-in exposing only user.timezone."""

    def __init__(self, tz_name: str):
        self.tz_name = tz_name

    def get_config_with_fallback(self, key, default=None):
        return self.tz_name if key == "user.timezone" else default


def test_conversation_id_and_query_filters(clean_temp_db):
    _seed(clean_temp_db)
    svc = SystemService(db_manager=clean_temp_db)

    res = svc.get_conversation_text(hours=24, conversation_id="c-user", query="hello")

    assert res["success"] is True
    assert res["total_messages"] == 1
    assert res["messages"][0]["content"] == "hello there"
    assert res["messages"][0]["conversation_id"] == "c-user"


def test_query_requires_all_terms(clean_temp_db):
    _seed(clean_temp_db)
    svc = SystemService(db_manager=clean_temp_db)

    both = svc.get_conversation_text(hours=24, conversation_id="c-user", query="hello there")
    assert both["total_messages"] == 1

    none = svc.get_conversation_text(hours=24, conversation_id="c-user", query="hello missing")
    assert none["total_messages"] == 0


def test_query_escapes_like_wildcards(clean_temp_db):
    conv_repo = ConversationRepository(clean_temp_db)
    msg_repo = MessageRepository(clean_temp_db)
    conv_repo.create(conversation_id="c-pct", channel="webui", contact_identifier="u1")
    msg_repo.create("c-pct", "user", "we are at 100 percent now")

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.get_conversation_text(hours=24, conversation_id="c-pct", query="100%")

    assert res["total_messages"] == 0


def test_default_since_uses_user_timezone(clean_temp_db):
    # Auckland is UTC+13 in December. Its local day starts 13h before UTC
    # midnight, so 'today' locally begins while it is still yesterday in UTC —
    # the UTC-based default would wrongly include the previous local evening.
    import uuid as uuid_module
    import zoneinfo
    from datetime import datetime, timedelta, timezone

    tz_name = "Pacific/Auckland"
    tz = zoneinfo.ZoneInfo(tz_name)
    conv_repo = ConversationRepository(clean_temp_db)
    conv_repo.create(conversation_id="c-tz", channel="webui", contact_identifier="u1")

    now_local = datetime.now(tz)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    in_today_local = now_local - timedelta(minutes=30)
    if in_today_local < today_start_local:
        in_today_local = now_local - timedelta(minutes=1)
    yesterday_evening_local = today_start_local - timedelta(hours=6)

    def _insert(content, local_dt):
        utc_naive = local_dt.astimezone(timezone.utc).replace(tzinfo=None)
        conn = clean_temp_db.get_connection()
        conn.execute(
            """INSERT INTO messages (message_id, conversation_id, role, content, timestamp)
               VALUES (?, ?, 'user', ?, ?)""",
            (str(uuid_module.uuid4()), "c-tz", content, utc_naive.isoformat()),
        )
        conn.commit()
        conn.close()

    _insert("tzprobe inside today", in_today_local)
    _insert("tzprobe yesterday evening", yesterday_evening_local)

    svc = SystemService(db_manager=clean_temp_db, settings_service=_TzSettings(tz_name))
    res = svc.get_conversation_text(conversation_id="c-tz", query="tzprobe")

    contents = [m["content"] for m in res["messages"]]
    assert contents == ["tzprobe inside today"]


def test_default_since_utc_falls_back(clean_temp_db):
    """Without a settings service the day boundary is UTC (previous behaviour)."""
    import uuid as uuid_module
    from datetime import datetime, timedelta, timezone

    conv_repo = ConversationRepository(clean_temp_db)
    conv_repo.create(conversation_id="c-utc", channel="webui", contact_identifier="u1")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    within_today_utc = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=1)
    conn = clean_temp_db.get_connection()
    conn.execute(
        """INSERT INTO messages (message_id, conversation_id, role, content, timestamp)
           VALUES (?, ?, 'user', ?, ?)""",
        (str(uuid_module.uuid4()), "c-utc", "utc probe", within_today_utc.isoformat()),
    )
    conn.commit()
    conn.close()

    svc = SystemService(db_manager=clean_temp_db)
    res = svc.get_conversation_text(conversation_id="c-utc", query="utc probe")
    assert res["total_messages"] == 1
