---
id: precis-python-help
family: files
title: precis — navigate and edit Python codebases
summary: Python code navigation and edits — qualname or file/line addressing, ruff-gated writes
answers:
  - how do I point at a Python symbol or a line range?
  - I'm new to this repo — where do I start orienting?
  - how do I find every caller of a function?
  - how do I trace the call path from a console script entry point to a function?
  - how do I replace a function body by its qualname?
applies-to: python/get, python/put, python/edit, python/delete, python/link, search (t=python)
tags: orientation, addressing
kinds: python
status: active
---

# precis-python-help — navigate and edit Python codebases

Python codebases addressable as a graph: by file + lines, or by
qualname. Writes are gated through `ast.parse` + `ruff check --fix`
+ `ruff format` before atomic rename.

Don't paste files into context to orient. Use the map first, the
source last.

## What does a python id look like?
## Python address grammar — file/lines vs qualname
## How do I point at a Python symbol or line range?

Canonical output is `<repo>/<path>/<file.py>/<Class>/<function>`; `.py`
ends the file path. A module is `<repo>/<path>/<file.py>` and a package
is `<repo>/<path>/__init__.py`. Nested symbol names become successive
segments. Legacy forms below remain accepted as input.

Each displayed symbol includes `id@hash` and a signature snippet. Save both.
The hash is the first eight SHA256 hex digits of source after dedenting,
normalizing line endings and trimming trailing whitespace. Read it with
`get {"path": "python/get", "id": "repo/pkg/module.py/function@1234abcd", "snippet": "def function(arg):"}`.
A changed body says `changed since <hash>`. A missing id searches enabled
repos by hash, then the exact snippet, then its signature ignoring the
declared name; it says `moved to <id>` or offers ambiguous candidates.
References need no database table. Source views preserve literal source.

```text
Track A — file + lines:   <alias>/<rel/path>.py~L<a>-L<b>
Track B — symbol:         <alias>::<dotted.qualname>
                          <alias>/<rel/path>.py~<Class.method>
```

| Track | Form | Use when |
|---|---|---|
| A — coordinates | `precis/src/precis/cli.py~L42-58` or `~L120` | from a stack trace, grep, IDE |
| B — symbol | `precis::precis.cli.main` or `~Hub.register_ability` | durable; survives edits above |

The repo segment is a configured alias; list available aliases with
`get {"path": "python/get"}`. The legacy `::` separator introduces a dotted
qualname; `/` introduces a file path and `~` a selector inside it.

## Navigate the repositories available on this server

A server may discover repositories under a configured directory, using each
immediate git-repository child's name as its alias. Explicit roots win name
clashes. Ask a human operator to enable or mount additional repositories.
Listing roots does not index them; navigation indexes repositories on demand.
Unscoped searches consult all enabled static repositories. Imports, callers
and importers follow definitions across repositories, preferring the importing
repository when package names overlap.

Copied databases serve these reads and say `note anchors: not on core yet`.
Note-link anchors and saved `an<N>`/`ac<N>` operations refuse there; source
references with hashes and snippets remain available.

Sessions using the shared production MCP have no corpus of their local task
worktree. Its `main`, `precis`, and `catpath` roots expose server code; use local
grep for uncommitted edits. An explicit `wt-<tree name>` alias is usable only
on a server that indexes that worktree. The cold-build guidance below applies
after selecting an available root for the code you intend to read.

Read-only servers: when the server sets `PRECIS_PYTHON_READONLY` (the public
OAuth MCP does) every python write verb (put/edit/delete) refuses; reads are
unaffected.

Worktree aliases: when the server has `PRECIS_PYTHON_WORKTREES`, every git
worktree of the main checkout is a root `wt-<tree name>` (e.g.
`wt-validate-precis-python::pkg.mod.fn`), discovered live (about 5 s lag), no
restart. They are read-only (write verbs refuse; use your own Edit tool), built
lazily on first query, and stay indexed until unused for 24 h
(`PRECIS_PYTHON_WORKTREE_IDLE_HOURS`) or the tree is removed. A tree's very
first index re-parses every file (seconds for a big repo); the corpus snapshot
under `~/.cache/precis/python-index/` (`PRECIS_PYTHON_INDEX_CACHE` overrides,
`off` disables) re-warms later sessions and post-eviction reads from disk after
a stat revalidation, so only the first-ever read of a tree pays the parse. They
are NOT in the default cross-root
search; name one with `scope='wt-x'` (or `wt-x::pkg.mod`). Semantic vectors
are not warmed for them (cached vectors from main still hit). If the alias does
not resolve, fall back to `rg`/`grep` over Bash.

