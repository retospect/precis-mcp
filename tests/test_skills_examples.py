"""Regression tests for shipped skill examples.

These guard against the class of MCP-critic findings where a skill's
canonical example fails at runtime — the docstring is the on-ramp, so
a wrong example is a footgun for every first-time caller.

The tests are deliberately *structural* rather than literally executing
every fenced block: many examples illustrate error paths, fictional
ids, or hypothetical APIs that can't run in isolation. Instead we
read every call out of every shipped skill (the call form,
``create {"path": "memory/tag", ...}``) and check the specific
invariants the critic flagged (kind/axis pairing + python repo alias
resolution).

Adding a new invariant: extend ``_check_call`` with another matcher and a
one-line per-violation message — the existing two patterns illustrate the
shape.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from precis.cad.dsl import _ALIAS_KEYS
from precis.cad.dsl import parse as cad_dsl_parse
from precis.skill_audit import (
    call_kind as _call_kind,
)
from precis.skill_audit import (
    call_kwargs as _call_kwargs,
)
from precis.skill_audit import (
    call_members as _call_members,
)
from precis.skill_audit import (
    is_aspirational as _is_aspirational,
)
from precis.skill_audit import (
    iter_calls as _iter_calls,
)
from precis.skill_audit import (
    kind_parts as _kind_parts,
)
from precis.skill_audit import (
    strip_negative_lines as _strip_negative_lines,
)
from precis.store._tag_filter import PAPER_ACCESS_FILTERS
from precis.store.types import _KIND_ALLOWED_AXES
from tests._skill_roots import skill_files

_SKILLS_DIR = (
    Path(__file__).resolve().parent.parent / "src" / "precis" / "data" / "skills"
)

# Placeholder repo aliases used in skills that teach the *shape* of
# the python-id grammar without binding to a specific repo. ``r`` is
# the canonical "your repo" stand-in throughout precis-python-help.
_PLACEHOLDER_PYTHON_ALIASES = frozenset({"r"})

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def _iter_skill_files() -> list[Path]:
    return skill_files(recursive=False)


def _extract_python_blocks(text: str) -> list[str]:
    """Return every fenced ``python`` (or ``py``) block, body only."""
    out: list[str] = []
    pattern = re.compile(r"```(?:python|py)\n(.*?)\n```", re.DOTALL)
    for m in pattern.finditer(text):
        out.append(m.group(1))
    return out


# The tag keys of the call form: ``tags``/``untags`` on a put or edit, ``add``/
# ``remove`` on a tag. The entries are strings; a closed one is ``PREFIX:value``.
_TAG_KEYS = ("tags", "untags", "add", "remove")
_CLOSED_TAG_RE = re.compile(r"(?P<prefix>[A-Z]+):(?P<value>.+)")


def _python_calls(text: str) -> Iterator[tuple[str, dict[str, Any], int]]:
    """The calls of the text's fenced ``python`` blocks, as ``(tool,
    arguments, line)``. Calls in prose (inline code) are not read: a
    sentence may quote a refused call to say it is refused."""
    for m in re.finditer(r"```(?:python|py)\n(.*?)\n```", text, re.DOTALL):
        first = text.count("\n", 0, m.start()) + 2
        for tool, arguments, line in _iter_calls(f"```python\n{m.group(1)}\n```"):
            yield tool, arguments, first + line - 2


def _single_kind(tool: str, arguments: dict[str, Any]) -> str | None:
    """The one kind a call is about (its path's package, or ``t`` on a
    search); ``None`` for a batch, a bare search or a comma list."""
    kind = _call_kind(tool, arguments)
    parts = _kind_parts(kind) if kind is not None else None
    return parts[0] if parts is not None and len(parts) == 1 else None


def _check_kind_axis_pairing(text: str, *, file: str) -> list[str]:
    """Yield error messages when a call uses a closed prefix the kind
    isn't allowed to carry.

    Every call of the text's python blocks is read with the audit's own
    reader, ``# rejected`` lines blanked.
    """
    errors: list[str] = []
    for tool, request, line in _python_calls(text):
        for arguments in _call_members(request):
            kind = _single_kind(tool, arguments)
            allowed = _KIND_ALLOWED_AXES.get(kind) if kind is not None else None
            if allowed is None:
                continue  # the kind isn't gated — every closed prefix is fine
            flat = _call_kwargs(arguments)
            for key in _TAG_KEYS:
                entries = flat.get(key)
                for entry in entries if isinstance(entries, list) else []:
                    closed = (
                        _CLOSED_TAG_RE.fullmatch(entry)
                        if isinstance(entry, str)
                        else None
                    )
                    if closed is None:
                        continue
                    if (
                        entry in PAPER_ACCESS_FILTERS
                        and key == "tags"
                        and tool == "search"
                    ):
                        # ACCESS:open / ACCESS:arxiv are search filters, not
                        # tag axes (gr659753) — the store passes them through
                        # ahead of the axis check. Only a search's ``tags`` is
                        # exempt: ``add``/``remove``/``untags`` or a ``tag``/``put``
                        # write of them is the invalid write the test must catch.
                        continue
                    if closed["prefix"] not in allowed:
                        errors.append(
                            f"{file}:{line}: kind {kind!r} call uses "
                            f"'{closed['prefix']}:' tag but kind {kind!r} only "
                            f"accepts axes {sorted(allowed)} (entry: {entry!r})"
                        )
    return errors


# ``python`` ids look like ``alias::pkg.mod[.symbol]``. The known good
# aliases come from ``PRECIS_PYTHON_ROOTS`` config — the precis-mcp
# repo registers itself as ``precis``. If a skill references an alias
# outside this allowlist, it's almost certainly wrong (the MCP critic
# flagged exactly this for ``precis-mcp::``).
_KNOWN_PYTHON_ALIASES = {"precis"}
_PYTHON_ID_RE = re.compile(r"(?P<alias>[a-z0-9_-]+)::(?P<rest>[a-z0-9_.]+)")


def _check_python_aliases(text: str, *, file: str) -> list[str]:
    """Yield error messages when a call on the ``python`` kind carries an
    ``id`` ``X::...`` with an alias outside :data:`_KNOWN_PYTHON_ALIASES`
    that is not a documented placeholder alias.

    Placeholder aliases (``r``) are exempt — they teach the grammar
    rather than reference a real repo.
    """
    errors: list[str] = []
    members = [
        (tool, member, line)
        for tool, request, line in _python_calls(text)
        for member in _call_members(request)
    ]
    for tool, arguments, line in members:
        if _single_kind(tool, arguments) != "python":
            continue
        ident = arguments.get("id")
        found = _PYTHON_ID_RE.fullmatch(ident) if isinstance(ident, str) else None
        if found is None:
            continue
        alias = found["alias"]
        if alias in _PLACEHOLDER_PYTHON_ALIASES:
            continue
        if alias not in _KNOWN_PYTHON_ALIASES:
            errors.append(
                f"{file}:{line}: python example uses alias {alias!r} "
                f"(known aliases: {sorted(_KNOWN_PYTHON_ALIASES)}, "
                f"placeholders: {sorted(_PLACEHOLDER_PYTHON_ALIASES)}); "
                f"the precis-mcp repo is configured as 'precis'"
            )
    return errors


# ── tests ────────────────────────────────────────────────────────


def test_every_skill_kind_axis_pair_is_legal() -> None:
    """No shipped skill carries a call that pairs a closed-prefix tag with a
    kind that doesn't allow it.

    Repro of the MCP critic MAJOR-C finding: ``precis-tags`` had a ``tag`` of
    ``PRIO:high`` on a memory — runtime rejects with ``axis not allowed on
    kind 'memory'``. This test catches the same shape across every shipped
    skill.

    Aspirational skills (``status: planned`` / ``aspirational``) are
    skipped by design — they reference unregistered prefixes like
    ``DENSITY:`` and ``CONFIDENCE:`` to describe planned features,
    and the runtime already filters them from the default index.
    """
    errors: list[str] = []
    for path in _iter_skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        errors.extend(_check_kind_axis_pairing(text, file=path.name))
    assert not errors, "skill examples have illegal kind/axis pairings:\n" + "\n".join(
        errors
    )


def test_every_python_kind_example_uses_known_alias() -> None:
    """No shipped skill uses a ``python`` kind alias outside the
    canonical set (and not also a documented placeholder).

    Repro of the MCP critic MAJOR-C finding: ``precis-overview`` had
    ``id="precis-mcp::precis.cli.main"`` — runtime answered NotFound
    (only ``precis`` is configured).
    """
    errors: list[str] = []
    for path in _iter_skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        errors.extend(_check_python_aliases(text, file=path.name))
    assert not errors, "skill examples use unknown python aliases:\n" + "\n".join(
        errors
    )


def test_kind_axis_check_flags_a_closed_prefix_the_kind_refuses() -> None:
    """The matcher itself: a write of ``PRIO:`` on a memory is flagged, the
    workflow kinds carry it, a search's ``ACCESS:`` filter is not a tag, and a
    ``# rejected`` counter-example is not read."""
    text = (
        "```python\n"
        'create {"path": "memory/tag", "id": 48, "add": ["PRIO:high"]}\n'
        'create {"path": "todo/tag", "id": 48, "add": ["PRIO:high"]}\n'
        'search {"t": "paper", "q": "x", "tags": ["ACCESS:open"]}\n'
        'create {"path": "paper/tag", "id": 1, "add": ["ACCESS:open"]}\n'
        'create {"path": "memory/tag", "id": 9, "add": ["PRIO:low"]}  # rejected\n'
        "```\n"
    )
    errors = _check_kind_axis_pairing(text, file="x.md")
    assert [e.split(" call uses ")[0] for e in errors] == [
        "x.md:2: kind 'memory'",
        "x.md:5: kind 'paper'",
    ]


