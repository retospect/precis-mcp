"""Structural contract for ``precis.content.gate.Door``.

Why ``@runtime_checkable`` + real-door static checks instead of an
``if TYPE_CHECKING:`` negative fixture with type-ignore comments:

* ``tests/test_type_ignore_ratchet.py`` enforces a non-growing ceiling on
  type-ignore comments across both ``src/`` and ``tests/``.
* A runtime check over ``registry.entries()`` automatically covers every
  registered core kind (including kinds added later) alongside
  ``DocumentHandler`` and ``_JobDoor``, and parametrically dropping each
  member of ``Door`` verifies all 8 members are required rather than just
  one hand-written negative stub.
* Passing every real door class and instance into typed ``Door`` /
  ``DoorKind`` helpers in this module lets ``mypy src tests`` verify
  full structural conformance statically without any ``cast`` or
  type-ignore comment.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import type_put
from psycopg import Connection
from typing_extensions import get_protocol_members

import precis.content as api
from precis.config import PrecisConfig
from precis.content import gate, registry
from precis.content.document import DocumentHandler
from precis.content.handler import ContentHandler, probe_record_type
from precis.content.kinds.alert import AlertHandler
from precis.content.kinds.concept import ConceptHandler
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.message import MessageHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.handlers.job import _JOB_DOOR, _JobDoor
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows

GATE_SOURCE = Path(__file__).resolve().parents[1] / "src/precis/content/gate.py"
JOB_SOURCE = Path(__file__).resolve().parents[1] / "src/precis/handlers/job.py"

EXPECTED_MEMBERS: frozenset[str] = frozenset(
    {
        "type",
        "comment_type",
        "owner_private",
        "tag_rules",
        "system_tags",
        "read_only_put",
        "kept_types",
        "_content",
        "_advisory_lock",
    }
)


class _StubPool:
    @contextmanager
    def connection(self) -> Iterator[Connection[Any]]:
        raise AssertionError("protocol tests never open a database connection")
        yield  # pragma: no cover


class _ConnectionPool:
    """Minimal ``ConnectionSource`` wrapping an open test connection."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def connection(self) -> AbstractContextManager[Connection[Any]]:
        return nullcontext(self._connection)


class _StubDocument(DocumentHandler):
    type = "stub_doc"
    code = "sd"
    piece_types = ("paragraph",)


class _CompleteDoor:
    """Minimal standalone class satisfying ``gate.Door`` without inheriting."""

    type: ClassVar[str] = "stub"
    comment_type: ClassVar[str | None] = None
    owner_private: ClassVar[bool] = False
    tag_rules: ClassVar[tuple[gate.TagRule, ...]] = ()
    system_tags: ClassVar[tuple[str, ...]] = ()
    read_only_put: ClassVar[gate.ReadOnlyPut | None] = None

    @classmethod
    def kept_types(cls) -> tuple[str, ...]:
        return (cls.type,)

    def _content(self) -> Content:
        raise AssertionError("not called")

    def _advisory_lock(self, key: str) -> None:
        return None


def _accepts_door(door: gate.Door) -> gate.Door:
    return door


def _accepts_door_kind(cls: gate.DoorKind) -> gate.DoorKind:
    return cls


def _door_attrs_read_in_gate() -> set[str]:
    """Every attribute name ``gate.py`` reads off a ``Door`` or ``DoorKind``."""
    tree = ast.parse(GATE_SOURCE.read_text(encoding="utf-8"))
    found: set[str] = set()
    door_names = {"door", "cls", "kind", "only"}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in door_names
        ):
            found.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in door_names
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            found.add(node.args[1].value)
    return found


def test_door_protocol_members_match_gate_accesses() -> None:
    """``gate.Door`` declares exactly the members ``gate.py`` reads off a door."""
    declared = frozenset(get_protocol_members(gate.Door))
    assert declared == EXPECTED_MEMBERS
    assert _door_attrs_read_in_gate() == declared


