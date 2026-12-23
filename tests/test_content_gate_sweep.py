"""No door of a core kind reaches storage without a gate call: a static sweep.

The gate pipeline (precis.content.gate) only protects a door that asks it.
ContentHandler's own doors ask it, and tests/test_core_gate_pipeline.py and
tests/test_core_doors_security.py prove they do. A kind that overrides a door
(DocumentHandler's get, put, edit, search and pieces; a kind module's tag or
get) can read or write past the gate without any test noticing. This sweep
reads the source of every core kind handler class and of DocumentHandler, from
each public method down through the methods those classes define, and fails
on:

- a write (a Content put, edit, retire, restore, tag or link, or any call
  handed the open Content from a write door) that no ``gate.check_write``
  reached first on that path through the code;
- a read (a Content get, find, links, history, tags or vectors; ``_read``,
  ``_find``; any call handed the open Content) in a method where neither that
  method nor a caller on the way down judges records through the gate
  (``gate.check_read``, ``readable``, ``nameable``, or the base door's
  gated ``_resolve``/``records``). A method's own name does not count for
  itself: an override of ``_resolve`` calling ``super()._resolve`` on one
  branch must still judge the rows of its other branch.

The base class is the pipeline's own implementation, covered by the gate
suites above, so a call into it is opaque here: neither storage nor a gate,
except the two gated readers named above.

A gate call can still be the wrong one: a listing that judges the rows its
query produced as records the caller named (``asked=True``) skips the
credential's per-id verdict (gr8888540). The last test runs every core kind's
listing doors on a database, under a credential that refuses one record.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Iterator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.content import gate, registry
from precis.content.document import DocumentHandler
from precis.content.handler import ConnectionSource, ContentHandler
from precis.testing.content import ACTOR, register_type, registry_rows

#: Names a door binds the open Content (or a Content that writes) to.
CONTENT_NAMES = frozenset({"content", "writer"})
READS = frozenset({"get", "find", "links", "history", "tags", "vectors"})
WRITES = frozenset({"put", "edit", "retire", "restore", "tag", "link"})
#: The handler's own storage primitives.
SELF_READS = frozenset({"_read", "_find", "_content"})
#: Gate calls that judge records for a read.
GATE_READS = frozenset({"check_read", "readable", "nameable"})
#: Gated readers of the base door: a call to one judges what it returns.
BASE_GATED_READERS = frozenset({"_resolve", "records"})
#: Doors that write: an opaque call handed the open Content there is a write.
WRITE_VERBS = frozenset({"put", "edit", "tag", "link", "delete"})


@dataclass
class _State:
    #: A gate.check_write ran on every path to here.
    written: bool = False


@dataclass
class _Sweep:
    """One sweep over the methods of one class's MRO (base excluded)."""

    methods: dict[str, ast.FunctionDef]
    verb: str = ""
    found: list[str] = field(default_factory=list)
    #: (method, judged, written on entry) -> written on exit.
    _seen: dict[tuple[str, bool, bool], bool] = field(default_factory=dict)
    #: Per method on the current path: judged by a caller on the way down.
    _inherited: dict[str, bool] = field(default_factory=dict)
    #: The states at each return of the methods being walked.
    _returns: list[list[_State]] = field(default_factory=list)

    # ---- classification -------------------------------------------------

    @staticmethod
    def _receiver(call: ast.Call) -> tuple[str, str] | None:
        """(receiver, attribute) of ``x.attr(...)``: self, super, content or other."""
        if not isinstance(call.func, ast.Attribute):
            return None
        value, attr = call.func.value, call.func.attr
        if isinstance(value, ast.Name):
            if value.id == "self":
                return "self", attr
            if value.id in CONTENT_NAMES:
                return "content", attr
            return value.id, attr
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            if value.func.id == "super":
                return "super", attr
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "self"
            and value.func.attr == "_content"
        ):
            return "content", attr
        return "other", attr

    def _read_gate(self, call: ast.Call, skip: str) -> bool:
        target = self._receiver(call)
        if target is None:
            return False
        who, attr = target
        if who == "gate":
            return attr in GATE_READS
        if attr in BASE_GATED_READERS and attr != skip and who in ("self", "super"):
            return True
        return False

    @staticmethod
    def _hands_content(call: ast.Call) -> bool:
        values = [*call.args, *(keyword.value for keyword in call.keywords)]
        return any(
            isinstance(value, ast.Name) and value.id in CONTENT_NAMES
            for value in values
        )

    def _gates_in(self, node: ast.AST, skip: str) -> bool:
        return any(
            isinstance(call, ast.Call) and self._read_gate(call, skip)
            for call in ast.walk(node)
        )

    # ---- walking ----------------------------------------------------------

    def run(self, name: str) -> None:
        self.verb = name
        self._method(name, judged=False, state=_State())

    def _method(self, name: str, *, judged: bool, state: _State) -> _State:
        """Walk one local method; return the write state on its way out."""
        node = self.methods[name]
        key = (name, judged, state.written)
        if key in self._seen:
            return _State(self._seen[key])
        # A recursive call sees the entry state until the walk finishes.
        self._seen[key] = state.written
        outer = self._inherited.get(name)
        self._inherited[name] = judged
        self._returns.append([])
        try:
            judged = judged or self._gates_in(node, skip=name)
            out = self._block(node.body, name, judged, _State(state.written))
            exits = _merge(out, *self._returns[-1])
        finally:
            self._returns.pop()
            if outer is None:
                del self._inherited[name]
            else:
                self._inherited[name] = outer
        written = exits.written if exits is not None else state.written
        self._seen[key] = written
        return _State(written)

    def _block(
        self, body: Sequence[ast.stmt], name: str, judged: bool, state: _State
    ) -> _State | None:
        """Walk statements in order; None when every path left the block."""
        current: _State | None = state
        for statement in body:
            if current is None:
                return None
            current = self._statement(statement, name, judged, current)
        return current

    def _statement(
        self, node: ast.stmt, name: str, judged: bool, state: _State
    ) -> _State | None:
        if isinstance(node, ast.If):
            self._expression(node.test, name, judged, state)
            return _merge(
                self._block(node.body, name, judged, _State(state.written)),
                self._block(node.orelse, name, judged, _State(state.written)),
            )
        if isinstance(node, ast.For | ast.AsyncFor | ast.While):
            head = node.iter if isinstance(node, ast.For | ast.AsyncFor) else node.test
            self._expression(head, name, judged, state)
            self._block(node.body, name, judged, _State(state.written))
            self._block(node.orelse, name, judged, _State(state.written))
            return state
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                self._expression(item.context_expr, name, judged, state)
            return self._block(node.body, name, judged, state)
        if isinstance(node, ast.Try):
            body = self._block(node.body, name, judged, _State(state.written))
            exits = [body]
            for handler in node.handlers:
                exits.append(
                    self._block(handler.body, name, judged, _State(state.written))
                )
            after = _merge(*exits)
            if node.finalbody:
                after = self._block(
                    node.finalbody, name, judged, after or _State(state.written)
                )
            return after
        if isinstance(node, ast.Return | ast.Raise):
            for child in ast.iter_child_nodes(node):
                self._expression(child, name, judged, state)
            if isinstance(node, ast.Return):
                self._returns[-1].append(_State(state.written))
            return None
        if isinstance(node, ast.FunctionDef):
            # A nested helper runs where it is called; walk it here, in place.
            self._block(node.body, name, judged, _State(state.written))
            return state
        self._expression(node, name, judged, state)
        return state

    def _expression(
        self, node: ast.AST, name: str, judged: bool, state: _State
    ) -> None:
        for call in _calls(node):
            self._call(call, name, judged, state)

    def _call(self, call: ast.Call, name: str, judged: bool, state: _State) -> None:
        target = self._receiver(call)
        where = f"{self.verb} -> {name} line {call.lineno}"
        if target is not None:
            who, attr = target
            if who == "gate" and attr == "check_write":
                state.written = True
                return
            if (
                who in ("self", "super")
                and attr in self.methods
                and not (who == "super" and attr == name)
            ):
                # A local method inherits a judgement made on the way down,
                # but never its own: a call to _resolve does not vouch for
                # the reads inside _resolve.
                inherited = self._inherited.get(name, False) or self._gates_in(
                    self.methods[name], skip=attr
                )
                out = self._method(attr, judged=inherited, state=state)
                state.written = state.written or out.written
                return
            if who == "content" and attr in WRITES and not state.written:
                self.found.append(f"{where}: Content.{attr} without gate.check_write")
                return
            if (
                (who == "content" and attr in READS)
                or (who == "self" and attr in SELF_READS)
            ) and not judged:
                self.found.append(f"{where}: {attr} read, no gate judges it")
                return
        if self._hands_content(call):
            if not judged and not self._read_gate(call, name):
                self.found.append(f"{where}: Content handed on, no gate judges it")
            elif self.verb in WRITE_VERBS and not state.written:
                self.found.append(
                    f"{where}: Content handed on in a write door without gate.check_write"
                )