def test_kind_axis_check_reads_the_members_of_a_batch() -> None:
    text = (
        "```python\n"
        'create {"calls": [{"path": "todo/tag", "id": 1, "add": ["PRIO:high"]},'
        ' {"path": "memory/tag", "id": 2, "add": ["PRIO:high"]}]}\n'
        "```\n"
    )
    (error,) = _check_kind_axis_pairing(text, file="x.md")
    assert error.startswith("x.md:2: kind 'memory'")


def test_python_alias_check_flags_an_unknown_alias() -> None:
    text = (
        "```python\n"
        'get {"path": "python/get", "id": "precis-mcp::precis.cli.main"}\n'
        'get {"path": "python/get", "id": "precis::precis.cli.main"}\n'
        'get {"path": "python/get", "id": "r::pkg.mod"}\n'
        'get {"path": "memory/get", "id": "other::x"}\n'
        "```\n"
    )
    errors = _check_python_aliases(text, file="x.md")
    assert len(errors) == 1
    assert errors[0].startswith("x.md:2: python example uses alias 'precis-mcp'")
    batch = (
        '```python\nget {"calls": [{"path": "python/get", "id": "nope::a.b"}]}\n```\n'
    )
    assert len(_check_python_aliases(batch, file="x.md")) == 1


def test_negative_marker_filter_works() -> None:
    """Sanity: lines marked with ``# rejected`` / ``# raises`` / etc.
    must be excluded from the linter (they're deliberate counter-
    examples). Without this, the per-kind axis matrix in precis-tags
    would itself trip the test."""
    block = """
create {"path": "todo/tag", "id": 48, "add": ["prio:high"]}      # OK
create {"path": "memory/tag", "id": 48, "add": ["PRIO:high"]}      # rejected
"""
    cleaned = _strip_negative_lines(block)
    # Negative line dropped; good line kept.
    assert '"prio:high"' in cleaned
    assert '"PRIO:high"' not in cleaned


