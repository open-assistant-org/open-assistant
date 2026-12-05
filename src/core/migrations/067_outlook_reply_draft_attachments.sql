-- Migration: 067_outlook_reply_draft_attachments
-- Issue #67: Outlook drafts could not carry attachments, and replies lost the original email.
--   * Adds outlook_create_reply_draft to the communication agent.
--   * Tells the agent how to attach files / replicate a draft and how to reply in Outlook.
-- Idempotent: only appends the tool if missing; the backstory edit is a no-op once applied.

UPDATE agent_definitions
SET
    tools = (
        SELECT json_group_array(value) FROM (
            SELECT value FROM json_each(agent_definitions.tools)
            UNION ALL
            SELECT value FROM json_each('["outlook_create_reply_draft"]')
            WHERE value NOT IN (SELECT value FROM json_each(agent_definitions.tools))
        )
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'communication'
  AND tools LIKE '%outlook_create_draft%'
  AND tools NOT LIKE '%outlook_create_reply_draft%';

UPDATE agent_definitions
SET
    backstory = replace(
        backstory,
        '- Create draft: USE google_create_draft or outlook_create_draft',
        '- Create draft: USE google_create_draft or outlook_create_draft
  - Outlook draft attachments: pass attachment_paths (local files) and/or copy_attachments_from_message_id (copies the files of another email or draft)
  - To replicate an Outlook draft for other recipients: USE outlook_get_email on it, then outlook_create_draft with its subject/body and copy_attachments_from_message_id set to its ID
- Reply to / forward an Outlook email as a draft: USE outlook_create_reply_draft (mode reply, reply_all or forward; keeps the original email quoted below your text; forward needs ''to'' and already keeps the original attachments, so do not copy them again)'
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'communication'
  AND backstory NOT LIKE '%outlook_create_reply_draft%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('067_outlook_reply_draft_attachments');
