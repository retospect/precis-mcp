-- Existing missing derived artifacts are queued separately by the operator.
UPDATE core.type SET derive=ARRAY['vector','summary','summary_vector@summary']
WHERE slug IN ('memory','todo');
