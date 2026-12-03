-- Migration: 066_operational_lessons_no_soul
-- The Operational Lessons Consolidation job (063/064) let the model label a memory line
-- agent_name "soul" to drop it as a "duplicate of the soul prompt". Nothing checked that
-- claim, so tool lessons were deleted from memory under the soul label and never reached
-- an agent backstory. The soul prompt is personality only: it is not an agent and never
-- receives operational lessons.
--
-- - The decide prompt no longer offers "soul"; every tool lesson goes to the agent that
--   owns its tools (the relocate tool now rejects "soul" and, without an addition, appends
--   the memory line itself instead of just deleting it).
-- - The system agent's note about the job is updated to match.
-- - The Nightly Soul Update may only write tone/style/personality: its analysis step gets
--   no tools and its write step only the two soul tools it needs.

UPDATE cron_jobs
SET steps = json_set(
        steps,
        '$[0].description', 'Read memory and agent backstories/tools (skips when unchanged)',
        '$[1].prompt_template', 'You are consolidating operational memory. Below are the memory lines (items) and every enabled agent with its backstory and assigned tools.

Goal: operational lessons (how to use a tool, quirks, required parameters, workarounds) belong in the backstory of the agent that owns the tools, not in the always-loaded memory prompt.

Find memory lines that can be moved out of memory:
1. A line is a lesson about tools that are ALL assigned to one single agent -> move it to THAT agent (agent_name = the agent name, related_tools = those exact tool names). Give a concise imperative backstory_addition that is not longer than the memory line. If the backstory already says the same thing, give no backstory_addition: the line is then appended as is unless the backstory already contains it.
2. A line duplicates (or is fully contained in) another memory line -> use agent_name "memory", copy the redundant line as memory_excerpt, no backstory_addition. Keep the more complete line.

The soul prompt is personality only. It is NOT an agent and NEVER receives or absorbs operational lessons: never use agent_name "soul".
Keep in memory: user identity, IDs, contacts, preferences, anything general, ambiguous, or spanning tools of different agents.
Rules: copy memory_excerpt EXACTLY from an item; related_tools must be exact tool names from that agent''s tool list; a backstory_addition must not repeat the backstory or restate a tool description; never rewrite existing backstory text.

At most 25 moves are applied per run, so list the most valuable first.
If nothing qualifies, respond with exactly NO_CONSOLIDATION_NEEDED.
Otherwise respond with ONLY a JSON list: [{"agent_name": "...", "memory_excerpt": "...", "related_tools": ["..."], "backstory_addition": "... or null"}]

Do NOT call any tool. Answer with text only: the JSON list or NO_CONSOLIDATION_NEEDED.'
    ),
    description = 'Every 5 days: moves tool-specific lessons from the memory prompt into the end of the backstory of the agent that owns the tools, and removes duplicate memory lines. Never writes to the soul prompt. Skipped automatically when memory, soul and agents are unchanged.',
    updated_at = CURRENT_TIMESTAMP
WHERE job_id = 'cron-system-operational-lessons'
  AND steps IS NOT NULL;

UPDATE agent_definitions
SET backstory = replace(
        backstory,
        '- system_get_consolidation_context returns memory, soul and each agent''s backstory and tools. system_relocate_memory_facts moves a memory fact to the END of the backstory of the agent that owns ALL the tools the fact concerns (or just drops it if the backstory already says it). General, user-identity or cross-agent facts stay in memory. Never rewrite existing backstory text.',
        '- system_get_consolidation_context returns memory and each agent''s backstory and tools. system_relocate_memory_facts moves a memory fact to the END of the backstory of the agent that owns ALL the tools the fact concerns. The soul prompt is personality only: never put operational lessons there. General, user-identity or cross-agent facts stay in memory. Never rewrite existing backstory text.'
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE name = 'system'
  AND backstory LIKE '%returns memory, soul and each agent%';

-- Nightly Soul Update: index 2 = analyse style, index 3 = write soul.
UPDATE cron_jobs
SET steps = json_set(
        steps,
        '$[2].allowed_tools', json('[]'),
        '$[2].prompt_template', json_extract(steps, '$[2].prompt_template') || '

The soul prompt holds ONLY tone, style and personality. Never output operational lessons, tool usage rules, IDs, contacts or other facts: those belong in memory or in agent backstories. Do NOT call any tool.',
        '$[3].allowed_tools', json('["system_get_prompt", "system_update_soul_prompt"]')
    ),
    updated_at = CURRENT_TIMESTAMP
WHERE job_id = 'cron-system-soul'
  AND steps IS NOT NULL
  AND json_array_length(steps) >= 4
  AND steps NOT LIKE '%allowed_tools%';

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('066_operational_lessons_no_soul');
