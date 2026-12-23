-- Registry changes only. The optional record backfill has a separate owner.
INSERT INTO core.link_type (slug) VALUES ('uses-skill'), ('started-from'), ('participant')
ON CONFLICT (slug) DO NOTHING;
INSERT INTO core.link_type (slug, inverse, acyclic)
VALUES ('blocked-by', NULL, false), ('blocks', 'blocked-by', false)
ON CONFLICT (slug) DO NOTHING;

-- Keep the existing record and piece codes on a copied installation.
INSERT INTO core.type(slug,code,module,history) VALUES
 ('todo','td','todo',true), ('todo_comment','tdc','todo',false),
 ('alert','al','alert',false), ('skill','sk','skill',false)
ON CONFLICT(slug) DO NOTHING;
UPDATE core.type SET history = true WHERE slug IN ('todo','conv');
UPDATE core.type SET history = false WHERE slug IN ('todo_comment','conv_turn');
UPDATE core.type SET derive = '{}' WHERE slug = 'alert';