Cold builds: the first read on a never-indexed corpus pays one full
walk+parse (~seconds on a large tree; the summary line reports
`cold corpus: built in N s; later calls reuse it`); every later call
is a fast stat-check. A tree the listing discovers as *new* may
already be warming on a background thread when you first query it —
joining that build is normal. Pay the cold build once and stay on the
kind; do not drop to grep because the first call was slow.

A `cli` root, when the deployment mounts one, is the host's *installed*
`precis` package — the code `precis <cmd>` actually runs, which can be
older or newer than `main` (checkout) and `precis` (server image)
(gr520147). `cli::precis.<mod>.<sym>` keeps the same qualnames as `main::`;
file ids sit one level shallower (`cli/precis/handlers/x.py`). It is
read-only and searched only when named (`scope='cli'`).

## Which checkout did this result use?

Every successful Python read/search carries ONE summary line per consulted
root, right after the headline and before `Python content:`:

```
checkout: main@/path/to/main · corpus 480d4806 (2677 files, stat-checked, 0 parse errors) · git 1a726c44 clean (observed) — details: get {"path": "python/get", "id": "main", "view": "provenance"}
```

`corpus` is the first 8 hex of the indexed-bytes fingerprint; the Git part is
a separate observation and never certifies that the indexed bytes equal HEAD.
Reads of exactly one file add ` file <path> <8-hex digest>`. Non-default states
are upper-cased in the line: `DIRTY`, `dirty=UNKNOWN`, `git UNAVAILABLE`,
`PARTIAL` (Git), `PARTIAL WALK`, `PARSE ERRORS n`, `root UNAVAILABLE`,
`freshness UNKNOWN`; `(expected_root ok)` appears when you asserted one.
When the root's pyproject names a package the server's own pyproject
git-pins (`[tool.uv.sources]` `rev`/`tag`/`branch`, or a `pkg @ git+…@ref`
requirement), the line compares observed HEAD to the pin:
`PIN MISMATCH <pkg>: pinned <kind> <pin> indexed <head>` or
`pin <pkg> UNVERIFIED (<reason>)`; a match stays silent. A branch pin
verifies against remote-tracking refs — the complete branch path after
the remote name — never the local branch tip.
When the call itself paid a full corpus (re)build, the line also carries
`cold corpus: built in N s` (or `corpus refresh: reparsed n files in N s`,
`checked n files in N s` when the stat-walk was the cost) followed by
`later calls reuse it`.

Pinned roots (gr762343): when the server sets
`PRECIS_PYTHON_PIN_ROOTS` (comma-separated aliases; plan_tick pins
`main` of the fix-repo checkout), reads of those aliases answer a
materialized `refs/remotes/origin/main` tree — not the working tree.
Use it for builder checkouts whose HEAD moves between branches. On
access the server fetches (TTL-bounded), and when origin/main moved it
re-indexes the new tree before answering; the summary line then also
carries `pin refresh reparsed n files in N s`. A refresh that
overran its budget or a clone without origin/main degrades loudly:
`pin refresh CUT SHORT: …; pinned index is behind origin/main (at <sha>)`
(or `answered from the working tree` when no pinned tree exists yet).
The `view='provenance'` drill-down adds a `Pinned to origin/main:` line.
Writes never go through the pin — put/edit/delete keep targeting the
working tree.

Drill down with `view='provenance'` on an alias, file or symbol id: it renders
the full block (alias/root, corpus framing and full SHA256, freshness window,
reparsed/reused counts, index limitations, parse-error count, the exact
`Indexed file:` raw-byte hash and `indexed_at` for that file/symbol, and the
full Git state with branch, dirty scope and observation window, and the
`Pin:` verdict when the root names a pinned package). The corpus
hash frames sorted paths and exact indexed raw-byte SHA256 values; it excludes
non-Python files (extensionless files without a Python shebang), symlinks and hidden/skip directories, and is not a Git tree
hash. File/symbol source comes from the indexed snapshot; reused modules are
stat-checked, content not revalidated (shown in the drill-down). Walks and Git
observations are non-atomic. Entry discovery labels separately read project
metadata. Runtrace provenance does not attest executed bytes.

