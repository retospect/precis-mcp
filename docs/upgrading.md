# Upgrading precis-mcp

Use the environment that runs your service. Keep a database backup and a
record of the installed versions before changing packages. Stop your
`precis serve`, workers and web processes before upgrading; restart them
after the checks below. Keep your existing database and file configuration.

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

## Next release: hexfold is a package of its own

The release after 9.0.1 no longer carries the source of `hexfold`. It
requires the distribution `hexfold` (0.3.6 or later) from PyPI, which holds
the same files and brings the `hexfold` command.

Releases up to 9.0.1 install those files themselves, under `hexfold/`. An
upgrade in place across this release therefore empties the package: the
installer puts the new dependency in first, then removes the old
`precis-mcp` together with every file it had installed, the `hexfold/`
modules among them. `hexfold` still counts as installed, so nothing puts
them back, and `import hexfold` finds a package without modules.

After upgrading an existing environment across this release, run

    pip install --force-reinstall --no-deps hexfold

or build the environment new. An editable install and an image built from
scratch are not affected.

## Next: the database moves to a new layout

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

This is planned, not released. The plan calls for one migration, written
as SQL and shipped in the package as a command, run with the service
stopped. Take a backup first. The old tables are kept aside until the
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
for inspection or re-filing. This section is replaced by the real steps in the release
that ships the migration.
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
