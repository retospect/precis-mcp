"""Skill-example drift check (gr657066 — gr657041 slice 3; gr657045 is
the instance that motivated it).

Every shipped skill teaches the seven-verb surface through worked calls
(``put(kind='memory', text=…)`` in fenced blocks and inline code). When
the verbs move — an arg renamed, a param refused, a kind losing a verb —
the example rots silently: the structural lint
(``test_skills_examples.py``) checks kind/axis pairing and python
aliases, not the call surface itself. This test is the deploy-gate half
of the gripe: it emulates the dispatcher's own argument gates against
every literal ``verb(kind='<kind>', …)`` call in every shipped skill and
fails on the calls a real dispatch would refuse.

Per call it checks, against the live ``boot`` registry:

- ``kind=`` names a registered kind — wildcard (``'*'``/``'all'``/…),
  the ``'source'`` cross-kind alias and comma-lists take the multi-kind
  path (search-only); env-gated kinds that did not boot are skipped;
- the kind's ``KindSpec`` supports the verb;
- the literal ``mode=`` on put/edit is in the spec's declared mode
  vocabulary (``_validate_mode``), except for the dispatcher-owned
  ``edit(mode='trust')`` route;
- every supplied top-level kwarg survives the strictness gate —
  ``_handler_accepted_kwargs`` plus the wrapper-defaulted set plus the
  params dispatch consumes before the gate (``reason=`` on put/edit) or
  resolves on the search pre-pass (``under=``/``uncited=``/``sort=`` …);
- every literal ``args={…}`` key is a declared ``ARGS_KEYS[verb]`` key,
  a real handler kwarg the flatten path promotes, a dispatcher-consumed
  search facet, or a documented near-miss alias the gate never sees
  (``parent``, ``title``, ``retired``, ``ring``, ``context``,
  ``trust``/``writer``).

Routing is emulated the way ``_call_handler`` does: ``get`` with
``extent=`` or an eye-view literal takes the eye path (id/view/q/ring
only), ``get`` with ``q=`` on a ``supports_find_in_ref`` kind takes the
find path (id/view/q/context only). A ``search`` carrying a literal
``view=`` skips the args-key gate — view intercepts (count/stubs/flow/
meta/…) own their extras grammar. Non-literal ``kind=``/routing values
are skipped or judged leniently — this is a linter for drift, not a
proof of correctness.

The second half — :func:`test_skill_examples_execute_on_the_live_surface`,
``nightly``-marked — is the gripe's live check: it *runs* every
fully-literal example through the real MCP surface (slim verbs +
``tools.core`` mounted on ``runtime_with_store``) and fails on what the
call *sends* that the surface refuses — TypeErrors at the verb, the
``does not accept``/``not accepted by``/``shadows``/``unknown view``/
bad-mode refusals — plus ``# rejected`` calls that silently stopped
refusing and ``# →`` output annotations on
deterministic kinds (calc). Store/environment outcomes (NotFound,
Denied, Upstream, Internal, env-gated kinds, placeholder refs) are
skipped, not failed. Broader output drift stays with the advisory
skill evals (``scripts/skill-eval``). A finding names
``<file>:<line>`` — fix the skill, or (for a deliberate
counter-example) mark the line ``# rejected`` so
``_strip_negative_lines`` drops it.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from typing import Any

import pytest

from precis.dispatch import Hub, boot
from precis.runtime import PrecisRuntime
from precis.skill_audit import (
    LIVE_DRIFT_RES as _LIVE_DRIFT_RES,
)
from precis.skill_audit import (
    NONLITERAL as _NONLITERAL,
)
from precis.skill_audit import (
    VERBS as _VERBS,
)
from precis.skill_audit import (
    call_kwargs as _kwargs,
)
from precis.skill_audit import (
    check_call as _check_call,
)
from precis.skill_audit import (
    has_placeholder as _has_placeholder,
)
from precis.skill_audit import (
    is_aspirational as _is_aspirational,
)
from precis.skill_audit import (
    iter_calls as _iter_calls,
)
from precis.skill_audit import (
    iter_calls_live as _iter_calls_live,
)
from precis.skill_audit import (
    kind_parts as _kind_parts,
)
from precis.skill_audit import (
    literal as _literal,
)
from precis.store import Store
from tests._skill_roots import skill_files


@pytest.fixture
def full_hub(store: Store) -> Iterator[Hub]:
    """The real dispatch registry (:func:`precis.dispatch.boot`) —
    kinds gated on an optional dependency that isn't installed simply
    don't register, same as production; the guard walks what's live."""
    yield boot(store=store)


def test_kind_parts_splits_comma_lists() -> None:
    """A comma-list kind (``'memory,todo'``) is a fan-out, not a
    placeholder — splitting before the single-name check keeps those
    examples checked instead of silently skipped (review td658272)."""
    assert _kind_parts("memory,todo") == ["memory", "todo"]
    assert _kind_parts(" memory , todo ") == ["memory", "todo"]
    assert _kind_parts("memory") == ["memory"]
    assert _kind_parts("*") == []
    assert _kind_parts("<kind>") is None


def test_iter_calls_live_reads_multiline_tails() -> None:
    """``# rejected``/``# →`` tails must be found when the call itself
    spans lines: the live pass reads the tail from the scan-verified end
    of the call, not from the parsed fragment's ``end_col_offset`` (which
    is relative to the re-parse and lands mid-call on multiline input —
    review td658273)."""
    text = (
        "```python\n"
        "put(kind='memory',\n"
        "    text='x')  # rejected\n"
        "put(kind='calc', text='2+2'\n"
        "    )  # → 4\n"
        "```"
    )
    calls = list(_iter_calls_live(text))
    assert [(v, neg, exp) for v, _n, _l, neg, exp in calls] == [
        ("put", True, None),
        ("put", False, "4"),
    ]


#: Tag spellings banned inside a ``search`` example's ``tags=[...]`` —
#: filter entries that can never match. gr676981: a ``PRIO:*`` write
#: translates to the ``refs.prio`` column and is stripped from the
#: stored tag set, so a positive PRIO filter matches nothing on the
#: workflow kinds that accept it. The priority browse uses
#: ``args={'sort': 'prio'}``.
_BANNED_SEARCH_TAG_FILTERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^\s*(?:!\s*)?PRIO:"),
        "PRIO: is the refs.prio column, not a stored tag — "
        "sort with args={'sort': 'prio'}, don't filter on it",
    ),
)


def _tags_list_nodes(call: ast.Call) -> Iterator[ast.AST]:
    """The element nodes of a ``tags=[...]`` literal — the top-level
    kwarg and the same key nested under ``args={...}`` (both reach the
    same filter door at dispatch)."""
    kw = _kwargs(call)
    if kw is None:
        return
    nodes = [kw["tags"]] if "tags" in kw else []
    args_node = kw.get("args")
    if isinstance(args_node, ast.Dict):
        for k, v in zip(args_node.keys, args_node.values, strict=False):
            if isinstance(k, ast.Constant) and k.value == "tags":
                nodes.append(v)
    for node in nodes:
        if isinstance(node, (ast.List, ast.Tuple)):
            yield from node.elts


def test_search_examples_never_filter_on_column_axes() -> None:
    """Banned-pattern sweep: no ``search`` example may carry a ``tags=``
    entry an agent can wait on forever (gr676981 — ``PRIO:*`` lives on
    the ``prio`` column, never as a tag row)."""
    findings: list[str] = []
    for path in skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        for verb, call, line in _iter_calls(text):
            if verb != "search":
                continue
            for elt in _tags_list_nodes(call):
                v = _literal(elt)
                if not isinstance(v, str):
                    continue
                for pat, why in _BANNED_SEARCH_TAG_FILTERS:
                    if pat.search(v):
                        findings.append(f"{path.name}:{line}: tags entry {v!r} — {why}")
    assert not findings, (
        "skill search examples filter on a tag axis nothing stores "
        f"({len(findings)} finding(s)):\n" + "\n".join(findings)
    )


def test_skill_examples_survive_the_verb_gates(full_hub: Hub) -> None:
    """Every literal ``verb(kind='K', …)`` example in a shipped skill
    must name args the live dispatcher accepts."""
    findings: list[str] = []
    for path in skill_files():
        text = path.read_text(encoding="utf-8")
        if _is_aspirational(text):
            continue
        for verb, call, line in _iter_calls(text):
            for f in _check_call(full_hub, verb, call):
                rendered = verb + ast.unparse(call)[len("_v") :]
                findings.append(f"{path.name}:{line}: {f} — `{rendered[:120]}`")
    assert not findings, (
        "skill examples drifted from the live verb surface "
        f"({len(findings)} finding(s); mark deliberate counter-examples "
        "`# rejected`):\n" + "\n".join(findings)
    )


# ── banned example shapes (gr676973) ────────────────────────────────
#
# The gate emulation above catches args a live dispatch refuses today;
# it cannot catch a *reverted skill*: a future edit that teaches a call
# shape the handlers refuse again. This registry is the pin for the
# gr676973 fix — each entry is a substring that must never reappear in
# the named skill. ``precis-edit-help`` scoped ``mode='delete'`` to
# memory/todo (file kinds refuse it — their working form is
# ``mode='find-replace', find=…, text=''``) and ``precis-delete-help``
# demoted the paper delete from ``Unsupported`` to ``BadInput`` with a
# retire path; either shape creeping back in fails here.

#: ``(skill file → banned substrings)`` — the old, refused call shapes
#: gr676973 removed, pinned against regression.
_BANNED_SKILL_STRINGS: dict[str, tuple[str, ...]] = {
    "precis-edit-help.md": (
        "edit(kind='markdown', mode='delete'",
        'edit(kind="markdown", mode="delete"',
    ),
    "precis-delete-help.md": (
        'delete(kind="paper", id="<slug>")  # raises Unsupported',
    ),
}


def test_skill_examples_banned_call_shapes() -> None:
    """The call shapes gr676973 removed from the edit/delete skills must
    not reappear: a file kind's ``edit`` has no ``mode='delete'``, and a
    paper delete is ``BadInput`` (with its retire path), never
    ``Unsupported``."""
    findings: list[str] = []
    for path in skill_files():
        needles = _BANNED_SKILL_STRINGS.get(path.name)
        if not needles:
            continue
        text = path.read_text(encoding="utf-8")
        findings.extend(
            f"{path.name}: banned shape reappeared: {needle!r}"
            for needle in needles
            if needle in text
        )
    assert not findings, "\n".join(findings)


# ---------------------------------------------------------------------------
# Live-dispatch pass (nightly)
#
# The gate emulation above approximates the dispatcher's argument rules;
# this pass *runs* every fully-literal example through the real MCP
# surface — the slim verbs for put/edit/search (the args= fold, the
# top-level promotion, the deprecation note) and the registered verb
# functions for get/delete/tag/link, mounted on ``runtime_with_store``.
# It catches the classes a signature emulator cannot see: a
# wrapper-defaulted kwarg a handler refuses (``verdict='approved'``
# landing on ``fleet.edit``), a param the handler accepts but the wire
# verb never declared (``note=`` on ``structure.link``), and an
# argument that type-checks nowhere (a TypeError before dispatch). It
# also checks ``# rejected``-marked calls still refuse and ``# →``
# output annotations on the deterministic ``calc`` surface.
#
# The slim verb's deprecated-top-level fold is *not* flagged: the
# corpus's canonical spelling is the top-level one — the fold exists
# so slim-schema clients keep working while docs lead with it.
#
# Classification is deliberately asymmetric. A call that *sends*
# something the surface refuses — an unaccepted kwarg, a shadowing
# args= key, a mode outside the vocabulary, an unknown view, a verb the
# kind doesn't take — is drift and fails. A call refused for what it
# *lacks* or *names* — a required param the shorthand citation never
# claimed to supply, a placeholder ref, a not-found handle, an
# env-gated kind or dependency (Denied/Unsupported/Upstream/Internal)
# — is environment, not drift, and is skipped.
# ---------------------------------------------------------------------------

#: Kinds whose ``# →`` annotations are literal, deterministic output —
#: compared against the first line of the live result. Other kinds'
#: arrows are prose expectations (``# → memory id=501``), not text.
_OUTPUT_CHECKED_KINDS = frozenset({"calc"})


def _result_text(result: Any) -> tuple[str, bool]:
    """``(text, is_error)`` for both verb return shapes: the rendered
    string on success, the ``CallToolResult`` on error."""
    if isinstance(result, str):
        return result, False
    content = getattr(result, "content", None) or []
    text = "\n".join(getattr(p, "text", "") for p in content)
    return text, bool(getattr(result, "isError", False))


def _expected_token(expect: str) -> str:
    """The checkable field of a ``# →`` annotation — text before the
    trailing ``(…)`` gloss (``# → sqrt(2)   (exact, not 1.4142…)``)."""
    return re.split(r"\s{2,}\(", expect)[0].strip()


def _output_matches(got_line: str, want: str) -> bool:
    """Whether the live first line honours a ``# →`` annotation — an
    exact or ``=``-suffix match, plus float rounding for shortened
    numeric annotations (``0.997495`` annotating
    ``… = 0.997494986604054``)."""
    tail = got_line.rsplit("=", 1)[-1].strip()
    if want in (got_line, tail):
        return True
    try:
        want_f = float(want)
        got_f = float(tail)
    except ValueError:
        return False
    decimals = len(want.partition(".")[2])
    if decimals and "e" not in want.lower():
        return format(got_f, f".{decimals}f") == want
    return got_f == want_f


@pytest.mark.nightly
def test_skill_examples_execute_on_the_live_surface(
    runtime_with_store: PrecisRuntime,
) -> None:
    """Run every fully-literal skill example through the real MCP
    surface and fail on the calls a live dispatch refuses for *what
    they send*: wrong arg names, refused params, invalid modes —
    plus ``# rejected`` calls that no longer
    refuse and ``# →`` output annotations that drifted (calc).

    Env-dependent outcomes are skipped, not failed: placeholder refs,
    NotFound/Denied/Upstream/Internal envelopes, env-gated kinds that
    didn't boot, and value-level refusals (``requires``/``missing``/
    ``invalid``) on shorthand citations. Too heavy for the ship gate —
    the nightly run owns it, matching the gripe's nightly-or-gate ask.
    """
    from precis.tools import TOOL_REGISTRY
    from precis.tools import core as tools_core
    from precis.tools.mcp_slim import make_slim_verb

    surface = {
        v: (
            make_slim_verb(v, TOOL_REGISTRY[v]["func"])
            if v in ("put", "edit", "search")
            else TOOL_REGISTRY[v]["func"]
        )
        for v in _VERBS
    }
    booted = set(runtime_with_store.hub.handlers)
    findings: list[str] = []
    tools_core._runtime = runtime_with_store
    try:
        for path in skill_files():
            text = path.read_text(encoding="utf-8")
            if _is_aspirational(text):
                continue
            for verb, call, line, negative, expect in _iter_calls_live(text):
                kw = _kwargs(call)
                if kw is None:
                    continue
                vals: dict[str, Any] = {}
                for name, node in kw.items():
                    v = _literal(node)
                    if v is _NONLITERAL:
                        break
                    vals[name] = v
                else:
                    if any(_has_placeholder(v) for v in vals.values()):
                        continue
                    if "args" in vals and not isinstance(vals["args"], dict):
                        continue
                    kind_val = vals.get("kind")
                    parts = _kind_parts(kind_val) if isinstance(kind_val, str) else None
                    if parts is not None and parts and not (set(parts) & booted):
                        continue  # env-gated kind that didn't boot
                    rendered = verb + ast.unparse(call)[len("_v") :]
                    loc = f"{path.name}:{line}"
                    try:
                        body, is_error = _result_text(surface[verb](**vals))
                    except Exception as exc:
                        if negative:
                            continue
                        findings.append(
                            f"{loc}: raised {type(exc).__name__} "
                            f"({str(exc)[:100]}) before dispatch — "
                            f"`{rendered[:120]}`"
                        )
                        continue
                    if negative:
                        if not is_error:
                            findings.append(
                                f"{loc}: marked negative but the live "
                                f"call succeeded — `{rendered[:120]}`"
                            )
                        continue
                    if is_error:
                        head = (body.splitlines() or [""])[0]
                        if expect is not None and parts == list(_OUTPUT_CHECKED_KINDS):
                            # A deterministic example promised a literal
                            # ``# →`` result: an error envelope — even a
                            # benign NotFound/Denied one — means the
                            # promised output was not produced (review
                            # td658273: this used to skip silently).
                            findings.append(
                                f"{loc}: promised output {expect!r} but "
                                f"the call errored — {head[:110]} — "
                                f"`{rendered[:120]}`"
                            )
                        elif any(p.search(body) for p in _LIVE_DRIFT_RES):
                            findings.append(f"{loc}: {head[:110]} — `{rendered[:120]}`")
                        continue
                    if expect is not None and parts == list(_OUTPUT_CHECKED_KINDS):
                        got = (body.splitlines() or [""])[0].strip()
                        want = _expected_token(expect)
                        if want and not _output_matches(got, want):
                            findings.append(
                                f"{loc}: output drift — expected "
                                f"{want!r}, got {got[:80]!r} — "
                                f"`{rendered[:120]}`"
                            )
    finally:
        tools_core._runtime = None
    assert not findings, (
        "skill examples drifted from the live dispatch surface "
        f"({len(findings)} finding(s)):\n" + "\n".join(findings)
    )
