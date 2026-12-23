"""Kind-agnostic agent-write secret gate (dispatch boundary)."""

from __future__ import annotations

import types
from typing import Any, ClassVar

import pytest

from precis.errors import BadInput
from precis.protocol import Handler
from precis.runtime.dispatch import _refuse_agent_secrets

# Runtime-assembled so the source holds no literal credential.
SECRET = "gh" + "p_" + ("aB3dE5fG7hJ9kL1mN3pQ" + "5rS7tU9vW1xY3zA5")


class _NewKind(Handler):
    """A hypothetical future kind that never heard of the secret gate."""


class _OptOut(Handler):
    stores_opaque_text: ClassVar[bool] = True


def _hub(**handlers: Any) -> Any:
    return types.SimpleNamespace(handler_for=lambda k: handlers.get(k))


def test_default_is_gated() -> None:
    assert Handler.stores_opaque_text is False
    assert _NewKind.stores_opaque_text is False


def test_new_kind_without_opt_out_is_gated_by_default() -> None:
    hub = _hub(newkind=object.__new__(_NewKind))
    with pytest.raises(BadInput) as ei:
        _refuse_agent_secrets("put", {"kind": "newkind", "text": SECRET}, hub)
    assert SECRET not in str(ei.value)


def test_unresolvable_kind_is_gated() -> None:
    with pytest.raises(BadInput):
        _refuse_agent_secrets("put", {"kind": "nope", "text": SECRET}, _hub())


def test_opt_out_kind_is_skipped() -> None:
    hub = _hub(opaque=object.__new__(_OptOut))
    _refuse_agent_secrets("put", {"kind": "opaque", "text": SECRET}, hub)


@pytest.mark.parametrize(
    "arg",
    [
        "text",
        "body",
        "title",
        "new_text",
        "new_title",
        "rule",
        "warrant",
        "reason",
        "note",
        "comment",
        "caption",
        "motivation",
        "testable_by",
        "source_quote",
    ],
)
def test_every_text_arg_is_scanned(arg: str) -> None:
    hub = _hub(k=object.__new__(_NewKind))
    for verb in ("put", "edit", "supersede"):
        with pytest.raises(BadInput, match=arg):
            _refuse_agent_secrets(verb, {"kind": "k", arg: SECRET}, hub)


def test_meta_and_nested_strings_are_scanned() -> None:
    hub = _hub(k=object.__new__(_NewKind))
    with pytest.raises(BadInput, match=r"meta\[hook\]"):
        _refuse_agent_secrets("put", {"kind": "k", "meta": {"hook": SECRET}}, hub)
    with pytest.raises(BadInput, match=r"params\[env\]\[0\]"):
        _refuse_agent_secrets(
            "put", {"kind": "k", "__extras__": {"params": {"env": [SECRET]}}}, hub
        )
    # draft's batch term write: a credential nested in an entry's text/meta
    with pytest.raises(BadInput, match=r"terms\[1\]\[text\]"):
        _refuse_agent_secrets(
            "put",
            {"kind": "k", "terms": [{"text": "ok"}, {"text": SECRET}]},
            hub,
        )


def test_clean_text_and_other_verbs_pass() -> None:
    hub = _hub(k=object.__new__(_NewKind))
    _refuse_agent_secrets(
        "put", {"kind": "k", "text": "ordinary prose", "meta": {}}, hub
    )
    # get/search never write: not gated.
    _refuse_agent_secrets("get", {"kind": "k", "text": SECRET}, hub)
    _refuse_agent_secrets("search", {"kind": "k", "q": SECRET}, hub)


@pytest.mark.parametrize(
    "kind", ["memory", "todo", "seal", "alert", "job", "skill", "schema"]
)
def test_agent_authored_kinds_stay_gated(kind: str) -> None:
    from precis.content.registry import handler_class
    from precis.handlers.job import JobHandler
    from precis.handlers.schema import SchemaHandler
    from precis.handlers.skill import SkillHandler

    handlers: dict[str, type[Handler]] = {
        "job": JobHandler,
        "schema": SchemaHandler,
        "skill": SkillHandler,
    }
    selected = handlers[kind] if kind in handlers else handler_class(kind)
    assert selected.stores_opaque_text is False


def test_opaque_kinds_opt_out() -> None:
    from precis.handlers.handle import HandleHandler

    assert HandleHandler.stores_opaque_text is True


def test_runtime_dispatch_gates_a_non_memory_kind(runtime_with_store: Any) -> None:
    out = runtime_with_store.dispatch(
        "put", {"kind": "todo", "title": "f", "text": "x " + SECRET}
    )
    assert "refusing to store what looks like a credential" in out
    assert SECRET not in out
