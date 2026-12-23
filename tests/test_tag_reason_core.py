"""reason= on the shared tag door (S2 of the surface-on-core scope; U16, U14).

``tag(..., reason=)`` writes a ``reason:`` comment piece under each subject in
the tag's own transaction (``precis.content._reason``). The binding rules
under test: both writes are judged (the tag as a tag, the comment as a put
under its root); if either is refused, neither lands; a run that may not
write is refused; only comment kinds take it, so alert refuses it.

Fixture: the core DB pattern of ``tests/test_core_doors_security.py``: the
kinds are registered in ``core.type``, the pool lends the fixture connection,
and the old content tables are renamed away inside the test's transaction.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis.config import PrecisConfig
from precis.content import gate
from precis.content.handler import ContentHandler
from precis.content.kinds.alert import AlertHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied
from precis.mcpd._inventory import argument_set
from precis.runtime import PrecisRuntime
from precis.runtime import scope as runtime_scope
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows
from tests._issue_fixture import IssueFixture
from tests._issue_fixture import issue_registry as issue_registry

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")

#: A token shape the secret scan masks (github token), built at run time so
#: no scanner of this repository flags the test source.
FAKE_SECRET = "gh" + "p_" + "Q7" * 18


# ── no database: the argument's shape and who takes it ──────────────────────


@pytest.mark.parametrize("handler_class", [TodoHandler, IssueFixture])
def test_the_inventory_declares_reason_on_comment_kinds(
    handler_class: type[ContentHandler],
) -> None:
    assert "reason" in argument_set(handler_class, "tag")


@pytest.mark.parametrize("handler_class", [AlertHandler, MemoryHandler])
def test_the_inventory_has_no_reason_on_kinds_without_comments(
    handler_class: type[ContentHandler],
) -> None:
    assert "reason" not in argument_set(handler_class, "tag")


@pytest.mark.parametrize("handler_class", [AlertHandler, MemoryHandler])
@pytest.mark.parametrize("value", ["why", None])
def test_a_kind_without_comments_refuses_reason_before_connecting(
    handler_class: type[ContentHandler], value: str | None
) -> None:
    """Alert refuses reason= (binding), an explicit null too; so does memory."""
    pool = Mock()
    with pytest.raises(BadInput, match="reason"):
        handler_class(pool, actor=ACTOR).tag(id=1, add=["x"], reason=value)
    pool.connection.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        7,
        ["why"],
        "reason:",
        " Reason:  ",
        "reason: reason:",
        "Reason:REASON: ",
    ],
)
def test_a_blank_or_non_text_reason_refuses_before_connecting(value: Any) -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="reason must be nonempty text"):
        TodoHandler(pool, actor=ACTOR).tag(id=1, add=["x"], reason=value)
    pool.connection.assert_not_called()


def test_an_overlong_reason_refuses_before_connecting() -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="capped"):
        TodoHandler(pool, actor=ACTOR).tag(id=1, add=["x"], reason="y" * 4001)
    pool.connection.assert_not_called()


def test_another_unsupported_argument_beside_reason_still_refuses() -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="ttl_days"):
        TodoHandler(pool, actor=ACTOR).tag(id=1, add=["x"], reason="why", ttl_days=3)
    pool.connection.assert_not_called()


# ── on a copied database ─────────────────────────────────────────────────────


@pytest.fixture
def core(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """A copied database serving memory, gripe and todo through Content."""
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    links = registry_rows(content_db, links=True)
    if "related-to" not in links:
        link_type_put(content_db, slug="related-to")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.delenv("PRECIS_MCP_DENY_VERBS", raising=False)
    monkeypatch.delenv("PRECIS_MCP_DENY_EXEMPT", raising=False)
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    handlers = {
        "memory": MemoryHandler(pool, actor=ACTOR),
        "gripe": IssueFixture(pool, actor=ACTOR),
        "todo": TodoHandler(pool, actor=ACTOR),
    }
    hub = Hub(copied_database=True, handlers=handlers)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Content(content_db, actor=ACTOR)
    yield SimpleNamespace(runtime=runtime, content=content, handlers=handlers)


def _call(
    core: SimpleNamespace, args: dict[str, Any], verb: str = "tag"
) -> tuple[str, bool]:
    with revision_context(actor=ACTOR):
        result = core.runtime.dispatch_with_status(verb, args)
    assert isinstance(result, tuple)
    return result


def _comments(core: SimpleNamespace, kind: str, record: Record) -> list[Record]:
    rows = core.content.find(
        types=f"{kind}_comment", under=record.id, order="created", limit=20
    )
    assert isinstance(rows, list)
    return rows


def _tags(core: SimpleNamespace, record: Record) -> list[str]:
    return list(core.content.get(record.id, follow=False)[0].tags)


@pytest.mark.db
def test_todo_tag_with_reason_writes_the_tag_and_a_reason_comment(
    core: SimpleNamespace,
) -> None:
    """U16: the old ``todo/tag`` example of ``precis-kinds-disabled-help``."""
    task = core.content.put("todo", title="Build", text="work", tags=["STATUS:open"])
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": task.id,
            "add": ["STATUS:blocked"],
            "reason": "tex disabled on this host",
        },
    )
    assert not failed, body
    assert "STATUS:blocked" in _tags(core, task)
    (comment,) = _comments(core, "todo", task)
    assert comment.text == "reason: tex disabled on this host\n\ntag: +STATUS:blocked"
    assert f"Reason {comment.handle}" in body


@pytest.mark.db
def test_gripe_hold_with_reason_writes_the_tag_and_a_reason_comment(
    core: SimpleNamespace,
) -> None:
    """U14: the old ``gripe/tag`` hold example of ``precis-work-help``."""
    gripe = core.content.put("gripe", title="Bug", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core,
        {
            "kind": "gripe",
            "id": gripe.id,
            "add": ["hold:no-dispatch"],
            "reason": "needs a spec call; review 2026-12-15",
        },
    )
    assert not failed, body
    assert "hold:no-dispatch" in _tags(core, gripe)
    (comment,) = _comments(core, "gripe", gripe)
    assert comment.text is not None
    assert comment.text.startswith("reason: needs a spec call; review 2026-12-15")


@pytest.mark.db
def test_a_labelled_hold_comment_is_refused_and_names_the_fix(
    core: SimpleNamespace,
) -> None:
    gripe = core.content.put("gripe", title="Bug", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core,
        {
            "kind": "gripe",
            "id": gripe.id,
            "text": "Reason: REASON: waiting for review; until 2026-12-15",
            "tags": ["hold:no-dispatch"],
        },
        verb="put",
    )
    assert failed and "drop the leading 'reason:' label" in body, body
    assert "hold:no-dispatch" not in _tags(core, gripe)
    assert _comments(core, "gripe", gripe) == []


@pytest.mark.db
@pytest.mark.parametrize("reason", ["reason: reason:", "Reason: REASON:  reason:"])
def test_a_reason_of_labels_alone_lands_neither_write(
    core: SimpleNamespace, reason: str
) -> None:
    """Every leading label is stripped once at intake: labels alone are no
    reason, so neither the tag nor a comment lands."""
    task = core.content.put("todo", title="Build", text="work")
    body, failed = _call(
        core, {"kind": "todo", "id": task.id, "add": ["topic:x"], "reason": reason}
    )
    assert failed and "nonempty" in body, body
    assert "topic:x" not in _tags(core, task)
    assert _comments(core, "todo", task) == []


@pytest.mark.db
def test_repeated_labels_are_stored_once(core: SimpleNamespace) -> None:
    task = core.content.put("todo", title="Build", text="work")
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": task.id,
            "add": ["topic:x"],
            "reason": "reason: Reason: the why",
        },
    )
    assert not failed, body
    (comment,) = _comments(core, "todo", task)
    assert comment.text == "reason: the why\n\ntag: +topic:x"


@pytest.mark.db
def test_a_removal_with_a_reason_removes_and_comments(core: SimpleNamespace) -> None:
    task = core.content.put("todo", title="Halted", text="work", tags=["waiting"])
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": task.id,
            "remove": ["waiting"],
            "reason": "reason: the answer came",
        },
    )
    assert not failed, body
    assert "waiting" not in _tags(core, task)
    (comment,) = _comments(core, "todo", task)
    # A reason that already opens with the prefix is not prefixed twice.
    assert comment.text == "reason: the answer came\n\ntag: -waiting"


@pytest.mark.db
def test_a_batch_with_a_reason_comments_on_every_subject(
    core: SimpleNamespace,
) -> None:
    first = core.content.put("todo", title="One", text="a")
    second = core.content.put("todo", title="Two", text="b")
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": [first.id, second.id],
            "add": ["topic:batch"],
            "reason": "both belong to the batch",
        },
    )
    assert not failed, body
    for task in (first, second):
        assert "topic:batch" in _tags(core, task)
        assert len(_comments(core, "todo", task)) == 1


@pytest.mark.db
def test_a_refused_tag_writes_no_reason_comment(core: SimpleNamespace) -> None:
    """The tag refused (a close without ``resolved:``), the comment allowed:
    neither lands. A reason never counts as the resolution itself."""
    gripe = core.content.put("gripe", title="Bug", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core,
        {
            "kind": "gripe",
            "id": gripe.id,
            "add": ["STATUS:done"],
            "reason": "resolved: fixed in abc123 — tests green",
        },
    )
    assert failed, body
    assert "STATUS:done" not in _tags(core, gripe)
    assert _comments(core, "gripe", gripe) == []


def _refuse_put(
    who: gate.Principal, content: Content, write: gate.Write, door: ContentHandler
) -> None:
    if write.verb == "put":
        raise BadInput("no comments here", next="none")


def _refuse_tag(
    who: gate.Principal, content: Content, write: gate.Write, door: ContentHandler
) -> None:
    if write.verb == "tag":
        raise BadInput("no tags here", next="none")


@pytest.mark.db
def test_a_refused_comment_writes_no_tag_either(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tag allowed, the comment (judged as a put) refused: neither lands."""
    monkeypatch.setattr(TodoHandler, "tag_rules", (*TodoHandler.tag_rules, _refuse_put))
    task = core.content.put("todo", title="Build", text="work")
    body, failed = _call(
        core,
        {"kind": "todo", "id": task.id, "add": ["topic:x"], "reason": "why"},
    )
    assert failed and "no comments here" in body, body
    assert "topic:x" not in _tags(core, task)
    assert _comments(core, "todo", task) == []
    # The same tag without a reason is not judged as a put, and lands.
    body, failed = _call(core, {"kind": "todo", "id": task.id, "add": ["topic:x"]})
    assert not failed, body


