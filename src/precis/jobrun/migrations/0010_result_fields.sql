SELECT core.type_put(t.slug, t.code, t.module, t.history, t.purge, t.summary, t.retired_after,
    '{"kind": {}, "anchor_key": {}, "input_digest": {}, "result_digest": {}}'::jsonb,
    t.derive, t.parents)
FROM core.type AS t WHERE t.slug = 'job_result';
