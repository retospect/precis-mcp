"""A brand-new kind lands beside the others and breaks nobody's tests.

The throwaway kind here is what a kind lane on a cheap model might write: no
old handler in boot and no old wrapper, a data key named ``reason``, a
docstring that mentions ``precis.store``, and records that are not a plain
titled text. The seam owes such a kind three things: every other kind's
shared tests stay green, a failure of one kind shows in that kind's cases
only, and the kind's own state is reported exactly (declared, not served).
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import re
import runpy
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock

import psycopg
import pytest

import precis.content.kinds as kinds_package
import precis.mcpd.kinds as wrappers_package
import tests.test_copied_database_gate as gate_tests
from precis.content import registry
from precis.content.handler import ContentHandler
from precis.dispatch import Hub, _try
from precis.protocol import Handler, KindSpec
from precis.store import Store
from precis.testing.content import (
    check_core_kind,
    check_declarations,
    check_wrapper,
    core_wrapper,
    declared_arguments,
    kind_state,
    modules_on_path,
    seed_for,
    seed_words,
    unserved_reasons,
)

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "scripts/gen_mcpd_wrappers.py"
SHARED = ("tests/test_mcpd_wrapper_core.py", "tests/test_copied_database_gate.py")

BRANDNEW = '''"""A brand-new kind: nothing lists it but this module.

It never stored anything through precis.store, and may say so here.
"""

from collections.abc import Mapping
from typing import ClassVar

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class BrandnewHandler(ContentHandler):
    """A note that says why it exists."""

    type = "brandnew"
    code = "zb"
    data_keys: ClassVar[frozenset[str]] = frozenset({"reason"})
    data_docs: ClassVar[Mapping[str, str]] = {
        "reason": 'Why the note exists; any JSON value, e.g. "audit".'
    }
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Brandnew",
        description="A brand-new kind.",
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        edit_modes=ContentHandler.edit_modes,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
'''

# What the kind's own test module, tests/test_content_brandnew.py, would hold.
SEED = '''"""The brandnew kind's own seed: its records are not a plain titled text."""

from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.testing.content import ACTOR


def seed(connection: Any) -> Record:
    return Content(connection, actor=ACTOR).put(
        "brandnew", text="Reasoned brandnew body", data={"reason": "audit"}
    )
