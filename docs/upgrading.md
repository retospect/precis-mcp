# Upgrading precis-mcp

Use the environment that runs your service. Keep a database backup and a
record of the installed versions before changing packages. Stop your
`precis serve`, workers and web processes before upgrading; restart them
after the checks below. Keep your existing database and file configuration.

## 10.5.4

Install the `precis-oracle` 0.2.0 wheel with the host, as you do the
dispatch wheels: the host requires it and no index serves it yet. The
checkout and the image take it from `vendor/`; a wheelhouse for
`scripts/stage-worker` needs the wheel and its hash in `requirements.txt`.

* The host serves `oracle` from that wheel. The catalogue of its twelve
  traditions is `get {"path": "oracle/get"}`; a slug as `id` draws an
  entry and an address such as `stoic~3` reads one. It needs no database
  and no migration.
* `PRECIS_KINDS_DISABLED` now also applies to a kind that a plugin
  package brings through the `precis.mcpd_kinds` entry-point group. Such
  a kind used to stay mounted when listed. Check your list before the
  upgrade: `oracle` in it keeps the new plugin off.

## 10.4.0

Install the matching dispatch 1.3.0 and dispatch-pg 0.3.0 wheels with
the host. Use the same optional packages for the migration rehearsal and
the service. Check `precis migrate --dry-run` against a copy, apply
`precis migrate` there and check again. Compare existing record IDs and
hashes before making any change to the live database.

* Set `PRECIS_CORE_KINDS=memory,todo,alert,seal`. File new gripes as
  todos tagged `gripe`. Historical handles remain reserved. Existing
  todo comment codes survive. Fresh databases use `tdc`.
* A new corpus uses `cp` for passages. Databases with `cp` assigned
  to components use `cpa` for passages and keep `da` and `eg` for
  datasheets and filings. Keep the existing paper archive and confirm
  that file references resolve before accepting new acquisitions.
* Optional `scripts/backfill-daily-work.sql` fills absent log positions
  and copies existing alert detail into empty text, including line breaks.
  It updates the corresponding hashes. Check affected rows on a copy
  before running it. Run `scripts/backfill-memory-derives.sql` in
  bounded ID ranges only when a consumer is ready.
* Select `maintenance` explicitly to schedule derivations. New workflow
  sessions need the `config:axioms` and `config:model-notes` memory
  aliases and the worker's shared HTTP MCP configuration. Existing pilot
  runs continue on their original path.
* Keep chat in a separate environment until its registry and scoped
  session provider are ready. Installing it adds migrations. Check for
  conflicts with existing `co` or `ct` handles before installation.

## 9.0.0: the kinds pcb and se are packages of their own

The package split affects only installations that use `pcb` or `se`.
Their handlers, jobs, skills and web pages moved out of `precis-mcp` into
`precis-pcb` and `precis-se`. Installing `precis-mcp[all]` alone no longer
installs these kinds. Each plugin's released 0.1.0 requires
`precis-mcp>=9.0.0`.

### Install

1. Stop the processes above. Back up the database using your PostgreSQL
   connection settings; replace `DB_NAME` with your database name:

   ```bash
   pg_dump --format=custom --file=precis-before-9.dump DB_NAME
   ```

2. Choose the installation method you already use. These commands select
   the 9.0.1 fixes. Include only the plugin packages you use, and retain
   any extras your installation needs.

   For the README's `uv tool` installation:

   ```bash
   uv tool install --force --python 3.13 'precis-mcp[all]==9.0.1' \
     --with 'precis-pcb==0.1.0' --with 'precis-se==0.1.0'
   ```

   `--with` installs the additional packages into the same isolated tool
   environment as `precis`; `--force` recreates that environment.

   For the README's pip installation, use that environment's Python:

   ```bash
   python -m pip install --upgrade 'precis-mcp[all]==9.0.1' \
     'precis-pcb==0.1.0' 'precis-se==0.1.0'
   ```

3. Review and apply pending migrations with the database owner's credentials:

   ```bash
   precis migrate --dry-run
   precis migrate
   precis migrate --dry-run
   ```

   The last command should report `migrate: nothing to apply`.

4. Check each kind you installed against the configured database:

   ```bash
   precis eval 'get {"path": "pcb/get"}'
   precis eval 'get {"path": "se/get"}'
   ```

   Expect a design listing (possibly empty), rather than an unavailable
   kind or an import error. Then restart your processes.

### Discovery and the database

The packages register their handlers in the `precis.handlers` entry-point
group. Precis discovers them from the Python environment it runs in;
there is no handler list for the operator to edit. Other entry points
register their jobs, skills and web integration.