def _merge(*states: _State | None) -> _State | None:
    live = [state for state in states if state is not None]
    if not live:
        return None
    return _State(all(state.written for state in live))


def _calls(node: ast.AST) -> Iterator[ast.Call]:
    """Calls in evaluation order: arguments before the call they feed."""
    if isinstance(node, ast.Lambda | ast.FunctionDef):
        return
    for child in ast.iter_child_nodes(node):
        yield from _calls(child)
    if isinstance(node, ast.Call):
        yield node


def _class_node(cls: type) -> ast.ClassDef:
    lines, start = inspect.getsourcelines(cls)
    tree = ast.parse(textwrap.dedent("".join(lines)))
    ast.increment_lineno(tree, start - 1)  # report the file's line numbers
    node = tree.body[0]
    assert isinstance(node, ast.ClassDef)
    return node


def sweep(classes: Sequence[ast.ClassDef]) -> list[str]:
    """The ungated storage reaches of the public methods of ``classes``.

    ``classes`` is an MRO, most derived first, without ContentHandler.
    """
    methods: dict[str, ast.FunctionDef] = {}
    for node in reversed(classes):
        for item in node.body:
            if isinstance(item, ast.FunctionDef):
                methods[item.name] = item
    found: list[str] = []
    for name in sorted(methods):
        if name.startswith("_"):
            continue
        run = _Sweep(methods)
        run.run(name)
        found.extend(run.found)
    return found


