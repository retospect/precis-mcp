-- 0388_kimi_quota_pools.sql
--
-- Kimi Code plan quota pools: rolling 5-hour window plus monthly total,
-- both percent-reported (populated by KimiProbe via coding/v1/usages or
-- the kimi CLI /status fallback).
--
-- 0280 seeded only llm:kimi:monthly with unit='tokens' and reset_rule=NULL.
-- Seed llm:kimi:5h (percent, rolling:18000), promote llm:kimi:monthly to
-- percent + rolling:2592000 (30d approximation) when no token usage has
-- been recorded yet, and order kimi's account pools 5h first.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

INSERT INTO external_rate_limits (
    provider, capacity, refill_per_sec, tokens, daily_cap, "class", unit,
    reset_rule, limit_reported
) VALUES
    ('llm:kimi:5h', 1, 1.0, 1, NULL, 'llm-api', 'percent',
     'rolling:18000', NULL)
ON CONFLICT (provider) DO NOTHING;

UPDATE external_rate_limits
SET unit = 'percent'
WHERE provider = 'llm:kimi:monthly'
  AND unit = 'tokens'
  AND used_reported IS NULL;

UPDATE external_rate_limits
SET reset_rule = 'rolling:2592000'
WHERE provider = 'llm:kimi:monthly'
  AND reset_rule IS NULL;

UPDATE llm_account
SET pools = ARRAY['llm:kimi:5h', 'llm:kimi:monthly']
    || array_remove(array_remove(pools, 'llm:kimi:5h'), 'llm:kimi:monthly')
WHERE name = 'kimi'
  AND pools[1:2] IS DISTINCT FROM ARRAY['llm:kimi:5h', 'llm:kimi:monthly'];

COMMIT;

-- End of 0388_kimi_quota_pools.sql
