"""A retired search scope the caller may not read answers as a missing one (gr8889749).

``under=`` and ``parent=`` name a record, by handle or by number. The search
door followed a retired, replaced scope to its successor before the gate
judged anything: a credential that denies the retired record and admits its
successor listed, or counted, the successor's records through a name it may
not read, where a missing scope is refused. Hidden and absent differed.

The supplied record is read and judged as it was named; only then is its
successor resolved, and judged on its own.

Fixture and helpers: ``tests/test_core_gate_pipeline.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from precis.content import gate
from precis.errors import BadInput, PrecisError
from tests._issue_fixture import issue_registry as issue_registry
from tests.test_core_gate_pipeline import HIDDEN, _call, core

pytestmark = pytest.mark.db

__all__ = ["core"]

#: A number no record has; a handle or a digit string spelled with it names none.
MISSING = 999999999

_scopes = pytest.mark.parametrize("scope", ["under", "parent"])
_forms = pytest.mark.parametrize("form", ["handle", "id", "digits"])
_counts = pytest.mark.parametrize("count", [False, True])


def _replaced(core: SimpleNamespace, scope: str) -> SimpleNamespace:
    """A retired todo, the todo that replaced it, and the one todo that
    ``scope=<the successor>`` selects."""
    old = core.content.put("todo", title=f"Old {HIDDEN}", text=f"{HIDDEN} old")
    new = core.content.put("todo", title="Successor", text="new")
    child = core.content.put(
        "todo", title="Child step", text="child", **{scope: new.id}
    )
    core.content.retire(old.id, replaced_by=new.id)
    assert core.content.get(old.id, follow=False)[0].replaced_by == new.id
    return SimpleNamespace(old=old, new=new, child=child)


def _names(record: Any, form: str) -> tuple[int | str, int | str]:
    """How the call spells ``record`` and, in the same form, a missing one."""
    if form == "id":
        return record.id, MISSING
    if form == "digits":
        return str(record.id), str(MISSING)
    return record.handle, record.handle.replace(str(record.id), str(MISSING))


def _refused_alike(
    core: SimpleNamespace,
    scope: str,
    named: int | str,
    missing: int | str,
    extra: dict[str, Any],
) -> str:
    """Refuse ``scope=named`` exactly as ``scope=missing``: the answer the
    runtime renders, and the door's error class and words. Returns that answer."""
    answer = _call(core, "search", {"kind": "todo", scope: named, **extra})
    absent = _call(core, "search", {"kind": "todo", scope: missing, **extra})
    assert answer[1] and absent[1], (answer, absent)
    assert answer == absent, (answer, absent)
    door = core.handlers["todo"]
    raised: list[PrecisError] = []
    for value in (named, missing):
        arguments: dict[str, Any] = {scope: value, **extra}
        with pytest.raises(PrecisError) as caught:
            door.search(**arguments)
        raised.append(caught.value)
    assert type(raised[0]) is type(raised[1]) is BadInput, raised
    assert str(raised[0]) == str(raised[1]), raised
    return answer[0]


@_scopes
@_forms
@_counts
def test_a_hidden_retired_scope_answers_as_a_missing_one(
    core: SimpleNamespace, scope: str, form: str, count: bool
) -> None:
    """The credential denies the retired todo and admits its successor and
    the successor's child. Naming the retired todo shows neither the child
    nor its count: it is refused in the words and error class of a missing
    scope."""
    seen = _replaced(core, scope)
    named, missing = _names(seen.old, form)
    extra: dict[str, Any] = {"count": True} if count else {"mode": "words"}
    with gate.credential(lambda kind, id: id != seen.old.id):
        # Only the retired name is denied: the successor's own scope reads.
        direct: dict[str, Any] = {scope: seen.new.id, **extra}
        assert core.handlers["todo"].search(**direct).result_count == 1
        body = _refused_alike(core, scope, named, missing, extra)
    assert seen.child.handle not in body and "Child step" not in body, body
    assert HIDDEN not in body, body


@_scopes
@_forms
def test_a_readable_retired_scope_still_resolves_to_its_readable_successor(
    core: SimpleNamespace, scope: str, form: str
) -> None:
    """With no scoped credential, and with one that admits the retired todo
    and its successor, the retired name searches the successor's records."""
    seen = _replaced(core, scope)
    named, _ = _names(seen.old, form)
    door = core.handlers["todo"]
    judges: tuple[gate.Credential | None, ...] = (None, lambda kind, id: True)
    for judge in judges:
        with gate.credential(judge):
            assert door.search(**{scope: named}).result_ids == [seen.child.id]
            listed = _call(
                core, "search", {"kind": "todo", scope: named, "mode": "words"}
            )
            counted = _call(
                core, "search", {"kind": "todo", scope: named, "count": True}
            )
        assert not listed[1] and seen.child.handle in listed[0], listed
        assert counted == ("1", False), counted


@_scopes
@_forms
@_counts
def test_a_readable_retired_scope_reaches_no_successor_the_caller_may_not_read(
    core: SimpleNamespace, scope: str, form: str, count: bool
) -> None:
    """The successor is judged on its own: one the credential denies is not
    searched through a retired name the credential admits."""
    seen = _replaced(core, scope)
    named, missing = _names(seen.old, form)
    extra: dict[str, Any] = {"count": True} if count else {"mode": "words"}
    with gate.credential(lambda kind, id: id != seen.new.id):
        body = _refused_alike(core, scope, named, missing, extra)
    assert seen.child.handle not in body and "Child step" not in body, body
