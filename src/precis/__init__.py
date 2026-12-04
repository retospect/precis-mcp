"""precis-mcp v8 — the MCP server and the research substrate behind it.

``precis serve`` exposes ``get``/``search``/``create``/``destroy`` (the
``dispatch`` profile, the default; an operation is a ``<kind>/<verb>`` path;
``typed``, the seven verb tools, stays selectable for one more release) over ~70 content
kinds, all backed by one Postgres DB (``refs`` one row per thing, ``chunks``
the append-only body, typed ``links``). Orientation: ``docs/codebase.md``;
this docstring only maps the packages. DB-resident settings ops:
``docs/runbooks/settings-ops.md``.

**Packages under ``src/``.** ``precis`` is the core; the rest are first-party
plugins and bridges sharing the repo:

- ``precis_se`` (``se`` kind), ``precis_chem`` (``route``), ``precis_bio``
  (``protein``), ``precis_pathway``, ``precis_estimate`` — domain kinds loaded
  through the ``precis.handlers`` / ``precis.job_types`` / ``precis.migrations``
  / ``precis.skills`` / ``precis.handle_codes`` entry points
  (``pyproject.toml``; own migration namespace each). Core kinds use the
  in-tree ``BUILTINS`` registry instead.
- ``precis_chain`` (chemistry-free nucleic-acid geometry), ``precis_surface``
  (lattice-agnostic smooth-surface kernel), ``precis_dft``, ``hexfold``
  (topology-only ``.hx`` notation; never imports precis) — kernels the plugins
  and workers bind.
- ``precis_web`` (web UI, HTTP Basic against ``web_users``), ``asa_bot``
  (Discord bridge), ``asa_slack`` (Slack bridge).

**Inside ``precis``.**

- *Request path.* ``server.py`` (thin FastMCP wrapper) and the ``tools/``
  registry (shared by MCP and the CLI; ``command_parser`` for the one-tool
  command profile) call ``runtime/`` (``PrecisRuntime``; ``dispatch`` resolves
  the kind and verb, ``search`` fans out across kinds), which routes to
  ``handlers/`` — one adapter per kind implementing ``protocol.Handler`` and
  declaring a ``KindSpec``; ``dispatch.py`` holds the registry, plugin loading
  and the service ``Hub``. Storeless boot records deferred verdicts without
  importing the store-backed handlers, so dispatch can name the missing
  database and still honor operator prohibitions. ``response.py`` and
  ``hints.py`` shape what comes
  back. The word-handle switch uses the OAuth grant on stateless HTTP so
  token refresh and per-request SDK sessions preserve the connector's
  preference. See ``word_handle_session.py``. The key-memory pointer is
  per account (``web_user_key_memory``) so token rotation and separate grants keep the same hub.
  The account insert mints the hub transactionally. MCP reads the pointer
  from the authenticated request for initialize and the first tool result.
  Both name the key-memory skill, which is readable even on a narrow grant
  so the instructions are reachable with the credential that received them.
  The live voice skill pointer also rides both surfaces because some
  connectors hide initialize instructions and any connection can carry voice.
  The shared initialize hook adds the server display title to the SDK's
  reply because FastMCP 1.x has no constructor option for it.
  Typed MCP annotations mark ``get``/``search`` read-only (the same two
  verbs the ``--read-only`` serve keeps), the additive write verbs
  non-destructive, and ``delete`` destructive. See
  ``docs/conventions/mcp-authoring.md`` for the permission hints.
  The typed profile's seven verbs and the dispatch profile's four tools
  publish ``anthropic/alwaysLoad`` in their MCP tool metadata
  so clients that honor the hint keep their schemas available across calls
  without repeated tool discovery (gr778763).
  The personal request gate treats skill prompts as skill reads for full
  OAuth grants so both entry points can serve the same content. Narrow
  personal connections reach their allowlisted help through tools.
- *Storage.* ``store/`` (psycopg3 pool, forward-only ``Migrator``, composed
  sub-stores) over ``migrations/``; ``settings.py`` / ``secrets.py`` are the
  DB-resident config and vault layers. Claude credential writes check the
  format before storing so the CLI and web editor both catch swapped
  credentials. Vault keys match the upstream environment names so existing
  rows, bootstrap files and child process configuration keep working.
- *The factory.* ``ingest/`` (PDF to refs + chunks, embeddings left NULL),
  ``workers/`` (derived-queue passes, schedule cadences, job executors; fill
  embeddings, cards, classification), ``jobs/``, ``backfill/``, ``quest/`` (the
  research loop), ``nanopub/`` + ``taproot/`` (claim graph and the signed
  publication pipeline).
- *Domain kernels.* ``cad/``, ``pcb/``, ``structure/``, ``structsolve/``,
  ``blocktree/`` and ``design/`` (the shared design spine ``se`` and ``cad``
  rent), ``sim/``, ``thermo/``, ``viz3d/``, ``supply/`` plus loose
  domain-logic modules (``cad_resolve``, ``fit_classes``, ``component_series``,
  ``thread_forming``).
- *Surfaces and tooling.* ``cli/`` (``precis`` subcommands, registry in
  ``cli/registry.py``), ``data/skills/`` (the agent-facing runtime docs served
  by ``get(kind='skill')``), ``skill_index/``, ``python_index/``,
  ``utils/`` (shared leaf helpers; ``utils/llm`` is the LLM router).

**Lifecycle.** ``runtime.factory.build_runtime`` builds the runtime once
(binding the process-global stores the router and vault read); core kinds
register from the in-tree ``BUILTINS``, plugins load last through
``dispatch._load_plugins``. Config is loaded once at startup and frozen
(``config.py``).
The install watchdog waits for quiet and drains active tool calls before
exiting after a deploy, to limit disruption to sessions. Stopping the
watchdog cancels the pending restart (``install_watchdog.py``).
The macOS public MCP daemon disables the install watchdog so its child
cannot restart during the venv swap. The deploy signals
``mcp_supervisor.py`` after installation to drain the serving child while
keeping the listener bound for its replacement.
During crash or failed-prepare backoff, the supervisor answers queued HTTP
requests with a named 503 and Retry-After so clients see the backend failure
before their connection times out. The public daemon's liveness probe uses
no credential and counts an HTTP 401 as a response, so credential rotation
cannot make a responsive child look wedged.

``__version__`` is read from the installed distribution metadata, so it cannot
drift from ``pyproject.toml``; the literal is a fallback for a bare source tree.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

#: The one source of truth for the running version is the installed
#: distribution metadata (``pyproject.toml``'s ``version``, baked into
#: ``*.dist-info`` at install time). Reading it here means ``__version__``
#: can never drift from the packaged version the way a hand-maintained
#: literal did (it lagged at 8.17.0 while the package shipped 8.20.0).
#: The literal below is only a fallback for a bare source tree with no
#: install metadata (rare — even editable installs write a ``.dist-info``).
try:
    __version__ = _dist_version("precis-mcp")
except PackageNotFoundError:  # pragma: no cover — uninstalled source tree
    __version__ = "8.37.0"
