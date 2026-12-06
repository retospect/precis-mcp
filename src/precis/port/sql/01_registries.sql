-- Copy registries without invoking content writers or producing events/work.
LOCK TABLE public.refs, public.chunks, public.actors, public.kinds,
    public.chunk_kinds, public.relations, public.embedders, public.providers,
    public.revisions, public.reviews, public.ref_events, public.chunk_events,
    public.links, public.ref_tags, public.chunk_tags, public.chunk_corrections,
    public.summarizers, public.chunk_summaries, public.tags, public.tag_embeddings IN SHARE MODE;
CREATE TABLE port.registry_kept (
    registry text NOT NULL, slug text NOT NULL, columns text[] NOT NULL,
    PRIMARY KEY (registry, slug)
);
-- Compare complete defaulted definitions before inserting absent keys.
CREATE FUNCTION port.keep_registry(registry regclass, key_column text, wanted regclass)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('INSERT INTO port.registry_kept
        SELECT %L, w.%I, ARRAY(SELECT f.key FROM jsonb_each(to_jsonb(w)) f
            WHERE f.value IS DISTINCT FROM to_jsonb(k)->f.key ORDER BY f.key)
        FROM %s w JOIN %s k USING (%I) WHERE to_jsonb(w) <> to_jsonb(k)',
        registry::text, key_column, wanted, registry, key_column);
    EXECUTE format('INSERT INTO %s SELECT * FROM %s ON CONFLICT (%I) DO NOTHING',
        registry, wanted, key_column);
END;
$$;
CREATE TEMP TABLE port_actor (LIKE core.actor INCLUDING DEFAULTS) ON COMMIT DROP;
CREATE TEMP TABLE port_provider (LIKE core.provider INCLUDING DEFAULTS) ON COMMIT DROP;
CREATE TEMP TABLE port_type (LIKE core.type INCLUDING DEFAULTS) ON COMMIT DROP;
CREATE TEMP TABLE port_link_type (LIKE core.link_type INCLUDING DEFAULTS) ON COMMIT DROP;
CREATE TEMP TABLE port_embedder (LIKE core.embedder INCLUDING DEFAULTS) ON COMMIT DROP;

-- Module namespace records, work and events predate the copy and stay intact.
CREATE TABLE port.initial_record AS SELECT id FROM core.record;
ALTER TABLE port.initial_record ADD PRIMARY KEY(id);
CREATE TABLE port.initial_work AS TABLE core.work;
CREATE TABLE port.initial_event AS TABLE core.event;
CREATE VIEW port.copied_record AS SELECT * FROM core.record r
WHERE NOT EXISTS (SELECT 1 FROM port.initial_record i WHERE i.id = r.id);
CREATE VIEW port.new_work AS TABLE core.work EXCEPT TABLE port.initial_work;
CREATE VIEW port.new_event AS TABLE core.event EXCEPT TABLE port.initial_event;

-- One ordered decision per thing, shared by every dependent copy and by
-- the read-only preflight. The source remains the archive for every cut.
CREATE TABLE port.left_out AS
-- port:planned-things
SELECT ref_id, kind, reason FROM (
    SELECT ref_id, kind, CASE
        WHEN kind = 'job' THEN 'job'
        WHEN kind = 'agentlog' THEN 'agentlog'
        WHEN retired_at IS NOT NULL THEN 'retired'
        WHEN meta IS NOT NULL AND jsonb_typeof(meta) <> 'object' THEN 'metadata'
    END AS reason FROM public.refs
) classified WHERE reason IS NOT NULL;
-- port:end-planned-things
ALTER TABLE port.left_out ADD PRIMARY KEY(ref_id);
CREATE VIEW port.thing_source AS
SELECT r.* FROM public.refs r LEFT JOIN port.left_out x USING(ref_id) WHERE x.ref_id IS NULL;
CREATE VIEW port.priority_source AS
SELECT * FROM port.thing_source WHERE kind IN ('todo', 'gripe', 'quest') AND prio IS NOT NULL;