def test_every_registered_door_satisfies_protocol() -> None:
    """Every registered core kind, ``DocumentHandler`` and ``_JobDoor`` implement ``Door``."""
    pool = _StubPool()
    registered = sorted(registry.entries())
    assert registered, "expected registered core kinds"
    for kind in registered:
        cls = registry.handler_class(kind)
        door = cls(pool, actor="test")
        assert isinstance(door, gate.Door), f"{cls.__name__} does not satisfy gate.Door"
        assert isinstance(cls, gate.DoorKind), (
            f"{cls.__name__} does not satisfy gate.DoorKind"
        )
        assert _accepts_door(door) is door
        assert _accepts_door_kind(cls) is cls

    # Static mypy checks on concrete door classes and instances without widening
    # to ContentHandler (catches covariance mismatches on narrowed ClassVars
    # such as comment_type, read_only_put, and tag_rules).
    assert _accepts_door_kind(AlertHandler) is AlertHandler
    assert _accepts_door(AlertHandler(pool, actor="test"))
    assert _accepts_door_kind(ConceptHandler) is ConceptHandler
    assert _accepts_door(ConceptHandler(pool, actor="test"))
    assert _accepts_door_kind(GripeHandler) is GripeHandler
    assert _accepts_door(GripeHandler(pool, actor="test"))
    assert _accepts_door_kind(MemoryHandler) is MemoryHandler
    assert _accepts_door(MemoryHandler(pool, actor="test"))
    assert _accepts_door_kind(MessageHandler) is MessageHandler
    assert _accepts_door(MessageHandler(pool, actor="test"))
    assert _accepts_door_kind(TodoHandler) is TodoHandler
    assert _accepts_door(TodoHandler(pool, actor="test"))

    doc = _StubDocument(pool, actor="test")
    assert isinstance(doc, gate.Door)
    assert isinstance(_StubDocument, gate.DoorKind)
    assert _accepts_door(doc) is doc
    assert _accepts_door_kind(_StubDocument) is _StubDocument

    job_door = _JobDoor()
    assert isinstance(job_door, gate.Door)
    assert isinstance(_JOB_DOOR, gate.Door)
    assert isinstance(_JobDoor, gate.DoorKind)
    assert _accepts_door(job_door) is job_door
    assert _accepts_door(_JOB_DOOR) is _JOB_DOOR
    assert _accepts_door_kind(_JobDoor) is _JobDoor

    standalone = _CompleteDoor()
    assert isinstance(standalone, gate.Door)
    assert isinstance(_CompleteDoor, gate.DoorKind)
    assert _accepts_door(standalone) is standalone
    assert _accepts_door_kind(_CompleteDoor) is _CompleteDoor


def test_bare_base_handlers_are_not_runtime_doors() -> None:
    """``type`` stays required on real kind doors: bare base handlers fail ``Door``."""
    pool = _StubPool()
    assert not isinstance(ContentHandler(pool, actor="test"), gate.Door)
    assert not isinstance(DocumentHandler(pool, actor="test"), gate.Door)