def test_skills_directory_exists_and_has_content() -> None:
    """Smoke test — the loader infrastructure is shared across the
    other two tests, so make sure it actually finds skills."""
    paths = _iter_skill_files()
    assert paths, f"no skill .md files found in {_SKILLS_DIR}"
    # And every skill should have at least *something* fenced.
    has_any_python = False
    for path in paths:
        if _extract_python_blocks(path.read_text(encoding="utf-8")):
            has_any_python = True
            break
    assert has_any_python, "no python-fenced examples found in any skill"
    # The reader the invariants share must find calls in them.
    assert any(list(_iter_calls(p.read_text(encoding="utf-8"))) for p in paths)


@pytest.mark.parametrize(
    "skill_name",
    [
        "precis-tags",
        "precis-overview",
    ],
)
def test_specific_critic_findings_are_fixed(skill_name: str) -> None:
    """Pin the two MAJOR-C findings as named regressions — the
    structural test above catches the class, and this one catches the
    specific instances by skill name. If a future refactor breaks the
    parser without breaking the structural test, this still fires."""
    path = _SKILLS_DIR / f"{skill_name}.md"
    assert path.exists(), f"missing skill file: {path}"
    text = path.read_text(encoding="utf-8")

    if skill_name == "precis-tags":
        # The original "Set tags" example must use a workflow kind: no call
        # on a memory may add a PRIO: tag.
        for tool, arguments, line in _iter_calls(text):
            if _single_kind(tool, arguments) == "memory":
                added = _call_kwargs(arguments).get("add") or []
                assert not [t for t in added if str(t).startswith("PRIO:")], (
                    f"precis-tags:{line}: 'Set tags' example uses a memory with PRIO:"
                )

    if skill_name == "precis-overview":
        # The python row example must not use the unknown 'precis-mcp'
        # alias. Either 'precis::' or no '::python::' identifier at all.
        assert "precis-mcp::" not in text, (
            "precis-overview python example still uses alias 'precis-mcp'"
        )


