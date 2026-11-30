-- Migration: 063_operational_lessons
-- Adds the "Operational Lessons Consolidation" system job (every 5 days).
-- It moves tool-specific facts out of the always-loaded memory prompt into the END
-- of the backstory of the agent that owns the related tools, and drops duplicates.
-- The first step is a free read that skips the whole run (zero LLM calls) when
-- memory, soul and agents are unchanged since the last run.

UPDATE agent_definitions
SET
    tools = json_insert(
        json_insert(tools, '$[#]', 'system_get_consolidation_context'),
        '$[#]', 'system_relocate_memory_facts'
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'system'
  AND tools NOT LIKE '%system_get_consolidation_context%';

UPDATE agent_definitions
SET backstory = backstory || '

OPERATIONAL LESSONS:
- system_get_consolidation_context returns memory, soul and each agent''s backstory and tools. system_relocate_memory_facts moves a memory fact to the END of the backstory of the agent that owns ALL the tools the fact concerns (or just drops it if the backstory already says it). General, user-identity or cross-agent facts stay in memory. Never rewrite existing backstory text.',
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'system'
  AND backstory NOT LIKE '%OPERATIONAL LESSONS%';

INSERT OR IGNORE INTO cron_jobs
    (job_id, name, description, cron_expression, job_type, prompt, enabled, steps, required_skills, created_at, updated_at)
VALUES (
    'cron-system-operational-lessons',
    'Operational Lessons Consolidation',
    'Every 5 days: moves tool-specific facts from the memory prompt into the end of the owning agent''s backstory and removes duplicates. Skipped automatically when memory, soul and agents are unchanged.',
    '17 4 */5 * *',
    'prompt',
    'Run system_get_consolidation_context, then move tool-specific memory facts into agent backstories with system_relocate_memory_facts.',
    1,
    json_array(
        json_object(
            'order',                     1,
            'description',               'Read memory, soul and agent backstories/tools (skips when unchanged)',
            'tool_name',                 'system_get_consolidation_context',
            'stores_as',                 'context',
            'skip_remaining_if_empty',   json('true')
        ),
        json_object(
            'order',           2,
            'description',     'Decide which memory facts belong in an agent backstory',
            'prompt_template', 'You are consolidating operational memory. Below are the memory lines (items), the soul prompt, and every enabled agent with its backstory and assigned tools.

Find memory lines that can be moved out of memory:
1. A line concerns ONLY tools that are ALL assigned to one single agent -> move it to that agent. If the agent backstory already conveys the same information, give no backstory_addition (the line is simply removed from memory). Otherwise give a concise imperative backstory_addition.
2. A line only repeats what the soul prompt says -> use agent_name "soul" and no backstory_addition.
3. A line duplicates (or is fully contained in) another memory line -> use agent_name "memory", copy the redundant line as memory_excerpt, no backstory_addition. Keep the more complete line.
The goal is NO duplicated information anywhere and fewer tokens in the always-loaded memory prompt. A backstory_addition must be shorter than or equal to the memory line it replaces, must not repeat anything already in that backstory, and must not restate what a tool description already says.
Keep in memory: user identity, IDs, contacts, preferences, anything general, ambiguous, or spanning tools of different agents.
Rules: copy memory_excerpt EXACTLY from an item; related_tools must be exact tool names; never rewrite existing backstory text.

At most 25 moves are applied per run, so list the most valuable first.
If nothing qualifies, respond with exactly NO_CONSOLIDATION_NEEDED.
Otherwise respond with ONLY a JSON list: [{"agent_name": "...", "memory_excerpt": "...", "related_tools": ["..."], "backstory_addition": "... or null"}]',
            'uses_variable',   'context',
            'stores_as',       'moves',
            'skip_remaining_if_output_contains', 'NO_CONSOLIDATION_NEEDED'
        ),
        json_object(
            'order',         3,
            'description',   'Apply the moves: pass the JSON list as the moves argument',
            'tool_name',     'system_relocate_memory_facts',
            'uses_variable', 'moves'
        )
    ),
    json_array('system'),
    CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP
);

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('063_operational_lessons');
