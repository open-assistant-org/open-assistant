-- Migration: 064_operational_lessons_tool_guard
-- The Operational Lessons Consolidation job (063) ran its LLM steps with the whole
-- `system` toolset, including system_update_memory_prompt. The model could rewrite the
-- shared memory prompt directly instead of moving facts to agent backstories through the
-- guarded system_relocate_memory_facts tool.
--
-- Step 2 (decide) now gets NO tools (allowed_tools = []) and step 3 (apply) is a direct
-- tool call that receives the step-2 answer as `moves` (variable_as_param), without an
-- LLM. Guarded so it only touches a job that still has the old steps.

UPDATE cron_jobs
SET steps = json_set(
        steps,
        '$[1].allowed_tools', json('[]'),
        '$[1].prompt_template', json_extract(steps, '$[1].prompt_template') || '

Do NOT call any tool. Answer with text only: the JSON list or NO_CONSOLIDATION_NEEDED.',
        '$[2].variable_as_param', 'moves',
        '$[2].description', 'Apply the moves with the guarded relocate tool (no LLM)'
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE job_id = 'cron-system-operational-lessons'
  AND steps IS NOT NULL
  AND steps NOT LIKE '%allowed_tools%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('064_operational_lessons_tool_guard');
