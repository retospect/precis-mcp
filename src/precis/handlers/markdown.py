"""MarkdownHandler — read/write ``.md`` files under a configured root.

Thin subclass of :class:`precis.handlers.plaintext.PlaintextHandler`.
Overrides the kind-specific hooks:

- ``_KIND`` / ``_EXTENSIONS`` / ``_DEFAULT_EXT`` / ``spec`` —
  identity.
- :meth:`_parse_blocks` — drives markdown's heading / paragraph /
  code / list / table block grammar via :func:`parse_markdown`.
- :meth:`_block_meta` — stores ``kind`` (``heading`` / ``paragraph`` /
  ``code`` / ``list`` / ``table``) and ``heading_level`` per block
  so the ``/toc`` renderer can rebuild the nesting tree.
- :meth:`_derive_title` — first H1 heading, falling back to any
  heading, then to the file slug.
- :meth:`_render_view` — adds the ``/toc`` view.
- :meth:`_overview_body_extras` — shows a heading-TOC preview
  inside the overview, instead of the first-5-paragraphs default.
- :meth:`_overview_blocks_label` / :meth:`_overview_next_hints` —
  switch plaintext's ``paragraphs:`` label to ``blocks:`` and the
  hint wording to ``block`` terminology.

All the write / read / search / tag / link / ingest / address-
parsing plumbing (including Track-A line-range addressing,
path-form canonicalisation, unified write-result format, nearest-
match slug options, and the file-level ``delete`` confirm-gate)
lives in :class:`PlaintextHandler` and is inherited unchanged.
That makes every MCP-critic file-kind fix apply uniformly to
``markdown``, ``plaintext``, and ``tex`` from one source of truth.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar

from precis._result_budget import size_cell
from precis.handlers._paper_toc import build_toc, render_toc
from precis.handlers.plaintext import (
    FILE_WALK_BUDGET_S,
    PlaintextHandler,
    _listing_truncation_notice,
)
from precis.mcpd.verbcall import render_verb
from precis.protocol import KindSpec
from precis.response import Response
from precis.store import Ref
from precis.utils import handle_registry
from precis.utils.md_parse import MdChunk, block_meta, parse_markdown
from precis.utils.next_block import render_next_section


class MarkdownHandler(PlaintextHandler):
    """Slug-addressed read/write handler for ``.md`` / ``.markdown`` files."""

    spec: ClassVar[KindSpec] = KindSpec(
        kind="markdown",
        title="Markdown",
        description=(
            "Read and edit local markdown files under a configured root. "
            "Lazy re-ingest on stale mtime; block slugs are content-stable."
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
        views=("toc", "raw", "links", "log"),
        modes=("create",),
        # edit() is inherited unmodified from PlaintextHandler.
        edit_modes=("find-replace", "append", "insert", "replace"),
    )

    _KIND: ClassVar[str] = "markdown"
    _EXTENSIONS: ClassVar[tuple[str, ...]] = (".md", ".markdown")
    _DEFAULT_EXT: ClassVar[str] = ".md"
    _SUPPORTED_VIEWS: ClassVar[tuple[str, ...]] = ("toc", "raw")

    # ── parser hooks (override PlaintextHandler) ─────────────────────

    def _parse_blocks(self, content: str) -> list[MdChunk]:  # type: ignore[override]
        """Markdown block grammar: headings, paragraphs, fenced code,
        lists, tables. See :func:`precis.utils.md_parse.parse_markdown`.
        """
        return parse_markdown(content)

    def _block_meta(self, block: MdChunk) -> dict[str, Any]:  # type: ignore[override]
        """Store per-block metadata — the :func:`block_meta` helper in
        :mod:`precis.utils.md_parse` packs ``kind`` /
        ``heading_level`` / ``line_start`` / ``line_end`` /
        language-lang-when-fenced-code into a JSON-friendly dict."""
        return block_meta(block)

    def _block_noun(self) -> str:
        """``block`` instead of plaintext's ``paragraph``.

        Markdown's grammar produces headings, paragraphs, fenced
        code, lists, and tables; the generic ``block`` avoids
        mis-describing the non-paragraph kinds in error messages.
        """
        return "block"

    def _derive_title(self, blocks: Sequence[Any], *, fallback: str) -> str:
        """Title = first H1, else first heading, else the file slug.

        Overrides :meth:`PlaintextHandler._derive_title`'s default
        (first line of first paragraph) because a markdown file's
        first meaningful text is almost always a heading.
        """
        for b in blocks:
            if b.kind == "heading" and b.heading_level == 1:
                return b.text.lstrip("#").strip()
        for b in blocks:
            if b.kind == "heading":
                return b.text.lstrip("#").strip()
        return fallback

    # ── view dispatch ────────────────────────────────────────────────

    def _render_view(
        self,
        view: str,
        ref: Ref,
        *,
        slug: str,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """Render ``/toc``; delegate ``/raw``, ``view='links'`` and ``view='log'``."""
        if view == "toc":
            return self._render_toc(ref)
        return super()._render_view(view, ref, slug=slug, args=args)

    def _render_toc(self, ref: Ref) -> Response:
        """Render a hierarchical heading-TOC for this file.

        Uses the shared :func:`precis.handlers._paper_toc.build_toc`
        / :func:`render_toc` machinery (same renderer paper and
        patent overviews use) so the ``/toc`` view looks consistent
        across every slug-addressed block-bearing kind.
        """
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        if not blocks:
            return Response(body=f"{ref.slug}: no blocks indexed")
        handle = handle_registry.format_handle(self._KIND, ref.id)
        toc = build_toc(blocks)
        if not toc or not any(s.title for s in toc):
            return Response(body=f"# {handle}\n_{ref.title}_\n\nno headings")
        blocks_by_pos = {b.ord: b for b in blocks}
        body = render_toc(
            slug=ref.slug or "?",
            toc=toc,
            total_blocks=len(blocks),
            blocks_by_pos=blocks_by_pos,
            # ``render_toc`` defaults to ``kind='paper'``-shaped
            # drill-down hints (absolute ``~N..M`` ranges + a bibtex
            # view) that markdown's file-slug addressing can't
            # execute — pass our own kind + the ``md<id>`` handle
            # already computed above so the trailer advertises calls
            # that actually resolve (was: hardcoded ``kind='paper'``,
            # BadInput on every copy — see the drill-down branch in
            # ``render_toc`` for the addressing gap).
            kind=self._KIND,
            address=handle,
        )
        return Response(body=body)

    # ── overview customisation ──────────────────────────────────────

    def _overview_blocks_label(self) -> str:
        """``blocks:`` instead of plaintext's ``paragraphs:``.

        Markdown's block grammar is heterogeneous (headings,
        paragraphs, fenced code, lists, tables) so ``paragraphs:``
        would mis-label most of a typical file.
        """
        return "blocks:      "

    def _overview_body_extras(self, ref: Ref, blocks: Sequence[Any]) -> list[str]:
        """Heading-TOC preview in place of plaintext's paragraph list.

        Renders the first ten heading entries (H1s plus their nested
        H2s) with indentation, so an agent opening a fresh file can
        pick a section to drill into without fetching ``/toc``. When
        the document has more than ten headings an ellipsis line
        points at the full ``/toc`` view.
        """
        toc = build_toc(list(blocks))
        flat: list[Any] = []
        for s in toc:
            if s.title:
                flat.append(s)
            for child in s.children:
                if child.title:
                    flat.append(child)
        if not flat:
            return []
        blocks_by_pos = {b.ord: b for b in blocks}
        lines: list[str] = ["", "## Headings"]
        for entry in flat[:10]:
            indent = "  " * max(entry.level - 1, 0)
            n_bytes = sum(
                len((b.text or "").encode("utf-8"))
                for b in (
                    blocks_by_pos.get(p) for p in range(entry.start, entry.end + 1)
                )
                if b is not None
            )
            sz = size_cell(n_bytes)
            row = f"{indent}- ~{entry.start} {entry.title}"
            lines.append(f"{row} · {sz}" if sz else row)
        if len(flat) > 10:
            lines.append(f"  … and {len(flat) - 10} more (see /toc)")
        return lines

    def _overview_next_hints(self, ref: Ref) -> list[tuple[str, str]]:
        """Markdown's hint set mentions ``/toc`` and ``block`` nouns.

        Two fixes from the 2026-09 hint audit:

        - ``scope=`` resolves through :meth:`PlaintextHandler.search`
          -> ``ensure_ingested``, which treats it as the *file slug*,
          not a universal handle — the base class's
          ``scope='{handle}'`` form 404s for every file kind. Advertise
          the slug (same as :meth:`_render_index` already does).
        - The "read one block" hint used to advertise a bare
          ``~SLUG`` placeholder, but markdown's overview only ever
          prints heading positions as ``~<int ord>`` (see
          :meth:`_overview_body_extras`) — no slug is discoverable
          anywhere on the page. Anchor on the first heading's real
          position instead, so the hint is both parseable *and*
          verifiable from the response it rides on.
        """
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        toc = build_toc(list(blocks))
        first = next((s for s in toc if s.title), None)
        if first is None:
            first = next((c for s in toc for c in s.children if c.title), None)
        read_hint = (
            (
                f"{render_verb('get', 'markdown', id=f'{ref.slug}~{first.start}')}",
                f"read the {first.title!r} block",
            )
            if first is not None
            else (
                f"{render_verb('get', 'markdown', id=f'{ref.slug}~0')}",
                "read the first block",
            )
        )
        return [
            (f"{render_verb('get', 'markdown', id=f'{ref.slug}/toc')}", "full TOC"),
            (f"{render_verb('get', 'markdown', id=f'{ref.slug}/raw')}", "full source"),
            read_hint,
            (
                f"{render_verb('search', 'markdown', q='...', scope=str(ref.slug))}",
                "search inside this file",
            ),
        ]

    # ── index Next: hints — ``toc`` instead of ``raw`` ──────────────

    def _render_index(self) -> Response:
        """Same layout as plaintext's index, but the Next: hints
        mention ``/toc`` (markdown's signature view) rather than
        ``/raw``.

        Draws the slug map from the shared
        :meth:`PlaintextHandler._list_file_slugs_on_disk` (rather than
        re-walking ``self.root`` here) so the walk-budget truncation
        marker (gr345271) can't drift out of sync between the two
        ``_render_index`` overrides.
        """
        seen, truncated = self._list_file_slugs_on_disk()

        if not seen:
            if truncated:
                # See PlaintextHandler._render_index — an empty tally
                # under a tripped budget means "unknown", not
                # "confirmed empty".
                return Response(
                    body=(
                        "# 0 markdown file(s) found before the listing "
                        "walk budget was hit"
                    )
                    + _listing_truncation_notice(self._KIND, 0, FILE_WALK_BUDGET_S)
                )
            return Response(
                body=(
                    "no markdown files in workspace\n"
                    'create one with create {"path": "markdown/put", "id": "SLUG", "text": "# Title\\n...", "mode": "create"}'
                )
            )

        from precis.format import render_agent_table

        lines = [
            f"# {len(seen)} markdown file(s) in workspace",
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
                ('get {"path": "markdown/get", "id": "<slug>"}', "open a file"),
                (
                    'get {"path": "markdown/get", "id": "<slug>/toc"}',
                    "table of contents",
                ),
                (
                    'search {"t": "markdown", "q": "...", "scope": "<slug>"}',
                    "search inside one file",
                ),
            ]
        )
        return Response(body=body)
