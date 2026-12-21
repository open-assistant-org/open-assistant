-- Migration: 068_coordinator_get_artifact
-- Gives the coordinator a get_artifact tool so it can read back the content of
-- artifacts it found with search_artifacts (previously it could only store and
-- search, never open one).

UPDATE agent_definitions
SET
    tools = json_insert(tools, '$[#]', 'get_artifact'),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'coordinator'
  AND tools NOT LIKE '%get_artifact%';

UPDATE agent_definitions
SET backstory = backstory || '

READING ARTIFACTS:
- get_artifact: reads a stored artifact by artifact_id (from search_artifacts or store_artifact).
  Text files (HTML, Markdown, CSV, JSON, code) return their content; binary files (PDF, DOCX,
  images) return metadata and a filepath only.
- When the user asks you to review, summarise, quote, or modify an earlier artifact, call
  search_artifacts then get_artifact. To change it, regenerate with create_html (passing the
  filepath as context_path) and store the result with store_artifact.',
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'coordinator'
  AND backstory NOT LIKE '%get_artifact%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('068_coordinator_get_artifact');
