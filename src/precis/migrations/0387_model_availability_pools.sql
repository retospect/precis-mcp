-- 0387_model_availability_pools.sql
--
-- me8892385 slice 1 (ledger section me8892395): pool rows for the
-- per-host quota probes (precis.workers.job_types.quota_probe).
--
-- Antigravity: four observation-only percent pools, one per stable
-- `agy usage --json` bucket id (gemini-weekly, gemini-5h, 3p-weekly,
-- 3p-5h). They are NOT attached to any llm_account row: account pools
-- read as account-wide (decide._build_offerings, plans.lanes.derive_lanes,
-- lane_out.pools_out), so an exhausted Gemini bucket would block the AGY
-- Claude models until a per-offering pool resolver exists.
--
-- Codex: 0280 seeded only llm:codex:weekly, with a NULL reset rule, and
-- record_pool_report never inserts rows, so the probe's 5h window had no
-- pool to land in. Seed llm:codex:5h, give the weekly pool its rolling
-- rule, and order the codex account's pools 5h first:
-- run_slice._lane_pool_key takes the first pool for a refusal that names
-- no week (a 5-hour refusal must not park the weekly pool).
--
-- Same rate-less carrier shape as the 0280/0281 seeds so
-- rate_limit.acquire/park/_record_refusal keep working unchanged.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

INSERT INTO external_rate_limits (
    provider, capacity, refill_per_sec, tokens, daily_cap, "class", unit,
    reset_rule, limit_reported
) VALUES
    ('llm:agy:geminiweekly', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:604800', NULL),
    ('llm:agy:gemini5h', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:18000', NULL),
    ('llm:agy:3pweekly', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:604800', NULL),
    ('llm:agy:3p5h', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:18000', NULL),
    ('llm:codex:5h', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:18000', NULL),
    -- Park-only per-model gate for Claude Fable (refusal-parked only;
    -- NOT attached to claude-sub's account-wide pools so Opus/Sonnet stay open).
    ('llm:claude-sub:fable', 1, 1.0, 1, NULL, 'llm-api', NULL,
     NULL, NULL)
ON CONFLICT (provider) DO NOTHING;

UPDATE external_rate_limits SET reset_rule = 'rolling:604800'
WHERE provider = 'llm:codex:weekly' AND reset_rule IS NULL;

-- 5h, then weekly, then every other pool in its existing order.
UPDATE llm_account
SET pools = ARRAY['llm:codex:5h', 'llm:codex:weekly']
    || array_remove(array_remove(pools, 'llm:codex:5h'), 'llm:codex:weekly')
WHERE name = 'codex'
  AND pools[1:2] IS DISTINCT FROM ARRAY['llm:codex:5h', 'llm:codex:weekly'];

COMMIT;

-- End of 0387_model_availability_pools.sql