def _mro(cls: type[ContentHandler]) -> list[ast.ClassDef]:
    return [
        _class_node(base)
        for base in cls.__mro__
        if issubclass(base, ContentHandler) and base is not ContentHandler
    ]


def _handlers() -> list[type[ContentHandler]]:
    classes = {registry.handler_class(kind) for kind in registry.entries()}
    return sorted({*classes, DocumentHandler}, key=lambda cls: cls.__qualname__)


@pytest.mark.parametrize("cls", _handlers(), ids=lambda cls: cls.__qualname__)
def test_no_door_of_a_core_kind_reaches_storage_without_a_gate(
    cls: type[ContentHandler],
) -> None:
    assert sweep(_mro(cls)) == []


# The shape d747beb29 had: an override that resolves a piece without judging
# it, and an append that writes pieces with no check_write. The sweep must
# name both.
_UNGATED = """
class Ungated:
    def _resolve(self, handle, *, comments=False):
        original = self._read(handle, follow=False)
        if not original or original[0].type not in self.piece_types:
            return super()._resolve(handle, comments=comments)
        return original[0], ""

    def get(self, *, id=None):
        with self._request() as content:
            row, _ = self._resolve(id)
            return self._read(row.id)

    def put(self, *, id=None, pieces=None, text=None):
        if pieces is None:
            return super().put(text=text)
        with self._request() as content:
            thing, _ = self._resolve(id)
            self._append(content, thing, pieces)

    def _append(self, content, thing, pieces):
        for piece in pieces:
            content.put("piece", text=piece, under=thing.id)
"""

