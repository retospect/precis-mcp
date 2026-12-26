# Kind enablement convention

Handler authors: declare resource requirements via
`KindSpec.requires_env` rather than via inline checks at the
boot site. The dispatch composition root
(`precis.dispatch.boot`) consults the
`precis.kind_gate.gate(spec, disabled=...)` predicate **before**
calling the handler's `__init__`, so:

- a kind whose env vars aren't set is skipped without importing
  the handler module;
- a kind listed in `PRECIS_KINDS_DISABLED` is skipped without
  consulting its env vars;
- both classes of skip surface on the cold-start
  `Kinds unavailable:` banner with a short reason.

Entry-point plugins (`precis.handlers`) pass the same gate, and every
outcome lands on the banner (plugin-split step 5, 2026-10-01; before
that they bypassed `PRECIS_KINDS_DISABLED` and left no verdict). A
plugin additionally declares `KindSpec.plugin_api` — the
`precis.protocol.PLUGIN_API` it was built against. When the value falls
outside `PLUGIN_API_MIN..PLUGIN_API`, the kind darks with a reason that
names which side to upgrade. A plugin whose import fails on a missing
`precis.*` symbol reads as `built against a different precis`, not as
a missing optional dependency. Bump `PLUGIN_API` when the plugin surface
grows; raise `PLUGIN_API_MIN` when a change breaks older plugins.

## Declarative posture

The shape every new handler should follow:

```python
class FooHandler(Handler):
    spec: ClassVar[KindSpec] = KindSpec(
        kind="foo",
        title="...",
        description="...",
        supports_get=True,
        # Declare ALL required env vars here. The gate enforces
        # presence before calling __init__.
        requires_env=("FOO_API_KEY", "FOO_TENANT_ID"),
    )

    def __init__(self, *, hub: Hub) -> None:
        # By the time we land here, the gate has validated every
        # env in spec.requires_env is set non-empty. Read them
        # directly; a defensive re-check is OK as a guard against
        # drift between the gate's tuple and what __init__ consumes.
        import os

        self.api_key = os.environ["FOO_API_KEY"]
        self.tenant = os.environ["FOO_TENANT_ID"]
        ...
```

## Secrets: `requires_secret` (vault-resolved credentials)

For a credential rather than a plain env var — an API key or token that
resolves through the secrets vault — declare it in the sibling
`requires_secret` tuple instead of `requires_env`. The gate checks each name
via `secrets.is_available` (env → vault) before `__init__`, and an unresolved
secret surfaces on the `Kinds unavailable:` banner with a `missing secret …`
reason, exactly like a missing env var. Example: `patent` gates on the EPO
credentials this way, so the kind is hidden only where the vault can't supply
them — its `PRECIS_PATENT_RAW_ROOT` is a config-defaulted path, not a gate
(the capability-universalization dropped the incidental env gates).