def _ensure_gripe_types(connection: psycopg.Connection[Any]) -> None:
    """The shared clone may already contain the registered application types."""
    existing = registry_rows(connection)
    for slug, code in (("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in existing:
            register_type(connection, type=slug, code=code)


@pytest.mark.db
def test_no_enabled_kind_bare_id_probe_uses_content_without_door(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-enabled-kind copied-database probe passes ``door=None`` + open ``Content``.

    Verifies that probing bare IDs when no core kind is enabled never passes a
    bare ``ContentHandler`` as ``door``, and preserves piece-root visibility
    checks on that open connection (both showing readable pieces and hiding
    restricted or disabled ones).
    """
    open_kind, priv_kind, piece_type = "probe_open", "probe_priv", "probe_para"
    for slug, code, parents in (
        (open_kind, "zpo", []),
        (priv_kind, "zpp", []),
        (piece_type, "zpr", [open_kind, priv_kind]),
    ):
        type_put(
            content_db,
            slug=slug,
            code=code,
            module="content-test",
            history=True,
            derive=["vector"],
            parents=parents,
        )

    class _OpenDoc(DocumentHandler):
        type = open_kind
        code = "zpo"
        piece_types = (piece_type,)
        owner_private = False

    class _PrivateDoc(DocumentHandler):
        type = priv_kind
        code = "zpp"
        piece_types = (piece_type,)
        owner_private = True

    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    _ensure_gripe_types(content_db)

    base_entries = registry.entries
    base_handler_class = registry.handler_class
    extra_doors: dict[str, type[ContentHandler]] = {
        open_kind: _OpenDoc,
        priv_kind: _PrivateDoc,
    }
    monkeypatch.setattr(
        registry,
        "entries",
        lambda: {**base_entries(), open_kind: None, priv_kind: None},
    )
    monkeypatch.setattr(
        registry,
        "handler_class",
        lambda kind: extra_doors.get(kind) or base_handler_class(kind),
    )

    mem = content.put("memory", title="Visible memory", text="body")
    open_root = content.put(open_kind, title="Open doc", text="abstract")
    open_piece = content.put(piece_type, text="readable piece", under=open_root.id)
    priv_root = content.put(
        priv_kind, title="Private doc", text="secret", owner="user:someone"
    )
    priv_piece = content.put(
        piece_type, text="hidden piece", under=priv_root.id, owner="user:someone"
    )
    gripe_root = content.put("gripe", title="Probed gripe", text="body")
    gripe_comment = content.put(
        "gripe_comment", text="probed comment", under=gripe_root.id
    )

    seen_calls: list[tuple[gate.Door | None, Content | None]] = []
    real_nameable = gate.nameable

    def spy_nameable(
        who: gate.Principal,
        record: Any,
        *,
        door: gate.Door | None = None,
        content: Content | None = None,
    ) -> bool:
        seen_calls.append((door, content))
        assert door is None, f"expected door=None on generic probe, got {door!r}"
        assert isinstance(content, Content)
        return real_nameable(who, record, door=door, content=content)

    monkeypatch.setattr(gate, "nameable", spy_nameable)

    hub = Hub(store=store, copied_database=True)
    assert not hub.handlers
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)

    # Restore store.pool before the store fixture closes its real pool on teardown.
    with monkeypatch.context() as scoped, revision_context(actor=ACTOR):
        scoped.setattr(
            store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
        )
        body, failed = runtime.dispatch_with_status("get", {"id": mem.id})
        assert failed and "memory: not on the new layout yet" in body

        with gate.credential(lambda kind, _id: kind != "memory"):
            body, failed = runtime.dispatch_with_status("get", {"id": mem.id})
            assert failed and "record: not on the new layout yet" in body
            assert "memory:" not in body

        # Piece under a readable root: root is read on the open connection.
        body, failed = runtime.dispatch_with_status("get", {"id": open_piece.id})
        assert failed and f"{piece_type}: not on the new layout yet" in body

        # Piece under an owner-private root owned by another user: hidden.
        body, failed = runtime.dispatch_with_status("get", {"id": priv_piece.id})
        assert failed and "record: not on the new layout yet" in body
        assert f"{piece_type}:" not in body

        # Comment under an admitted root: root is read on the open connection.
        body, failed = runtime.dispatch_with_status("get", {"id": gripe_comment.id})
        assert failed and "gripe_comment: not on the new layout yet" in body

        # Comment under a root refused by credential: answers as absent.
        with gate.credential(lambda kind, _id: kind != "gripe"):
            body, failed = runtime.dispatch_with_status("get", {"id": gripe_comment.id})
            assert failed and "record: not on the new layout yet" in body
            assert "gripe_comment:" not in body

        # Piece under a root disabled on this surface: hidden.
        scoped.setenv("PRECIS_KINDS_DISABLED", open_kind)
        body, failed = runtime.dispatch_with_status("get", {"id": open_piece.id})
        assert failed and "record: not on the new layout yet" in body
        assert f"{piece_type}:" not in body

    assert len(seen_calls) == 7


@pytest.mark.parametrize("missing", sorted(EXPECTED_MEMBERS))
def test_incomplete_door_fails_protocol_check(missing: str) -> None:
    """Omitting any single member of ``gate.Door`` fails the protocol check."""
    full_namespace: dict[str, Any] = {
        "type": "incomplete",
        "comment_type": None,
        "owner_private": False,
        "tag_rules": (),
        "system_tags": (),
        "read_only_put": None,
        "kept_types": classmethod(lambda cls: (cls.type,)),
        "_content": lambda self: None,
        "_advisory_lock": lambda self, key: None,
    }
    del full_namespace[missing]
    incomplete_cls = type(f"_Missing_{missing}", (), full_namespace)
    assert not isinstance(incomplete_cls(), gate.Door)


def test_job_door_has_no_content_handler_cast() -> None:
    """``_JobDoor`` satisfies ``gate.Door`` directly with no ``ContentHandler`` cast."""
    source = JOB_SOURCE.read_text(encoding="utf-8")
    assert 'cast("ContentHandler"' not in source
    assert "cast('ContentHandler'" not in source


@pytest.mark.db
def test_probe_record_type_without_door_judges_comments_by_root(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``probe_record_type`` with no kind door names admitted comments and hides others.

    When ``gate.nameable`` is called with ``door=None`` and an open ``Content``,
    the comment branch must read each comment's root through that ``Content``:
    a comment under an admitted root is named, and one under a root the caller
    may not read (denied by credential, disabled on this surface, owned by
    another user on an ``owner_private`` kind, or rootless) answers ``None``.
    """
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    _ensure_gripe_types(content_db)

    admitted_root = content.put(
        "gripe", title="Admitted gripe", text="body", owner="user:caller"
    )
    admitted_comment = content.put(
        "gripe_comment", text="visible comment", under=admitted_root.id
    )
    denied_root = content.put(
        "gripe", title="Denied gripe", text="secret", owner="user:someone"
    )
    denied_comment = content.put(
        "gripe_comment", text="hidden comment", under=denied_root.id
    )
    orphan_comment = content.put("gripe_comment", text="rootless comment")

    seen_calls: list[tuple[gate.Door | None, Content | None]] = []
    real_nameable = gate.nameable

    def spy_nameable(
        who: gate.Principal,
        record: Any,
        *,
        door: gate.Door | None = None,
        content: Content | None = None,
    ) -> bool:
        seen_calls.append((door, content))
        assert door is None, f"expected door=None on probe_record_type, got {door!r}"
        assert isinstance(content, Content)
        return real_nameable(who, record, door=door, content=content)

    monkeypatch.setattr(gate, "nameable", spy_nameable)
    pool = _ConnectionPool(content_db)

    # Unrestricted caller: comment under an admitted root is named.
    assert (
        probe_record_type(pool, admitted_comment.id, actor=ACTOR, viewer="user:caller")
        == "gripe_comment"
    )

    # Scoped credential admitting only admitted_root: its comment is named;
    # the comment under denied_root answers as an absent id.
    with gate.credential(lambda kind, id: (kind, id) == ("gripe", admitted_root.id)):
        assert (
            probe_record_type(
                pool, admitted_comment.id, actor=ACTOR, viewer="user:caller"
            )
            == "gripe_comment"
        )
        assert (
            probe_record_type(
                pool, denied_comment.id, actor=ACTOR, viewer="user:caller"
            )
            is None
        )

    # Rootless comment has no served root: answers as an absent id.
    assert (
        probe_record_type(pool, orphan_comment.id, actor=ACTOR, viewer="user:caller")
        is None
    )

    # Root disabled on this surface: comment answers as an absent id.
    with monkeypatch.context() as scoped:
        scoped.setenv("PRECIS_KINDS_DISABLED", "gripe")
        assert (
            probe_record_type(
                pool, admitted_comment.id, actor=ACTOR, viewer="user:caller"
            )
            is None
        )

    # Owner-private root: owner's comment is named, another user's is absent.
    with monkeypatch.context() as scoped:
        scoped.setattr(GripeHandler, "owner_private", True)
        assert (
            probe_record_type(
                pool, admitted_comment.id, actor=ACTOR, viewer="user:caller"
            )
            == "gripe_comment"
        )
        assert (
            probe_record_type(
                pool, denied_comment.id, actor=ACTOR, viewer="user:caller"
            )
            is None
        )

    assert len(seen_calls) == 7


def test_declared_comment_types_are_disjoint_from_own_and_piece_types() -> None:
    """Every declared comment type is disjoint from every kind's own type and pieces.

    ``gate.check_read`` takes the comment branch before own-type and piece
    branches: an overlap would route a kind's own records or pieces through
    ``_judge_comments`` and fail closed, hiding every record of that type
    (registry-level refusal is gate step 0, gr8888961).
    """
    classes = [registry.handler_class(kind) for kind in sorted(registry.entries())]
    assert classes, "expected registered core kinds"
    comment_types: set[str] = set(registry.comment_types()) | {
        cls.comment_type for cls in classes if cls.comment_type is not None
    }
    assert comment_types, "expected at least one declared comment type"

    own_types = {cls.type for cls in classes}
    piece_types: set[str] = set()
    for cls in classes:
        piece_types.update(
            t for t in cls.kept_types() if t not in (cls.type, cls.comment_type)
        )
        if issubclass(cls, DocumentHandler):
            piece_types.update(cls.piece_types)

    own_overlap = sorted(comment_types & own_types)
    assert not own_overlap, (
        f"declared comment type overlaps a kind's own record type: {own_overlap}"
    )
    piece_overlap = sorted(comment_types & piece_types)
    assert not piece_overlap, (
        f"declared comment type overlaps a kind's kept piece type: {piece_overlap}"
    )


def test_nameable_resolves_door_content_lazily_and_record_type_passes_open_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``gate.nameable`` avoids ``door._content()`` on plain rows; ``record_type`` passes ``content``.

    A plain-record probe (neither comment nor piece) does not need a root read,
    so ``gate.nameable`` must not call ``door._content()`` when no request is
    bound. When ``ContentHandler.record_type`` runs inside ``_request()`` it
    forwards the open ``Content`` explicitly so both the comment and piece
    branches use that same ``Content`` even when ``_request()`` is stubbed.
    """
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    door = MemoryHandler(_StubPool(), actor=ACTOR)

    # Plain record with no open request and no explicit content: never calls _content().
    who = gate.principal(viewer=None, system=False)
    assert gate.nameable(
        who, SimpleNamespace(id=4711, type="memory", owner=None), door=door
    )

    # Stubbed _request() (does not bind _bound): record_type passes its open Content.
    admitted_root = SimpleNamespace(id=10, type="memory", root=None, owner=None)
    comment_row = SimpleNamespace(id=11, type="gripe_comment", root=10, owner=None)

    class _FakeContent:
        def get(self, ids: Any, **kw: Any) -> list[Any]:
            if ids == 11:
                return [comment_row]
            if ids == [10]:
                return [admitted_root]
            return []

    fake_content = _FakeContent()
    monkeypatch.setattr(door, "_request", lambda: nullcontext(fake_content))
    seen: list[tuple[gate.Door | None, Content | None]] = []
    real_nameable = gate.nameable

    def spy_nameable(
        caller: gate.Principal,
        record: Any,
        *,
        door: gate.Door | None = None,
        content: Content | None = None,
    ) -> bool:
        seen.append((door, content))
        return real_nameable(caller, record, door=door, content=content)

    monkeypatch.setattr(gate, "nameable", spy_nameable)
    assert door.record_type(11) == "gripe_comment"
    assert seen == [(door, fake_content)]


def test_nameable_comment_and_piece_branches_share_content_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Comment and piece branches resolve the same ``Content`` and fail closed without one.

    * With ``door=None`` and ``content=None``, both branches fail closed.
    * When ``content`` is passed, both branches use that exact ``Content``
      without calling ``door._content()``.
    * When ``content`` is omitted, both branches ask ``door._content()``
      lazily and receive the same ``Content`` object.
    """
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    base_entries = registry.entries
    base_handler_class = registry.handler_class
    monkeypatch.setattr(
        registry,
        "entries",
        lambda: {**base_entries(), _StubDocument.type: None},
    )
    monkeypatch.setattr(
        registry,
        "handler_class",
        lambda kind: (
            _StubDocument if kind == _StubDocument.type else base_handler_class(kind)
        ),
    )

    who = gate.principal(viewer=None, system=False)
    root = SimpleNamespace(id=100, type=_StubDocument.type, root=None, owner=None)
    comment = SimpleNamespace(id=101, type="gripe_comment", root=100, owner=None)
    piece = SimpleNamespace(id=102, type="paragraph", root=100, owner=None)

    # 1. No door and no content: both comment and piece branches fail closed.
    assert not gate.nameable(who, comment, door=None, content=None)
    assert not gate.nameable(who, piece, door=None, content=None)

    def _make_content() -> Any:
        fake = Mock(spec=Content)
        fake.get.side_effect = lambda ids, **kw: [root] if ids == [100] else []
        return fake

    # Track the exact Content object handed to _judge_comments and _judge_pieces.
    seen_contents: dict[str, Any] = {}
    real_judge_comments = gate._judge_comments
    real_judge_pieces = gate._judge_pieces

    def spy_comments(
        caller: gate.Principal,
        rows: Any,
        served: Any,
        open_content: Content | None,
    ) -> list[str | None]:
        seen_contents["comment"] = open_content
        return real_judge_comments(caller, rows, served, open_content)

    def spy_pieces(
        caller: gate.Principal,
        rows: Any,
        served: Any,
        open_content: Content | None,
        *,
        only: gate.DoorKind | None = None,
    ) -> list[str | None]:
        seen_contents["piece"] = open_content
        return real_judge_pieces(caller, rows, served, open_content, only=only)

    monkeypatch.setattr(gate, "_judge_comments", spy_comments)
    monkeypatch.setattr(gate, "_judge_pieces", spy_pieces)

    # 2. Caller passes content alongside an unopened door: neither branch calls
    #    door._content(), and both receive the exact same caller-passed Content.
    unopened_door = _StubDocument(_StubPool(), actor=ACTOR)
    caller_content = _make_content()
    assert gate.nameable(who, comment, door=unopened_door, content=caller_content)
    assert gate.nameable(who, piece, door=unopened_door, content=caller_content)
    assert seen_contents["comment"] is caller_content
    assert seen_contents["piece"] is caller_content

    # 3. Caller omits content and passes a door: both branches ask door._content()
    #    lazily and receive the exact same Content object.
    seen_contents.clear()
    door_content = _make_content()
    content_calls = 0

    def open_door_content() -> Content:
        nonlocal content_calls
        content_calls += 1
        return door_content

    monkeypatch.setattr(unopened_door, "_content", open_door_content)
    assert gate.nameable(who, root, door=unopened_door, content=None)
    assert content_calls == 0
    assert gate.nameable(who, comment, door=unopened_door, content=None)
    assert gate.nameable(who, piece, door=unopened_door, content=None)
    assert content_calls == 2
    assert seen_contents["comment"] is door_content
    assert seen_contents["piece"] is door_content
