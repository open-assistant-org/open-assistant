-- Migration: 067_team_channel_tools
-- Managed instances can post to the platform team channel and mention a teammate
-- (notify_owner channel='team', list_team_members). Teach the communication agent.

UPDATE agent_definitions
SET
    tools = json_insert(tools, '$[#]', 'list_team_members'),
    intent_keywords = REPLACE(
        intent_keywords,
        '"message me"]',
        '"message me", "team", "teammate", "mention", "tag"]'
    ),
    backstory = REPLACE(
        backstory,
        '  - The tool will inform you if the chosen channel is not enabled or not configured.',
        '  - The tool will inform you if the chosen channel is not enabled or not configured.
- Post to the team / tag a teammate (managed workspaces): USE notify_owner with channel=''team''.
  - It posts to the team channel everyone in the workspace reads, and is the default when WhatsApp and Slack are off.
  - To tag one teammate: first USE list_team_members, then notify_owner with mention set to that person''s email. A mention reaches a single person.'
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'communication'
  AND tools NOT LIKE '%list_team_members%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('067_team_channel_tools');