A kind that calls an outside service sends every request through the
politeness core (`utils/http.py::with_backoff` plus a `POLICIES` entry); see
[Outbound calls are polite](invariants.md#outbound-calls-are-polite).

## Anti-pattern: inline boot-site gating

```python
# DON'T do this in precis/dispatch.py:boot()
foo_key = os.environ.get("FOO_API_KEY")
if foo_key:
    _gated(FooHandler, key=foo_key)
```

Reasons to avoid the inline check:

1. **Banner lies.** The cold-start `Kinds unavailable:` line
   reads `boot.loadabilities` to compute its content. An inline
   guard short-circuits *before* `_try`, so the kind has no entry
   at all — neither in `Kinds loaded:` nor in
   `Kinds unavailable:`. The operator can't tell the kind exists.
2. **Operator surprise.** When the env var is mis-typed
   (`FOO_API_TOKEN` instead of `FOO_API_KEY`), the inline guard
   silently skips the kind; the declarative gate surfaces
   `missing FOO_API_KEY`.
3. **Test surface.** Tests can override env via the dataclass
   constructor (`PrecisConfig(...)`) which feeds the gate; an
   inline guard would require monkey-patching `os.environ` from
   the boot site, which is fragile.
4. **Convergence.** The gate is the single source of truth for
   "should this kind load"; spreading the predicate across boot
   sites and handler `__init__` makes it hard to audit.

## When `requires_env` isn't enough

Some handlers need more than env-var presence (a live store, a
file root that exists, an optional Python dep that imports).
These remain inside the handler's `__init__`, raising
`InitError` with a message in the canonical `"<kind>: <reason>"`
shape:

```python
def __init__(self, *, hub: Hub) -> None:
    if hub.store is None:
        raise InitError("foo: store required")
    try:
        import optional_dep
    except ImportError as exc:
        raise InitError("foo: optional dep 'optional_dep' not installed") from exc
    self.store = hub.store
    self.dep = optional_dep
```

`_try` catches the `InitError` / `ImportError` and translates it
via `precis.kind_gate.loadability_from_exception` so the banner
reason reads cleanly (`store required`, `optional dep ... not installed`).

## Prohibition

The `PRECIS_KINDS_DISABLED` env var is parsed by
`precis.kind_gate.parse_disabled` into a frozen set and threaded
through `boot(..., kinds_disabled=...)` into every `_try` call
via the local `_gated` helper. The gate returns
`Loadability(loaded=False, reason='prohibited')` for any kind in
the set, regardless of resource availability — operator intent
wins over incidental env presence.

A wrapper found in the `precis.mcpd_kinds` entry-point group has no
handler at boot, so that gate never sees it.
`precis.mcpd.kinds.all_kinds` applies the same list to these wrappers, as
it does to `load`: a disabled one is not mounted, and a call to it is
refused as a kind the host does not have, whatever its arguments. The
list is read when the host is built, so a change takes effect at the
next start. `PRECIS_CORE_KINDS` has no effect on these wrappers.

See `precis-kinds-disabled-help` (agent-facing skill) for the
operator workflow.

## Copied databases

Boot reads copy completion through `precis.content.is_copied`, using
`precis.port.runner.Runner.copied` and the existing step ledger reader.
A missing ledger means the database has not been copied. A completed copy
freezes the old content tables: the gate refuses a handler whose
`KindSpec.uses_legacy_content` is true unless `core_kind_for` selects it.
The flag defaults to true, including for plugins; only handlers verified
to avoid the old content tables declare false. The verdict is
`Loadability(kind, False, "not on the new layout yet")`. `Kinds unavailable:`
names each such kind once and their shared reason once
(`precis.kind_gate.format_unavailable` groups kinds by reason). Lazy
construction uses the same boot verdict.
Untyped reads and searches use selected core handlers and refuse unavailable
kinds before legacy address, facet or search resolution.

## Core kinds are discovered

`precis.content.registry.entries()` is the one list of core kinds, and no
file holds it: a kind exists because its module exists. A built-in core kind
is a module of `precis.content.kinds`; a kind in another distribution names
its class in the `precis.content_kinds` entry-point group. `PRECIS_CORE_KINDS`
still decides which of them an installation serves, and a name in it that no
kind declares stops the boot.

A core kind is three new files, and a fourth when it removes statements on
the old tables. It edits no shared file.

| File | Content |
|---|---|
| `src/precis/content/kinds/<kind>.py` | One `ContentHandler` subclass: `type`, `code`, `spec` (`uses_legacy_content=False`) and declarations only (`data_keys`, `data_docs`, `default_tags`, `comment_type`, `terminal_statuses`, `release_*`, `owns_under`, `log_puts`, `derive_policy`, the render hooks). |
| `src/precis/mcpd/kinds/<kind>_core.py` | Generated: `uv run python scripts/gen_mcpd_wrappers.py --core --kind <kind>`. |
| `tests/test_content_<kind>.py` | `check_core_kind("<kind>", store, content_db)` from `precis.testing.content` in a `db` test, then the kind's own behaviour inside `served_copied(...)`. Where a record of the kind is not a plain titled text, also a module-level `seed(connection) -> Record`: the shared tests put that kind's records only through it. |
| `tests/content_sql_baseline.d/<kind>.json` | Only when the port removes statements on the old tables. Written by `uv run python -m tests.test_content_sql_ratchet --delta <kind>`; never by hand. |

A kind is in one of two states, and `check_core_kind` returns which:

- **served**: a port of a kind that boot already lists by its old handler
  and `precis.mcpd.kinds.KINDS` by its old wrapper. Once `PRECIS_CORE_KINDS`
  names it, boot builds the core handler and the host registers the core
  wrapper. The check proves it on a copied database with the old layout
  closed from the boot on.
- **declared**: a brand-new kind, with no old handler and no old wrapper.
  It is registered, its wrapper is generated and checked, and it breaks no
  other kind's test; nothing routes a request to it until boot and the
  wrapper table read the registry. Its test passes
  `check_core_kind("<kind>", store, content_db, expect="declared")`; without
  `expect` the check fails and says which of the two listings is missing.

Rules the registry and the kit hold:

- The module name is the kind (`-` becomes `_`). `code` and `spec.kind` are
  string literals in the class body (`kind=type` is read too), `spec` is a
  `KindSpec(...)` call, and the class names its base: `ContentHandler` or a
  shared base, brought in with `from ... import`. The registry reads all of
  that from source, so asking which kinds exist imports no handler. What the
  source does not prove is imported and checked on the class, and a shared
  test fails so the cost is seen.
- The module holds exactly one `ContentHandler` subclass with a `spec`. A
  helper module that is not a kind starts with `_`.
- Help text for a kind's own data keys is `data_docs` on the handler, each
  with its `e.g.`. `scripts/data/mcpd_content_glossary.toml` holds the shared
  door arguments only.
- The kind module and the modules of its bases import nothing from
  `precis.store`. The imports are read, so a docstring may name it.
- A data key may have any name, also one a retired call argument had
  (`reason`, `extent`); the ban on those names is about call arguments.
- The gate reads `requires_env`, `requires_secret` and `requires_setting`
  from the core handler's `spec` once the switch selects the kind, not from
  the old class boot lists it by.
- A kind module that cannot be read, or that claims a kind or a code another
  module claims, is left out and named by `precis.content.registry.broken()`.
  The other kinds keep working; a switch that names the kind left out stops
  the boot, and `tests/test_content_registry.py` fails on it by name.
  An import or plugin boundary catches `Exception` and logs it with the
  traceback; that is the form the blind-except ratchet exempts.
- A port that removes statements on the old tables never edits
  `tests/content_sql_baseline.json`: it records the fall in its delta file
  (the fourth file above). The release owner folds the deltas in with
  `--fold` at landing. A fold that was interrupted leaves
  `tests/content_sql_baseline.folding`; running `--fold` again finishes it.
  The `core.<table>` fence (`tests/content_core_sql_baseline.json`) takes its
  delta from the same `--delta <kind>` run, in
  `tests/content_core_sql_baseline.d/<kind>.json`.
  `--write` refuses while any delta file exists, so it cannot erase one.
- Shared tests (`tests/test_mcpd_wrapper_core.py`,
  `tests/test_copied_database_gate.py`) run every registered kind. A case
  whose id names a kind depends on that kind and on a fixed partner only, so
  a failure there is that kind's own. A port that fails one tells the
  coordinator; it does not edit the file.

Type rows are not declared beside the kind yet: a port that needs a type-row
change says so and waits; it adds no numbered file to
`src/precis/content/migrations/`.

## References

- `src/precis/kind_gate.py` — `parse_disabled`, `Loadability`,
  `gate`, `loadability_from_exception`, `format_unavailable`.
- `src/precis/dispatch.py:_try` — gate consumer; populates
  `Hub.loadabilities`.
- `src/precis/server.py:_kinds_unavailable_line` —
  banner renderer.
- `src/precis/protocol.py:KindSpec.requires_env` —
  declarative env-var requirement.
