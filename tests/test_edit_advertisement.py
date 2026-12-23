"""Document and execute the active Memory passage edit."""

from __future__ import annotations

import json
from pathlib import Path

from mcp_dispatch_pg import Content

from precis.runtime import PrecisRuntime
from precis.tools.core import delete as delete_tool
from precis.tools.core import edit as edit_tool

_SKILLS_DIR = Path(__file__).parent.parent / "src" / "precis" / "data" / "skills"

# ---------------------------------------------------------------------------
# Tool docstrings
# ---------------------------------------------------------------------------


def test_edit_docstring_mentions_empty_text_as_delete_idiom() -> None:
    """The ``edit`` tool docstring must advertise ``text=''`` as the
    span-delete idiom in its text param block — small models read the
    per-field prose before the allOf schema."""
    doc = edit_tool.__doc__ or ""
    assert "text=''" in doc, (
        'create {"path": "<kind>/edit"} docstring must contain the '
        "literal `text=''` so the "
        "delete idiom is discoverable from the tool signature alone"
    )


def test_edit_docstring_marks_text_as_required() -> None:
    """The text param entry must name the per-mode required coupling."""
    doc = edit_tool.__doc__ or ""
    # Accept any of the explicit phrasings the author might pick.
    assert "**Required**" in doc, (
        'create {"path": "<kind>/edit"} docstring must call out required '
        "params explicitly; "
        "small models don't infer required-ness from prose hedges"
    )


def test_edit_docstring_has_no_hedges() -> None:
    """Hedge phrases signal 'optional' to 7B models. Strike on sight."""
    doc = (edit_tool.__doc__ or "").lower()
    bad_phrases = (
        "(mode-dependent)",
        "can sometimes",
        "may return",
        "it is important",
        "please note",
    )
    offenders = [p for p in bad_phrases if p in doc]
    assert not offenders, (
        f'create {{"path": "<kind>/edit"}} docstring contains hedge '
        f"phrase(s): {offenders!r}. "
        "These signal 'optional' to small models."
    )


def test_delete_docstring_points_to_span_removal() -> None:
    doc = delete_tool.__doc__ or ""
    assert '"mode": "find-replace"' in doc and '"text": ""' in doc
    assert '"mode": "replace", "text": ""' not in doc


def test_span_removal_example_keeps_the_rest_of_the_record(
    copied_memory: PrecisRuntime, content: Content
) -> None:
    """Execute the published example with the current handle and hash."""
    guide = (_SKILLS_DIR / "precis-edit-help.md").read_text(encoding="utf-8")
    examples = [
        json.loads(line.removeprefix("create "))
        for line in guide.splitlines()
        if line.startswith("create {")
    ]
    match = next(e for e in examples if e.get("text") == "")
    assert match.pop("path") == "memory/edit"
    assert match["mode"] == "find-replace"
    assert match["expect"] == "<current hash>"
    row = content.put("memory", text=f"Before {match['find']}after")
    match.update(id=row.handle, expect=row.hash.hex())
    body, failed = copied_memory.dispatch_with_status(
        "edit", {"kind": "memory", **match}
    )
    assert not failed, body
    assert content.get(row.id, mark=None)[0].text == "Before after"
    _, failed = copied_memory.dispatch_with_status("edit", {"kind": "memory", **match})
    assert failed
    assert content.get(row.id, mark=None)[0].text == "Before after"