-- Patterns match the full stored name, including OPEN/FLAG. Keeping that
-- sentinel makes the OPEN-only rules exact even for a FLAG spelling alike.
CREATE TABLE port.tag_cut(pattern text PRIMARY KEY, reason text NOT NULL);
INSERT INTO port.tag_cut(pattern, reason) VALUES
    ('^(?!OPEN:|FLAG:)[^:]*ATTEMPT:', 'attempt'),
    ('^OPEN:attempt:', 'attempt'),
    ('^OPEN:child-failed:', 'child-failed'),
    -- "A worker has looked at this record" marks: the value tag beside a
    -- CASCADE mark already says so, and a sweep position is state, not a tag.
    ('^(?!OPEN:|FLAG:)[^:]*CASCADE:', 'marker'),
    ('^(BIBMARK|CHASETRIG):', 'marker'),
    -- One-off names: a tag that names one plan, topic, interest or cluster.
    ('^OPEN:(plan|topic|interest|cluster):', 'one-off'),
    -- A tag does not carry the id of a record, a job or a commit: a relation
    -- to a record is a link.
    ('^OPEN:(quest|release-main|rescue-sig|release-review-wait):', 'id'),
    ('^OPEN:discovered-via:cite:', 'id');
-- A name splits at its first colon into namespace and tag. Real data holds a
-- namespace with an empty tag part ("thread:" on live memories): it becomes
-- "<namespace>:unnamed". A name with nothing before its first colon (":") has
-- no place in the new layout: NULL here, left out, and the tag step checks
-- that nothing carried it.
CREATE FUNCTION port.tag_full_name(namespace text, value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN n = '' OR strpos(n, ':') = 1 THEN NULL
                WHEN strpos(n, ':') = length(n) THEN n || 'unnamed' ELSE n END
    FROM (SELECT CASE WHEN namespace IN ('OPEN', 'FLAG') THEN value
                      ELSE namespace || ':' || value END) AS s(n)
$$;
CREATE VIEW port.tag_candidate AS
SELECT 'tag'::text AS source, t.tag_id AS old_id,
    port.tag_full_name(namespace, value) COLLATE "C" AS name,
    namespace || ':' || value AS stored_name, created_at FROM public.tags t
UNION ALL
SELECT 'embedding', NULL::bigint, port.tag_full_name(namespace, value), namespace || ':' || value,
    embedded_at FROM public.tag_embeddings
UNION ALL
SELECT 'priority', NULL::bigint, 'PRIO:' || prio, 'PRIO:' || prio, min(created_at)
FROM port.priority_source GROUP BY prio;

CREATE TABLE port.type_map (
    source text NOT NULL,
    old_type text NOT NULL,
    new_type text NOT NULL REFERENCES core.type(slug),
    PRIMARY KEY (source, old_type)
);
CREATE TABLE port.piece (
    old_id bigint PRIMARY KEY,
    new_id bigint,
    destination text NOT NULL CHECK (destination IN ('record', 'folded', 'summary', 'skipped', 'alias'))
);
CREATE INDEX piece_new_id_idx ON port.piece(new_id);

CREATE FUNCTION port.identity(stamp jsonb)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_typeof(stamp) = 'string' THEN nullif(btrim(stamp #>> '{}'), '')
        WHEN jsonb_typeof(stamp) = 'object' THEN coalesce(
            CASE WHEN stamp->>'human_via' = 'direct' THEN nullif(btrim(stamp->>'human'), '') END,
            nullif(btrim(stamp->>'actor'), ''), nullif(btrim(stamp->>'principal'), ''),
            nullif(btrim(stamp->>'human'), ''), nullif(btrim(stamp->>'source'), ''),
            nullif(btrim(stamp->>'model'), '')) END
$$;
CREATE FUNCTION port.author(meta jsonb, set_by text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(port.identity(meta->'authored_by'),
                    port.identity(meta->'filed_by'), port.identity(meta->'writer'),
                    port.identity(meta->'actor'),
                    nullif(btrim(set_by), ''), 'unknown')
$$;

CREATE FUNCTION port.code(prefix text, number bigint)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    WITH RECURSIVE digits(n, code) AS (
        SELECT number, ''::text
        UNION ALL SELECT n / 26, chr(97 + (n % 26)::integer) || code FROM digits WHERE n > 0
    )
    SELECT prefix || lpad(code, greatest(2, length(code)), 'a') FROM digits WHERE n = 0
$$;

-- Known transient keys are left in the source for the state step. Unknown
-- fields stay in data; classifying an unknown field as transient loses content.
CREATE FUNCTION port.state_keys() RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
    SELECT ARRAY['auto_check', 'pipeline', 'dispatch', 'halt', 'breaker',
        'tick_count', 'asked_count', 'plan_tick_resume_streak', 'llm_tier',
        'llm_band_claimed_at', 'llm_band_failures', 'last_parked_at',
        'unpark_attempts', 'bib_parse_version', 'bib_retag_version',
        'si_fetch', 'si_checked_at', 'pdf_preview_refetch', 'markup_refetch',
        'oa_requeued', 'conflict_search_claimed_at', 'tagline_claimed_at',
        'last_relax', 'last_electronic', 'last_tc', 'claim_review_required']::text[]
$$;
-- A successor is written as a record number or as a handle (a type code and
-- the number). Any other value is a remark about the retirement, not an
-- address: it names no successor and stays in data.
CREATE FUNCTION port.successor_id(meta jsonb) RETURNS bigint LANGUAGE sql IMMUTABLE AS $$
    SELECT substring(meta->>'superseded_by' FROM '^[a-z]{0,4}([0-9]{1,18})$')::bigint
$$;
-- Live things can name scientific successors without being retirement redirects.
CREATE FUNCTION port.ref_data(meta jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(meta - port.state_keys(), '{}'::jsonb)
$$;
CREATE FUNCTION port.chunk_data(meta jsonb, blocks bigint[], sections text[], first_page integer, last_page integer)
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif((meta - ARRAY['no_index']) ||
        CASE WHEN cardinality(blocks) > 0 THEN jsonb_build_object('block_ids', blocks) ELSE '{}'::jsonb END ||
        CASE WHEN cardinality(sections) > 0 THEN jsonb_build_object('section_path', sections) ELSE '{}'::jsonb END ||
        jsonb_strip_nulls(jsonb_build_object('page_first', first_page, 'page_last', last_page)), '{}'::jsonb)
$$;

INSERT INTO pg_temp.port_actor(slug, description, created_at)
SELECT slug, description, created_at FROM public.actors;
SELECT port.keep_registry('core.actor', 'slug', 'pg_temp.port_actor');

-- Author and audit names are open vocabularies, unlike old actors.set_by.
-- Bibliographic bylines describe subjects and are not database authors.
TRUNCATE pg_temp.port_actor;
WITH names(slug) AS (
    SELECT 'unknown'
    UNION SELECT port.author(meta, set_by) FROM public.refs
    UNION SELECT port.author(meta, set_by) FROM public.chunks
    UNION SELECT human_verified_by FROM public.refs
    UNION SELECT meta->>'edited_by' FROM public.refs
    UNION SELECT meta->>'edited_by' FROM public.chunks
    UNION SELECT actor FROM public.revisions
    UNION SELECT port.author(prev_state->'meta', prev_state->>'set_by') FROM public.revisions
    UNION SELECT prev_state->'meta'->>'edited_by' FROM public.revisions
    UNION SELECT writer->>'actor' FROM public.revisions
    UNION SELECT port.identity(writer) FROM public.revisions
    UNION SELECT act->>'actor' FROM public.revisions r CROSS JOIN LATERAL jsonb_array_elements(r.trust_acts) act
    UNION SELECT actor FROM public.reviews
    UNION SELECT source FROM public.ref_events
    UNION SELECT created_by FROM public.chunk_corrections
    UNION SELECT 'legacy.summarizer:' || name FROM public.summarizers
    UNION SELECT 'legacy.summarizer:' || summarizer FROM public.chunk_summaries
    UNION SELECT source->>'actor' FROM public.chunk_events
    UNION SELECT source->>'authored_by' FROM public.chunk_events
    UNION SELECT port.identity(source->'filed_by') FROM public.chunk_events
    UNION SELECT port.author(source, NULL) FROM public.chunk_events
    UNION SELECT port.identity(source->'writer') FROM public.chunk_events
    UNION SELECT set_by FROM public.links
    UNION SELECT set_by FROM public.ref_tags
    UNION SELECT principal FROM public.ref_tags
    UNION SELECT set_by FROM public.chunk_tags
    UNION SELECT stamp->>field FROM (
        SELECT meta->'filed_by' AS stamp FROM public.refs
        UNION ALL SELECT meta->'filed_by' FROM public.chunks
        UNION ALL SELECT writer FROM public.revisions
        UNION ALL SELECT prev_state->'meta'->'filed_by' FROM public.revisions
        UNION ALL SELECT source->'writer' FROM public.chunk_events
    ) stamps CROSS JOIN unnest(ARRAY['actor','human','principal','source','model']) field
    WHERE jsonb_typeof(stamp->field) = 'string'
)
INSERT INTO pg_temp.port_actor(slug)
SELECT DISTINCT btrim(slug) FROM names WHERE nullif(btrim(slug), '') IS NOT NULL
AND NOT EXISTS (SELECT 1 FROM public.actors a WHERE a.slug = btrim(names.slug));
SELECT port.keep_registry('core.actor', 'slug', 'pg_temp.port_actor');

INSERT INTO pg_temp.port_provider(slug, description, deprecated_at, created_at)
SELECT slug, description, deprecated_at, created_at FROM public.providers;
SELECT port.keep_registry('core.provider', 'slug', 'pg_temp.port_provider');

-- Existing record codes survive. Uncoded registry entries get deterministic
-- three-letter yAA codes; piece types get zAA codes. Old owner-based piece
-- codes cannot identify a piece type and will be aliases in the names step.
WITH codes(slug, code) AS (VALUES
    ('paper','pa'), ('patent','pt'), ('edgar','eg'), ('cfp','cf'), ('news','nw'),
    ('draft','dr'), ('conv','co'), ('pres','pr'), ('markdown','md'), ('plaintext','pl'),
    ('tex','tx'), ('python','py'), ('md','mi'), ('orcid','oi'), ('memory','me'),
    ('oracle','or'), ('finding','fi'), ('citation','ci'), ('anki','ak'), ('concept','cn'),
    ('taxon','tn'), ('quest','qu'), ('llm','lm'), ('todo','td'), ('job','jo'),
    ('alert','al'), ('agentlog','ag'), ('fleet','fl'), ('message','ms'), ('gripe','gr'),
    ('skill','sk'), ('tag','tg'), ('cad','cd'), ('structure','st'), ('pcb','pb'),
    ('part','pn'), ('datasheet','da'), ('material','ma'), ('machine','mh'), ('rxn','rx'),
    ('make','mt'), ('measure','mx'), ('component','cp'), ('folder','fo'), ('plan','po'),
    ('figure','fg'), ('mermaid','mm'), ('profile','pf'), ('checklist','ck'), ('alias','as'),
    ('wikipedia','wp'), ('semanticscholar','ss'), ('chem','ch'), ('youtube','yt'),
    ('web','wb'), ('websearch','wx'), ('perplexity-research','rr'), ('perplexity-reasoning','rz'),
    ('protein','pi'), ('pathway','pw'), ('route','rt'), ('estimate','es'),
    ('author','au'), ('file','bf'), ('group','gp'), ('correction','ct'), ('pdf','pd'), ('prompt','pm')
), wanted AS (
    SELECT slug, covered_meta IS NOT NULL AS history FROM public.kinds
    UNION ALL SELECT slug, false FROM codes WHERE slug NOT IN (SELECT slug FROM public.kinds)
), numbered AS (
    SELECT w.*, row_number() OVER (ORDER BY w.slug COLLATE "C") - 1 AS n FROM wanted w
)
INSERT INTO pg_temp.port_type(slug, code, module, history, derive, purge)
SELECT w.slug, coalesce(c.code, port.code('y', n)),
    CASE WHEN w.slug IN ('paper','book','datasheet','pres') THEN 'paper'
         WHEN w.slug IN ('web','websearch','wikipedia','youtube','perplexity-research','perplexity-reasoning') THEN 'cache'
         WHEN w.slug IN ('file','group','tag','correction','pdf','prompt') THEN 'core'
         ELSE w.slug END,
    w.history,
    CASE WHEN w.slug = 'correction' THEN '{}'::text[]
         WHEN w.slug = 'job' THEN '{}'::text[]
         ELSE ARRAY['vector','keyword','summary'] END,
    w.slug IN ('agentlog','web','websearch','wikipedia','youtube','perplexity-research','perplexity-reasoning')
FROM numbered w LEFT JOIN codes c USING(slug);
SELECT port.keep_registry('core.type', 'slug', 'pg_temp.port_type');

INSERT INTO port.type_map(source, old_type, new_type)
SELECT 'thing', slug, slug FROM public.kinds;

CREATE TABLE port.piece_type (
    old_type text PRIMARY KEY, new_type text NOT NULL UNIQUE,
    code text NOT NULL UNIQUE, is_card boolean NOT NULL
);
WITH wanted AS (
    SELECT slug, is_card FROM public.chunk_kinds
    UNION ALL SELECT slug, false FROM (VALUES ('job_summary'), ('job_result'), ('correction')) x(slug)
    WHERE slug NOT IN (SELECT slug FROM public.chunk_kinds)
), numbered AS (
    SELECT *, row_number() OVER (ORDER BY slug COLLATE "C") - 1 AS n FROM wanted
)
INSERT INTO port.piece_type(old_type, new_type, code, is_card)
SELECT slug, CASE WHEN EXISTS (SELECT 1 FROM pg_temp.port_type t WHERE t.slug = w.slug) THEN w.slug || '_piece' ELSE w.slug END,
    port.code('z', n), is_card
FROM numbered w;

TRUNCATE pg_temp.port_type;
INSERT INTO pg_temp.port_type(slug, code, module, history, derive)
SELECT new_type, code,
    CASE WHEN w.old_type LIKE 'job_%' OR w.old_type = 'run_log' THEN 'job'
         WHEN w.old_type LIKE 'skill_%' THEN 'skill'
         WHEN w.old_type LIKE 'gripe_%' THEN 'gripe'
         WHEN w.old_type LIKE 'todo_%' THEN 'todo'
         WHEN w.old_type LIKE 'memory_%' THEN 'memory'
         WHEN w.old_type LIKE 'quest_%' THEN 'quest'
         ELSE 'core' END,
    w.old_type IN ('paragraph','heading','figure','table','aside','listing','term','ulist','olist','item','equation','caption','code'),
    CASE WHEN w.is_card OR w.old_type IN ('job_event','run_log','job_failure_detail','correction') THEN '{}'::text[]
         WHEN w.old_type = 'job_summary' THEN ARRAY['vector']
         WHEN w.old_type IN ('job_result','paper_note') THEN '{}'::text[]
         ELSE ARRAY['vector','keyword','summary'] END
FROM port.piece_type w;
SELECT port.keep_registry('core.type', 'slug', 'pg_temp.port_type');
UPDATE port.piece_type p SET code = t.code FROM core.type t WHERE t.slug = p.new_type;

INSERT INTO port.type_map(source, old_type, new_type)
SELECT 'piece', old_type, new_type FROM port.piece_type
WHERE old_type IN (SELECT slug FROM public.chunk_kinds);

-- Core stores one direction and represents the reverse as a name of it.
-- Old functional slots belong to the destination; core.single belongs to
-- the source, so a functional pair is stored in the old reverse direction.
CREATE TABLE port.link_type_map (
    old_type text PRIMARY KEY, new_type text NOT NULL, reverse boolean NOT NULL
);
INSERT INTO port.link_type_map(old_type, new_type, reverse)
SELECT slug, canonical, slug <> canonical FROM (
    SELECT r.slug,
        CASE WHEN r.inverse_slug IS NULL AND r.functional THEN r.slug || '_reverse'
             WHEN r.inverse_slug IS NULL OR r.inverse_slug = r.slug THEN r.slug
             WHEN r.functional THEN r.inverse_slug
             WHEN inverse.functional THEN r.slug
             ELSE least(r.slug COLLATE "C", r.inverse_slug COLLATE "C") END AS canonical
    FROM public.relations r LEFT JOIN public.relations inverse ON inverse.slug = r.inverse_slug
) names;

-- Stage both directions for one FK-checked registry insert.
INSERT INTO pg_temp.port_link_type(slug, inverse, symmetrical, acyclic, single, src_types, dst_types)
SELECT r.slug, CASE WHEN m.reverse THEN m.new_type END,
    r.is_symmetric OR coalesce(inverse.is_symmetric, false),
    r.acyclic OR coalesce(inverse.acyclic, false),
    NOT m.reverse AND coalesce(inverse.functional, false),
    coalesce(r.domain_kinds, inverse.range_kinds), coalesce(r.range_kinds, inverse.domain_kinds)
FROM public.relations r JOIN port.link_type_map m ON m.old_type = r.slug
LEFT JOIN public.relations inverse ON inverse.slug = r.inverse_slug
UNION ALL
SELECT m.new_type, NULL, r.is_symmetric, r.acyclic, true, r.range_kinds, r.domain_kinds
FROM public.relations r JOIN port.link_type_map m ON m.old_type = r.slug
WHERE r.inverse_slug IS NULL AND r.functional;
SELECT port.keep_registry('core.link_type', 'slug', 'pg_temp.port_link_type');
INSERT INTO pg_temp.port_embedder(name, dim)
SELECT name, dim FROM public.embedders;
SELECT port.keep_registry('core.embedder', 'name', 'pg_temp.port_embedder');

-- Piece decisions live beside the thing cuts. Aliases retain addresses,
-- while reason prevents their historical dependents entering the live copy.
CREATE VIEW port.chunk_source AS
SELECT c.*, r.kind AS root_type, m.new_type, k.is_card,
    coalesce(x.reason, CASE WHEN c.retired_at IS NOT NULL THEN 'retired'
        WHEN r.kind IN ('pcb','se') AND c.chunk_kind <> 'field' THEN 'exported_design' END) AS reason,
    CASE WHEN x.ref_id IS NOT NULL THEN 'skipped'
         WHEN r.kind IN ('pcb','se') AND c.chunk_kind <> 'field' THEN 'skipped'
         WHEN c.retired_at IS NOT NULL THEN CASE
             WHEN r.kind IN ('memory','todo','gripe','finding')
               AND c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
             THEN 'alias' ELSE 'skipped' END
         WHEN k.is_card THEN 'summary'
         WHEN (r.kind = 'memory' AND c.chunk_kind = 'memory_body')
           OR (r.kind = 'todo' AND c.chunk_kind = 'todo_body')
           OR (r.kind = 'gripe' AND c.chunk_kind = 'gripe_body')
           OR (r.kind = 'finding' AND c.chunk_kind IN ('finding_body','fc_claim','fc_evidence'))
         THEN 'folded'
         WHEN r.kind IN ('memory','todo','gripe','finding')
           AND c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
         THEN 'alias'
         ELSE 'record' END AS destination
FROM public.chunks c JOIN public.refs r USING(ref_id)
LEFT JOIN port.left_out x USING(ref_id)
JOIN public.chunk_kinds k ON k.slug = c.chunk_kind
JOIN port.type_map m ON m.source = 'piece' AND m.old_type = c.chunk_kind;

-- A used name has at least one carrier that will be copied, before tag
-- cardinality/deduplication. Retired/superseded piece carriers do not count.
CREATE TABLE port.tag_used AS
SELECT DISTINCT name FROM (
    SELECT port.tag_full_name(t.namespace, t.value) AS name
    FROM public.ref_tags rt JOIN port.thing_source r USING(ref_id) JOIN public.tags t USING(tag_id)
    UNION
    SELECT port.tag_full_name(t.namespace, t.value)
    FROM public.chunk_tags ct JOIN port.chunk_source c USING(chunk_id) JOIN public.tags t USING(tag_id)
    WHERE c.reason IS NULL AND NOT EXISTS (
        SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = c.chunk_id)
    UNION
    SELECT name FROM port.tag_candidate WHERE source = 'priority'
) used WHERE name IS NOT NULL;
ALTER TABLE port.tag_used ADD PRIMARY KEY(name);
CREATE TABLE port.tag_decision AS
SELECT c.*, coalesce(cut.reason, CASE WHEN u.name IS NULL THEN 'unused' END) AS reason
FROM port.tag_candidate c LEFT JOIN port.tag_used u USING(name)
LEFT JOIN LATERAL (SELECT reason FROM port.tag_cut WHERE c.stored_name ~ pattern
    ORDER BY pattern COLLATE "C" LIMIT 1) cut ON true;
CREATE INDEX tag_decision_old_id_idx ON port.tag_decision(old_id) WHERE source = 'tag';
CREATE INDEX tag_decision_stored_name_idx ON port.tag_decision(stored_name);
CREATE VIEW port.tag_source AS
SELECT source, old_id, name, created_at FROM port.tag_decision WHERE reason IS NULL;

INSERT INTO port.registry_kept(registry, slug, columns)
SELECT registry, slug, columns FROM (
SELECT 'tag namespace', n.namespace, ARRAY(
    SELECT f.key FROM jsonb_each(jsonb_build_object('type', 'tag', 'title', n.namespace,
        'data', jsonb_build_object('single', n.namespace IN ('STATUS', 'PRIO', 'alert-state')),
        'created_at', n.created_at, 'created_by', 'unknown')) f
    WHERE f.value IS DISTINCT FROM to_jsonb(r)->f.key ORDER BY f.key)
FROM (SELECT split_part(name, ':', 1) AS namespace, min(created_at) AS created_at
    FROM port.tag_source WHERE strpos(name, ':') > 0
    GROUP BY split_part(name, ':', 1)) n
JOIN core.alias a ON a.scheme = 'tag' AND a.value = n.namespace || ':'
JOIN core.record r ON r.id = a.record
) kept(registry, slug, columns) WHERE cardinality(columns) > 0;

CREATE VIEW port.body AS
SELECT ref_id, string_agg(text, E'\n\n' ORDER BY ord, chunk_id) AS text,
    CASE WHEN count(*) = count(token_count) THEN sum(token_count)::integer END AS tokens,
    jsonb_object_agg(chunk_id::text, port.chunk_data(meta, block_ids, section_path, page_first, page_last))
        FILTER (WHERE port.chunk_data(meta, block_ids, section_path, page_first, page_last) IS NOT NULL) AS fields
FROM port.chunk_source c WHERE destination = 'folded'
    AND NOT EXISTS (SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = c.chunk_id)
GROUP BY ref_id;

-- port:check thing_registry
SELECT k.slug FROM public.kinds k LEFT JOIN port.type_map m
ON m.source = 'thing' AND m.old_type = k.slug WHERE m.new_type IS NULL;
-- port:check piece_registry
SELECT k.slug FROM public.chunk_kinds k LEFT JOIN port.type_map m
ON m.source = 'piece' AND m.old_type = k.slug WHERE m.new_type IS NULL;
-- port:check actors
SELECT r.ref_id FROM public.refs r LEFT JOIN core.actor a ON a.slug = port.author(r.meta, r.set_by)
WHERE a.slug IS NULL;
-- port:check links
SELECT slug FROM public.relations EXCEPT SELECT slug FROM core.link_type;
-- port:check link_inverse_shape
SELECT r.slug FROM core.link_type r JOIN core.link_type inverse ON inverse.slug = r.inverse
WHERE inverse.inverse IS NOT NULL;
-- port:check review_nonreciprocal_link_names
SELECT r.slug FROM public.relations r JOIN public.relations inverse ON inverse.slug = r.inverse_slug
WHERE r.inverse_slug <> r.slug AND inverse.inverse_slug IS DISTINCT FROM r.slug;
-- port:check review_two_sided_functional_links
SELECT r.slug FROM public.relations r JOIN public.relations inverse ON inverse.slug = r.inverse_slug
WHERE r.functional AND inverse.functional;
-- port:check embedders
SELECT name FROM public.embedders EXCEPT SELECT name FROM core.embedder;
-- port:check empty_content
SELECT id FROM port.copied_record;
-- port:report
SELECT 'actors'::text, count(*) FROM core.actor
UNION ALL SELECT 'types', count(*) FROM core.type
UNION ALL SELECT 'link types', count(*) FROM core.link_type
UNION ALL SELECT 'embedders', count(*) FROM core.embedder
UNION ALL SELECT 'left out things ' || reason || ' ' || kind, count(*)
    FROM port.left_out GROUP BY reason, kind
UNION ALL SELECT 'left out tags ' || reason, count(*) FROM port.tag_decision
    WHERE source = 'tag' AND reason IS NOT NULL GROUP BY reason;
