"""Readers of call text accept the new call form and the old one (T3 / S3.7).

After the cutover a hint, a skill example or a ``next:`` line reads
``<tool> {"path": "<kind>/<verb>", ...}`` (``precis.mcpd.calls.render``).
Each reader below keeps understanding the legacy ``verb(kind=...)`` shape
until the generated codemod commit removes it from the tree.
"""

from __future__ import annotations

import pytest

from precis import tool_ledger
from precis.mcpd.calls import render
from precis.utils.skill_scope import is_write_call
from precis.workers.job_types import skill_garden as sg
from precis_web.routes import console
from precis_web.routes.eye import _linkify_more_hints, linkify_handles

# ── skill_scope.is_write_call ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        # the create-only gripe filing stays visible in read scope
        (render("create", "gripe/put", text="x"), False),
        # ... a write-shaping argument makes it a write
        (render("create", "gripe/put", text="x", id=42), True),
        (render("create", "gripe/put", text="x", link="skill:y"), True),
        (render("create", "gripe/put", text="x", tags=["t"]), True),
        (render("create", "gripe/put", text="x", prio=3), True),
        (render("create", "gripe/put", text="x", new=True), True),
        (render("create", "gripe/put", text="x", args={"observation": True}), True),
        # every other write is a write
        (render("create", "memory/put", text="x"), True),
        (render("create", "gripe/edit", id=1, text="x"), True),
        (render("create", "gripe/tag", id=1, add=["a"]), True),
        (render("create", "gripe/link", id=1, target="gripe:2"), True),
        (render("destroy", "gripe/delete", id=1), True),
        # reads
        (render("get", "gripe/get", id=1), False),
        (render("get", "memory/get", id="me1"), False),
        (render("search", None, t="gripe", q="x"), False),
        (render("get", "gripe/?"), False),
        # a write verb inside a string value is not a write
        (
            render("get", "memory/get", id="me1", q='create {"path": "memory/put"}'),
            False,
        ),
        (render("search", None, q='destroy {"path": "memory/delete", "id": 1}'), False),
        # an unjudgeable create or destroy fails closed
        ('create {"path": "memory/put", "text": ', True),
        (render("create", "not a path", text="x"), True),
        (render("destroy", "memory/put", id=1), True),
        # the legacy form
        ('create {"path": "gripe/put", "text": "x"}', False),
        ('create {"path": "gripe/put", "id": 42, "text": "x"}', True),
        ('create {"path": "memory/put", "text": "x"}', True),
        ('get {"path": "gripe/get", "id": 1}', False),
    ],
)
def test_is_write_call_both_forms(call: str, expected: bool) -> None:
    assert is_write_call(call) is expected


def test_is_write_call_text_with_both_forms() -> None:
    """Hint text can carry a new-form read next to a legacy write."""
    read = render("get", "memory/get", id="me1")
    assert (
        is_write_call(f'{read}, then create {{"path": "memory/put", "text": "x"}}')
        is True
    )
    assert is_write_call(f"{read}, then {render('create', 'memory/put', text='x')}")


# ── tool_ledger.next_call_summary ───────────────────────────────────────


def _next(call: str) -> str:
    return f"[error:BadInput] nope\n  next: {call}"


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (render("search", None, t="paper", q="x"), (True, "search", "paper")),
        (render("search", None, q="x"), (True, "search", None)),
        (render("create", "gripe/put", text="x"), (True, "put", "gripe")),
        (render("create", "paper/edit", id="pa1"), (True, "edit", "paper")),
        (render("create", "memory/tag", id="me1", add=["a"]), (True, "tag", "memory")),
        (render("destroy", "memory/delete", id="me1"), (True, "delete", "memory")),
        (render("get", "paper/get", id="pa1"), (True, "get", "paper")),
        # the skill doc pointer is documentation, not a retry
        (render("get", "skill/get", id="precis-search-help"), (False, None, None)),
        # a call the wire adapter cannot read is not concrete
        (render("create", "memory/get", id="me1"), (False, None, None)),
        # prose around a call is not a call line
        (
            f"if a skill showed this, file a gripe: {render('create', 'gripe/put')}",
            (False, None, None),
        ),
        # legacy form
        ('search {"t": "paper", "q": "x"}', (True, "search", "paper")),
        ('get {"path": "skill/get", "id": "precis-search-help"}', (False, None, None)),
    ],
)
def test_next_call_summary_both_forms(
    call: str, expected: tuple[bool, str | None, str | None]
) -> None:
    assert tool_ledger.next_call_summary(_next(call)) == expected


def test_next_call_summary_first_concrete_line_wins() -> None:
    body = (
        "[error:BadInput] nope\n"
        f"  next: {render('get', 'skill/get', id='precis-search-help')}\n"
        f"  next: {render('search', None, t='paper', q='x')}\n"
        '  next: create {"path": "memory/put", "text": "x"}'
    )
    assert tool_ledger.next_call_summary(body) == (True, "search", "paper")


# ── skill_garden example calls ──────────────────────────────────────────