## Assert the expected root before indexing

`get {"path": "python/get"}` lists configured aliases and availability without indexing
every root. Assert a known alias's expected root before indexing:

```python
get {"path": "python/get", "id": "precis::pkg.mod.func", "expected_root": "/absolute/task/root"}
search {"t": "python", "q": "cache", "scope": "precis", "expected_root": "/absolute/task/root"}
```

`expected_root` requires an explicit alias id/scope and grants no access or
registration. Host paths use the worktree registry's configured
`PRECIS_PYTHON_GITDIR_MAP`: the path relative to that mount must identify the
same checkout. Exact server paths also work; unknown mount prefixes are not
guessed, and a different tree still refuses. On mismatch the ack's `next`
names the alias that does resolve to the expected root — substituted into
your id/scope as a callable `get`/`search` — when one exists (worktree
aliases included, unless a static root of the same name shadows the alias:
that name resolves to the static checkout, so it is never recommended);
otherwise inspect the alias with
`get {"path": "python/get", "id": "<alias>"}` without `expected_root`,
or use local Read/`rg` (Bash) for your tree. Roots are
registered at server construction; there is no request-time arbitrary-path fallback. Do not bind
production to an unreviewed mutable task checkout or edit through another root.

```python
get {"path": "python/get", "id": "precis"}  # repo overview
get {"path": "python/get", "id": "precis/src/precis/cli.py"}  # file outline
get {"path": "python/get", "id": "precis/src/precis/cli.py~L120"}  # one line (Track A)
get {"path": "python/get", "id": "precis/src/precis/cli.py~L96-130"}  # line range
get {"path": "python/get", "id": "precis/src/precis/service.py~Hub"}  # local symbol (Track B)
get {"path": "python/get", "id": "precis/src/precis/service.py~Hub.register_ability"}
get {"path": "python/get", "id": "precis::precis.service.Hub.register_ability"}  # qualname shortcut
```

Ambiguous qualnames return `BadInput` with `options=` listing every
matching qualname.

Nested functions are symbols: `outer.inner`, method-nested
`Class.meth.helper`. A repeated nested name under one parent gets
`name#2`, `name#3` in source order. File outlines show top-level defs
only; reach nested ones by qualname.

## Find the right place to start
## I'm new to this repo — where do I begin?
## Orient in an unfamiliar Python codebase

```python
search {"t": "python", "q": "cache attribution", "scope": "precis"}
search {"t": "python", "q": "stale data cache invalidation", "scope": "precis", "page_size": 10}
```

Default search is hybrid: lexical score fused with embedding similarity
of each symbol's qualname + signature + first docstring paragraph, so
paraphrases ("stale data" -> cache invalidation) find symbols that share
no words with the query. A query that is a substring of a qualname still
ranks that symbol first. Hits are canonical addresses you can paste as
`id=`; `sim=` shows the semantic similarity. `mode='lexical'` /
`mode='semantic'` use one half only. Test-file symbols and nested defs rank
below prod symbols (demoted, not hidden) unless `q` contains "test" or
`scope` is a test path.

The symbol index is built in the background after server start. Until it
is ready (or with no embedder configured) the answer is lexical-only and
a one-line `(...)` note under the headline says so; retry in a minute for
semantic hits. Status: `python_vector_warmup` in `precis-status`.

## Read a file or a symbol
## Open Python source

```python
get {"path": "python/get", "id": "<alias>"}  # repo overview
get {"path": "python/get", "id": "<alias>", "view": "toc"}  # module/package tree
get {"path": "python/get", "id": "<alias>", "view": "entries"}  # console scripts + __main__
get {"path": "python/get", "id": "<alias>/<path>.py"}  # file outline (default)
get {"path": "python/get", "id": "<alias>/<path>.py", "view": "outline"}  # outline w/ type annotations
get {"path": "python/get", "id": "<alias>/<path>.py", "view": "source"}  # raw source
get {"path": "python/get", "id": "<alias>::<qualname>"}  # signature + docstring + callers + callees
get {"path": "python/get", "id": "<alias>::<qualname>", "view": "source"}  # body verbatim
```

