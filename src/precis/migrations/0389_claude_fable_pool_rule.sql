-- 0389_claude_fable_pool_rule.sql
--
-- Give llm:claude-sub:fable its percent unit and 7-day rolling reset rule so
-- quota_check readings harvested from Anthropic's rate_limit_event
-- (unifiedWindows.seven_day_overage_included / usageScopes) score with full
-- time-remaining and urgency pacing alongside llm:claude-sub:7d.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

UPDATE external_rate_limits
SET unit = COALESCE(unit, 'percent'),
    reset_rule = COALESCE(reset_rule, 'rolling:604800')
WHERE provider = 'llm:claude-sub:fable'
  AND (unit IS NULL OR reset_rule IS NULL);

COMMIT;

-- End of 0389_claude_fable_pool_rule.sql