@pytest.mark.db
def test_a_tag_refused_by_its_rule_writes_no_comment(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TodoHandler, "tag_rules", (*TodoHandler.tag_rules, _refuse_tag))
    task = core.content.put("todo", title="Build", text="work")
    body, failed = _call(
        core,
        {"kind": "todo", "id": task.id, "remove": ["topic:x"], "reason": "why"},
    )
    assert failed and "no tags here" in body, body
    assert _comments(core, "todo", task) == []


@pytest.mark.db
def test_one_refused_comment_in_a_batch_lands_nothing(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = core.content.put("todo", title="One", text="a")
    second = core.content.put("todo", title="Two", text="b")

    def refuse_second(
        who: gate.Principal, content: Content, write: gate.Write, door: ContentHandler
    ) -> None:
        if write.verb == "put" and any(s.id == second.id for s in write.subjects):
            raise BadInput("not this one", next="none")

    monkeypatch.setattr(
        TodoHandler, "tag_rules", (*TodoHandler.tag_rules, refuse_second)
    )
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": [first.id, second.id],
            "add": ["topic:batch"],
            "reason": "why",
        },
    )
    assert failed, body
    for task in (first, second):
        assert "topic:batch" not in _tags(core, task)
        assert _comments(core, "todo", task) == []


_ABSENT = object()


