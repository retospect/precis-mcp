"""PythonHandler — slug-addressed Python codebase navigator.

Read-only in slice 4 (slice 6 turns on `put`). Backed by an in-memory
`RepoCache` (no DB persistence — see `precis.python_index` for the
rationale).

Address grammar accepted by `get`:

    None                           → list registered roots
    '/'                            → list registered roots
    <alias>                        → repo overview
    <alias>/<file.py>/<Class>/<method> → canonical symbol
    <canonical-id>@<8-hex-hash>     → stored source reference
    <alias>/<rel/path/to/file.py>  → file outline (default)
    <alias>/<file>~La-Lb           → line range (Track A; L-prefixed)
    <alias>/<file>~Sym             → local symbol selector (Track B)
    <alias>/<file>~Class.method    → local symbol selector (Track B)
    <alias>::<dotted.qualname>     → symbol drill-down (cross-ref)
    <alias>::<dotted.qualname>~<param> → one param's full doc

Views: ``toc`` (repo-level), ``outline`` (file/symbol; default),
``source`` (file or symbol body), ``callgraph``, ``entries``,
``runtrace``, ``callers`` / ``importers`` / ``imports``, ``provenance``,
``tests`` (evidence-labelled test discovery), ``impact`` (bounded
change impact over a git revision pair or a changed symbol), ``params``
(per-param TOON table of a function/method's signature merged with its
docstring docs).

The kind also answers the fisheye ladder: ``get(kind='python',
id='<alias>::<qualname or module>', extent=<rung>)`` routes through
``Handler.eye`` to the override below — the focus in full, the module's
member list at ``fisheye``, callers/callees/package-gloss/tests at
``+1hop`` (signature + first docstring line) plus the inbound notes
citing the symbol (its lazy anchor ref's ``links`` — gr702978), the
second hop as names at ``+2hop``; per-section char budgets in
``_python_eye`` (gr498663).

Refresh on access (gr762343): every read revalidates the consulted
root's index against the current file stats (size/mtime/ctime —
``RepoCache``), so files edited since the last read are re-indexed
before the answer.  Aliases listed in ``PRECIS_PYTHON_PIN_ROOTS``
additionally answer a materialized ``refs/remotes/origin/main`` tree
instead of the working tree — the right reading of a builder checkout
whose HEAD moves between branches; the summary line of such a read
names the pinned sha and says when a refresh happened or was cut
short (``_python_pin``).

Symbols are linkable from notes: a ``python:<dotted.qualname>`` mention
in a note/draft body mints a lazy anchor ``refs(kind='python',
slug=<qualname>)`` row on first mention (validated against the code
index — an unknown qualname never mints), the mention edge lands on
that anchor, and get/eye show the inbound notes. Code can go away: a
linked symbol that drops out of the index renders a "gone" stub (anchor
handle, where it was last seen, its notes, and did-you-mean rename
hints) instead of a bare NotFound. The ``link()`` verb takes a
qualname id and a generic ``kind:identifier`` target.

Canonical output uses repository/file/local-symbol paths. Source hashes and
signature snippets re-find moved definitions across enabled indexes; a renamed
definition uses the saved signature with its declared name normalized and
returns candidates on ambiguity. ``PRECIS_PYTHON_REPOS_DIR`` adds immediate
git-repository children to explicit roots, which take precedence. Listing stays
lazy; reverse navigation consults other repos only when queried. On copied
databases note anchors are omitted with a disclosure. Anchor writes and stored
anchor reads refuse: core's free-text anchor note is not a note-to-symbol edge.
"""

from __future__ import annotations

import ast
import dataclasses
import difflib
import json
import logging
import os
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from precis.config import cache_root
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers import _python_anchors as anchors
from precis.handlers import _python_callgraph as cgraph
from precis.handlers import _python_entries as entries_mod
from precis.handlers import _python_eye as peye
from precis.handlers import _python_impact as impact_mod
from precis.handlers import _python_params as pparams
from precis.handlers import _python_render as render
from precis.handlers import _python_reverse as reverse
from precis.handlers import _python_runtrace as rtrace
from precis.handlers import _python_tests as ptests
from precis.handlers import _python_write as write
from precis.handlers._eye import EYE_NEXT
from precis.handlers._mode_help import require_mode
from precis.handlers._python_pin import (
    PIN_ROOTS_ENV,
    PinDecision,
    RootPinner,
    parse_pin_roots,
)
from precis.handlers._python_provenance import (
    _obs_seconds,
    empty_root_reason,
    indexed_file,
    note_file,
    note_index,
    note_pin,
    with_provenance,
)
from precis.handlers._python_semantic import SemanticIndex, rrf
from precis.handlers._python_worktrees import WorktreeRegistry
from precis.handlers._python_ws import (
    WorkspaceRoots,
    render_placed,
    render_placed_row,
)
from precis.handlers._readonly_fs import translate_readonly_fs as _translate_readonly_fs
from precis.handlers._roots import parse_alias_roots
from precis.handlers.plaintext import _require_find_and_text
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.python_index import ModuleIndex, RepoCache, RepoIndex, Symbol
from precis.python_index.address import (
    _parse_id,
    _ParsedId,
    qualname_id,
    reference,
    resolution_notes,
    snippet_key,
    symbol_hash,
    symbol_id,
    symbol_snippet,
)
from precis.python_index.indexer import _qualname_for_file, index_module_bytes
from precis.response import Response
from precis.utils import handle_registry
from precis.utils.edit_resolve import (
    EditOp,
    apply_edit,
    classify_diff_hunks,
    format_unified_diff,
    normalize_dry_run,
    render_dry_run_full,
    render_dry_run_header,
)
from precis.utils.env import env_int
from precis.utils.eye_render import parse_extent
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.search_header import format_search_headline
from precis.workers.working_set import Extent

log = logging.getLogger(__name__)


_SUPPORTED_VIEWS = (
    "toc",
    "outline",
    "source",
    "callgraph",
    "entries",
    "runtrace",
    "callers",
    "importers",
    "imports",
    "provenance",
    "tests",
    "impact",
    "placed",
    "params",
    *anchors.VIEWS,
)
_REVERSE_VIEWS = ("callers", "importers", "imports")
_SEARCH_MODES = ("pattern", "lexical", "semantic", "literal")
#: Names that normalize to a canonical mode before validation —
#: ``verbatim`` is the first word agents reach for (gr520148).
_SEARCH_MODE_ALIASES = {"verbatim": "literal"}
_RUNTRACE_GATE_ENV = "PRECIS_PYTHON_ALLOW_EXEC"
#: ``PRECIS_PYTHON_READONLY=1`` makes every write verb (put / edit /
#: delete) refuse before touching disk — the public OAuth MCP exposes
#: the corpus to read but must not let a connector write server code.
_READONLY_ENV = "PRECIS_PYTHON_READONLY"
# File creation and explicit code-anchor minting have separate put modes.
# Region edits live on ``edit`` (mode='find-replace'|'append'|'insert'|
# 'replace'); selector-deletes live on ``delete``. The three gates
# (parse / qualname-drop / ruff) ride on whichever verb is invoked.
_SUPPORTED_PUT_MODES = ("create", "anchor")
# ``edit``'s accepted modes — region-modifying ops only. Python supports
# the same set as markdown/plaintext minus ``create`` (lives on ``put``)
# and ``delete`` (its own verb).
_SUPPORTED_EDIT_MODES = ("find-replace", "append", "insert", "replace")

#: Env override for the on-disk corpus snapshot dir (``off`` disables).
_PY_INDEX_CACHE_ENV = "PRECIS_PYTHON_INDEX_CACHE"


def _default_snapshot_dir() -> Path | None:
    """Snapshot root for a handler-constructed ``RepoCache`` (gr525769).

    Default ``cache_root('python-index')`` — under ``~/.cache/precis``,
    which the prod container bind-mounts from a persistent host dir, so a
    worktree corpus survives the server restart between sessions and the
    first navigation read of a session skips the full re-parse.
    """
    raw = os.environ.get(_PY_INDEX_CACHE_ENV)
    if raw is not None:
        raw = raw.strip()
        if not raw or raw.lower() == "off":
            return None
        return Path(raw).expanduser()
    return cache_root("python-index")


# ---------------------------------------------------------------------------
# Env var parsing
# ---------------------------------------------------------------------------


def parse_python_roots(
    raw: str | None, repos_dir: str | None = None
) -> dict[str, Path]:
    """Parse a ``PRECIS_PYTHON_ROOTS`` value into ``{alias: abs_path}``.

    Format: ``alias1:/abs/path1,alias2:/abs/path2``. Whitespace around
    each component is stripped. Entries with the following problems are
    skipped with a warning, and the rest of the entries are kept:

    - missing ``:`` separator
    - empty alias or empty path
    - non-existent or non-directory path
    - duplicate alias (first wins)

    A None or empty string yields ``{}``. The returned paths are
    resolved absolute paths (``~`` expanded). The handler validates
    these again at construction time, so a transient race between
    parse and construct still produces a clean error.

    Thin wrapper over the shared :func:`precis.handlers._roots.parse_alias_roots`
    — see that module for the parser the ``md`` kind also uses.
    """
    roots: dict[str, Path] = {}
    if repos_dir:
        directory = Path(repos_dir).expanduser().resolve()
        if directory.is_dir():
            for repo in sorted(directory.iterdir()):
                if repo.is_dir() and (repo / ".git").exists():
                    roots[repo.name] = repo.resolve()
        else:
            log.warning("PRECIS_PYTHON_REPOS_DIR: not a directory: %s", directory)
    roots.update(parse_alias_roots(raw, env_var="PRECIS_PYTHON_ROOTS"))
    return roots


# ---------------------------------------------------------------------------
# Address parsing
# ---------------------------------------------------------------------------


#: Pre-format buffer (edit applied, before ruff) of the latest write in this
#: context; lets ``edit`` map its range through ruff's line-count changes.
_LAST_FORMAT: ContextVar[str | None] = ContextVar("python_last_format", default=None)


@dataclass(frozen=True, slots=True)
class _Guard:
    """Outcome of the Track-A range-content guard for one edit."""

    start: int
    end: int  # effective (post-relocation, EOF-clamped) range
    total: int  # file line count before the edit
    notes: list[str]


def _top_level_assign_span(source: str, name: str) -> tuple[int, int] | None:
    """Line span of the first module-level ``name = …`` binding, else None.

    ``<mod>.<leaf>`` misses on names a module binds by plain assignment —
    constants, registries, sentinels — are real, readable code that is
    not an indexable symbol (gr573036). The span turns the miss into an
    exact ``~L<a>-L<b>`` source read.
    """
    if not source:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            hit = any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
        elif isinstance(node, ast.AnnAssign):
            hit = isinstance(node.target, ast.Name) and node.target.id == name
        else:
            hit = False
        if hit:
            return node.lineno, node.end_lineno or node.lineno
    return None


def _member_miss_hint(idx: RepoIndex, alias: str, qualname: str) -> str | None:
    """A next-step for a ``<mod>.<leaf>`` miss whose parent module exists.

    The leaf of a module-member miss is usually one of three things
    (gr573036): a name ``mod`` imports (the symbol lives under another
    qualname — name it when it is in-repo, say so when it is external),
    a module-level assignment (``::`` addresses index modules, classes
    and functions only — point at its lines instead), or nothing the
    module binds at all (the file outline answers "what is in it").
    ``None`` when no module prefix resolves — bare-leaf and
    wrong-package misses stay on the close-match/search recovery.
    """
    mod_qn, _, leaf = qualname.rpartition(".")
    if not mod_qn or not leaf:
        return None
    mod = idx.module(mod_qn)
    if mod is None:
        return None
    resolved = mod.imports.get(leaf)
    if resolved is not None:
        if idx.symbol(resolved) is not None:
            return (
                f"{leaf!r} is imported into {mod_qn} — the symbol it "
                f"re-exports is {render_verb('get', 'python', id=qualname_id(alias, resolved))}"
            )
        return (
            f"{leaf!r} is imported into {mod_qn} ({resolved}) but is not "
            f"a symbol in this repo — grep or read "
            f"{render_verb('get', 'python', id=f'{alias}/{mod.file}', view='source')}"
        )
    span = _top_level_assign_span(mod.source or "", leaf)
    if span is not None:
        lo, hi = span
        rng = f"~L{lo}" if lo == hi else f"~L{lo}-L{hi}"
        return (
            f"{leaf!r} is a module-level name in {mod_qn}, not an indexable "
            f"symbol — read it with {render_verb('get', 'python', id=f'{alias}/{mod.file}{rng}', view='source')}"
        )
    return (
        f"{mod_qn} has no {leaf!r} member — its outline lists what it does "
        f"have: {render_verb('get', 'python', id=f'{alias}/{mod.file}')}"
    )


def _close_symbol_matches(
    idx: RepoIndex, qualname: str, *, limit: int = 3
) -> list[str]:
    """Candidate qualnames for a symbol miss, best first.

    The common miss is a wrong module path (``precis.store.migrator``
    for ``precis.store.migrate``, gr563571): the leaf still matches, so
    pool on leaf-name equality and rank survivors by full-qualname
    similarity. No leaf hit → fuzzy leaf names; still nothing → ``[]``
    and the caller keeps only its search fallback.
    """
    leaf = qualname.rsplit(".", 1)[-1]
    by_leaf: dict[str, list[str]] = {}
    for mod in idx.modules.values():
        for s in mod.symbols:
            by_leaf.setdefault(s.qualname.rsplit(".", 1)[-1], []).append(s.qualname)
    pool = by_leaf.get(leaf)
    if not pool:
        near_leaves = difflib.get_close_matches(
            leaf, list(by_leaf), n=limit, cutoff=0.8
        )
        pool = [q for name in near_leaves for q in by_leaf[name]]
    if not pool:
        return []
    pool.sort(
        key=lambda q: difflib.SequenceMatcher(None, qualname, q).ratio(),
        reverse=True,
    )
    return pool[:limit]


def _symbol_not_found(
    alias: str, qualname: str, idx: RepoIndex, *, fallback_next: str
) -> NotFound:
    """NotFound for a missing ``<alias>::<qualname>`` — names close matches.

    gr563571: a wrong module path used to dead-end on a bare search
    hint; the corrected qualname in ``<alias>::<qualname>`` id form is
    the copy-pasteable next step. gr573036: when the miss names a real
    module, say what the leaf actually is — a re-exported import, a
    module-level constant, or nothing — with the read that shows it.
    """
    close = _close_symbol_matches(idx, qualname)
    nexts: list[str] = []
    if close:
        nexts.append(
            "did you mean "
            + ", ".join(
                f"{render_verb('get', 'python', id=qualname_id(alias, q))}"
                for q in close
            )
        )
    member = _member_miss_hint(idx, alias, qualname)
    if member is not None:
        nexts.append(member)
    nexts.append(fallback_next)
    return NotFound(
        f"symbol {qualname!r} not found in repo {alias!r}",
        next=nexts,
    )


def _lookup_symbol(
    idx: RepoIndex, alias: str, qualname: str, *, fallback_next: str
) -> Symbol:
    """``idx.symbol`` or a :func:`_symbol_not_found` raise."""
    sym = idx.symbol(qualname)
    if sym is None:
        raise _symbol_not_found(alias, qualname, idx, fallback_next=fallback_next)
    return sym


def _pin_fragment(decision: PinDecision, idx: RepoIndex) -> str:
    """The summary-line fragment for one pinned read (gr762343).

    A decision that already carries a note (fallback, cut short, failed
    fetch) says so verbatim.  A fresh materialization composes from the
    index observation so the read names what it just re-indexed; a warm
    pinned index stays on the one-word state.
    """
    if decision.note is not None:
        return decision.note
    if decision.sha is None:
        return (
            "pin requested but origin/main unavailable; answered from the working tree"
        )
    fragment = f"pinned to origin/main@{decision.sha[:8]}"
    observation = idx.observation
    if observation is not None and observation.reparsed:
        noun = "file" if observation.reparsed == 1 else "files"
        fragment += (
            f"; pin refresh reparsed {observation.reparsed} {noun} "
            f"in {_obs_seconds(observation):.1f} s"
        )
    return fragment


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


