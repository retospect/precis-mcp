-- 0382_memory_retirement_trigger_execute.sql
--
-- Close the PUBLIC EXECUTE hole on queue_memory_retirement (gr523021's
-- ratchet, tests/test_vault_execute_grants.py). 0380 created it SECURITY
-- DEFINER and kept the default PUBLIC grant, so every connect-capable role
-- — agent_ro included — held EXECUTE on a definer function. A direct call
-- errors out (the function returns trigger), but the ratchet pins zero
-- definer + PUBLIC surface: revoke it.
--
-- Retirement enqueueing is unaffected: EXECUTE on the trigger function is
-- not checked when the refs trigger fires (verified on pg16 — a role with
-- no grant on the function still queues on retired_at UPDATE). The agent_rw
-- grant mirrors 0257's treatment of the sibling trigger function
-- refs_retire_event_trail; the pg_roles-guarded DO block follows 0257
-- because agent_rw is provisioned out-of-tree (ansible) and absent on a
-- fresh dev/test DB.
--
-- Forward-only (ADR 0005). Idempotent (REVOKE/GRANT are).

BEGIN;

REVOKE EXECUTE ON FUNCTION public.queue_memory_retirement() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_rw') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION
            public.queue_memory_retirement()
            TO agent_rw';
    END IF;
END
$$;

COMMIT;