#: Backtick-quoted ``<shape>:<dims>`` inline code spans — the cad mini-DSL
#: alias set, longest-first so e.g. ``ngon`` doesn't shadow ``n``.
_CAD_CONFIG_RE = re.compile(
    rf"`((?:{'|'.join(sorted(_ALIAS_KEYS, key=len, reverse=True))}):[^`\s]+)`"
)


def test_toolpath_help_does_not_claim_nm_is_gated() -> None:
    """The `nm.enabled` `requires_setting` gate was removed (2026-09-11,
    ``precis_nm/__init__.py``) — nm is always on. An agent reading the
    toolpath skill must not be told to hunt a nonexistent setting or skip
    nm as unavailable (units-cutover prompt-surface audit, item 12)."""
    path = _SKILLS_DIR / "precis-toolpath-help.md"
    text = path.read_text(encoding="utf-8")
    assert "nm.enabled" not in text
    assert "dark, needs" not in text


# Live prod design slugs — a shipped skill must never name one, in
# python-fenced code OR prose (gr450093): an example that resolves against
# a real production design invites an agent to read/mutate live data by
# accident (precis-se-print-help's old `unicycle-mk2` examples were a
# live purchase block a reader could edit, and one whose print-group
# member count would silently read 0). Denylist, not an allowlist, because
# the fix is "never name one of these," not "only allow the ones we know
# about."
_LIVE_DESIGN_SLUGS = frozenset({"unicycle-mk2", "boxel-3nm", "unicycle-printed-v1"})


def test_no_skill_names_a_live_prod_design_slug() -> None:
    """No shipped skill's full text — prose or fenced code alike — names a
    live production design slug (gr450093). Skill examples are read by
    agents that may act on what they read; a fictional id (``switch1``,
    ``my-design``, …) keeps the example inert."""
    errors: list[str] = []
    for path in _iter_skill_files():
        text = path.read_text(encoding="utf-8")
        for slug in _LIVE_DESIGN_SLUGS:
            if slug in text:
                errors.append(f"{path.name}: names live prod design slug {slug!r}")
    assert not errors, "shipped skills name live prod design slugs:\n" + "\n".join(
        errors
    )


def test_precis_overview_cad_examples_parse_under_boundary_grammar() -> None:
    """``precis-overview`` is the top-level orientation skill — the only cad
    grammar many agents ever see. Every backtick cad ``config`` example on
    its `cad` kind row must parse under boundary mode (unit-required) —
    the unitless `cyl:r3h12`/`box:w40d20h10` pair this replaced both raised
    ``UnitRequiredError`` when fed back (units-cutover prompt-surface audit,
    item 5)."""
    path = _SKILLS_DIR / "precis-overview.md"
    text = path.read_text(encoding="utf-8")
    examples = [m.group(1) for m in _CAD_CONFIG_RE.finditer(text)]
    assert examples, "expected at least one cad config example in precis-overview.md"
    for example in examples:
        cad_dsl_parse(example, require_units=True)  # must not raise
