-- 0379_email_account_owner.sql
--
-- A mailbox is personal (gr690227, me690001): email_account gains an owner,
-- the web user (web_users.id; login/abbrev are display only), and the
-- mailbox password moves into that user's vault scope user/<id>/email/<acct>
-- (class 'user', 0285). Until `precis email migrate --owner <login>` runs, legacy
-- rows keep owner_id NULL and secret_name email.<acct>.password; a NULL
-- owner resolves no secret (fail closed).
--
-- ON DELETE SET NULL: removing the user orphans the row instead of deleting
-- it; the store disables the user's rows in the same transaction and the
-- CLI deletes the vault scope, so an orphan is never enabled.
--
-- vault._class_check: the user class revealed only to precis_ingress (the
-- web daemon). mail_poll / inject_scan workers act for the account's owner,
-- so precis_system members may also reveal a user/<id>/ name -- still only
-- with the p_user_id the caller passes matching the name.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

ALTER TABLE email_account ADD COLUMN IF NOT EXISTS owner_id bigint;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'email_account_owner_id_fkey'
                      AND conrelid = 'email_account'::regclass) THEN
        ALTER TABLE email_account
            ADD CONSTRAINT email_account_owner_id_fkey
            FOREIGN KEY (owner_id) REFERENCES web_users (id)
            ON DELETE SET NULL NOT VALID;
    END IF;
    ALTER TABLE email_account VALIDATE CONSTRAINT email_account_owner_id_fkey;
END
$$;

-- squawk-ignore require-concurrent-index-creation
-- (tiny table; a user delete's SET NULL must not seq-scan it)
CREATE INDEX IF NOT EXISTS email_account_owner_id_idx ON email_account (owner_id);

COMMENT ON COLUMN email_account.owner_id IS
    'web_users.id of the mailbox owner; its password lives at vault name '
    'user/<owner_id>/email/<account>. NULL = unmigrated legacy row.';

CREATE OR REPLACE FUNCTION vault._class_check(p_name text, p_class text,
                                              p_user_id bigint)
    RETURNS void
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path = vault, public, pg_temp AS $$
DECLARE
    gates text[];
    ok    boolean := false;
    g     text;
BEGIN
    gates := CASE p_class WHEN 'infra' THEN ARRAY['precis_system']
                          WHEN 'api'   THEN ARRAY['agent_rw']
                          WHEN 'user'  THEN ARRAY['precis_ingress', 'precis_system']
            END;
    IF gates IS NULL THEN
        RAISE EXCEPTION 'vault: "%" has unknown class %', p_name, p_class;
    END IF;
    -- A gate role absent on this install (single-login setups, the test
    -- template) passes: there is no tier to enforce.
    ok := NOT EXISTS (SELECT 1 FROM unnest(gates) AS r WHERE to_regrole(r) IS NOT NULL);
    FOREACH g IN ARRAY gates LOOP
        IF to_regrole(g) IS NOT NULL AND pg_has_role(session_user, g, 'MEMBER') THEN
            ok := true;
        END IF;
    END LOOP;
    IF NOT ok THEN
        RAISE EXCEPTION 'vault: role "%" is not allowed to reveal "%" (class %)',
            session_user, p_name, p_class
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF p_class = 'user'
       AND (p_user_id IS NULL OR p_name NOT LIKE 'user/' || p_user_id || '/%') THEN
        RAISE EXCEPTION 'vault: "%" is not a secret of user %', p_name,
            coalesce(p_user_id::text, '(none)')
            USING ERRCODE = 'insufficient_privilege';
    END IF;
END
$$;

COMMIT;
