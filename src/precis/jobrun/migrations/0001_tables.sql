CREATE SCHEMA job;

INSERT INTO core.type (slug, code, module, purge, parents, derive) VALUES
    ('job', 'jo', 'job', true, NULL, '{}'),
    ('job_summary', 'js', 'job', false, '{job}', '{}'),
    ('job_result', 'jr', 'job', false, NULL, '{}');

CREATE TABLE job.run (
    id bigint PRIMARY KEY DEFAULT pg_catalog.nextval('core.record_id_seq'::pg_catalog.regclass),
    record bigint REFERENCES core.record (id) ON DELETE CASCADE,
    attempt integer NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    retry_of bigint REFERENCES job.run (id) ON DELETE SET NULL,
    parent bigint REFERENCES core.record (id) ON DELETE SET NULL,
    job_type text NOT NULL CHECK (job_type <> ''),
    executor text NOT NULL CHECK (executor <> ''),
    target_host text,
    params jsonb NOT NULL DEFAULT '{}',
    requires jsonb,
    origin text NOT NULL CHECK (origin IN ('human', 'agent', 'recurring', 'background')),
    share_key text,
    prio smallint NOT NULL DEFAULT 5,
    score real,
    idem_key text,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN (
        'queued', 'yielded', 'running', 'cancel_requested', 'waiting_children',
        'waiting_time', 'waiting_ask_user', 'waiting_manual_kick', 'parked',
        'succeeded', 'failed', 'cancelled', 'timed-out')),
    queued_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    due_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    wake jsonb,
    claimed_by core.holder,
    claimed_at timestamptz,
    lease_until timestamptz,
    code text,
    reclaims smallint NOT NULL DEFAULT 0,
    reserved jsonb,
    handle jsonb,
    handle_open boolean NOT NULL DEFAULT false,
    deadline timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    served_host text,
    served_until timestamptz,
    error text,
    footprint jsonb,
    summary text,
    data jsonb,
    created_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    created_by text NOT NULL REFERENCES core.actor (slug)
) WITH (fillfactor = 70);

CREATE TABLE job.attachment (
    run bigint NOT NULL REFERENCES job.run (id) ON DELETE CASCADE,
    name text NOT NULL CHECK (name <> ''),
    media text NOT NULL,
    bytes bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    PRIMARY KEY (run, name)
);

CREATE TABLE job.footprint (
    job_type text NOT NULL,
    size text NOT NULL DEFAULT '',
    n bigint NOT NULL DEFAULT 0,
    samples real[] NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    PRIMARY KEY (job_type, size)
);

CREATE INDEX run_live ON job.run (executor, state, due_at)
    WHERE state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out');
CREATE UNIQUE INDEX run_record ON job.run (record, attempt) WHERE record IS NOT NULL;
CREATE INDEX run_parent ON job.run (parent, job_type, id DESC) WHERE parent IS NOT NULL;
CREATE INDEX run_type ON job.run (job_type, id DESC);
CREATE INDEX run_served ON job.run (executor, served_host, served_until);
CREATE UNIQUE INDEX run_idem ON job.run (idem_key)
    WHERE idem_key IS NOT NULL AND state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out');
CREATE INDEX run_handle ON job.run (id) WHERE handle_open;
CREATE INDEX run_reserved ON job.run ((reserved ->> 'host')) WHERE reserved IS NOT NULL;
CREATE UNIQUE INDEX run_retry ON job.run (retry_of) WHERE retry_of IS NOT NULL;