Every symbol view shows parent, callers, callees, raises — one call,
many edges traversable.

`::` resolves indexable symbols only — modules, classes, functions,
methods. `pkg.__init__` resolves to the package's `__init__.py`
module. Extensionless scripts whose first line is a Python shebang
(`scripts/round`) are indexed too: address them by path without a suffix
(`<alias>/scripts/round~cmd_x`) or by qualname (`<alias>::round.cmd_x`).
A module-level constant or an import-bound name is not one; a
miss there names what the leaf actually is and the file/lines read
(`<alias>/<file>.py~L<a>-L<b>`, `view='source'`) that shows it.

## Views

| View | What it shows |
|---|---|
| (default for repo) | package tree |
| (default for file) | imports + class/function tree |
| (default for symbol) | signature + docstring + decorators + raises + callers + callees |
| `toc` | repo-wide module/package tree |
| `outline` | per-file outline with type annotations |
| `source` | raw source for the resolved region |
| `entries` | console scripts + `__main__` guards |
| `callgraph` | entry-rooted static call tree (needs `"entry": "<entry>"`); a module entry lists its top-level callables |
| `provenance` | checkout/corpus/Git detail for an alias, file or symbol id |
| `runtrace` | dynamic trace; gated by `PRECIS_PYTHON_ALLOW_EXEC=1` |
| `callers` | call sites that reference a symbol (`<alias>::<qualname>`) |
| `importers` | modules that import a module (`<alias>::<module>`) |
| `imports` | what a module imports, in-repo vs external |
| `tests` | ranked test nodeids for a file or symbol, evidence-labelled |
| `impact` | bounded change impact: symbol diff, callers/importers, tests, docs |
| `params` | per-param table of a function/method (signature + docstring docs) |

## Check a function's parameter contract (`view='params'`)

```python
get {"path": "python/get", "id": "<alias>::<qualname>", "view": "params"}  # all params
get {"path": "python/get", "id": "<alias>::<qualname>~<param>"}  # one param's full doc
get {"path": "python/get", "id": "<alias>::Board.net", "view": "params"}  # short qualname ok
```

`view='params'` answers "what do I pass here?" — the AST signature
merged with the docstring's param docs (Google, Sphinx `:param:` and
NumPy styles all parse) as a table:

```
params[3]{name	hint	default	doc	line}
```

Columns: `name` (bare arg name; `self`/`cls` dropped), `hint`
(annotation, docstring type as fallback), `default` (as written),
`doc` (first sentence only), `line` (signature line). `*args`/`**kw`
appear under their bare names.

The `~<param>` selector gives one param's **full** multi-line doc plus
its hint/default/drift — use it when the one-line cell isn't enough.

A *short* qualname (`Board.net` instead of `pkg.mod.Board.net`)
resolves when unambiguous; an ambiguous one answers with the candidate
list — pick a full `::` id from it.

Drift shows under the table: `documented, not in signature` (stale doc
entry) and `no doc entry` (signature arg left undocumented). Doc-only
params still answer `~<param>` with their doc.

Not for: classes/modules (no signature — use `view='outline'`); bodies
and prose (`view='source'` / default symbol view).

## Orient around one symbol — the fisheye ladder (`extent=`)

```python
get {"path": "python/get", "id": "precis::precis_pathway.runner.run_kinetics_subprocess", "extent": "fisheye+1hop"}
```

The same `extent=` ladder every kind answers (`precis-fisheye-help`),
on `<alias>::<qualname>` or `<alias>::<module>` (a file id focuses its
module). Each rung strictly contains the previous:

| `extent=` | Shows |
|---|---|
| `kwd` | one-line bookmark (qualname, kind, file:lines, first doc line) |
| `summary` | signature + first docstring line — alone |
| `verbatim` | the focus **in full**: signature + whole docstring (+ methods/members) |
| `fisheye` | `verbatim` + the module's member list around it (the reading-order analogue; a module focus lists its sibling modules) |
| `fisheye+1hop` | `fisheye` + ring 1 — callers, callees, the package `__init__` gloss, the referencing tests (evidence-labelled) — each at signature + first docstring line |
| `fisheye+2hop` | `+1hop` + ring 2 — one edge further within the focused repo, plus file-mates — short references |