class PythonHandler(Handler):
    """Read-only navigator for one or more Python repos.

    Constructed with a dict of `alias → absolute root path` (typically
    parsed from `PRECIS_PYTHON_ROOTS` by the registry). The cache is an
    optional injection seam for tests; production code lets the handler
    own a fresh `RepoCache`.
    """

    #: edits source files on disk; fixtures may hold credential-like strings: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True
    #: ``edit(id=[...])`` refuses (gr514482): file-backed kinds can't
    #: honour the one-transaction rollback claim.
    edit_id_list: ClassVar[str] = "refuse"
    #: ``args=`` keys one verb reads (dispatch gates callers on the
    #: derived ``ARGS_KEYS``; test_dispatch_args_keys pins the pair).
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "get": ArgsSpec(
            {
                "run",
                "expected_root",
                "checkout",
                "entry",
                "depth",
                "max_results",
                "base",
                "head",
                "cross_repo",
                "argv",
                "env",
                "timeout",
                "max_events",
                "expand_stdlib",
                "snippet",
            }
        ),
        "put": ArgsSpec({"note"}),
    }
    legacy_arguments: ClassVar[bool] = True

    spec: ClassVar[KindSpec] = KindSpec(
        kind="python",
        uses_legacy_content=False,
        title="Python code navigator",
        description=(
            "Navigate one or more Python repos: outlines, source slices, "
            "symbol drill-down, lexical search. AST-indexed in-memory "
            "with mtime-based cache invalidation."
        ),
        supports_get=True,
        supports_search=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        views=_SUPPORTED_VIEWS,
        modes=_SUPPORTED_PUT_MODES,
        edit_modes=_SUPPORTED_EDIT_MODES,
    )

    def __init__(
        self,
        *,
        hub: Hub,
        roots: dict[str, Path],
        cache: RepoCache | None = None,
        worktrees: WorktreeRegistry | None = None,
        workspaces: WorkspaceRoots | None = None,
        pinner: RootPinner | None = None,
        lazy_roots: set[str] | None = None,
    ) -> None:
        # ``hub`` is taken for signature uniformity; python is an
        # in-memory kind (no DB, no embedder), so we don't actually
        # read anything from it. ``Handler._register_with`` stashes
        # the hub on ``self.hub`` for any future expansion.
        _ = hub
        if not isinstance(roots, dict):
            raise TypeError("roots must be a dict[str, Path]")
        resolved: dict[str, Path] = {}
        for alias, path in roots.items():
            if not alias or "/" in alias or "::" in alias or "~" in alias:
                raise ValueError(
                    f"invalid python repo alias {alias!r}: "
                    f"must be non-empty and must not contain '/', '::', or '~'"
                )
            p = Path(path).resolve()
            if not p.is_dir():
                raise ValueError(f"python repo {alias!r} root is not a directory: {p}")
            resolved[alias] = p
        self.roots = resolved
        self._lazy_roots = lazy_roots or set()
        self._copied_database = bool(getattr(hub, "copied_database", False))
        self.cache = cache or RepoCache(snapshot_dir=_default_snapshot_dir())
        self.worktrees = worktrees
        # Aliases whose READS answer refs/remotes/origin/main instead of
        # the working tree (gr762343): a builder checkout's HEAD moves
        # between branches, and "the main branch's code" is the only
        # stable reading of such a root.  Writes never go through the
        # pinner — they keep targeting the configured working tree.
        configured_pins = parse_pin_roots(os.environ.get(PIN_ROOTS_ENV))
        unknown = configured_pins - set(resolved)
        for alias in sorted(unknown):
            log.warning(
                "%s: alias %r is not a configured python root; ignoring",
                PIN_ROOTS_ENV,
                alias,
            )
        self._pin_aliases = configured_pins & set(resolved)
        self._pinner = pinner if pinner is not None else RootPinner.from_env()
        # ``ws-<slug>`` aliases — DB-backed workspace code roots
        # (structure-workspaces slice 2p). Default-built from the hub's
        # store; ``None`` when the deployment has no DB (or in tests
        # that want the feature off).
        self.workspaces = (
            workspaces
            if workspaces is not None
            else (
                WorkspaceRoots(hub.store)
                if not self._copied_database and getattr(hub, "store", None) is not None
                else None
            )
        )
        if self._copied_database:
            self.workspaces = None
        # Semantic half of search (embedder may be None -> lexical only).
        self._semantic = SemanticIndex(getattr(hub, "embedder", None))
        # Speculative worktree-corpus warm bookkeeping (gr525769): see
        # ``_warm_new_worktrees``.
        self._wt_warmed: set[str] = set()
        self._wt_warm_inflight: set[str] = set()
        self._wt_warm_built: set[Path] = set()
        self._wt_seen: set[Path] = set()
        self._wt_warm_primed = False
        self._wt_warm_lock = threading.Lock()

    def warm_semantic(self) -> None:
        """Start the background symbol-embedding pass (server boot hook).

        Worktree corpora deliberately do NOT warm here: boot-time scans
        warmed every existing tree for coverage nobody asked for — a
        tree warms only when a query-time listing discovers it as *new*
        (gr525769 follow-up).
        """
        self._semantic.start_warmup(self._all_symbols, keep=self._held_worktree_symbols)

    def _held_worktree_symbols(self) -> list[Symbol]:
        """Symbols of worktree indexes currently cached (prune keep-set only)."""
        static = {r.resolve() for r in self.roots.values()}
        return [
            sym
            for root in self.cache.known_roots()
            if root not in static
            for mod in self.cache.held_modules(root)
            for sym in mod.symbols
        ]

    def _all_symbols(self) -> list[Symbol]:
        return [
            sym
            for alias, root in self.roots.items()
            if alias not in self._lazy_roots or root in self.cache.known_roots()
            for mod in self._index(alias, root).modules.values()
            for sym in mod.symbols
        ]

    # ── get ────────────────────────────────────────────────────────

    @with_provenance
    def get(
        self,
        *,
        id: str | int | None = None,
        expected_root: str | None = None,
        snippet: str | None = None,
        view: str | None = None,
        entry: str | None = None,
        depth: int = 3,
        max_results: int = 25,
        base: str | None = None,
        head: str | None = None,
        cross_repo: bool = False,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 10,
        max_events: int = 2_000,
        expand_stdlib: bool = False,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # Declaring ``args`` makes dispatch forward ``args=`` whole instead
        # of flattening it into the named kwargs, so fold the named keys
        # back in here (``run`` is read straight from args).
        extra = dict(args or {})
        snippet = extra.get("snippet", snippet)
        expected_root = extra.get("expected_root", expected_root)
        if isinstance(id, str) and anchors.HANDLE.fullmatch(id):
            return self._get_code_anchor(
                id.lower(),
                view,
                checkout=extra.get("checkout"),
                expected_root=expected_root,
            )
        if "checkout" in extra or view in anchors.VIEWS:
            raise BadInput(
                "checkout and anchor views require an an<N> handle",
                next='get {"path": "python/get", "id": "an<N>", "view": "meta"}',
            )
        entry = extra.get("entry", entry)
        depth = extra.get("depth", depth)
        max_results = extra.get("max_results", max_results)
        base = extra.get("base", base)
        head = extra.get("head", head)
        cross_repo = extra.get("cross_repo", cross_repo)
        argv = extra.get("argv", argv)
        env = extra.get("env", env)
        timeout = extra.get("timeout", timeout)
        max_events = extra.get("max_events", max_events)
        expand_stdlib = extra.get("expand_stdlib", expand_stdlib)
        if expected_root is not None:
            if id in (None, "", "/"):
                raise BadInput(
                    "expected_root requires an explicit alias id",
                    next='get {"path": "python/get", "id": "<repo-alias>"} — the index '
                    "view alone cannot be scoped",
                )
            self._check_expected_root(
                _parse_id(str(id)).alias, expected_root, selector=str(id)
            )

        # Index — no id, or "/" sentinel.
        if id is None or id == "/" or id == "":
            return Response(body=render.render_index(self.roots))

        parsed = _parse_id(str(id))
        idx = self._reference_index(parsed, snippet=snippet)
        parsed, idx, notice = self._resolve_reference(parsed, idx, snippet=snippet)
        if notice and (notices := resolution_notes.get()) is not None:
            notices.append(notice)
        root = self._resolve_alias(parsed.alias)

        # A configured root that indexed zero modules is empty on disk —
        # name that with the reason instead of a bare not-found whose
        # "search for it" advice can only mislead (gr520147).
        if idx.n_modules == 0 and (
            parsed.qualname is not None or parsed.file is not None
        ):
            raise NotFound(
                f"python root {parsed.alias!r} is empty: {empty_root_reason(root)}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )

        # Validate view eagerly — gives a sharp error with options.
        if view is not None and view not in _SUPPORTED_VIEWS:
            raise Unsupported(
                f"unknown python view {view!r}",
                options=list(_SUPPORTED_VIEWS),
                next=f"{render_verb('get', 'python', id=id, view='outline')}",
            )

        # A `~<param>` selector on a `::` id is a params-view read selector;
        # every other view would silently drop it — refuse instead.
        if (
            parsed.qualname is not None
            and parsed.block_selector is not None
            and view not in (None, "params")
        ):
            raise BadInput(
                f"~{parsed.block_selector!r} selects a param of "
                f"{parsed.qualname!r}; view={view!r} ignores it",
                next="~param only applies to view='params' or a bare get",
            )

        # Provenance drill-down — the wrapper renders the full detail block;
        # here we only register the file(s) the id addresses.
        if view == "provenance":
            return self._render_provenance_target(parsed, idx)

        # Test discovery — file or symbol id; never executes anything.
        if view == "tests":
            return self._render_tests(
                parsed=parsed,
                idx=idx,
                root=root,
                depth=depth,
                max_results=max_results,
            )

        # Bounded change impact — alias/file+base rev, or a symbol id.
        if view == "impact":
            return self._render_impact(
                parsed=parsed,
                idx=idx,
                root=root,
                base=base,
                head=head,
                depth=depth,
                max_results=max_results,
            )

        # Callgraph view — alias-only id; entry= required.
        if view == "callgraph":
            return self._render_callgraph(
                parsed=parsed,
                idx=idx,
                entry=entry,
                depth=depth,
                cross_repo=cross_repo,
            )

        # Placed view — where a workspace symbol's frames landed.
        if view == "placed":
            return self._render_placed(parsed, idx, run=(args or {}).get("run"))

        # Runtrace view — gated; spawns a subprocess.
        if view == "runtrace":
            return self._render_runtrace(
                parsed=parsed,
                idx=idx,
                root=root,
                entry=entry,
                argv=argv,
                env=env,
                timeout=timeout,
                cross_repo=cross_repo,
                max_events=max_events,
                expand_stdlib=expand_stdlib,
            )

        # Entries view — alias-only id; pyproject scripts + __main__ guards.
        if view == "entries":
            if (
                parsed.file is not None
                or parsed.qualname is not None
                or parsed.start_line is not None
                or parsed.block_selector is not None
            ):
                raise BadInput(
                    "view='entries' takes a bare alias id",
                    next=f"{render_verb('get', 'python', id=parsed.alias, view='entries')}",
                )
            report = entries_mod.find_entries(idx)
            return Response(
                body=entries_mod.render_entries(parsed.alias, report, idx=idx)
            )

        # Reverse lookups — `<alias>::<qualname>` id only.
        if view in _REVERSE_VIEWS:
            return self._render_reverse(parsed, idx, view)

        # Params view / `~<param>` selector — `<alias>::<qualname>` ids.
        if parsed.qualname is not None and parsed.block_selector is not None:
            return self._render_params(parsed, idx, param=parsed.block_selector)
        if view == "params":
            return self._render_params(parsed, idx, param=None)

        # Symbol address.
        if parsed.qualname is not None:
            return self._render_symbol(parsed.alias, parsed.qualname, idx, view)

        # File address.
        if parsed.file is not None:
            mod = idx.file(parsed.file)
            if mod is None:
                raise NotFound(
                    f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                    next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
                )
            return self._render_file(parsed, mod, idx, view)

        # Bare alias.
        if view == "toc":
            return Response(body=render.render_toc(parsed.alias, idx))
        if view == "source":
            raise BadInput(
                "view='source' requires a file or symbol id",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        return Response(body=render.render_repo_overview(parsed.alias, idx))

    # ── eye: the fisheye ladder (the extent= door) ─────────────────

    @with_provenance
    def eye(
        self,
        *,
        id: str | int | None = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
        snippet: str | None = None,
    ) -> Response:
        """The fisheye ladder on a symbol or module (gr498663).

        ``<alias>::<qualname>`` in full; ``fisheye`` adds the module's
        member list (the reading-order analogue), ``fisheye+1hop`` the
        code edge ring (callers, callees, the package ``__init__``
        gloss, the referencing tests — signature + first docstring
        line), ``fisheye+2hop`` the second hop as names. Same rung
        semantics as the refs ladder; layout and budgets live in
        :mod:`precis.handlers._python_eye`.
        """
        try:
            ext, recall = parse_extent(extent)
        except ValueError as exc:
            raise BadInput(str(exc), next=EYE_NEXT) from exc
        if recall:
            raise Unsupported(
                "the python eye has no +recall rung — semantic proximity "
                "lives on search",
                next='search {"t": "python", "q": "<what it does>", "scope": "<alias>"}',
            )
        if q is not None:
            raise BadInput(
                "q= expands a ref eye's second-hop group; the python eye "
                "has no ring groups to expand",
                next=f"{render_verb('get', 'python', id=id, extent='fisheye+2hop')}",
            )
        if ring is not None:
            raise BadInput(
                "ring= narrows a link/doc eye's link rings; the python "
                "eye's rings are code edges, not refs links",
                next=f"{render_verb('get', 'python', id=id, extent='fisheye+1hop')}",
            )
        if id is None or not str(id).strip() or str(id) == "/":
            raise BadInput(
                "a python eye focuses one symbol or module: id='<alias>::<qualname>'",
                next='get {"path": "python/get", "id": "<alias>", "view": "toc"}',
            )
        if isinstance(id, str) and anchors.HANDLE.fullmatch(id):
            return self.get(id=id, view="fisheye")

        parsed = _parse_id(str(id))
        idx = self._reference_index(parsed, snippet=snippet)
        parsed, idx, notice = self._resolve_reference(parsed, idx, snippet=snippet)
        if notice and (notices := resolution_notes.get()) is not None:
            notices.append(notice)
        if parsed.start_line is not None or parsed.block_selector is not None:
            raise BadInput(
                f"an eye focuses one symbol, not a window or selector ({id!r})",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/<symbol>', extent='fisheye')}",
            )
        root = self._resolve_alias(parsed.alias)
        if idx.n_modules == 0:
            raise NotFound(
                f"python root {parsed.alias!r} is empty: {empty_root_reason(root)}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        if parsed.qualname is not None:
            try:
                sym = _lookup_symbol(
                    idx,
                    parsed.alias,
                    parsed.qualname,
                    fallback_next=f"{render_verb('search', 'python', q=str(parsed.qualname.split('.')[-1]), scope=parsed.alias)}",
                )
            except NotFound:
                # A linked-but-gone symbol degrades to its anchor stub,
                # same as the get path (gr702978).
                stub = self._gone_stub(parsed.alias, parsed.qualname, idx)
                if stub is not None:
                    return Response(body=stub)
                raise
        elif parsed.file is not None:
            mod = idx.file(parsed.file)
            if mod is None:
                raise NotFound(
                    f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                    next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
                )
            sym = mod.module_symbol
        else:
            raise BadInput(
                "a python eye focuses one symbol or module — a bare alias "
                "is the repo, not a node",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        mod = idx.file(sym.file)
        assert mod is not None
        note_file(idx, mod)
        hits: list[ptests.TestHit] = []
        if ext >= Extent.HOP1:
            measured = ptests.load_measured(root, idx)
            hits = ptests.discover_tests(sym, idx, measured=measured)
        placed: list[str] | None = None
        if (
            ext >= Extent.HOP1
            and self.workspaces is not None
            and self.workspaces.owns(parsed.alias)
        ):
            placed = [
                render_placed_row(r)
                for r in self.workspaces.placed(
                    self.workspaces.slug_of(parsed.alias), sym.qualname
                )
            ]
        return Response(
            body=peye.render_eye(
                alias=parsed.alias,
                sym=sym,
                idx=idx,
                extent=ext,
                hits=hits,
                placed=placed,
                notes=self._notes_section(sym.qualname) if ext >= Extent.HOP1 else None,
                others={
                    a: self._index(a, root)
                    for a, root in self.roots.items()
                    if a != parsed.alias and parsed.alias in self.roots
                }
                if ext >= Extent.HOP1
                else None,
            )
        )

    # ── search ─────────────────────────────────────────────────────

    @with_provenance
    def search(
        self,
        *,
        q: str | None = None,
        scope: str | None = None,
        expected_root: str | None = None,
        page_size: int = 10,
        mode: str | None = None,
        view: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Hybrid (lexical + semantic) search across symbols.

        ``view`` is accepted only to refuse it well (gr567275): search
        results have no view enum — ``mode=`` shapes the match and
        ``get(kind='python', ...)`` owns the view reads.

        Default mode fuses the lexical score with embedding similarity of
        each symbol's qualname + signature + first docstring paragraph
        (reciprocal-rank fusion; a query that is a substring of a
        qualname keeps lexical order first). ``mode='lexical'`` /
        ``mode='semantic'`` use one half only. With no embedder, or while
        the background index is still warming, it degrades to lexical and
        says so in one line.

        ``mode='pattern'`` switches ``q`` to AND-ed structural predicates
        over indexed fields: ``async``, ``@decorator-regex``, or a regex
        on qualname / signature (see ``_python_reverse.compile_pattern``).
        A multi-token pattern query that matches nothing is retried
        server-side with its most symbol-ish token (gr525768); the note
        in the response names the retried token.

        ``mode='literal'`` (alias ``verbatim``) answers "every use of
        this string value": it matches ``ast.Constant`` strings by their
        whole VALUE inside function/class/module bodies — enum tags,
        status strings, config keys — and reports the enclosing symbol
        and file:line.

        Scores each symbol by where the query matched:
        qualname > signature > docstring. Returns up to `page_size` hits,
        deduped by qualname.

        `scope=` may be:
        - alias (`'myrepo'`) — restrict to one repo
        - alias::qualname-prefix (`'myrepo::pkg.mod'`) — restrict to a
          subtree of one repo
        - alias/path (`'myrepo/src/precis/registry.py'`) — restrict to
          one file
        """
        if view is not None:
            raise BadInput(
                f'search {{"t": "python"}} takes no view={view!r} — view= is a '
                "get argument; mode= is the search-side selector",
                next=[
                    "drop view= and re-issue — mode='pattern'|'lexical'|"
                    "'semantic'|'literal' shapes what matches",
                    'the repo index/map: get {"path": "python/get", "id": "<alias>", "view": "toc"}',
                    'one symbol\'s view: get {"path": "python/get", "id": "<alias>::'
                    '<qualname>", "view": "outline"} (or "source", "callers", ...)',
                ],
            )
        q = fold_match_all_q(q)
        if q is None or not q.strip():
            raise BadInput(
                "search requires q=",
                next='search {"t": "python", "q": "your query"}',
            )

        if expected_root is not None:
            if not scope:
                raise BadInput(
                    "expected_root requires an explicit alias scope",
                    next=f"{render_verb('search', 'python', q=q, scope='<repo-alias>')}",
                )
            alias = scope.split("::", 1)[0].split("/", 1)[0]
            self._check_expected_root(alias, expected_root, selector=scope, q=q)
        roots = self._roots_for_scope(scope)
        if not roots:
            raise NotFound(
                f"no python repo matches scope={scope!r}",
                next='search {"t": "python", "q": "..."} to search all repos',
            )

        if mode in _SEARCH_MODE_ALIASES:
            mode = _SEARCH_MODE_ALIASES[mode]
        if mode not in (None, "hybrid", *_SEARCH_MODES):
            raise BadInput(
                f"unknown python search mode {mode!r}",
                options=list(_SEARCH_MODES),
                next='search {"t": "python", "mode": "pattern", "q": "async @property"}',
            )
        scope_qn_prefix, scope_file = _split_scope(scope)
        if scope is not None and "/" in scope and "::" not in scope:
            scoped_id = _parse_id(scope)
            scope_file = scoped_id.file
            if scoped_id.block_selector:
                index = self._index(scoped_id.alias, roots[scoped_id.alias])
                if (module := index.file(scope_file or "")) is not None:
                    scope_qn_prefix = module.qualname + "." + scoped_id.block_selector
        if mode == "literal":
            return self._search_literal(
                q=q,
                roots=roots,
                scope_qn_prefix=scope_qn_prefix,
                scope_file=scope_file,
                page_size=page_size,
            )
        preds = reverse.compile_pattern(q) if mode == "pattern" else None
        needle = q.lower()
        terms = _query_terms(q) if mode != "pattern" else []

        use_lex = mode != "semantic"
        # Tests and nested helpers are demoted unless the query is about tests.
        demote_on = not _wants_tests(q, scope_file, scope_qn_prefix)
        demote: dict[int, float] = {}
        scoped: list[tuple[str, Symbol]] = []
        hits: list[tuple[float, str, Symbol]] = []
        empty_roots: list[str] = []
        for alias, root in roots.items():
            idx = self._index(alias, root)
            if idx.n_modules == 0:
                empty_roots.append(alias)
            for mod in idx.modules.values():
                if scope_file and mod.file != scope_file:
                    continue
                for sym in mod.symbols:
                    if scope_qn_prefix and not (
                        sym.qualname == scope_qn_prefix
                        or sym.qualname.startswith(scope_qn_prefix + ".")
                    ):
                        continue
                    scoped.append((alias, sym))
                    factor = _demotion(sym, mod.qualname) if demote_on else 1.0
                    if factor != 1.0:
                        demote[id(sym)] = factor
                    if preds is not None:
                        score = _score_pattern(sym, preds)
                    elif use_lex:
                        score = _score_symbol(sym, needle, terms)
                    else:
                        score = 0.0
                    if score > 0:
                        hits.append((score * factor, alias, sym))

        hits.sort(key=lambda h: (-h[0], h[1], h[2].file, h[2].start_line))
        sims: dict[int, float] = {}
        sem_note: str | None = None
        if mode != "pattern" and mode != "lexical":
            self._semantic.start_warmup(
                self._all_symbols, keep=self._held_worktree_symbols
            )
            sem_hits, sem_note = self._semantic.rank(q, [s for _, s in scoped])
            sims = {i: sim for sim, i in sem_hits}
        if mode == "semantic" and not sims:
            # No semantic ranking available: serve lexical instead of nothing.
            sem_note = sem_note or "no symbol is similar enough to the query"
            hits = [
                (sc, a, s)
                for a, s in scoped
                if (sc := _score_symbol(s, needle, terms) * demote.get(id(s), 1.0)) > 0
            ]
            hits.sort(key=lambda h: (-h[0], h[1], h[2].file, h[2].start_line))
        if sims:
            hits = self._fuse(
                hits,
                scoped,
                sims,
                needle,
                semantic_only=mode == "semantic",
                demote=demote,
            )
        sim_of = {id(scoped[i][1]): sim for i, sim in sims.items()}

        # A multi-term pattern query ANDs every token: a natural-language
        # query reads as predicates ("ObjectiveShares via share
        # placement") and self-destructs to zero hits (gr525768). Retry
        # with the identifier-like tokens, symbol-shaped words first;
        # first token that hits wins and the response says it was narrowed.
        narrowed_to: str | None = None
        retry_note: str | None = None
        retried_tokens: list[str] = []
        if not hits and mode == "pattern" and len(q.split()) > 1:
            hits, narrowed_to, retried_tokens = _narrowed_pattern_hits(
                q, scoped, demote
            )
            if narrowed_to is not None:
                retry_note = (
                    f"retried server-side with the bare symbol token {narrowed_to!r}"
                )

        if not hits:
            # Empty-search recovery (MCP critic round 2): a bare
            # "no matches" body leaves the caller without a next
            # step. Build a small `Next:` trailer that suggests
            # widening scope (when ``scope=`` narrowed it) and
            # browsing entry points (which frequently host the kind
            # of ``main`` the caller is actually hunting for).
            #
            # List the aliases we could suggest for entries browsing
            # — prefer the scoped alias if scope= pinned one, else
            # an arbitrary-but-deterministic pick. Only name one so
            # the trailer doesn't explode on multi-repo setups.
            first_alias = sorted(roots.keys())[0]
            hints: list[tuple[str, str]] = []
            if mode == "pattern" and len(q.split()) > 1:
                # The narrowed retries above also missed — the
                # recovery the gripe asks for is a bare-symbol retry
                # under the meaning-aware mode (gr525768).
                bare = (
                    _identifier_terms(q) or sorted(q.split(), key=len, reverse=True)
                )[0]
                hints.append(
                    (
                        f"{render_verb('search', 'python', mode='hybrid', q=bare)}",
                        "retry the bare symbol name (multi-term "
                        "patterns AND every token)",
                    )
                )
            if scope is not None:
                # Widen scope suggestion — the most common fix when a
                # scoped search misses is that the scope was too narrow
                # (typo in alias or qualname prefix).
                hints.append(
                    (
                        f"{render_verb('search', 'python', q=q)}",
                        "widen to all repos (drop scope=)",
                    )
                )
            # A bare token or a quoted string that missed as a symbol may
            # be a string VALUE living inside a function body — a question
            # grep otherwise owns (gr520146/8). Multi-word unquoted queries
            # read as concepts, not values, and don't get the hint.
            stripped = _strip_literal_quotes(q.strip())
            if stripped and (stripped != q.strip() or " " not in stripped):
                hints.append(
                    (
                        f"{render_verb('search', 'python', mode='literal', q=stripped)}",
                        "match it as a string constant's value",
                    )
                )
            hints.append(
                (
                    f"{render_verb('get', 'python', id=first_alias, view='entries')}",
                    "browse console scripts + __main__ guards",
                )
            )
            hints.append(
                (
                    f"{render_verb('get', 'python', id=first_alias)}",
                    "list files in this repo",
                )
            )
            body = f"no python symbols match {q!r}\n"
            if sem_note:
                body += f"({sem_note})\n"
            if retried_tokens:
                # The prose-query retry already ran and missed too — name
                # the tokens tried so the agent doesn't repeat them.
                tried = ", ".join(repr(t) for t in retried_tokens[:3])
                body += (
                    f"(pattern mode ANDs its {len(q.split())} query tokens; "
                    f"bare-symbol retries {tried} also matched nothing)\n"
                )
            # An in-scope root that indexed zero modules is empty on disk —
            # the likely reason the query missed (gr520147).
            for empty_alias in empty_roots:
                body += (
                    f"python root {empty_alias!r} is empty: "
                    f"{empty_root_reason(roots[empty_alias])}\n"
                )
            body += "\n"
            body += render_next_section(hints)
            # Fully-qualified symbol shape (`::` separator or dotted
            # path) that missed → the relevant repo may not be in
            # PRECIS_PYTHON_ROOTS. Surface that as prose, not a nav
            # tuple — ``# check PRECIS_PYTHON_ROOTS`` is a shell
            # comment, not a callable verb, and the Next: table's
            # "execute this call" column only ever holds real calls.
            if "::" in q or ("." in q and "/" not in q):
                body += (
                    "\n\nNote: the repo for this symbol may not be "
                    "configured in PRECIS_PYTHON_ROOTS — ask the user to "
                    "add an alias:/absolute/root entry."
                )
            return Response(body=body)

        total = len(hits)
        # Any-term matching inflates the total ("5 of 1099"); split it so
        # the caller sees how many hits match the whole query.
        n_all = (
            sum(1 for _, _, s in hits if _matches_all_terms(s, terms))
            if len(terms) > 1 and not sims
            else None
        )
        hits = hits[:page_size]

        lines = [
            format_search_headline(
                n_returned=len(hits),
                total=total,
                noun="python hit",
                query=q,
            )
        ]
        if narrowed_to is not None:
            lines.append(
                f"query narrowed to {narrowed_to!r} — the multi-term "
                "pattern AND-ed every token to zero hits"
            )
        if n_all is not None:
            lines.append(
                f"{n_all} match all {len(terms)} terms; "
                f"{total - n_all} match only some."
            )
        if sem_note:
            lines.append(f"({sem_note})")
        if retry_note:
            lines.append(f"({retry_note})")
        for score, alias, sym in hits:
            indexed = indexed_file(alias, sym.file)
            if indexed is not None:
                note_file(indexed[0], indexed[1])
            handle = qualname_id(alias, sym.qualname)
            sig = sym.signature or sym.kind
            sim = sim_of.get(id(sym))
            sim_txt = f", sim={sim:.2f}" if sim is not None else ""
            lines.append(
                f"\n## {handle}  (score={score:.2f}{sim_txt}, "
                f"{sym.file}:{sym.start_line})"
            )
            lines.append(f"  {sig}")
            if indexed is not None:
                lines.append("  " + reference(alias, sym, indexed[1]))
            if sym.docstring:
                lines.append(f"  {render._oneline(sym.docstring)}")
        return Response(body="\n".join(lines))

    @staticmethod
    def _fuse(
        hits: list[tuple[float, str, Symbol]],
        scoped: list[tuple[str, Symbol]],
        sims: dict[int, float],
        needle: str,
        *,
        semantic_only: bool,
        demote: dict[int, float] | None = None,
    ) -> list[tuple[float, str, Symbol]]:
        """Merge lexical ``hits`` (best first) with semantic ``sims``.

        Symbols whose qualname contains the whole query stay first in
        lexical order (exact-name lookups must not be re-ranked by
        meaning); the rest are ordered by reciprocal-rank fusion. Test and
        nested symbols are down-weighted via ``demote`` (id(sym) -> factor).
        """
        pos = {id(s): i for i, (_, s) in enumerate(scoped)}
        lex = {pos[id(s)]: (sc, a, s) for sc, a, s in hits}
        sem_order = sorted(sims, key=lambda i: -sims[i])
        if semantic_only:
            return [(0.0, scoped[i][0], scoped[i][1]) for i in sem_order]
        pinned = [pos[id(s)] for _, _, s in hits if needle in s.qualname.lower()]
        # A prose question ("where do we handle stale data") is a meaning
        # query: its common words make lexical hits noise, so semantic
        # rank leads. Identifier-shaped queries keep equal weights.
        prose = len(needle.split()) >= 3 and not re.search(r"[_.:/(]", needle)
        fused = rrf(
            [[pos[id(s)] for _, _, s in hits], sem_order],
            [1.0, 2.0 if prose else 1.0],
        )
        for i in fused:
            fused[i] *= (demote or {}).get(id(scoped[i][1]), 1.0)
        pin = set(pinned)
        rest = sorted(
            (i for i in fused if i not in pin),
            key=lambda i: (
                -fused[i],
                scoped[i][0],
                scoped[i][1].file,
                scoped[i][1].start_line,
            ),
        )
        out: list[tuple[float, str, Symbol]] = []
        for i in [*pinned, *rest]:
            alias, sym = scoped[i]
            out.append((lex[i][0] if i in lex else 0.0, alias, sym))
        return out

    def _search_literal(
        self,
        *,
        q: str,
        roots: dict[str, Path],
        scope_qn_prefix: str | None,
        scope_file: str | None,
        page_size: int,
    ) -> Response:
        """``mode='literal'`` — every string constant whose VALUE equals ``q``.

        The symbol-centric modes can't answer "every reader of this enum
        value" ('keepout', 'STATUS:open'): the literal lives inside
        function bodies the index scores but never returns (gr520148).
        This walks each in-scope module's stored source for
        ``ast.Constant`` str nodes and reports the enclosing symbol with
        its file:line. Matching is on the constant's value, not its
        source spelling — ``q`` may arrive bare or quoted (one layer of
        matching outer quotes is stripped). Modules that never parsed
        are skipped; a token-shaped needle takes a substring prefilter
        so the corpus isn't re-parsed on every call.
        """
        needle = _strip_literal_quotes(q.strip())
        if not needle:
            raise BadInput(
                "mode='literal' needs a non-empty string value",
                next='search {"t": "python", "mode": "literal", "q": "keepout"}',
            )
        prefilter = _LITERAL_PREFILTER_SAFE.match(needle) is not None
        hits: list[tuple[str, ModuleIndex, Symbol, int]] = []
        unparsed = 0
        for alias, root in sorted(roots.items()):
            idx = self._index(alias, root)
            for mod in idx.modules.values():
                if scope_file and mod.file != scope_file:
                    continue
                if mod.source is None:
                    continue
                if mod.parse_error:
                    unparsed += 1
                    continue
                if prefilter and needle not in mod.source:
                    continue
                try:
                    tree = ast.parse(mod.source)
                except SyntaxError:
                    unparsed += 1
                    continue
                seen_lines: set[int] = set()
                for node in ast.walk(tree):
                    if not (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and node.value == needle
                    ):
                        continue
                    if node.lineno in seen_lines:
                        continue
                    seen_lines.add(node.lineno)
                    sym = _enclosing_symbol(mod, node.lineno)
                    if scope_qn_prefix and not (
                        sym.qualname == scope_qn_prefix
                        or sym.qualname.startswith(scope_qn_prefix + ".")
                    ):
                        continue
                    hits.append((alias, mod, sym, node.lineno))
        hits.sort(key=lambda h: (h[0], h[1].file, h[3]))

        if not hits:
            body = f"no python string literal equals {needle!r}\n"
            if unparsed:
                body += f"({unparsed} unparsed module(s) skipped)\n"
            hints: list[tuple[str, str]] = []
            if scope_qn_prefix is not None or scope_file is not None:
                hints.append(
                    (
                        f"{render_verb('search', 'python', mode='literal', q=needle)}",
                        "widen to all repos/symbols (drop scope=)",
                    )
                )
            first_alias = sorted(roots.keys())[0]
            hints.append(
                (
                    f"{render_verb('get', 'python', id=first_alias)}",
                    "list files in this repo",
                )
            )
            body += "\n" + render_next_section(hints)
            body += (
                "\n\nNote: literal matches the constant's whole value — "
                "a fragment inside a longer string is a text search "
                "(`rg`/`grep` via Bash stays the right tool there)."
            )
            return Response(body=body)

        total = len(hits)
        page = hits[:page_size]
        lines = [
            format_search_headline(
                n_returned=len(page),
                total=total,
                noun="python literal hit",
                query=q,
            )
        ]
        if unparsed:
            lines.append(f"({unparsed} unparsed module(s) skipped)")
        for alias, mod, sym, lineno in page:
            indexed = indexed_file(alias, mod.file)
            if indexed is not None:
                note_file(indexed[0], indexed[1])
            handle = symbol_id(alias, sym, mod)
            sig = sym.signature or sym.kind
            lines.append(f"\n## {handle}  ({mod.file}:{lineno})")
            lines.append(f"  {sig}")
            lines.append("  " + reference(alias, sym, mod))
            lines.append(f"  {needle!r}")
        return Response(body="\n".join(lines))

    # ── put: create a new file (creation-only) ─────────────────────

    _LEGACY_PUT_MODES_TO_EDIT: ClassVar[tuple[str, ...]] = (
        "append",
        "insert",
        "replace",
        "edit",
    )

    @_translate_readonly_fs
    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        mode: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Create a Python file or persist a source observation.

        Region edits (append / insert / replace /
        find-replace) live on the ``edit`` verb; symbol / file
        deletes live on ``delete``. Both go through the three
        gates (parse / qualname-drop / ruff).
        """
        if mode == "anchor":
            return self._mint_code_anchor(id, (args or {}).get("note", text))
        if args and "note" in args:
            raise BadInput("note requires mode='anchor'", next=anchors.MINT_NEXT)
        if mode in self._LEGACY_PUT_MODES_TO_EDIT:
            new_mode = "find-replace" if mode == "edit" else mode
            raise BadInput(
                f"mode={mode!r} is not accepted on put for the python kind",
                next=(
                    f"use {render_verb('edit', 'python', id='<id>', mode=new_mode)} "
                    "for region edits"
                ),
            )
        if mode == "delete":
            raise BadInput(
                "mode='delete' is not accepted on put for the python kind",
                next='use destroy {"path": "python/delete", "id": "r/pkg/mod.py/symbol"} instead',
            )
        if mode != "create":
            raise BadInput(
                f"mode= is required and must be 'create' or 'anchor' (got {mode!r})",
                options=list(_SUPPORTED_PUT_MODES),
                next='create {"path": "python/put", "id": "r/path/new.py", "text": "...", "mode": "create"}',
            )
        if id is None:
            raise BadInput(
                "put requires id= (the file path)",
                next='create {"path": "python/put", "id": "r/path/new.py", "text": "...", "mode": "create"}',
            )
        parsed = _parse_id(str(id))
        root = self._resolve_writable(parsed.alias)
        return self._put_create(parsed, root, text)

    # ── seven-verb surface ─────────────────────────────────────────

    @_translate_readonly_fs
    def edit(
        self,
        *,
        id: str | int,
        mode: str = "find-replace",
        text: str | None = None,
        find: str | None = None,
        before: str = "",
        after: str = "",
        where: str | None = None,
        match: str = "unique",
        nth: int | None = None,
        allow_rename: bool = False,
        dry_run: bool | str = False,
        base_sha: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Region-edit an existing python file or symbol.

        Track-A line-range ids accept ``base_sha=`` (the ``sha=`` of the
        ``range:`` line a read printed): the edit lands on the lines
        that hash to it, relocating if they moved, refusing if they
        changed (see ``_guard_line_range``).

        Routes through the same three gates (parse / qualname-drop /
        ruff) as the legacy ``put(mode=...)`` path. ``mode='find-
        replace'`` is the new default for the legacy ``put(mode='edit')``.
        """
        require_mode(spec=self.spec, verb="edit", mode=mode)
        parsed = _parse_id(str(id))
        root = self._resolve_writable(parsed.alias)
        if mode == "append":
            return self._put_append(parsed, root, text)
        guard: _Guard | None = None
        if parsed.start_line is not None and parsed.file is not None:
            parsed, guard = self._guard_line_range(parsed, root, base_sha)
        elif base_sha is not None:
            raise BadInput(
                "base_sha= guards line-range ids only (…~L<a>-<b>)",
                next="drop base_sha=; qualname edits are position-independent",
            )
        _LAST_FORMAT.set(None)
        resp = self._edit_dispatch(
            parsed=parsed,
            root=root,
            mode=mode,
            text=text,
            find=find,
            before=before,
            after=after,
            where=where,
            match=match,
            nth=nth,
            allow_rename=allow_rename,
            dry_run=dry_run,
        )
        if guard is None:
            return resp
        notes = list(guard.notes)
        if normalize_dry_run(dry_run) is None:
            post = (root / str(parsed.file)).read_text(encoding="utf-8")
            notes.insert(0, self._post_edit_range(post, guard))
        head, _, rest = resp.body.partition("\n")
        return Response(body="\n".join([head, *notes, rest]))

    def _edit_dispatch(
        self,
        *,
        parsed: _ParsedId,
        root: Path,
        mode: str,
        text: str | None,
        find: str | None,
        before: str,
        after: str,
        where: str | None,
        match: str,
        nth: int | None,
        allow_rename: bool,
        dry_run: bool | str,
    ) -> Response:
        if mode == "replace":
            return self._put_replace(
                parsed, root, text, allow_rename=allow_rename, dry_run=dry_run
            )
        op_kind = "edit" if mode == "find-replace" else mode
        return self._put_anchored(
            parsed=parsed,
            root=root,
            op_kind=op_kind,
            find=find,
            text=text,
            before=before,
            after=after,
            where=where,
            match=match,
            nth=nth,
            allow_rename=allow_rename,
            dry_run=dry_run,
        )

    def _guard_line_range(
        self, parsed: _ParsedId, root: Path, base_sha: str | None
    ) -> tuple[_ParsedId, _Guard | None]:
        """Check a Track-A edit against ``base_sha`` (range-content guard).

        Returns the (possibly relocated) id plus the notes to add to the
        response. Exact-hash only: the addressed lines hash to base_sha
        -> as-is; else a unique run of the same length that does ->
        relocated; else BadInput. No ``base_sha`` -> unchanged + a hint.
        """
        assert parsed.file is not None and parsed.start_line is not None
        path = root / parsed.file
        if not path.is_file():
            return parsed, None  # the edit path raises the proper NotFound
        text = path.read_text(encoding="utf-8")
        total = len(write.lines_of(text))
        a = parsed.start_line
        b = parsed.end_line or a
        if a < 1 or a > max(total, 1):
            return parsed, None  # the edit path raises the range error
        hi = min(b, total)
        cur = write.range_sha_of(text, a, hi)
        if base_sha is None:
            hint = (
                f"hint: pass base_sha={cur} (the sha= of a read of this range) "
                f"to guard against shifted lines"
            )
            return parsed, _Guard(a, hi, total, [hint])
        want = base_sha.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", want):
            raise BadInput(
                f"base_sha={base_sha!r} is not 8 hex chars",
                next="copy the sha= value from the 'range:' line of a read",
            )
        if cur == want:
            return parsed, _Guard(a, hi, total, [])
        n = b - a + 1
        runs = sorted(write.find_sha_runs(text, n, want), key=lambda r: abs(r - a))
        if len(runs) == 1:
            a2 = runs[0]
            b2 = a2 + n - 1
            moved = a2 - a
            note = (
                f"relocated: L{a}-L{b} -> L{a2}-L{b2} "
                f"(content moved by {abs(moved)} line{'s' if abs(moved) != 1 else ''}"
                f" {'down' if moved > 0 else 'up'})"
            )
            new = dataclasses.replace(parsed, start_line=a2, end_line=b2)
            return new, _Guard(a2, min(b2, total), total, [note])
        rid = f"{parsed.alias}/{parsed.file}"
        if runs:
            cands = ", ".join(f"L{r}-L{r + n - 1}" for r in runs[:8])
            raise BadInput(
                f"base_sha={want} matches {len(runs)} places in {parsed.file} "
                f"({cands}); L{a}-L{b} now hashes to {cur}",
                next=f"edit again with an unambiguous id, e.g. "
                f"id='{rid}~L{runs[0]}-L{runs[0] + n - 1}' (base_sha={want})",
            )
        sym = None
        mod = self.cache.get(root).file(parsed.file)
        if mod is not None:
            for s_ in mod.symbols:
                if s_.kind == "module" or not (s_.start_line <= a <= s_.end_line):
                    continue
                if sym is None or (s_.end_line - s_.start_line) < (
                    sym.end_line - sym.start_line
                ):
                    sym = s_
        nxt = f"{render_verb('get', 'python', id=f'{rid}~L{a}-L{b}')} to re-read the range"
        if sym is not None and mod is not None:
            nxt += (
                f"; or edit the symbol by name: id='{symbol_id(parsed.alias, sym, mod)}'"
                f" (position-independent)"
            )
        raise BadInput(
            f"L{a}-L{b} of {parsed.file} changed since read: current sha={cur}, "
            f"expected base_sha={want}, and no {n}-line run matches it",
            next=nxt,
        )

    @staticmethod
    def _post_edit_range(post: str, guard: _Guard) -> str:
        """The ``range:`` line for the edited region of the final file.

        ``_finalize_write`` records the pre-format buffer (edit applied)
        and ``post`` is what ruff left on disk; ruff may change line
        counts anywhere (e.g. drop an unused import above the range).
        Map the region through a line diff; if an edge is ambiguous,
        search for the replacement text; else say so rather than print
        a wrong sha.
        """
        unknown = "range: unknown after formatting — re-read"
        pre = _LAST_FORMAT.get()
        if pre is None:
            return unknown
        pre_lines = write.lines_of(pre)
        post_lines = write.lines_of(post)
        s = guard.start
        e = guard.end + len(pre_lines) - guard.total
        if e < s:
            return "range: (deleted)"
        if pre_lines == post_lines:
            return write.range_line(post, s, e)
        ops = difflib.SequenceMatcher(None, pre_lines, post_lines, autojunk=False)
        blocks = ops.get_opcodes()

        def edge(i: int, *, first: bool) -> int | None:  # i is 0-based
            for tag, i1, i2, j1, j2 in blocks:
                if not (i1 <= i < i2):
                    continue
                if tag == "equal":
                    return j1 + (i - i1)
                if tag == "replace" and (i == i1 if first else i == i2 - 1):
                    return j1 if first else j2 - 1
                return None
            return None

        a = edge(s - 1, first=True)
        b = edge(e - 1, first=False)
        if a is not None and b is not None and b >= a:
            return write.range_line(post, a + 1, b + 1)
        want = pre_lines[s - 1 : e]
        n = len(want)
        hits = [
            i + 1
            for i in range(len(post_lines) - n + 1)
            if post_lines[i : i + n] == want
        ]
        if len(hits) == 1:
            return write.range_line(post, hits[0], hits[0] + n - 1)
        return unknown

    @_translate_readonly_fs
    def delete(
        self,
        *,
        id: str | int,
        allow_rename: bool = False,
        base_sha: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Delete a file, symbol, or line range from a python repo.

        Same gating as ``put(mode='delete')`` — the qualname-drop
        check is skipped (delete intentionally drops symbols), and
        ruff still runs against the remaining file content.

        Track-A line-range ids accept ``base_sha=`` exactly like
        ``edit`` (apply / relocate on a unique match / refuse).
        """
        parsed = _parse_id(str(id))
        root = self._resolve_writable(parsed.alias)
        guard: _Guard | None = None
        if parsed.start_line is not None and parsed.file is not None:
            parsed, guard = self._guard_line_range(parsed, root, base_sha)
        elif base_sha is not None:
            raise BadInput(
                "base_sha= guards line-range ids only (…~L<a>-<b>)",
                next="drop base_sha=; qualname deletes are position-independent",
            )
        resp = self._put_delete(parsed, root, allow_rename=allow_rename)
        if guard is None or not guard.notes:
            return resp
        head, _, rest = resp.body.partition("\n")
        return Response(body="\n".join([head, *guard.notes, rest]))

    # ── put dispatch ───────────────────────────────────────────────

    def _put_create(self, parsed: _ParsedId, root: Path, text: str | None) -> Response:
        if parsed.qualname is not None:
            raise BadInput(
                "create requires a file path id, not a qualname",
                next=f"{render_verb('put', 'python', id=f'{parsed.alias}/path/to/new.py', text='...', mode='create')}",
            )
        if parsed.file is None:
            raise BadInput(
                "create requires a file path",
                next='create {"path": "python/put", "id": "r/path/to/new.py", "text": "...", "mode": "create"}',
            )
        if parsed.start_line is not None or parsed.block_selector is not None:
            raise BadInput(
                "create does not accept a selector",
                next=f"{render_verb('put', 'python', id=f'{parsed.alias}/{parsed.file}', text='...', mode='create')}",
            )
        if text is None:
            raise BadInput("create requires text=", next="add text='...'")

        _reject_doubled_root_prefix(parsed, root)

        path = (root / parsed.file).resolve()
        # Refuse to escape the repo root via ../ tricks.
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise BadInput(
                f"path {parsed.file!r} escapes repo root",
                next="use a relative path that stays inside the repo",
            ) from exc
        if path.exists():
            raise BadInput(
                f"file {parsed.file!r} already exists",
                next=f"{render_verb('put', 'python', id=f'{parsed.alias}/{parsed.file}', text='...', mode='replace')}",
            )

        return self._finalize_write(
            parsed=parsed,
            path=path,
            new_content=_ensure_trailing_newline(text),
            pre_in_region=set(),  # new file → nothing to drop
            allow_rename=True,  # creating from scratch can't drop anything anyway
            change_summary=f"Created {parsed.alias}/{parsed.file}",
        )

    def _put_append(self, parsed: _ParsedId, root: Path, text: str | None) -> Response:
        if parsed.qualname is not None or parsed.file is None:
            raise BadInput(
                "append requires a file path id (no qualname, no selector)",
                next='create {"path": "python/put", "id": "r/path/to/file.py", "text": "...", "mode": "append"}',
            )
        if parsed.start_line is not None or parsed.block_selector is not None:
            raise BadInput(
                "append does not accept a selector",
                next=f"{render_verb('put', 'python', id=f'{parsed.alias}/{parsed.file}', text='...', mode='append')}",
            )
        if text is None or not text.strip():
            raise BadInput("append requires text=", next="add text='...'")

        path, mod = self._require_existing_file(parsed, root)
        existing = path.read_text(encoding="utf-8")
        sep = "" if existing.endswith("\n") else "\n"
        appended = existing + sep + text
        appended = _ensure_trailing_newline(appended)

        return self._finalize_write(
            parsed=parsed,
            path=path,
            new_content=appended,
            pre_in_region=set(),  # append never touches existing region
            allow_rename=True,
            change_summary=f"Appended {len(text.splitlines())} lines "
            f"to {parsed.alias}/{parsed.file}",
        )

    def _put_replace(
        self,
        parsed: _ParsedId,
        root: Path,
        text: str | None,
        *,
        allow_rename: bool,
        dry_run: bool | str = False,
    ) -> Response:
        if text is None:
            raise BadInput("replace requires text=", next="add text='...'")

        path, mod, region = self._resolve_replace_region(parsed, root)
        existing = path.read_text(encoding="utf-8")

        if region is None:
            # Whole-file replace.
            new_content = _ensure_trailing_newline(text)
            pre_in_region = {s.qualname for s in mod.symbols if s.kind != "module"}
        else:
            start, end = region
            new_content = write.splice_lines(
                existing, start_line=start, end_line=end, replacement=text
            )
            pre_in_region = {
                s.qualname
                for s in mod.symbols
                if s.kind != "module" and start <= s.start_line <= end
            }

        return self._finalize_write(
            parsed=parsed,
            path=path,
            new_content=new_content,
            pre_in_region=pre_in_region,
            allow_rename=allow_rename,
            change_summary=_replace_summary(parsed, region),
            dry_run=dry_run,
            edited_spans=(region,) if region is not None else (),
        )

    def _put_delete(
        self,
        parsed: _ParsedId,
        root: Path,
        *,
        allow_rename: bool,
    ) -> Response:
        path, mod, region = self._resolve_replace_region(parsed, root)
        if region is None:
            raise BadInput(
                "delete requires a selector or qualname (cannot delete a whole file)",
                next=f"{render_verb('put', 'python', id=f'{parsed.alias}/{parsed.file}~Symbol', mode='delete')}",
            )
        existing = path.read_text(encoding="utf-8")
        start, end = region
        new_content = write.splice_lines(
            existing, start_line=start, end_line=end, replacement=""
        )
        # mode='delete' is an *intentional* drop; the user has already
        # said "remove this region". Skip gate 2 by treating the
        # region's pre-set as empty for the diff.
        return self._finalize_write(
            parsed=parsed,
            path=path,
            new_content=new_content,
            pre_in_region=set(),
            allow_rename=True,
            change_summary=f"Deleted lines {start}-{end} of "
            f"{parsed.alias}/{parsed.file or mod.file}",
        )

    def _put_anchored(
        self,
        *,
        parsed: _ParsedId,
        root: Path,
        op_kind: str,  # "edit" or "insert"
        find: str | None,
        text: str | None,
        before: str,
        after: str,
        where: str | None,
        match: str,
        nth: int | None,
        allow_rename: bool,
        dry_run: bool | str = False,
    ) -> Response:
        """Anchored find/replace (mode='edit') or insert (mode='insert').

        Region is the whole file when no selector is given, or the
        addressed symbol/line range when ``id`` carries one. The
        spliced buffer goes through the same three gates as
        ``mode='replace'``: ``ast.parse``, qualname-drop, ruff.
        """
        # See plaintext._put_anchored — ``op_kind='edit'`` is the
        # internal alias for the wire-level ``mode='find-replace'``;
        # error strings echo the user's name, not the alias. Validation
        # shared via ``_require_find_and_text``.
        # Reconstruct the caller's id as they'd have written it; used in
        # the error-recovery recipes below.
        py_id = f"{parsed.alias}/{parsed.file or '...'}"
        _require_find_and_text(
            op_kind=op_kind,
            kind="python",
            slug=py_id,
            find=find,
            text=text,
            before=before,
            after=after,
            where=where,
            match=match,
            nth=nth,
        )
        # _require_find_and_text raises unless both are set; re-assert so
        # mypy narrows str | None -> str the way it could when this check
        # was inline (the narrowing doesn't cross a function boundary).
        assert find is not None and text is not None

        # Resolve the search region. Same logic as replace/delete:
        # whole file when no selector, otherwise the symbol's line range.
        path, mod, region = self._resolve_replace_region(parsed, root)
        full = path.read_text(encoding="utf-8")

        if region is None:
            # Whole-file search.
            region_text = full
            base_line = 1
            region_start = 1
            region_end = len(full.splitlines()) or 1
            region_label = f"{parsed.alias}/{parsed.file}"
        else:
            region_start, region_end = region
            base_line = region_start
            # Extract the region's lines (1-indexed inclusive).
            file_lines = full.splitlines(keepends=True)
            region_text = "".join(file_lines[region_start - 1 : region_end])
            sel_token = (
                parsed.qualname
                or parsed.block_selector
                or (
                    f"L{parsed.start_line}-{parsed.end_line}"
                    if parsed.start_line is not None
                    else f"L{region_start}-{region_end}"
                )
            )
            region_label = f"{parsed.alias}/{parsed.file or mod.file}~{sel_token}"

        # where/match arrive as plain str from the wire (agent-supplied
        # kwargs); EditOp fields are the narrower InsertWhere/MatchPolicy
        # Literals. EditOp.__post_init__ validates both against the exact
        # same literal sets and raises BadInput on a bad value, so this is
        # sound at runtime even though it's untyped here.
        op = EditOp(
            op="edit" if op_kind == "edit" else "insert",
            find=find,
            text=text,
            before=before,
            after=after,
            where=where,  # type: ignore[arg-type]
            match=match,  # type: ignore[arg-type]
            nth=nth,
            region_label=region_label,
            base_line=base_line,
        )
        result = apply_edit(region_text, op)

        # Splice the post-edit region back into the full file.
        if region is None:
            new_content = result.new_buffer
        else:
            new_content = write.splice_lines(
                full,
                start_line=region_start,
                end_line=region_end,
                replacement=result.new_buffer,
            )

        # Compute pre_in_region for the qualname-drop gate. Symbols
        # whose source lines overlap any edited span are at risk —
        # if they don't appear in the post-buffer, the gate fires.
        pre_in_region: set[str] = set()
        if op_kind == "edit":
            for sym in mod.symbols:
                if sym.kind == "module":
                    continue
                for span_start, span_end in result.edited_spans:
                    if not (sym.end_line < span_start or sym.start_line > span_end):
                        pre_in_region.add(sym.qualname)
                        break
        # mode='insert' adds bytes adjacent to existing symbols but
        # cannot drop them (the matched anchor is preserved). Empty
        # pre-set is correct.

        n_spans = len(result.edited_spans)
        verb = "edited" if op_kind == "edit" else "inserted"
        span_str = ", ".join(
            f"L{a}-{b}" if a != b else f"L{a}" for a, b in result.edited_spans
        )
        change_summary = (
            f"{verb} {n_spans} span{'s' if n_spans != 1 else ''} "
            f"in {region_label} ({span_str})"
        )

        return self._finalize_write(
            parsed=parsed,
            path=path,
            new_content=new_content,
            pre_in_region=pre_in_region,
            allow_rename=allow_rename,
            change_summary=change_summary,
            dry_run=dry_run,
            edited_spans=result.edited_spans,
            region_label=region_label,
            match_policy=op.match,
        )

    # ── put helpers ────────────────────────────────────────────────

    def _require_existing_file(
        self, parsed: _ParsedId, root: Path
    ) -> tuple[Path, ModuleIndex]:
        """Resolve `parsed` to (existing path, indexed module). Raises
        NotFound if either is missing."""
        idx = self.cache.get(root)
        if parsed.file is None:
            raise BadInput(
                "missing file path in id",
                next='name the file: get {"path": "python/get", "id": "<repo-alias>/path/to/file.py"}',
            )
        mod = idx.file(parsed.file)
        if mod is None:
            raise NotFound(
                f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        return root / parsed.file, mod

    def _resolve_replace_region(
        self, parsed: _ParsedId, root: Path
    ) -> tuple[Path, ModuleIndex, tuple[int, int] | None]:
        """Map a replace/delete address to (path, module, region).

        `region` is None for whole-file replace; otherwise an
        inclusive 1-indexed (start, end) line range. Raises NotFound
        if the symbol or file is missing.
        """
        idx = self.cache.get(root)

        # Qualname address.
        if parsed.qualname is not None:
            if parsed.block_selector is not None:
                # `~<param>` on a `::` id is a read selector (params
                # view); it names no editable region.
                raise BadInput(
                    f"~{parsed.block_selector!r} names a param, not an editable region",
                    next=f"edit the symbol itself: "
                    f"id='{qualname_id(parsed.alias, parsed.qualname, idx)}'",
                )
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                parsed.qualname,
                fallback_next=f"{render_verb('search', 'python', q=str(parsed.qualname.split('.')[-1]))}",
            )
            mod = idx.file(sym.file)
            assert mod is not None
            return root / sym.file, mod, (sym.start_line, sym.end_line)

        # File address (with optional selector).
        if parsed.file is None:
            raise BadInput(
                "replace/delete requires a file path or qualname",
                next="pass a file path or qualname in id= — find it with "
                'search {"t": "python", "q": "<name>"}',
            )
        mod = idx.file(parsed.file)
        if mod is None:
            raise NotFound(
                f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )

        if parsed.start_line is not None:
            end_line = parsed.end_line or parsed.start_line
            # A range that doesn't touch the file at all (start past EOF,
            # or start below line 1) is a caller error, not something to
            # silently clamp into an empty/misplaced splice — mirrors the
            # GET-path check in ``_render_file`` (gr311337's follow-up):
            # a write-path selector should reject the same way a read
            # does, not clamp and edit the wrong lines.
            text = (root / parsed.file).read_text(encoding="utf-8")
            total_lines = len(text.splitlines())
            if parsed.start_line < 1 or parsed.start_line > max(total_lines, 1):
                raise BadInput(
                    f"line range L{parsed.start_line}-{end_line} outside file "
                    f"(1-{total_lines})",
                    next=f"{render_verb('get', 'python', id=f'{parsed.alias}/{parsed.file}', view='outline')}",
                )
            return (
                root / parsed.file,
                mod,
                (parsed.start_line, end_line),
            )
        if parsed.block_selector is not None:
            block_sym = _resolve_block_selector(mod, parsed.block_selector)
            if block_sym is None:
                raise NotFound(
                    f"no symbol {parsed.block_selector!r} in {parsed.file}",
                    next=f"{render_verb('get', 'python', id=f'{parsed.alias}/{parsed.file}', view='outline')}",
                )
            return (
                root / parsed.file,
                mod,
                (block_sym.start_line, block_sym.end_line),
            )

        # No selector → whole-file replace.
        return root / parsed.file, mod, None

    def _finalize_write(
        self,
        *,
        parsed: _ParsedId,
        path: Path,
        new_content: str,
        pre_in_region: set[str],
        allow_rename: bool,
        change_summary: str,
        dry_run: bool | str = False,
        edited_spans: tuple[tuple[int, int], ...] = (),
        region_label: str = "",
        match_policy: str = "unique",
    ) -> Response:
        """Run gates 1-3, write atomically, refresh cache, render the response.

        On any *blocking* gate failure (1 or 2), this raises ``BadInput``
        before any disk write. Gate 3 (ruff) never blocks; ruff failures
        proceed with the unfixed buffer and a warning surfaced in the
        response.

        When ``dry_run`` is set (``True`` / ``"diff"`` / ``"full"``), the
        same gates run on the post-edit buffer (so the agent sees would-it-
        validate?) but the atomic write is skipped and the response is the
        proposed diff or post-edit region instead. Disk and cache are
        untouched. Only ``mode='edit'`` / ``mode='insert'`` callers pass
        meaningful ``edited_spans`` / ``region_label``; older modes leave
        them as defaults and get the standard write response.
        """
        dry_mode = normalize_dry_run(dry_run)

        # Gate 1 — AST parse.
        ast_gate = write.gate_ast(new_content, filename=str(path))
        if not ast_gate.ok:
            raise BadInput(
                f"ast.parse failed on the post-edit buffer: {ast_gate.detail}",
                next="check the indentation / syntax of the replacement text",
            )

        # Compute the pre-edit module qualname for gate 2's qualname extraction.
        # If this is a brand-new file we don't have a ModuleIndex; derive the
        # qualname from the file path.
        module_qn = _module_qualname_for(path, repo_root=self.roots[parsed.alias])
        post_qns = write.qualnames_in_text(new_content, module_qualname=module_qn)
        qn_gate = write.gate_qualnames(
            pre_in_region=pre_in_region,
            post_in_file=post_qns,
            allow_rename=allow_rename,
        )
        if not qn_gate.ok:
            raise BadInput(
                f"qualname-drop gate failed: {qn_gate.detail}; "
                f"dropped: {sorted(qn_gate.dropped)!r}",
                next="add allow_rename=True if the rename or removal is intentional",
            )

        # Gate 3 — ruff (always runs, never blocks).
        canonical, ruff_changes = write.run_ruff(new_content, path)

        if dry_mode is not None:
            return self._render_dry_run(
                parsed=parsed,
                path=path,
                pre=path.read_text(encoding="utf-8") if path.exists() else "",
                post=canonical,
                edited_spans=edited_spans,
                region_label=region_label or change_summary,
                match_policy=match_policy,
                ast_gate=ast_gate,
                qn_gate=qn_gate,
                ruff_changes=ruff_changes,
                mode=dry_mode,
            )

        # Atomic write of the canonical buffer.
        write.atomic_write(path, canonical)
        _LAST_FORMAT.set(new_content)  # pre-format text, for edit()'s range:

        # Force the cache to re-stat this file on the next get(); the
        # mtime change is what triggers reparse, so this is implicit.
        # No explicit drop needed — RepoCache.get() handles it.

        relative = path.relative_to(self.roots[parsed.alias]).as_posix()
        mod = index_module_bytes(
            canonical.encode("utf-8"), qualname=module_qn, file_relative=relative
        )
        local = (
            parsed.qualname.removeprefix(module_qn + ".")
            if parsed.qualname
            else parsed.block_selector
        )
        from precis.python_index.address import format_id

        target = format_id(_ParsedId(parsed.alias, file=relative, block_selector=local))
        if parsed.qualname:
            change_summary = change_summary.replace(
                f"{parsed.alias}::{parsed.qualname}", target
            )
        body = _render_put_response(
            parsed, ast_gate, qn_gate, ruff_changes, change_summary, target=target
        )
        sym = (
            mod.by_qualname(parsed.qualname)
            if parsed.qualname
            else _resolve_block_selector(mod, local)
            if local
            else mod.module_symbol
        )
        if sym is not None:
            body += "\n" + reference(parsed.alias, sym, mod)
        return Response(body=body)

    def _render_dry_run(
        self,
        *,
        parsed: _ParsedId,
        path: Path,
        pre: str,
        post: str,
        edited_spans: tuple[tuple[int, int], ...],
        region_label: str,
        match_policy: str,
        ast_gate: write.GateResult,
        qn_gate: write.GateResult,
        ruff_changes: write.RuffChanges,
        mode: str,  # 'diff' or 'full'
    ) -> Response:
        """Render a dry-run response for python: header + (diff | full).

        The header surfaces gate-by-gate results so the agent knows
        whether the proposed edit would pass validation (gates 1+2) and
        whether ruff made any incidental changes (a hunk count outside
        ``edited_spans``).
        """
        within, outside = classify_diff_hunks(pre, post, edited_spans)
        ruff_note = (
            f"would format ({within} hunk{'s' if within != 1 else ''} on edited spans, "
            f"{outside} unrelated)"
            if ruff_changes.ok and ruff_changes.changed
            else (
                "no changes"
                if ruff_changes.ok
                else f"unavailable ({ruff_changes.error or 'unknown'})"
            )
        )
        extras = [
            ("ast.parse:", "ok" if ast_gate.ok else f"FAILED - {ast_gate.detail}"),
            (
                "qualname-drop:",
                "ok" if qn_gate.ok else f"FAILED - dropped {qn_gate.dropped!r}",
            ),
            ("ruff:", ruff_note),
        ]
        label = region_label or f"{parsed.alias}/{parsed.file or '?'}"
        header = render_dry_run_header(
            region_label=label,
            edited_spans=edited_spans,
            match_policy=match_policy,
            extras=extras,
        )
        if mode == "full":
            body = render_dry_run_full(
                post,
                edited_spans=edited_spans,
                region_label=label,
            )
        else:
            file_label = f"{parsed.alias}/{parsed.file or path.name}"
            diff = format_unified_diff(pre, post, file_label=file_label).rstrip("\n")
            body = diff or "(no diff - pre and post are identical)"
        return Response(body="\n".join([*header, "", body]))

    # ── helpers ────────────────────────────────────────────────────

    def _check_expected_root(
        self,
        alias: str,
        expected_root: str,
        *,
        selector: str | None = None,
        q: str | None = None,
    ) -> None:
        """Refuse when ``alias`` resolves to a different root than asserted.

        On mismatch the ack names the alias that *does* resolve to the
        expected root — substituted into the caller's own selector — as a
        callable ``next`` (gr613471: the bare "inspect the configured
        checkout" hint gave worktree callers no recovery path). ``selector``
        is the caller's full ``id=`` (get) or ``scope=`` (search); ``q``
        marks the search verb.
        """
        root = self._resolve_alias(alias)
        expected = Path(expected_root).expanduser()
        if root == expected.resolve():
            return
        # The caller can see the same checkout through the host mount.
        # Reuse discovery's configured prefix map, never guess from a basename.
        if self.worktrees is not None:
            expected = self.worktrees.translate_path(str(expected))
        if root == expected.resolve():
            return
        hint = (
            f"{render_verb('get', 'python', id=alias)} without expected_root "
            "to inspect the configured checkout, or Read/`rg` (Bash) in your own tree; "
            "expected_root grants no access or registration"
        )
        match = self._alias_for_root(expected.resolve())
        if match is not None and match != alias and selector is not None:
            target = f"{match}{selector[len(alias) :]}"
            call = (
                f"{render_verb('search', 'python', q=q, scope=target)}"
                if q is not None
                else f"{render_verb('get', 'python', id=target)}"
            )
            hint = f"{call} — alias {match!r} resolves to the expected root; " + hint
        raise BadInput(
            f"Python root mismatch: alias={alias!r}, configured={str(root)!r}, "
            f"expected={expected_root!r}; available aliases={list(self.roots)!r}",
            next=hint,
        )

    def _alias_for_root(self, root: Path) -> str | None:
        """The alias (static root or live worktree) that resolves to ``root``."""
        for alias, path in self.roots.items():
            if path == root:
                return alias
        for alias, path in self._worktree_listing().items():
            # A static root of the same name shadows the worktree alias
            # (``_resolve_alias`` checks static roots first), so recommending
            # it would read the static checkout instead of ``root``.
            if alias in self.roots:
                continue
            if path == root:
                return alias
        return None

    def _index(self, alias: str, root: Path) -> RepoIndex:
        if (
            self.worktrees is not None
            and alias not in self.roots
            and self.worktrees.owns(alias)
        ):
            for gone in self.worktrees.touch(alias, root):
                self.cache.drop(gone)
        decision: PinDecision | None = None
        index_root = root
        if alias in self._pin_aliases:
            decision = self._pinner.resolve(root)
            index_root = decision.index_root
        try:
            idx = self.cache.get(index_root)
        except OSError as exc:
            raise NotFound(
                f"Python root {alias!r} unavailable: {index_root}; index freshness unknown "
                f"({type(exc).__name__})",
                next='get {"path": "python/get"} to inspect configured roots',
            ) from exc
        note_index(alias, idx)
        if decision is not None:
            note_pin(alias, root, _pin_fragment(decision, idx))
        return idx

    def _worktree_listing(self) -> dict[str, Path]:
        if self.worktrees is None:
            return {}
        listing, gone = self.worktrees.listing()
        for path in gone:
            self.cache.drop(path)
        wts = {a: w.path for a, w in listing.items()}
        live = set(wts.values())
        # Reap orphan builds: a warm queued on the per-root lock can land
        # in the cache after its drop ran — the registry LRU never saw
        # it, so nothing else frees it. Evict any cached root the
        # registry once named (``_wt_seen``) and no longer lists; static
        # and workspace roots are never in that set.
        for root in self.cache.known_roots():
            if root in self._wt_seen and root not in live:
                self.cache.drop(root)
        self._wt_seen.update(live)
        self._warm_new_worktrees(wts)
        return wts

    #: Concurrent warm threads — AST parsing is GIL-bound anyway.
    _WT_WARM_INFLIGHT_MAX = 1
    #: ``PRECIS_PYTHON_WT_WARM_MAX`` — how many warm-built worktree
    #: indexes to hold at once; 0 disables speculative warming.
    _WT_WARM_MAX_ENV = "PRECIS_PYTHON_WT_WARM_MAX"
    _WT_WARM_MAX_DEFAULT = 4

    def _warm_new_worktrees(self, wts: dict[str, Path]) -> None:
        """Background-warm worktree corpora discovered *after* the first
        listing (gr525769).

        The first scan is the baseline — the trees it names are marked,
        never warmed: there is no boot-time scan+warm anymore, so a
        corpus warms only when a later listing discovers a new tree (the
        likeliest next navigation target when sibling sessions open
        worktrees). The per-root lock inside ``RepoCache.warm`` joins a
        real call that races the warm into one build. Newest checkouts
        (dir mtime) warm first, bounded to ``_WT_WARM_INFLIGHT_MAX``
        concurrent builds and ``PRECIS_PYTHON_WT_WARM_MAX`` warm-built
        indexes held at once (default 4; 0 disables speculative warming
        entirely) — a live-held count, not a lifetime total: evicting a
        warmed index frees the slot. Speculative warms deliberately do
        NOT enter the registry LRU: a warm must never evict a corpus a
        real query is using.
        """
        if not self._wt_warm_primed:
            self._wt_warm_primed = True
            self._wt_warmed.update(wts)
            return
        self._wt_warmed.intersection_update(wts)
        fresh = [a for a in wts if a not in self._wt_warmed]
        if not fresh:
            return
        warm_max = env_int(self._WT_WARM_MAX_ENV, self._WT_WARM_MAX_DEFAULT, lo=0)
        if warm_max == 0:
            return
        known = set(self.cache.known_roots())
        self._wt_warm_built.intersection_update(known)
        cands: list[tuple[float, str]] = []
        for a in fresh:
            if wts[a] in known:
                self._wt_warmed.add(a)  # already built — nothing to warm
                continue
            try:
                cands.append((wts[a].stat().st_mtime, a))
            except OSError:
                continue
        cands.sort(key=lambda c: (-c[0], c[1]))
        with self._wt_warm_lock:
            for _mtime, a in cands:
                if (
                    a in self._wt_warmed
                    or len(self._wt_warm_inflight) >= self._WT_WARM_INFLIGHT_MAX
                    or len(self._wt_warm_built) >= warm_max
                ):
                    continue
                self._wt_warmed.add(a)
                self._wt_warm_inflight.add(a)
                self._wt_warm_built.add(wts[a])
                threading.Thread(
                    target=self._warm_one,
                    args=(a, wts[a]),
                    name=f"python-wt-warm-{a}",
                    daemon=True,
                ).start()

    def _warm_one(self, alias: str, path: Path) -> None:
        try:
            self.cache.warm(path, wanted=lambda: self._still_listed(path))
        except Exception as exc:  # speculative — never propagate
            log.debug("worktree corpus warm for %s failed: %r", alias, exc)
        finally:
            with self._wt_warm_lock:
                self._wt_warm_inflight.discard(alias)

    def _still_listed(self, path: Path) -> bool:
        """``path`` still names a root in the last worktree listing.

        Reads the snapshot, never ``listing()`` itself: the registry is
        not locked, so a warm-thread ``listing()`` could race a request
        thread's ``touch()`` and would swallow the once-only ``gone``
        report (idle-expired trees would never be dropped).
        """
        if self.worktrees is None:
            return False
        return any(w.path == path for w in self.worktrees.snapshot().values())

    def git_dir_for(self, root: Path) -> Path | None:
        """GIT_DIR for a worktree root (its own ``.git`` file is host-pathed)."""
        return None if self.worktrees is None else self.worktrees.git_dir_for(root)

    def _resolve_alias(self, alias: str) -> Path:
        if alias in self.roots:
            return self.roots[alias]
        wts = self._worktree_listing()
        if alias in wts:
            return wts[alias]
        if self.workspaces is not None and self.workspaces.owns(alias):
            return self.workspaces.resolve(alias)
        if self.worktrees is not None and self.worktrees.owns(alias):
            raise NotFound(
                f"worktree {alias!r} not configured: its directory does not exist "
                f"(or is not a registered git worktree under the mapped prefix)",
                options=[*self.roots, *wts],
                next='Read/`rg` (Bash) in your own tree, or get {"path": "python/get"} to list roots',
            )
        raise NotFound(
            f"unknown python repo alias {alias!r}",
            options=list(self.roots),
            next='get {"path": "python/get"} to list configured repos',
        )

    def owns_alias(self, alias: str) -> bool:
        """True when ``alias`` names one of this index's roots — a static
        configured root, a live worktree, or a workspace (``ws-…``).

        Pure predicate, never raises: unlike :meth:`_resolve_alias`, a
        registered-but-gone worktree answers False here instead of
        raising, so the dispatcher can use this to self-identify
        ``<alias>::<qualname>`` ids without ``kind=`` (gr648740) and
        still let the handler itself produce the precise NotFound when
        the id is otherwise bad.
        """
        if not alias or "/" in alias or "::" in alias or "~" in alias:
            return False
        if alias in self.roots:
            return True
        try:
            if alias in self._worktree_listing():
                return True
        except Exception:  # pragma: no cover — registry outage etc.
            log.debug("worktree listing probe failed", exc_info=True)
        if self.workspaces is not None and self.workspaces.owns(alias):
            return True
        return self.worktrees is not None and self.worktrees.owns(alias)

    def _code_anchor_repo(self, alias: str) -> str | None:
        if alias in self.roots:
            root = self.roots[alias]
        elif self.worktrees is not None and alias in self._worktree_listing():
            root = self.worktrees.main
        else:
            return None
        # Multiple public aliases can name the same repository root.
        for name in ("main", "precis", *sorted(self.roots)):
            if self.roots.get(name) == root:
                return name
        return None

    def _mint_code_anchor(self, id: str | int | None, note: Any) -> Response:
        self._require_legacy_anchors()
        self._check_writes_enabled()
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            raise BadInput(
                "note must be text of at most 2000 characters", next=anchors.MINT_NEXT
            )
        parsed = _parse_id(str(id or "/"))
        lo, hi = parsed.start_line, parsed.end_line
        if (
            parsed.file is None
            or lo is None
            or hi is None
            or lo < 1
            or hi - lo not in (1, 2)
        ):
            raise BadInput(
                "anchor mint requires a two- or three-line Python file range",
                next=anchors.MINT_NEXT,
            )
        repo = self._code_anchor_repo(parsed.alias)
        if repo is None:
            raise BadInput(
                "anchor mint requires a registered repository checkout",
                next=anchors.MINT_NEXT,
            )
        store = self._store_or_none()
        if store is None:
            raise Unsupported(
                "anchor mint requires a database",
                next="use a database-backed Python server",
            )
        root = self._resolve_alias(parsed.alias)
        idx = self._index(parsed.alias, root)
        mod = idx.file(parsed.file)
        if mod is None or mod.parse_error or hi > mod.module_symbol.end_line:
            raise BadInput(
                "anchor range is outside a parsed Python file", next=anchors.MINT_NEXT
            )
        sym = min(
            (s for s in mod.symbols if s.start_line <= lo <= hi <= s.end_line),
            key=lambda s: (s.line_count, s.kind == "module"),
        )
        snippet = (mod.source or "").splitlines()[lo - 1 : hi]
        if len(snippet) != hi - lo + 1 or not any(line.strip() for line in snippet):
            raise BadInput(
                "anchor range must contain source code", next=anchors.MINT_NEXT
            )
        sha = impact_mod._Git(root, self.git_dir_for(root)).resolve_rev("HEAD")
        observation = anchors.Observation(
            repo,
            mod.qualname,
            sym.qualname,
            mod.file,
            lo,
            snippet,
            sha,
            note,
            mod.sha256,
        )
        handle, line, created, shared_handle = anchors.mint(
            store, observation, mod, sym
        )
        verb = "minted" if created else "refreshed"
        return Response(
            body=f"{verb} {handle} ({shared_handle}) — {parsed.alias}/{mod.file}:{line}",
            reused=not created,
        )

    def _get_code_anchor(
        self, handle: str, view: str | None, *, checkout: Any, expected_root: str | None
    ) -> Response:
        self._require_legacy_anchors()
        view = view or "bare"
        if view not in anchors.VIEWS:
            raise Unsupported(
                f"unknown code anchor view {view!r}",
                options=list(anchors.VIEWS),
                next=f"{render_verb('get', 'python', id=handle, view='meta')}",
            )
        store = self._store_or_none()
        if store is None:
            raise Unsupported(
                "code anchor lookup requires a database",
                next="use a database-backed Python server",
            )
        record = anchors.read(store, handle)
        if record is None:
            raise NotFound(f"unknown code anchor {handle}", next=anchors.MINT_NEXT)
        observation, location, anchor_id = record
        if observation is None:
            if checkout is not None or expected_root is not None:
                raise BadInput(
                    "a legacy anchor has no recorded checkout to assert",
                    next=f"{render_verb('get', 'python', id=handle, view='meta')}",
                )
            body = f"{handle} stale: legacy location has no source observation — {location}"
            if view == "meta":
                body += f"\ngripe comments: {anchors.comments(store, handle)}"
            return Response(body=body)

        alias = checkout if checkout is not None else observation.repo
        detail = ""
        if view == "meta":
            detail = (
                f"\nrepo: {observation.repo}\nmodule: {observation.module}"
                f"\nsymbol: {observation.qualname}\nobserved sha: {observation.sha}"
                f"\nrecorded range: {observation.file}:{observation.start}"
                f"-{observation.start + len(observation.snippet) - 1}"
                f"\ngripe comments: {anchors.comments(store, handle)}"
            )
            if observation.note:
                detail += f"\nnote: {observation.note}"
        repo = self._code_anchor_repo(observation.repo)
        if repo is None:
            return Response(body=f"{handle} stale: repo not indexed{detail}")
        if not isinstance(alias, str) or self._code_anchor_repo(alias) != repo:
            if checkout is not None:
                raise BadInput(
                    "checkout must identify a checkout of the anchor's repo",
                    next=f"{render_verb('get', 'python', id=handle, view='meta')}",
                )
            return Response(body=f"{handle} stale: repo not indexed{detail}")
        if expected_root is not None:
            self._check_expected_root(alias, expected_root, selector=handle)
        root = self._resolve_alias(alias)
        if not root.is_dir():
            return Response(body=f"{handle} stale: repo not indexed{detail}")
        try:
            idx = self._index(alias, root)
        except NotFound:
            return Response(body=f"{handle} stale: repo not indexed{detail}")
        mod = idx.file(observation.file)
        sym = mod.by_qualname(observation.qualname) if mod is not None else None
        if sym is None:
            sym = idx.symbol(observation.qualname)
            mod = idx.file(sym.file) if sym is not None else None
        review = anchors.review_status(
            impact_mod._Git(root, self.git_dir_for(root)), observation
        )
        if not review and alias != observation.repo:
            main = self._resolve_alias(observation.repo)
            if root != main:
                review = anchors.review_status(
                    impact_mod._Git(main, self.git_dir_for(main)), observation
                )
        flag = f" — {review}" if review else ""
        if anchor_id is not None:
            shared = store.get_anchor(anchor_id)
            assert shared is not None and shared.symbol_path is not None
            old_path, _, _ = shared.symbol_path.partition("::")
            old_module = idx.file(old_path)
            git = impact_mod._Git(root, self.git_dir_for(root))
            head = git.resolve_rev("HEAD")
            old_lines = (old_module.source or "").splitlines() if old_module else []
            if (
                head == shared.fingerprint
                and shared.line_start is not None
                and old_lines[shared.line_start - 1 : shared.line_end]
                == shared.quote.split("\n")
            ):
                resolution = store.relocate_code_anchor(
                    anchor_id, head, {shared.symbol_path: old_lines}
                )
            else:
                sources = {
                    unit.file: (unit.source or "").splitlines()
                    for unit in idx.modules.values()
                }

                def locate_symbol(path: str, line: int) -> str:
                    unit = idx.file(path)
                    if unit is None:
                        return path
                    return f"{path}::{anchors.symbol_at(unit, line).qualname}"

                other_locations = [
                    (path, line)
                    for path, line in anchors.relocate(root, observation.snippet) or []
                    if path not in sources
                ]
                resolution = store.relocate_code_anchor(
                    anchor_id,
                    None,
                    sources,
                    locate_symbol=locate_symbol,
                    other_locations=other_locations,
                )
            line = resolution.line_start
            if line is None or resolution.symbol_path is None:
                reason = (
                    "snippet is ambiguous in repo"
                    if resolution.method == "ambiguous"
                    else "snippet changed in symbol"
                    if sym is not None
                    else "snippet not found"
                )
                return Response(body=f"{handle} stale: {reason}{flag}{detail}")
            current_path, _, _ = resolution.symbol_path.partition("::")
            mod = idx.file(current_path)
            if mod is None:
                return Response(
                    body=f"{handle} {alias}/{current_path}:{line} — moved{flag}{detail}"
                )
            sym = anchors.symbol_at(mod, line)
        else:
            if sym is None:
                candidates = anchors.relocate(root, observation.snippet, index=idx)
                if not candidates:
                    reason = (
                        "snippet not found"
                        if candidates == []
                        else "relocation search unavailable"
                    )
                    return Response(body=f"{handle} stale: {reason}{flag}{detail}")
                shown = ", ".join(
                    f"{alias}/{path}:{line}" for path, line in candidates[:20]
                )
                overflow = ", …" if len(candidates) > 20 else ""
                return Response(
                    body=f"{handle} moved: candidates {shown}{overflow}{flag}{detail}"
                )
            assert mod is not None
            line, reason = anchors.matched_line(mod, sym, observation)
            if line is None:
                return Response(body=f"{handle} stale: {reason}{flag}{detail}")
        note_file(idx, mod)
        moved = (mod.file, line) != (observation.file, observation.start)
        status = " — moved" if moved else " — current" if view == "meta" else ""
        body = f"{handle} {alias}/{mod.file}:{line}{status}{flag}{detail}"
        if view == "context":
            body += "\n" + render.render_source(
                mod.source or "",
                file_label=f"{alias}/{mod.file}",
                start_line=line - 3,
                end_line=line + len(observation.snippet) + 2,
            )
        elif view == "fisheye":
            body += (
                "\n"
                + self.eye(id=f"{alias}::{sym.qualname}", extent="fisheye+1hop").body
            )
        return Response(body=body)

    def _code_anchor_listing(
        self,
        alias: str,
        *,
        mod: ModuleIndex,
        sym: Symbol | None = None,
        lo: int | None = None,
        hi: int | None = None,
    ) -> str:
        store = self._store_or_none()
        if store is None or not hasattr(store, "pool"):
            return ""
        repo = self._code_anchor_repo(alias)
        if repo is None:
            return ""
        known = anchors.listed(
            store,
            repo,
            file=mod.file if sym is None else None,
            qualname=sym.qualname if sym is not None else None,
        )
        body = anchors.listing_lines(known)
        target = None
        if lo is not None and hi is not None and hi - lo in (1, 2):
            target = f"{alias}/{mod.file}~L{lo}-L{hi}"
        elif sym is not None and sym.line_count >= 2:
            target = f"{alias}/{mod.file}~L{sym.start_line}-L{sym.start_line + 1}"
        if target is not None:
            body += render_next_section(
                [
                    (
                        f"{render_verb('put', 'python', mode='anchor', id=target)}",
                        "cite this range",
                    )
                ]
            )
        elif lo is None:
            body += render_next_section(
                [(anchors.MINT_NEXT, "cite a two- or three-line range")]
            )
        return "\n" + body if body else ""

    # ── anchor refs: linking notes to symbols (gr702978) ───────────

    def _require_legacy_anchors(self) -> None:
        if self._copied_database:
            raise Unsupported(
                "note anchors: not on core yet; Python anchor reads and writes require the legacy layout",
                next="use a repo/file.py/symbol@hash reference and its snippet",
            )

    def _resolved_id(self, parsed: _ParsedId, idx: RepoIndex) -> str:
        if parsed.qualname is not None:
            target = qualname_id(parsed.alias, parsed.qualname, idx)
            return target + (
                "~" + parsed.block_selector if parsed.block_selector else ""
            )
        from precis.python_index.address import format_id

        return format_id(parsed)

    def _reference_index(self, parsed: _ParsedId, *, snippet: str | None) -> RepoIndex:
        try:
            root = self._resolve_alias(parsed.alias)
        except NotFound:
            if parsed.content_hash is None and not snippet:
                raise
            # The original alias may have been disabled after the reference
            # was saved. No unconfigured path is opened during recovery.
            return RepoIndex(root=Path("."))
        return self._index(parsed.alias, root)

    def _resolve_reference(
        self, parsed: _ParsedId, idx: RepoIndex, *, snippet: str | None
    ) -> tuple[_ParsedId, RepoIndex, str]:
        """Normalize file symbols, then relocate a stale reference without DB I/O."""
        sym = idx.symbol(parsed.qualname) if parsed.qualname is not None else None
        if parsed.file is not None and (mod := idx.file(parsed.file)) is not None:
            if parsed.block_selector is not None:
                selector, sep, param = parsed.block_selector.partition("~")
                sym = _resolve_block_selector(mod, selector)
                if sym is not None:
                    parsed = dataclasses.replace(
                        parsed,
                        file=None,
                        qualname=sym.qualname,
                        block_selector=param if sep else None,
                    )
            elif parsed.start_line is None:
                sym = mod.module_symbol
        digest = parsed.content_hash
        clean = dataclasses.replace(parsed, content_hash=None)
        if sym is not None:
            mod = idx.file(sym.file)
            assert mod is not None
            changed = digest is not None and symbol_hash(sym, mod) != digest
            return clean, idx, f"changed since {digest}" if changed else ""
        # A name bound by an import points at its definition, even when
        # the defining package lives in a different enabled checkout.
        if parsed.qualname is not None:
            parts = parsed.qualname.split(".")
            for boundary in range(len(parts) - 1, 0, -1):
                importing = idx.module(".".join(parts[:boundary]))
                if importing is None:
                    continue
                bound = importing.imports.get(parts[boundary])
                if bound is None:
                    break
                destination = ".".join([bound, *parts[boundary + 1 :]])
                if idx.symbol(destination) is not None:
                    break  # preserve the same-repo re-export hint
                for alias, root in self.roots.items():
                    if alias == parsed.alias:
                        continue
                    other = idx if alias == parsed.alias else self._index(alias, root)
                    if other.symbol(destination) is not None:
                        relocated = dataclasses.replace(
                            clean, alias=alias, qualname=destination
                        )
                        resolved, other, warning = self._resolve_reference(
                            dataclasses.replace(relocated, content_hash=digest),
                            other,
                            snippet=snippet,
                        )
                        notice = f"import resolves to {qualname_id(alias, destination, other)}"
                        return (
                            resolved,
                            other,
                            notice + (f"; {warning}" if warning else ""),
                        )
                break
        if digest is None and not snippet:
            return clean, idx, ""
        indexes = {parsed.alias: idx}
        indexes.update(
            {
                a: self._index(a, root)
                for a, root in self.roots.items()
                if a != parsed.alias
            }
        )
        candidates = (
            [
                (a, index, s)
                for a, index in indexes.items()
                for s in index.by_hash(digest)
            ]
            if digest
            else []
        )
        if parsed.file is not None and parsed.block_selector is not None:
            candidates = [
                (a, index, s) for a, index, s in candidates if s.kind != "module"
            ]
        elif parsed.file is not None:
            candidates = [
                (a, index, s) for a, index, s in candidates if s.kind == "module"
            ]
        if not candidates and snippet:
            module_reference = (
                (parsed.block_selector is None) if parsed.file is not None else None
            )
            candidates = [
                (a, index, s)
                for a, index in indexes.items()
                for mod in index.modules.values()
                for s in mod.symbols
                if (
                    module_reference is None or (s.kind == "module") == module_reference
                )
                and symbol_snippet(s, mod) == snippet.strip()
            ]
            if not candidates:
                key = snippet_key(snippet)
                candidates = [
                    (a, index, s)
                    for a, index in indexes.items()
                    for mod in index.modules.values()
                    for s in mod.symbols
                    if (
                        module_reference is None
                        or (s.kind == "module") == module_reference
                    )
                    and snippet_key(symbol_snippet(s, mod)) == key
                ]
        if parsed.qualname is not None:
            same_name = [
                (a, index, s)
                for a, index, s in candidates
                if s.name == parsed.qualname.rsplit(".", 1)[-1]
            ]
            if same_name:
                candidates = same_name
        if len(candidates) > 1:
            raise BadInput(
                "reference has several candidates",
                options=[
                    qualname_id(a, s.qualname, index) for a, index, s in candidates
                ],
                next="choose a candidate id and read it",
            )
        if candidates:
            alias, index, found = candidates[0]
            target = qualname_id(alias, found.qualname, index)
            return (
                _ParsedId(
                    alias,
                    file=found.file if found.kind == "module" else None,
                    qualname=found.qualname if found.kind != "module" else None,
                    block_selector=clean.block_selector if clean.qualname else None,
                ),
                index,
                f"moved to {target}",
            )
        raise NotFound(
            f"Python reference {self._resolved_id(clean, idx)!r} not found by hash or snippet",
            next=render_verb(
                "search",
                "python",
                q=snippet
                or (
                    parsed.qualname or parsed.block_selector or parsed.file or ""
                ).split(".")[-1],
            ),
        )

    def _store_or_none(self) -> Any | None:
        """The booted hub's store, or ``None`` (python reads must stay
        DB-free on a store-less hub — every anchor/inbound-notes surface
        degrades to 'not available' instead of raising)."""
        if self._copied_database:
            return None
        return getattr(self, "store", None) or getattr(
            getattr(self, "hub", None), "store", None
        )

    def symbol_anchor(
        self, qualname: str, *, alias: str | None = None
    ) -> tuple[str, str] | None:
        """``(alias, rel_file)`` when a registered root's index resolves
        ``qualname``, else ``None``. ``alias=`` restricts the probe to that
        root (the handle a search row printed names its root); without it
        the first root alphabetically that has the symbol wins.

        The mint/validate predicate behind ``python:<qualname>`` mentions
        and link targets: an unknown qualname never mints an anchor.
        Static roots only — worktree corpora are session-scoped and must
        not mint persistent anchors.
        """
        for name in [alias] if alias is not None else sorted(self.roots):
            if name not in self.roots:
                continue
            try:
                idx = self._index(name, self.roots[name])
            except NotFound:
                continue
            sym = idx.symbol(qualname)
            if sym is not None:
                return name, sym.file
        return None

    def anchor_identifier(self, identifier: str) -> tuple[str, str]:
        """Resolve a canonical note-link target to the legacy anchor identity."""
        self._require_legacy_anchors()
        parsed = _parse_id(identifier)
        if parsed.alias not in self.roots:
            raise BadInput(
                "persistent Python anchors require a configured static repo",
                next="use a static repo alias from python/get",
            )
        idx = self._reference_index(parsed, snippet=None)
        parsed, idx, _ = self._resolve_reference(parsed, idx, snippet=None)
        sym: Symbol | None
        if parsed.qualname is not None:
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                parsed.qualname,
                fallback_next=render_verb("search", "python", q=parsed.qualname),
            )
        elif (
            parsed.file is not None
            and parsed.block_selector is None
            and parsed.start_line is None
        ):
            mod = idx.file(parsed.file)
            sym = mod.module_symbol if mod is not None else None
        else:
            sym = None
        if sym is None or parsed.block_selector is not None:
            raise BadInput(
                "Python link targets require a module or symbol id",
                next="use repo/path/file.py/Class/method",
            )
        return parsed.alias, sym.qualname

    #: Inbound-notes section cap (rows) before the visible overflow line.
    _NOTES_CAP = 8

    def _inbound_notes(self, qualname: str) -> tuple[str, list[str]] | None:
        """``(anchor_handle, rows)`` of notes linking this symbol's anchor
        ref, or ``None`` when there is no anchor (nothing has ever linked
        it) or no store is bound. Empty rows with a handle = the anchor
        exists but nothing cites it yet."""
        store = self._store_or_none()
        if store is None:
            return None
        rid = store.python_symbol_ref_id(qualname)
        if rid is None:
            return None
        handle = handle_registry.format_handle("python", rid)
        links = store.links_for(rid, direction="in")
        if not links:
            return handle, []
        src_ids = sorted({l.src_ref_id for l in links})
        refs = store.fetch_refs_by_ids(src_ids, include_deleted=False)
        rows: list[str] = []
        seen: set[int] = set()
        for link in links:
            src = refs.get(link.src_ref_id)
            if src is None or src.id in seen:
                continue  # live refs only; one row per citing ref
            seen.add(src.id)
            label = handle_registry.try_format(src.kind, src.id) or (
                f"{src.kind}:{src.public_id}"
            )
            title = " ".join((src.title or "").split())
            rows.append(f"  {label} — {title}" if title else f"  {label}")
        if len(rows) > self._NOTES_CAP:
            rows = rows[: self._NOTES_CAP] + [
                f"  … +{len(rows) - self._NOTES_CAP} more citing notes not shown"
            ]
        return handle, rows

    def _notes_section(self, qualname: str) -> str | None:
        """The rendered ``Notes:`` block for get/eye — ``None`` when there
        is no anchor, no store, or no inbound edges (the common case adds
        no noise to symbol reads)."""
        got = self._inbound_notes(qualname)
        if got is None:
            return None
        handle, rows = got
        if not rows:
            return None
        return "\n— notes citing this symbol —\n" + "\n".join(rows)

    def _gone_stub(self, alias: str, qualname: str, idx: RepoIndex) -> str | None:
        """A 'gone' card when the qualname has a live anchor but no symbol
        in the current index — code can be renamed or purged (the rest
        stays in git), and a linked symbol must degrade to this instead of
        a bare NotFound (gr702978).

        ``None`` when there is no anchor — the caller's ordinary NotFound
        (with its did-you-mean rename suggestions from the code index)
        stands. The stub itself carries the same suggestions plus the
        anchor's inbound notes, so a reader landing on moved code gets
        both the likely new address and whatever the notes still say.
        """
        got = self._inbound_notes(qualname)
        if got is None:
            return None
        handle, rows = got
        store = self._store_or_none()
        anchor = (
            store.get_ref(kind="python", id=qualname) if store is not None else None
        )
        seen_at = ""
        if anchor is not None:
            meta = anchor.meta or {}
            bits = [str(b) for b in (meta.get("alias"), meta.get("file")) if b]
            if bits:
                seen_at = f" (last seen as {'/'.join(bits)})"
        lines = [
            f"# gone: {alias}::{qualname}",
            "",
            f"▸ {alias}::{qualname} — not in the current index of repo "
            f"{alias!r}; the code was renamed or purged{seen_at}.",
            f"anchor `python:{qualname}` is live; notes citing it follow.",
        ]
        close = _close_symbol_matches(idx, qualname)
        if close:
            lines.append(
                "did you mean "
                + ", ".join(
                    f"{render_verb('get', 'python', id=qualname_id(alias, q))}"
                    for q in close
                )
            )
        if rows:
            lines.append("")
            lines.append("— notes citing this symbol —")
            lines.extend(rows)
        return "\n".join(lines)

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Link-ops on a python symbol's anchor ref (gr702978).

        ``id`` is a qualname (``pkg.mod.Sym``), the get-address form
        ``<alias>::<qualname>``, or ``<module>::<member>``. The anchor ref is
        find-or-minted — validated against the live index, so an unknown symbol refuses
        before anything writes. The target side is the generic
        ``kind:identifier`` grammar (``apply_link_ops``).
        """
        self._require_legacy_anchors()
        from precis.utils.link_tag_ops import (
            apply_link_ops,
            format_link_tag_ack,
            require_link_target,
            validate_link_mode,
        )
        from precis.utils.link_target import (
            _configured_python_roots,
            _require_available_python_root,
        )

        target_s = require_link_target(self.spec.kind, target)
        mode = validate_link_mode(mode)
        hub = getattr(self, "hub", None)
        store = self._store_or_none()
        if store is None:
            raise Unsupported(
                "python does not support link — no store bound on this hub",
                next="run on a store-backed hub (the MCP server)",
            )
        qn = str(id).strip()
        alias = None
        if "/" in qn:
            alias, qn = self.anchor_identifier(qn)
        if "::" in qn:
            lhs, _, rhs = qn.partition("::")
            lhs, rhs = lhs.strip(), rhs.strip()
            if "." in lhs and lhs not in self.roots:
                _require_available_python_root(
                    f"python:{qn}", lhs, _configured_python_roots(hub)
                )
                # 'module::member' (pytest-style): a dotted left side is a
                # module path, not a root alias (gr743290); no joined
                # match refuses rather than anchoring the right side alone.
                qn = f"{lhs}.{rhs}"
            else:
                alias = lhs
                qn = rhs
        if not qn or "/" in qn or "~" in qn:
            raise BadInput(
                f'create {{"path": "python/link"}} id must be a qualname (\'pkg.mod.Sym\'), '
                f"'<alias>::<qualname>' or '<module>::<member>', got {id!r}",
                next='get {"path": "python/get", "id": "<alias>", "view": "toc"} lists modules',
            )
        anchor = self.symbol_anchor(qn, alias=alias)
        if anchor is None:
            scope = (
                f"python root {alias!r}"
                if alias is not None
                else "any registered python root"
            )
            raise NotFound(
                f"no symbol {qn!r} in {scope}",
                next=(
                    'check the qualname: get {"path": "python/get", "id": "<alias>", "view": "toc"}'
                    ', or search {"t": "python", "q": "<name>"}'
                ),
            )
        ref_id = store.ensure_python_ref(qn, alias=anchor[0], file=anchor[1])
        n_added, n_removed, proposals = apply_link_ops(
            store,
            ref_id,
            link=target_s if mode == "add" else None,
            unlink=target_s if mode == "remove" else None,
            rel=rel,
            hub=hub,
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.spec.kind,
                ref_label=qn,
                n_links_added=n_added,
                n_links_removed=n_removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    def _check_writes_enabled(self) -> None:
        if os.environ.get(_READONLY_ENV, "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            raise Unsupported(
                f"python-kind writes are disabled on this server ({_READONLY_ENV}=1)",
                next="reads (get/search) work; edit the repo from a local checkout",
            )

    def _resolve_writable(self, alias: str) -> Path:
        self._check_writes_enabled()
        root = self._resolve_alias(alias)
        if alias not in self.roots:
            raise BadInput(
                f"{alias!r} is a read-only worktree root; python-kind writes are "
                f"disabled there",
                next="use your own Edit/Write tool on the worktree files",
            )
        return root

    def _roots_for_scope(self, scope: str | None) -> dict[str, Path]:
        """Return the `{alias: root}` subset matching a search scope.

        No scope fans out over static roots only; worktree aliases are
        searched only when named explicitly (they mostly duplicate main).
        """
        if scope is None:
            return self.roots
        # First segment up to '::' or '/' is the alias.
        if "::" in scope:
            alias = scope.split("::", 1)[0]
        elif "/" in scope:
            alias = scope.split("/", 1)[0]
        else:
            alias = scope
        if alias in self.roots:
            return {alias: self.roots[alias]}
        wts = self._worktree_listing()
        if alias in wts:
            return {alias: wts[alias]}
        if self.workspaces is not None and self.workspaces.owns(alias):
            try:
                return {alias: self.workspaces.resolve(alias)}
            except NotFound:
                return {}
        return {}

    def _render_placed(
        self,
        parsed: _ParsedId,
        idx: RepoIndex,
        *,
        run: int | str | None = None,
    ) -> Response:
        """``view='placed'`` — per design built from this workspace,
        the frames whose ``qual`` matches the symbol (structure-
        workspaces slice 2p, spec §Join with the python kind)."""
        if parsed.qualname is None:
            raise BadInput(
                "view='placed' takes a symbol id '<alias>::<qualname>'",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/<symbol>', view='placed')}",
            )
        if self.workspaces is None or not self.workspaces.owns(parsed.alias):
            raise BadInput(
                f"view='placed' applies to ws-<slug> workspace roots, "
                f"not {parsed.alias!r}",
                next='get {"path": "python/get", "id": "ws-<slug>::<qualname>", "view": "placed"}',
            )
        sym = _lookup_symbol(
            idx,
            parsed.alias,
            parsed.qualname,
            fallback_next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
        )
        if sym.kind == "module":
            raise BadInput(
                f"view='placed' takes a function or class symbol, not "
                f"module {parsed.qualname!r}",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/<symbol>', view='placed')}",
            )
        if run is not None:
            try:
                run = int(run)
            except (TypeError, ValueError):
                raise BadInput(
                    f"view='placed' args.run takes a run job ref id, got {run!r}",
                    next='"run": "<run job ref id>" — the design\'s '
                    "meta.workspaces names the latest run's job",
                ) from None
        rows = self.workspaces.placed(
            self.workspaces.slug_of(parsed.alias), parsed.qualname, run=run
        )
        return Response(body=render_placed(parsed.alias, parsed.qualname, rows))

    def _render_file(
        self,
        parsed: _ParsedId,
        mod: ModuleIndex,
        idx,
        view: str | None,
    ) -> Response:
        note_file(idx, mod)
        # Line-range selector → source slice (overrides view).
        if parsed.start_line is not None:
            text = mod.source or ""
            end_line = parsed.end_line or parsed.start_line
            total_lines = len(text.splitlines())
            # A range that doesn't touch the file at all (start past EOF,
            # or start below line 1) is a caller error, not something to
            # silently clamp into an empty slice (gr311337 — the inverted
            # case already raised in `_parse_id`; this is the mirror check
            # for the "entirely past EOF" case).
            if parsed.start_line < 1 or parsed.start_line > max(total_lines, 1):
                raise BadInput(
                    f"line range L{parsed.start_line}-{end_line} outside file "
                    f"(1-{total_lines})",
                    next=f"{render_verb('get', 'python', id=f'{parsed.alias}/{mod.file}', view='outline')}",
                )
            body = render.render_source(
                text,
                file_label=f"{parsed.alias}/{mod.file}",
                start_line=parsed.start_line,
                end_line=end_line,
            )
            return Response(
                body=body
                + "\n"
                + write.range_line(text, parsed.start_line, end_line)
                + "\n"
                + reference(parsed.alias, mod.module_symbol, mod)
                + "\n"
                + _enclosing_note(parsed.alias, mod, parsed.start_line, end_line)
                + self._code_anchor_listing(
                    parsed.alias,
                    mod=mod,
                    lo=parsed.start_line,
                    hi=end_line,
                )
            )

        # Block selector → resolve a Track B symbol within this file.
        if parsed.block_selector is not None:
            sym = _resolve_block_selector(mod, parsed.block_selector)
            if sym is None:
                raise NotFound(
                    f"no symbol {parsed.block_selector!r} in {mod.file}",
                    next=f"{render_verb('get', 'python', id=f'{parsed.alias}/{mod.file}', view='outline')}",
                )
            return self._render_symbol(parsed.alias, sym.qualname, idx, view)

        # File-level views.
        if view == "source":
            text = mod.source or ""
            return Response(
                body=render.render_source(
                    text,
                    file_label=f"{parsed.alias}/{mod.file}",
                    start_line=1,
                    end_line=mod.module_symbol.end_line,
                )
                + "\n"
                + reference(parsed.alias, mod.module_symbol, mod)
                + self._code_anchor_listing(parsed.alias, mod=mod)
            )
        if view == "toc":
            raise BadInput(
                "view='toc' applies to a repo, not a file",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        # Default and view='outline'.
        return Response(
            body=render.render_file_outline(parsed.alias, mod)
            + self._code_anchor_listing(parsed.alias, mod=mod)
        )

    def _render_provenance_target(self, parsed, idx) -> Response:
        """Note the addressed file/symbol so the detail block lists its hash."""
        mod = None
        if parsed.qualname is not None:
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                parsed.qualname,
                fallback_next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
            mod = idx.file(sym.file)
        elif parsed.file is not None:
            mod = idx.file(parsed.file)
            if mod is None:
                raise NotFound(
                    f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                    next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
                )
        if mod is not None:
            note_file(idx, mod)
        return Response(body=f"# Provenance detail for {parsed.alias}")

    def _render_params(
        self, parsed: _ParsedId, idx: RepoIndex, *, param: str | None
    ) -> Response:
        """``view='params'`` / ``~<param>`` — per-param table or one doc."""
        if parsed.qualname is None:
            raise BadInput(
                "view='params' takes a symbol id '<alias>::<qualname>'",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/func', view='params')}",
            )
        sym = self._resolve_params_symbol(parsed, idx)
        if sym.kind not in ("function", "method"):
            raise BadInput(
                f"view='params' applies to a function or method "
                f"({sym.qualname!r} is a {sym.kind})",
                next=f"{render_verb('get', 'python', id=qualname_id(parsed.alias, sym.qualname), view='outline')}",
            )
        mod = idx.file(sym.file)
        assert mod is not None
        note_file(idx, mod)
        if param is not None:
            return Response(
                body=pparams.render_param(parsed.alias, sym, param, idx=idx)
            )
        return Response(body=pparams.render_params(parsed.alias, sym, idx=idx))

    def _resolve_params_symbol(self, parsed: _ParsedId, idx: RepoIndex) -> Symbol:
        """Symbol lookup for the params view: exact, then short qualname.

        A *short* qualname (``Board.net``) resolves when exactly one
        symbol's qualname ends with it; a multi-hit answers with the
        candidate list (``options=``) per the refusal contract.
        """
        assert parsed.qualname is not None
        qn = parsed.qualname
        sym = idx.symbol(qn)
        if sym is not None:
            return sym
        candidates = [
            s
            for m in idx.modules.values()
            for s in m.symbols
            if s.qualname.endswith("." + qn)
        ]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            raise BadInput(
                f"short qualname {qn!r} matches {len(candidates)} symbols "
                f"in repo {parsed.alias!r}",
                options=sorted(
                    qualname_id(parsed.alias, s.qualname, idx) for s in candidates
                )[:20],
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/<symbol>', view='params')}",
            )
        raise _symbol_not_found(
            parsed.alias,
            qn,
            idx,
            fallback_next=f"{render_verb('search', 'python', q=str(qn.split('.')[-1]), scope=parsed.alias)}",
        )

    def _render_symbol(
        self, alias: str, qualname: str, idx, view: str | None
    ) -> Response:
        try:
            sym = _lookup_symbol(
                idx,
                alias,
                qualname,
                fallback_next=f"{render_verb('search', 'python', q=str(qualname.split('.')[-1]), scope=alias)}",
            )
        except NotFound:
            # A linked-but-gone symbol degrades to its anchor stub
            # (inbound notes + rename hints), not a bare NotFound
            # (gr702978).
            stub = self._gone_stub(alias, qualname, idx)
            if stub is not None:
                return Response(body=stub)
            raise

        mod = idx.file(sym.file)
        assert mod is not None
        note_file(idx, mod)
        if view == "source":
            text = mod.source or ""
            return Response(
                body=render.render_source(
                    text,
                    file_label=f"{alias}/{sym.file}",
                    start_line=sym.start_line,
                    end_line=sym.end_line,
                )
                + "\n"
                + write.range_line(text, sym.start_line, sym.end_line)
                + "\n"
                + reference(alias, sym, mod)
                + "\n"
                + self._code_anchor_listing(alias, mod=mod, sym=sym)
            )
        if view == "toc":
            raise BadInput(
                "view='toc' applies to a repo, not a symbol",
                next=f"{render_verb('get', 'python', id=alias, view='toc')}",
            )
        # Default and view='outline'.
        others = {
            a: self._index(a, root)
            for a, root in self.roots.items()
            if a != alias and alias in self.roots
        }
        body = render.render_symbol(
            alias, sym, idx, others=others
        ) + self._code_anchor_listing(alias, mod=mod, sym=sym)
        notes = self._notes_section(qualname)
        if notes is not None:
            body += "\n" + notes
        return Response(body=body)

    def _render_tests(
        self,
        *,
        parsed: _ParsedId,
        idx: RepoIndex,
        root: Path,
        depth: int,
        max_results: int,
    ) -> Response:
        """`view='tests'` — ranked test candidates for a file or symbol.

        Evidence is labelled per row (measured coverage > direct call >
        indirect call/fixture > imports > naming). Reads the optional
        per-test ``.coverage`` DB produced by ``scripts/test --coverage``;
        never runs tests or source itself.
        """
        if parsed.start_line is not None or parsed.block_selector is not None:
            raise BadInput(
                "view='tests' takes a file or qualname id (no selector)",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py', view='tests')}",
            )
        if not isinstance(depth, int) or depth < 1 or depth > ptests.MAX_DEPTH:
            raise BadInput(
                f"depth must be an int in [1, {ptests.MAX_DEPTH}]; got {depth!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='tests', depth=ptests.DEFAULT_DEPTH)}",
            )
        if (
            not isinstance(max_results, int)
            or max_results < 1
            or max_results > ptests.MAX_LIMIT
        ):
            raise BadInput(
                f"max_results must be an int in [1, {ptests.MAX_LIMIT}]; "
                f"got {max_results!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='tests', max_results=ptests.DEFAULT_LIMIT)}",
            )
        if parsed.qualname is not None:
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                parsed.qualname,
                fallback_next=f"{render_verb('search', 'python', q=str(parsed.qualname.split('.')[-1]), scope=parsed.alias)}",
            )
        elif parsed.file is not None:
            mod = idx.file(parsed.file)
            if mod is None:
                raise NotFound(
                    f"file {parsed.file!r} not found in repo {parsed.alias!r}",
                    next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
                )
            sym = mod.module_symbol
        else:
            raise BadInput(
                "view='tests' requires a file or symbol id",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py/func', view='tests')}",
            )
        mod = idx.file(sym.file)
        assert mod is not None
        note_file(idx, mod)
        measured = ptests.load_measured(root, idx)
        hits = ptests.discover_tests(sym, idx, depth=depth, measured=measured)
        return Response(
            body=ptests.render_tests(
                alias=parsed.alias,
                sym=sym,
                hits=hits,
                measured=measured,
                depth=depth,
                limit=max_results,
                idx=idx,
            )
        )

    def _render_impact(
        self,
        *,
        parsed: _ParsedId,
        idx: RepoIndex,
        root: Path,
        base: str | None,
        head: str | None,
        depth: int,
        max_results: int,
    ) -> Response:
        """`view='impact'` — bounded change impact.

        ``id='<alias>'`` (or ``<alias>/<file.py>``) + ``args={'base':
        '<rev>'[, 'head': '<rev>'|'worktree']}`` diffs two snapshots and
        fans out over the indexed worktree. ``id='<alias>::<qualname>'``
        takes one symbol as the change seed (no diff).
        """
        if not isinstance(depth, int) or depth < 1 or depth > impact_mod.MAX_DEPTH:
            raise BadInput(
                f"depth must be an int in [1, {impact_mod.MAX_DEPTH}]; got {depth!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='impact', base='HEAD~1', depth=impact_mod.DEFAULT_DEPTH)}",
            )
        if (
            not isinstance(max_results, int)
            or max_results < 1
            or max_results > impact_mod.MAX_LIMIT
        ):
            raise BadInput(
                f"max_results must be an int in [1, {impact_mod.MAX_LIMIT}]; "
                f"got {max_results!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='impact', base='HEAD~1')}",
            )
        measured = ptests.load_measured(root, idx)
        other_roots = [
            a for a in (*self.roots, *self._worktree_listing()) if a != parsed.alias
        ]

        if parsed.qualname is not None:
            if base is not None or head is not None:
                raise BadInput(
                    "view='impact' on a qualname takes no base=/head= — "
                    "the symbol is the change seed",
                    next=f"{render_verb('get', 'python', id=qualname_id(parsed.alias, parsed.qualname), view='impact')}",
                )
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                parsed.qualname,
                fallback_next=f"{render_verb('search', 'python', q=str(parsed.qualname.split('.')[-1]), scope=parsed.alias)}",
            )
            mod = idx.file(sym.file)
            assert mod is not None
            note_file(idx, mod)
            imp = impact_mod.impact_symbol(
                alias=parsed.alias,
                sym=sym,
                idx=idx,
                depth=depth,
                limit=max_results,
                measured=measured,
                other_roots=other_roots,
            )
            return Response(
                body=impact_mod.render_impact(
                    parsed.alias, imp, depth=depth, limit=max_results
                )
            )

        if base is None or not base.strip():
            raise BadInput(
                'view=\'impact\' on an alias or file requires "base": "<rev>"'
                " (head= defaults to the working tree)",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='impact', base='HEAD~1')}",
            )
        if head is not None and not head.strip():
            head = None
        if head in ("worktree", "WORKTREE", "wt"):
            head = None
        git = impact_mod._Git(root, self.git_dir_for(root))
        imp = impact_mod.impact_diff(
            alias=parsed.alias,
            root=root,
            idx=idx,
            git=git,
            base=base,
            head=head,
            only_file=parsed.file,
            depth=depth,
            limit=max_results,
            measured=measured,
            other_roots=other_roots,
        )
        for rel in imp.changed_files:
            m = idx.file(rel)
            if m is not None:
                note_file(idx, m)
        return Response(
            body=impact_mod.render_impact(
                parsed.alias, imp, depth=depth, limit=max_results
            )
        )

    def _render_reverse(
        self, parsed: _ParsedId, idx: RepoIndex, view: str | None
    ) -> Response:
        """`callers` / `importers` / `imports` — `<alias>::<qualname>` ids."""
        if parsed.qualname is None and parsed.file is not None:
            if (mod := idx.file(parsed.file)) is not None:
                parsed = dataclasses.replace(parsed, file=None, qualname=mod.qualname)
        if parsed.qualname is None:
            raise BadInput(
                f"view={view!r} takes an '<alias>::<qualname>' id",
                next=f"{render_verb('get', 'python', id=f'{parsed.alias}/pkg/mod.py', view=view)}",
            )
        qn = parsed.qualname
        others = {
            a: self._index(a, root)
            for a, root in self.roots.items()
            if a != parsed.alias
        }
        if view == "callers":
            sym = _lookup_symbol(
                idx,
                parsed.alias,
                qn,
                fallback_next=f"{render_verb('search', 'python', q=str(qn.split('.')[-1]), scope=parsed.alias)}",
            )
            mod = idx.file(sym.file)
            assert mod is not None
            return Response(
                body=reverse.render_callers(parsed.alias, sym, idx, others=others)
                + self._code_anchor_listing(parsed.alias, mod=mod, sym=sym)
            )
        mod = idx.module(qn)
        if mod is None:
            raise NotFound(
                f"module {qn!r} not found in repo {parsed.alias!r} "
                f"(view={view!r} takes a module qualname)",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='toc')}",
            )
        if view == "importers":
            return Response(
                body=reverse.render_importers(parsed.alias, qn, idx, others=others)
            )
        return Response(
            body=reverse.render_imports(parsed.alias, mod, idx, others=others)
        )

    def _render_callgraph(
        self,
        *,
        parsed: _ParsedId,
        idx: RepoIndex,
        entry: str | None,
        depth: int,
        cross_repo: bool,
    ) -> Response:
        """Build + render an entry-point-rooted static call graph.

        The id MUST be an alias-only address (no file, no qualname,
        no selector). The entry point is supplied as a separate
        kwarg in module-colon-function (`pkg.mod:func`) or dotted
        qualname (`pkg.mod.func`) form.
        """
        if (
            parsed.file is not None
            or parsed.qualname is not None
            or parsed.start_line is not None
            or parsed.block_selector is not None
        ):
            raise BadInput(
                "view='callgraph' takes a bare alias id (no file / qualname / selector)",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='callgraph', entry='pkg.mod:func')}",
            )
        if entry is None or not entry.strip():
            raise BadInput(
                "view='callgraph' requires entry=",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='callgraph', entry='pkg.mod:func', depth=3)}",
            )
        if not isinstance(depth, int) or depth < 1 or depth > 10:
            raise BadInput(
                f"depth must be an int in [1, 10]; got {depth!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='callgraph', entry=entry, depth=3)}",
            )

        other_repos: dict[str, RepoIndex] = {}
        if cross_repo:
            other_repos = {
                a: self._index(a, p) for a, p in self.roots.items() if a != parsed.alias
            }

        # Console-script resolution (MCP critic round 2): if ``entry``
        # is a bare word (no ``.`` and no ``:``), it's almost certainly
        # the *name* of a console script from pyproject.toml —
        # ``precis``, ``pytest``, ``my-cli`` — not a dotted qualname.
        # Look it up in the entries report and rewrite to the
        # underlying ``module:func`` so the caller doesn't have to
        # know the internal plumbing. Collisions across scripts with
        # the same name don't happen (pyproject names are unique per
        # project), so the first (and only) hit wins.
        resolved_entry = entry
        if "." not in entry and ":" not in entry:
            report = entries_mod.find_entries(idx)
            for script in report.console_scripts:
                if script.name == entry:
                    resolved_entry = script.entry
                    break

        try:
            tree = cgraph.build_callgraph(
                idx,
                entry=resolved_entry,
                max_depth=depth,
                other_repos=other_repos or None,
                cross_repo=cross_repo,
            )
        except ValueError as e:
            raise NotFound(
                f"callgraph entry {entry!r} not found in repo {parsed.alias!r}: {e}",
                next=f"{render_verb('search', 'python', q=entry.rsplit('.', 1)[-1].rsplit(':', 1)[-1], scope=parsed.alias)}",
            ) from e

        body = cgraph.render_callgraph(
            tree,
            alias=parsed.alias,
            entry=resolved_entry,
            max_depth=depth,
            cross_repo=cross_repo,
            idx=idx,
        )
        return Response(body=body)

    def _render_runtrace(
        self,
        *,
        parsed: _ParsedId,
        idx: RepoIndex,
        root: Path,
        entry: str | None,
        argv: list[str] | None,
        env: dict[str, str] | None,
        timeout: int,
        cross_repo: bool,
        max_events: int,
        expand_stdlib: bool,
    ) -> Response:
        """Spawn a subprocess that runs `entry` under `sys.setprofile`,
        capture call events, and overlay them on the static call set.

        Gated by ``PRECIS_PYTHON_ALLOW_EXEC=1`` because it executes
        user code. Off by default. The error message points at the
        env var so the agent's recovery path is unambiguous.

        By default, stdlib subtrees (argparse, re, gettext, builtins,
        …) are folded for legibility. Pass ``expand_stdlib=True`` via
        ``args=`` to keep the full tree.
        """
        import os

        # ── address validation ─────────────────────────────────────
        if (
            parsed.file is not None
            or parsed.qualname is not None
            or parsed.start_line is not None
            or parsed.block_selector is not None
        ):
            raise BadInput(
                "view='runtrace' takes a bare alias id",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='runtrace', entry='pkg.mod:func')}",
            )
        if entry is None or not entry.strip():
            raise BadInput(
                "view='runtrace' requires entry=",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='runtrace', entry='pkg.mod:func', argv=['--help'])}",
            )
        if not isinstance(timeout, int) or timeout < 1 or timeout > 60:
            raise BadInput(
                f"timeout must be an int in [1, 60]; got {timeout!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='runtrace', entry=entry, timeout=10)}",
            )
        if not isinstance(max_events, int) or max_events < 1 or max_events > 1_000_000:
            raise BadInput(
                f"max_events must be an int in [1, 1_000_000]; got {max_events!r}",
                next=f"{render_verb('get', 'python', id=parsed.alias, view='runtrace', entry=entry, max_events=2000)}",
            )

        # ── dark switch ────────────────────────────────────────────
        if os.environ.get(_RUNTRACE_GATE_ENV) != "1":
            raise BadInput(
                f"runtrace is gated by {_RUNTRACE_GATE_ENV}=1 because it "
                "executes user code in a subprocess",
                next=(
                    f"export {_RUNTRACE_GATE_ENV}=1 to enable, or use "
                    f"view='callgraph' for static analysis "
                    f'("entry": {json.dumps(entry, ensure_ascii=False, default=str)})'
                ),
            )

        # ── run trace ──────────────────────────────────────────────
        # Make the configured root importable from the subprocess.
        # When cross_repo=True, also expose every other configured root.
        syspath_entries: list[Path] = [root, root.parent]
        if cross_repo:
            for alias, other in self.roots.items():
                if alias == parsed.alias:
                    continue
                self._index(alias, other)
                syspath_entries.append(other)
                syspath_entries.append(other.parent)

        result = rtrace.run_trace(
            entry=entry,
            argv=list(argv or []),
            cwd=root,
            timeout=timeout,
            env=env,
            syspath=syspath_entries,
            max_events=max_events,
        )

        # ── build tree + static-only diff ──────────────────────────
        tree = rtrace.build_tree(result.events)
        # Capture qualnames *before* the stdlib collapse so the diff
        # reflects what actually ran, not what the agent sees.
        runtime_qualnames = rtrace.collect_runtime_qualnames(tree)

        collapsed = False
        if not expand_stdlib:
            tree = rtrace.collapse_stdlib(tree)
            collapsed = True

        # The static-only diff only makes sense when entry resolves to
        # a known qualname in the indexed repo. If it doesn't (e.g.
        # the user pointed at an installed-but-not-indexed package),
        # skip the diff.
        entry_qn = entry.replace(":", ".")
        static_only: list[str] | None = None
        if idx.symbol(entry_qn) is not None:
            static_only = rtrace.static_only_qualnames(
                idx=idx,
                entry_qualname=entry_qn,
                runtime_qualnames=runtime_qualnames,
            )

        body = rtrace.render_runtrace(
            alias=parsed.alias,
            entry=entry,
            argv=list(argv or []),
            result=result,
            tree=tree,
            static_only=static_only,
            collapsed=collapsed,
        )
        return Response(body=body)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: Needle shape safe for the mode='literal' source prefilter: no
#: whitespace, quote or backslash, so the constant's VALUE must appear
#: verbatim in the source text. Anything else re-parses every scoped
#: module (still correct, just slower) — the decoded value of
#: ``'it\'s'`` or ``"a\nb"`` doesn't occur in the source as written.
_LITERAL_PREFILTER_SAFE = re.compile(r"^[^\s'\"\\]+$")


def _strip_literal_quotes(q: str) -> str:
    """Drop one layer of matching outer quotes from a literal needle.

    ``q='"keepout"'`` and ``q='keepout'`` name the same constant value —
    callers arrive from grep habits where the quotes are part of the
    pattern (gr520148). Only an exactly-matching pair at both ends is
    stripped; ``"don't"`` keeps its apostrophe.
    """
    if len(q) >= 2 and q[0] == q[-1] and q[0] in ("'", '"'):
        return q[1:-1]
    return q


def _enclosing_symbol(mod: ModuleIndex, lineno: int) -> Symbol:
    """Innermost indexed symbol whose range covers ``lineno``.

    Module-scope constants (top-level dicts, assignments between defs)
    land on the module symbol, which always spans the whole file; a
    class attribute lands on the class, a body constant on its function.
    """
    best = mod.module_symbol
    best_span = best.line_count
    for s in mod.symbols[1:]:
        if s.start_line <= lineno <= s.end_line:
            span = s.line_count
            if span < best_span:
                best, best_span = s, span
    return best


def _split_scope(scope: str | None) -> tuple[str | None, str | None]:
    """Decompose a search scope into `(qualname_prefix, file)`.

    Returns (None, None) for None or repo-only scopes; (qn, None) for
    `<alias>::<qn>`; (None, file) for `<alias>/<file>`.
    """
    if scope is None:
        return None, None
    if "::" in scope:
        return scope.split("::", 1)[1], None
    if "/" in scope:
        return None, scope.split("/", 1)[1]
    return None, None


# Canonical implementation lives in `_python_tests` (the ``tests`` view);
# the name stays importable here for the search demotion path and tests.
_is_test_path = ptests.is_test_path


#: Score multiplier per demotion reason (tests, nested defs); they stack.
_DEMOTE = 0.5


def _wants_tests(q: str, scope_file: str | None, scope_qn_prefix: str | None) -> bool:
    """True when the query or scope is about tests (no demotion then)."""
    if "test" in q.lower():
        return True
    if scope_file and _is_test_path(scope_file):
        return True
    return bool(scope_qn_prefix) and any(
        seg.startswith("test") for seg in (scope_qn_prefix or "").split(".")
    )


def _demotion(sym: Symbol, module_qualname: str) -> float:
    """Search-score factor: tests and nested defs rank below prod symbols.

    A nested def is a ``function`` whose parent is not its module (methods
    have kind ``method``; top-level functions have the module as parent).
    """
    f = 1.0
    if _is_test_path(sym.file):
        f *= _DEMOTE
    if sym.kind == "function" and sym.parent not in (None, module_qualname):
        f *= _DEMOTE
    return f


_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "that", "this", "from", "are", "was", "how", "where"}
)
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SUFFIXES = ("ations", "ation", "ings", "ing", "ies", "ed", "es", "s")


def _stem(word: str) -> str:
    """Light suffix-stripping stem (pinning/pinned -> pinn, redirects -> redirect)."""
    for suf in _SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            return word[: -len(suf)]
    return word


def _query_terms(q: str) -> list[str]:
    """Split a free-text query into distinct lowercase stems.

    Splits on non-alphanumerics (so snake_case and dotted names break up)
    and on CamelCase boundaries; drops one/two-letter words and stopwords.
    Only used when the query yields more than one term or when the plain
    substring match misses.
    """
    out: list[str] = []
    for raw in re.split(r"[^0-9A-Za-z]+", _CAMEL_RE.sub(" ", q)):
        w = raw.lower()
        if len(w) < 3 or w in _STOPWORDS:
            continue
        st = _stem(w)
        if st not in out:
            out.append(st)
    return out


def _matches_all_terms(sym: Symbol, terms: list[str]) -> bool:
    """True when every term appears in the symbol's name/qualname/sig/doc."""
    hay = " ".join((sym.qualname, sym.signature or "", sym.docstring or "")).lower()
    return all(t in hay for t in terms)


def _score_terms(sym: Symbol, terms: list[str]) -> float:
    """Per-term any-match score: more distinct terms matched = higher."""
    qn = sym.qualname.lower()
    name = sym.name.lower()
    sig = (sym.signature or "").lower()
    doc = (sym.docstring or "").lower()
    total = 0.0
    matched = 0
    for t in terms:
        w = 0.0
        if t in name:
            w = 3.0
        elif t in qn:
            w = 2.0
        if t in sig:
            w = max(w, 1.0) + 0.5
        if t in doc:
            w = max(w, 1.0) + 0.5
        if w:
            matched += 1
            total += w
    if not matched:
        return 0.0
    # Coverage is squared: a symbol matching every term must outrank one that
    # matches a single term heavily (e.g. ``follow_redirects`` in a signature).
    return total * (matched / len(terms)) ** 2


def _score_symbol(sym: Symbol, needle: str, terms: list[str] | None = None) -> float:
    """Lexical match score for a symbol against a lowercased query.

    Higher is better. Zero means no hit. Heuristic but stable:
    - exact qualname match           -> 10
    - qualname contains needle       -> 5  (+ short-name bonus)
    - signature contains needle      -> 2
    - docstring contains needle      -> 1
    - per-term (multi-word / stemmed) fallback adds a coverage-weighted
      score, so ``'SSRF redirect pinning'`` is any-term, not all-words
    Test/nested demotion is applied by the caller (``_demotion``).
    """
    score = 0.0
    qn = sym.qualname.lower()
    if qn == needle:
        score += 10
    elif needle in qn:
        # Bonus when the match is on the short name (more specific).
        score += 5
        if needle in sym.name.lower():
            score += 2
    if sym.signature and needle in sym.signature.lower():
        score += 2
    if sym.docstring and needle in sym.docstring.lower():
        score += 1
    if terms and (len(terms) > 1 or score == 0):
        score += _score_terms(sym, terms)
    return score


def _score_pattern(
    sym: Symbol, preds: list[tuple[str, re.Pattern[str] | None]]
) -> float:
    """Rank a `mode='pattern'` hit: 0 = no match.

    Text predicates score name match 3 > qualname 2 > signature 1.5 >
    docstring 1 (docstring only ranks, it never admits a hit); the hit
    scores the mean over its text predicates.
    """
    if not reverse.matches_pattern(sym, preds):
        return 0.0
    vals: list[float] = []
    for kind, rx in preds:
        if kind != "text" or rx is None:
            continue
        if rx.search(sym.name):
            vals.append(3.0)
        elif rx.search(sym.qualname):
            vals.append(2.0)
        elif sym.signature and rx.search(sym.signature):
            vals.append(1.5)
        elif sym.docstring and rx.search(sym.docstring):
            vals.append(1.0)
        else:
            vals.append(1.0)
    return sum(vals) / len(vals) if vals else 1.0


#: A pattern-mode retry pass over a prose query tries its
#: identifier-like tokens at most this many times (gr525768).
_PATTERN_NARROW_MAX_RETRIES = 3


def _identifier_terms(q: str) -> list[str]:
    """Identifier-shaped tokens of `q`, symbol-shaped words before plain
    lowercase prose, then longest first, deduped (gr525768).

    Used by the pattern-mode narrowing retry and the still-empty
    bare-symbol hint. Stopwords and non-identifier shapes (``a.b``,
    ``@deco``, ``foo-bar``) are dropped: retrying them as a pattern
    regex can only echo the query's own prose back.
    """
    seen = {t for t in q.split() if t.isidentifier() and t.lower() not in _STOPWORDS}
    return sorted(
        seen,
        key=lambda t: (not any(c.isupper() for c in t) and "_" not in t, -len(t), t),
    )


def _narrowed_pattern_hits(
    q: str,
    scoped: list[tuple[str, Symbol]],
    demote: dict[int, float],
) -> tuple[list[tuple[float, str, Symbol]], str | None, list[str]]:
    """Rescan `scoped` with each identifier-like token as a one-term
    pattern; first non-empty result wins, with all attempted tokens
    returned for the still-empty recovery note (gr525768).
    """
    attempted = _identifier_terms(q)[:_PATTERN_NARROW_MAX_RETRIES]
    for token in attempted:
        preds = reverse.compile_pattern(token)
        retry = [
            (sc * demote.get(id(sym), 1.0), alias, sym)
            for alias, sym in scoped
            if (sc := _score_pattern(sym, preds)) > 0
        ]
        if retry:
            retry.sort(key=lambda h: (-h[0], h[1], h[2].file, h[2].start_line))
            return retry, token, attempted
    return [], None, attempted


def _enclosing_note(alias: str, mod: ModuleIndex, start: int, end: int) -> str:
    """Trailer naming the innermost symbol(s) around a Track-A line read.

    One entry for the start line and, when different, one for the end
    line; module-level lines fall back to the module symbol only when no
    def/class encloses them. Includes a Next hint to open the symbol.
    """
    found: list[Symbol] = []
    for line in (start, end):
        best: Symbol | None = None
        for sym in mod.symbols:
            if sym.kind == "module" or not (sym.start_line <= line <= sym.end_line):
                continue
            if best is None or (sym.end_line - sym.start_line) < (
                best.end_line - best.start_line
            ):
                best = sym
        if best is not None and best not in found:
            found.append(best)
    if not found:
        return ""
    out = "\nEnclosing symbol" + ("s" if len(found) > 1 else "") + ":\n"
    for sym in found:
        out += (
            f"  {sym.name} (lines {sym.start_line}-{sym.end_line})  "
            f"{reference(alias, sym, mod)}\n"
        )
    first = found[0]
    out += render_next_section(
        [
            (
                f"{render_verb('get', 'python', id=qualname_id(alias, first.qualname))}",
                f"open {first.name}",
            )
        ]
    )
    return out + "\n"


def _resolve_block_selector(mod: ModuleIndex, selector: str) -> Symbol | None:
    """Look up a Track B selector against a module's symbol table.

    Accepts `Symbol`, `Class.method`, `Outer.Inner.method`, etc. The
    selector is suffix-matched against each symbol's qualname (so the
    user doesn't have to spell out the module prefix).
    """
    suffix = "." + selector
    for sym in mod.symbols:
        if sym.qualname == selector or sym.qualname.endswith(suffix):
            return sym
        # Also match the bare `name` for top-level functions/classes.
        if sym.name == selector and sym.kind != "module":
            return sym
    return None


# ---------------------------------------------------------------------------
# Write helpers
# ---------------------------------------------------------------------------


def _ensure_trailing_newline(text: str) -> str:
    """Files conventionally end with `\\n`. Idempotent."""
    if text and not text.endswith("\n"):
        return text + "\n"
    return text


def _reject_doubled_root_prefix(parsed: _ParsedId, root: Path) -> None:
    """Refuse ids whose relative path re-enters the root's tail segments.

    Real-world trip-wire: precis itself is deployed with
    ``PRECIS_PYTHON_ROOTS=precis=<pkg>/src/precis`` — i.e. the alias
    already points *inside* the package. Agents copy-pasting paths
    from the repo root write ``id='precis/src/precis/foo.py'``; the
    handler would then happily create a phantom
    ``<pkg>/src/precis/src/precis/foo.py`` directory tree (which
    also confuses the indexer into short qualnames).

    Rule: if the caller's relative path begins with segments that
    equal the last N segments of ``root``, reject with a hint that
    strips the redundant prefix. Single-segment overlap is enough —
    the root's leaf is the package name, and having a sibling
    directory of that name inside the package is almost never what
    the agent meant.
    """
    if parsed.file is None:
        return
    file_parts = tuple(p for p in parsed.file.split("/") if p)
    if not file_parts:
        return
    root_parts = root.parts
    # Find the longest prefix of ``file_parts`` that matches a suffix
    # of ``root.parts``.
    max_overlap = min(len(file_parts), len(root_parts))
    for overlap in range(max_overlap, 0, -1):
        if root_parts[-overlap:] == file_parts[:overlap]:
            redundant = "/".join(file_parts[:overlap])
            stripped = "/".join(file_parts[overlap:])
            raise BadInput(
                f"path {parsed.file!r} repeats the root's path "
                f"components ({redundant!r}); addresses are relative "
                f"to the repo root",
                next=(
                    f"{render_verb('put', 'python', id=f'{parsed.alias}/{stripped}')}"
                    if stripped
                    else f"{render_verb('put', 'python', id=parsed.alias)}"
                ),
            )


def _module_qualname_for(path: Path, *, repo_root: Path) -> str:
    """Compute the dotted import qualname a `.py` file *would* have if
    indexed under `repo_root`.

    Delegates to the indexer's authoritative helper so the handler's
    gate 2 (qualname-drop) sees the same qualname shape as
    ``RepoIndex.symbol`` does for the same file. An earlier in-file
    reimplementation stopped walking at ``repo_root``, which produced
    qualnames shorter than the indexer's whenever the repo root was
    itself a package (``__init__.py`` at root) — firing a phantom
    'would disappear' drop on otherwise no-op replaces.

    ``repo_root`` is retained only to keep call-site compatibility;
    the indexer helper uses the file's parent chain directly.
    """
    del repo_root  # kept for signature compatibility
    return _qualname_for_file(path)


def _replace_summary(parsed: _ParsedId, region: tuple[int, int] | None) -> str:
    """One-line description of what was replaced. Used in put responses."""
    target = (
        qualname_id(parsed.alias, parsed.qualname)
        if parsed.qualname is not None
        else f"{parsed.alias}/{parsed.file}"
    )
    if region is None:
        return f"Replaced whole file {target}"
    start, end = region
    span = end - start + 1
    return f"Replaced {span} line{'s' if span != 1 else ''} ({start}-{end}) in {target}"


def _render_put_response(
    parsed: _ParsedId,
    ast_gate,
    qn_gate,
    ruff_changes,
    change_summary: str,
    *,
    target: str | None = None,
) -> str:
    """Render the post-write response shape per spec § Response shape.

    Reports each gate's result on its own line, then the change summary,
    then a Next: hint pointing back at the affected address. Ruff's
    line distinguishes 'no changes', 'fix' edits, 'format' edits, or
    both — matches what an interactive `ruff check --fix && ruff format`
    run would produce.
    """
    target = target or (
        qualname_id(parsed.alias, parsed.qualname)
        if parsed.qualname is not None
        else f"{parsed.alias}/{parsed.file or ''}"
    )

    lines = [f"# {target}\n"]
    lines.append(f"  ast.parse:           {'ok' if ast_gate.ok else 'FAIL'}")
    lines.append(
        f"  qualname preserved:  "
        f"{'ok' if qn_gate.ok else 'FAIL'}"
        + (f"  ({qn_gate.detail})" if qn_gate.detail and qn_gate.ok else "")
    )

    if not ruff_changes.ok:
        lines.append(f"  ruff:                skipped - {ruff_changes.error}")
    elif not ruff_changes.changed:
        lines.append("  ruff:                no changes")
    else:
        kinds: list[str] = []
        if ruff_changes.fix_changed:
            kinds.append("fix")
        if ruff_changes.format_changed:
            kinds.append("format")
        lines.append(f"  ruff:                {' + '.join(kinds)}")
    if ruff_changes.unfixable_findings:
        for f in ruff_changes.unfixable_findings:
            lines.append(f"    note: {f}")

    lines.append("")
    lines.append(change_summary)

    nav: list[tuple[str, str]] = []
    if parsed.qualname is not None:
        nav.append(
            (
                f"{render_verb('get', 'python', id=target)}",
                "re-fetch the edited symbol",
            )
        )
    elif parsed.file is not None:
        nav.append(
            (
                f"{render_verb('get', 'python', id=f'{parsed.alias}/{parsed.file}')}",
                "re-fetch the edited file",
            )
        )

    body = "\n".join(lines)
    body += render_next_section(nav)
    return body
