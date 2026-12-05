"""Outlook service for email, calendar, and OneDrive operations."""

import html
import re
import threading
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from dateutil import parser as dateutil_parser

from src.core.repositories.audit import AuditLogRepository
from src.core.repositories.credentials import CredentialsRepository
from src.core.repositories.settings import SettingsRepository
from src.integrations.outlook.auth import (
    AuthenticationRequiredException,
    complete_device_flow_background,
    SITE_SEARCH_SCOPES,
    get_outlook_token,
    refresh_outlook_token_proactively,
)
from src.integrations.outlook.client import OutlookClient
from src.services.base import BaseService
from src.utils.logger import get_logger

logger = get_logger(__name__)

_GRAPH_DATETIME_FMT = "%Y-%m-%dT%H:%M:%S"


def _apply_boundary(dt: datetime, boundary: str) -> datetime:
    """Apply a time-of-day to a bare date based on the filter boundary."""
    if boundary == "end":
        return dt.replace(hour=23, minute=59, second=59, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _normalize_calendar_date(value: Optional[str], boundary: str = "start") -> Optional[str]:
    """Normalize a loose date term into a Graph-compatible ISO-8601 string.

    Microsoft Graph's OData ``$filter`` requires a strict ISO-8601 datetime
    (e.g. ``2026-07-15T00:00:00``). LLM tool calls frequently pass relative
    terms like ``"today"`` instead, which Graph rejects with a 400. This helper
    converts those terms into the exact format the calendar filter expects.

    Handles relative keywords (``now``, ``today``, ``tomorrow``, ``yesterday``,
    ``this week``) and any ``dateutil``-parsable date/datetime. Bare dates get a
    time-of-day from ``boundary``: ``"start"`` -> ``00:00:00``,
    ``"end"`` -> ``23:59:59``.

    Args:
        value: The date string to normalize. ``None`` is passed through.
        boundary: ``"start"`` or ``"end"`` — controls the time-of-day applied to
            bare dates and relative keywords.

    Returns:
        A ``"YYYY-MM-DDTHH:MM:SS"`` string (no timezone suffix, matching the
        existing filter format), or ``None`` if ``value`` is ``None``.

    Raises:
        ValueError: If the value cannot be parsed into a date.
    """
    if value is None:
        return None

    raw = value.strip()
    if not raw:
        return None

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    keyword = raw.lower()

    # Relative keywords that dateutil cannot parse on its own.
    if keyword == "now":
        return now.strftime(_GRAPH_DATETIME_FMT)
    if keyword == "today":
        return _apply_boundary(now, boundary).strftime(_GRAPH_DATETIME_FMT)
    if keyword == "tomorrow":
        return _apply_boundary(now + timedelta(days=1), boundary).strftime(_GRAPH_DATETIME_FMT)
    if keyword == "yesterday":
        return _apply_boundary(now - timedelta(days=1), boundary).strftime(_GRAPH_DATETIME_FMT)
    if keyword in ("this week", "week"):
        target = now if boundary == "start" else now + timedelta(days=7)
        return _apply_boundary(target, boundary).strftime(_GRAPH_DATETIME_FMT)

    # Try strict ISO-8601 first (fast path, preserves explicit time-of-day).
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        # A bare date (e.g. "2026-07-15") parses to midnight — apply the
        # end-of-day boundary so end filters cover the whole day.
        if boundary == "end" and (dt.hour, dt.minute, dt.second) == (0, 0, 0) and "T" not in raw:
            dt = _apply_boundary(dt, boundary)
        return dt.strftime(_GRAPH_DATETIME_FMT)
    except (ValueError, AttributeError):
        pass

    # Fall back to fuzzy natural-language parsing.
    try:
        dt = dateutil_parser.parse(raw, fuzzy=True)
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt.strftime(_GRAPH_DATETIME_FMT)
    except (ValueError, TypeError, OverflowError):
        pass

    raise ValueError(
        f"Could not parse date '{value}'. Use ISO-8601 like "
        f"'2026-07-15T00:00:00' or terms like 'today'/'tomorrow'."
    )


_BODY_TEXT_LIMIT = 1000


class _HTMLTextExtractor(HTMLParser):
    """Extracts plain text from HTML, skipping style/script blocks."""

    _SKIP_TAGS = frozenset({"style", "script", "head"})
    _BLOCK_TAGS = frozenset(
        {"p", "div", "br", "tr", "li", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}
    )

    def __init__(self):
        super().__init__()
        self._parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower in self._SKIP_TAGS:
            self._skip_depth += 1
        elif tag_lower in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def _html_to_text(html_content: str) -> str:
    extractor = _HTMLTextExtractor()
    try:
        extractor.feed(html_content)
    except Exception:
        # HTMLParser.feed may raise on severely malformed HTML; return partial extraction
        pass
    return extractor.get_text()


def _summarize_email(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Return a compact, LLM-friendly representation of a Graph API message object."""
    body = msg.get("body", {})
    content = body.get("content", "")
    content_type = body.get("contentType", "text").lower()

    body_text = _html_to_text(content) if content_type == "html" else content.strip()
    if len(body_text) > _BODY_TEXT_LIMIT:
        body_text = body_text[:_BODY_TEXT_LIMIT] + "..."

    def _addrs(recipients):
        return [
            r["emailAddress"]["address"]
            for r in (recipients or [])
            if r.get("emailAddress", {}).get("address")
        ]

    from_field = msg.get("from") or msg.get("sender") or {}
    from_addr = from_field.get("emailAddress", {})

    return {
        "id": msg.get("id", ""),
        "subject": msg.get("subject", ""),
        "receivedDateTime": msg.get("receivedDateTime", ""),
        "from": {
            "name": from_addr.get("name", ""),
            "address": from_addr.get("address", ""),
        },
        "bodyPreview": msg.get("bodyPreview", ""),
        "body_text": body_text,
        "hasAttachments": msg.get("hasAttachments", False),
        "toRecipients": _addrs(msg.get("toRecipients")),
        "ccRecipients": _addrs(msg.get("ccRecipients")),
    }


_UNCOPYABLE_ATTACHMENT = {
    "#microsoft.graph.itemAttachment": (
        "Attached Outlook item (email/event/contact); it can't be copied as a file"
    ),
    "#microsoft.graph.referenceAttachment": (
        "Cloud link (OneDrive/SharePoint); share the link in the body instead"
    ),
}


def _recipients(addresses: List[str]) -> List[Dict[str, Any]]:
    return [{"emailAddress": {"address": addr}} for addr in addresses]


def _attachment_summary(att: Dict[str, Any]) -> Dict[str, Any]:
    """Compact attachment metadata for tool results."""
    kind = att.get("@odata.type", "#microsoft.graph.fileAttachment").rsplit(".", 1)[-1]
    return {
        "id": att.get("id", ""),
        "name": att.get("name", ""),
        "contentType": att.get("contentType"),
        "size": att.get("size"),
        "isInline": bool(att.get("isInline")),
        "type": kind,
    }


def _draft_summary(draft: Dict[str, Any]) -> Dict[str, Any]:
    """Compact representation of a created draft (the full body can be very long)."""

    def _addrs(recipients):
        return [
            r["emailAddress"]["address"]
            for r in (recipients or [])
            if r.get("emailAddress", {}).get("address")
        ]

    return {
        "id": draft.get("id", ""),
        "subject": draft.get("subject", ""),
        "toRecipients": _addrs(draft.get("toRecipients")),
        "ccRecipients": _addrs(draft.get("ccRecipients")),
        "bccRecipients": _addrs(draft.get("bccRecipients")),
        "conversationId": draft.get("conversationId"),
        "webLink": draft.get("webLink"),
        "isDraft": draft.get("isDraft", True),
    }


_BODY_OPEN_TAG = re.compile(r"<body\b[^>]*>", re.IGNORECASE)


def _prepend_to_body(existing: Dict[str, Any], new_text: str, new_type: str) -> Dict[str, Any]:
    """
    Put ``new_text`` above the quoted original in a reply/forward draft body.

    Outlook pre-fills the draft with the quoted thread; replacing the body would
    drop it, so the new content is inserted at the top instead.
    """
    existing_content = existing.get("content") or ""
    if (existing.get("contentType") or "html").lower() == "text":
        text = _html_to_text(new_text) if new_type == "html" else new_text
        return {"contentType": "Text", "content": f"{text}\n\n{existing_content}"}

    if new_type == "html":
        fragment = new_text
    else:
        fragment = html.escape(new_text).replace("\r\n", "\n").replace("\n", "<br>\n")
    fragment = f"<div>{fragment}</div>\n"

    match = _BODY_OPEN_TAG.search(existing_content)
    if match:
        content = existing_content[: match.end()] + fragment + existing_content[match.end() :]
    else:
        content = fragment + existing_content
    return {"contentType": "HTML", "content": content}


class OutlookService(BaseService):
    """Service for Outlook/Microsoft Graph integration."""

    def __init__(
        self,
        settings_repo: SettingsRepository,
        credentials_repo: CredentialsRepository,
        audit_repo: Optional[AuditLogRepository] = None,
    ):
        super().__init__(settings_repo, credentials_repo, audit_repo)

    def _get_client(self, scopes: Optional[List[str]] = None) -> OutlookClient:
        """Get configured Outlook client (``scopes`` overrides the default OAuth scopes)."""
        enabled = self.settings_repo.get("outlook.enabled")
        if not enabled:
            raise ValueError("Outlook integration is not enabled")

        client_id = self.settings_repo.get("outlook.client_id")
        tenant_id = self.settings_repo.get("outlook.tenant_id") or "common"

        if not client_id:
            raise ValueError(
                "Outlook client ID not configured. Please set 'outlook.client_id' in Settings.\n"
                "Get this from Azure Portal -> App registrations -> Your app -> Overview -> Application (client) ID"
            )

        # Get client secret from settings (optional for public clients)
        # client_secret is sensitive and stored in credentials repo when set via UI
        client_secret = self.settings_repo.get("outlook.client_secret")
        if not client_secret:
            cred = self.credentials_repo.get("outlook")
            if cred:
                client_secret = cred.get("credential_data", {}).get("client_secret")
        # Treat empty string as None
        if client_secret == "":
            client_secret = None

        logger.info(f"Using {'Confidential' if client_secret else 'Public'} client for Outlook")

        # Get access token with persistent cache
        token_cache_path = "data/outlook_token_cache.json"

        try:
            token_result = get_outlook_token(
                client_id=client_id,
                client_secret=client_secret,
                tenant_id=tenant_id,
                scopes=scopes,
                token_cache_path=token_cache_path,
            )
            access_token = token_result["access_token"]
        except AuthenticationRequiredException as auth_ex:
            # Start background thread to complete device flow
            thread = threading.Thread(
                target=complete_device_flow_background,
                args=(client_id, client_secret, tenant_id, auth_ex.flow, token_cache_path),
                daemon=True,
            )
            thread.start()
            logger.info("Started background thread to complete device flow authentication")

            # Re-raise so user sees auth instructions in chat
            raise
        except Exception as e:
            logger.error(f"Failed to get Outlook token: {e}")
            raise ValueError(f"Failed to authenticate: {str(e)}")

        return OutlookClient(access_token=access_token)

    # Mail operations
    def read_emails(
        self,
        folder: str = "inbox",
        limit: int = 10,
        query: Optional[str] = None,
        summary_mode: bool = True,
    ) -> List[Dict[str, Any]]:
        client = self._get_client()
        if query:
            messages = client.search_emails(query=query, folder=folder, limit=limit)
        else:
            messages = client.list_messages(folder=folder, limit=limit)
        if summary_mode:
            return [_summarize_email(m) for m in messages]
        return messages

    def send_email(self, to: List[str], subject: str, body: str, **kwargs) -> bool:
        client = self._get_client()
        return client.send_email(to=to, subject=subject, body=body, **kwargs)

    # Calendar operations
    def list_calendars(self) -> List[Dict[str, Any]]:
        """
        List all Outlook calendars accessible to the user.

        Returns:
            List of calendar objects with id, name, and other metadata.
        """
        client = self._get_client()
        return client.list_calendars()

    def list_calendar_events(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 10,
        calendar_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        List Outlook Calendar events.

        Args:
            start_date: Start date filter (ISO format). Defaults to now if not specified.
            end_date: End date filter (ISO format).
            limit: Maximum number of events.
            calendar_id: Calendar ID to list events from (default: user's default calendar).

        Returns:
            List of calendar events.
        """
        client = self._get_client()

        # Default to current time if start_date not specified (show only future events).
        # Otherwise normalize loose/relative terms (e.g. "today") into strict ISO-8601
        # so Microsoft Graph's OData $filter accepts them instead of returning a 400.
        if start_date is None:
            start_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        else:
            start_date = _normalize_calendar_date(start_date, boundary="start")
        end_date = _normalize_calendar_date(end_date, boundary="end")

        return client.list_events(
            start_date=start_date, end_date=end_date, limit=limit, calendar_id=calendar_id
        )

    def create_calendar_event(self, subject: str, start: str, end: str, **kwargs) -> Dict[str, Any]:
        client = self._get_client()
        return client.create_event(subject=subject, start=start, end=end, **kwargs)

    def update_calendar_event(self, event_id: str, **kwargs) -> Dict[str, Any]:
        """
        Update an Outlook calendar event.

        Args:
            event_id: Event ID to update
            **kwargs: Fields to update (subject, start, end, location, body, attendees, etc.)

        Returns:
            Updated event
        """
        client = self._get_client()
        return client.update_event(event_id=event_id, **kwargs)

    def delete_calendar_event(self, event_id: str) -> bool:
        """
        Delete an Outlook calendar event.

        Args:
            event_id: Event ID to delete

        Returns:
            True if deleted
        """
        client = self._get_client()
        return client.delete_event(event_id=event_id)

    # Additional mail operations
    def get_email(self, message_id: str) -> Dict[str, Any]:
        """
        Get a specific email by ID.

        Args:
            message_id: Outlook message ID

        Returns:
            Message object
        """
        client = self._get_client()
        message = client.get_message(message_id=message_id)
        if message.get("hasAttachments"):
            # Expose attachment IDs so outlook_get_attachment and the draft tools
            # can reference them (the message itself only says hasAttachments).
            try:
                message["attachments"] = [
                    _attachment_summary(a) for a in client.list_attachments(message_id)
                ]
            except Exception as e:
                logger.warning(f"Could not list attachments for message: {e}")
        return message

    def search_emails(
        self, query: str, folder: str = "inbox", limit: int = 20, summary_mode: bool = True
    ) -> List[Dict[str, Any]]:
        """
        Search emails by query string.

        Args:
            query: Search query
            folder: Mail folder to search in
            limit: Maximum results
            summary_mode: When True, returns compact plain-text summaries instead of raw Graph payloads

        Returns:
            List of matching messages
        """
        client = self._get_client()
        messages = client.search_emails(query=query, folder=folder, limit=limit)
        if summary_mode:
            return [_summarize_email(m) for m in messages]
        return messages

    def create_draft(
        self,
        to: List[str],
        subject: str,
        body: str,
        body_type: str = "text",
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
        attachment_paths: Optional[List[str]] = None,
        copy_attachments_from_message_id: Optional[str] = None,
        copy_attachment_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Create an email draft in Outlook, optionally with attachments.

        Args:
            to: Recipients
            subject: Email subject
            body: Email body
            body_type: Body type (text or html)
            cc: CC recipients
            bcc: BCC recipients
            attachment_paths: Local files to attach
            copy_attachments_from_message_id: Message whose attachments are copied over
            copy_attachment_ids: Subset of that message's attachments to copy

        Returns:
            Summary of the created draft, with the attachments added or skipped
        """
        client = self._get_client()
        draft = client.create_draft(
            to=to, subject=subject, body=body, body_type=body_type, cc=cc, bcc=bcc
        )
        result = _draft_summary(draft)
        result.update(
            self._attach_to_draft(
                client,
                draft["id"],
                attachment_paths,
                copy_attachments_from_message_id,
                copy_attachment_ids,
            )
        )
        return result

    def create_reply_draft(
        self,
        message_id: str,
        mode: str = "reply",
        body: str = "",
        body_type: str = "text",
        to: Optional[List[str]] = None,
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
        attachment_paths: Optional[List[str]] = None,
        copy_attachments_from_message_id: Optional[str] = None,
        copy_attachment_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Draft a reply, reply-all or forward that keeps the original email quoted below.

        Outlook creates the draft (recipients, "RE:"/"FW:" subject, threading and the
        quoted original); the new text is then inserted above the quote rather than
        replacing it.

        Args:
            message_id: Message being answered
            mode: 'reply', 'reply_all' or 'forward'
            body: New text placed above the quoted original
            body_type: Body type of ``body`` (text or html)
            to: Replaces the pre-filled recipients (required in practice for forward)
            cc: Extra CC recipients, added to the pre-filled ones
            bcc: BCC recipients
            attachment_paths: Local files to attach
            copy_attachments_from_message_id: Message whose attachments are copied over
            copy_attachment_ids: Subset of that message's attachments to copy

        Returns:
            Summary of the created draft, with the attachments added or skipped
        """
        if mode == "forward" and not to:
            # Graph pre-fills no recipients on a forward; fail before creating an orphan draft.
            raise ValueError("'to' must list at least one recipient when mode is 'forward'")

        # createForward already copies the original's attachments, so copying them again
        # would put every file on the draft twice.
        ignored_copy = mode == "forward" and bool(copy_attachments_from_message_id)
        if ignored_copy:
            copy_attachments_from_message_id = None
            copy_attachment_ids = None

        client = self._get_client()
        draft = client.create_reply_draft(message_id=message_id, mode=mode)

        updates: Dict[str, Any] = {}
        if body:
            updates["body"] = _prepend_to_body(draft.get("body") or {}, body, body_type)
        if to:
            updates["toRecipients"] = _recipients(to)
        if cc:
            existing = draft.get("ccRecipients") or []
            known = {(r.get("emailAddress") or {}).get("address", "").lower() for r in existing}
            updates["ccRecipients"] = existing + _recipients(
                [a for a in cc if a.lower() not in known]
            )
        if bcc:
            updates["bccRecipients"] = _recipients(bcc)
        if updates:
            draft = client.update_message(draft["id"], updates)

        result = _draft_summary(draft)
        result["mode"] = mode
        result.update(
            self._attach_to_draft(
                client,
                draft["id"],
                attachment_paths,
                copy_attachments_from_message_id,
                copy_attachment_ids,
            )
        )
        if ignored_copy:
            result["note"] = (
                "copy_attachments_from_message_id was ignored: a forward already carries the "
                "original email's attachments."
            )
        return result

    @staticmethod
    def _attach_to_draft(
        client: OutlookClient,
        draft_id: str,
        attachment_paths: Optional[List[str]] = None,
        copy_from_message_id: Optional[str] = None,
        copy_attachment_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Attach local files and/or copy another message's attachments onto a draft.

        Each attachment is handled on its own: a failure is reported under
        ``attachments_skipped`` instead of raising, because the draft already
        exists and retrying the whole tool call would create a duplicate.
        """
        import base64
        import mimetypes
        import os

        added: List[str] = []
        skipped: List[Dict[str, str]] = []

        for path in attachment_paths or []:
            name = os.path.basename(path) or path
            try:
                with open(path, "rb") as f:
                    data = f.read()
                client.add_attachment(
                    draft_id, name, data, content_type=mimetypes.guess_type(name)[0]
                )
                added.append(name)
            except Exception as e:
                skipped.append({"name": name, "reason": str(e)})

        if copy_from_message_id:
            wanted = set(copy_attachment_ids or [])
            try:
                source_attachments = client.list_attachments(copy_from_message_id)
            except Exception as e:
                source_attachments = []
                skipped.append(
                    {"name": "(all)", "reason": f"Could not list source attachments: {e}"}
                )
            for att in source_attachments:
                if wanted and att.get("id") not in wanted:
                    continue
                name = att.get("name") or "attachment"
                kind = att.get("@odata.type", "#microsoft.graph.fileAttachment")
                if kind != "#microsoft.graph.fileAttachment":
                    skipped.append({"name": name, "reason": _UNCOPYABLE_ATTACHMENT.get(kind, kind)})
                    continue
                try:
                    full = client.get_attachment(copy_from_message_id, att["id"])
                    client.add_attachment(
                        draft_id,
                        name,
                        base64.b64decode(full.get("contentBytes") or ""),
                        content_type=full.get("contentType"),
                        is_inline=bool(full.get("isInline")),
                        content_id=full.get("contentId"),
                    )
                    added.append(name)
                except Exception as e:
                    skipped.append({"name": name, "reason": str(e)})
            missing = wanted - {a.get("id") for a in source_attachments}
            for att_id in sorted(missing):
                skipped.append({"name": att_id, "reason": "Attachment ID not found on message"})

        result: Dict[str, Any] = {"attachments_added": added}
        if skipped:
            result["attachments_skipped"] = skipped
        return result

    def get_attachment(
        self,
        message_id: str,
        attachment_id: str,
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Get an Outlook email attachment and extract text content where possible.

        Args:
            message_id: Outlook message ID
            attachment_id: Attachment ID
            filename: Original filename

        Returns:
            Dictionary with extracted text or metadata
        """
        import base64

        from src.services.document import extract_text_from_bytes

        client = self._get_client()
        result = client.get_attachment(message_id=message_id, attachment_id=attachment_id)

        kind = result.get("@odata.type", "#microsoft.graph.fileAttachment")
        if kind != "#microsoft.graph.fileAttachment":
            return {
                "filename": filename or result.get("name", ""),
                "size": result.get("size"),
                "extracted_text": None,
                "format": kind.rsplit(".", 1)[-1],
                "message": _UNCOPYABLE_ATTACHMENT.get(kind, "Not a file attachment"),
            }

        content_bytes_b64 = result.get("contentBytes", "")
        file_data = base64.b64decode(content_bytes_b64) if content_bytes_b64 else b""

        att_name = filename or result.get("name", "")
        extracted = extract_text_from_bytes(file_data, att_name)

        return {
            "filename": att_name,
            "size": result.get("size", len(file_data)),
            "extracted_text": extracted["text"] if extracted["success"] else None,
            "format": extracted["format"],
            "message": extracted.get("message", ""),
        }

    def upload_file(
        self,
        folder_path: str,
        filename: str,
        content: Optional[str] = None,
        is_base64: bool = False,
        source_path: Optional[str] = None,
        drive_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Upload a file to OneDrive (or a SharePoint library when drive_id is given).

        Args:
            folder_path: OneDrive folder path
            filename: File name
            content: File content (plain text or base64)
            is_base64: Whether content is base64-encoded
            source_path: Local file path to read and upload. Takes precedence over content.

        Returns:
            Created file metadata
        """
        import base64 as b64

        client = self._get_client()

        if source_path:
            with open(source_path, "rb") as f:
                file_bytes = f.read()
        elif is_base64:
            file_bytes = b64.b64decode(content or "")
        else:
            file_bytes = (content or "").encode("utf-8")

        return client.upload_file(
            folder_path=folder_path, filename=filename, content=file_bytes, drive_id=drive_id
        )

    # OneDrive / SharePoint operations (drive_id selects a SharePoint library)
    def list_files(
        self, folder_path: str = "/", drive_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        client = self._get_client()
        return client.list_files(folder_path=folder_path, drive_id=drive_id)

    def search_files(self, query: str, drive_id: Optional[str] = None) -> List[Dict[str, Any]]:
        client = self._get_client()
        return client.search_files(query=query, drive_id=drive_id)

    def search_sites(self, query: str) -> List[Dict[str, Any]]:
        # Needs Sites.Read.All; prompts a one-off re-consent if not yet granted.
        client = self._get_client(scopes=SITE_SEARCH_SCOPES)
        sites = client.search_sites(query=query)
        # Graph can omit displayName (e.g. groupified sites); always give a label.
        return [
            {
                **site,
                "displayName": site.get("displayName") or site.get("name") or site.get("webUrl"),
            }
            for site in sites
        ]

    def list_site_libraries(self, site_id: str) -> List[Dict[str, Any]]:
        client = self._get_client()
        return client.list_site_drives(site_id=site_id)

    def create_folder(
        self, folder_path: str, name: str, drive_id: Optional[str] = None
    ) -> Dict[str, Any]:
        client = self._get_client()
        return client.create_folder(folder_path=folder_path, name=name, drive_id=drive_id)

    def delete_file(self, item_id: str, drive_id: Optional[str] = None) -> Dict[str, Any]:
        client = self._get_client()
        client.delete_item(item_id=item_id, drive_id=drive_id)
        return {"success": True, "deleted": item_id}

    def move_file(
        self,
        item_id: str,
        new_folder_id: Optional[str] = None,
        new_name: Optional[str] = None,
        drive_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        client = self._get_client()
        return client.move_item(
            item_id=item_id, new_folder_id=new_folder_id, new_name=new_name, drive_id=drive_id
        )

    def read_file(
        self,
        file_id: Optional[str] = None,
        file_path: Optional[str] = None,
        drive_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read file content from OneDrive by ID or path, with text extraction.

        Accepts either file_id or file_path (at least one required).
        Downloads the file bytes, then extracts text for supported formats
        (.md, .txt, .json, .csv, .docx, .xlsx, .pdf, etc.).

        For PDF files, uses Mistral OCR for text extraction.
        For XLSX files, extracts cell data from all sheets.

        Args:
            file_id: OneDrive file ID
            file_path: OneDrive file path (e.g. '/Obsidian/vault/Note.md')

        Returns:
            Dict with filename, size, extracted_text, format, and message
        """
        import base64

        from src.services.document import extract_text_from_bytes

        if not file_id and not file_path:
            return {
                "success": False,
                "error": "Either file_id or file_path is required",
            }

        client = self._get_client()

        # Resolve filename from metadata
        if file_id:
            metadata = client.get_file_metadata(file_id, drive_id=drive_id)
            file_bytes = client.read_file(file_id=file_id, drive_id=drive_id)
        else:
            metadata = client.get_file_metadata_by_path(file_path, drive_id=drive_id)
            file_bytes = client.read_file_by_path(file_path=file_path, drive_id=drive_id)

        filename = metadata.get("name", file_path or file_id or "unknown")
        size = metadata.get("size", len(file_bytes))

        # Extract text content
        extracted = extract_text_from_bytes(file_bytes, filename)

        # If extraction failed for PDF, try Mistral OCR
        if not extracted["success"] and extracted["format"] == "pdf":
            try:
                from src.services.mistral_ocr import MistralOCRService

                ocr_service = MistralOCRService(
                    self.settings_repo, self.credentials_repo, self.audit_repo
                )
                pdf_base64 = base64.b64encode(file_bytes).decode("utf-8")
                ocr_result = ocr_service.extract_text_from_pdf(
                    pdf_base64=pdf_base64, filename=filename
                )
                logger.info(
                    f"PDF OCR extraction successful for {filename}: "
                    f"{ocr_result['char_count']} chars"
                )
                return {
                    "filename": filename,
                    "size": size,
                    "extracted_text": ocr_result["text"],
                    "format": "pdf",
                    "message": f"Extracted via Mistral OCR ({ocr_result['char_count']} chars)",
                }
            except Exception as ocr_err:
                logger.error(f"Mistral OCR failed for {filename}: {ocr_err}")
                return {
                    "filename": filename,
                    "size": size,
                    "extracted_text": None,
                    "format": "pdf",
                    "message": f"PDF extraction failed: {str(ocr_err)}. "
                    "Ensure Mistral OCR is configured (mistral_ocr.api_key or llm.api_key).",
                }

        return {
            "filename": filename,
            "size": size,
            "extracted_text": extracted["text"] if extracted["success"] else None,
            "format": extracted["format"],
            "message": extracted.get("message", ""),
        }

    def download_file(self, file_id: str, destination: str) -> None:
        """
        Download file from OneDrive to local storage.

        Args:
            file_id: OneDrive file ID
            destination: Local path to save file
        """
        client = self._get_client()
        client.download_file(file_id=file_id, destination=destination)

    def refresh_credentials(self) -> Dict[str, Any]:
        """
        Proactively refresh Outlook tokens to prevent expiry during idle periods.

        This method should be called periodically (e.g., via a scheduled job) to keep
        the MSAL token cache alive. It performs a silent token acquisition which
        refreshes the access token and extends the refresh token's lifetime.

        Returns:
            Dictionary with refresh status and message
        """
        enabled = self.settings_repo.get("outlook.enabled")
        if not enabled:
            return {
                "service_name": "outlook",
                "status": "skipped",
                "message": "Outlook integration is not enabled",
            }

        client_id = self.settings_repo.get("outlook.client_id")
        if not client_id:
            return {
                "service_name": "outlook",
                "status": "skipped",
                "message": "Outlook client ID not configured",
            }

        tenant_id = self.settings_repo.get("outlook.tenant_id") or "common"

        # Get client secret from settings (optional for public clients)
        # client_secret is sensitive and stored in credentials repo when set via UI
        client_secret = self.settings_repo.get("outlook.client_secret")
        if not client_secret:
            cred = self.credentials_repo.get("outlook")
            if cred:
                client_secret = cred.get("credential_data", {}).get("client_secret")
        if client_secret == "":
            client_secret = None

        token_cache_path = "data/outlook_token_cache.json"

        try:
            success = refresh_outlook_token_proactively(
                client_id=client_id,
                client_secret=client_secret,
                tenant_id=tenant_id,
                token_cache_path=token_cache_path,
            )

            if success:
                return {
                    "service_name": "outlook",
                    "status": "success",
                    "message": "Token refreshed successfully",
                }
            else:
                return {
                    "service_name": "outlook",
                    "status": "warning",
                    "message": "Token refresh failed — no cached account or refresh token expired. "
                    "Re-authentication may be required.",
                }
        except Exception as e:
            logger.error(f"Outlook token refresh failed: {e}")
            return {
                "service_name": "outlook",
                "status": "error",
                "message": f"Token refresh error: {str(e)}",
            }

    def test_connection(self) -> Dict[str, Any]:
        try:
            client = self._get_client()
            client.list_messages(limit=1)
            return {
                "service_name": "outlook",
                "status": "success",
                "message": "Connection successful",
            }
        except ValueError as e:
            return {"service_name": "outlook", "status": "error", "message": str(e)}
        except Exception as e:
            logger.error(f"Outlook connection test failed: {e}")
            return {
                "service_name": "outlook",
                "status": "error",
                "message": f"Connection failed: {str(e)}",
            }

    # ========================================================================
    # ONENOTE OPERATIONS
    # ========================================================================

    def list_notebooks(self, include_sections: bool = False) -> List[Dict[str, Any]]:
        """List all OneNote notebooks with optional sections."""
        client = self._get_client()
        return client.list_notebooks(include_sections=include_sections)

    def get_notebook(self, notebook_id: str) -> Dict[str, Any]:
        """Get a specific notebook."""
        client = self._get_client()
        return client.get_notebook(notebook_id)

    def list_sections(self, notebook_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List sections, optionally filtered by notebook."""
        client = self._get_client()
        return client.list_sections(notebook_id=notebook_id)

    def get_section(self, section_id: str) -> Dict[str, Any]:
        """Get a specific section."""
        client = self._get_client()
        return client.get_section(section_id)

    def list_pages(
        self,
        section_id: Optional[str] = None,
        notebook_id: Optional[str] = None,
        limit: int = 20,
        include_content: bool = False,
    ) -> List[Dict[str, Any]]:
        """List pages with optional filtering."""
        client = self._get_client()
        return client.list_pages(
            section_id=section_id,
            notebook_id=notebook_id,
            limit=limit,
            include_content=include_content,
        )

    def get_page(self, page_id: str, include_content: bool = True) -> Dict[str, Any]:
        """Get page with optional content."""
        client = self._get_client()
        return client.get_page(page_id, include_content=include_content)

    def create_page(
        self, section_id: str, title: str, content: str, content_type: str = "html"
    ) -> Dict[str, Any]:
        """Create a new OneNote page.

        OneNote only accepts HTML, so plain-text content is escaped and its
        line breaks converted to ``<br>`` before it is sent.
        """
        if content_type.strip().lower() == "text":
            content = html.escape(content).replace("\r\n", "\n").replace("\n", "<br>")
        client = self._get_client()
        return client.create_page(section_id=section_id, title=title, content=content)

    def update_page(self, page_id: str, content: str) -> Dict[str, Any]:
        """Update page content."""
        client = self._get_client()
        return client.update_page(page_id=page_id, content=content)

    def delete_page(self, page_id: str) -> bool:
        """Delete a page."""
        client = self._get_client()
        return client.delete_page(page_id)

    def search_onenote(
        self,
        query: str,
        section_id: Optional[str] = None,
        notebook_id: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Search OneNote pages by title, optionally within a section or notebook."""
        client = self._get_client()
        return client.search_pages(
            query=query,
            section_id=section_id,
            notebook_id=notebook_id,
            limit=limit,
        )

    def copy_page(self, page_id: str, target_section_id: str) -> Dict[str, Any]:
        """Copy a page to another section."""
        client = self._get_client()
        return client.copy_page(page_id=page_id, target_section_id=target_section_id)

    def extract_page_text(self, page_id: str) -> Dict[str, Any]:
        """Extract plain text from a page."""
        client = self._get_client()
        return client.extract_page_text(page_id=page_id)

    def create_page_from_markdown(
        self, section_id: str, title: str, markdown_content: str
    ) -> Dict[str, Any]:
        """Create a page from Markdown."""
        client = self._get_client()
        return client.create_page_from_markdown(
            section_id=section_id,
            title=title,
            markdown_content=markdown_content,
        )

    # ========================================================================
    # MICROSOFT TO DO OPERATIONS
    # ========================================================================

    def list_todo_lists(self) -> List[Dict[str, Any]]:
        """List all Microsoft To Do task lists."""
        client = self._get_client()
        return client.list_todo_lists()

    def get_todo_list(self, list_id: str) -> Dict[str, Any]:
        """Get a specific To Do task list."""
        client = self._get_client()
        return client.get_todo_list(list_id)

    def create_todo_list(self, display_name: str) -> Dict[str, Any]:
        """Create a new To Do task list."""
        client = self._get_client()
        return client.create_todo_list(display_name=display_name)

    def delete_todo_list(self, list_id: str) -> bool:
        """Delete a To Do task list."""
        client = self._get_client()
        return client.delete_todo_list(list_id)

    def list_todo_tasks(
        self,
        list_id: str,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List tasks in a To Do task list."""
        client = self._get_client()
        return client.list_todo_tasks(list_id=list_id, status=status, limit=limit)

    def get_todo_task(self, list_id: str, task_id: str) -> Dict[str, Any]:
        """Get a specific To Do task."""
        client = self._get_client()
        return client.get_todo_task(list_id=list_id, task_id=task_id)

    def create_todo_task(
        self,
        list_id: str,
        title: str,
        body: Optional[str] = None,
        due_date: Optional[str] = None,
        importance: str = "normal",
        reminder_date_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a new task in a To Do task list."""
        client = self._get_client()
        return client.create_todo_task(
            list_id=list_id,
            title=title,
            body=body,
            due_date=due_date,
            importance=importance,
            reminder_date_time=reminder_date_time,
        )

    def update_todo_task(
        self,
        list_id: str,
        task_id: str,
        title: Optional[str] = None,
        body: Optional[str] = None,
        due_date: Optional[str] = None,
        importance: Optional[str] = None,
        status: Optional[str] = None,
        reminder_date_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update an existing To Do task."""
        client = self._get_client()
        return client.update_todo_task(
            list_id=list_id,
            task_id=task_id,
            title=title,
            body=body,
            due_date=due_date,
            importance=importance,
            status=status,
            reminder_date_time=reminder_date_time,
        )

    def delete_todo_task(self, list_id: str, task_id: str) -> bool:
        """Delete a To Do task."""
        client = self._get_client()
        return client.delete_todo_task(list_id=list_id, task_id=task_id)

    def create_page_from_template(
        self,
        section_id: str,
        template: str,
        title: str,
        variables: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Create a page from a predefined template."""
        client = self._get_client()

        # Define templates
        templates = {
            "meeting_notes": """<h1>{title}</h1>
<h2>Meeting Details</h2>
<ul>
<li><b>Date:</b> {date}</li>
<li><b>Attendees:</b> {attendees}</li>
</ul>
<h2>Agenda</h2>
<ol>
<li>Agenda item 1</li>
<li>Agenda item 2</li>
</ol>
<h2>Notes</h2>
<p>Meeting notes go here...</p>
<h2>Action Items</h2>
<ul>
<li>[ ] Action item 1 - @owner</li>
<li>[ ] Action item 2 - @owner</li>
</ul>""",
            "daily_journal": """<h1>{title}</h1>
<h2>Date: {date}</h2>
<h3>Goals for Today</h3>
<ul>
<li>Goal 1</li>
<li>Goal 2</li>
</ul>
<h3>Notes</h3>
<p>Today's notes...</p>
<h3>Reflections</h3>
<p>What went well? What could improve?</p>""",
            "todo": """<h1>{title}</h1>
<h2>To-Do List</h2>
<h3>High Priority</h3>
<ul>
<li>[ ] Urgent task 1</li>
<li>[ ] Urgent task 2</li>
</ul>
<h3>Medium Priority</h3>
<ul>
<li>[ ] Task 1</li>
<li>[ ] Task 2</li>
</ul>
<h3>Low Priority</h3>
<ul>
<li>[ ] Task 1</li>
</ul>""",
            "project": """<h1>{title}</h1>
<h2>Project Overview</h2>
<p>Brief description of the project...</p>
<h2>Objectives</h2>
<ul>
<li>Objective 1</li>
<li>Objective 2</li>
</ul>
<h2>Timeline</h2>
<ul>
<li><b>Phase 1:</b> Description - Due date</li>
<li><b>Phase 2:</b> Description - Due date</li>
</ul>
<h2>Resources</h2>
<ul>
<li>Resource 1</li>
</ul>
<h2>Notes</h2>
<p>Project notes...</p>""",
        }

        if template not in templates:
            raise ValueError(f"Unknown template: {template}. Available: {list(templates.keys())}")

        # Build content with variables
        content = templates[template]
        default_vars = {"title": title, "date": "{{date}}"}

        if variables:
            default_vars.update(variables)

        # Replace variables
        for key, value in default_vars.items():
            content = content.replace("{" + key + "}", value)

        # Replace {{date}} with current date
        from datetime import datetime

        content = content.replace("{{date}}", datetime.now().strftime("%Y-%m-%d"))

        return client.create_page(section_id=section_id, title=title, content=content)
