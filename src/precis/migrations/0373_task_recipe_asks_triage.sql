-- 0373_task_recipe_asks_triage.sql
-- gr813741: attribute the asks worker's per-todo verdict calls to code.triage.
-- The worker has no factory lane. A verdict can close or reroute a todo,
-- so it carries medium consequence.
INSERT INTO task_recipes (source, task_kind, lane_class, consequence, classify) VALUES
    ('asks_triage:tick', 'code.triage', 'none', 'medium', false)
ON CONFLICT (source) DO NOTHING;