@pytest.mark.db
@pytest.mark.parametrize("kind", ["todo", "gripe"])
@pytest.mark.parametrize(
    "reason", ["why", None, _ABSENT], ids=["why", "null", "absent"]
)
def test_a_read_only_principal_is_refused_at_the_door(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str, reason: object
) -> None:
    """The door itself refuses, not only the dispatch envelope, whether or not
    reason= is given: a read-only run's comment channel (``read_only_put``)
    never admits a tag's comment, and the tag itself is a write too."""
    record = core.content.put(kind, title="Rec", text="x", tags=["STATUS:open"])
    monkeypatch.setattr(runtime_scope, "current_scope", lambda: "read")
    extra = {} if reason is _ABSENT else {"reason": reason}
    with revision_context(actor=ACTOR), pytest.raises(Denied, match="denied"):
        core.handlers[kind].tag(id=record.id, add=["topic:x"], **extra)
    assert "topic:x" not in _tags(core, record)
    assert _comments(core, kind, record) == []


@pytest.mark.db
def test_a_secret_in_the_reason_is_masked_at_the_door(core: SimpleNamespace) -> None:
    """The runtime refuses a secret in reason=; a caller that reaches the door
    directly has it masked, as put masks its text."""
    task = core.content.put("todo", title="Build", text="work")
    with revision_context(actor=ACTOR):
        core.handlers["todo"].tag(
            id=task.id, add=["topic:x"], reason=f"token {FAKE_SECRET}"
        )
    (comment,) = _comments(core, "todo", task)
    assert FAKE_SECRET not in (comment.text or "")


