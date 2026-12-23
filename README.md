# precis-mcp

The 10.x host runs Memory and the shared queue used by Factory. One worker
process on each Linux or macOS machine runs the services selected for that
machine. The Factory implementation ships in a separate package.

## Choose a service assignment

Stage a fresh virtual environment from a pinned, platform-specific wheelhouse.
Use the release's Python interpreter, host package and installed providers
together. The [worker deployment guide](deploy/README.md#choose-services-for-an-installed-worker)
explains staging, inventory overrides, per-host activation and reversal.

The following commands inspect the local installation without connecting
to a database or starting a worker.

```sh
export PRECIS_AUTO_MIGRATE=0 PRECIS_JOB_RUN=1
export PRECIS_HOST_NAME=maple PRECIS_NODE=maple
PRECIS_WORKER_SERVICES=derive,wake_runner precis status
PRECIS_WORKER_SERVICES='' precis worker --profile all --show-services
PRECIS_WORKER_SERVICES=derive,wake_runner precis worker --profile all --show-services
```

`precis status` prints the installed version, host identity, enabled content
kinds, queue switch and worker assignment as JSON. A null worker means no
explicit assignment. An empty service list still runs a heartbeat. Use
`precis doctor` to check the database and service health.

An explicit empty list selects the heartbeat alone. Named jobs must resolve
to installed providers. The worker selects the right executor automatically.
Priority and suspension can pause new starts. Drain a service before removing
it from the assignment. The dedicated deployment play suspends Factory jobs
and excludes automatic landing.

For an offline check of the container's service selection, build a local
worker image and ask it to describe the assignment.

```sh
docker build --target worker -f docker/Dockerfile -t precis-worker:local .
docker run --rm --network none -e PRECIS_WORKER_SERVICES=derive,wake_runner \
    precis-worker:local precis worker --show-services
```

The worker image defaults to heartbeat only. It includes the host and the
shared queue. Use the staged wheelhouse for machines running external job
providers. The `serve` and `worker` images leave migrations off. Only the
`embedder` target installs the local embedding stack.

## Run a short prompt

On a copied database with `PRECIS_JOB_RUN=1`, enable the
[local model worker](deploy/README.md#local-prompt-jobs). Run the following
in the same installation with `PRECIS_DATABASE_URL` configured. Replace
`td123` with an accessible todo and `jo456` with the returned job number.

```sh
precis llm-task workers
printf '%s\n' 'What is 23 plus 19? Answer with the number.' | precis llm-task submit td123
precis llm-task get jo456
```

Submission returns immediately. The worker stores the answer, host and
configured model on success. Use `--key my-request` to deduplicate an
outstanding submission under the same todo. A fresh request after completion
starts a new run. Omit `--host` to let any eligible worker claim the job.
The [job guide](src/precis/data/skills/precis-job-help.md) gives the MCP calls.

## Use Memory and Factory

The host reads the copied PostgreSQL layout. Configure `PRECIS_DATABASE_URL`
for the intended database and use the deployment account's existing connection
settings. First check a stopped, disposable copy. Keep the original application
and database available until the copy has been verified.

```sh
export PRECIS_AUTO_MIGRATE=0
precis port status
precis port check
```

`precis port run` writes to the selected database. Review its preconditions,
verify a restorable backup and stop writers before running it. The copy
retains historical source data. Old jobs remain in their original tables.
Keep the original reader available for records outside the supported kinds.

For a **verified copied database** and an environment with the required
job providers installed, start the stdio server with the active kinds.

```sh
export PRECIS_CORE_KINDS=memory,todo,alert,seal
export PRECIS_JOB_RUN=1 PRECIS_AUTO_MIGRATE=0
precis serve
```

Use the [Memory guide](src/precis/data/skills/precis-memory-help.md) for
records, the [todo tree guide](src/precis/data/skills/precis-todo-tree-help.md)
for work history and the [job guide](src/precis/data/skills/precis-job-help.md)
for queue inspection. The Factory provider owns its submission path.
The queue writer checks ownership and records the originating todo.
Operators and clients should use the supported writers.

## Develop and verify

Use Python 3.13, uv and Docker with the repository's test image.
`scripts/build-image precis-dev` builds it from the locked development group
and checks the tools before updating its local tag. The test runner uses
its own database.

```sh
uv lock --check --offline
scripts/test --typecheck
scripts/test --co -q
scripts/test
```

[AGENTS.md](AGENTS.md) describes the development workflow.
[The source map](docs/codebase.md) identifies the implementation modules.
The [license](LICENSE) is GPL-3.0-or-later.

## Historical implementation

The last 9.x main revision is `2db80f64eb0185c69c9de8894f7090365aac8974`.
It contains the former web, chat and domain integrations. The 10.x wheel
ships the host, job queue and worker. Browser pages including the Jobs tab
ship separately with `precis-web`. The [session deployment guide](deploy/mcp-http/README.md#private-prompt-jobs)
covers pinned prompt submissions. The former provider migration files stay
in Git for checksum verification outside the installed packages. Restoring the previous application requires the
corresponding environment and data as well as that revision.