def test_example_call_finds_new_form_in_backticks() -> None:
    call = render("get", "skill/get", id="precis-gripe-help")
    assert sg._example_call(f"never do x, as in `{call}`.") == call
    search = render("search", None, t="memory", q="x")
    assert sg._example_call(f"see `{search}`") == search


def test_example_call_requires_a_named_kind_and_a_code_span() -> None:
    assert sg._example_call(f"see {render('get', 'skill/get', id='x')} plain") is None
    assert sg._example_call(f"see `{render('search', None, q='x')}`") is None
    assert sg._example_call(f"see `{render('create', 'gripe/put', text='x')}`") is None


def test_example_call_takes_the_earlier_of_the_two_forms() -> None:
    new = render("get", "skill/get", id="a")
    assert sg._example_call(
        f'`get {{"path": "memory/get", "id": "me1"}}` then `{new}`'
    ) == ('get {"path": "memory/get", "id": "me1"}')
    assert (
        sg._example_call(f'`{new}` then `get {{"path": "memory/get", "id": "me1"}}`')
        == new
    )


def test_run_example_judges_new_form_like_old() -> None:
    assert "replay list" in sg._run_example(render("get", "paper/get", id="10.1/x"))
    assert "replay list" in sg._run_example(render("search", None, t="paper", q="x"))
    assert "not a read-only verb" in sg._run_example(
        render("create", "memory/put", text="x")
    ) or "unparseable" in sg._run_example(render("create", "memory/put", text="x"))
    assert sg._run_example("get {not json").startswith("unparseable:")
    # a key outside the flat read list is refused, as with the old form
    refused = sg._run_example(
        render("get", "memory/get", id="me1", args={"batch": True})
    )
    assert "not on the read-only replay list" in refused
    # no store: a replayable call stops at the missing store, after the checks
    ok = sg._run_example(render("get", "memory/get", id="me1", page_size=3))
    assert ok.startswith("skipped: no store")


def test_parse_example_lifts_flat_read_keys_out_of_args() -> None:
    verb, kwargs = sg._parse_example(
        render("get", "memory/get", id="me1", page_size=3, tags=["t"])
    )
    assert verb == "get"
    assert kwargs == {"kind": "memory", "id": "me1", "page_size": 3, "tags": ["t"]}
    assert sg._replay_refusal(kwargs) is None
    verb, kwargs = sg._parse_example(render("search", None, t="memory", q="x"))
    assert (verb, kwargs) == ("search", {"kind": "memory", "q": "x"})


# ── eye overflow hint ───────────────────────────────────────────────────


def _overflow_line(call: str) -> str:
    return f"  … +2 more · {call}"


def test_eye_more_hint_links_the_new_form() -> None:
    call = render("get", "todo/get", id="td5", extent="fisheye+1hop", q="serves & more")
    body = linkify_handles(_overflow_line(call))
    out = _linkify_more_hints(body)
    href = "/eye/td5?extent=fisheye%2B1hop&q=serves%20%26%20more"
    assert (
        f'<a class="eye-handle text-info underline" href="{href}">… +2 more</a>' in out
    )
    assert "&quot;path&quot;" not in out  # the call text is consumed, as before
    assert "get {" not in out


def test_eye_more_hint_keeps_text_after_the_call() -> None:
    call = render("get", "todo/get", id="td5", extent="fisheye+1hop", q="serves")
    tail = render("search", None, t="memory", q="<terms>")
    body = linkify_handles(f"  … +2 more · {call} · or {tail}\nnext line")
    out = _linkify_more_hints(body)
    assert "… +2 more</a> · or search {" in out
    assert out.endswith("\nnext line")


def test_eye_more_hint_links_the_old_form_still() -> None:
    body = linkify_handles(
        '  … +2 more · get {"path": "todo/get", "id": "td5", "extent": "fisheye+1hop", "q": "serves"}'
    )
    out = _linkify_more_hints(body)
    assert 'href="/eye/td5?extent=fisheye%2B1hop&q=serves">… +2 more</a>' in out


def test_eye_more_hint_ignores_calls_without_extent_or_id() -> None:
    ledger = render("get", "todo/get", id="td5", view="considerations")
    body = linkify_handles(_overflow_line(ledger))
    assert _linkify_more_hints(body) == body
    plain = "  … +2 more · nothing to link"
    assert _linkify_more_hints(linkify_handles(plain)) == linkify_handles(plain)


# ── console example kinds ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ('kind=tex q="x"', "tex"),
        ("q=x", None),
        (render("get", "tex/get", id="tx1"), "tex"),
        (render("search", None, t="paper", q="x"), "paper"),
        (render("search", None, q="x"), None),
        ('{"path": "calc/eval", "q": "1+1"}', "calc"),
        ('{"t": "memory", "q": "x"}', "memory"),
        ('{"path": "bad path"}', None),
    ],
)
def test_example_kind_both_forms(args: str, expected: str | None) -> None:
    assert console._example_kind(args) == expected
