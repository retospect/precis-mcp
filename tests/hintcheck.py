"""hintcheck — shared round-trip lint for ``Next:`` trailer hints.

Every handler view that advertises follow-up calls in a ``Next:`` trailer
promises the reader that copying a hint works. These helpers turn that
promise into a test: extract every advertised call from a rendered body,
run each through the real command parser, and (for fully-concrete hints)
dispatch it against the same handler/store under test.

Conventions:

- A hint containing an angle-bracket placeholder (``<slug>``, ``<topic>``)
  is a template: it must still *parse* as a command, but is not executed.
- Only read verbs (``get``/``search``) are executed by default — a write
  hint executing against the fixture store would mutate state mid-test;
  pass ``execute_verbs`` to widen when the test wants that.
- A hint is either call form: the contract-v1 text (``get {"path":
  "memory/get", "id": "me1"}``) or the legacy ``get(kind='memory', ...)``
  shape. :func:`parse_hint` reads both into the ``(verb, kwargs)`` the
  dispatch callbacks take; a v1 call's kwargs are the handler's: ``t`` and
  the path name the kind, the wrapper renames are undone and the keys the
  handler reads from ``args`` are folded into it (``fold_call``).
- Hints are pulled from the first ``Next:`` marker onwards by default;
  pass ``whole_body=True`` for views that hand-roll hint lines elsewhere
  in the body.
- On a read-scope connection (gr512233) every extracted hint must also
  be runnable: no write calls except the text-only gripe create. The
  check reads :func:`precis.runtime.scope.current_scope` at call time,
  so a trailer test that flips the env to ``read`` gets the fence
  assertion for free — write scope is unchanged.

The invariant these tests guard lives in the
``precis.utils.next_block`` module docstring.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from precis.mcpd.calls import extract
from precis.mcpd.calls import parse as parse_call
from precis.mcpd.renames import RENAMES
from precis.tools.command_parser import parse_command
from precis.tools.mcp_slim import fold_call

# Legacy shape. One-level-nested parens is enough for every hint shape in the codebase
# (args={'page': 2} has braces, not parens; no hint nests calls).
_CALL_RE = re.compile(
    r"\b(?:get|search|put|edit|delete|tag|link)"
    r"\([^()]*(?:\([^()]*\)[^()]*)*\)"
)


def extract_hints(body: str, *, whole_body: bool = False) -> list[str]:
    """Return every advertised call snippet in ``body``'s trailer, in order."""
    if whole_body:
        text = body
    else:
        idx = body.find("Next:")
        text = body[idx:] if idx != -1 else ""
    found: list[tuple[int, str]] = [
        (span[0], text[span[0] : span[1]]) for span, *_ in extract(text)
    ]
    found += [(m.start(), m.group(0)) for m in _CALL_RE.finditer(text)]
    return [hint for _, hint in sorted(found)]


#: ``create`` verbs by the path's verb word; ``destroy`` is ``delete``
_TOOL_VERB = {"get": "get", "search": "search", "destroy": "delete"}


def parse_hint(hint: str) -> tuple[str, dict[str, Any]]:
    """``(verb, kwargs)`` of one hint, in the handler's words.

    A contract-v1 call becomes the legacy verb and the keyword arguments a
    handler takes (``kind`` included, ``args`` folded); a legacy call goes
    through the command parser. Raises when the text is neither.
    """
    try:
        tool, path, params = parse_call(hint)
    except ValueError:
        return parse_command(hint)
    if path is not None and path.endswith("?"):
        return "help", {}
    kind, _, word = (path or "").partition("/")
    verb = word if tool == "create" else _TOOL_VERB[tool]
    if tool == "search":
        kind = params.get("t") or kind
    flat = {k: v for k, v in params.items() if k not in ("path", "t")}
    nested: dict[str, Any] = {}
    for wrapper, handler_key in RENAMES.get(kind, {}).get(verb, {}).items():
        if wrapper in flat:
            value = flat.pop(wrapper)
            if handler_key.startswith("args."):
                nested[handler_key[len("args.") :]] = value
            else:
                flat[handler_key] = value
    folded = fold_call(verb, kind or None, flat).call
    if nested:
        folded["args"] = {**folded.get("args", {}), **nested}
    return verb, folded


def is_template(hint: str) -> bool:
    """True when the hint carries an angle-bracket placeholder."""
    return "<" in hint


def assert_hints_round_trip(
    body: str,
    dispatch: Callable[[str, dict[str, Any]], Any],
    *,
    whole_body: bool = False,
    expect_hints: bool = True,
    execute_verbs: Sequence[str] = ("get", "search"),
) -> list[str]:
    """Parse every hint in ``body``; execute the concrete read ones.

    ``dispatch(verb, kwargs)`` runs the call against the fixture under
    test and returns something truthy (typically the response body).
    Returns the extracted hints so callers can add view-specific asserts.
    """
    hints = extract_hints(body, whole_body=whole_body)
    if expect_hints:
        assert hints, f"no verb-call hints found in body:\n{body}"
    from precis.runtime.scope import current_scope
    from precis.utils.skill_scope import is_write_call

    if current_scope() == "read":
        leaked = [h for h in hints if is_write_call(h)]
        assert not leaked, (
            "read-scope trailer advertises write calls the connection "
            f"cannot run: {leaked}\nbody:\n{body}"
        )
    for hint in hints:
        verb, kwargs = parse_hint(hint)  # raises on a hint neither parser reads
        if is_template(hint) or verb not in execute_verbs:
            continue
        result = dispatch(verb, kwargs)
        assert result, f"advertised hint {hint!r} returned an empty result"
    return hints