Ring 1 follows callers, callees, imports and importers across enabled static
repos. Ring 2 expands same-repo neighbours; open a foreign row's canonical id
to continue in that repository. Worktree eyes retain their single-root scope.

Every ring section states its character budget (`≤N chars`, ~4 per
token) and overflows with a `… +N more` line naming the view that
expands it — never a silent cut. `+recall`, `q=` and `ring=` are
refused with a next step: semantic proximity is
`search {"t": "python", "q": "<q>"}`.

The same eye renders in the browser at `/python/<alias>::<qualname>`
(e.g. `/python/main::precis_pathway.runner.run_kinetics_subprocess`) —
the identical handler output with every caller/callee/test/member a
link that re-centres the eye, plus the rung row, a `view='source'`
toggle and a `mode='pattern'` search box at `/python/` (gr499107).

## Cite a source range with a code anchor

Read two or three lines by file range and use the mint call printed beneath
the source. Outline, source and callers views list existing handles beside
their symbols. Cite the `an<N>` handle in findings and gripe comments.

```python
create {"path": "python/put", "mode": "anchor", "id": "main/src/precis/dispatch.py~L12-L14", "note": "dispatch entry"}
get {"path": "python/get", "id": "an123", "view": "meta"}
```

Mint reuses the handle when its recorded snippet still matches inside the
same repository and symbol and overlaps the selected range. A separate
range can name a separate observation.

Use `bare` for the current location, `context` for surrounding source,
`meta` for the recorded repository, symbol, commit and gripe comments,
and `fisheye` for callers and callees. A registered worktree can be selected
with `"checkout": "wt-<tree>"` when it belongs to the recorded repo.
Moved candidates, stale results and re-verification flags call for checking
the current code before relying on the citation.

## Link a note to a Python symbol

Write `python:<qualname>` (e.g. `python:precis.handlers.python.PythonHandler`)
in a note or draft body to cite a symbol (a dotted qualname — a bare
`python:word` stays prose). The qualname is validated
against the live index and an anchor ref is minted on first mention;
`create {"path": "python/link", "id": "<qualname>", "target": "<target>"}` adds or removes an edge
by hand. As an explicit `target=` (e.g.
`create {"path": "draft/link", "id": "<draft>", "target": "python:main::precis.reading.asked.f", "rel": "derived-from"}`) the `python:<alias>::<qualname>` handle a search row
prints requires a registered static root. Add checks the symbol in that
root. Unlink checks the alias and can remove an edge after the symbol
leaves the index. Roots with the same qualname share one stored anchor.
A `python:<module>::<member>` spelling — `::` joining a dotted module
path to its member, e.g. `python:precis.reading.asked::queue_asked_term`
— resolves to the joined qualname `precis.reading.asked.queue_asked_term`
when that symbol exists, and refuses like an unregistered root when it
does not — the member alone is never resolved. `create {"path": "python/link", "id": "pkg.mod::member"}` takes the same form. Configured root aliases take
precedence. A missing checkout makes its alias fail on both add and
remove; a hub booted while the checkout was missing never accepts the
root later — its registration state is fixed at boot, so re-boot to pick
the root up.
Body mentions take the bare `python:<qualname>` form.
Citing notes show as a `notes citing this symbol` section at
`extent='fisheye+1hop'` and on a plain symbol get (capped at 8 rows;
the rest are counted, not listed).

When the code is renamed or purged the anchor survives: get on the old
qualname returns a `gone` stub with did-you-mean renames and the notes
that still cite it, instead of a bare NotFound. Quote `python:<qualname>`,
never the anchor's `py<N>` handle — it does not decode.

## What does this change touch?

```python
# Diff a revision pair (head defaults to the working tree — uncommitted
# bytes get exact sha256 fingerprints):
get {"path": "python/get", "id": "precis", "view": "impact", "base": "origin/main", "head": "HEAD"}
get {"path": "python/get", "id": "precis", "view": "impact", "base": "HEAD~1"}
# Scope to one file:
get {"path": "python/get", "id": "precis/src/precis/utils/link_target.py", "view": "impact", "base": "HEAD~1"}
# Or take one symbol as the change (no diff):
get {"path": "python/get", "id": "precis::precis.utils.link_target.parse_link_target", "view": "impact"}
```

