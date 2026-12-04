# Convention — durable code citations

## Persisted code anchors

Cite code in gripe comments and findings by its `an<N>` handle. Read a
two- or three-line Python source range, then use the mint call printed
under it. Minting reuses the existing handle when its snippet overlaps
the selected range in the same repository and symbol.

```python
create {"path": "python/put", "mode": "anchor", "id": "precis/src/precis/dispatch.py~L12-L14"}
get {"path": "python/get", "id": "an123", "view": "meta"}
```

Mint also returns the immutable observation's `ac<N>` handle. Both
handles open through the Python kind. The default `bare` view shows the
current location. `context` shows surrounding source, `meta` shows the
recorded repository, symbol, commit and citing gripe comments, and
`fisheye` shows the symbol's code edges. A unique exact match can move
across files. Multiple matches make the anchor stale. Check the current
source before relying on a stale or re-verify citation.

## Checkout-local citations

**Cite code by symbol in tracked docs.** For a checkout-local citation, a
reference like `workers/review.py:308` rots the moment anyone edits above line
308. Instead write a **durable anchor** — the repo-relative file plus the
symbol's dotted qualified name:

```
path/to/file.py::Qual.name
```

`Qual.name` is Python's `__qualname__` shape: a module-level `function`, a
`Class`, or a `Class.method` (nested: `outer.inner`, `Class.Inner.method`).
Examples:

```
src/precis/workers/review.py::run_review_pass
src/precis/dispatch.py::Hub.register_ability
src/precis/store/types.py::Tag.open
```

## The tool — `scripts/coderef`

```sh
scripts/coderef resolve <anchor>…        # anchor -> clickable file:line
scripts/coderef anchor  <file.py:LINE>   # a line you have -> the durable anchor
scripts/coderef check   <paths…>         # DRIFT: anchors whose symbol no longer resolves (tree-wide, high-signal)
scripts/coderef check --bare <file>      # + UPGRADE nudges: bare file.py:line refs, with the anchor to use (point-of-use)
scripts/coderef outline <file.py>        # local imports, definition signatures, spans and anchors
scripts/coderef outline <file.py> --symbol Qual.name  # exact decorated source for one class/function
```

- **Authoring:** grab the durable form from a line you're looking at —
  `scripts/coderef anchor <file.py>:<line>` → `…::Hub.register_ability`.
- **Reading/clicking:** `scripts/coderef resolve …::Hub.register_ability`
  → `<file.py>:<line>` (jump to it). A bare `method` resolves too if it's
  unambiguous; otherwise the tool lists the candidates to qualify.
- **Keeping it true:** `scripts/coderef check docs` (drift-only, tree-wide) flags
  any written anchor whose symbol no longer resolves — a renamed/removed symbol is
  drift to fix, or a deliberate cite of since-removed code you leave. `--bare` on a
  single file additionally lists bare `file.py:line` refs with the anchor to replace
  each (the authoring nudge — point-of-use, kept out of the tree-wide run so it isn't
  a firehose). Advisory — never a gate — wired into `/whatneedsdoing`'s hygiene wave
  next to `memory-lint` / `backlog-lint`.
- **Local fallback:** when the Python kind serves another checkout or the file
  is unindexed, use `outline` to inspect one local file, then `--symbol` to read
  a chosen class/function (exact or unique-suffix name). File mode shows import
  source at module scope and nested definition signatures; symbol mode preserves
  decorators, indentation and local imports. Neither executes the target.
  `scripts/coderef imports` still answers the module dependency graph question.

## Rules that keep it from rotting — or nagging

- **Anchor in citation surfaces only:** `docs/` (design, ADRs) and the memory
  index. **Not** inline code comments — a `:line` there sits next to its target
  and moves with it; nagging those is pure noise.
- **Python only (v1).** The repo is ~all Python; `ast` gives exact, dependency-
  free resolution. A non-`.py` reference stays a bare path (no symbol). Resolvable
  symbols: functions, methods, classes, and **module-/class-level constants**
  (`ingest_oracles.py::_BUILTIN_TAG`) — locals inside a function body are not
  addressable. Paths are **repo-relative** (`src/precis/…`), not `src/precis`-
  relative shorthand — that's what `check` validates.
- **`ast`, not the semantic index.** `scripts/coderef` is deterministic exact
  resolution. The precis `python` kind
  (`search {"t": "python", "mode": "pattern", "q": "<q>"}`) is for *discovery* — finding
  the symbol before minting a persisted anchor. Checkout-local citation
  checks work without a running MCP.
- Line numbers are fine in throwaway chat and terminal output (they're clickable
  there and die with the message). This convention governs what gets *written
  down* to be read later.

## No git shas in tracked files

Never write a commit sha into `docs/`, memory spec nodes, docstrings or
`src/precis/data/skills/` (Reto: "git knows the hash, blame shows, this is just
churny"). State status qualitatively ("shipped", "landed", "shipped (dark)");
`git blame`/`git log` carry provenance. A sha rots when the line moves or the
item is squash-merged. Dependencies that move fast resolve live at build time,
no sha pins in prose. Exception: `autocatpath` is pinned by full git `rev` in
`pyproject.toml` (`[tool.uv.sources]`); `scripts/build-image` reads the locked
sha from `uv.lock` as `AUTOCATPATH_REV`. The catpath agents bump that pin
(`.claude/fleet/authority.md`).