@pytest.mark.db
@pytest.mark.parametrize("verb", ["add", "remove"])
def test_a_secret_in_a_tag_name_is_never_copied_into_the_comment(
    core: SimpleNamespace, verb: str
) -> None:
    """The secret scan reads prose, not tag names: removing (or adding) a tag
    that holds a credential must not repeat it in the reason comment."""
    secret_tag = f"topic:{FAKE_SECRET}"
    tags = [secret_tag] if verb == "remove" else []
    task = core.content.put("todo", title="Build", text="work", tags=tags)
    body, failed = _call(
        core, {"kind": "todo", "id": task.id, verb: [secret_tag], "reason": "cleanup"}
    )
    assert not failed, body
    (comment,) = _comments(core, "todo", task)
    assert comment.text is not None
    assert comment.text.startswith("reason: cleanup\n\ntag: ")
    assert FAKE_SECRET not in comment.text


@pytest.mark.db
def test_the_runtime_refuses_a_secret_in_the_reason(core: SimpleNamespace) -> None:
    task = core.content.put("todo", title="Build", text="work")
    body, failed = _call(
        core,
        {
            "kind": "todo",
            "id": task.id,
            "add": ["topic:x"],
            "reason": f"token {FAKE_SECRET}",
        },
    )
    assert failed, body
    assert "topic:x" not in _tags(core, task)
    assert _comments(core, "todo", task) == []


# ── a gripe hold needs its why and a review date (old td765975 rule) ─────────