The sealed SQL migrations for the `pcb_*` tables stay in
`src/precis/migrations/` in `precis-mcp`, alongside the shared tables such
as `refs`, `chunks`, `links` and `design_*`. `precis-pcb` 0.1.0 registers
the `precis_pcb` migration namespace but ships no SQL migrations yet.
`precis-se` 0.1.0 ships its `se_*` table migrations, numbered 0001 through
0025 (with two 0011 files), under the existing `precis_se` namespace.

`precis migrate` discovers these package directories through the
`precis.migrations` entry-point group, applies core migrations first,
and records each migration by namespace and version in `_migrations`.
An already applied plugin migration is not applied again after the split.
Removing a plugin does not remove its tables or its migration history.

**9.0.0 does change the database compared with 8.37.0.** The release diff
adds core migrations 0228 through 0386 and updates the core baseline
snapshot. The package split preserves the existing migration namespaces;
it does not make this whole version upgrade free of database changes.

### Going back

To return to 8.37.0, stop every process first. Restore the backup taken
before upgrading into a fresh database and configure the old installation
to use it. Migrations are forward-only; reinstalling an old package does
not undo them. For example:

```bash
createdb precis_rollback
pg_restore --exit-on-error --dbname=precis_rollback precis-before-9.dump
```

For `uv tool`, recreate the environment without the separate plugins:

```bash
uv tool install --force --python 3.13 'precis-mcp[all]==8.37.0'
```

For pip, remove the separate packages before reinstalling the old version,
which owns their Python files:

```bash
python -m pip uninstall -y precis-pcb precis-se
python -m pip install --force-reinstall 'precis-mcp[all]==8.37.0'
```

Use the restored database before restarting. Restoring this backup also
returns content to the point when it was taken.

## 9.0.1

9.0.1 corrects two faults in 9.0.0: sandbox job summaries omitted run
import outcomes, including refusals; the PCB batch upload door refused
the `planes` section and told users to drop it. Summaries now retain the
import outcome, and the core door accepts `planes` like the other sections.
The latter also needs a `precis-pcb` whose put accepts planes: released
0.1.0 does not; 0.2.0 does.

There are no new database migrations in 9.0.1. This is the last release
line on the present database layout; corrections for this line come from
the `release/9.0` branch.

## 10.0.0: Memory and Factory only

10.0.0 is a much smaller distribution. It serves `memory`, `todo` and
`gripe`, the job queue, `handle`, `schema`, `skill` and status, and it
runs one worker process per machine. The kinds of `precis-static` come
with it as a dependency.

Everything else left this distribution: every other kind, the web
application, the Discord bridge, the domain packages and all extras except
`embed`. `precis-mcp[all]` no longer exists. Their last release is 9.0.1,
and corrections for that line come from the `release/9.0` branch. If you
use any of them, stay on 9.0.1.

10.0.0 reads only a database on the new layout, described below. Bring the
old database to 9.0.1 and copy it with `precis port run` before you start
10.0.0 on it.

### The database

On a copied database `precis migrate` applies four migrations:
`0387_model_availability_pools`, versions 12 and 13 of the `job` module
and version 6 of the `precis_content` module. Take a backup first.

Version 12 of the `job` module replaces the functions a worker claims and
renews jobs with. A worker from an earlier release cannot run jobs on the
migrated database. Stop every earlier worker before you migrate and do not
start one afterwards.

### Going back

Reinstall the earlier environment and restart its `precis serve`. A 9.0.1
server on the migrated database logs that the database is ahead of the
package and serves `memory`, `todo` and `gripe` as before. Records
written by 10.0.0 stay readable. `precis migrate` from 9.0.1 refuses the
newer `job` module; that refusal is intended. Earlier workers stay
stopped. To return the database itself, restore the backup.

### hexfold is no longer included

10.0.0 neither carries nor requires `hexfold`. If you use it, install the
distribution `hexfold` (0.3.6 or later) from PyPI, which holds the same
files and brings the `hexfold` command.

Releases up to 9.0.1 install those files themselves, under `hexfold/`. An
upgrade in place removes the old `precis-mcp` together with every file it
had installed, the `hexfold/` modules among them. If the distribution
`hexfold` was installed before the upgrade, it still counts as installed,
so nothing puts the files back, and `import hexfold` finds a package
without modules.

After upgrading an existing environment across this release, run

    pip install --force-reinstall --no-deps hexfold

or build the environment new. An editable install and an image built from
scratch are not affected.

