"""Genre scaffold skills (root styles) and the scene-break separator.

gr690510: the ``patent`` / ``paper-research`` / ``paper-review`` root
scaffold skills and the ``scene-break`` separator style ship as skill
files; the scaffold surfaces in the planner prompt through the
``doc-scaffold`` module (``meta.workspace.doc_type`` → scaffold skill);
the separator renders as a centered break glyph — no ToC entry, no
consumed section number — in both document exporters.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.handlers.draft import DraftHandler
from precis.store._draft_ops import DraftChunk
from precis.utils.prompt import AssemblyContext
from precis.utils.prompt import predicates as P
from precis.utils.workspace import Workspace


def _ctx(store, ref_id: int = 0) -> AssemblyContext:
    return AssemblyContext(store=store, ref_id=ref_id, model="opus")


def _tick(hub: Hub, doc_type: str | None) -> int:
    """A todo stamped with a workspace of the given genre (None → plain)."""
    run = hub.live_store.insert_ref(kind="todo", slug=None, title="tick")
    if doc_type is not None:
        ws = Workspace(
            path="projects/x", format="tex", entrypoint="main.tex", doc_type=doc_type
        )
        hub.live_store.stamp_ref_meta(run.id, {"workspace": ws.to_meta()})
    return run.id


# ── doc_type → scaffold skill slug ────────────────────────────────────


def test_scaffold_skill_slug_maps_genres_to_shipped_roots() -> None:
    from precis.draft.scaffolds import scaffold_skill_slug

    # identity: the slug equals the doc_type
    assert scaffold_skill_slug("patent") == "patent"
    assert scaffold_skill_slug("paper-review") == "paper-review"
    # renamed pairs: the shipped picker values predate the skill slugs
    assert scaffold_skill_slug("paper") == "paper-research"
    assert scaffold_skill_slug("review") == "paper-review"
    # genres with no shipped scaffold skill surface nothing
    assert scaffold_skill_slug("report") is None
    assert scaffold_skill_slug("proposal") is None
    assert scaffold_skill_slug("") is None


# ── predicate + prompt module ─────────────────────────────────────────


def test_has_doc_scaffold_predicate(hub: Hub) -> None:
    assert P.has_doc_scaffold(_ctx(hub.live_store, _tick(hub, "paper-review"))) is True
    assert P.has_doc_scaffold(_ctx(hub.live_store, _tick(hub, "patent"))) is True
    assert P.has_doc_scaffold(_ctx(hub.live_store, _tick(hub, "paper"))) is True
    assert P.has_doc_scaffold(_ctx(hub.live_store, _tick(hub, "report"))) is False
    assert P.has_doc_scaffold(_ctx(hub.live_store, _tick(hub, None))) is False


def test_doc_scaffold_module_injects_review_root_body(hub: Hub) -> None:
    from precis.workers.planner_prompt import _m_doc_scaffold

    run = _tick(hub, "paper-review")
    block = _m_doc_scaffold(_ctx(hub.live_store, run))
    assert "## Document scaffold — paper-review" in block
    # the real shipped body, not the missing-skill pointer
    assert "thematic decomposition" in block
    assert "NOx-to-NH" in block  # the worked example
    assert "load it with" not in block


def test_doc_scaffold_module_injects_patent_root_body(hub: Hub) -> None:
    from precis.workers.planner_prompt import _m_doc_scaffold

    run = _tick(hub, "patent")
    block = _m_doc_scaffold(_ctx(hub.live_store, run))
    assert "## Document scaffold — patent" in block
    assert "utility patent application" in block


def test_doc_scaffold_module_empty_without_a_scaffold(hub: Hub) -> None:
    from precis.workers.planner_prompt import _m_doc_scaffold

    assert _m_doc_scaffold(_ctx(hub.live_store, _tick(hub, "report"))) == ""
    assert _m_doc_scaffold(_ctx(hub.live_store, _tick(hub, None))) == ""


def test_doc_scaffold_block_in_full_prompt(hub: Hub) -> None:
    from precis.workers.planner_prompt import build_planner_prompts

    run = _tick(hub, "paper-review")
    prompts = build_planner_prompts(hub.live_store, ref_id=run, model="opus")
    assert "Document scaffold — paper-review" in prompts.user


# ── the scene-break separator ─────────────────────────────────────────


def test_separator_heading_skips_xref_number() -> None:
    """A scene-break heading consumes no section number: the pre-pass
    skips it, so the section after the break keeps the count it would
    have had without the break."""
    from types import SimpleNamespace as C

    from precis.export import latex, walker

    chunks = [
        C(dc="dc1", chunk_kind="heading", depth=0, text="T"),
        C(dc="dc2", chunk_kind="heading", depth=1, text="Chapter 1"),
        C(
            dc="dc3",
            chunk_kind="heading",
            depth=1,
            text="",
            meta={"style": "scene-break"},
        ),
        C(dc="dc4", chunk_kind="paragraph", depth=2, text="After the break."),
        C(dc="dc5", chunk_kind="heading", depth=1, text="Chapter 2"),
    ]
    nums = walker.number_xrefs(chunks, "T", equation_of=latex._standalone_equation)
    assert nums.numbered_headings == {"dc2", "dc5"}
    assert nums.labels["dc5"] == ("Section", "2")  # no step at the break
    assert "dc3" not in nums.labels and "dc3" not in nums.names


def _book_draft(
    hub: Hub, draft: DraftHandler
) -> tuple[Any, DraftChunk, DraftChunk, DraftChunk]:
    """A draft titled 'Night Harvest' with two chapters and a styled
    scene-break heading between them. Returns (ref, ch1, brk, ch2)."""
    proj = hub.live_store.insert_ref(kind="todo", slug=None, title="P").id
    draft.put(id="bk", title="Night Harvest", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="bk")
    assert ref is not None
    title = hub.live_store.drafts.reading_order(ref.id)[0]
    draft.put(
        id="bk",
        chunk_kind="heading",
        text="Chapter 1",
        at={"after": "¶" + title.handle},
    )
    ch1 = hub.live_store.drafts.reading_order(ref.id)[-1]
    draft.put(
        id="bk",
        chunk_kind="paragraph",
        text="Opening passage.",
        at={"into": "¶" + ch1.handle, "last": True},
    )
    draft.put(
        id="bk",
        chunk_kind="heading",
        text="",
        meta={"style": "scene-break"},
        at={"last": True},
    )
    brk = hub.live_store.drafts.reading_order(ref.id)[-1]
    draft.put(id="bk", chunk_kind="heading", text="Chapter 2", at={"last": True})
    ch2 = hub.live_store.drafts.reading_order(ref.id)[-1]
    return ref, ch1, brk, ch2


def test_scene_break_renders_glyph_without_toc_latex(hub: Hub) -> None:
    """The LaTeX backend renders a scene-break heading as a centered
    break glyph: no sectioning command (hence no ToC entry and no
    number) and no label of its own; the neighbouring chapters render
    as ordinary sections."""
    from precis.export import latex

    ref, ch1, brk, ch2 = _book_draft(hub, DraftHandler(hub=hub))
    body = latex.render_body(hub.live_store, ref).body
    assert "\\begin{center}* * *\\end{center}" in body
    assert "\\section{Break}" not in body
    assert "\\addcontentsline" not in body
    assert f"\\label{{chunk:{brk.dc}}}" not in body
    assert f"\\label{{chunk:{ch1.dc}}}" in body
    assert "\\section{Chapter 1}" in body
    assert "\\section{Chapter 2}" in body


def test_scene_break_renders_glyph_without_heading_docx(hub: Hub, tmp_path) -> None:
    """The docx backend renders the break as a centered plain paragraph
    — never a Heading-style paragraph (Word's ToC field sources those)
    — and the section counter does not step across it."""
    docx = pytest.importorskip("docx")

    from precis.export.docx import export_docx

    ref, _ch1, _brk, _ch2 = _book_draft(hub, DraftHandler(hub=hub))
    out = tmp_path / "bk.docx"
    export_docx(hub.live_store, ref, target_path=out)
    document = docx.Document(str(out))
    paras = document.paragraphs

    glyphs = [p for p in paras if p.text.strip() == "* * *"]
    assert len(glyphs) == 1
    assert glyphs[0].style.name == "Normal"  # no ToC entry
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    assert glyphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER  # break glyph

    headings = {p.text for p in paras if p.style.name.startswith("Heading")}
    assert "Break" not in headings
    # the break consumed no number: chapters number 1 and 2
    assert "1 Chapter 1" in headings
    assert "2 Chapter 2" in headings


# ── review-fix regressions ────────────────────────────────────────────


def test_has_doc_scaffold_reads_genre_from_bound_draft(hub: Hub) -> None:
    """The genre may be stamped on the bound draft, not the tick todo."""
    proj = hub.live_store.insert_ref(kind="todo", slug=None, title="P").id
    DraftHandler(hub=hub).put(id="rv", title="Review", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="rv")
    assert ref is not None
    ws = Workspace(
        path="projects/x", format="tex", entrypoint="main.tex", doc_type="paper-review"
    )
    hub.live_store.stamp_ref_meta(ref.id, {"workspace": ws.to_meta()})
    ctx = _ctx(hub.live_store, proj)
    assert P.has_doc_scaffold(ctx) is True
    assert ctx.extras["doc_type"] == "paper-review"


def test_review_scaffold_is_five_sections() -> None:
    from precis.draft.scaffolds import SCAFFOLDS, SECTION_STYLES

    titles = [sec[0] for sec in SCAFFOLDS["review"]]
    assert len(titles) == 5
    assert "Open Problems" not in titles
    assert all(t != "Discussion" for _, t in SECTION_STYLES["review"])


def test_titleless_scene_break_put_single_and_batch(hub: Hub) -> None:
    draft = DraftHandler(hub=hub)
    _ref, _ch1, brk, _ch2 = _book_draft(hub, draft)
    assert brk.text == ""
    draft.put(
        id="bk",
        chunks=[
            {
                "text": "",
                "chunk_kind": "heading",
                "meta": {"style": "scene-break"},
            }
        ],
    )
    # an empty heading without the separator style is still refused
    with pytest.raises(Exception, match="text"):
        draft.put(id="bk", chunk_kind="heading", text="")


def test_scene_break_absent_from_toc_and_outline(hub: Hub) -> None:
    from precis_web.smartdraft import ChunkNode, TocRow, build_outline

    ref, _ch1, brk, _ch2 = _book_draft(hub, DraftHandler(hub=hub))
    assert ref is not None
    toc = hub.live_store.drafts.draft_toc(ref.id)
    assert brk.dc not in [t.dc for t in toc]
    assert [t.title for t in toc if t.title.startswith("Chapter")] == [
        "Chapter 1",
        "Chapter 2",
    ]

    def node(i: int, dc: str, text: str, style: str = "") -> TocRow:
        n = ChunkNode(
            idx=i,
            dc=dc,
            base58=dc,
            chunk_id=i,
            depth=1,
            chunk_kind="heading",
            text=text,
            summary=text,
            keywords=[],
            style=style,
        )
        return TocRow(node=n)

    secs = build_outline([node(1, "dc1", "A"), node(2, "dc2", "", "scene-break")])
    assert [s.heading.dc for s in secs if s.heading] == ["dc1"]