@pytest.mark.db
@pytest.mark.parametrize(
    ("hold", "reason", "refusal"),
    [
        ("hold:no-dispatch", None, "needs a reason"),
        ("hold:No-Dispatch", None, "not the hold's spelling"),
        ("hold:No-Dispatch", "needs a spec call; review 2026-12-15", "spelling"),
        ("HOLD:NO-DISPATCH", "needs a spec call; review 2026-12-15", "spelling"),
        ("hold:no-dispatch", "needs a spec call", "needs a review date"),
        ("hold:no-dispatch", "review by 2026-13-45 spec", "needs a review date"),
        ("hold:no-dispatch", "until 2026-12-15", "needs the why"),
        ("hold:no-dispatch", "reason: until 2026-12-15", "needs the why"),
        ("hold:no-dispatch", "REASON:until 2026-12-15", "needs the why"),
        ("hold:no-dispatch", "reason: reason: until 2026-12-15", "needs the why"),
    ],
    ids=[
        "bare",
        "case",
        "case-dated",
        "upper-dated",
        "no-date",
        "bad-date",
        "date-only",
        "label-date-only",
        "upper-label-date-only",
        "repeated-label-date-only",
    ],
)
def test_a_gripe_hold_without_a_dated_why_is_refused(
    core: SimpleNamespace, hold: str, reason: str | None, refusal: str
) -> None:
    gripe = core.content.put("gripe", title="Bug", text="bug", tags=["STATUS:open"])
    args: dict[str, Any] = {"kind": "gripe", "id": gripe.id, "add": [hold]}
    if reason is not None:
        args["reason"] = reason
    body, failed = _call(core, args)
    assert failed and refusal in body, body
    assert not any(name.lower() == "hold:no-dispatch" for name in _tags(core, gripe))
    assert _comments(core, "gripe", gripe) == []


@pytest.mark.db
def test_a_hold_removal_needs_no_reason(core: SimpleNamespace) -> None:
    gripe = core.content.put(
        "gripe", title="Bug", text="bug", tags=["STATUS:open", "hold:no-dispatch"]
    )
    body, failed = _call(
        core, {"kind": "gripe", "id": gripe.id, "remove": ["hold:no-dispatch"]}
    )
    assert not failed, body
    assert "hold:no-dispatch" not in _tags(core, gripe)


@pytest.mark.db
def test_a_new_gripe_cannot_be_filed_held(core: SimpleNamespace) -> None:
    body, failed = _call(
        core,
        {
            "kind": "gripe",
            "text": "bug; held: needs a spec call, review by 2026-12-15",
            "tags": ["hold:no-dispatch"],
        },
        verb="put",
    )
    assert failed and "cannot be filed held" in body, body
    assert core.content.find(types="gripe", limit=5) == []


@pytest.mark.db
@pytest.mark.parametrize(
    ("text", "hold", "lands"),
    [
        ("needs a spec call; review by 2026-12-15", "hold:no-dispatch", True),
        ("needs a spec", "hold:no-dispatch", False),
        ("reason: until 2026-12-15", "hold:no-dispatch", False),
        ("reason: reason: until 2026-12-15", "hold:no-dispatch", False),
        (
            "Reason: REASON: waiting for review; until 2026-12-15",
            "hold:no-dispatch",
            False,
        ),
        ("needs a spec call; review by 2026-12-15", "hold:No-Dispatch", False),
    ],
    ids=[
        "dated-why",
        "no-date",
        "label-date-only",
        "repeated-label",
        "labelled-why",
        "case",
    ],
)
def test_a_comment_put_holds_with_its_text_as_the_reason(
    core: SimpleNamespace, text: str, hold: str, lands: bool
) -> None:
    gripe = core.content.put("gripe", title="Bug", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core,
        {"kind": "gripe", "id": gripe.id, "text": text, "tags": [hold]},
        verb="put",
    )
    assert failed is not lands, body
    assert not any(
        name.lower() == "hold:no-dispatch" and name != "hold:no-dispatch"
        for name in _tags(core, gripe)
    )
    assert ("hold:no-dispatch" in _tags(core, gripe)) is lands
    comments = _comments(core, "gripe", gripe)
    # The text judged is the text stored: nothing is rewritten on the way.
    assert [row.text for row in comments] == ([text] if lands else [])
