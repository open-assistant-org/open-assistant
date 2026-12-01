-- Migration: 065_sharepoint_tools
-- Adds SharePoint document library tools to agent definitions.
-- Idempotent: only appends tools/keywords that are not already present.

-- file_handler: full read/write set + discovery
UPDATE agent_definitions
SET
    tools = (
        SELECT json_group_array(value) FROM (
            SELECT value FROM json_each(agent_definitions.tools)
            UNION ALL
            SELECT value FROM json_each('["sharepoint_search_sites","sharepoint_list_libraries","sharepoint_list_files","sharepoint_search_files","sharepoint_read_file","sharepoint_upload_file","sharepoint_create_folder","sharepoint_move_file","sharepoint_delete_file"]')
            WHERE value NOT IN (SELECT value FROM json_each(agent_definitions.tools))
        )
    ),
    intent_keywords = (
        SELECT json_group_array(value) FROM (
            SELECT value FROM json_each(agent_definitions.intent_keywords)
            UNION ALL
            SELECT value FROM json_each('["sharepoint","site","document library","teams files"]')
            WHERE value NOT IN (SELECT value FROM json_each(agent_definitions.intent_keywords))
        )
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'file_handler'
  AND tools NOT LIKE '%sharepoint_list_files%';

-- research: read-only tools
UPDATE agent_definitions
SET
    tools = (
        SELECT json_group_array(value) FROM (
            SELECT value FROM json_each(agent_definitions.tools)
            UNION ALL
            SELECT value FROM json_each('["sharepoint_search_sites","sharepoint_list_libraries","sharepoint_list_files","sharepoint_search_files","sharepoint_read_file"]')
            WHERE value NOT IN (SELECT value FROM json_each(agent_definitions.tools))
        )
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'research'
  AND tools NOT LIKE '%sharepoint_list_files%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('065_sharepoint_tools');