## 10.0.0: the database is on the new layout

After the copy, a kind is served only once it is on the new layout.
`PRECIS_CORE_KINDS` names the kinds served there.
The startup banner shows the remaining kinds as unavailable.

A kind served there reads its neighbourhood with `view: "fisheye"` and
`depth` 1 to 3. The older spellings are refused with the call that
replaces them: `extent` (`"fisheye+1hop"` becomes `"view": "fisheye",
"depth": 1`, `"verbatim"` becomes `"view": "full"`) and eye-ladder labels
on `view`. Two features are cut, with no equivalent there: `ring` (ring
filters on the neighbourhood) and the `+recall` suffix (nearest records
by meaning). A get of one record with no view now reads its depth-1 fisheye
(the record, then its neighbours); pass `"view": "full"` for the record
alone.
A meaning search that cannot run because an embedding partition has no
index yet answers by words and says so.

After the copy, run `precis derive run` as a long-running process so new
records receive keywords and summaries. Copied records keep their copied
derived data; this command drains work enqueued by new writes and edits.

A search by meaning needs a vector index for every type with more than
20,000 vectors. The owner of the tables builds it once, before the kind is
served: `SELECT core.index('<type>', '<embedder>')` (memory: about a minute).
In the registry a memory stands alone, with neither root nor parent;
`precis migrate` stops and says so if one sits under another record.

The copy is one command, `precis port run`, run with the service stopped.
`precis port status` and `precis port check` report first and write
nothing. Take a backup first. The old tables are kept aside until the
operator chooses to drop them.

Run the copy as the database role that owns the old tables; `precis port
check` refuses any other role and any other connected session. A read-only
monitoring session may stay connected when its role is named with
`--ignore-role`.

The service grants step grants only to `agent_rw` and `agent_ro`.
If your service uses other role names, apply the same grants by hand using
`src/precis/grants.sql` as the source. It also lets both roles read the
copy's ledger, `port.step`, which is how a service recognises a copied database.

The `pcb` and `se` tables are not copied into the new layout. Export every
design to files first, including retired designs. The export commands are
`precis pcb export-files --root DIR` and
`precis se export-documents --root DIR`. They come with `precis-pcb` 0.2.0
and `precis-se` 0.2.0, which install beside `precis-mcp` 9.0.1; released
0.1.0 has neither. Both read the database and write only files. Review
their reports for incomplete exports before proceeding.

After a design moves from the database to documents, some of its checklist
verdicts show as stale once: every verdict on the whole board (no anchor) and
every verdict that used the mechanical environment (`pcb:mech-env`). Nothing
about the board changed. The fingerprint those verdicts were stamped with
included numbers the database gave its rows, and documents do not carry them.
Run `pcb_review` on the design to refresh the machine verdicts; a verdict a
person gave on the whole board or on the mechanical environment needs that
person to look once. Verdicts anchored to a part or a net are not affected.
From the move on, both fingerprints are computed from the design's documents
alone, so a later change of store does not repeat this.

Listing for an operator (from the verdict records alone): target is a pcb
design and `anchors` is empty, or `pcb:mech-env` is among the keys of
`inputs`.

`precis-pcb` 0.2.0 adds the exporter and the files; the kind `pcb` it
serves still reads and writes the database, as 0.1.0 does.

The copy starts with live content: jobs, agentlogs, retired things and
things whose non-NULL metadata is not a JSON object are left out, with all
their dependent data. Retired pieces are left out too. A retired handle
survives only as an alias when its successor walk reaches live copied content;
its links and taggings do not move. The old tables keep everything omitted
for inspection or re-filing.
History from before the port is read from the old tables; `get(view=history)` starts at the port.

**What the copy changes in your data.** Retry marks (old namespaces ending
in `ATTEMPT` and OPEN `attempt:` prefixes), OPEN `child-failed:` tags and
tags with no copied carrier are omitted with their taggings and vectors:
derived work is regenerated and jobs are not copied. Also omitted: "a worker has
looked at this" marks (namespaces ending in `CASCADE`, `BIBMARK`, `CHASETRIG`), one-off
names (OPEN `plan:`, `topic:`, `interest:`, `cluster:`) and tags that carry an id (OPEN
`quest:`, `release-main:`, `rescue-sig:`, `release-review-wait:`, `discovered-via:cite:`);
a relation to a record is a link, not a tag. `precis port check`
previews the thing cuts by reason and kind before writing; each step and
`precis port status` report the omitted rows. Counts remain exact.
Tags with an empty tag part, such as `thread:`, become
`thread:unnamed` and keep their taggings. Names with nothing before their
first colon, such as `:`, are left out only when unused; if anything carries
one, the copy stops for repair. The old tables keep their original values.

