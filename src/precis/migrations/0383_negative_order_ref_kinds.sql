-- 0383_negative_order_ref_kinds.sql
-- Destinations for the negative-order chunk backfill (gr833861).
-- The operator runs the data backfill separately from schema deployment.
INSERT INTO kinds (slug, title, description) VALUES
    ('note', 'Authored note', 'Authored text from a paper note, linked to its paper'),
    ('derived', 'Derived text', 'Generated text from a search card, linked to its source ref')
ON CONFLICT (slug) DO NOTHING;