_GATED = """
class Gated:
    def _resolve(self, handle, *, comments=False):
        original = self._read(handle, follow=False)
        if not original or original[0].type not in self.piece_types:
            return super()._resolve(handle, comments=comments)
        if not gate.readable(self._principal(), original[0], door=self, asked=True):
            raise NotFound(handle)
        return original[0], ""

    def get(self, *, id=None):
        with self._request() as content:
            row, _ = self._resolve(id)
            return self._read(row.id)

    def put(self, *, id=None, pieces=None, text=None):
        if pieces is None:
            return super().put(text=text)
        with self._request() as content:
            thing, _ = self._resolve(id)
            gate.check_write(self._principal(), gate.Write("put"), door=self, content=content)
            self._append(content, thing, pieces)

    def _append(self, content, thing, pieces):
        for piece in pieces:
            content.put("piece", text=piece, under=thing.id)
"""


def _parsed(source: str) -> list[ast.ClassDef]:
    node = ast.parse(source).body[0]
    assert isinstance(node, ast.ClassDef)
    return [node]


def test_the_sweep_names_an_ungated_override_and_passes_its_gated_form() -> None:
    found = sweep(_parsed(_UNGATED))
    assert any("get -> _resolve" in line and "_read read" in line for line in found)
    assert any(
        "put -> _append" in line and "Content.put without gate.check_write" in line
        for line in found
    )
    assert sweep(_parsed(_GATED)) == []


# ── every listing door under a credential that refuses one record ────────────

_LISTED = "gate-sweep-listed"
_WORD = "quokkasweep"


@pytest.mark.db
@pytest.mark.parametrize("cls", _handlers(), ids=lambda cls: cls.__qualname__)
def test_no_listing_door_shows_a_record_the_credential_refuses(
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    cls: type[ContentHandler],
) -> None:
    """A listing's rows are produced by a query, not named by the caller:
    the credential's per-id verdict applies to each (gr8888540). For every
    core kind: search without q, search by word, and the /open listing where
    the kind serves one; the refused record is never listed."""
    if cls is DocumentHandler:
        pytest.skip("not a kind; tests/test_content_document.py lists its things")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    known = registry_rows(content_db)
    for slug, code in ((cls.type, cls.code), (cls.comment_type, None)):
        if slug is not None and slug not in known:
            register_type(content_db, type=slug, code=code or f"{cls.code}x")
    content = Content(content_db, actor=ACTOR)
    open_tags = ["alert-state:open"] if cls.type == "alert" else []
    rows = [
        content.put(
            cls.type,
            title=f"Listed {name}",
            text=f"{_WORD} {name}",
            tags=[_LISTED, *open_tags],
            data={"level": "human"} if cls.type == "seal" else None,
        )
        for name in ("shown", "refused")
    ]
    shown, refused = rows
    if cls.type == "seal":
        from precis.docstore.core import pin_seal

        for row in rows:
            pin_seal(content, row, content.put("memory", text="Target"))
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    door = cls(cast(ConnectionSource, pool), actor=ACTOR)

    def judge(kind: str, id: int) -> bool:
        return id != refused.id

    listings = [
        lambda: door.search(tags=[_LISTED]),
        lambda: door.search(q=_WORD, mode="words"),
    ]
    if cls.terminal_statuses or cls.type == "alert":
        listings.append(lambda: door.get(id="/open", limit=100))
    with gate.credential(judge):
        for listing in listings:
            body = listing().body
            assert refused.handle not in body and "Listed refused" not in body, body
            assert shown.handle in body, body
        page, _ = door.find_records(tags=[_LISTED])
        assert [row.id for row in page] == [shown.id]
