"""System operations service for LLM tools."""

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.core.llm_client import LLMClient, LLMConfig
from src.services.embedding import EmbeddingService
from src.utils.logger import get_logger
from src.utils.token_counter import count_tokens

logger = get_logger(__name__)


class SystemService:
    """Service for system-level operations accessible to the LLM."""

    # Maximum tokens of conversation text to return from get_conversation_text.
    # Keeps the payload sent to the LLM for nightly updates manageable.
    MAX_CONVERSATION_TOKENS = int(os.getenv("SYSTEM_AGENT_MAX_CONVERSATION_TOKENS", "6000"))

    def __init__(
        self, db_manager=None, embedding_service=None, search_service=None, settings_service=None
    ):
        """Initialize system service.

        Args:
            db_manager: Optional DatabaseManager for conversation/prompt access.
            embedding_service: Optional EmbeddingService for generating embeddings.
            search_service: Optional UnifiedSearchService for memory index search.
            settings_service: Optional SettingsService for reading LLM config from DB.
        """
        self.log_dir = os.getenv("LOG_DIR", "logs")
        self.log_file = Path(self.log_dir) / "assistant.log"
        from src.utils.tmp import get_tmp_dir

        self.tmp_dir = get_tmp_dir()
        self._db_manager = db_manager
        self._embedding_service = embedding_service
        self._search_service = search_service
        self._settings_service = settings_service

    def fetch_logs(self, lines: int = 500, level: Optional[str] = None) -> Dict:
        """
        Fetch recent application log lines.

        This allows the LLM to review recent logs to help diagnose issues,
        understand recent activity, or answer questions about system behavior.

        Args:
            lines: Number of log lines to fetch (default 500, max 2000)
            level: Optional log level filter (ERROR, WARNING, INFO, DEBUG)

        Returns:
            Dictionary with log entries and metadata
        """
        try:
            if not self.log_file.exists():
                return {
                    "success": False,
                    "error": f"Log file not found: {self.log_file}",
                    "logs": [],
                }

            # Clamp lines to max
            lines = min(lines, 2000)

            # Read log lines using tail for efficiency
            result = subprocess.run(
                ["tail", "-n", str(lines * 2), str(self.log_file)],
                capture_output=True,
                text=True,
                check=True,
            )

            log_lines = result.stdout.strip().split("\n")
            parsed_logs = []

            # Parse and filter logs
            for line in reversed(log_lines):  # Newest first
                if not line.strip():
                    continue

                try:
                    # Parse format: "2024-01-01 12:00:00,123 - LEVEL - module - message"
                    parts = line.split(" - ", 3)
                    if len(parts) >= 4:
                        timestamp, log_level, module, message = parts

                        # Filter by level if specified
                        if level and log_level != level:
                            continue

                        parsed_logs.append(
                            {
                                "timestamp": timestamp,
                                "level": log_level,
                                "module": module,
                                "message": message,
                            }
                        )

                        if len(parsed_logs) >= lines:
                            break
                except Exception as e:
                    # Skip malformed lines
                    logger.debug(f"Failed to parse log line: {e}")
                    continue

            return {
                "success": True,
                "log_file": str(self.log_file),
                "total_lines": len(parsed_logs),
                "filter": {"level": level} if level else None,
                "logs": parsed_logs,
            }

        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to read log file: {e}")
            return {"success": False, "error": f"Failed to read log file: {str(e)}", "logs": []}
        except Exception as e:
            logger.error(f"Error fetching logs: {e}")
            return {"success": False, "error": str(e), "logs": []}

    def clean_tmp_dir(self, max_age_hours: int = 24) -> Dict[str, Any]:
        """
        Remove files from the temporary directory that are older than max_age_hours.

        Args:
            max_age_hours: Delete files older than this many hours (default 24)

        Returns:
            Dictionary with cleanup results
        """
        try:
            if not self.tmp_dir.exists():
                return {
                    "success": True,
                    "message": f"Tmp directory does not exist: {self.tmp_dir}",
                    "deleted": 0,
                    "errors": 0,
                }

            max_age_hours = min(max(max_age_hours, 1), 720)
            cutoff = time.time() - (max_age_hours * 3600)
            deleted = 0
            errors = 0
            freed_bytes = 0

            for entry in self.tmp_dir.iterdir():
                try:
                    if entry.is_file() or entry.is_symlink():
                        if entry.stat().st_mtime < cutoff:
                            size = entry.stat().st_size
                            entry.unlink()
                            deleted += 1
                            freed_bytes += size
                    elif entry.is_dir():
                        # Recursively remove old directories
                        dir_mtime = entry.stat().st_mtime
                        if dir_mtime < cutoff:
                            import shutil

                            size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                            shutil.rmtree(entry)
                            deleted += 1
                            freed_bytes += size
                except Exception as e:
                    logger.warning(f"Failed to remove {entry}: {e}")
                    errors += 1

            logger.info(
                f"Tmp cleanup: deleted {deleted} items, freed {freed_bytes} bytes, "
                f"{errors} errors"
            )

            return {
                "success": True,
                "tmp_dir": str(self.tmp_dir),
                "max_age_hours": max_age_hours,
                "deleted": deleted,
                "freed_bytes": freed_bytes,
                "errors": errors,
            }

        except Exception as e:
            logger.error(f"Error cleaning tmp directory: {e}", exc_info=True)
            return {"success": False, "error": str(e), "deleted": 0, "errors": 1}

    # ---- Compaction (bounds messages + llm_consumption growth) ----

    def _get_retention_days(self) -> int:
        """Read the message-retention setting, falling back to 90."""
        try:
            if self._settings_service:
                val = self._settings_service.get_config_with_fallback(
                    "application.message_retention_days", 90
                )
                if val is not None:
                    return max(1, int(val))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not read message_retention_days: {e}; using 90")
        return 90

    def compact_messages(self, retention_days: Optional[int] = None) -> Dict[str, Any]:
        """Collapse old rows in ``messages`` and ``llm_consumption`` to bound growth.

        Runs as a nightly system cron job. Rows older than ``retention_days``
        (read from the ``application.message_retention_days`` setting, default 90)
        are collapsed:

        * ``messages``: per conversation_id, all old rows (including any prior
          compacted row for that conversation) are merged into ONE internal row
          carrying the summed ``token_count`` and the earliest timestamp (so
          monthly grouping stays correct). Billing-neutral — billing reads
          ``llm_consumption``.
        * ``llm_consumption``: per (year, month), old rows are merged into ONE
          summary row (summed prompt/completion/total/cached/reasoning) dated at
          the first second of that month, so ``/managed/usage`` totals are
          preserved. Monthly summaries are retained indefinitely (one row/month).

        Both steps are idempotent: rows tagged ``metadata.compacted`` are skipped
        on subsequent runs. Each conversation/month is compacted in its own
        transaction. Never raises — returns a result dict.
        """
        if not self._db_manager:
            return {"success": False, "error": "database not available"}

        try:
            n = retention_days if retention_days is not None else self._get_retention_days()
            n = max(1, min(int(n), 3650))
            cutoff = (datetime.utcnow() - timedelta(days=n)).isoformat(sep=" ", timespec="seconds")

            conn = self._db_manager.get_connection()
            try:
                msg_compacted, msg_removed, msg_errors = self._compact_messages(conn, cutoff)
                cons_months, cons_removed, cons_errors = self._compact_consumption(conn, cutoff)
            finally:
                conn.close()

            errors = msg_errors + cons_errors
            logger.info(
                "Compaction complete: messages(%d convs, %d rows removed), "
                "llm_consumption(%d months, %d rows removed), %d errors",
                msg_compacted,
                msg_removed,
                cons_months,
                cons_removed,
                errors,
            )
            return {
                "success": True,
                "retention_days": n,
                "messages_compacted": msg_compacted,
                "messages_rows_removed": msg_removed,
                "consumption_months_compacted": cons_months,
                "consumption_rows_removed": cons_removed,
                "errors": errors,
            }
        except Exception as e:
            logger.error(f"Compaction failed: {e}", exc_info=True)
            return {"success": False, "error": str(e), "errors": 1}

    def _compact_messages(self, conn, cutoff: str) -> tuple:
        """Collapse old ``messages`` rows into one internal row per conversation.

        Returns (conversations_compacted, rows_removed, errors). Each conversation
        is committed independently; a failure rolls back only that conversation.
        """
        compacted = removed = errors = 0
        conv_rows = conn.execute(
            """
            SELECT DISTINCT conversation_id FROM messages
             WHERE timestamp < ?
               AND json_extract(metadata, '$.compacted') IS NULL
            """,
            (cutoff,),
        ).fetchall()
        for (conversation_id,) in conv_rows:
            try:
                # Select ALL rows older than cutoff for this conversation,
                # INCLUDING any prior compacted row, so they merge into a
                # single compacted row (≤ one per conversation over time).
                old = conn.execute(
                    """
                    SELECT message_id, role, content, token_count, timestamp,
                           metadata
                      FROM messages
                     WHERE conversation_id = ? AND timestamp < ?
                    """,
                    (conversation_id, cutoff),
                ).fetchall()
                if not old:
                    continue
                old_ids = [r[0] for r in old]
                total_tokens = sum((r[3] or 0) for r in old)
                earliest_ts = min(r[4] for r in old)
                latest_ts = max(r[4] for r in old)
                n_msgs = len(old)

                conn.execute(
                    """
                    INSERT INTO messages
                        (message_id, conversation_id, role, content, timestamp,
                         metadata, token_count, is_summary, is_internal)
                    VALUES (?, ?, 'system', ?, ?, ?, ?, 0, 1)
                    """,
                    (
                        str(uuid4()),
                        conversation_id,
                        f"[compacted: {n_msgs} messages, {total_tokens} tokens]",
                        earliest_ts,
                        json.dumps(
                            {
                                "compacted": True,
                                "original_count": n_msgs,
                                "token_sum": total_tokens,
                                "earliest_ts": earliest_ts,
                                "latest_ts": latest_ts,
                            }
                        ),
                        total_tokens,
                    ),
                )
                # Delete only the original old rows by id (not the just-inserted
                # compacted row, whose earliest_ts is old).
                placeholders = ",".join("?" for _ in old_ids)
                conn.execute(
                    f"DELETE FROM messages WHERE message_id IN ({placeholders})",
                    tuple(old_ids),
                )
                conn.commit()
                compacted += 1
                removed += n_msgs
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                errors += 1
                logger.warning(f"messages compaction failed for {conversation_id}: {e}")
        return compacted, removed, errors

    def _compact_consumption(self, conn, cutoff: str) -> tuple:
        """Collapse old ``llm_consumption`` rows into one summary per (year, month).

        Aggregates are computed in the initial grouped query (no per-month
        re-scan). Returns (months_compacted, rows_removed, errors). Each month is
        committed independently; a failure rolls back only that month.
        """
        compacted = removed = errors = 0
        # One grouped read: aggregates + row count per (year, month) in one pass.
        month_rows = conn.execute(
            """
            SELECT CAST(strftime('%Y', timestamp) AS INTEGER) AS y,
                   CAST(strftime('%m', timestamp) AS INTEGER) AS m,
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(total_tokens), 0),
                   COALESCE(SUM(cached_tokens), 0),
                   COALESCE(SUM(reasoning_tokens), 0),
                   COUNT(*)
              FROM llm_consumption
             WHERE timestamp < ?
               AND json_extract(metadata, '$.compacted') IS NULL
             GROUP BY y, m
            """,
            (cutoff,),
        ).fetchall()
        for y, m, p, c, t, cached, reasoning, call_count in month_rows:
            try:
                month_start = f"{y:04d}-{m:02d}-01 00:00:00"
                conn.execute(
                    """
                    INSERT INTO llm_consumption
                        (timestamp, provider, model, prompt_tokens,
                         completion_tokens, total_tokens, cached_tokens,
                         reasoning_tokens, conversation_id, metadata)
                    VALUES (?, 'compacted', 'summary', ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        month_start,
                        p,
                        c,
                        t,
                        cached,
                        reasoning,
                        json.dumps({"compacted": True, "call_count": int(call_count)}),
                    ),
                )
                conn.execute(
                    """
                    DELETE FROM llm_consumption
                     WHERE timestamp < ?
                       AND CAST(strftime('%Y', timestamp) AS INTEGER) = ?
                       AND CAST(strftime('%m', timestamp) AS INTEGER) = ?
                       AND json_extract(metadata, '$.compacted') IS NULL
                    """,
                    (cutoff, y, m),
                )
                conn.commit()
                compacted += 1
                removed += int(call_count)
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                errors += 1
                logger.warning(f"llm_consumption compaction failed for {y}-{m}: {e}")
        return compacted, removed, errors

    # ---- Artifact store ----

    def store_artifact(
        self,
        source_path: str,
        title: Optional[str] = None,
        make_public: bool = False,
    ) -> Dict[str, Any]:
        """Persist a generated file into the durable artifact store.

        Copies the file at ``source_path`` (e.g. a create_html/create_pdf output)
        out of ephemeral temp storage into the artifacts directory, records it,
        and returns its id plus a shareable link. The artifact then appears in
        the Artifacts tab where the user can view, share, or delete it.

        Args:
            source_path: Path to the file to persist (from a document/python tool)
            title: Optional human-readable title shown in the Artifacts tab
            make_public: If True, the artifact gets a permanent public link;
                otherwise it stays private (a 5-minute link can be created later).

        Returns:
            Dict with artifact_id, title, filename, is_public, links, and a message.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database is not available for artifact storage."}

        from src.core.repositories.artifact import ArtifactRepository
        from src.services import artifacts as artifact_store

        try:
            repo = ArtifactRepository(self._db_manager)
            record = artifact_store.store_artifact(
                source_path=source_path,
                repo=repo,
                title=title,
                make_public=make_public,
            )
        except ValueError as e:
            return {"success": False, "error": str(e)}
        except Exception as e:
            logger.error(f"Error storing artifact: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

        artifact_id = record["artifact_id"]
        is_public = bool(record["is_public"])

        result: Dict[str, Any] = {
            "success": True,
            "artifact_id": artifact_id,
            "title": record.get("title"),
            "filename": record["filename"],
            "size": record.get("size"),
            "is_public": is_public,
            "management_url": artifact_store.management_url(),
        }

        if is_public:
            result["permanent_link"] = artifact_store.permanent_link(artifact_id)
            result["message"] = (
                f"Artifact '{record['filename']}' stored and made public. "
                f"Shareable permanent link: {result['permanent_link']}"
            )
        else:
            result["permanent_link"] = None
            result["message"] = (
                f"Artifact '{record['filename']}' stored privately. "
                "Open the Artifacts tab to make it public (permanent link) or to "
                "create a temporary link valid for 5 minutes."
            )

        return result

    def get_artifact(self, artifact_id: str, max_chars: int = 50000) -> Dict[str, Any]:
        """Read a stored artifact's metadata and (for text files) its content.

        Args:
            artifact_id: ID from store_artifact / search_artifacts.
            max_chars: Maximum characters of text content to return.

        Returns:
            Dict with metadata, ``filepath``, and ``content`` for text files
            (``content`` is None for binary files).
        """
        if not self._db_manager:
            return {"success": False, "error": "Database is not available."}

        from src.core.repositories.artifact import ArtifactRepository
        from src.services import artifacts as artifact_store

        try:
            art = ArtifactRepository(self._db_manager).get_by_id(artifact_id)
        except Exception as e:
            logger.error(f"Error fetching artifact {artifact_id}: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
        if not art:
            return {"success": False, "error": f"Artifact not found: {artifact_id}"}

        path = artifact_store.resolve_artifact_path(art)
        if not path.is_file():
            return {"success": False, "error": "Artifact file is missing from storage."}

        is_public = bool(art["is_public"])
        result: Dict[str, Any] = {
            "success": True,
            "artifact_id": art["artifact_id"],
            "title": art.get("title"),
            "filename": art["filename"],
            "mime_type": art.get("mime_type"),
            "size": art.get("size"),
            "is_public": is_public,
            "has_secret": bool(art.get("secret_hash")),
            "created_at": art.get("created_at"),
            "filepath": str(path),
            "link": artifact_store.permanent_link(art["artifact_id"]) if is_public else None,
            "management_url": artifact_store.management_url(),
            "content": None,
            "truncated": False,
        }

        raw = path.read_bytes()[: max_chars * 4 + 4]  # bound memory; UTF-8 is <=4 bytes/char
        if b"\x00" in raw[:8192]:
            result["message"] = "Binary file: content not returned. Use 'filepath' with a tool."
            return result

        text = raw.decode("utf-8", errors="replace")
        full_size = path.stat().st_size
        if len(text) > max_chars or full_size > len(raw):
            text = text[:max_chars]
            result["truncated"] = True
        result["content"] = text
        return result

    def search_artifacts(self, query: str, limit: int = 20) -> Dict[str, Any]:
        """Search stored artifacts by filename or title using a regex pattern.

        Args:
            query: Regex or plain-text pattern (case-insensitive) matched against
                   both ``filename`` and ``title``.
            limit: Maximum number of results to return (default 20).

        Returns:
            Dict with ``results`` list and ``total`` count.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database is not available."}

        import re

        from src.core.repositories.artifact import ArtifactRepository
        from src.services import artifacts as artifact_store

        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as e:
            return {"success": False, "error": f"Invalid regex pattern: {e}"}

        try:
            repo = ArtifactRepository(self._db_manager)
            all_artifacts = repo.list_all()
        except Exception as e:
            logger.error(f"Error fetching artifacts for search: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

        matches = []
        for art in all_artifacts:
            haystack = (art.get("title") or "") + " " + (art["filename"] or "")
            if pattern.search(haystack):
                is_public = bool(art["is_public"])
                matches.append(
                    {
                        "artifact_id": art["artifact_id"],
                        "title": art.get("title"),
                        "filename": art["filename"],
                        "mime_type": art.get("mime_type"),
                        "size": art.get("size"),
                        "is_public": is_public,
                        "has_secret": bool(art.get("secret_hash")),
                        "created_at": art.get("created_at"),
                        "link": (
                            artifact_store.permanent_link(art["artifact_id"]) if is_public else None
                        ),
                        "management_url": artifact_store.management_url(),
                    }
                )
            if len(matches) >= limit:
                break

        return {"success": True, "total": len(matches), "results": matches}

    # ---- Conversation text retrieval ----

    # ---- Time / LIKE helpers shared by recall and conversation-text tools ----

    def _user_timezone(self) -> ZoneInfo:
        """The user's configured timezone (user.timezone), falling back to UTC."""
        tz_name = "UTC"
        if self._settings_service is not None:
            try:
                tz_name = (
                    self._settings_service.get_config_with_fallback("user.timezone", "UTC") or "UTC"
                )
            except Exception:
                tz_name = "UTC"
        try:
            return ZoneInfo(str(tz_name))
        except Exception:
            return ZoneInfo("UTC")

    @staticmethod
    def _to_utc_iso(dt: datetime) -> str:
        """Naive-UTC ISO string, the format messages.timestamp is stored in."""
        return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat()

    def _parse_date_bound(self, value: str, end_of_day: bool = False) -> str:
        """Parse an ISO date or datetime into a naive-UTC bound.

        Date-only values (YYYY-MM-DD) mean local midnight (or local end-of-day for
        ``date_to``). Naive datetimes are interpreted in the user's timezone.
        """
        text = (value or "").strip()
        tz = self._user_timezone()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = datetime.strptime(text, "%Y-%m-%d")
            if end_of_day:
                local = day.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=tz)
            else:
                local = day.replace(tzinfo=tz)
            return self._to_utc_iso(local)
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return self._to_utc_iso(parsed)

    def _resolve_when(self, when: str) -> Tuple[Optional[str], Optional[str], str]:
        """Resolve a natural-language time phrase to UTC ISO bounds in the user's timezone.

        Returns (since, until, description); since/until are None when the phrase is
        not recognized so the caller can surface that instead of silently widening.
        """
        tz = self._user_timezone()
        now = datetime.now(tz)
        text = (when or "").strip().lower()
        day = timedelta(days=1)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        def bounds(start: datetime, end: datetime, label: str):
            return self._to_utc_iso(start), self._to_utc_iso(end), label

        if text == "today":
            return bounds(today_start, now, "today")
        if text == "yesterday":
            return bounds(today_start - day, today_start, "yesterday")
        match = re.fullmatch(r"(?:last|past)\s+(\d+)\s+days?", text)
        if match:
            n = min(int(match.group(1)), 365)
            return bounds(now - day * n, now, f"last {n} days")
        if text in ("this week", "last week"):
            monday = today_start - timedelta(days=today_start.weekday())
            if text == "this week":
                return bounds(monday, now, "this week")
            return bounds(monday - 7 * day, monday, "last week")
        if text == "this month":
            return bounds(today_start.replace(day=1), now, "this month")
        if text == "last month":
            first = today_start.replace(day=1)
            return bounds((first - day).replace(day=1), first, "last month")
        return None, None, f"unrecognized time phrase '{when}' (ignored)"

    @staticmethod
    def _like_pattern(term: str) -> str:
        """Case-insensitive substring pattern with wildcards escaped (use with ESCAPE '\\')."""
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def get_conversation_text(
        self,
        since: Optional[str] = None,
        until: Optional[str] = None,
        channel: Optional[str] = None,
        limit: int = 200,
        hours: Optional[int] = None,
        conversation_id: Optional[str] = None,
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return conversation message text within a time window.

        Args:
            since: ISO-8601 start timestamp (inclusive). Defaults to start of today
                in the user's timezone.
            until: ISO-8601 end timestamp (inclusive). Defaults to now.
            channel: Optional channel filter (e.g. 'webui', 'whatsapp').
            limit: Max number of messages to return (default 200, max 1000).
            hours: If set, use a rolling window of the last ``hours`` hours ending
                now, overriding ``since`` (and ``until`` when ``until`` is unset).
                This is what the nightly jobs use for a true "last 24 hours".
            conversation_id: Optional conversation ID to restrict the result to a
                single conversation.
            query: Optional keyword filter — only messages containing ALL
                whitespace-separated terms are returned (case-insensitive).

        Returns:
            Dict with messages list, metadata, and success flag.

        Notes:
            Internal/transparency rows (``is_internal = 1``) are always excluded.
            When no explicit ``channel`` is given, the ``system`` channel is also
            excluded so the nightly jobs' own scheduled runs are not mistaken for
            user activity (which would defeat the "skip when idle" guard).
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available", "messages": []}

        try:
            if hours is not None:
                since = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
            elif not since:
                # Start of today in the user's timezone, expressed in the UTC
                # format messages.timestamp uses.
                local_now = datetime.now(self._user_timezone())
                since = self._to_utc_iso(
                    local_now.replace(hour=0, minute=0, second=0, microsecond=0)
                )
            if not until:
                until = datetime.utcnow().isoformat()

            limit = min(limit, 1000)

            # Single SQL query: join messages with conversations, filter by
            # timestamp range and role directly in the database.
            conn = self._db_manager.get_connection()
            cursor = conn.cursor()

            conditions = [
                "m.timestamp >= ?",
                "m.timestamp <= ?",
                "m.role IN ('user', 'assistant')",
                "m.is_internal = 0",
            ]
            params: List[Any] = [since, until]
            if channel:
                conditions.append("c.channel = ?")
                params.append(channel)
            else:
                conditions.append("c.channel != 'system'")
            if conversation_id:
                conditions.append("m.conversation_id = ?")
                params.append(conversation_id)
            for term in [t for t in (query or "").split() if t]:
                conditions.append("LOWER(m.content) LIKE LOWER(?) ESCAPE '\\'")
                params.append(self._like_pattern(term))

            cursor.execute(
                f"""
                    SELECT m.conversation_id,
                           c.channel,
                           m.role,
                           m.content,
                           m.timestamp
                    FROM messages m
                    JOIN conversations c ON c.conversation_id = m.conversation_id
                    WHERE {' AND '.join(conditions)}
                    ORDER BY m.timestamp ASC
                    LIMIT ?
                    """,
                params + [limit],
            )

            rows = cursor.fetchall()
            columns = [desc[0] for desc in cursor.description]
            conn.close()

            all_messages: List[Dict[str, Any]] = [dict(zip(columns, row)) for row in rows]

            # --- Token-budget trimming ---
            # Serialize to the text the LLM will actually see, then trim
            # from the *oldest* end so the most recent info is preserved.
            total_before = len(all_messages)
            trimmed = False

            if all_messages:
                combined = self._serialize_messages(all_messages)
                token_count = count_tokens(combined)

                if token_count > self.MAX_CONVERSATION_TOKENS:
                    logger.info(
                        f"Conversation text ({token_count} tokens) exceeds budget "
                        f"({self.MAX_CONVERSATION_TOKENS}), trimming oldest messages"
                    )
                    # Drop from the front (oldest) until within budget
                    while all_messages and token_count > self.MAX_CONVERSATION_TOKENS:
                        all_messages.pop(0)
                        combined = self._serialize_messages(all_messages)
                        token_count = count_tokens(combined)
                    trimmed = True
                    logger.info(f"Trimmed to {len(all_messages)} messages ({token_count} tokens)")

            return {
                "success": True,
                "since": since,
                "until": until,
                "total_messages": len(all_messages),
                "trimmed": trimmed,
                "trimmed_from": total_before if trimmed else None,
                "token_count": (
                    count_tokens(self._serialize_messages(all_messages)) if all_messages else 0
                ),
                "token_budget": self.MAX_CONVERSATION_TOKENS,
                "messages": all_messages,
            }
        except Exception as e:
            logger.error(f"Error getting conversation text: {e}", exc_info=True)
            return {"success": False, "error": str(e), "messages": []}

    @staticmethod
    def _serialize_messages(messages: List[Dict[str, Any]]) -> str:
        """Serialize messages to the text format the LLM will process."""
        return "\n".join(f"[{m['timestamp']}] {m['role']}: {m['content']}" for m in messages)

    # ---- Prompt read helpers ----

    def get_prompt(self, key: str) -> Dict[str, Any]:
        """Read a prompt value by key.

        Args:
            key: One of 'system_prompt_default', 'system_prompt_custom', 'memory', 'soul'.

        Returns:
            Dict with the prompt value and metadata.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}
        try:
            from src.core.repositories.prompts import PromptsRepository

            repo = PromptsRepository(self._db_manager)
            record = repo.get(key)
            if not record:
                return {"success": False, "error": f"Prompt '{key}' not found"}
            return {
                "success": True,
                "key": key,
                "value": record.get("value", ""),
                "updated_at": record.get("updated_at"),
            }
        except Exception as e:
            logger.error(f"Error reading prompt {key}: {e}")
            return {"success": False, "error": str(e)}

    # ---- Prompt update helpers ----

    def update_memory_prompt(self, updated_memory: str) -> Dict[str, Any]:
        """Update the memory prompt.

        The caller (system agent) is responsible for merging / appending to the
        existing content – this method simply persists the new value.

        Args:
            updated_memory: The full new memory prompt text.

        Returns:
            Dict with success flag.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}
        try:
            from src.core.repositories.prompts import PromptsRepository

            repo = PromptsRepository(self._db_manager)
            repo.set("memory", updated_memory)
            logger.info("Memory prompt updated by system agent")
            return {"success": True, "message": "Memory prompt updated"}
        except Exception as e:
            logger.error(f"Error updating memory prompt: {e}")
            return {"success": False, "error": str(e)}

    def index_memory_facts(self, date: str, facts: str) -> Dict[str, Any]:
        """Index general/contextual memory facts into the search_index table.

        These are background facts that don't need to live in the system prompt
        on every request — e.g. interests, project context, relationship details.
        They are stored with a date-based source_id and can be recalled later
        via unified search with source 'memory'.

        Args:
            date: ISO date string (YYYY-MM-DD) identifying when the facts were recorded.
            facts: Text containing the general facts to index.

        Returns:
            Dict with success flag and indexing details.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}
        try:
            source_id = f"memory_facts_{date}"
            title = f"Memory Facts – {date}"
            full_content = f"{title}\n\n{facts}"
            content_hash = hashlib.sha256(full_content.encode()).hexdigest()
            metadata_json = json.dumps({"date": date, "type": "memory_facts"})

            conn = self._db_manager.get_connection()
            try:
                # Generate embedding if embedding service is available
                embedding_blob = None
                if self._embedding_service and self._embedding_service.is_available():
                    try:
                        embedding = self._embedding_service.embed_single(full_content)
                        if embedding is not None:
                            embedding_blob = EmbeddingService.serialize_embedding(embedding)
                    except Exception as emb_err:
                        logger.debug(f"Embedding generation failed: {emb_err}")

                conn.execute(
                    """INSERT INTO search_index
                       (source, source_id, title, content, content_hash,
                        embedding, metadata, indexed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                       ON CONFLICT(source, source_id) DO UPDATE SET
                           title = excluded.title,
                           content = excluded.content,
                           content_hash = excluded.content_hash,
                           embedding = excluded.embedding,
                           metadata = excluded.metadata,
                           indexed_at = CURRENT_TIMESTAMP""",
                    (
                        "memory",
                        source_id,
                        title,
                        full_content[:8000],
                        content_hash,
                        embedding_blob,
                        metadata_json,
                    ),
                )
                conn.commit()
                logger.info(
                    f"Memory facts indexed for {date} (embedding={'yes' if embedding_blob else 'no'})"
                )
                return {
                    "success": True,
                    "source_id": source_id,
                    "date": date,
                    "embedded": embedding_blob is not None,
                    "message": f"General memory facts for {date} stored in search index.",
                }
            finally:
                conn.close()
        except Exception as e:
            logger.error(f"Error indexing memory facts: {e}")
            return {"success": False, "error": str(e)}

    def _get_llm_client(self) -> LLMClient:
        """Build an LLM client from settings (reads worker_model from DB)."""
        if self._settings_service is None:
            raise ValueError("Settings service not provided to SystemService")
        config = LLMConfig.from_settings(self._settings_service)
        return LLMClient(config)

    def recall_conversation_memory(
        self,
        query: List[str],
        question: str,
        max_conversations: int = 5,
        context_window: int = 10,
        when: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        conversation_id: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Search past conversation messages for keywords and synthesize relevant context.

        This tool complements unified_search (which searches indexed memory facts) by
        searching the raw message history. It finds conversations containing the query
        keywords, retrieves surrounding context, and uses a worker LLM to produce a
        focused summary that answers the question. Raw matching messages are also
        returned so the caller can read the evidence directly.

        Args:
            query: List of search keywords provided by the main LLM.
            question: Specific question to answer from the retrieved context.
            max_conversations: Maximum number of conversations to retrieve context from.
            context_window: Number of messages to include per matched conversation.
            when: Natural-language time filter resolved in the user's timezone
                (e.g. 'yesterday', 'last week', 'last 3 days').
            date_from: ISO date/datetime lower bound (user's timezone when naive).
            date_to: ISO date/datetime upper bound (date-only means end of that day).
            conversation_id: Restrict the search to one conversation.
            channel: Restrict the search to one channel.

        Returns:
            Dict with summary, raw matches, sources list, and match counts.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}

        try:
            keywords = [kw.strip() for kw in query if kw.strip()]
            if not keywords:
                return {"success": False, "error": "No usable keywords in query"}

            # Resolve the optional time window first so parse errors fail loudly
            # instead of silently widening the search.
            since_bound: Optional[str] = None
            until_bound: Optional[str] = None
            time_notes: List[str] = []
            if when:
                since_bound, until_bound, note = self._resolve_when(when)
                time_notes.append(f"when='{when}': {note}")
                if since_bound is None and until_bound is None:
                    return {
                        "success": False,
                        "error": note,
                        "query": ", ".join(query),
                    }
            if date_from:
                try:
                    since_bound = self._parse_date_bound(date_from)
                except ValueError as parse_err:
                    return {
                        "success": False,
                        "error": f"Could not parse date_from '{date_from}': {parse_err}",
                        "query": ", ".join(query),
                    }
            if date_to:
                try:
                    until_bound = self._parse_date_bound(date_to, end_of_day=True)
                except ValueError as parse_err:
                    return {
                        "success": False,
                        "error": f"Could not parse date_to '{date_to}': {parse_err}",
                        "query": ", ".join(query),
                    }

            conn = self._db_manager.get_connection()
            try:
                base_conditions = [
                    "m.role IN ('user', 'assistant')",
                    "m.is_internal = 0",
                ]
                base_params: List[Any] = []
                if since_bound:
                    base_conditions.append("m.timestamp >= ?")
                    base_params.append(since_bound)
                if until_bound:
                    base_conditions.append("m.timestamp <= ?")
                    base_params.append(until_bound)
                if conversation_id:
                    base_conditions.append("m.conversation_id = ?")
                    base_params.append(conversation_id)
                if channel:
                    base_conditions.append("c.channel = ?")
                    base_params.append(channel)

                def keyword_clause(kws: List[str]) -> str:
                    return (
                        "("
                        + " OR ".join("LOWER(m.content) LIKE LOWER(?) ESCAPE '\\'" for _ in kws)
                        + ")"
                    )

                # Per-keyword hit counts so the caller can see which terms matched.
                keyword_hits: Dict[str, int] = {}
                for kw in keywords:
                    count_cursor = conn.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM messages m
                        JOIN conversations c ON c.conversation_id = m.conversation_id
                        WHERE {' AND '.join(base_conditions + [keyword_clause([kw])])}
                        """,
                        base_params + [self._like_pattern(kw)],
                    )
                    keyword_hits[kw] = count_cursor.fetchone()[0]

                cursor = conn.execute(
                    f"""
                    SELECT DISTINCT m.conversation_id,
                           c.created_at,
                           c.channel,
                           c.metadata,
                           MIN(m.timestamp) AS first_match_ts
                    FROM messages m
                    JOIN conversations c ON c.conversation_id = m.conversation_id
                    WHERE {' AND '.join(base_conditions + [keyword_clause(keywords)])}
                    GROUP BY m.conversation_id
                    ORDER BY first_match_ts DESC
                    LIMIT ?
                    """,
                    base_params
                    + [self._like_pattern(kw) for kw in keywords]
                    + [max_conversations * 5],
                )
                rows = cursor.fetchall()
                columns = [d[0] for d in cursor.description]
                matched_conversations = [dict(zip(columns, row)) for row in rows]
            finally:
                conn.close()

            if not matched_conversations:
                return {
                    "success": True,
                    "summary": "No past conversations found containing those keywords.",
                    "matches": [],
                    "sources": [],
                    "matched_conversations": 0,
                    "keyword_hits": keyword_hits,
                    "time_filter": "; ".join(time_notes) or None,
                    "query": ", ".join(query),
                }

            # Retrieve context messages for each matched conversation.
            conversation_contexts: List[str] = []
            all_matches: List[Dict[str, Any]] = []
            sources: List[Dict[str, Any]] = []

            for conv in matched_conversations[:max_conversations]:
                conv_id = conv["conversation_id"]
                conv_date = (conv.get("created_at") or "")[:10]
                conv_channel = conv.get("channel", "unknown")

                conn = self._db_manager.get_connection()
                try:
                    cursor = conn.execute(
                        """
                        SELECT role, content, timestamp
                        FROM messages
                        WHERE conversation_id = ?
                          AND role IN ('user', 'assistant')
                          AND is_internal = 0
                          AND timestamp >= ?
                        ORDER BY timestamp ASC
                        LIMIT ?
                        """,
                        (conv_id, conv["first_match_ts"], context_window),
                    )
                    msg_rows = cursor.fetchall()
                finally:
                    conn.close()

                if not msg_rows:
                    continue

                lowered = [kw.lower() for kw in keywords]
                raw_matches = [
                    {
                        "timestamp": ts,
                        "role": role,
                        "content": (content or "")[:400],
                        "keyword_match": any(kw in (content or "").lower() for kw in lowered),
                    }
                    for role, content, ts in msg_rows
                ]

                lines = [f"[Conversation {conv_date} | channel: {conv_channel}]"]
                for role, content, ts in msg_rows:
                    short_ts = (ts or "")[:16]
                    lines.append(f"{short_ts} {role.upper()}: {content}")
                conversation_contexts.append("\n".join(lines))

                title = None
                try:
                    metadata = json.loads(conv.get("metadata") or "null")
                    if isinstance(metadata, dict):
                        title = metadata.get("title")
                except (TypeError, ValueError):
                    title = None

                all_matches.append(
                    {
                        "conversation_id": conv_id,
                        "date": conv_date,
                        "channel": conv_channel,
                        "title": title,
                        "matching_messages": raw_matches,
                    }
                )
                sources.append(
                    {
                        "conversation_id": conv_id,
                        "date": conv_date,
                        "channel": conv_channel,
                        "messages_retrieved": len(msg_rows),
                    }
                )

            # Also search the memory index (indexed facts from system_index_memory_facts).
            # Search each keyword individually to avoid phrase-matching failure.
            index_snippets: List[str] = []
            index_sources: List[Dict[str, Any]] = []
            seen_source_ids: set = set()
            if self._search_service:
                try:
                    for keyword in query:
                        index_result = self._search_service.search(
                            query=keyword,
                            sources=["memory"],
                            search_type="hybrid",
                            limit=5,
                        )
                        for hit in index_result.get("results", []):
                            source_id = hit.get("source_id", "")
                            if source_id in seen_source_ids:
                                continue
                            seen_source_ids.add(source_id)
                            snippet = hit.get("snippet") or hit.get("title") or ""
                            if snippet:
                                date = (hit.get("metadata") or {}).get("date", "")
                                label = f"[Indexed memory{' – ' + date if date else ''}]"
                                index_snippets.append(f"{label}\n{snippet}")
                                index_sources.append(
                                    {
                                        "source": "memory_index",
                                        "source_id": source_id,
                                        "date": date,
                                        "score": hit.get("score"),
                                    }
                                )
                except Exception as search_err:
                    logger.warning(f"Memory index search failed: {search_err}")

            has_conversation_context = bool(conversation_contexts)
            has_index_context = bool(index_snippets)

            if not has_conversation_context and not has_index_context:
                return {
                    "success": True,
                    "summary": "No relevant information found in past conversations or memory index.",
                    "matches": [],
                    "sources": sources + index_sources,
                    "matched_conversations": len(matched_conversations),
                    "keyword_hits": keyword_hits,
                    "time_filter": "; ".join(time_notes) or None,
                    "query": ", ".join(query),
                }

            # Build unified context for the worker LLM.
            context_sections: List[str] = []
            if index_snippets:
                context_sections.append("## Indexed Memory Facts\n\n" + "\n\n".join(index_snippets))
            if conversation_contexts:
                context_sections.append(
                    "## Past Conversation Excerpts\n\n" + "\n\n---\n\n".join(conversation_contexts)
                )
            full_context = "\n\n".join(context_sections)

            # Worker LLM: synthesize a focused answer from the combined context.
            try:
                llm = self._get_llm_client()
                focus = question

                system_msg = (
                    "You are a memory assistant. You have been given indexed memory facts and "
                    "excerpts from past conversations. Your task is to extract and summarise "
                    "information that directly addresses the user's question. Be concise and "
                    "factual. Cite the source (memory fact date or conversation date) for each "
                    "piece of information."
                )
                prompt = (
                    f"{full_context}\n\n"
                    f"Question: {focus}\n\n"
                    "Provide a concise answer based only on the context above, citing sources."
                )

                messages = []
                if system_msg:
                    messages.append({"role": "system", "content": system_msg})
                messages.append({"role": "user", "content": prompt})

                response = llm.complete(
                    messages=messages,
                    temperature=0.1,
                    max_tokens=1024,
                    model_override=llm.config.get_worker_model(),
                )
                summary = response.choices[0].message.content
            except Exception as llm_err:
                logger.error(
                    f"recall_conversation_memory LLM call failed: {llm_err}", exc_info=True
                )
                summary = "Worker LLM unavailable. Raw context:\n\n" + full_context

            all_sources = sources + index_sources
            return {
                "success": True,
                "summary": summary,
                "matches": all_matches,
                "sources": all_sources,
                "matched_conversations": len(matched_conversations),
                "retrieved_conversations": len(sources),
                "memory_index_hits": len(index_sources),
                "keyword_hits": keyword_hits,
                "time_filter": "; ".join(time_notes) or None,
                "query": ", ".join(query),
            }

        except Exception as e:
            logger.error(f"recall_conversation_memory failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    def update_soul_prompt(self, updated_soul: str) -> Dict[str, Any]:
        """Update the soul prompt.

        The caller (system agent) is responsible for merging / appending to the
        existing content – this method simply persists the new value.

        Args:
            updated_soul: The full new soul prompt text.

        Returns:
            Dict with success flag.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}
        try:
            from src.core.repositories.prompts import PromptsRepository

            repo = PromptsRepository(self._db_manager)
            repo.set("soul", updated_soul)
            logger.info("Soul prompt updated by system agent")
            return {"success": True, "message": "Soul prompt updated"}
        except Exception as e:
            logger.error(f"Error updating soul prompt: {e}")
            return {"success": False, "error": str(e)}

    # ---- Operational lessons consolidation ----

    _CONSOLIDATION_FINGERPRINT_KEY = "system.operational_lessons_fingerprint"
    _MAX_RELOCATE_MOVES = 25

    def _consolidation_snapshot(self) -> Dict[str, Any]:
        """Read memory, soul and all agents (live tool assignments included)."""
        from src.agents.registry import AgentRegistry
        from src.core.repositories.prompts import PromptsRepository

        prompts = PromptsRepository(self._db_manager)
        agents = AgentRegistry(self._db_manager).get_all_agents()
        return {
            "memory": prompts.get_value("memory") or "",
            "soul": prompts.get_value("soul") or "",
            "agents": agents,
        }

    @staticmethod
    def _fingerprint(memory: str, soul: str, agents: List[Any]) -> str:
        """Hash everything the consolidation job looks at."""
        payload = {
            "memory": memory,
            "soul": soul,
            "agents": [
                {
                    "name": a.name,
                    "enabled": bool(a.enabled),
                    "backstory": a.backstory,
                    "tools": sorted(a.tools or []),
                }
                for a in sorted(agents, key=lambda a: a.name)
            ],
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _save_fingerprint(self, fingerprint: str) -> None:
        from src.core.repositories.settings import SettingsRepository

        SettingsRepository(self._db_manager).set(
            self._CONSOLIDATION_FINGERPRINT_KEY,
            fingerprint,
            description="Internal: hash of memory/soul/agents at the last operational-lessons run.",
        )

    def get_consolidation_context(self, force: bool = False) -> Dict[str, Any]:
        """Return memory lines and agent backstories/tools for the consolidation job.

        The soul prompt is part of the change fingerprint only: it is personality, not a
        place for operational lessons, so it is not offered to the model.

        Deterministic, no LLM. When memory, soul and agents are unchanged since the
        last run (and ``force`` is false) it returns ``items == []`` so the recipe's
        ``skip_remaining_if_empty`` guard stops the job without any LLM call.

        The fingerprint is saved here, before the LLM steps run, on purpose: saving it
        only after a relocate would make every "nothing to move" run repeat on
        unchanged inputs and waste tokens. The trade-off is that a run which fails at
        step 2 or 3 is skipped until memory, soul or agents change (the nightly memory
        job usually changes memory within a day) or until ``force=true`` is used.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available", "items": []}
        try:
            from src.core.repositories.settings import SettingsRepository
            from src.core.tools.metadata import get_tool_metadata

            snap = self._consolidation_snapshot()
            fingerprint = self._fingerprint(snap["memory"], snap["soul"], snap["agents"])
            stored = SettingsRepository(self._db_manager).get(self._CONSOLIDATION_FINGERPRINT_KEY)

            if not force and stored == fingerprint:
                return {"success": True, "unchanged": True, "total": 0, "items": []}

            items = [ln for ln in snap["memory"].splitlines() if ln.strip()]
            agents_out = []
            for a in snap["agents"]:
                if not a.enabled:
                    continue
                tools = []
                for t in a.tools or []:
                    meta = get_tool_metadata(t)
                    tools.append({"name": t, "description": meta.description if meta else ""})
                agents_out.append(
                    {
                        "name": a.name,
                        "role": a.role,
                        "goal": a.goal,
                        "backstory": a.backstory,
                        "tools": tools,
                    }
                )

            self._save_fingerprint(fingerprint)
            return {
                "success": True,
                "unchanged": False,
                "total": len(items),
                "items": items,
                "agents": agents_out,
            }
        except Exception as e:
            logger.error(f"Error building consolidation context: {e}", exc_info=True)
            return {"success": False, "error": str(e), "items": []}

    def relocate_memory_facts(self, moves: List[Any]) -> Dict[str, Any]:
        """Move tool-specific memory facts to the end of the owning agent's backstory.

        Every move is validated in code: the agent must exist and be enabled, all
        ``related_tools`` must be assigned to it, and ``memory_excerpt`` must occur
        verbatim in the memory prompt. Backstories are only ever appended to, and an
        addition may not be longer than the memory line it replaces. Without an
        addition the memory line itself is appended, unless the backstory already
        contains it, so a lesson is never removed from memory without landing in a
        backstory. ``agent_name`` of ``"memory"`` with no addition drops a memory line
        that is fully contained in another memory line. The soul prompt is personality
        only and is never a destination: ``"soul"`` moves are rejected.
        """
        if not self._db_manager:
            return {"success": False, "error": "Database not available"}
        try:
            import re

            from pydantic import ValidationError

            from src.agents.registry import AgentRegistry
            from src.core.repositories.prompts import PromptsRepository
            from src.models.monitoring import RelocateMemoryFactsRequest

            # Tool arguments reach the service unvalidated: accept a real list or the
            # model's raw text containing a JSON list.
            try:
                moves = RelocateMemoryFactsRequest.model_validate({"moves": moves}).moves
            except ValidationError as ve:
                return {"success": False, "error": f"Invalid moves: {ve.errors()[0]['msg']}"}

            registry = AgentRegistry(self._db_manager)
            prompts = PromptsRepository(self._db_manager)
            memory = prompts.get_value("memory") or ""
            memory_before = len(memory)
            tokens_before = count_tokens(memory) if memory else 0
            applied: List[Dict[str, Any]] = []
            rejected: List[Dict[str, Any]] = []
            backstories: Dict[str, str] = {}

            def _norm(text: str) -> str:
                return " ".join(text.split()).casefold()

            def _get(m: Any, key: str, default: Any = None) -> Any:
                return m.get(key, default) if isinstance(m, dict) else getattr(m, key, default)

            for move in list(moves or [])[: self._MAX_RELOCATE_MOVES]:
                agent_name = _get(move, "agent_name") or ""
                excerpt = _get(move, "memory_excerpt") or ""
                tools = list(_get(move, "related_tools") or [])
                addition = (_get(move, "backstory_addition") or "").strip()
                summary = {"agent": agent_name, "excerpt": excerpt[:80]}

                if not excerpt or excerpt not in memory:
                    rejected.append({**summary, "reason": "excerpt not found in memory"})
                    continue

                if agent_name == "soul":
                    rejected.append(
                        {
                            **summary,
                            "reason": "soul is not an agent: move the lesson to the agent "
                            "that owns its tools, or leave it in memory",
                        }
                    )
                    continue

                if agent_name != "memory":
                    agent = registry.get_agent_by_name(agent_name)
                    if not agent or not agent.enabled:
                        rejected.append({**summary, "reason": "unknown or disabled agent"})
                        continue
                    missing = [t for t in tools if t not in (agent.tools or [])]
                    if not tools or missing:
                        rejected.append(
                            {
                                **summary,
                                "reason": f"tools not all owned by agent: {missing or 'none given'}",
                            }
                        )
                        continue
                    if addition and len(addition) > len(excerpt):
                        # Moving must never grow the total text.
                        rejected.append(
                            {
                                **summary,
                                "reason": "addition longer than the memory line it replaces",
                            }
                        )
                        continue
                    current = backstories.get(agent_name, agent.backstory or "")
                    # No addition: keep the memory line itself, so the lesson is never
                    # dropped on the model's word that the backstory "already says it".
                    lesson = (addition or excerpt).lstrip("-•* ").strip()
                    if _norm(lesson) not in _norm(current):
                        current = current + "\n- " + lesson
                        registry.update_agent(agent.id, {"backstory": current})
                    backstories[agent_name] = current
                elif addition:
                    rejected.append({**summary, "reason": "memory drops cannot add text"})
                    continue

                remaining = memory.replace(excerpt, "", 1)
                if agent_name == "memory":
                    # Only drop a line that is fully contained in a line we keep, so
                    # no information is lost and the more complete line survives.
                    core = excerpt.strip().lstrip("-•* ").strip()
                    if core and core not in remaining:
                        rejected.append(
                            {**summary, "reason": "line is not contained in another memory line"}
                        )
                        continue
                memory = remaining
                applied.append(summary)

            if applied:
                # The memory prompt has no history: keep the previous text so a bad
                # run can be undone. Stored as a setting, never injected into a prompt.
                from src.core.repositories.settings import SettingsRepository

                SettingsRepository(self._db_manager).set(
                    "system.memory_prompt_backup",
                    prompts.get_value("memory") or "",
                    description="Internal: memory prompt before the last operational-lessons run.",
                )
                # Tidy lines left empty (or with a bare bullet) by the removals.
                memory = re.sub(r"(?m)^[ \t]*[-*•]?[ \t]*$", "", memory)
                memory = re.sub(r"\n{3,}", "\n\n", memory).strip()
                prompts.set("memory", memory)

            snap = self._consolidation_snapshot()
            self._save_fingerprint(self._fingerprint(snap["memory"], snap["soul"], snap["agents"]))

            return {
                "success": True,
                "applied": applied,
                "rejected": rejected,
                "memory_chars_before": memory_before,
                "memory_chars_after": len(snap["memory"]),
                "memory_tokens_saved": tokens_before
                - (count_tokens(snap["memory"]) if snap["memory"] else 0),
            }
        except Exception as e:
            logger.error(f"Error relocating memory facts: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