A cancel of a job that waits (for a time, for its children, for a tag, or
parked) ends the job at once after the port. Before it, the job stays
`cancel_requested` until the wake pass ends it.

## 10.1.0: step chains on a todo

Nothing in 10.0.0 changes its behaviour. Upgrade the package and run
`precis migrate`; it applies one migration, `0388_kimi_quota_pools`.
`mcp-dispatch` 1.2.0 or later is required and comes with the upgrade.

New are the job types `llm_code` and `llm_ro` and the command
`precis flow start`, which runs one todo through plan, tests, code and
review as a chain of jobs. A worker takes these jobs only when you select
them for it and set `PRECIS_RUN_AS` (the account the sessions run as) and
`PRECIS_FLOW_REMOTE` (the repository the chain clones and pushes
candidate refs to). Sessions run inside bubblewrap, so the chain needs
Linux. An installation that selects neither job type is unaffected.

Factory builds run inside this distribution as these chains. No separate
package is installed for them.

## 10.2.0: the load page on a web shell

Nothing in 10.1.0 changes its behaviour and no migration is new. An
installation that does not start the page is unaffected.

New is `precis.web.load`: the model availability view of `precis load`
as a read-only web page at `/load`, with the same data at `/load/toon`,
`/load/json` and on `/mcp`. It is a service of `mcp-dispatch-web`, which
this package does not depend on. Install `mcp-dispatch-web` 0.1.0 or later
beside it where the page should run. That package is on no index yet, so
no extra names it.

Start the page with
`python -m precis.web.load --host 127.0.0.1 --port <port>`. It refuses to
start without a login. Set `PRECIS_WEB_PUBLIC_ORIGIN` (the address users
type, with its port), `PRECIS_WEB_USER`, `PRECIS_WEB_PASSWORD_HASH_FILE`
and `PRECIS_WEB_SECRET_FILE` (at least 32 bytes); keep both files readable
by the service account alone. `mcp_dispatch_web.hash_password` makes the
hash. `/mcp` accepts a Bearer token only, read from
`PRECIS_WEB_BEARER_TOKEN_FILE`; without that setting it refuses every
request. Behind a reverse proxy on the same machine, set
`PRECIS_WEB_TRUSTED_PROXIES` to the proxy's addresses. The page reads
`PRECIS_DATABASE_URL`, and a read-only role is enough.

The login has no lockout after failed attempts. Publish the page only to
a network you trust.

## 10.3.0 adds optional quota recording to the worker

The schema and the default worker profiles are unchanged. Keep the web
service on its read-only role. The worker writes to the existing quota
pools. Run `precis migrate --dry-run` to check the database first.

Choose the passes for each host in `PRECIS_WORKER_SERVICES`. Add
`quota_check` on one host with the Claude CLI and vault access to
`CLAUDE_CODE_OAUTH_TOKEN`. It spends one Claude turn per check, normally
every ten minutes. A failed check waits ten minutes before retrying.

For Kimi or Codex, add `quota_probe` and set the `app_state` key
`quota_probe:grants` to a JSON object keyed by the worker's host name.
For example, the following entry enables both readers on one host.

```json
{"maple": {"vendors": ["kimi", "codex"], "run_as": {"codex": "reader"}}}
```

Kimi needs vault access to `KIMI_CODE_API_KEY`. Codex reads quota events
from the newest local rollout. Omit `run_as` for the worker's own account.
For another account, obtain its owner's permission and check that the worker
can run the installed Python with `-m precis.load.collect --vendor codex`
as that account via noninteractive sudo. The grant is an operator convention.
The worker's database role can write this setting.

Check the plan with `precis worker --show-services` before restarting the
existing worker. Use `service_config` to disable either pass on a host.
An explicit `precis worker --once` bypasses the interval and can spend
a Claude turn. Verify measurement times in `/load/json`. A repeated Codex
event retains its original timestamp.

## 10.3.1 fixes the Kimi usage client

Restart workers running `quota_probe` with the patched wheel. The reader
now uses the shared HTTP client with DNS pinning. An outbound policy refusal
leaves the Kimi reading unchanged and allows the Codex check to proceed.
No database migration or configuration change is needed.

## 10.3.2 reads the current Kimi quota format

The worker accepts both the original usage counters and fractional usage
by window. Monthly headroom uses the account total. Update workers with
`quota_probe` enabled. No migration or configuration change is needed.
