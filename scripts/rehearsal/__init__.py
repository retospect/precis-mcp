"""Rehearsal harness for the dark-factory build engine (gr741695).

``scripts/factory-rehearsal`` stands up a scratch world (a bare "GitHub"
remote, a host checkout, a throwaway Postgres), starts the real worker
against it with scripted sessions in place of the model CLIs, drives plan
and task nodes through core content and job.run and asserts the outcome in the scratch
database, the host's hub and the scratch remote.

The scratch database follows production's migrate, offline port, migrate
sequence. Its old actor registry seeds plan_dispatch because an empty database
has no dispatch audit history for the copy to discover. Both processes select
core todos and gripes and native runs. The default HEAD seed snapshots source
edits only in the disposable repository, keeping driver and worker code equal
without committing the caller's worktree.

Modules, in the order a run uses them:

* :mod:`.safety` - the loopback + ``rehearsal`` database fence and the
  worker environment allowlist. Pure; the first thing a run calls.
* :mod:`.db` - the one scratch Postgres container (its own Compose project).
* :mod:`.world` - scratch remote, host checkout, ``.venv``, wrapper
  executables on the worker's ``PATH``.
* :mod:`.shim` - the scripted session the wrappers run in place of
  ``claude`` / ``devin`` / ``kimi`` / ``codex``.
* :mod:`.worker` - the worker subprocess and its environment.
* :mod:`.driver` - plan and task creation, ticks, waits, assertions.
* :mod:`.scenarios` - the registry of named scenarios.

The worker explicitly selects its ops directory's uv cache for slice syncs
and sessions. Each world links that cache to the caller's uv cache, with a
persistent checkout-local fallback, so run cleanup leaves cached wheels
available to the next rehearsal.

The worker's Python command line carries its run path so process cleanup
can identify it after exec and after the run directory is removed.

Nothing here is imported by ``src/precis``; the harness never touches
production (see :func:`.safety.assert_scratch_dsn`).
"""