Sections: changed symbols (`signature` / `removed` / `body` / `added` /
`moved`, in that order; symbols whose lines only shifted collapse into
one `shifted` line and seed no fan-out), bounded transitive callers and
importers (`depth` 1-6, `max_results` 1-200; a transitive
caller reads `reaches X via a -> b`), affected tests (same evidence
ladder as `tests`), and docs/skills naming the qualname. Fingerprints
list only files whose bytes differ from `HEAD`.
`Unknowns:` lists unresolved dynamic dispatch, unparsed files and
unscanned roots — fan-out always runs on the indexed worktree, so a
`head=` revision diff labels that caveat. Git reads are plumbing only;
nothing executes source.

## Which tests cover this symbol?

```python
get {"path": "python/get", "id": "precis::precis.utils.link_target.parse_link_target", "view": "tests"}
```

Each row is a pytest nodeid labelled with evidence and confidence —
strongest first: `measured` (per-test `.coverage` contexts verified
against indexed bytes via `.coverage.precis.json`) > `strong` (direct
call) > `medium` (indirect through helpers/fixtures within
`depth`, default 3; the row names its `via` chain) > `low` (imports only) > `lowest`
(name match). A `coverage:` line names the DB state; absent or
unverifiable means static evidence only — never complete coverage.
`Run:` lines give the exact `scripts/test <nodeid>` invocations.
Produce measured evidence with `scripts/test --coverage` (opt-in; the
default gate does not write per-test contexts). Bounds:
`depth` 1-6, `max_results` 1-100.

## Map a stack trace to a symbol
## I have a line number — what symbol is it in?

```python
get {"path": "python/get", "id": "precis/src/precis/service.py~L444"}
# Response resolves L444 → boot (lines 444-612). Then:
get {"path": "python/get", "id": "precis::precis.service.boot"}
```

