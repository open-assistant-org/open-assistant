"""Tests for Outlook draft attachments and reply drafts (issue #67)."""

import base64
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.core.tools.registry import get_tool_registry
from src.integrations.outlook.client import OutlookClient
from src.models.outlook import CreateDraftRequest, CreateReplyDraftRequest
from src.services.outlook import OutlookService, _prepend_to_body

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "src/core/migrations/067_outlook_reply_draft_attachments.sql"
)


def _resp(json_data=None, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data or {}
    r.headers = {}
    r.raise_for_status.return_value = None
    return r


@pytest.fixture
def client():
    return OutlookClient("tok")


@pytest.fixture
def service():
    svc = OutlookService(MagicMock(), MagicMock())
    fake_client = MagicMock(spec=OutlookClient)
    svc._get_client = MagicMock(return_value=fake_client)
    return svc, fake_client


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class TestClientReplyDraft:
    @pytest.mark.parametrize(
        "mode,action",
        [("reply", "createReply"), ("reply_all", "createReplyAll"), ("forward", "createForward")],
    )
    @patch("src.integrations.outlook.client.requests.post")
    def test_uses_graph_action(self, post, client, mode, action):
        post.return_value = _resp({"id": "d1"})
        assert client.create_reply_draft("m=1", mode)["id"] == "d1"
        assert post.call_args[0][0].endswith(f"/me/messages/m%3D1/{action}")

    def test_rejects_unknown_mode(self, client):
        with pytest.raises(ValueError):
            client.create_reply_draft("m1", "bounce")


class TestClientAddAttachment:
    @patch("src.integrations.outlook.client.requests.post")
    def test_small_file_posted_inline(self, post, client):
        post.return_value = _resp({"id": "a1", "contentBytes": "eA=="})
        result = client.add_attachment(
            "d1", "a.png", b"x", "image/png", is_inline=True, content_id="img1"
        )
        url, payload = post.call_args[0][0], post.call_args[1]["json"]
        assert url.endswith("/me/messages/d1/attachments")
        assert payload["@odata.type"] == "#microsoft.graph.fileAttachment"
        assert base64.b64decode(payload["contentBytes"]) == b"x"
        assert payload["isInline"] is True and payload["contentId"] == "img1"
        assert "contentBytes" not in result

    @patch("src.integrations.outlook.client.requests.put")
    @patch("src.integrations.outlook.client.requests.post")
    def test_large_file_uses_upload_session(self, post, put, client):
        post.return_value = _resp({"uploadUrl": "https://upload"})
        put.return_value = _resp({}, status=200)
        size = OutlookClient.ATTACHMENT_SIMPLE_MAX_BYTES + 10
        client.add_attachment("d1", "big.pdf", b"a" * size, "application/pdf")

        assert post.call_args[0][0].endswith("/attachments/createUploadSession")
        item = post.call_args[1]["json"]["AttachmentItem"]
        assert item == {
            "attachmentType": "file",
            "name": "big.pdf",
            "size": size,
            "isInline": False,
            "contentType": "application/pdf",
        }
        ranges = [c[1]["headers"]["Content-Range"] for c in put.call_args_list]
        assert ranges[0].startswith("bytes 0-") and ranges[-1].endswith(f"-{size - 1}/{size}")
        # The pre-authenticated upload URL must not receive the bearer token.
        assert all("Authorization" not in c[1]["headers"] for c in put.call_args_list)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TestCreateDraftAttachments:
    def test_copies_file_attachments_and_skips_items(self, service):
        svc, c = service
        c.create_draft.return_value = {"id": "new", "subject": "S", "toRecipients": []}
        c.list_attachments.return_value = [
            {"id": "a1", "name": "one.pdf", "@odata.type": "#microsoft.graph.fileAttachment"},
            {"id": "a2", "name": "logo.png", "@odata.type": "#microsoft.graph.fileAttachment"},
            {"id": "a3", "name": "Fwd", "@odata.type": "#microsoft.graph.itemAttachment"},
        ]
        c.get_attachment.side_effect = lambda msg, att: {
            "a1": {"contentBytes": base64.b64encode(b"pdf").decode(), "contentType": "x/pdf"},
            "a2": {
                "contentBytes": base64.b64encode(b"png").decode(),
                "contentType": "image/png",
                "isInline": True,
                "contentId": "logo",
            },
        }[att]

        result = svc.create_draft(
            to=["a@x.com"], subject="S", body="B", copy_attachments_from_message_id="src"
        )

        assert result["id"] == "new"
        assert result["attachments_added"] == ["one.pdf", "logo.png"]
        assert result["attachments_skipped"][0]["name"] == "Fwd"
        c.add_attachment.assert_any_call(
            "new", "one.pdf", b"pdf", content_type="x/pdf", is_inline=False, content_id=None
        )
        c.add_attachment.assert_any_call(
            "new", "logo.png", b"png", content_type="image/png", is_inline=True, content_id="logo"
        )

    def test_copy_subset_reports_unknown_ids(self, service):
        svc, c = service
        c.create_draft.return_value = {"id": "new"}
        c.list_attachments.return_value = [{"id": "a1", "name": "one.pdf"}, {"id": "a2"}]
        c.get_attachment.return_value = {"contentBytes": ""}

        result = svc.create_draft(
            to=["a@x.com"],
            subject="S",
            body="B",
            copy_attachments_from_message_id="src",
            copy_attachment_ids=["a1", "zz"],
        )

        assert result["attachments_added"] == ["one.pdf"]
        assert result["attachments_skipped"] == [
            {"name": "zz", "reason": "Attachment ID not found on message"}
        ]

    def test_local_paths_and_failures_do_not_raise(self, service, tmp_path):
        svc, c = service
        c.create_draft.return_value = {"id": "new"}
        f = tmp_path / "report.pdf"
        f.write_bytes(b"%PDF")

        result = svc.create_draft(
            to=["a@x.com"],
            subject="S",
            body="B",
            attachment_paths=[str(f), str(tmp_path / "missing.txt")],
        )

        c.add_attachment.assert_called_once_with(
            "new", "report.pdf", b"%PDF", content_type="application/pdf"
        )
        assert result["attachments_added"] == ["report.pdf"]
        assert result["attachments_skipped"][0]["name"] == "missing.txt"

    def test_no_attachments_by_default(self, service):
        svc, c = service
        c.create_draft.return_value = {"id": "new"}
        result = svc.create_draft(to=["a@x.com"], subject="S", body="B")
        assert result["attachments_added"] == []
        c.list_attachments.assert_not_called()


class TestCreateReplyDraft:
    ORIGINAL = (
        '<html><head></head><body dir="ltr"><div id="divRplyFwdMsg">'
        "<b>From:</b> Bob</div><div>Original text</div></body></html>"
    )

    def test_keeps_quoted_original_below_new_text(self, service):
        svc, c = service
        c.create_reply_draft.return_value = {
            "id": "r1",
            "body": {"contentType": "html", "content": self.ORIGINAL},
            "ccRecipients": [{"emailAddress": {"address": "carol@x.com"}}],
        }
        c.update_message.side_effect = lambda _id, fields: {"id": _id, **fields}

        result = svc.create_reply_draft(
            message_id="m1",
            mode="reply_all",
            body="Thanks <Bob>\nSee you",
            cc=["CAROL@x.com", "d@x.com"],
        )

        c.create_reply_draft.assert_called_once_with(message_id="m1", mode="reply_all")
        fields = c.update_message.call_args[0][1]
        content = fields["body"]["content"]
        assert fields["body"]["contentType"] == "HTML"
        assert content.index("Thanks &lt;Bob&gt;<br>") < content.index("Original text")
        assert content.startswith('<html><head></head><body dir="ltr"><div>Thanks')
        assert "toRecipients" not in fields  # Outlook's pre-filled recipients are kept
        assert result["ccRecipients"] == ["carol@x.com", "d@x.com"]
        assert result["mode"] == "reply_all"

    def test_forward_sets_recipients_without_body(self, service):
        svc, c = service
        c.create_reply_draft.return_value = {"id": "f1", "body": {"content": self.ORIGINAL}}
        c.update_message.side_effect = lambda _id, fields: {"id": _id, **fields}

        result = svc.create_reply_draft(message_id="m1", mode="forward", to=["z@x.com"])

        fields = c.update_message.call_args[0][1]
        assert fields == {"toRecipients": [{"emailAddress": {"address": "z@x.com"}}]}
        assert result["toRecipients"] == ["z@x.com"]

    @pytest.mark.parametrize("to", [None, []])
    def test_forward_without_recipients_creates_no_draft(self, service, to):
        svc, c = service
        with pytest.raises(ValueError, match="forward"):
            svc.create_reply_draft(message_id="m1", mode="forward", to=to)
        c.create_reply_draft.assert_not_called()

    def test_forward_does_not_duplicate_original_attachments(self, service):
        svc, c = service
        c.create_reply_draft.return_value = {"id": "f1"}
        c.update_message.side_effect = lambda _id, fields: {"id": _id, **fields}

        result = svc.create_reply_draft(
            message_id="m1",
            mode="forward",
            to=["z@x.com"],
            copy_attachments_from_message_id="m1",
            copy_attachment_ids=["a1"],
        )

        c.list_attachments.assert_not_called()
        c.add_attachment.assert_not_called()
        assert result["attachments_added"] == []
        assert "ignored" in result["note"]

    def test_reply_can_still_copy_extra_attachments(self, service):
        svc, c = service
        c.create_reply_draft.return_value = {"id": "r1"}
        c.list_attachments.return_value = [{"id": "a1", "name": "extra.pdf"}]
        c.get_attachment.return_value = {"contentBytes": ""}
        result = svc.create_reply_draft(message_id="m1", copy_attachments_from_message_id="other")
        assert result["attachments_added"] == ["extra.pdf"]
        assert "note" not in result

    def test_no_update_when_nothing_to_change(self, service):
        svc, c = service
        c.create_reply_draft.return_value = {"id": "r1"}
        svc.create_reply_draft(message_id="m1")
        c.update_message.assert_not_called()

    def test_text_draft_body(self):
        body = _prepend_to_body(
            {"contentType": "text", "content": "> original"}, "<p>Hi</p>", "html"
        )
        assert body == {"contentType": "Text", "content": "Hi\n\n> original"}


class TestGetEmailListsAttachments:
    def test_attachment_ids_exposed(self, service):
        svc, c = service
        c.get_message.return_value = {"id": "m1", "hasAttachments": True}
        c.list_attachments.return_value = [
            {
                "id": "a1",
                "name": "x.pdf",
                "size": 3,
                "contentType": "application/pdf",
                "@odata.type": "#microsoft.graph.fileAttachment",
            }
        ]
        msg = svc.get_email("m1")
        assert msg["attachments"] == [
            {
                "id": "a1",
                "name": "x.pdf",
                "contentType": "application/pdf",
                "size": 3,
                "isInline": False,
                "type": "fileAttachment",
            }
        ]

    def test_listing_failure_is_not_fatal(self, service):
        svc, c = service
        c.get_message.return_value = {"id": "m1", "hasAttachments": True}
        c.list_attachments.side_effect = RuntimeError("boom")
        assert "attachments" not in svc.get_email("m1")


# ---------------------------------------------------------------------------
# Tool wiring and migration
# ---------------------------------------------------------------------------


def test_request_models_validate():
    req = CreateReplyDraftRequest.model_validate({"message_id": "m1"})
    assert req.mode == "reply" and req.body == ""
    with pytest.raises(Exception):
        CreateReplyDraftRequest.model_validate({"message_id": "m1", "mode": "bounce"})
    for bad_to in (None, []):
        with pytest.raises(Exception, match="forward"):
            CreateReplyDraftRequest.model_validate(
                {"message_id": "m1", "mode": "forward", "to": bad_to}
            )
    CreateReplyDraftRequest.model_validate(
        {"message_id": "m1", "mode": "forward", "to": ["a@x.com"]}
    )
    assert (
        CreateDraftRequest.model_validate(
            {"to": ["a@x.com"], "subject": "s", "body": "b"}
        ).copy_attachments_from_message_id
        is None
    )


def test_tools_registered_with_attachment_params():
    from src.core.tools.definitions import initialize_all_tools

    initialize_all_tools()
    registry = get_tool_registry()
    draft = registry.get("outlook_create_draft").schema.parameters["properties"]
    assert {"attachment_paths", "copy_attachments_from_message_id"} <= set(draft)
    reply = registry.get("outlook_create_reply_draft").schema.parameters["properties"]
    assert reply["mode"]["enum"] == ["reply", "reply_all", "forward"]


def test_migration_adds_tool_and_guidance_idempotently():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE schema_migrations (version TEXT PRIMARY KEY);
        CREATE TABLE agent_definitions (
            name TEXT PRIMARY KEY, tools TEXT, backstory TEXT, updated_at TEXT
        );
        """)
    conn.execute(
        "INSERT INTO agent_definitions VALUES ('communication', ?, ?, NULL)",
        (
            json.dumps(["outlook_send_email", "outlook_create_draft"]),
            "SENDING:\n- Create draft: USE google_create_draft or outlook_create_draft\n- Next",
        ),
    )
    sql = MIGRATION.read_text()
    conn.executescript(sql)
    conn.executescript(sql)

    tools, backstory = conn.execute(
        "SELECT tools, backstory FROM agent_definitions WHERE name='communication'"
    ).fetchone()
    assert json.loads(tools).count("outlook_create_reply_draft") == 1
    assert backstory.count("USE outlook_create_reply_draft") == 1
    assert "copy_attachments_from_message_id" in backstory
    assert backstory.endswith("- Next")
