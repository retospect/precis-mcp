"""MdHandler — slug-addressed navigator for the DB-free ``md`` kind.

Read-only mirror of :mod:`precis.handlers.python`'s pattern applied to
prose instead of code: an in-memory, mtime-gated index
(:class:`precis.md_index.MdRepoCache`) over one or more roots
registered via ``PRECIS_MD_ROOTS``. When both ``PRECIS_MD_ROOTS`` and
``PRECIS_ROOT`` are unset, boot uses the registered ``python`` kind's
checkout paths and aliases. See :mod:`precis.md_index` for the DB-free design.

Address grammar accepted by ``get``:

    None                            -> list registered roots
    '/'                             -> list registered roots
    <alias>                         -> root overview (file/block counts,
                                        top-level dirs)
    <alias>/<rel/path/to/file.md>   -> file outline (heading tree with
                                        block anchors); ``view='source'``
                                        for the full file text
    <alias>/<file>~<slug-or-title>  -> one heading's block(s) (the
                                        heading plus everything nested
                                        under it, up to the next
                                        heading of equal or higher rank);
                                        the selector resolves an exact
                                        slug, a title (case-insensitive)
                                        or a unique title prefix
    [<address>, ...]                -> batch form: the same read mapped
                                        over every element (gr573040)

An absolute path under a registered root — or under a discovered
worktree, host-side spellings included — resolves to its
``<alias>/<rel>`` form and the reply announces the reading (gr572707).

``search`` is hybrid: a lexical leg (:func:`precis.md_index.search_blocks`)
always runs; a semantic leg (:func:`precis.md_index.cosine_search`) runs
only over blocks that already have a vector in the handler's
:class:`precis.md_index.MdVectorCache` — the cache is populated by a
background warm pass (later round), not by ``search`` itself, so a
cold or warming cache degrades to lexical-only rather than blocking
or erroring. The two legs are combined with
:func:`precis.md_index.fuse_blocks` (reciprocal rank fusion).

``put`` / ``edit`` / ``delete`` / ``tag`` / ``link`` are intentionally
not overridden: :class:`precis.protocol.Handler`'s defaults raise
``Unsupported`` for any verb a ``KindSpec`` doesn't declare, and this
kind's ``KindSpec`` declares only ``get``/``search`` — repo docs are
edited as files, not through this read-only index.

Worktree roots: when the server wires a
:class:`precis.handlers._python_worktrees.WorktreeRegistry` (the
``PRECIS_PYTHON_WORKTREES`` spec is shared with the ``python`` kind),
every git-registered worktree of the main checkout resolves as a
``wt-<tree>`` alias — discovered live, indexed lazily, never part of
the default search fan-out (name one via ``scope=``), and read-only
like the rest of the kind.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from precis._result_budget import size_cell
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.format import render_agent_table
from precis.handlers._interpret import interpreted
from precis.handlers._python_worktrees import WorktreeRegistry
from precis.handlers._roots import parse_alias_roots
from precis.mcpd.verbcall import render_verb
from precis.md_index import (
    MdBlockEntry,
    MdFileEntry,
    MdRepoCache,
    MdRepoIndex,
    MdVectorCache,
    cosine_search,
    fuse_blocks,
    search_blocks,
)
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.utils.embed_query import embed_query
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.search_header import format_search_headline

#: Pause before re-probing an embedder that was unreachable when the vector
#: cache was first needed (gr460206).
_VECTOR_CACHE_PROBE_RETRY_S = 60.0

log = logging.getLogger(__name__)

_SUPPORTED_VIEWS = ("outline", "source")


# ---------------------------------------------------------------------------
# Env var parsing
# ---------------------------------------------------------------------------


def parse_md_roots(raw: str | None) -> dict[str, Path]:
    """Parse a ``PRECIS_MD_ROOTS`` value into ``{alias: abs_path}``.

    Same format and semantics as ``PRECIS_PYTHON_ROOTS`` — see
    :func:`precis.handlers._roots.parse_alias_roots`, which this
    delegates to.
    """
    return parse_alias_roots(raw, env_var="PRECIS_MD_ROOTS")


# ---------------------------------------------------------------------------
# Address parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ParsedMdId:
    """Components of an address string accepted by ``get``.

    ``selector``, when set, addresses one heading's block(s) within
    ``file`` (see module docstring). Deliberately simpler than
    python's ``_ParsedId``: no qualname track, no line-range track —
    prose has no symbol table.
    """

    alias: str
    file: str | None = None
    selector: str | None = None


def _parse_id(raw: str) -> _ParsedMdId:
    """Parse an address string. Raises ``BadInput`` on syntactic problems."""
    if not raw:
        raise BadInput("empty id", next='get {"path": "md/get"}')

    base, sep, raw_selector = raw.partition("~")
    selector: str | None = raw_selector if sep else None

    if "/" in base:
        alias, file = base.split("/", 1)
        if not alias:
            raise BadInput(
                f"malformed id {raw!r}: missing alias before '/'",
                next='get {"path": "md/get"} to list known aliases',
            )
        file_opt: str | None = file or None
    else:
        alias, file_opt = base, None

    if selector is not None:
        if not selector:
            raise BadInput(
                f"malformed id {raw!r}: empty selector after '~'",
                next=f"{render_verb('get', 'md', id=f'{alias}/path.md~Heading')}",
            )
        if file_opt is None:
            raise BadInput(
                f"selector ~{selector!r} requires a file id",
                next=f"{render_verb('get', 'md', id=f'{alias}/path.md~{selector}')}",
            )

    return _ParsedMdId(alias=alias, file=file_opt, selector=selector)


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


class MdHandler(Handler):
    """Read-only navigator + hybrid search over one or more md roots.

    Constructed with a dict of ``alias -> absolute root path``
    from explicit Markdown configuration or the Python checkout fallback.
    ``cache`` / ``vector_cache`` are optional injection seams for
    tests; production code lets the handler own fresh instances.
    """

    spec: ClassVar[KindSpec] = KindSpec(
        kind="md",
        title="Markdown workspace index (DB-free)",
        description=(
            "Browse and hybrid-search workspace markdown (docs, backlog, "
            "skills prose) via an in-memory, mtime-gated index. Read-only "
            "— edit files directly on disk."
        ),
        supports_get=True,
        supports_search=True,
        is_numeric=False,
        id_required=False,
        views=_SUPPORTED_VIEWS,
    )

    def __init__(
        self,
        *,
        hub: Hub,
        roots: dict[str, Path],
        cache: MdRepoCache | None = None,
        vector_cache: MdVectorCache | None = None,
        worktrees: WorktreeRegistry | None = None,
    ) -> None:
        if not isinstance(roots, dict):
            raise TypeError("roots must be a dict[str, Path]")
        resolved: dict[str, Path] = {}
        for alias, path in roots.items():
            if not alias or "/" in alias or "::" in alias or "~" in alias:
                raise ValueError(
                    f"invalid md root alias {alias!r}: "
                    f"must be non-empty and must not contain '/', '::', or '~'"
                )
            p = Path(path).resolve()
            if not p.is_dir():
                raise ValueError(f"md root {alias!r} is not a directory: {p}")
            resolved[alias] = p
        self.roots = resolved
        self.cache = cache or MdRepoCache()
        self.worktrees = worktrees

        # Installed by ``server._warm_md_index_background`` when it owns
        # this handler's warm pass; stays ``None`` under the CLI and in
        # tests that never boot a server. ``search`` calls it when the
        # vector cache is incomplete, which is the only place that both
        # knows the cache is cold and has a user waiting on the
        # consequence (gr457326 Do-next 2b). The server side holds the
        # non-blocking guard and the cooldown — this is just the trigger.
        self.rearm_warmup: Callable[[], bool] | None = None

        # ``hub`` may be a store-less/stub hub (this kind opens zero DB
        # connections); only its ``embedder`` attribute is read, matching
        # how the DB-backed file handlers (plaintext/markdown) take
        # ``self.embedder = hub.embedder`` in __init__.
        self.embedder: Any = hub.embedder if hub is not None else None

        # The vector cache needs ``self.embedder.model``/``.dim`` — for a
        # *remote* embedder, reading ``.model`` is an HTTP call
        # (gr341576: a bounced embedder service used to kill MdHandler
        # construction, and with it the whole MCP server, at boot).
        # Never probe here; ``vector_cache`` below resolves lazily on
        # first real access, so a dead embedder only degrades search to
        # lexical-only on first use, not at startup.
        self._vector_cache: MdVectorCache | None
        self._vector_cache_resolved: bool
        self._vector_cache_retry_at = 0.0
        if vector_cache is not None:
            self._vector_cache = vector_cache
            self._vector_cache_resolved = True
        elif self.embedder is None:
            self._vector_cache = None
            self._vector_cache_resolved = True
        else:
            self._vector_cache = None
            self._vector_cache_resolved = False

    @property
    def vector_cache(self) -> MdVectorCache | None:
        """Block-vector cache, built lazily on first access.

        Resolving ``self.embedder.model``/``.dim`` may touch the network
        (a remote embedder's ``.model`` is an HTTP call); deferring that
        out of ``__init__`` to here means construction never blocks or
        fails on a dead embedder. Success is cached in
        ``_vector_cache_resolved``; a failure is retried at most once per
        :data:`_VECTOR_CACHE_PROBE_RETRY_S`, so a down embedder neither
        costs a network call on every ``search()`` nor leaves md search
        lexical-only after it comes back.
        """
        if not self._vector_cache_resolved:
            if time.monotonic() < self._vector_cache_retry_at:
                return None
            from precis.embedder import EmbedderUnavailable

            try:
                model = self.embedder.model
                dim = self.embedder.dim
            except (OSError, EmbedderUnavailable) as exc:
                # A bounced or busy remote embedder (URLError, or the
                # remote embedder's own EmbedderUnavailable — gr460206,
                # which crash-looped the shared server at boot) degrades
                # to lexical-only and is probed again after a pause,
                # rather than raising out of boot or a search, or
                # staying lexical for the life of the process.
                self._vector_cache_retry_at = (
                    time.monotonic() + _VECTOR_CACHE_PROBE_RETRY_S
                )
                log.warning(
                    "md vector cache probe failed, degrading to lexical-only "
                    "search for %.0fs: %s",
                    _VECTOR_CACHE_PROBE_RETRY_S,
                    exc,
                )
                return None
            self._vector_cache = MdVectorCache(model=model, dim=dim)
            self._vector_cache_resolved = True
        return self._vector_cache

    #: ``get(id='<alias>/<file>.md', q='…')`` is find-in-ref (gr486840):
    #: passage line numbers are real file lines and each passage header
    #: carries the ``~<block-slug>`` selector ``get`` resolves.
    supports_find_in_ref = True

    # ── get ────────────────────────────────────────────────────────

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(id='<alias>/<file>.md', q='…')`` — passages inside one file.

        A ``~selector`` narrows the scan to that section (heading +
        nested blocks), the same grammar the plain get uses. ``id=[...]``
        is the batch find — the dispatcher routes ``q`` here ahead of
        ``get``'s own list door.
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        # The dispatcher routes ``get``+``q`` here before ``get``'s
        # ``id=[...]`` door, so a batch find arrives as a list in this
        # shape — the same per-id fan-out ``_get_batch`` gives a view
        # (td627804: a list used to die in find_preflight's
        # one-ref-at-a-time refusal).
        if isinstance(id, (list, tuple)):
            return self._get_batch(list(id), view=view, q=q)

        readings: list[str] = []
        mapped = self._abs_path_id(id) if isinstance(id, str) else None
        if mapped is not None:
            id, mapped_note = mapped
            readings.append(mapped_note)
        find_preflight(kind="md", id=id, view=view, q=q)
        parsed = _parse_id(str(id))
        root = self._resolve_alias(parsed.alias)
        idx = self._index(parsed.alias, root)
        if parsed.file is None:
            raise BadInput(
                "q= (find-in-ref) needs a file, not a whole md root",
                next=(
                    f"{render_verb('get', 'md', id=f'{parsed.alias}/<file>.md', q=str(q).strip())}"
                    f' — or search {{"t": "md", "q": "<q>"}} '
                    "to rank blocks across the root"
                ),
            )
        file_entry = idx.file(parsed.file)
        if file_entry is None:
            raise self._file_not_found(parsed)
        display = f"{parsed.alias}/{parsed.file}"
        blocks: list[MdBlockEntry] = list(file_entry.blocks)
        if parsed.selector is not None:
            block, note = _resolve_selector(
                file_entry,
                parsed.selector,
                next=f"{render_verb('get', 'md', id=str(display))}",
            )
            if note is not None:
                readings.append(note)
            blocks = _section_blocks(file_entry, block)
            display = f"{display}~{block.slug}"
        return interpreted(
            find_response(
                kind="md",
                display=display,
                chunks=blocks,
                q=str(q).strip(),
                context=context,
                chunk_label=lambda b: f"{parsed.alias}/{parsed.file}~{b.slug}",
            ),
            readings,
        )

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        # ``args={'max_bytes': N}`` — the caller's stated read bound on a
        # batch of ids (gr676312); pages the per-id blocks in ``_get_batch``
        # at the stated size and rides the ``next:`` continuation.
        # Declared (not swallowed by ``**_kw``) so the args= extras gate
        # passes it.
        max_bytes: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        # ``id=[...]`` is the batch form (gr573040 — before this door a
        # list fell into ``str(id)`` and its ``'['`` head parsed as a
        # root alias, so the refusal never named the real problem).
        if isinstance(id, (list, tuple)):
            return self._get_batch(list(id), view=view, q=q, max_bytes=max_bytes)
        # find-in-ref (gr486840): ``q`` on a concrete get is the shared
        # find, never silently dropped.
        if q is not None:
            return self.find_in_ref(id=id, view=view, q=q)
        if id is None or id == "/" or id == "":
            return Response(body=_render_index(self.roots))

        readings: list[str] = []
        raw_id = str(id)
        mapped = self._abs_path_id(raw_id)
        if mapped is not None:
            raw_id, mapped_note = mapped
            readings.append(mapped_note)
        parsed = _parse_id(raw_id)
        root = self._resolve_alias(parsed.alias)
        idx = self._index(parsed.alias, root)

        if view is not None and view not in _SUPPORTED_VIEWS:
            raise Unsupported(
                f"unknown md view {view!r}",
                options=list(_SUPPORTED_VIEWS),
                next=f"{render_verb('get', 'md', id=raw_id, view='outline')}",
            )

        if parsed.file is None:
            if view == "source":
                raise BadInput(
                    "view='source' requires a file id",
                    next=f"{render_verb('get', 'md', id=parsed.alias)}",
                )
            return interpreted(
                Response(body=_render_overview(parsed.alias, idx)), readings
            )

        file_entry = idx.file(parsed.file)
        if file_entry is None:
            raise self._file_not_found(parsed)

        if parsed.selector is not None:
            block, note = _resolve_selector(
                file_entry,
                parsed.selector,
                next=f"{render_verb('get', 'md', id=f'{parsed.alias}/{parsed.file}')}",
            )
            if note is not None:
                readings.append(note)
            return interpreted(
                Response(body=_render_section(parsed.alias, file_entry, block)),
                readings,
            )

        if view == "source":
            return interpreted(
                Response(body=_render_source(parsed.alias, file_entry, root)),
                readings,
            )
        return interpreted(
            Response(body=_render_file_outline(parsed.alias, file_entry)), readings
        )

    def _get_batch(
        self,
        ids: list[Any],
        *,
        view: str | None,
        q: str | None,
        max_bytes: int | str | None = None,
    ) -> Response:
        """``get(id=[...])``: the single-id read mapped over every id, in
        the order given (gr573040).

        The shared batch path (``_numeric_ref._get_batch``) covers the
        integer-id ref kinds; an md address is a string, not a ``refs``
        row, so the batch lives here — the same shape ``part`` uses.
        Each element takes the same spellings the singleton form does
        (``<alias>[/<file>.md][~slug-or-title]``, an absolute path under
        a root); a miss is a one-line ``not found`` block, never a
        dropped id or an error for the whole call. ``q=`` carries
        through to each element's find-in-ref. Whole blocks page under
        :func:`batch_view_page_cap` (the explicit-read cap, or the
        caller's stated ``max_bytes`` — gr676312), same as the numeric
        batch's view form — the unread tail is named as the ``next:``
        call's id list.
        """
        # Lazy import: the DB-free handler keeps ``_numeric_ref`` (and its
        # psycopg/store chain) out of its module imports — paper.py's
        # convention for the same helpers.
        from precis._result_budget import body_bytes, coerce_stated_cap
        from precis.handlers._numeric_ref import (
            BATCH_ID_CAP,
            _id_batch_next,
            batch_view_page_cap,
        )

        if not ids:
            raise BadInput(
                "id=[] is empty",
                next='get {"path": "md/get", "id": ["<alias>/<file>.md"]}',
            )
        # The split hints re-issue the call verbatim — ``view=`` and
        # ``q=`` ride along, same order the batch header prints them.
        extra = (f", view={view!r}" if view is not None else "") + (
            f", q={str(q).strip()!r}" if q is not None else ""
        )
        if max_bytes is not None:
            # The cursor must keep the acknowledgement or the next page
            # would cut back to the frame cap.
            extra += f', "max_bytes": {json.dumps(max_bytes, ensure_ascii=False, default=str)}'
        if len(ids) > BATCH_ID_CAP:
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("get", "md", ids, extra=extra),
            )
        addr: list[str] = []
        for pos, raw in enumerate(ids):
            if isinstance(raw, bool) or not isinstance(raw, (str, int)):
                raise BadInput(
                    f"id[{pos}] must be an md address string, got {type(raw).__name__}",
                    next='get {"path": "md/get", "id": ["<alias>/<file>.md"]}',
                )
            a = str(raw)
            if a not in addr:
                addr.append(a)
        stated_cap = coerce_stated_cap(max_bytes) if max_bytes is not None else None
        page_cap = batch_view_page_cap(stated_cap)
        blocks: list[str] = []
        for a in addr:
            try:
                blocks.append(self.get(id=a, view=view, q=q).body)
            except NotFound:
                blocks.append(f"{a}  not found")
        shown: list[str] = []
        used = 0
        for block in blocks:
            if shown and used + body_bytes(block) > page_cap:
                break
            shown.append(block)
            used += body_bytes(block) + 2  # the "\n\n" join
        rest = addr[len(shown) :]
        body = f"# {len(addr)} md ids (batch"
        if view is not None:
            body += f", view={view!r}"
        if q is not None:
            body += f", q={str(q).strip()!r}"
        body += ")\n\n" + "\n\n".join(shown)
        if rest:
            body += f"\n\n{len(rest)} more — next: {render_verb('get', 'md', id=rest, view=view, q=str(q).strip() if q is not None else None, max_bytes=max_bytes)}"
        return Response(body=body, result_count=len(shown), stated_max_bytes=stated_cap)

    # ── search ─────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | None = None,
        page_size: int = 10,
        **_kw: Any,
    ) -> Response:
        """Hybrid lexical + semantic search over indexed md blocks.

        Lexical leg (:func:`precis.md_index.score_block`) always runs.
        Semantic leg (cosine similarity) runs only over blocks that
        already have a cached vector — a cold or still-warming vector
        cache degrades to lexical-only rather than failing. The two
        legs are RRF-fused per root, then merged by fused score across
        roots.

        ``scope=`` may be:
        - alias (``'docs'``) — restrict to one root
        - alias/path-prefix (``'docs/backlog'``) — restrict to a
          subtree or single file of one root
        """
        q = fold_match_all_q(q)
        if q is None or not q.strip():
            raise BadInput(
                "search requires q=",
                next='search {"t": "md", "q": "your query"}',
            )

        roots = self._roots_for_scope(scope)
        if not roots:
            raise NotFound(
                f"no md root matches scope={scope!r}",
                next='search {"t": "md", "q": "..."} to search all roots',
            )

        scope_prefix = _scope_path_prefix(scope)
        query_vec = embed_query(self.embedder, q) if self.embedder is not None else None

        # (score, alias, file, block)
        fused: list[tuple[float, str, str, MdBlockEntry]] = []
        total_blocks = 0
        indexed_blocks = 0

        for alias, root in roots.items():
            idx = self._index(alias, root)

            lex_hits = _filter_scope(search_blocks(idx, q), scope_prefix)
            sem_hits: list[tuple[float, str, MdBlockEntry]] = []
            if query_vec is not None and self.vector_cache is not None:
                sem_hits = _filter_scope(
                    cosine_search(idx, query_vec, self.vector_cache), scope_prefix
                )

            for score, f, b in fuse_blocks(lex_hits, sem_hits):
                fused.append((score, alias, f, b))

            blocks = _filter_scope_blocks(idx.all_blocks(), scope_prefix)
            total_blocks += len(blocks)
            if self.vector_cache is not None:
                indexed_blocks += sum(
                    1 for _, b in blocks if b.sha256 in self.vector_cache
                )

        if not fused:
            return Response(body=_render_no_hits(q, scope, roots))

        fused.sort(key=lambda h: (-h[0], h[1], h[2], h[3].pos))
        total = len(fused)
        hits = fused[:page_size]

        headline = format_search_headline(
            n_returned=len(hits), total=total, noun="md hit", query=q
        )
        headline += _coverage_suffix(
            embedder_wired=self.embedder is not None,
            total_blocks=total_blocks,
            indexed_blocks=indexed_blocks,
        )
        if indexed_blocks < total_blocks:
            self._rearm_warmup_if_cold()

        lines = [headline]
        for score, alias, f, b in hits:
            anchor = f"{alias}/{f}~{b.slug}"
            crumb = " > ".join(b.heading_path)
            sz = size_cell(len((b.text or "").encode("utf-8")))
            size_suffix = f" · {sz}" if sz else ""
            lines.append(
                f"\n## {anchor}  (score={score:.4f}, {f}:{b.line_start}){size_suffix}"
            )
            if crumb:
                lines.append(f"  {crumb}")
            lines.append(f"  {_oneline(b.text)}")
        return Response(body="\n".join(lines))

    # ── helpers ────────────────────────────────────────────────────

    def _abs_path_id(self, raw: str) -> tuple[str, str] | None:
        """Map an absolute path under a known root to its alias id.

        The agent passes the path it sees (gr572707): a path under a
        discovered worktree — host-side spellings are run through
        :meth:`WorktreeRegistry.translate_path` so the
        ``PRECIS_PYTHON_GITDIR_MAP`` mount translation applies — or a
        static root has exactly one reading, so the id is rewritten to
        ``<alias>/<rel>[~sel]`` and the caller announces it. Longest
        root prefix wins on nesting, static roots win ties (same
        precedence as :meth:`_resolve_alias`); ``None`` leaves the id
        for ``_parse_id`` to refuse as before.
        """
        base, sep, sel = raw.partition("~")
        if not base.startswith("/"):
            return None
        candidates = [Path(base)]
        if self.worktrees is not None:
            translated = self.worktrees.translate_path(base)
            if translated != candidates[0]:
                candidates.append(translated)
        roots = [*self.roots.items(), *self._worktree_listing().items()]
        best: tuple[Path, str, Path] | None = None
        for cand in candidates:
            try:
                cand = cand.resolve()
            except OSError:
                cand = Path(os.path.normpath(str(cand)))
            for alias, root in roots:
                if not cand.is_relative_to(root):
                    continue
                if best is None or len(root.parts) > len(best[0].parts):
                    best = (root, alias, cand)
        if best is None:
            return None
        root, alias, cand = best
        rel = cand.relative_to(root).as_posix()
        new_id = alias if rel == "." else f"{alias}/{rel}"
        if sep:
            new_id += f"~{sel}"
        return new_id, f"{raw!r} read as {new_id!r}"

    def _file_not_found(self, parsed: _ParsedMdId) -> NotFound:
        """The file miss — points at other roots holding the same path.

        A file absent from a lagging checkout often sits in a fresher
        worktree (gr572707): the refusal names each alias where the
        relative path exists on disk, else falls back to the root
        overview hint as before.
        """
        assert parsed.file is not None
        nexts: list[str] = []
        if ".." not in Path(parsed.file).parts:
            for alias, root in [
                *self.roots.items(),
                *self._worktree_listing().items(),
            ]:
                if alias != parsed.alias and (root / parsed.file).is_file():
                    nexts.append(
                        f"{render_verb('get', 'md', id=f'{alias}/{parsed.file}')}"
                    )
        nexts.append(f"{render_verb('get', 'md', id=parsed.alias)}")
        return NotFound(
            f"file {parsed.file!r} not found in md root {parsed.alias!r}",
            next=nexts,
        )

    def _worktree_listing(self) -> dict[str, Path]:
        if self.worktrees is None:
            return {}
        listing, gone = self.worktrees.listing()
        for path in gone:
            self.cache.drop(path)
        return {a: w.path for a, w in listing.items()}

    def _index(self, alias: str, root: Path) -> MdRepoIndex:
        try:
            idx = self.cache.get(root)
        except OSError as exc:
            raise NotFound(
                f"md root {alias!r} unavailable: {root}; index freshness "
                f"unknown ({type(exc).__name__})",
                next='get {"path": "md/get"} to inspect configured roots',
            ) from exc
        if self.worktrees is not None and alias not in self.roots:
            for gone in self.worktrees.touch(alias, root):
                self.cache.drop(gone)
        return idx

    def _resolve_alias(self, alias: str) -> Path:
        if alias in self.roots:
            return self.roots[alias]
        wts = self._worktree_listing()
        if alias in wts:
            return wts[alias]
        if self.worktrees is not None and self.worktrees.owns(alias):
            raise NotFound(
                f"worktree {alias!r} not configured: its directory does not "
                f"exist (or is not a registered git worktree under the "
                f"mapped prefix)",
                options=[*self.roots, *wts],
                next='Read/`rg` (Bash) in your own tree, or get {"path": "md/get"} to list roots',
            )
        raise NotFound(
            f"unknown md root alias {alias!r}",
            options=list(self.roots),
            next='get {"path": "md/get"} to list configured roots',
        )

    def _roots_for_scope(self, scope: str | None) -> dict[str, Path]:
        """Return the ``{alias: root}`` subset matching a search scope.

        No scope fans out over static roots only; worktree aliases are
        searched only when named explicitly (they mostly duplicate main).
        """
        if scope is None:
            return self.roots
        alias = scope.split("/", 1)[0] if "/" in scope else scope
        if alias in self.roots:
            return {alias: self.roots[alias]}
        wts = self._worktree_listing()
        return {alias: wts[alias]} if alias in wts else {}

    def _rearm_warmup_if_cold(self) -> None:
        """Nudge the background warm pass; never affect this response.

        Best-effort and non-blocking: the server-side hook returns
        immediately (it starts a thread or declines), and any failure
        here must not turn a working lexical search into an error — the
        whole point of the warm pass is that search degrades instead of
        failing.
        """
        hook = self.rearm_warmup
        if hook is None:
            return
        try:
            hook()
        except Exception:  # pragma: no cover — a nudge must not break search
            log.debug("md warmup re-arm hook failed", exc_info=True)


# ---------------------------------------------------------------------------
# Scope helpers
# ---------------------------------------------------------------------------


def _scope_path_prefix(scope: str | None) -> str | None:
    """Repo-relative path prefix from a ``alias/path`` scope, else None."""
    if scope is None or "/" not in scope:
        return None
    return scope.split("/", 1)[1]


def _file_in_scope(file: str, prefix: str | None) -> bool:
    if prefix is None:
        return True
    return file == prefix or file.startswith(prefix + "/")


def _filter_scope(
    hits: list[tuple[float, str, MdBlockEntry]], prefix: str | None
) -> list[tuple[float, str, MdBlockEntry]]:
    if prefix is None:
        return hits
    return [(s, f, b) for s, f, b in hits if _file_in_scope(f, prefix)]


def _filter_scope_blocks(
    blocks: list[tuple[str, MdBlockEntry]], prefix: str | None
) -> list[tuple[str, MdBlockEntry]]:
    if prefix is None:
        return blocks
    return [(f, b) for f, b in blocks if _file_in_scope(f, prefix)]


def _coverage_suffix(
    *, embedder_wired: bool, total_blocks: int, indexed_blocks: int
) -> str:
    if not embedder_wired:
        return " (lexical only: no embedder wired)"
    if total_blocks == 0 or indexed_blocks >= total_blocks:
        return ""
    pct = int(100 * indexed_blocks / total_blocks)
    return f" (semantic: {pct}% of blocks indexed)"


# ---------------------------------------------------------------------------
# Selector resolution
# ---------------------------------------------------------------------------


def _resolve_selector(
    file_entry: MdFileEntry, selector: str, *, next: str
) -> tuple[MdBlockEntry, str | None]:
    """Resolve a ``~selector`` against one file's blocks.

    First hit wins on the ladder: the exact ``md_parse`` slug (stable,
    content-derived); the exact heading title, case-insensitive
    (``~'Ship workflow'`` works without knowing the minted slug); then
    a *unique* case-insensitive title prefix — ``~'Gaps'`` resolves a
    ``## Gaps, most valuable first`` heading (gr572707). Forgiving
    reads return a ``read as`` note for the reply's ``interpreted:``
    line; a prefix matching two or more headings refuses with just
    those titles in ``options=``, and a flat miss lists every heading,
    so the refusal costs no second call to recover.
    """
    block = file_entry.block(selector)
    if block is not None:
        return block, None
    needle = selector.strip().lower()
    headings = [
        (b.title.strip(), b)
        for b in file_entry.blocks
        if b.kind == "heading" and b.title and b.title.strip()
    ]
    for title, b in headings:
        if title.lower() == needle:
            note = (
                f"~{selector!r} read as ~{title!r}"
                if selector.strip() != title
                else None
            )
            return b, note
    prefixed = [tb for tb in headings if needle and tb[0].lower().startswith(needle)]
    if len(prefixed) == 1:
        title, b = prefixed[0]
        return b, f"~{selector!r} read as ~{title!r}"
    if len(prefixed) > 1:
        raise NotFound(
            f"ambiguous heading prefix {selector!r} in {file_entry.file} "
            f"({len(prefixed)} matches)",
            options=list(dict.fromkeys(t for t, _ in prefixed)),
            next=next,
        )
    raise NotFound(
        f"no heading {selector!r} in {file_entry.file}",
        options=list(dict.fromkeys(t for t, _ in headings)) or None,
        next=next,
    )


def _section_blocks(
    file_entry: MdFileEntry, heading_block: MdBlockEntry
) -> list[MdBlockEntry]:
    """The addressed block plus everything nested under it.

    Non-heading blocks (matched by content slug rather than title)
    have no children — just the one block. Heading blocks pull every
    following block up to (not including) the next heading whose
    level is `<=` this one's.
    """
    if heading_block.kind != "heading":
        return [heading_block]
    level = heading_block.heading_level or 1
    out = [heading_block]
    started = False
    for b in file_entry.blocks:
        if b is heading_block:
            started = True
            continue
        if not started:
            continue
        if b.kind == "heading" and (b.heading_level or 1) <= level:
            break
        out.append(b)
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render_index(roots: dict[str, Path]) -> str:
    if not roots:
        return (
            "# md - no roots configured\n\n"
            "Set `PRECIS_MD_ROOTS=alias:/abs/path,alias2:/abs/path` to "
            "register one or more markdown roots.\n"
        )

    lines = [f"# md - {len(roots)} root{'s' if len(roots) != 1 else ''}\n"]
    rows = [{"alias": alias, "root": str(root)} for alias, root in roots.items()]
    lines.append(render_agent_table(rows, schema=["alias", "root"]))
    body = "\n".join(lines)
    first = next(iter(roots))
    body += render_next_section(
        [
            (f"{render_verb('get', 'md', id=first)}", "root overview"),
            ('search {"t": "md", "q": "your query"}', "search across all roots"),
        ]
    )
    return body


def _render_overview(alias: str, idx: MdRepoIndex) -> str:
    n_files = idx.n_files
    n_blocks = idx.n_blocks

    top_dirs: Counter[str] = Counter()
    for rel in idx.files:
        top_dirs["." if "/" not in rel else rel.split("/", 1)[0]] += 1

    lines = [f"# {alias} - md root overview\n"]
    lines.append(f"  Root:   {idx.root}")
    lines.append(f"  Files:  {n_files}")
    lines.append(f"  Blocks: {n_blocks}")
    if top_dirs:
        lines.append("")
        lines.append("Top-level dirs:")
        rows = [{"dir": d, "files": n} for d, n in top_dirs.most_common()]
        lines.append(render_agent_table(rows, schema=["dir", "files"]))

    # ``sample`` below is the real file the drill-down hint names — the
    # overview otherwise only prints top-level dir *counts*, never a
    # filename, so without this line the hint's target is unverifiable
    # from the page it rides on. Minimal fix: print the sample right
    # next to it rather than re-deriving the hint from a dir listing.
    sample = sorted(idx.files)[0] if idx.files else None
    if sample:
        lines.append("")
        lines.append(f"  Sample file: {sample}")

    body = "\n".join(lines)
    hints: list[tuple[str, str]] = []
    if sample:
        hints.append(
            (
                f"{render_verb('get', 'md', id=f'{alias}/{sample}')}",
                "view a file's heading outline",
            )
        )
    hints.append(
        (
            f"{render_verb('search', 'md', q='your query', scope=alias)}",
            "search this root",
        )
    )
    body += render_next_section(hints)
    return body


def _render_file_outline(alias: str, file_entry: MdFileEntry) -> str:
    lines = [f"# {alias}/{file_entry.file}\n"]
    lines.append(
        f"  {file_entry.n_blocks} block{'s' if file_entry.n_blocks != 1 else ''}"
    )
    lines.append("")

    headings = [b for b in file_entry.blocks if b.kind == "heading"]
    if headings:
        for b in headings:
            indent = "  " * max((b.heading_level or 1) - 1, 0)
            # Section size = this heading plus its nested blocks, all
            # already in memory — the size of a ``~<slug>`` fetch.
            n_bytes = sum(
                len((s.text or "").encode("utf-8"))
                for s in _section_blocks(file_entry, b)
            )
            sz = size_cell(n_bytes)
            size_suffix = f" · {sz}" if sz else ""
            lines.append(
                f"{indent}{b.title}  (~{b.slug}, L{b.line_start}){size_suffix}"
            )
    else:
        lines.append("  (no headings)")

    body = "\n".join(lines)
    hints = [
        (
            f"{render_verb('get', 'md', id=f'{alias}/{file_entry.file}', view='source')}",
            "full file text",
        )
    ]
    if headings:
        hints.append(
            (
                f"{render_verb('get', 'md', id=f'{alias}/{file_entry.file}~{headings[0].slug}')}",
                "view one section",
            )
        )
    body += render_next_section(hints)
    return body


def _render_source(alias: str, file_entry: MdFileEntry, root: Path) -> str:
    text = (root / file_entry.file).read_text(encoding="utf-8")
    body = f"# {alias}/{file_entry.file} (source)\n\n{text}"
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'md', id=f'{alias}/{file_entry.file}')}",
                "heading outline",
            )
        ]
    )
    return body


def _render_section(alias: str, file_entry: MdFileEntry, block: MdBlockEntry) -> str:
    blocks = _section_blocks(file_entry, block)
    lines = [f"# {alias}/{file_entry.file}~{block.slug}\n"]
    if block.heading_path:
        lines.append("  " + " > ".join(block.heading_path))
        lines.append("")
    for b in blocks:
        lines.append(b.text)
        lines.append("")
    body = "\n".join(lines).rstrip("\n") + "\n"
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'md', id=f'{alias}/{file_entry.file}')}",
                "back to file outline",
            )
        ]
    )
    return body


def _render_no_hits(q: str, scope: str | None, roots: dict[str, Path]) -> str:
    first_alias = sorted(roots)[0]
    hints: list[tuple[str, str]] = []
    if scope is not None:
        hints.append(
            (f"{render_verb('search', 'md', q=q)}", "widen to all roots (drop scope=)")
        )
    hints.append((f"{render_verb('get', 'md', id=first_alias)}", "browse this root"))
    body = f"no md hits for {q!r}\n"
    body += render_next_section(hints)
    return body


_WS_RE = re.compile(r"\s+")


def _oneline(text: str, *, max_len: int = 96) -> str:
    """First non-empty line of ``text``, whitespace-collapsed and
    truncated to ``max_len`` with an ellipsis."""
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    first = _WS_RE.sub(" ", first)
    if len(first) > max_len:
        first = first[: max_len - 1] + "…"
    return first
