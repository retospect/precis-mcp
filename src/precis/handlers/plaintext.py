"""PlaintextHandler — read/write ``.txt`` / ``.log`` / ``.bib`` files under a root.

Sibling of :class:`precis.handlers.markdown.MarkdownHandler` with a
simpler block grammar: paragraphs only, no headings or fenced code.
BibTeX ``.bib`` files fit that grammar naturally — each ``@entry{…}``
is its own paragraph — so the plaintext handler covers them without
a dedicated bib kind.
Writes go to disk verbatim after a UTF-8 encode check — there is no
AST or re-parse gate beyond what markdown already does.

Same address grammar:

    notes--log          — file overview
    notes--log~SLUG     — one paragraph by slug
    notes--log~N        — one paragraph by 0-indexed pos
    notes--log/raw      — full source text
    /                   — list every known plaintext file

Like markdown, ``put`` creates files and ``edit`` handles append, insert,
find-replace and block replacement. Whole-file delete requires explicit
confirmation through ``args={'confirm': 'delete-file-<slug>'}`` on the tool
surface. ``dry_run=True`` previews without retiring the ref or unlinking the file.
Empty files keep their refs and clear their previously indexed chunks.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, Gone, NotFound, Unsupported, Upstream
from precis.handlers._eye import is_eye_view
from precis.handlers._mode_help import require_mode
from precis.handlers._readonly_fs import is_readonly_fs_error
from precis.handlers._readonly_fs import translate_readonly_fs as _translate_readonly_fs
from precis.handlers._roots import MirrorRoot
from precis.handlers._slug_ref_shared import reject_chunk_or_path_view
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response
from precis.store import SEMANTIC_DISTANCE_FLOOR, Ref
from precis.store.types import Tag
from precis.utils import handle_registry
from precis.utils.chunk_ingest import to_chunk_inserts
from precis.utils.edit_resolve import (
    EditOp,
    apply_edit,
    classify_diff_hunks,
    format_unified_diff,
    normalize_dry_run,
    render_dry_run_full,
    render_dry_run_header,
)
from precis.utils.embed_query import embed_query, query_vec_for
from precis.utils.file_id import (
    canonicalize_path_id,
    format_write_result,
    nearest_slugs,
    parse_line_range,
)
from precis.utils.link_tag_ops import (
    apply_link_ops,
    apply_tag_ops,
    format_link_tag_ack,
    require_link_target,
    require_tag_ops,
    validate_link_mode,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.md_parse import (
    file_slug_from_path,
    is_valid_file_slug,
    path_from_file_slug,
)
from precis.utils.next_block import render_next_section
from precis.utils.plaintext_parse import (
    PlaintextChunk,
    parse_plaintext,
)
from precis.utils.search_header import detect_score_cliff, format_search_headline
from precis.utils.search_merge import (
    SearchHit,
    block_hits_to_search_hits,
    scores_are_distances,
)
from precis.utils.text import excerpt as _excerpt
from precis.utils.walk_budget import FILE_WALK_BUDGET_S

log = logging.getLogger(__name__)


# gr311325: the EROFS→Unsupported translation (``_translate_readonly_fs``)
# moved to ``precis.handlers._readonly_fs`` (gr311350) so python's write
# verbs — a ``Handler``-direct kind with its own mkstemp+``os.replace``
# write path, not a ``PlaintextHandler`` subclass — can share it instead
# of duplicating the errno/message logic.


# After the seven-verb cutover, ``put`` on a file kind is creation-only.
# Region edits move to the ``edit`` verb (mode='find-replace'|'append'|
# 'insert'|'replace') and selector-deletes move to ``delete``.
_SUPPORTED_PUT_MODES = ("create",)
# ``edit``'s accepted modes — region-modifying ops only ('create' lives
# on ``put``, selector-deletes on ``delete``). Shared by markdown/tex
# (subclasses that inherit ``edit`` unmodified) via their own ``spec``.
_SUPPORTED_EDIT_MODES = ("find-replace", "append", "insert", "replace")


def _recipe(
    *,
    kind: str,
    slug: str,
    mode: str,
    find: str | None,
    text: str | None,
    before: str = "",
    after: str = "",
    where: str | None = None,
    match: str | None = None,
    nth: int | None = None,
    trailing_comment: str | None = None,
) -> str:
    """Render a copy-pasteable ``edit(...)`` call for use in error hints.

    Only emits the kwargs the caller actually supplied (non-empty anchors,
    non-default match policy, etc.) so the recipe reads like a call the
    agent could have written — not a ten-argument straw man that
    confuses small models more than it helps.

    ``find`` and ``text`` values that start with a quote are passed
    through verbatim (so the caller can pass sentinel strings like
    ``"'exact text'"`` or ``"''"``). Everything else is :func:`repr`-
    quoted so the recipe is valid Python.
    """

    def _q(v: str) -> str:
        # Pre-quoted sentinels (``"'exact text'"``, ``"''"``) pass through
        # unchanged so the hint reads naturally; everything else gets
        # normal repr quoting.
        if v.startswith(("'", '"')):
            return v
        return repr(v)

    parts: list[str] = [f"kind={kind!r}", f"id={slug!r}", f"mode={mode!r}"]
    if find is not None:
        parts.append(f"find={_q(find)}")
    if before:
        parts.append(f"before={before!r}")
    if after:
        parts.append(f"after={after!r}")
    if where:
        parts.append(f"where={where!r}")
    if match and match != "unique":
        parts.append(f"match={match!r}")
    if nth is not None:
        parts.append(f"nth={nth}")
    if text is not None:
        parts.append(f"text={_q(text)}")
    call = f"edit({', '.join(parts)})"
    if trailing_comment:
        call = f"{call}   {trailing_comment}"
    return call


def _require_find_and_text(
    *,
    op_kind: str,
    kind: str,
    slug: str,
    find: str | None,
    text: str | None,
    before: str,
    after: str,
    where: str | None,
    match: str,
    nth: int | None,
) -> str:
    """Validate the ``find=``/``text=`` pair shared by every anchored edit.

    Raises :class:`BadInput` (with a copy-pasteable :func:`_recipe` hint)
    when either is missing; otherwise returns the user-facing mode name
    (``op_kind='edit'`` displays as ``'find-replace'`` — the agent never
    typed the internal alias, so error text echoes what they actually
    wrote).

    Shared by :meth:`PlaintextHandler._put_anchored` and
    :meth:`precis.handlers.python.PythonHandler._put_anchored` — the two
    ``_put_anchored`` implementations diverge everywhere else (paragraph-
    block splicing vs. AST symbol-region splicing + the qualname-drop /
    ruff safety gates), so this front-matter validation is the genuinely
    duplicated slice (OPEN-ITEMS "Extract EditableFileHandler"; see that
    entry for why a full shared base class doesn't fit here).
    """
    user_mode = "find-replace" if op_kind == "edit" else op_kind
    if find is None or not find:
        raise BadInput(
            f"mode={user_mode!r} requires find= (the exact text to locate)",
            next=_recipe(
                kind=kind,
                slug=slug,
                mode=user_mode,
                find="'exact text'",
                text="'replacement'",
                before=before,
                after=after,
                where=where,
                match=match,
                nth=nth,
            ),
        )
    if text is None:
        # MCP critic 2026-05-03: small models (qwen3:8b) hitting this
        # error were repeating the byte-identical call, not retrying
        # with text=. Root cause: the previous message buried the
        # delete idiom ("'' is allowed for delete-by-edit") in a
        # parenthetical, and the `next:` hint said "add text='...'"
        # without a copyable recipe. Invert: lead with the two
        # choices (delete vs replace), echo every supplied arg in
        # the recipe so the caller can copy-paste it.
        raise BadInput(
            f"mode={user_mode!r} requires text=. "
            f"Pass text='' to DELETE the matched span; "
            f"pass text='<replacement>' to REPLACE it.",
            next=_recipe(
                kind=kind,
                slug=slug,
                mode=user_mode,
                find=find,
                text="''",
                before=before,
                after=after,
                where=where,
                match=match,
                nth=nth,
                trailing_comment="# delete",
            ),
        )
    return user_mode


def _listing_truncation_notice(kind: str, count: int, budget_s: float) -> str:
    """``⚠`` notice appended to a truncated file listing (gr345271).

    ``PRECIS_ROOT`` can be bind-mounted over a huge host tree (~660k
    files in the reported case) — :meth:`PlaintextHandler._walk_files`
    stops at :data:`FILE_WALK_BUDGET_S` wall clock rather than walking
    it in full, so the listing above is a partial prefix, not "here's
    everything". ``tags=`` and subfolder scoping aren't listing
    filters today (``get`` always lists the whole root), so the real
    escape hatches are searching by content or addressing a file
    directly once its slug is known.
    """
    return (
        f"\n\n⚠ listing truncated at {count} file(s) (walk budget "
        f"{budget_s:.0f}s) — PRECIS_ROOT is too large to list in full. "
        f"Narrow with {render_verb('search', kind, q='...')} to find a file by "
        f"content, or {render_verb('get', kind, id='<slug>')} directly if you already know it."
    )


_EXPLICIT_EXT_RE = re.compile(
    r"\.(?:md|markdown|txt|log|bib|tex)(?=$|[/~])", re.IGNORECASE
)


class PlaintextHandler(Handler):
    """Slug-addressed read/write handler for ``.txt`` / ``.log`` / ``.bib`` files."""

    spec: ClassVar[KindSpec] = KindSpec(
        kind="plaintext",
        title="Plaintext",
        description=(
            "Read and edit local plaintext files (.txt, .log, .bib) "
            "under a configured root. Lazy re-ingest on stale mtime; "
            "paragraph slugs are content-stable."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        note_like=True,
        views=("raw", "links", "log"),
        modes=_SUPPORTED_PUT_MODES,
        edit_modes=_SUPPORTED_EDIT_MODES,
    )

    ARGS: ClassVar[dict[str, ArgsSpec]] = {"get": ArgsSpec({"limit", "cursor"})}

    # ── subclass-extensible knobs ───────────────────────────────────
    # Sibling kinds (e.g. ``tex``) reuse the entire paragraph-block
    # pipeline by overriding these ClassVars + the ``spec`` above.
    # No instance methods need re-implementing.
    _KIND: ClassVar[str] = "plaintext"
    _EXTENSIONS: ClassVar[tuple[str, ...]] = (".txt", ".log", ".bib")
    _DEFAULT_EXT: ClassVar[str] = ".txt"

    #: Legacy view suffixes recognized by the file-ID parser.
    _SUPPORTED_VIEWS: ClassVar[tuple[str, ...]] = ("raw",)

    #: ``get(id='<slug>', q='…')`` is find-in-ref (gr486840): the file's
    #: ingested blocks carry ``meta.line_start``, so passage line numbers
    #: are real file lines.
    supports_find_in_ref = True

    #: ``edit(id=[...])`` refuses (gr514482): file-backed kinds can't
    #: honour the one-transaction rollback claim, so a list is refused
    #: naming the per-id call. Inherited by markdown/tex.
    edit_id_list: ClassVar[str] = "refuse"

    # ── parser hooks (overrideable by subclasses) ─────────────────
    def _parse_blocks(self, content: str) -> list[PlaintextChunk]:
        """Parse ``content`` into a list of paragraph-shaped blocks.

        Plaintext: blank-line splitting via
        :func:`precis.utils.plaintext_parse.parse_plaintext`. Subclasses
        (e.g. :class:`TexHandler`) override to inject their own block
        grammar; the return type may widen to a subclass of
        :class:`PlaintextChunk` as long as the new fields are
        additive.
        """
        return parse_plaintext(content)

    def _block_meta(self, block: PlaintextChunk) -> dict[str, Any]:
        """Per-block metadata stored on the row's ``meta`` JSON.

        Plaintext records only the line span; subclasses extend with
        kind-specific axes (e.g. tex stores ``section_level``,
        ``section_title``, ``section_path``, ``inputs``).
        """
        return {"line_start": block.line_start, "line_end": block.line_end}

    def _derive_title(self, blocks: Sequence[Any], *, fallback: str) -> str:
        """Pick a title for a freshly-ingested ref.

        Plaintext: first line of the first paragraph, truncated at 80
        characters. :class:`MarkdownHandler` overrides to prefer the
        first H1 heading. Subclasses override to inject kind-specific
        title grammar without re-implementing the full ingest
        pipeline.
        """
        return _derive_title(list(blocks), fallback=fallback)

    def _block_miss_options(self, blocks: Sequence[Any], sel: _BlockSel) -> list[str]:
        """Options list for a block NotFound error.

        Prefers ambiguous prefix-shorthand matches (the caller typed
        a shared prefix of several slugs; every candidate is a valid
        answer) and falls back to difflib nearest-match hinting for
        a one-character typo. Returns ``[]`` on pos-selector misses
        — integer pos errors don't benefit from slug suggestions.
        """
        if sel.is_pos:
            return []
        prefix_hits = _prefix_shorthand_matches(blocks, sel.value)
        if prefix_hits:
            return prefix_hits
        candidates = [b.slug for b in blocks if b.slug]
        return nearest_slugs(sel.value, candidates)

    def _block_noun(self) -> str:
        """Word used for a single block in error messages and responses.

        Plaintext: ``paragraph`` (only block kind the grammar
        produces). Markdown override: ``block`` (the file has
        headings / paragraphs / code / lists / tables so the
        generic noun is more accurate). Tex inherits
        ``paragraph`` — the noun is cosmetic and already distinct
        from ``block`` so cross-kind responses don't collide.
        """
        return "paragraph"

    def _overview_body_extras(self, ref: Ref, blocks: Sequence[Any]) -> list[str]:
        """Extra lines spliced into the overview after the header.

        Plaintext default: first-5-paragraph preview so the agent has
        something to drill into without fetching ``/raw``. Markdown
        overrides to show a heading-TOC preview.
        """
        lines: list[str] = []
        if blocks:
            lines.append("")
            lines.append("## Paragraphs (first few)")
            for b in blocks[:5]:
                preview = _excerpt(b.text, limit=60)
                lines.append(f"- ~{b.slug or b.ord}: {preview}")
            if len(blocks) > 5:
                lines.append(f"  … and {len(blocks) - 5} more (see /raw)")
        return lines

    @classmethod
    def _strip_ext(cls, rel_path: str) -> tuple[str, str]:
        """Return ``(base_without_extension, extension)`` for one of
        :attr:`_EXTENSIONS`. Unrecognised extensions yield an empty
        ``extension`` so the caller can reject them."""
        for candidate in cls._EXTENSIONS:
            if rel_path.lower().endswith(candidate):
                return rel_path[: -len(candidate)], rel_path[-len(candidate) :].lower()
        return rel_path, ""

    def _walk_files(
        self, *, budget_s: float | None = None, root: Path | None = None
    ) -> tuple[list[Path], bool]:
        """Collect every file under ``self.root`` whose extension is in
        :attr:`_EXTENSIONS` (case-insensitive).

        Symlinks whose target resolves **outside** :attr:`root` are
        dropped — listing them in the index would mislead the agent
        (the file would show up but every read would fail the
        ``relative_to`` gate). Listing == reachability.

        Bounded by :data:`precis.utils.walk_budget.FILE_WALK_BUDGET_S`
        wall clock (same budget the boot-time ``PRECIS_ROOT`` file
        count uses — see :mod:`precis.utils.walk_budget`), checked
        once per directory. ``PRECIS_ROOT`` can be bind-mounted over a
        huge host tree (gr345271: ~660k files took seconds per
        listing call); past the budget the walk stops where it is and
        returns ``truncated=True`` rather than continuing unbounded.
        No pruning — a pruned walk would see a different (smaller) set
        of directories than an unbudgeted one, so a fast listing could
        silently disagree with what actually exists on disk depending
        on when the budget happened to trip.

        Returns ``(paths, truncated)``. ``paths`` is in ``os.walk``
        order (top-down, directory-entry order) — stable across calls
        against an unchanged tree, not sorted here so callers that
        truncate get a deterministic *prefix* of that order rather
        than a sort that would need the whole walk to compute.
        """
        out: list[Path] = []
        exts = tuple(e.lower() for e in self._EXTENSIONS)
        budget = FILE_WALK_BUDGET_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget
        root = self.root if root is None else root
        for dirpath, _dirnames, filenames in os.walk(root):
            # ``>=`` not ``>``: mirrors the boot-time file count so a
            # zero budget (tests) trips on the very first directory.
            if time.monotonic() >= deadline:
                log.warning(
                    "%s listing walk hit the %.1fs budget under %s; "
                    "listing is a truncated prefix",
                    self._KIND,
                    budget,
                    root,
                )
                return out, True
            for name in filenames:
                if not name.lower().endswith(exts):
                    continue
                candidate = Path(dirpath) / name
                try:
                    resolved = candidate.resolve()
                    resolved.relative_to(root)
                except (OSError, ValueError):
                    # Broken symlink, traversal escape, or any other
                    # unresolvable path — silently skip.
                    continue
                out.append(candidate)
        return out, False

    def __init__(
        self,
        *,
        hub: Hub,
        root: Path,
        mirrors: Mapping[str, MirrorRoot] | None = None,
    ) -> None:
        if hub.store is None:
            raise InitError(f"{self._KIND}: store required")
        if not root.exists() or not root.is_dir():
            raise ValueError(
                f"{self._KIND} root {str(root)!r} does not exist or is not a directory"
            )
        self.store = hub.store
        self.embedder = hub.embedder
        self.root = root.resolve()
        #: ``PRECIS_ROOTS`` mirrors: alias → root. Their refs are slugged
        #: ``<alias>/<flat slug>`` (`me693606`).
        self.mirrors: dict[str, MirrorRoot] = dict(mirrors or {})
        self._aliases = frozenset(self.mirrors)

    def _split_alias(self, slug: str) -> tuple[str | None, str]:
        """``memory/work--foo`` → ``('memory', 'work--foo')``; a slug
        without a known alias prefix is a workspace slug."""
        head, sep, tail = slug.partition("/")
        if sep and head in self.mirrors:
            return head, tail
        return None, slug

    def mirror_files(self, alias: str) -> dict[str, Path]:
        """``{alias/slug: path}`` for every file of one mirrored root."""
        root = self.mirrors[alias].path
        paths, _truncated = self._walk_files(root=root)
        seen: dict[str, str] = {}
        self._collect_slugs(seen, paths, root=root, alias=alias)
        return {slug: root / rel for slug, rel in seen.items()}

    def _root_of(self, alias: str | None) -> Path:
        return self.root if alias is None else self.mirrors[alias].path

    def _refuse_ro(self, slug: str) -> None:
        """Raise ``Unsupported`` for a write under a read-only mirror."""
        alias, _flat = self._split_alias(slug)
        if alias is None:
            # A ro mirror nested inside PRECIS_ROOT is also reachable by
            # its flat workspace slug (``docs--x``); refuse that path too.
            path = self._resolve_path(slug, must_exist=False)
            alias = next(
                (
                    a
                    for a, m in self.mirrors.items()
                    if m.ro and path.is_relative_to(m.path)
                ),
                None,
            )
        if alias is not None and self.mirrors[alias].ro:
            raise Unsupported(
                f"{self._KIND} root {alias!r} is read-only: {slug!r} is a mirror",
                next=f"{render_verb('get', self._KIND, id=slug)} reads it; "
                "link/tag it from the graph instead",
            )

    # ── get ────────────────────────────────────────────────────────

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(id='<slug>', q='…')`` — matching passages inside one file.

        The ``~SEL`` suffix narrows the scan to one block (``~slug``,
        ``~pos``) or a line range (``~L42-58``); the dispatcher routes
        ``q`` here before ``get``, and the early route inside ``get``
        covers direct calls (gr486840).
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        find_preflight(kind=self._KIND, id=id, view=view, q=q)
        slug, sel, path_view = _parse_file_id(
            str(id),
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        if path_view is not None:
            raise BadInput(
                f"q= (find-in-ref) doesn't combine with a /{path_view} path",
                next=f"{render_verb('get', self._KIND, id=str(slug), q=str(q).strip())}",
            )
        ref = self._require_existing_file(slug)
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        if sel is not None:
            blocks = self._find_scope_blocks(ref, blocks, sel)
        return find_response(
            kind=self._KIND,
            display=ref.slug or slug,
            chunks=blocks,
            q=str(q).strip(),
            context=context,
            ref_id=ref.id,
        )

    def _find_scope_blocks(
        self, ref: Ref, blocks: list[Any], sel: _BlockSel
    ) -> list[Any]:
        """Narrow ``blocks`` to the ``~SEL`` scope of a find-in-ref call.

        Same resolution grammar as :meth:`_render_block` (exact slug →
        unique-prefix shorthand → NotFound, pos, or a line range) but
        returning the row list the find renderer scans.
        """
        if sel.is_line_range:
            scoped = [
                b
                for b in blocks
                if (m := b.meta or {}).get("line_start") is not None
                and _intersects(
                    int(m["line_start"]),
                    int(m.get("line_end") or m["line_start"]),
                    sel.line_start,
                    sel.line_end,
                )
            ]
            if not scoped:
                raise NotFound(
                    f"no block intersects L{sel.line_start}-{sel.line_end} "
                    f"in {ref.slug!r}",
                    next=f"{render_verb('get', self._KIND, id=f'{ref.slug}/raw')}",
                )
            return scoped
        if sel.is_pos:
            try:
                pos = int(sel.value)
            except ValueError as exc:
                raise BadInput(
                    f"unparseable pos selector: {sel.value!r}",
                    next=f"{render_verb('get', self._KIND, id=f'{ref.slug}~SLUG')}",
                ) from exc
            block = self.store.chunks.get_chunk(ref.id, pos=pos)
        else:
            block = self.store.chunks.get_chunk(ref.id, slug=sel.value)
            if block is None:
                hits = _prefix_shorthand_matches(blocks, sel.value)
                if len(hits) == 1:
                    block = next(b for b in blocks if b.slug == hits[0])
        if block is None:
            raise NotFound(
                f"no {self._block_noun()} at ~{sel.value} in {ref.slug!r}",
                next=f"{render_verb('get', self._KIND, id=str(ref.slug))}",
            )
        return [block]

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # find-in-ref (gr486840): ``q`` on a concrete get is the shared
        # find, never silently dropped.
        if q is not None and not is_eye_view(view):
            return self.find_in_ref(id=id, view=view, q=q)
        # Index/list sentinels — every form an agent might reach for
        # to mean "show me what's here":
        # - ``id=None`` (no id at all)
        # - ``id='/'`` or any path starting with `/` (path-form root)
        # - ``id='.'`` or ``id='./'`` (cwd shorthand)
        # - ``id=''`` (empty string)
        # All route to the same `ls` view rather than producing
        # ``invalid {kind} slug: '.'`` from the slug validator.
        if id is None or (
            isinstance(id, str)
            and (id.startswith("/") or id.strip() in ("", ".", "./"))
        ):
            return self._render_index()

        slug, sel, path_view = _parse_file_id(
            str(id),
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        effective_view = path_view or view

        # ``view='log'`` renders the ref's stored ``ref_events`` trail —
        # a read-only door. Routing it through ``_require_existing_file``
        # would let ``ensure_ingested`` mint a ref for an on-disk file or
        # replace the stored chunks before the render (review td782511),
        # so the stored ref is resolved directly. A ``~SEL`` pairing
        # still lands on the selector+view BadInput below.
        if effective_view == "log" and sel is None and "log" in self.spec.views:
            return self._render_log(slug)

        ref = self._require_existing_file(slug)

        if sel is not None and effective_view is not None:
            raise BadInput(
                f"cannot combine block selector with view={effective_view!r}",
                next=f"{render_verb('get', self._KIND, id=f'{slug}~SLUG')} or '{slug}/raw'",
            )

        if sel is not None:
            return self._render_block(ref, sel)

        if effective_view is not None:
            return self._render_view(effective_view, ref, slug=slug, args=args)

        return self._render_overview(ref)

    def _render_view(
        self,
        view: str,
        ref: Ref,
        *,
        slug: str,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """Dispatch to a per-view renderer.

        Plaintext supports ``raw`` and the explicit ``links`` and
        ``log`` views — the latter two only where the kind advertises
        them in ``spec.views`` (tex serves neither). Subclasses can
        add views by overriding this method and advertising them in
        their kind spec.
        """
        if view == "raw":
            return self._render_raw(ref)
        if view == "log" and view in self.spec.views:
            # Reached only by a caller that resolved its ref another way —
            # ``get`` dispatches ``log`` ahead of
            # ``_require_existing_file`` so the door stays read-only.
            from precis.handlers._event_log_render import render_event_log

            return render_event_log(self.store, ref.id)
        if view == "links" and view in self.spec.views:
            # Same shared links table every Handler-direct kind serves
            # (``handlers/_links_render.py``); ``args={'limit'|'cursor'}``
            # pages it exactly like the paper/cad doors.
            from precis.handlers._links_render import render_links_view

            a = args or {}
            return render_links_view(
                self.store,
                ref,
                sense=self._KIND,
                limit=a.get("limit"),
                cursor=a.get("cursor"),
            )
        nexts = [f"{render_verb('get', self._KIND, id=f'{slug}/raw')}"]
        # A very common cause of "unknown view": the caller passed an
        # extensionless *path* (e.g. id='tex/graphene'), which the id
        # parser split into slug='tex' + view='graphene'. When the
        # "view" doesn't name a real view, it is almost always a file
        # path. Point at the two addressing forms that actually work:
        # the '--'-encoded slug form, or the path form *with* extension.
        if view not in self.spec.views:
            file_slug = f"{slug}--{view.replace('/', '--').replace('_', '-')}"
            nexts.append(
                f"if you meant a file, address it by slug "
                f"(slashes -> '--'): id='{file_slug}', or keep the "
                f"'{self._DEFAULT_EXT}' extension on a path: "
                f"id='{slug}/{view}{self._DEFAULT_EXT}'"
            )
        raise Unsupported(
            f"unknown {self._KIND} view {view!r}",
            options=list(self.spec.views),
            next=nexts,
        )

    def _render_log(self, slug: str) -> Response:
        """``view='log'`` — the stored ref's ``ref_events`` trail.

        Read-only end to end: resolves the ref the store already holds
        through :meth:`_stored_file_ref` rather than
        ``_require_existing_file``, whose ``ensure_ingested`` could mint
        a ref or replace stored chunks on a read (review td782511).
        """
        from precis.handlers._event_log_render import render_event_log

        return render_event_log(self.store, self._stored_file_ref(slug).id)

    # ── search ─────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | None = None,
        page_size: int = 10,
        mode: str | None = None,
        tags: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        if q is None or not q.strip():
            raise BadInput(
                "search requires q=",
                next=f"{render_verb('search', self._KIND, q='your query')}",
            )

        scope_ref_id: int | None = None
        if scope is not None:
            # Tombstone before ingest (td661027 review of gr660623):
            # a retired scope whose file is still on disk would
            # otherwise be re-ingested into a NEW live ref while
            # delete on the same slug reports Gone.
            if self._tombstone(scope) is not None:
                raise Gone(
                    f"{self._KIND} file {scope!r} is deleted",
                    next=f"{render_verb('search', self._KIND, q=q.strip())} "
                    "to search live files",
                )
            scope_ref = self.ensure_ingested(scope, missing_ok=True)
            if scope_ref is None:
                scope_ref = self._ref_for_record_handle(scope)
            if scope_ref is None:
                self._raise_file_not_found(scope)
            assert scope_ref is not None  # _raise_file_not_found never returns
            scope_ref_id = scope_ref.id

        query_vec = query_vec_for(self.embedder, q, mode)

        hits = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind=self._KIND,
            scope_ref_id=scope_ref_id,
            tags=tags,
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
        )
        if not hits:
            # Canonical Next: block — c5 unified-trailer patch.
            body = f"no {self._KIND} blocks match {q!r}"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', self._KIND, q=q, page_size=50)}",
                        "widen the lexical net",
                    ),
                    (
                        f"{render_verb('search', self._KIND, q=q, scope='<file-slug>')}",
                        "search inside a specific file",
                    ),
                ]
            )
            return Response(body=body)

        total = self.store.chunks.count_chunks_lexical(
            q=q, kind=self._KIND, scope_ref_id=scope_ref_id, tags=tags
        )
        # Detect a score cliff — unique-literal queries
        # (PROBE_MARKER_ZX7Q-style) produce one dominant hit and a
        # long tail of low-confidence neighbours. Surfacing that in
        # the header saves the agent token cost on tail pagination.
        # MCP critic MINOR-$ 2026-05-02.
        hit_scores = [score for _block, _ref, score in hits]
        n_strong = detect_score_cliff(hit_scores)
        lines = [
            format_search_headline(
                n_returned=len(hits),
                total=total,
                noun="block hit",
                query=q,
                n_strong=n_strong,
            )
        ]
        for block, ref, score in hits:
            slug = ref.slug or "???"
            handle = (
                handle_registry.try_format(ref.kind, block.id, chunk=True)
                or f"{slug}~{block.slug or block.ord}"
            )
            preview = _excerpt(block.text)
            lines.append(f"\n## {handle}  (score={score:.4f})")
            lines.append(f"_{ref.title}_")
            lines.append(preview)
        return Response(body="\n".join(lines))

    # ── search_hits: structured form for cross-kind merge ──────────

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        page_size: int = 10,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        if not (q and q.strip()):
            return []
        # query_vec= may be pre-supplied by the runtime cross-kind
        # dispatcher (computed once for all kinds).
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        elif query_vec is None:
            query_vec = embed_query(self.embedder, q)
        triples = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind=self._KIND,
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
        )
        return block_hits_to_search_hits(
            triples,
            kind=self._KIND,
            score_is_distance=scores_are_distances(mode, query_vec),
        )

    # ── put: create a new file (creation-only) ─────────────────────

    _LEGACY_PUT_MODES_TO_EDIT: ClassVar[tuple[str, ...]] = (
        "append",
        "insert",
        "replace",
        "edit",
        # ``find-replace`` is the *current* canonical edit mode (not a
        # legacy alias) but callers routinely reach for it on ``put``
        # too — redirect it to ``edit`` with a pointer instead of the
        # generic "mode= must be 'create'" dead-end (observed as a top
        # planner-confusion pattern in prod transcripts, 2026-07-03).
        "find-replace",
    )

    @_translate_readonly_fs
    def put(
        self,
        *,
        id: str | int | None = None,
        name: str | None = None,
        text: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """Create a new paragraph-block file.

        Per the seven-verb surface (D6), ``put`` is creation-only on
        file kinds. Region edits live on the ``edit`` verb; region
        deletes live on ``delete``.

        ``tags=`` is the D3 shortcut for "create then tag": the new
        ref carries the listed tags in addition to the auto-stamped
        ``workspace`` flag. The runtime also layers
        ``PRECIS_DEFAULT_TAGS`` into this list via
        :meth:`PrecisRuntime._apply_default_tags_policy` before the
        handler runs (see session-context env vars / OQ-17), so an operator-stated
        session-context tag set lands on every prose-file ref
        without per-call wiring on the agent side.
        """
        if mode in self._LEGACY_PUT_MODES_TO_EDIT:
            new_mode = "find-replace" if mode == "edit" else mode
            raise BadInput(
                f"mode={mode!r} is not accepted on put for kind={self._KIND!r}",
                next=(
                    f"use {render_verb('edit', self._KIND, id='<id>', mode=new_mode)} "
                    "for region edits"
                ),
            )
        if mode == "delete":
            raise BadInput(
                f"mode='delete' is not accepted on put for kind={self._KIND!r}",
                next=(
                    f"use {render_verb('delete', self._KIND, id='slug~SLUG')} for region "
                    "deletes"
                ),
            )
        # Default mode='create' when the caller used the slug-only
        # ``name=`` form. ``name=`` always means "create a fresh file";
        # there's no ambiguity to resolve. The explicit ``id=`` form
        # still requires ``mode='create'`` so existing path-form
        # callers stay strict. Removes a footgun the LLM hits often.
        if mode is None and name is not None and id is None:
            mode = "create"
        if mode != "create":
            raise BadInput(
                f"mode= is required and must be 'create' (got {mode!r})",
                options=["create"],
                next=f"{render_verb('put', self._KIND, name='foo', text='...')}  # mode defaults to create when name= is passed",
            )
        # Slug-only convention path: when the caller passes ``name=``
        # AND a workspace is ambient (``PRECIS_WORKSPACE`` env), the
        # layout convention computes the path. The LLM never sees
        # physical paths — it just says "write a section called
        # 'intro'" and the system routes it. The classic
        # ``id=<path>`` form still works as an escape hatch for
        # explicit paths or workspace-less callers.
        if name is not None and id is None:
            id = self._resolve_workspace_name_to_id(name)
        if id is None:
            raise BadInput(
                "put requires id= (the file path / slug) or name= (workspace-routed)",
                next=f"{render_verb('put', self._KIND, name='<short>', text='...', mode='create')}",
            )
        # Extension hint: the caller's raw id (e.g. ``./references.bib``)
        # tells us which extension they want. ``_parse_file_id`` strips
        # the extension during canonicalisation, so we sniff it here
        # before the strip and pass it down. Without this hint,
        # ``_resolve_path`` falls back to ``_DEFAULT_EXT`` on a fresh
        # file, silently producing e.g. ``references.txt`` when the
        # caller asked for ``references.bib``.
        raw_id = str(id)
        preferred_ext: str | None = None
        for ext in self._EXTENSIONS:
            if raw_id.lower().endswith(ext):
                preferred_ext = ext
                break
        slug, _sel, _path_view = _parse_file_id(
            raw_id,
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        self._refuse_ro(slug)
        return self._put_create(slug, text, preferred_ext=preferred_ext, tags=tags)

    # ── put helpers ────────────────────────────────────────────────

    def _put_create(
        self,
        slug: str,
        text: str | None,
        *,
        preferred_ext: str | None = None,
        tags: list[str] | None = None,
    ) -> Response:
        path = self._resolve_path(slug, must_exist=False, preferred_ext=preferred_ext)
        if path.exists():
            # Previously the hint pointed at
            # ``edit(..., mode='replace', text=...)`` with no
            # selector — which rejects at the edit layer with a hint
            # back at put(mode='replace'), which put also rejects.
            # Unrecoverable triangle (MCP critic CRITICAL-C
            # 2026-05-02). Break it by landing the hint on calls
            # that actually run end-to-end.
            raise BadInput(
                f"file already exists: {slug!r}",
                next=(
                    f"{render_verb('get', self._KIND, id=f'{slug}/toc')} to list "
                    "block slugs, then "
                    f"{render_verb('edit', self._KIND, id=f'{slug}~<block>', mode='replace', text='...')}"
                    " to rewrite one block, or "
                    f"{render_verb('edit', self._KIND, id=slug, mode='find-replace', find='old', text='new')}"
                    " for a "
                    "surgical splice"
                ),
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        body = (text or "").rstrip() + "\n"
        # Layer-1 mechanical fix (tex kind only). Runs deterministic
        # tex-syntax fixes (unicode escapes, \\usepackage detection)
        # before the write. Result note attaches to the response.
        mechanical_note = ""
        if self._KIND == "tex":
            from precis.utils.tex_mechanical_fix import apply_mechanical_fixes

            mech = apply_mechanical_fixes(body)
            body = mech.text
            if mech.fixes:
                mechanical_note = " — mechanical fixes: " + "; ".join(mech.fixes)
        # Workspace-scoped per-put advisory lock + git commit. The
        # lock is held through the disk write and the commit so two
        # concurrent puts in the same workspace serialize cleanly.
        # ``commit_sha`` is reported in the response.
        workspace_relpath, commit_sha = self._commit_in_workspace(path, body, slug=slug)
        if commit_sha is None:
            # Workspace-less path (no PRECIS_WORKSPACE): write directly.
            _atomic_write(path, body)
        ref = self.ensure_ingested(slug)
        assert ref is not None
        if tags:
            apply_tag_ops(self.store, self._KIND, ref.id, tags=tags, untags=None)
        n = self.store.chunks.count_chunks(ref.id)
        suffix = f" [commit={commit_sha[:8]}]" if commit_sha else ""
        return Response(
            body=f"created {self._KIND} {slug!r} ({n} paragraph(s)){suffix}"
            f"{mechanical_note}"
        )

    def _commit_in_workspace(
        self, path: Path, body: str, *, slug: str
    ) -> tuple[str | None, str | None]:
        """Acquire workspace lock, write the file, commit.

        Returns ``(workspace_relpath, commit_sha)``. When no
        workspace is active (no ``PRECIS_WORKSPACE``), returns
        ``(None, None)`` and the caller should write directly.
        Otherwise the lock + write + commit are atomic.
        """
        from precis.utils.workspace import (
            commit_put,
            current_from_env,
        )

        ws_path = current_from_env()
        if not ws_path:
            return (None, None)
        # Compute workspace-relative path for the commit message.
        try:
            workspace_relpath = str(path.relative_to((self.root / ws_path).resolve()))
        except ValueError:
            # Path landed outside the workspace; skip the commit path
            # and let the caller do a plain write.
            return (None, None)
        # Workspace-scoped PG advisory lock. Keyed on the workspace
        # path string hash. Auto-released when the connection closes
        # (we use a session-scoped lock and release explicitly).
        with self.store.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"workspace:{ws_path}",),
                )
                _atomic_write(path, body)
                ws_root = (self.root / ws_path).resolve()
                # Templated commit message; structured per-tick summary
                # lives in the job_result chunk (T1.6 wires the link).
                summary = f"{workspace_relpath}: write via slug={slug!r}"
                commit_sha = commit_put(
                    ws_root,
                    summary=summary,
                    body="",
                )
        return (workspace_relpath, commit_sha)

    def _put_append(self, slug: str, text: str | None) -> Response:
        if text is None or not text.strip():
            raise BadInput(
                "append requires text=",
                next=(
                    f"{render_verb('edit', self._KIND, id=slug, text='...', mode='append')}"
                ),
            )
        path = self._resolve_path(slug, must_exist=True)
        existing = path.read_text(encoding="utf-8")
        # Separate with a blank line so the new text reads as its own
        # paragraph on re-ingest.
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
        if existing and not existing.endswith("\n"):
            sep = "\n\n"
        new_content = existing.rstrip() + sep + text.rstrip() + "\n"
        _atomic_write(path, new_content)
        ref = self.ensure_ingested(slug, force=True)
        assert ref is not None
        # Unified response — name slug, block pos, block slug, and
        # line range so chained edits don't need a follow-up
        # /toc round-trip (MCP critic MAJOR-C 2026-05-02).
        last = _last_block(self.store.chunks.list_chunks_for_ref(ref.id))
        return Response(
            body=format_write_result(
                verb="appended",
                file_slug=slug,
                chunk_pos=last.ord if last else None,
                chunk_slug=last.slug if last else None,
                line_start=(last.meta or {}).get("line_start") if last else None,
                line_end=(last.meta or {}).get("line_end") if last else None,
            )
        )

    def _put_replace(
        self, slug: str, sel: _BlockSel | None, text: str | None
    ) -> Response:
        if sel is None:
            # Previously suggested put(mode='replace'), which put
            # rejects for file kinds — feeding the CRITICAL-C
            # hint triangle (MCP critic 2026-05-02).
            raise BadInput(
                "mode='replace' requires a block selector - "
                "id='slug~BLOCK' (or id='slug~L42-58' for a line range)",
                next=(
                    f"{render_verb('get', self._KIND, id=f'{slug}/toc')} to list "
                    "block slugs, then "
                    f"{render_verb('edit', self._KIND, id=f'{slug}~<block>', mode='replace', text='...')}"
                ),
            )
        if text is None:
            raise BadInput(
                "replace requires text=",
                next=(
                    f"{render_verb('edit', self._KIND, id=f'{slug}~{sel.value}', mode='replace', text='...')}"
                ),
            )
        path = self._resolve_path(slug, must_exist=True)
        blocks = self._parse_blocks(path.read_text(encoding="utf-8"))
        target = _find_block(blocks, sel)
        if target is None:
            options = self._block_miss_options(blocks, sel)
            msg = f"{self._block_noun()} {sel.value!r} not found in {slug!r}"
            if (
                sel.is_pos is False
                and len(options) > 1
                and not any(b.slug == sel.value for b in blocks)
            ):
                # The options came from prefix shorthand and the
                # query is ambiguous — tell the caller so they can
                # pick one.
                prefix_hits = _prefix_shorthand_matches(blocks, sel.value)
                if len(prefix_hits) > 1:
                    msg += (
                        f" \u2014 prefix {sel.value!r} matches "
                        f"{len(prefix_hits)} blocks; disambiguate"
                    )
            raise NotFound(
                msg,
                options=options or None,
                next=f"{render_verb('get', self._KIND, id=str(slug))}",
            )
        new_lines = text.rstrip("\n").split("\n")
        _replace_lines(path, target.line_start, target.line_end, new_lines)
        ref = self.ensure_ingested(slug, force=True)
        assert ref is not None
        # Recover (slug, pos, lines) of the post-replace block —
        # line_start survives equal/shorter splices; pos is the
        # fallback.
        fresh = self.store.chunks.list_chunks_for_ref(ref.id)
        new_block = _block_at_line(fresh, target.line_start) or _block_at_pos(
            fresh, target.pos
        )
        return Response(
            body=format_write_result(
                verb="replaced",
                file_slug=slug,
                chunk_pos=new_block.ord if new_block else target.pos,
                chunk_slug=new_block.slug if new_block else target.slug,
                line_start=(new_block.meta or {}).get("line_start")
                if new_block
                else target.line_start,
                line_end=(new_block.meta or {}).get("line_end")
                if new_block
                else target.line_start + len(new_lines) - 1,
            )
        )

    def _put_delete(self, slug: str, sel: _BlockSel | None) -> Response:
        if sel is None:
            raise BadInput(
                "delete requires a block selector - id='slug~BLOCK'",
                next=f"{render_verb('delete', self._KIND, id=f'{slug}~BLOCK')}",
            )
        path = self._resolve_path(slug, must_exist=True)
        blocks = self._parse_blocks(path.read_text(encoding="utf-8"))
        target = _find_block(blocks, sel)
        if target is None:
            options = self._block_miss_options(blocks, sel)
            raise NotFound(
                f"{self._block_noun()} {sel.value!r} not found in {slug!r}",
                options=options or None,
                next=f"{render_verb('get', self._KIND, id=str(slug))}",
            )
        deleted_pos = target.pos
        deleted_slug = target.slug
        deleted_line_start = target.line_start
        deleted_line_end = target.line_end
        _replace_lines(path, target.line_start, target.line_end, [])
        self.ensure_ingested(slug, force=True)
        return Response(
            body=format_write_result(
                verb="deleted",
                file_slug=slug,
                chunk_pos=deleted_pos,
                chunk_slug=deleted_slug,
                line_start=deleted_line_start,
                line_end=deleted_line_end,
            )
        )

    def _delete_file_call(self, slug: str, reason: str | None = None) -> str:
        """The copy-pasteable confirmed whole-file delete call for hints.

        Carries a supplied ``reason=`` so replaying the hint still
        records it on the retire's ``deleted`` event — a bare
        ``args={'confirm': …}`` hint would retire the ref with no
        reason recorded (td740049 review of gr676962).
        """
        return render_verb(
            "delete",
            self._KIND,
            id=slug,
            reason=reason.strip() if reason and reason.strip() else None,
            confirm=f"delete-file-{slug}",
        )

    def _delete_file(
        self, slug: str, *, dry_run: bool = False, reason: str | None = None
    ) -> Response:
        """Remove a whole file + its ref.

        Symmetry with ``put(mode='create')``: anything the handler
        can create via the API, it can also delete via the API
        (MCP critic MINOR-C 2026-05-02). Gated behind an explicit
        confirm string encoding the slug (see :meth:`delete`).

        The door is honest about which state it changed (gr660623):
        it retires the ref and says so, or raises having changed
        nothing — never a ``NotFound`` beside a retired ref. The
        ref resolves ``include_deleted`` so an already-retired slug
        reports ``Gone`` (a tombstone, not a typo) instead of the
        bare NotFound a racing retire used to surface as; a
        ``retire_ref`` miss after our live resolve means a
        concurrent writer beat us to it — also ``Gone``. The file
        probe goes through ``_path_for_slug`` (the same
        lossy-filename-aware lookup reads use) so get and delete
        can't disagree on whether the file is there.

        Mutation order (td661027 review of gr660623): the ref is
        retired BEFORE the file is unlinked. A retire failure then
        raises with disk untouched — the previous unlink-first order
        removed the file and only then discovered the retire lost a
        race, leaving the file gone behind a ``Gone`` error. If the
        unlink fails after a successful retire, the ref is restored
        (:meth:`Store.restore_ref` is the soft-delete inverse) so the
        caller-visible state matches the disk again — and the restore
        logs a ``restored`` ref event naming the rollback, so a
        ``reason=``'s ``deleted`` event can't read as a landed
        deletion. That audit row is supplemental: it rides its own
        transaction after the restore commits, so a failed event
        insert can't roll the restore back and re-strand the ref
        retired beside the on-disk file (td740049 review). A
        read-only-mount
        ``OSError`` is then re-raised unchanged so the verb
        decorator's EROFS→``Unsupported`` translation (gr311325) still
        applies, and only when the restore itself fails does the
        error truthfully acknowledge that the ref stayed retired
        while the file remains.

        ``dry_run=True`` answers with the preview instead — the ref
        and chunk count the confirmed call would retire — touching
        neither disk nor store. ``reason=`` is stored as the
        ``deleted`` ref event's payload reason, in the same
        transaction as the retire (the numeric-ref
        ``_record_delete_reason`` convention, gr503546). A file that
        was never ingested has no ref, so there is no event to record
        it on — the ack and preview say so rather than dropping it
        silently (td740049 review of gr676962).
        """
        path = self._path_for_slug(slug)
        ref = self.store.get_ref(kind=self._KIND, id=slug, include_deleted=True)
        if ref is not None and ref.retired_at is not None:
            raise Gone(
                f"{self._KIND} file {slug!r} is already deleted",
                next=f"{render_verb('get', self._KIND)} to list live files",
            )
        file_existed = path.exists()
        if not file_existed and ref is None:
            self._raise_file_not_found(slug)
        reason_orphaned = bool(reason and reason.strip()) and ref is None
        if dry_run:
            if ref is None:
                note = (
                    "; reason= would go unrecorded — no ref event to record it on"
                    if reason_orphaned
                    else ""
                )
                return Response(
                    body=f"would delete file {slug!r} (no ref was ingested, "
                    f"nothing retired{note})"
                )
            n = self.store.chunks.count_chunks(ref.id)
            if not file_existed:
                return Response(
                    body=f"would retire ref {ref.id} ({n} chunks) — "
                    "no file under this root"
                )
            return Response(
                body=f"would delete file {slug!r} and retire ref {ref.id} ({n} chunks)"
            )
        if ref is not None:
            try:
                with self.store.tx() as conn:
                    self.store.retire_ref(ref.id, conn=conn)
                    if reason and reason.strip():
                        self.store.append_event(
                            ref.id,
                            source="agent",
                            event="deleted",
                            payload={"reason": reason.strip()},
                            conn=conn,
                        )
            except NotFound:
                # A concurrent writer retired the ref between our
                # live resolve and the retire — report the
                # tombstone truthfully. Disk is untouched: this
                # door changed nothing (gr660623, td661027).
                raise Gone(
                    f"{self._KIND} file {slug!r} was already deleted "
                    f"(ref id={ref.id} retired concurrently)",
                    next=f"{render_verb('get', self._KIND)} to list live files",
                ) from None
        if file_existed:
            try:
                os.remove(path)
            except OSError as exc:
                if ref is None:
                    if is_readonly_fs_error(exc):
                        raise  # verb decorator: EROFS → Unsupported
                    raise Upstream(
                        f"could not remove file {slug!r}: {exc}",
                        next=f"retry {self._delete_file_call(slug, reason)}",
                    ) from exc
                try:
                    with self.store.tx() as conn:
                        restored = self.store.restore_ref(ref.id, conn=conn)
                except Exception as restore_exc:
                    # Double failure: the ref is retired, the file is
                    # still on disk, and the rollback died too. Name
                    # every mutation — the caller cannot see this
                    # state from the error kind alone.
                    raise Upstream(
                        f"could not remove file {slug!r}: {exc}. The "
                        f"{self._KIND} ref id={ref.id} retire could not be "
                        f"rolled back either: {restore_exc}. The ref is "
                        "retired while the file remains on disk — "
                        "investigate before re-deleting",
                        next=f"{render_verb('get', self._KIND, id=slug)} to "
                        "inspect the ref state",
                    ) from exc
                if restored:
                    # The 'deleted'/'retired' rows above would
                    # otherwise read as a landed deletion — the
                    # trail must show the rollback beside them
                    # (td740049 review of gr676962). The 0229
                    # trail trigger already wrote its bare
                    # ('db','restored') at the UPDATE; this row
                    # carries WHY. It is supplemental, so it rides
                    # its own transaction AFTER the committed
                    # restore: an event-insert failure must not roll
                    # the restore back and re-strand the ref retired
                    # beside the on-disk file (td740049 review).
                    try:
                        self.store.append_event(
                            ref.id,
                            source="agent",
                            event="restored",
                            payload={
                                "reason": (
                                    f"whole-file delete of {slug!r} "
                                    "rolled back — could not remove "
                                    f"the file: {exc}"
                                ),
                            },
                        )
                    except Exception:
                        log.warning(
                            "%s delete of %r: ref id=%s restored but the "
                            "'restored' audit event failed — the trail "
                            "lacks the rollback's reason",
                            self._KIND,
                            slug,
                            ref.id,
                            exc_info=True,
                        )
                if restored and not is_readonly_fs_error(exc):
                    raise Upstream(
                        f"could not remove file {slug!r}: {exc}. The "
                        f"{self._KIND} ref retire was rolled back — nothing "
                        "was deleted",
                        next=f"retry {self._delete_file_call(slug, reason)}",
                    ) from exc
                # Read-only mount (or a concurrent writer already
                # restored the ref): the retire is undone or out of
                # our hands, so re-raise the OSError unchanged — the
                # verb decorator's EROFS→Unsupported translation
                # (gr311325) applies, and any other OSError surfaces
                # as the real problem it is.
                raise
        if ref is not None and file_existed:
            ack = f"deleted file {slug!r} + retired its {self._KIND} ref id={ref.id}"
        elif ref is not None:
            ack = (
                f"retired {self._KIND} ref id={ref.id} for {slug!r} — "
                "no file under this root (foreign workspace or already gone)"
            )
        else:
            note = (
                "; reason= went unrecorded — no ref event to record it on"
                if reason_orphaned
                else ""
            )
            ack = f"deleted file {slug!r} (no ref was ingested, nothing retired{note})"
        return Response(body=ack)

    def _put_anchored(
        self,
        *,
        slug: str,
        sel: _BlockSel | None,
        op_kind: str,
        find: str | None,
        text: str | None,
        before: str,
        after: str,
        where: str | None,
        match: str,
        nth: int | None,
        dry_run: bool | str = False,
    ) -> Response:
        # ``op_kind`` is the post-translation internal name (``edit`` for
        # the wire-level ``find-replace`` mode, ``insert`` for ``insert``).
        # The agent never sees ``edit`` on this verb — surfacing it in
        # errors used to make a 7B caller correct ``mode='find-replace'``
        # to ``mode='edit'`` and re-loop on a fresh BadInput. Echo the
        # name they actually wrote. (Validation shared with
        # ``PythonHandler._put_anchored`` via ``_require_find_and_text``.)
        dry_mode = normalize_dry_run(dry_run)
        _require_find_and_text(
            op_kind=op_kind,
            kind=self._KIND,
            slug=slug,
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
            region_label=f"{slug}" if sel is None else f"{slug}~{sel.value}",
            base_line=1,
        )

        path = self._resolve_path(slug, must_exist=True)
        full = path.read_text(encoding="utf-8")

        if sel is None:
            result = apply_edit(full, op)
            new_full = result.new_buffer
        else:
            blocks = self._parse_blocks(full)
            target = _find_block(blocks, sel)
            if target is None:
                options = self._block_miss_options(blocks, sel)
                raise NotFound(
                    f"{self._block_noun()} {sel.value!r} not found in {slug!r}",
                    options=options or None,
                    next=f"{render_verb('get', self._KIND, id=str(slug))}",
                )
            op = EditOp(
                op=op.op,
                find=op.find,
                text=op.text,
                before=op.before,
                after=op.after,
                where=op.where,
                match=op.match,
                nth=op.nth,
                region_label=op.region_label,
                base_line=target.line_start,
            )
            result = apply_edit(target.text, op)
            new_block_lines = result.new_buffer.split("\n")
            new_full = _splice_lines(
                full, target.line_start, target.line_end, new_block_lines
            )

        if dry_mode is not None:
            return self._render_dry_run(
                slug=slug,
                sel=sel,
                pre=full,
                post=new_full,
                edited_spans=result.edited_spans,
                match_policy=op.match,
                mode=dry_mode,
            )

        # Validation gate: the post-edit buffer must round-trip through
        # UTF-8 (a Python str always does, but encoding-check the bytes
        # to catch surrogate escapes or lone surrogates that would
        # break other readers).
        try:
            new_full.encode("utf-8")
        except UnicodeEncodeError as exc:  # pragma: no cover — defensive
            raise BadInput(
                f"post-edit buffer failed UTF-8 encode: {exc}",
                next="check the replacement text for invalid Unicode",
            ) from exc

        _atomic_write(path, new_full)
        ref = self.ensure_ingested(slug, force=True)
        assert ref is not None

        # Unified response — first edited span's (slug, pos, lines)
        # so chained edits don't need a follow-up /toc round-trip.
        # ``[N spans]`` suffix signals when match='all' produced
        # multiple locations that may cross block boundaries.
        spans = result.edited_spans or ()
        verb = "edited" if op_kind == "edit" else "inserted"
        fresh = self.store.chunks.list_chunks_for_ref(ref.id)
        if spans:
            first_line = spans[0][0]
            last_line = spans[-1][1]
            anchor_block = _block_at_line(fresh, first_line)
        else:
            first_line = 0
            last_line = 0
            anchor_block = None
        return Response(
            body=format_write_result(
                verb=verb,
                file_slug=slug,
                chunk_pos=anchor_block.ord if anchor_block else None,
                chunk_slug=anchor_block.slug if anchor_block else None,
                line_start=first_line or None,
                line_end=last_line or None,
                span_count=len(spans),
            )
        )

    def _render_dry_run(
        self,
        *,
        slug: str,
        sel: _BlockSel | None,
        pre: str,
        post: str,
        edited_spans: tuple[tuple[int, int], ...],
        match_policy: str,
        mode: str,
    ) -> Response:
        region_label = f"{slug}~{sel.value}" if sel else slug
        try:
            n_blocks = len(self._parse_blocks(post))
            reparse_note = f"ok (would re-ingest {n_blocks} paragraph(s))"
        except Exception as exc:  # pragma: no cover — defensive
            reparse_note = f"FAILED ({exc})"
        within, outside = classify_diff_hunks(pre, post, edited_spans)
        extras = [
            ("re-parse:", reparse_note),
            ("hunks:", f"{within} within edited spans, {outside} outside"),
        ]
        header = render_dry_run_header(
            region_label=region_label,
            edited_spans=edited_spans,
            match_policy=match_policy,
            extras=extras,
        )
        if mode == "full":
            body = render_dry_run_full(
                post,
                edited_spans=edited_spans,
                region_label=region_label,
            )
        else:
            diff = format_unified_diff(pre, post, file_label=slug).rstrip("\n")
            body = diff or "(no diff - pre and post are identical)"
        return Response(body="\n".join([*header, "", body]))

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
        dry_run: bool | str = False,
        **_kw: Any,
    ) -> Response:
        """Region-edit an existing paragraph-block file.

        Same shape as :meth:`MarkdownHandler.edit`. Routes to the
        existing private helpers; ``mode='find-replace'`` is the new
        default name for the legacy ``put(mode='edit')`` path.
        """
        require_mode(spec=self.spec, verb="edit", mode=mode)
        slug, sel, _path_view = _parse_file_id(
            str(id),
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        # Gate on file existence *before* dispatching so downstream
        # hints (e.g. "_put_replace: next=get(id='slug/toc') …") never
        # echo a bogus slug produced by syntactic path-form canonicalisation
        # (``work/foo.tex`` → ``work--foo`` when PRECIS_ROOT is already
        # ``work/``). ``append`` legitimately creates-or-appends so we
        # skip the gate for it.
        self._refuse_ro(slug)
        if mode != "append":
            self._require_existing_file(slug)
        if mode == "append":
            return self._put_append(slug, text)
        if mode == "replace":
            return self._put_replace(slug, sel, text)
        op_kind = "edit" if mode == "find-replace" else mode
        return self._put_anchored(
            slug=slug,
            sel=sel,
            op_kind=op_kind,
            find=find,
            text=text,
            before=before,
            after=after,
            where=where,
            match=match,
            nth=nth,
            dry_run=dry_run,
        )

    @_translate_readonly_fs
    def delete(
        self,
        *,
        id: str | int,
        confirm: str | None = None,
        dry_run: bool = False,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Delete a paragraph / region, or the whole file.

        - Block-level (default): requires a selector in ``id``
          (``slug~SLUG`` / ``slug~Lstart-Lend``).
        - File-level: send ``args={'confirm': 'delete-file-<slug>'}`` with no
          selector. Unlinks the file under ``PRECIS_ROOT`` and
          soft-deletes the ref. The confirm string encodes the
          slug so a stray ``confirm=True`` can't delete the wrong
          file. Matches the file-level ``put(mode='create')`` so
          ``put`` and ``delete`` are symmetric (MCP critic MINOR-C
          2026-05-02). ``reason=`` is stored on the retired
          ref's ``deleted`` event — a file with no ingested ref
          has no event to record it on, and the ack says so.
        - ``dry_run=True`` previews without writing and needs no
          confirmation: a selected region names its lines, a whole
          file names the ref and chunk count the confirmed call
          would retire (gr676962).
        """
        slug, sel, _path_view = _parse_file_id(
            str(id),
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        self._refuse_ro(slug)
        if sel is not None and reason is not None:
            # reason= only has a home on the whole-file door — it lands
            # on the retired ref's 'deleted' event. A region delete
            # rewrites the file and retires nothing; accepting it here
            # would silently drop it (td740049 review of gr676962).
            # The hint replays the caller's own selector and preview
            # flag so the retry drops only reason= (td740049 review).
            retry = render_verb(
                "delete",
                self._KIND,
                id=f"{slug}~{sel.value}",
                dry_run=True if dry_run else None,
            )
            raise BadInput(
                f"reason= applies to whole-file delete on {self._KIND} — "
                "a region delete rewrites the file and retires no ref, "
                "so there is no 'deleted' event to record it on. Drop "
                "reason=.",
                next=retry,
            )
        if dry_run:
            if sel is None:
                return self._delete_file(slug, dry_run=True, reason=reason)
            path = self._resolve_path(slug, must_exist=True)
            text = path.read_text(encoding="utf-8")
            blocks = self._parse_blocks(text)
            target = _find_block(blocks, sel)
            if target is None:
                raise NotFound(
                    f"{self._block_noun()} {sel.value!r} not found in {slug!r}",
                    options=self._block_miss_options(blocks, sel) or None,
                    next=f"{render_verb('get', self._KIND, id=slug)}",
                )
            return Response(
                body=(
                    f"Would delete region {slug}~{target.slug} "
                    f"(L{target.line_start}-L{target.line_end}, "
                    f"{target.line_end - target.line_start + 1} lines)."
                )
            )
        if sel is None:
            expected_confirm = f"delete-file-{slug}"
            if confirm != expected_confirm:
                raise BadInput(
                    (
                        f"delete on {self._KIND} requires a block selector - "
                        f"id='{slug}~SLUG' - or \"confirm\": {json.dumps(expected_confirm, ensure_ascii=False, default=str)} "
                        "to remove the whole file"
                    ),
                    next=(
                        f"{render_verb('delete', self._KIND, id=f'{slug}~SLUG')} "
                        "to remove a paragraph, or "
                        f"{self._delete_file_call(slug, reason)} to remove the file"
                    ),
                )
            return self._delete_file(slug, reason=reason)
        return self._put_delete(slug, sel)

    def _resolve_pt_ref(self, id: str | int) -> tuple[str, int]:
        """Coerce an id to (slug, ref_id), ingesting the file if needed."""
        slug, sel, path_view = _parse_file_id(
            str(id),
            extensions=self._EXTENSIONS,
            views=self._SUPPORTED_VIEWS,
            aliases=self._aliases,
        )
        reject_chunk_or_path_view(
            kind=self._KIND,
            slug=slug,
            sel=sel,
            path_view=path_view,
            selector_noun="block selector",
            level_noun="file",
        )
        ref = self._require_existing_file(slug)
        return slug, ref.id

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """Add/remove tags on a paragraph-block file."""
        require_tag_ops(self._KIND, add, remove)
        slug, ref_id = self._resolve_pt_ref(id)
        n_added, n_removed = apply_tag_ops(
            self.store, self._KIND, ref_id, tags=add, untags=remove
        )
        return Response(
            body=format_link_tag_ack(
                kind=self._KIND,
                ref_label=slug,
                n_links_added=0,
                n_links_removed=0,
                n_tags_added=n_added,
                n_tags_removed=n_removed,
            )
        )

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add or remove a link from a paragraph-block file to another ref."""
        target = require_link_target(self._KIND, target)
        validate_link_mode(mode)
        slug, ref_id = self._resolve_pt_ref(id)
        n_added, n_removed, proposals = apply_link_ops(
            self.store,
            ref_id,
            link=target if mode == "add" else None,
            unlink=target if mode == "remove" else None,
            rel=rel,
            hub=getattr(self, "hub", None),
        )
        return Response(
            body=format_link_tag_ack(
                kind=self._KIND,
                ref_label=slug,
                n_links_added=n_added,
                n_links_removed=n_removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # ── ingest pipeline ────────────────────────────────────────────

    # Flag tag auto-applied to every ref under ``PRECIS_ROOT`` so the
    # LLM can scope ``search(tags=['workspace'])`` to its working
    # directory. Applied via :meth:`_apply_workspace_tag` at every
    # successful-ingest exit point.
    _WORKSPACE_FLAG: ClassVar[str] = "workspace"

    def _apply_workspace_tag(self, ref: Ref) -> None:
        """Idempotently stamp the ``workspace`` flag tag on *ref*.

        Called at the tail of :meth:`ensure_ingested`. ``add_tag``
        uses ``ON CONFLICT DO NOTHING``, so repeated calls are cheap
        and safe (one INSERT that no-ops). The tag is set with
        ``set_by='system'`` to distinguish it from agent-authored
        tags — filter queries that want only the auto-stamp can
        still find it, but audit views can identify it as
        machine-applied.
        """
        alias, _flat = self._split_alias(ref.slug or "")
        if alias is None:
            self.store.add_tag(ref.id, Tag.flag(self._WORKSPACE_FLAG), set_by="system")
            return
        # A mirrored ref scopes by ``mirror:<alias>`` instead; the mirrored
        # roots are repo-dev guidance (skills, harness memory).
        self.store.add_tag(ref.id, Tag.open(f"mirror:{alias}"), set_by="system")
        self.store.add_tag(ref.id, Tag.closed("SPACE", "repo-dev"), set_by="system")

    def _path_for_slug(self, slug: str) -> Path:
        """Slug → on-disk path, including the lossy-encoding fallback.

        ``_resolve_path`` reconstructs a path by pure string transform
        (split the slug on ``--``, rejoin with ``/``, append a probed
        extension) — it can't always invert the (lossy) path→slug
        encoding: a real filename containing a char
        ``_normalize_segment`` folds to ``-`` (a stray ``.``, a space,
        …) round-trips to a *different* literal path. When that
        reconstruction misses, consult the same disk-scan map the
        suggester/index draw from — anything an agent can see listed
        there must also resolve here (gr311326: the NotFound
        suggester's own ``options=`` listed ids that 404'd on direct
        get because this reconstruction missed).

        Shared by :meth:`ensure_ingested` and the renderers' on-disk
        checks so "is the file there?" can't disagree between ingest
        and display — ``_file_on_disk``/``_render_raw`` probing only
        the string-transform path reported an existing lossy-named
        file absent (gr659000 review).
        """
        alias, _flat = self._split_alias(slug)
        root = self._root_of(alias)
        path = self._resolve_path(slug, must_exist=False)
        if path.exists():
            return path
        slug_map, _truncated = self._list_file_slugs_on_disk()
        real_rel = slug_map.get(slug)
        if real_rel is not None:
            return (root / real_rel).resolve()
        return path

    def ensure_ingested(
        self, slug: str, *, force: bool = False, missing_ok: bool = False
    ) -> Ref | None:
        """Ingest the file for *slug* when it is newer than the stored ref.

        Returns ``None`` when nothing is readable — no file under this
        root AND no live ref. When the file is absent but a live ref
        exists, ``missing_ok`` picks the outcome:

        - ``False`` (default — reconcile semantics): the ref is retired,
          mirroring the missing file. Only callers that sweep a root
          they own (``cli/mirror_links``) should run this: the retire
          is destructive.
        - ``True`` (interactive read paths): the ref comes back as-is
          and the renderer serves its stored blocks. A file's absence
          under *this* root doesn't prove deletion — prod refs are
          written by workers whose workspaces live on other hosts, and
          ``meta['path']`` is relative to whatever root ingested them
          (gr659000: a read-only ``get`` probe soft-retired live tex
          refs whose files weren't on the probing host).
        """
        path = self._path_for_slug(slug)
        alias, _flat = self._split_alias(slug)
        root = self._root_of(alias)
        ref = self.store.get_ref(kind=self._KIND, id=slug)

        if not path.exists():
            if ref is not None:
                if missing_ok:
                    return ref
                try:
                    self.store.retire_ref(ref.id)
                except NotFound:
                    # Concurrent retire — the end state is the same.
                    pass
            return None

        st = path.stat()
        mtime_ns = st.st_mtime_ns
        meta = (ref.meta if ref is not None else {}) or {}

        if not force and ref is not None and meta.get("mtime_ns") == mtime_ns:
            self._apply_workspace_tag(ref)
            return ref

        content = path.read_text(encoding="utf-8")
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()

        if not force and ref is not None and meta.get("sha256") == sha:
            self.store.update_ref(ref.id, meta_patch={"mtime_ns": mtime_ns})
            self._apply_workspace_tag(ref)
            return ref

        pt_blocks = self._parse_blocks(content)
        title = self._derive_title(pt_blocks, fallback=slug)
        # Preserve the original extension in meta so the handler can
        # rebuild the real file path even when several extensions map
        # to the same slug shape (e.g. plaintext: .txt vs .log).
        rel = str(path.relative_to(root))
        _base, ext = self._strip_ext(rel)
        new_meta = {
            "path": rel,
            "ext": ext or self._DEFAULT_EXT,
            "mtime_ns": mtime_ns,
            "mtime_iso": datetime.datetime.fromtimestamp(
                st.st_mtime, tz=datetime.UTC
            ).isoformat(),
            "sha256": sha,
            "size": st.st_size,
        }

        inserts = to_chunk_inserts(
            pt_blocks, embedder=self.embedder, meta_for=self._block_meta
        )

        with self.store.tx() as conn:
            if ref is None:
                ref = self.store.insert_ref(
                    kind=self._KIND,
                    slug=slug,
                    title=title,
                    meta=new_meta,
                    conn=conn,
                )
            else:
                self.store.update_ref(
                    ref.id, title=title, meta_patch=new_meta, conn=conn
                )

            if inserts:
                self.store.chunks.insert_chunks(
                    ref.id, inserts, replace=True, conn=conn
                )
            else:
                # insert_chunks treats an empty batch as a no-op.
                conn.execute("DELETE FROM chunks WHERE ref_id = %s", (ref.id,))

        fresh = self.store.get_ref(kind=self._KIND, id=slug)
        if fresh is not None:
            self._apply_workspace_tag(fresh)
        return fresh

    # ── not-found helpers ──────────────────────────────────────────

    def _list_file_slugs_on_disk(self) -> tuple[dict[str, str], bool]:
        """Enumerate valid ``{slug: relpath}`` pairs under ``self.root``.

        Shared by :meth:`_render_index` (which needs both slug and
        relpath) and :meth:`_raise_file_not_found` (which needs only
        the slug list for fuzzy-match suggestions). Keeps the
        canonical "what does this handler see on disk?" answer in a
        single place so index rendering and error hinting can't
        drift apart.

        Returns ``(seen, truncated)`` — ``truncated`` mirrors
        :meth:`_walk_files`'s budget flag; a truncated walk still
        yields a valid (if partial) slug map, it just isn't the whole
        tree. The sort here is over whatever :meth:`_walk_files`
        already collected (full or truncated) — it doesn't cost an
        extra walk, so it's safe even when the budget tripped.
        """
        seen: dict[str, str] = {}
        paths, truncated = self._walk_files()
        self._collect_slugs(seen, paths, root=self.root, alias=None)
        for alias, mirror in self.mirrors.items():
            m_paths, m_truncated = self._walk_files(root=mirror.path)
            self._collect_slugs(seen, m_paths, root=mirror.path, alias=alias)
            truncated = truncated or m_truncated
        return seen, truncated

    @staticmethod
    def _collect_slugs(
        seen: dict[str, str], paths: list[Path], *, root: Path, alias: str | None
    ) -> None:
        """Add ``{slug: relpath-under-root}`` for *paths*; mirrored slugs
        carry the ``<alias>/`` prefix."""
        for path in sorted(paths):
            try:
                rel = str(path.relative_to(root))
                # ``file_slug_from_path`` strips the (one true) extension
                # itself — pre-stripping via ``_strip_ext`` and handing it
                # the already-bare base double-strips any further ``.`` in
                # the stem (e.g. ``foo.error.log`` lost ``.error``
                # entirely), producing a slug that collides with/masks
                # other files and can't resolve back (gr311326).
                slug = file_slug_from_path(rel)
            except ValueError:
                continue
            if not is_valid_file_slug(slug):
                continue
            seen[slug if alias is None else f"{alias}/{slug}"] = rel

    def _raise_file_not_found(self, slug: str) -> NotFound:
        """Raise ``NotFound`` for a missing file slug, with fuzzy-match
        suggestions drawn from actual on-disk files.

        The path-form → slug canonicalisation in
        :func:`canonicalize_path_id` is *syntactic* — it happily turns
        ``work/foo.tex`` into ``work--foo`` even when no such file
        exists under PRECIS_ROOT. Without fuzzy-match hints the agent
        sees ``work--foo not found`` and has no cue that the real
        slug is just ``foo`` (PRECIS_ROOT *is* ``work/``). This
        helper supplies that cue via :func:`nearest_slugs`.

        Two id shapes get a sharper diagnosis before the fuzzy walk:
        a universal handle (``xc<N>``, ``pa<N>``) is a wrong-door
        call, not a slug typo — ``_raise_handle_not_slug`` names the
        decoded kind and the self-identifying ``get(id=…)`` read
        (gr661900); and ``<kind>--<name>`` is the double-prefix guess,
        where '--' encodes '/' so the file that slug really addresses
        is ``<kind>/<name><ext>`` while the root-level file wants the
        bare slug.

        Never returns — always raises. Return type annotated as
        ``NotFound`` purely so ``raise self._raise_file_not_found(...)``
        passes the type checker.
        """
        parsed = handle_registry.parse(slug)
        if parsed is not None:
            raise self._raise_handle_not_slug(slug, parsed)
        slug_map, _truncated = self._list_file_slugs_on_disk()
        candidates = list(slug_map)
        suggestions = nearest_slugs(slug, candidates)
        next_hint = (
            f"{render_verb('get', self._KIND, id=suggestions[0])}"
            if suggestions
            else f"{render_verb('get', self._KIND)} to list every known file"
        )
        kind_prefix = f"{self._KIND}--"
        if slug.startswith(kind_prefix) and slug[len(kind_prefix) :]:
            # gr661900: the '<kind>--' head is a directory — '--'
            # encodes '/' — not a namespace qualifier, so
            # 'tex--outlook' addresses 'tex/outlook.tex' and the
            # double-prefix guess wants the bare slug. Name the
            # mapping explicitly: the bare form does not always land
            # inside fuzzy suggestions, and the identical call is
            # otherwise retried with the prefix re-added.
            bare = slug[len(kind_prefix) :]
            if bare in slug_map and bare not in suggestions:
                suggestions.insert(0, bare)
            next_hint = (
                f"{slug!r} addresses "
                f"{path_from_file_slug(slug, self._DEFAULT_EXT)!r} "
                f"('--' encodes '/') — a file at the workspace root is "
                f"just {bare!r}; {next_hint}"
            )
        raise NotFound(
            f"{self._KIND} file {slug!r} not found in workspace",
            options=suggestions,
            next=next_hint,
        )

    def _raise_handle_not_slug(
        self, slug: str, parsed: tuple[str, bool, int]
    ) -> BadInput:
        """The error when the missing "slug" is a universal handle.

        gr661900: a handle pasted into ``id=``/``scope=`` is a
        wrong-door call, not a slug typo — fuzzy file suggestions
        can't name the read that resolves it. ``get(id='<handle>')``
        with no ``kind=`` self-identifies through dispatch: a record
        handle routes to its own kind's ref, a chunk handle routes to
        the owning ref's ``slug~ord`` selector. Chunk handles of the
        numeric kinds with no selector grammar (``gc``/``jc``/``mb``/
        ``fb``/``ql``/``lr``) have no direct read — point at the
        owning ref instead, mirroring
        ``NumericRefHandler._coerce_id``.
        """
        from precis.handlers._numeric_ref import _no_chunk_handle_read_kinds

        h_kind, h_chunk, _h_pk = parsed
        if h_chunk and h_kind in _no_chunk_handle_read_kinds():
            recovery = (
                f"{h_kind} chunks have no handle read — they show "
                f"under the owning ref ({render_verb('get', h_kind, id='<ref>')})"
            )
        else:
            recovery = f"{render_verb('get', None, id=slug)} resolves the handle to its own kind (no kind=)"
        raise BadInput(
            f"{slug!r} is a {h_kind} {'chunk ' if h_chunk else ''}handle, "
            f"not a {self._KIND} file slug",
            next=(
                f"{recovery}; a {self._KIND} file is addressed by slug "
                "('intro', 'chapters--intro') or path "
                f"('chapters/intro{self._DEFAULT_EXT}')"
            ),
        )

    def _tombstone(self, slug: str) -> Ref | None:
        """The retired ref holding *slug*, or ``None``.

        Resolves the slug the same way every door does —
        ``Store.get_ref`` ``include_deleted=True``, which prefers a
        live claimant over a dead one — so "is this slug a
        tombstone?" answers identically in get, delete, search
        ``scope=`` and the tex ``\\input`` walker (gr660623). A
        non-``None`` return means ingest MUST NOT proceed:
        ``Store.insert_ref`` silently reclaims the slug from the
        retired owner for a NEW live ref, which would leave delete
        reporting ``Gone`` while reads serve a resurrected ref
        (td661027 review of gr660623).
        """
        tomb = self.store.get_ref(kind=self._KIND, id=slug, include_deleted=True)
        if tomb is not None and tomb.retired_at is not None:
            return tomb
        return None

    def _require_existing_file(self, slug: str) -> Ref:
        """Ingest + return a file ref, or raise a suggestions-rich NotFound.

        Wraps :meth:`ensure_ingested` so every read/write entry point
        can guard against bogus slugs with one call, without each
        site re-inventing the error shape.

        ``missing_ok=True``: a live ref whose file isn't under this
        root still resolves — reads serve the stored blocks, writes
        then fail honestly at ``_resolve_path(must_exist=True)``
        (gr659000).

        A slug whose ref is already retired raises ``Gone`` — the
        tombstone answer ``delete`` gives for the same slug —
        rather than the suggestions-rich NotFound that reads like
        a typo (gr660623: get and delete resolve the same slug).
        The tombstone probe runs BEFORE ``ensure_ingested`` (td661027
        review of gr660623): a retired ref whose file is still on
        disk (e.g. a delete whose unlink failed after the restore
        died) would otherwise be re-ingested here —
        ``Store.insert_ref`` silently reclaims the slug from the
        retired owner for a NEW live ref — so get would serve a
        fresh ref while delete on the same slug reports ``Gone``.
        """
        if self._tombstone(slug) is not None:
            raise Gone(
                f"{self._KIND} file {slug!r} is deleted",
                next=f"{render_verb('get', self._KIND)} to list live files",
            )
        ref = self.ensure_ingested(slug, missing_ok=True)
        if ref is None:
            ref = self._ref_for_record_handle(slug)
        if ref is None:
            self._raise_file_not_found(slug)
        assert ref is not None  # _raise_file_not_found never returns
        return ref

    def _stored_file_ref(self, slug: str) -> Ref:
        """Resolve *slug* to the live ref the store already holds — no ingest.

        The read-only counterpart of :meth:`_require_existing_file` for
        views that serve stored state only (``view='log'``): same
        tombstone→``Gone`` ordering, same record-handle fallback, same
        suggestions-rich NotFound — minus the ``ensure_ingested`` write
        path, which could mint a ref for an on-disk file or replace
        stored chunks on what is meant to be a pure read (review
        td782511). The NotFound's ``next:`` names the plain ``get`` that
        performs the ingest, so a never-ingested file still has a
        recovery path.
        """
        if self._tombstone(slug) is not None:
            raise Gone(
                f"{self._KIND} file {slug!r} is deleted",
                next=f"{render_verb('get', self._KIND)} to list live files",
            )
        ref = self.store.get_ref(kind=self._KIND, id=slug)
        if ref is None:
            ref = self._stored_ref_for_record_handle(slug)
        if ref is None:
            self._raise_file_not_found(slug)
        assert ref is not None  # _raise_file_not_found never returns
        return ref

    def _stored_ref_for_record_handle(self, slug: str) -> Ref | None:
        """The live ref a same-kind record handle (``tx<N>``) names, or
        ``None`` — the ingest-free half of
        :meth:`_ref_for_record_handle`."""
        parsed = handle_registry.parse(slug)
        if parsed is None or parsed[0] != self._KIND or parsed[1]:
            return None
        owning = self.store.get_ref(kind=self._KIND, id=parsed[2])
        if owning is None or owning.slug is None:
            return None
        return owning

    def _ref_for_record_handle(self, slug: str) -> Ref | None:
        """Resolve a same-kind universal record handle (``tx<N>``) to
        its ref, or ``None``.

        gr661900: dispatch normally rewrites the handle to the slug
        upstream, but a direct handler call reaches here with the bare
        handle. Resolving by ref_id mirrors
        ``resolve_live_slug_ref``'s handle acceptance so
        ``get(kind='tex', id='tx42')`` and ``search(scope='tx42')``
        work on every door. Chunk handles are NOT resolved here:
        their ``~ord`` selector was already split off upstream, so a
        served ref would silently answer the whole file instead of the
        addressed block — they fall through to the handle-aware error
        in ``_raise_file_not_found``.
        """
        owning = self._stored_ref_for_record_handle(slug)
        if owning is None:
            return None
        assert owning.slug is not None  # _stored_ref_for_record_handle filters
        return self.ensure_ingested(owning.slug, missing_ok=True)

    # ── render helpers ─────────────────────────────────────────────

    def _render_index(self) -> Response:
        seen, truncated = self._list_file_slugs_on_disk()
        if not seen:
            if truncated:
                # The budget tripped before the walk reached a single
                # matching file — an empty result here means "unknown",
                # not "confirmed empty" (mirrors dc785a20's boot-count
                # fix: never present a partial/zero tally as the whole
                # sandbox).
                return Response(
                    body=(
                        f"# 0 {self._KIND} file(s) found before the listing "
                        "walk budget was hit"
                    )
                    + _listing_truncation_notice(self._KIND, 0, FILE_WALK_BUDGET_S)
                )
            return Response(
                body=(
                    f"no {self._KIND} files in workspace\n"
                    f"create one with {render_verb('put', self._KIND, id='SLUG', text='...', mode='create')}"
                )
            )

        from precis.format import render_agent_table

        lines = [
            f"# {len(seen)} {self._KIND} file(s) in workspace",
            render_agent_table(
                [
                    {
                        "slug": slug,
                        "path": seen[slug],
                        "size": self._file_size_cell(slug, seen[slug]),
                    }
                    for slug in sorted(seen)
                ],
                schema=["slug", "path", "size"],
            ),
        ]
        body = "\n".join(lines)
        if truncated:
            body += _listing_truncation_notice(
                self._KIND, len(seen), FILE_WALK_BUDGET_S
            )
        body += render_next_section(
            [
                (f"{render_verb('get', self._KIND, id='<slug>')}", "open a file"),
                (f"{render_verb('get', self._KIND, id='<slug>/raw')}", "full source"),
                (
                    f"{render_verb('search', self._KIND, q='...', scope='<slug>')}",
                    "search inside one file",
                ),
            ]
        )
        return Response(body=body)

    def _file_size_cell(self, slug: str, rel: str) -> str:
        """``<n>kB`` for the file on disk at ≥1 kB, ``""`` below or on a
        stat miss (the listing walks real paths; a vanish between walk
        and stat is a race, not an error). ``stat()`` reads no body —
        the size is the stored length itself."""
        from precis._result_budget import size_cell

        alias, _, _sep = slug.partition("/")
        root = self.mirrors[alias].path if alias in self.mirrors else self.root
        try:
            return size_cell((root / rel).stat().st_size)
        except OSError:
            return ""

    def _file_on_disk(self, ref: Ref) -> bool:
        """True when the ref's backing file resolves under a live root.

        Uses the same slug→path resolution reads go through
        (:meth:`_path_for_slug`, lossy-filename fallback included);
        ``False`` means the file was deleted here or was ingested
        under another host's root (gr659000) — either way the stored
        blocks are what the renderers serve.
        """
        return self._path_for_slug(ref.slug or "").exists()

    def _render_overview(self, ref: Ref) -> Response:
        meta = ref.meta or {}
        n_blocks = self.store.chunks.count_chunks(ref.id)
        rel = meta.get("path", "?")
        size = meta.get("size") or "?"
        # "paragraphs" is the plaintext-native noun. Subclasses that
        # use a different block grammar (markdown = blocks, tex =
        # section-scoped blocks) override :meth:`_overview_blocks_label`
        # for the right word.
        handle = handle_registry.format_handle(self._KIND, ref.id)
        lines = [
            f"# {handle}",
            f"_{ref.title}_",
            "",
            f"path:        {rel}",
            f"{self._overview_blocks_label():<12} {n_blocks}",
            f"bytes:       {size}",
        ]
        if meta.get("mtime_iso"):
            lines.append(f"mtime:       {meta['mtime_iso']}")
        if not self._file_on_disk(ref):
            # Off-disk ref (foreign workspace or deleted file): the
            # stored blocks are being served, so say so — silently
            # presenting a stale mirror would mislead (gr659000).
            lines.append(
                "on disk:     no — serving stored blocks (file absent under this root)"
            )

        # Block-preview pane — subclasses can inject headings / TOC.
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        lines.extend(self._overview_body_extras(ref, blocks))

        body = "\n".join(lines)
        body += render_next_section(self._overview_next_hints(ref))
        return Response(body=body)

    def _overview_blocks_label(self) -> str:
        """Label for the block-count line in the overview.

        Plaintext: ``paragraphs:``. Markdown override: ``blocks:``.
        The trailing padding is handled by the f-string format spec
        in :meth:`_render_overview` so every entry aligns visually.
        """
        return "paragraphs:"

    def _overview_next_hints(self, ref: Ref) -> list[tuple[str, str]]:
        """Next: hint list for the overview response.

        ``scope=`` is a FILE SLUG here, not a handle — these kinds
        resolve search scope via ``ensure_ingested`` (path + cite_key
        lookup), so a handle like ``pl42`` raises NotFound. The ``~SLUG``
        placeholder is interpolated to the first real paragraph slug the
        overview body just printed (:meth:`_overview_body_extras`), so
        the hint is copy-pasteable rather than a template.
        """
        first_block = self.store.chunks.list_chunks_for_ref(ref.id)[:1]
        sample_selector = (
            (first_block[0].slug or first_block[0].ord) if first_block else "SLUG"
        )
        return [
            (f"{render_verb('get', self._KIND, id=f'{ref.slug}/raw')}", "full source"),
            (
                f"{render_verb('get', self._KIND, id=f'{ref.slug}~{sample_selector}')}",
                "read one paragraph by slug",
            ),
            (
                f"{render_verb('search', self._KIND, q='...', scope=str(ref.slug))}",
                "search inside this file",
            ),
        ]

    def _render_block(self, ref: Ref, sel: _BlockSel) -> Response:
        if sel.is_line_range:
            return self._render_line_range(ref, sel.line_start, sel.line_end)
        if sel.is_pos:
            try:
                pos = int(sel.value)
            except ValueError as exc:
                raise BadInput(
                    f"unparseable pos selector: {sel.value!r}",
                    next=f"{render_verb('get', self._KIND, id=f'{ref.slug}~SLUG')}",
                ) from exc
            block = self.store.chunks.get_chunk(ref.id, pos=pos)
            if block is None:
                raise NotFound(
                    f"no {self._block_noun()} at ~{pos} in {ref.slug!r}",
                    next=(
                        f"{render_verb('get', None, id=str(handle_registry.format_handle(self._KIND, ref.id)))}"
                    ),
                )
        else:
            block = self.store.chunks.get_chunk(ref.id, slug=sel.value)
            if block is None:
                # Fallback 1: unique prefix shorthand — recover from
                # ``inserted-by-probe-marker`` → full hash-suffixed
                # slug (MCP critic MINOR-C 2026-05-02).
                all_blocks = self.store.chunks.list_chunks_for_ref(ref.id)
                prefix_hits = _prefix_shorthand_matches(all_blocks, sel.value)
                if len(prefix_hits) == 1:
                    block = next(b for b in all_blocks if b.slug == prefix_hits[0])
                else:
                    # Fallback 2: difflib nearest-match hinting so a
                    # one-character typo doesn't force a /toc round-
                    # trip (MCP critic MAJOR-C 2026-05-02). Prefer
                    # ambiguous prefix matches when there are
                    # several, since those are exactly what the
                    # caller asked for.
                    candidates = [b.slug for b in all_blocks if b.slug]
                    options = prefix_hits or nearest_slugs(sel.value, candidates)
                    msg = (
                        f"no {self._block_noun()} with slug "
                        f"{sel.value!r} in {ref.slug!r}"
                    )
                    if len(prefix_hits) > 1:
                        msg += (
                            f" - prefix {sel.value!r} matches "
                            f"{len(prefix_hits)} blocks; disambiguate"
                        )
                    raise NotFound(
                        msg,
                        options=options or None,
                        next=(
                            f"{render_verb('get', None, id=str(handle_registry.format_handle(self._KIND, ref.id)))}"
                        ),
                    )
        handle = (
            handle_registry.try_format(self._KIND, block.id, chunk=True)
            or f"{ref.slug}~{block.slug or block.ord}"
        )
        head = handle_registry.chunk_head_label(
            self._KIND, block.id, block.slug or block.ord, ref.slug
        )
        record_handle = handle_registry.format_handle(self._KIND, ref.id)
        body = f"# {head}\n{block.text}"
        body += render_next_section(
            [
                (
                    f"{render_verb('get', None, id=str(record_handle))}",
                    "back to overview",
                ),
                (
                    (
                        f"{render_verb('edit', self._KIND, id=str(handle), text='...', mode='replace')}"
                    ),
                    "edit this paragraph",
                ),
                (
                    f"{render_verb('delete', self._KIND, id=str(handle))}",
                    "delete this paragraph",
                ),
            ]
        )
        return Response(body=body)

    def _render_raw(self, ref: Ref) -> Response:
        path = self._path_for_slug(ref.slug or "")
        if path.exists():
            return Response(body=path.read_text(encoding="utf-8"))
        # The file isn't under this root — either it was deleted here
        # or it was ingested on another host whose workspace isn't
        # mounted (``meta['path']`` is relative to that other root, so
        # it can't locate the file either — gr659000). The stored
        # blocks are the full ingest body: joining them on a blank
        # line reproduces the source — byte-exact when the parser's
        # chunk gaps were blank lines, within a few bytes otherwise.
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        if not blocks:
            return Response(body=f"{ref.slug}: file no longer on disk")
        return Response(
            body=(
                f"{ref.slug}: file not on disk under this root — "
                f"reconstructed from {len(blocks)} stored block(s)\n\n"
                + "\n\n".join(b.text for b in blocks)
            )
        )

    def _render_line_range(self, ref: Ref, line_start: int, line_end: int) -> Response:
        """Render every block that intersects 1-indexed
        ``[line_start, line_end]`` on disk.

        The skill advertises Track-A line-range addressing — a
        caller arriving from a stack trace, grep, or IDE should be
        able to address blocks by line directly (MCP critic MAJOR-C
        2026-05-02). Each matching block's header cites the
        canonical slug so follow-up calls can move to Track B.
        """
        all_blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        matched: list[Any] = []
        for b in all_blocks:
            meta = b.meta or {}
            b_start = meta.get("line_start")
            b_end = meta.get("line_end")
            if b_start is None or b_end is None:
                continue
            if _intersects(int(b_start), int(b_end), line_start, line_end):
                matched.append(b)
        if not matched:
            raise NotFound(
                (f"no block intersects L{line_start}-{line_end} in {ref.slug!r}"),
                next=(
                    f"{render_verb('get', None, id=str(handle_registry.format_handle(self._KIND, ref.id)))}"
                ),
            )
        pieces: list[str] = []
        for b in matched:
            meta = b.meta or {}
            b_start = int(meta.get("line_start") or 0)
            b_end = int(meta.get("line_end") or 0)
            name = b.slug or str(b.ord)
            line_str = f"L{b_start}-{b_end}" if b_end != b_start else f"L{b_start}"
            handle = (
                handle_registry.try_format(self._KIND, b.id, chunk=True)
                or f"{ref.slug}~{name}"
            )
            pieces.append(f"# {handle}  (block {b.ord}, {line_str})\n{b.text}")
        body = "\n\n".join(pieces)
        first = matched[0]
        first_name = first.slug or str(first.ord)
        body += render_next_section(
            [
                (
                    f"{render_verb('get', self._KIND, id=f'{ref.slug}~{first_name}')}",
                    "re-fetch the first matched block by slug",
                ),
                (
                    f"{render_verb('get', self._KIND, id=f'{ref.slug}/raw')}",
                    "full source",
                ),
            ]
        )
        return Response(body=body)

    # ── path resolution ────────────────────────────────────────────

    def _resolve_workspace_name_to_id(self, name: str) -> str:
        """Route a workspace-scoped ``name`` to a concrete path-form id.

        Reads the ambient workspace from ``PRECIS_WORKSPACE``, looks
        up the layout convention for this handler's kind, and returns
        the relative path (workspace subdir + name + ext) as the
        path-form id the rest of put can consume.

        Side effect: ensures the workspace dir exists on disk (lazy
        init copies templates + runs git init if needed). The first
        put in a fresh workspace pays this one-time cost.

        Raises :class:`BadInput` when there's no workspace context
        (caller passed ``name=`` but no ``PRECIS_WORKSPACE`` env) so
        the LLM gets a clear error rather than a confusing path
        resolution failure later.
        """
        from precis.utils.workspace import (
            Workspace,
            current_from_env,
            ensure_initialized,
        )
        from precis.utils.workspace_layout import is_generated, resolve

        ws_path = current_from_env()
        if not ws_path:
            raise BadInput(
                "name= requires an active workspace (PRECIS_WORKSPACE unset)",
                next=(
                    "either set PRECIS_WORKSPACE in the MCP env, or pass "
                    f"id='<explicit/path.{self._DEFAULT_EXT.lstrip('.')}>'"
                ),
            )
        # Build a Workspace stub from the env-provided path + sensible
        # defaults. The actual workspace meta (format, entrypoint) is
        # on the parent todo but the file handlers don't have access
        # to that; derive format from the kind itself.
        format = "tex" if self._KIND == "tex" else "md"
        entrypoint = "main.tex" if format == "tex" else "main.md"
        workspace = Workspace(path=ws_path, format=format, entrypoint=entrypoint)
        ensure_initialized(workspace, self.root)
        try:
            workspace_relpath = resolve(format=format, kind=self._KIND, name=name)
        except ValueError as exc:
            bare = name.rsplit("/", 1)[-1] or name
            raise BadInput(
                f"workspace layout rejected name={name!r}: {exc}",
                next=(
                    # The LLM predictably passes the sub-directory it can
                    # see the file lands in (e.g. name='tex/graphene');
                    # the layout adds that prefix itself, so the name must
                    # be the bare slug. (top prod-confusion pattern.)
                    f"pass the bare slug name={bare!r} (no '/'); the "
                    "workspace routes it under the right directory for you",
                    "names are lowercase a-z 0-9 hyphens with optional .ext",
                ),
            ) from exc
        if is_generated(workspace_relpath):
            raise BadInput(
                f"{workspace_relpath!r} is workspace-generated, not writable via put",
                next=(
                    "refs.bib regenerates from citation refs; mint "
                    "citations instead of writing the bib directly"
                ),
            )
        # Return as the path-form id (with the workspace prefix). The
        # rest of put consumes it as if the caller had passed
        # ``id='projects/x/tex/intro.tex'`` directly.
        return f"{ws_path}/{workspace_relpath}"

    def owns_existing_file(self, raw_id: str) -> bool:
        """True when ``raw_id`` addresses a file this kind owns that
        exists on disk right now — slug-form (``tex--graphene``) or
        path-form (``notes/meeting.md``, mirrored ``alias/…``).

        Pure probe: no ingest, no ref writes, no error on a malformed
        id. The dispatcher asks every live plaintext-family handler and
        pins the kind only when exactly one answers True (gr648740:
        ``get(id='tex--catalyst_landscape')`` bounced on "missing kind="
        although the slug named exactly one existing .tex file) — so a
        stem present under two extensions stays a refusal, never a
        guess.
        """
        # An explicit extension names its owner: ``notes/meeting.tex``
        # is never the markdown file ``notes/meeting.md``, even though
        # canonicalisation accepts every common prose extension.
        explicit = _EXPLICIT_EXT_RE.search(str(raw_id))
        want_ext = explicit.group(0).lower() if explicit else None
        if want_ext is not None and want_ext not in self._EXTENSIONS:
            return False
        try:
            slug, _sel, _view = _parse_file_id(
                str(raw_id),
                extensions=self._EXTENSIONS,
                views=self._SUPPORTED_VIEWS,
                aliases=self._aliases,
            )
            path = self._resolve_path(slug, must_exist=False, preferred_ext=want_ext)
        except BadInput:
            return False
        if want_ext is not None and path.suffix.lower() != want_ext:
            return False
        return path.is_file()

    def claims_file_id(self, raw_id: str) -> bool:
        """True when ``raw_id`` parses as one of this kind's file
        addresses — slug-form or path-form — whether or not a file
        exists at it. The shape-level twin of
        :meth:`owns_existing_file`: the dispatcher asks it on the
        ``missing kind=`` refusal path to tell "a file address with
        nothing there" or "a stem owned by 2+ kinds" from "not a file
        id at all" (gr661902 — a kindless ``get(id='tex--dft_methodology')``
        named a file that wasn't on disk, and the refusal never
        mentioned the file-id grammar the caller was already
        speaking)."""
        explicit = _EXPLICIT_EXT_RE.search(str(raw_id))
        want_ext = explicit.group(0).lower() if explicit else None
        if want_ext is not None and want_ext not in self._EXTENSIONS:
            return False
        try:
            slug, _sel, _view = _parse_file_id(
                str(raw_id),
                extensions=self._EXTENSIONS,
                views=self._SUPPORTED_VIEWS,
                aliases=self._aliases,
            )
        except BadInput:
            return False
        _alias, flat = self._split_alias(slug)
        return is_valid_file_slug(flat)

    def _resolve_path(
        self, slug: str, *, must_exist: bool, preferred_ext: str | None = None
    ) -> Path:
        alias, flat = self._split_alias(slug)
        root = self._root_of(alias)
        if not is_valid_file_slug(flat):
            raise BadInput(
                f"invalid {self._KIND} slug: {slug!r}",
                next="slugs are lowercase a-z 0-9 hyphens, segments split by '--'",
            )
        # Look up the already-ingested ref to know which extension to
        # use. Fresh files default to ``self._DEFAULT_EXT``; re-reads
        # honour the stored extension so opening (e.g. a .log) doesn't
        # accidentally read a .txt.
        ext = self._DEFAULT_EXT
        existing = self.store.get_ref(kind=self._KIND, id=slug)
        if existing is not None:
            ext = (existing.meta or {}).get("ext") or self._DEFAULT_EXT
        elif preferred_ext and preferred_ext in self._EXTENSIONS:
            # Caller explicitly asked for a specific extension
            # (e.g. ``put(id='./references.bib', ...)``). Honour it
            # over both on-disk probe and ``_DEFAULT_EXT``.
            ext = preferred_ext
        else:
            # On first touch with no hint, probe disk for any registered
            # extension and prefer whichever exists. Ties fall back to
            # the default.
            rel_base = path_from_file_slug(flat, ext="").rstrip(".")
            for candidate_ext in self._EXTENSIONS:
                candidate = (root / (rel_base + candidate_ext)).resolve()
                try:
                    candidate.relative_to(root)
                except ValueError:
                    continue
                if candidate.exists():
                    ext = candidate_ext
                    break
        rel = path_from_file_slug(flat, ext=ext)
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise BadInput(
                f"path traversal not allowed: {slug!r}",
                next="use simple slugs",
            ) from exc
        if must_exist and not path.exists():
            raise NotFound(
                f"{self._KIND} file {slug!r} not found on disk",
                next=(
                    f"{render_verb('put', self._KIND, id='<slug>', text='...', mode='create')}"
                ),
            )
        return path


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _BlockSel:
    """Parsed form of the ``~…`` portion of a file-kind id.

    Three variants, discriminated by the booleans:

    - ``is_pos=True``  → ``value`` is a digit string.
    - ``is_line_range=True`` → ``line_start`` / ``line_end`` are
      1-indexed inclusive; ``value`` is the raw ``L<a>-<b>`` form
      so error messages can quote the original input.
    - Both False → ``value`` is a content-derived block slug.
    """

    value: str
    is_pos: bool = False
    is_line_range: bool = False
    line_start: int = 0
    line_end: int = 0


_INT_RE = re.compile(r"^\d+$")


def _parse_file_id(
    raw: str,
    *,
    extensions: tuple[str, ...],
    views: tuple[str, ...] = (),
    aliases: frozenset[str] = frozenset(),
) -> tuple[str, _BlockSel | None, str | None]:
    """Parse a prose-file id into ``(file_slug, block_sel, view)``.

    Accepts both slug-form and path-form (the latter is advertised
    in ``precis-files-help`` and was previously silently mis-parsed —
    MCP critic CRITICAL-C, 2026-05-02)::

        slug                            — slug-form
        slug~BLOCK                      — paragraph / block by slug
        slug~N                          — block by 0-indexed pos
        slug~L42-58                     — line range (Track A)
        slug~L42                        — single line (Track A)
        slug/raw                        — view path
        notes/meeting.md                — path-form, canonicalised
        notes/meeting.md~conclusion     — path-form with selector
        notes/meeting.md/toc            — path-form with view

    ``extensions`` is the handler's ``_EXTENSIONS`` tuple; only those
    extensions trigger path-form canonicalisation so a plaintext
    handler can't mis-parse a ``.md`` id as a plaintext file path
    (and vice versa). ``views`` is the handler's ``_SUPPORTED_VIEWS`` so an
    *extensionless* slash-path (``tex/graphene``) whose tail is not a real
    view is encoded to its ``--`` slug (``tex--graphene``) rather than
    silently split into ``slug='tex', view='graphene'`` — the top plan-tick
    confusion pattern for workspace tex/markdown authoring (prod 2026-07-03).
    """
    head, sep, rest = raw.strip().partition("/")
    head = head.lower()
    if sep and head in aliases:
        # Mirrored root (``PRECIS_ROOTS``): ``<alias>/<id>`` parses the
        # rest as a root-relative id and keeps the prefix on the slug.
        # Slugs are lowercase, so ``memory/MEMORY`` names ``MEMORY.md``.
        inner, inner_sel, inner_view = _parse_file_id(
            rest, extensions=extensions, views=views
        )
        return f"{head}/{inner.lower()}", inner_sel, inner_view
    s = canonicalize_path_id(raw.strip(), extensions=extensions)
    sel: _BlockSel | None = None
    view: str | None = None

    if "/" in s:
        head, _, tail = s.partition("/")
        tail = tail.strip()
        if tail and "/" not in tail and tail in views:
            # Genuine ``slug/view`` (e.g. ``intro/toc``).
            s, view = head, tail
        else:
            # Extensionless file path (``tex/graphene``, ``a/b/c``): the tail
            # isn't a real view, so encode the whole path to its ``--`` slug
            # so it addresses the file — instead of silently mis-parsing it as
            # ``slug='tex', view='graphene'`` (the top plan-tick confusion
            # pattern for workspace tex/markdown authoring, prod 2026-07-03).
            # A trailing ``~selector`` stays out of the path encoding.
            path_part, tilde, after = s.partition("~")
            try:
                encoded: str | None = file_slug_from_path(path_part)
            except ValueError:
                encoded = None
            if encoded is not None and is_valid_file_slug(encoded):
                s = encoded + (f"~{after}" if tilde else "")
            else:
                # Unencodable — keep the legacy split so the downstream
                # resolver still raises its (now enriched) error.
                s, view = head, (tail or None)

    if "~" in s:
        slug, _, after = s.partition("~")
        after = after.strip()
        if not after:
            raise BadInput(
                f"empty block selector in {raw!r}",
                next="slug~SLUG  or  slug~N  or  slug~L42-58",
            )
        # Track A: line range / single line (~L42-58, ~L42).
        lr = parse_line_range(after, raw_id=raw)
        if lr is not None:
            sel = _BlockSel(
                value=lr.value,
                is_line_range=True,
                line_start=lr.line_start,
                line_end=lr.line_end,
            )
            return slug, sel, view
        is_pos = bool(_INT_RE.match(after))
        sel = _BlockSel(value=after, is_pos=is_pos)
        return slug, sel, view

    return s, sel, view


# Back-compat alias — historical callers use ``_parse_pt_id``. The
# new function takes an extensions tuple so subclasses (tex, markdown)
# can canonicalise against their own extensions.
def _parse_pt_id(raw: str) -> tuple[str, _BlockSel | None, str | None]:
    """Legacy signature: assumes ``.txt`` / ``.log``. Prefer
    :func:`_parse_file_id` which accepts ``extensions=``."""
    return _parse_file_id(raw, extensions=(".txt", ".log"))


def _find_block(blocks: Sequence[Any], sel: _BlockSel) -> Any | None:
    """Find a block matching ``sel`` in ``blocks``.

    Accepts any block dataclass with ``pos`` / ``slug`` / ``line_start`` /
    ``line_end`` fields (``PlaintextChunk``, ``TexChunk``,
    :class:`precis.utils.md_parse.MdChunk`) so the same helper covers
    every prose-file subclass.

    Slug resolution order (shortest-works-first for small models):

    1. Exact slug match (the durable Track-B form).
    2. Unique prefix shorthand — ``inserted-by-probe-marker`` resolves
       to ``inserted-by-probe-marker-c33c61`` when exactly one block's
       slug starts with the query followed by ``-``. Heading slugs
       (clean) and paragraph slugs (hash-suffixed) mix in the same
       file, so a 7B caller copying the clean form of a hash-suffixed
       slug used to get NotFound; prefix shorthand unblocks them
       (MCP critic MINOR-C 2026-05-02).
    3. Multiple prefix matches → ``None``, deferring to the caller's
       ``options=`` rendering (which lists every candidate).
    """
    if sel.is_line_range:
        for b in blocks:
            if _intersects(b.line_start, b.line_end, sel.line_start, sel.line_end):
                return b
        return None
    if sel.is_pos:
        try:
            target_pos = int(sel.value)
        except ValueError:
            return None
        for b in blocks:
            if b.pos == target_pos:
                return b
        return None
    # Exact slug first.
    for b in blocks:
        if b.slug == sel.value:
            return b
    # Unique prefix shorthand — anchor on ``query + '-'`` so
    # ``section-one`` doesn't accidentally match ``section-ones``
    # (the ambient ``-`` segment boundary disambiguates).
    anchor = sel.value + "-"
    prefix_matches = [b for b in blocks if b.slug and b.slug.startswith(anchor)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    return None


def _prefix_shorthand_matches(blocks: Sequence[Any], query: str) -> list[str]:
    """Every block slug for which ``query`` is a valid prefix shorthand.

    Returned in document order so the caller's ``options=`` list
    surfaces the candidates the way they appear in the file.
    """
    anchor = query + "-"
    return [b.slug for b in blocks if b.slug and b.slug.startswith(anchor)]


def _intersects(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """True iff 1-indexed inclusive spans share at least one line."""
    return a_start <= b_end and b_start <= a_end


# ── block-lookup helpers for unified write-result formatting ─────


def _last_block(blocks: Sequence[Any]) -> Any | None:
    """Highest-ord block, or ``None`` if the list is empty."""
    if not blocks:
        return None
    return max(blocks, key=lambda b: b.ord)


def _block_at_line(blocks: Sequence[Any], line: int) -> Any | None:
    """First block whose ``meta.line_start..line_end`` contains ``line``.

    Used after an atomic write to recover the (slug, pos, lines)
    tuple of the block that landed on the edited location, so the
    response can surface it without a ``/toc`` round-trip.
    """
    for b in blocks:
        meta = getattr(b, "meta", None) or {}
        start = meta.get("line_start")
        end = meta.get("line_end")
        if start is None or end is None:
            continue
        if int(start) <= line <= int(end):
            return b
    return None


def _block_at_pos(blocks: Sequence[Any], pos: int) -> Any | None:
    """Block with exact ``ord``, or ``None``."""
    for b in blocks:
        if b.ord == pos:
            return b
    return None


def _derive_title(blocks: list[PlaintextChunk], *, fallback: str) -> str:
    """Title is the first line of the first paragraph, truncated."""
    if not blocks:
        return fallback
    first_line = blocks[0].text.splitlines()[0] if blocks[0].text else ""
    first_line = first_line.strip()
    if not first_line:
        return fallback
    if len(first_line) > 80:
        return first_line[:77] + "…"
    return first_line


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".txt.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _splice_lines(
    raw: str, line_start: int, line_end: int, new_lines: list[str]
) -> str:
    """Replace 1-indexed inclusive ``[line_start, line_end]`` lines."""
    lines = raw.splitlines()
    lo = line_start - 1
    hi = line_end
    if new_lines:
        lines[lo:hi] = new_lines
    else:
        del lines[lo:hi]
        while (
            lo < len(lines)
            and lo > 0
            and not lines[lo].strip()
            and not lines[lo - 1].strip()
        ):
            del lines[lo]
    new_content = "\n".join(lines)
    if not new_content.endswith("\n"):
        new_content += "\n"
    return new_content


def _replace_lines(
    path: Path, line_start: int, line_end: int, new_lines: list[str]
) -> None:
    raw = path.read_text(encoding="utf-8")
    new_content = _splice_lines(raw, line_start, line_end, new_lines)
    _atomic_write(path, new_content)