'''

# Reads cleanly from source, and cannot be imported.
FAILING = (
    BRANDNEW.replace("brandnew", "failing")
    .replace("Brandnew", "Failing")
    .replace('"zb"', '"zf"')
    .replace(
        "from collections.abc import Mapping",
        'raise RuntimeError("this kind module is broken")\n'
        "from collections.abc import Mapping",
    )
)
UNREADABLE = "def (:\n"


def _generate(kind: str, out: Path) -> None:
    generate = runpy.run_path(str(GENERATOR))["main"]
    arguments = ["--core", "--kind", kind, "--out", str(out)]
    assert generate(arguments) == 0
    assert generate([*arguments, "--check"]) == 0


def _landed(root: Path) -> Path:
    """A directory as the plugin reads it: the brandnew kind, wrapper and seed."""
    (root / "seeds").mkdir(parents=True)
    (root / "seeds" / "test_content_brandnew.py").write_text(SEED, encoding="utf-8")
    with modules_on_path(kinds_package, root / "kinds", {"brandnew": BRANDNEW}):
        _generate("brandnew", root / "wrappers")
    return root


@pytest.fixture
def brandnew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The brand-new kind in this process: module, generated wrapper, own seed."""
    root = _landed(tmp_path / "landed")
    name = "tests.test_content_brandnew"
    spec = importlib.util.spec_from_file_location(
        name, root / "seeds" / "test_content_brandnew.py"
    )
    assert spec is not None and spec.loader is not None
    seeds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seeds)
    monkeypatch.setitem(sys.modules, name, seeds)
    with (
        modules_on_path(kinds_package, root / "kinds"),
        modules_on_path(wrappers_package, root / "wrappers"),
    ):
        yield "brandnew"


def _variant(tmp_path: Path, name: str, modules: dict[str, str]) -> Any:
    """A context that puts variant kind modules on the scan path."""
    return modules_on_path(kinds_package, tmp_path / name, modules)


# ── finding 1: a brand-new kind is declared, and says so ─────────────


def test_a_brand_new_kind_is_registered_and_declared(brandnew: str) -> None:
    entry = registry.entries()[brandnew]
    assert (entry.code, entry.storage) == ("zb", "core")
    assert not registry.broken()
    assert kind_state(brandnew) == "declared"
    assert unserved_reasons(brandnew) == [
        "boot lists no old handler for it",
        "precis.mcpd.kinds.KINDS holds no old wrapper for it",
    ]
    assert all(kind_state(kind) == "served" for kind in ("memory", "seal", "todo"))


@pytest.mark.db
def test_the_check_reports_a_brand_new_kinds_state_exactly(
    brandnew: str, store: Store, content_db: psycopg.Connection[Any]
) -> None:
    message = (
        "brandnew is declared, not served: boot lists no old handler for it; "
        "precis.mcpd.kinds.KINDS holds no old wrapper for it"
    )
    with pytest.raises(AssertionError, match=re.escape(message)):
        check_core_kind(brandnew, store, content_db)
    assert check_core_kind(brandnew, store, content_db, expect="declared") == "declared"


@pytest.mark.db
def test_a_served_kind_is_not_passed_off_as_declared(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with pytest.raises(AssertionError, match="memory is served, not declared"):
        check_core_kind("memory", store, content_db, expect="declared")


# ── finding 2: the declared_arguments hook returns additions ─────────


def _additions(cls: type[ContentHandler], verb: str) -> set[str]:
    added: set[str] = set()
    if verb in ("put", "edit"):
        added |= cls.data_keys
    if verb == "put" and cls.comment_type is not None:
        added.add("id")
    if verb == "edit" and cls.type == "todo":
        added.add("parent")
    if verb == "search":
        added.add("sort")
        if cls.comment_type:
            added.add("root")
        if cls.type == "todo":
            added.add("doable")
        if cls.type == "memory":
            added.add("sealed")
    if verb == "put" and cls.placeable:
        added.add("parent_id")
    if verb == "tag" and cls.comment_type is not None and cls.tag is ContentHandler.tag:
        added.add("reason")
    if verb == "get" and (cls.terminal_statuses or cls.page_links):
        added.add("offset")
    return added


@pytest.mark.parametrize("form", ["additions", "full"])
@pytest.mark.parametrize("kind", ["memory", "seal", "todo"])
def test_the_parity_check_holds_for_a_handler_with_the_hook(
    kind: str, form: str
) -> None:
    """Consumer finding: with the hook present the kit took its keys as the
    whole set, and a hook that returns the additions failed parity for every
    kind. The contract is additions; repeating the door's own parameters is
    harmless."""
    base = registry.handler_class(kind)
    plain = {
        verb: declared_arguments(base, verb) for verb in ("get", "put", "edit", "tag")
    }

    def hook(cls: type[ContentHandler], verb: str) -> set[str]:
        added = _additions(cls, verb)
        return added if form == "additions" else added | plain.get(verb, set())

    hooked: type[ContentHandler] = type(
        "Hooked", (base,), {"declared_arguments": classmethod(hook)}
    )
    for verb, expected in plain.items():
        assert declared_arguments(hooked, verb) == expected, (kind, verb)
    assert check_wrapper(kind, hooked) is core_wrapper(kind).WRAPPER


# ── finding 3: the kind's own seed ───────────────────────────────────


@pytest.mark.db
def test_shared_tests_put_a_kinds_own_seed(
    brandnew: str, content_db: psycopg.Connection[Any]
) -> None:
    row = seed_for(brandnew)(content_db)
    assert row.type == "brandnew" and row.data == {"reason": "audit"}
    assert seed_words(row) in str(row.text)
    plain = seed_for("memory")(content_db)
    assert plain.type == "memory" and plain.title == "Plain memory"


# ── finding 4: a stored key named like a retired call argument ───────


def test_a_data_key_may_be_named_reason(brandnew: str) -> None:
    handler = registry.handler_class(brandnew)
    assert handler.data_keys == {"reason"}
    assert "reason" in declared_arguments(handler, "put")
    check_wrapper(brandnew, handler)


# ── finding 5: imports are read, not text ────────────────────────────


def test_a_docstring_may_name_the_old_store(brandnew: str) -> None:
    handler = registry.handler_class(brandnew)
    assert "precis.store" in str(sys.modules[handler.__module__].__doc__)
    check_declarations(brandnew, handler)


@pytest.mark.parametrize(
    "line",
    [
        "from precis.store import Store",
        "import precis.store.pool",
        "from precis import store",
    ],
)
def test_an_import_of_the_old_store_is_refused(tmp_path: Path, line: str) -> None:
    source = BRANDNEW.replace(
        "from precis.protocol import KindSpec",
        f"from precis.protocol import KindSpec\n{line}  # noqa: F401",
    )
    with _variant(tmp_path, "kinds", {"brandnew": source}):
        handler = registry.handler_class("brandnew")
        with pytest.raises(AssertionError, match="imports the old store"):
            check_declarations("brandnew", handler)


def test_a_shared_base_cannot_bring_the_old_store_in(tmp_path: Path) -> None:
    base = (
        '"""A base that reaches for the old store."""\n\n'
        "from precis.content.handler import ContentHandler\n"
        "from precis.store import Store  # noqa: F401\n\n\n"
        "class Shared(ContentHandler):\n"
        '    """Shared declarations."""\n'
    )
    source = BRANDNEW.replace(
        "from precis.protocol import KindSpec",
        f"from {registry.PACKAGE}._base import Shared\n"
        "from precis.protocol import KindSpec",
    ).replace("class BrandnewHandler(ContentHandler)", "class BrandnewHandler(Shared)")
    with _variant(tmp_path, "kinds", {"_base": base, "brandnew": source}):
        handler = registry.handler_class("brandnew")
        with pytest.raises(AssertionError, match=r"kinds\._base imports the old store"):
            check_declarations("brandnew", handler)


# ── finding 8: the gate reads the core handler's requirements ────────


class OldBrandnew(Handler):
    """What boot would list for the kind: an old class with its own needs."""

    spec: ClassVar[KindSpec] = KindSpec(
        kind="brandnew",
        title="Brandnew",
        description="Old layout.",
        requires_env=("OLD_BRANDNEW_KEY",),
    )

    def __init__(self, **kwargs: Any) -> None:
        raise AssertionError("the old class was constructed")


def test_the_old_classes_requirements_do_not_gate_a_selected_core_kind(
    brandnew: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OLD_BRANDNEW_KEY", raising=False)
    hub = Hub(store=Mock())
    # Not selected: the old class is what would run, and its key is missing.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    assert _try(OldBrandnew, hub=hub) is None
    assert hub.loadabilities[brandnew].reason == "missing OLD_BRANDNEW_KEY"
    # Selected: the core handler runs, and it needs no key.
    monkeypatch.setenv("PRECIS_CORE_KINDS", brandnew)
    built = _try(OldBrandnew, hub=hub)
    assert type(built) is registry.handler_class(brandnew)
    assert hub.loadabilities[brandnew].loaded


def test_a_core_kinds_own_requirement_gates_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = BRANDNEW.replace(
        "uses_legacy_content=False,",
        'uses_legacy_content=False,\n        requires_env=("BRANDNEW_KEY",),',
    )
    monkeypatch.setattr(
        OldBrandnew, "spec", KindSpec(kind="brandnew", title="B", description="Old.")
    )
    monkeypatch.delenv("BRANDNEW_KEY", raising=False)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "brandnew")
    with _variant(tmp_path, "kinds", {"brandnew": source}):
        hub = Hub(store=Mock())
        assert _try(OldBrandnew, hub=hub) is None
        assert hub.loadabilities["brandnew"].reason == "missing BRANDNEW_KEY"
        monkeypatch.setenv("BRANDNEW_KEY", "set")
        assert type(_try(OldBrandnew, hub=Hub(store=Mock()))).__name__ == (
            "BrandnewHandler"
        )


# ── the gate file's database cases, for a declared kind ──────────────


def _database_cases() -> list[str]:
    """Every database test of the gate file that takes a kind."""
    return sorted(
        name
        for name, test in vars(gate_tests).items()
        if name.startswith("test_")
        and callable(test)
        and "kind" in inspect.signature(test).parameters
        and any(mark.name == "db" for mark in getattr(test, "pytestmark", []))
    )


def test_the_gate_file_has_database_cases_per_kind() -> None:
    assert len(_database_cases()) >= 6, _database_cases()


@pytest.mark.db
@pytest.mark.parametrize("name", _database_cases())
def test_each_database_case_of_the_gate_holds_for_a_declared_kind(
    name: str,
    brandnew: str,
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fresh-interpreter runs below leave the database cases out. Each is
    called here for the brand-new kind, as pytest would call it, so the
    branch a declared kind takes in the shared file runs on a real database."""
    test = getattr(gate_tests, name)
    given: dict[str, Any] = {
        "store": store,
        "content_db": content_db,
        "monkeypatch": monkeypatch,
        "kind": brandnew,
    }
    for mark in test.pytestmark:
        if mark.name == "parametrize" and isinstance(mark.args[0], str):
            given.setdefault(mark.args[0], list(mark.args[1])[0])
    try:
        test(**{name: given[name] for name in inspect.signature(test).parameters})
    finally:
        # As the gate file's own store fixture does: the real pool goes back
        # before the store fixture closes it.
        monkeypatch.undo()


# ── acceptance: the shared files, as a lane sees them ────────────────


def _shared_tests(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    """Run the database-free shared tests in a fresh interpreter with the
    directory's kinds landed."""
    environment = {**os.environ, "PRECIS_TEST_EXTRA_KINDS": str(root)}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.extra_kinds_plugin",
            "-p",
            "no:cacheprovider",
            "-m",
            "not db",
            "-q",
            "-rf",
            "--tb=line",
            *SHARED,
            *extra,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=900,
        check=False,
    )


def _summary(done: subprocess.CompletedProcess[str]) -> tuple[int, list[str]]:
    """``(passed, failed test ids)`` from a quiet pytest run."""
    passed = re.search(r"(\d+) passed", done.stdout)
    failed = re.findall(r"^FAILED (\S+)", done.stdout, re.MULTILINE)
    return (int(passed[1]) if passed else 0), failed


def test_the_shared_tests_stay_green_with_a_brand_new_kind_landed(
    tmp_path: Path,
) -> None:
    """Consumer finding: one brand-new kind module plus its wrapper gave ten
    KeyError failures in the two shared files, some in other kinds' cases."""
    root = _landed(tmp_path / "landed")
    done = _shared_tests(root)
    passed, failed = _summary(done)
    assert done.returncode == 0 and not failed, (
        done.stdout[-4000:] + done.stderr[-2000:]
    )
    own = _shared_tests(root, "-k", "brandnew")
    own_passed, own_failed = _summary(own)
    assert own.returncode == 0 and not own_failed, own.stdout[-4000:]
    # The kind has cases of its own in both files, and they are part of the run.
    assert 0 < own_passed < passed


def test_a_broken_kind_fails_only_its_own_cases(tmp_path: Path) -> None:
    """One kind module that cannot be imported, and one that cannot even be
    read, beside a good brand-new kind: every failure names the broken kind,
    and collection does not fail for anybody."""
    root = _landed(tmp_path / "landed")
    (root / "kinds" / "failing.py").write_text(FAILING, encoding="utf-8")
    (root / "kinds" / "unreadable.py").write_text(UNREADABLE, encoding="utf-8")
    done = _shared_tests(root)
    passed, failed = _summary(done)
    assert "error" not in done.stdout.splitlines()[-1].lower(), done.stdout[-4000:]
    assert done.returncode == 1 and failed, done.stdout[-4000:] + done.stderr[-2000:]
    strangers = [test for test in failed if "failing" not in test]
    assert not strangers, strangers
    assert passed > len(failed)