A Track-A read ends with `range: L444-444 sha=1a2b3c4d` (see "Edit by
line range") and an `Enclosing symbol:` note naming the innermost
symbol(s) and a `Next:` to open it. `view='source'` on a symbol prints the
same `range:` line for its span.

## Trace a boot path
## How does the `precis` entry point reach this function?
## Walk the call graph from a console script

```python
get {"path": "python/get", "id": "precis", "view": "entries"}
# → entry: precis.cli:main  (setuptools shorthand)

get {"path": "python/get", "id": "precis", "view": "callgraph", "entry": "precis.cli.main:main", "depth": 3}
```

`callgraph` resolves on the fully-qualified form
(`precis.cli.main:main`), not the setuptools shorthand
(`precis.cli:main`). If the shorthand returns a stub, expand it.

Arguments for `callgraph` / `runtrace`:

| Key | View | Default |
|---|---|---|
| `entry` | both | required (`'module:func'` or `'module.func'`) |
| `depth` | `callgraph` | 3 (1–10) |
| `cross_repo` | both | False |
| `argv` | `runtrace` | `[]` |
| `env` | `runtrace` | inherits |
| `timeout` | `runtrace` | 10s (1–60) |
| `max_events` | `runtrace` | 2000 (1–1_000_000) |
| `expand_stdlib` | `runtrace` | False — folds stdlib subtrees by default |

## Find every caller of a function
## Who calls this symbol?

```python
get {"path": "python/get", "id": "precis::precis.service.Hub.register_ability"}
# Default symbol view includes Called by: and Calls: sections.

get {"path": "python/get", "id": "precis::precis.service.Hub.register_ability", "view": "callers"}
# One row per call site: r::<caller-qualname>  file:line.
```

`callers` lists resolved edges first, then unresolved call sites with
the same method name (`handler.search(...)` where the receiver's type
isn't tracked) as a labelled lead; bare same-name calls that resolve
nowhere are listed as leads too. Calls through function-local imports,
inside lambdas (credited to the enclosing function) and inside nested
functions resolve. No type inference, no MRO walk; `getattr` dispatch
is invisible.

## Who imports this module, and what does it import?

```python
get {"path": "python/get", "id": "precis::precis.handlers.python", "view": "importers"}
get {"path": "python/get", "id": "precis::precis.handlers.python", "view": "imports"}
```

`importers` rows are `r::<module>  file  [bound names]`. Imports inside
function bodies (nested functions included) are listed as
`name (in <func>)`. Not indexed: imports in classes defined inside
functions, `exec`, `importlib.import_module`.

## Find symbols by decorator, async, or regex

```python
search {"t": "python", "mode": "pattern", "q": "async @router\\.get"}
```

`mode='pattern'` ANDs whitespace-separated terms: `async`, `@regex`
(matches a decorator), or a regex on qualname / signature. Same
`scope=` and `page_size=` as the lexical search. A multi-word
natural-language query ANDs every word to zero — when that happens
the search retries the identifier-like terms (longest first) itself
and reports `query narrowed to '<term>'`; on a still-empty result the
`Next:` block suggests a bare-symbol `mode='hybrid'` retry.

## Find every use of a string value
## Who reads this enum/kind/status string?

```python
search {"t": "python", "mode": "literal", "q": "keepout"}
```

`mode='literal'` (alias `verbatim`) matches `ast` string constants by
their whole VALUE inside function, class and module bodies — enum tags
(`'keepout'`, `'STATUS:open'`), config keys, dispatch strings — and
returns each hit's enclosing symbol with `file:line`. The question
"every reader of this enum value" is exhaustive here: quotes on `q`
are optional (`'"keepout"'` == `'keepout'`), a fragment inside a longer
string is NOT a match (that is a text search — grep stays right), and
docstrings/values that merely contain the needle don't hit.

Pick the mode by the question: a name you can half-type → `lexical`;
a concept or paraphrase → `semantic` (or default hybrid); a structural
predicate (`async`, `@deco`, qualname regex) → `pattern`; a string
VALUE → `literal`.

## Edit a symbol by qualname
## Replace a function body — preferred edit form

```python
create {"path": "python/edit", "id": "precis::precis.service.Hub.handler_for", "text": "    def handler_for(self, kind: str) -> Any | None:\n        \"\"\"Return the handler registered for ``kind``, or None.\"\"\"\n        return self.handlers.get(kind)", "mode": "replace"}
```

```text
replaced precis.service.Hub.handler_for (lines 204-206 → 204-206)
ast.parse:           ok
qualname preserved:  ok
ruff:                no changes
```

Qualnames survive file moves and re-orderings — prefer this form.
The response gives the **post-format** line range; use those in
follow-ups.

## Edit by line range
## Replace lines when I have line numbers

Prefer qualname edits (above); they are position-independent. Use line
ranges only when you have coordinates, and guard them: read, note the
`range: L<a>-<b> sha=<8hex>` line, pass it back as `base_sha=`.

```python
get {"path": "python/get", "id": "precis/src/precis/service.py~L204-206"}
# ... range: L204-206 sha=1a2b3c4d

create {"path": "python/edit", "id": "precis/src/precis/service.py~L204-206", "text": "        return self.handlers.get(kind)", "mode": "replace", "base_sha": "1a2b3c4d"}
```

```text
range: L204-204 sha=9f8e7d6c
relocated: L204-L206 -> L207-L209 (content moved by 3 lines down)
replaced lines 204-206 -> 204
ast.parse:       ok
```

`sha` = first 8 hex of sha256 over the exact bytes of those lines
(newlines included, `\n`-normalised). Works with replace, find-replace
and insert, and `dry_run`. `destroy {"path": "python/delete", "id": "...~L<a>-<b>", "base_sha": "<base_sha>"}` takes the same guard with the same semantics and messages.
- Lines still hash to `base_sha`: edit applies as addressed.
- They moved (lines inserted/removed above): if exactly one same-length
  run hashes to it, the edit lands there and says `relocated: ...`.
- Changed, or several runs match: refused, file untouched; the error
  gives the current sha, the matches, and a `Next:` to re-read (or edit
  the enclosing symbol by qualname).
- No `base_sha`: applies as addressed, plus a `hint:` line. The edit
  response's `range:` line (located in the post-format file, even if ruff
  changed lines elsewhere; `range: unknown after formatting — re-read` if it
  cannot be located) is the sha for chaining the next guarded edit.

Line numbers are 1-indexed, inclusive both ends (vi/sed/GitHub
permalink convention). `L120-128` is 9 lines; `L120` is one.

## Surgical edits inside a function
## Rename one call site, fix one literal

```python
# Anchored rename within one symbol.
create {"path": "python/edit", "id": "precis::precis.service.boot", "mode": "find-replace", "find": "deprecated_call(", "text": "new_call(", "match": "all"}

# Disambiguate via surrounding context.
create {"path": "python/edit", "id": "precis/src/precis/service.py", "mode": "find-replace", "find": "name", "before": "len(", "after": ")", "text": "full_name"}

# Insert adjacent to an anchor.
create {"path": "python/edit", "id": "precis/src/precis/service.py", "mode": "insert", "find": "    return x + 1\n", "where": "after", "text": "\n\ndef twice(x: int) -> int:\n    return x * 2\n"}

# Span delete — text='' is the delete idiom.
create {"path": "python/edit", "id": "precis::precis.service.Hub.handler_for", "mode": "find-replace", "find": "    # TODO: revisit\n", "text": ""}
```

The selector decides the search region: `~L20-L40` scopes the
range; `~func` or `::pkg.mod.func` scopes one symbol; bare file id
scopes the whole file. `match='unique'` is the default — multiple
matches return every candidate's line number with a hint to add an
anchor. Use `match='all'` / `match='first'` to override.

Pass `dry_run=True` to preview gates without writing; `dry_run='full'`
emits the post-edit region. Full grammar in `precis-edit-help`.

## Create a new file
## Append a new top-level function

```python
# Create.
create {"path": "python/put", "id": "precis/src/precis/handlers/audit.py", "text": "\"\"\"Audit handler.\"\"\"\nfrom precis.protocol import Handler\n\n\nclass AuditHandler(Handler):\n    pass\n", "mode": "create"}

# Append a top-level function.
create {"path": "python/edit", "id": "precis/src/precis/service.py", "text": "\n\ndef registered_kinds(hub: Hub) -> list[str]:\n    \"\"\"Snapshot of every kind currently registered on ``hub``.\"\"\"\n    return sorted(hub.kinds)\n", "mode": "append"}
```

`mode='create'` refuses to overwrite; use `mode='replace'` on a
bare file id to swap a whole file.

## Delete a method
## Drop a symbol from a class

```python
destroy {"path": "python/delete", "id": "precis::precis.service.Hub.deprecated"}
```

```text
deleted precis.service.Hub.deprecated (lines 145-152)
ast.parse:           ok
qualname removed:    ok
ruff:                2 changes
  - removed 1 unused import (`json`)
  - 1 whitespace adjustment (format)
```

Whole-file delete is rejected — that's `rm` / `git rm` territory.
precis manages content; delete the file with your OS tool and the
next `python/get` soft-deletes the ref.

## Write gates and what can go wrong
## What does the AST + ruff pipeline check?

Every write runs `ast.parse` → `ruff check --fix` → `ruff format`
before atomic rename. If ruff modifies, the response itemises the
changes (which import was unused, which `__all__` was re-sorted) so
you learn style mismatches one write at a time.

| Problem | Response |
|---|---|
| Replacement doesn't parse | `BadInput("ast.parse failed: <error>")` — file untouched |
| Edit drops a qualname from the addressed region | `BadInput("qualname(s) dropped: Class.method_b, …")` — pass `allow_rename=True` to override |
| Renaming a `def` line via `mode='edit'` | Rejected unless `allow_rename=True` |
| Indentation mismatch | Replacement spliced verbatim; supply correct indent (use `view='source'` first) |
| Line range out of bounds | `BadInput("line range L<a>-<b> outside file (1–<n>)")` |
| Empty range (end < start) | `BadInput("empty range: end < start")` |

The drop check is a set-diff: every qualname inside the addressed
region before the edit must still exist after. Catches accidental
renames and accidental deletions when copying a class body.

## Workflow: read → modify → write

```python
get {"path": "python/get", "id": "precis::precis.utils.link_target.parse_link_target", "view": "source"}
# returns indented body
# modify locally
create {"path": "python/edit", "id": "precis::precis.utils.link_target.parse_link_target", "text": "<modified source>", "mode": "replace"}
```

Step 1 returns native indentation; step 3 takes it back verbatim —
indentation is preserved by construction.

You handle yourself: imports (add via a separate `python/edit` at file
top), cross-file rename (delete + create + reference updates), and
commits (working tree is left dirty).

## See also

- [[precis-files-help]] — shared file address grammar
- [[precis-edit-help]] — anchored find-replace + insert grammar
- [[precis-markdown-help]] — .md block grammar
- [[precis-overview]] — verbs and kinds
