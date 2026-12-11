"""The core kinds are discovered, and a kind lands as its own files only.

A throwaway kind (one module on the scan path and its generated wrapper)
passes every check a core kind owes, with no repository file changed. The
guards hold the rule that the kind's own module is the only place that says
the kind exists. The kinds served today pass the same check from their own
test files (``test_<kind>_is_a_core_kind`` in ``tests/test_content_<kind>.py``).
"""

from __future__ import annotations

import ast
import logging
import os
import re
import runpy
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Any

import psycopg
import pytest
from mcp_dispatch import GET, Plugin, action

import precis.content as api
import precis.content.kinds as kinds_package
import precis.mcpd.kinds as wrappers_package
from precis.content import registry
from precis.content.handler import ContentHandler
from precis.derive.policy import GENERIC, for_type
from precis.mcpd import _inventory as inventory
from precis.protocol import Handler, KindSpec
from precis.store import Store
from precis.testing.content import check_core_kind, modules_on_path, served_copied

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "scripts/gen_mcpd_wrappers.py"

EXAMPLE = '''"""A throwaway kind: this module is all that says it exists."""

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class ExampleHandler(ContentHandler):
    """A record with one writable data key."""

    type = "example"
    code = "zx"
    data_keys = frozenset({"detail"})
    data_docs = {"detail": 'Free detail; any JSON value, e.g. "x".'}
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Example",
        description="A throwaway kind.",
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


#: Plugin modules the entry-point tests create; none may outlive its test.
PLUGIN_MODULES = (
    "example_plugin",
    "clash_plugin",
    "code_plugin",
    "nested_plugin",
    "remark_plugin",
    "remark_plugin_again",
)


class OldExample(Handler):
    """What the throwaway kind was on the old layout: boot lists kinds by these."""

    spec = KindSpec(kind="example", title="Example", description="Old layout.")


class OldExampleWrapper(Plugin):
    """The wrapper the throwaway kind had on the old layout."""

    @action(GET, kinds=["example"])
    def get(self, call: Any, *, id: str) -> str:
        """Read one.

        Args:
            id: Its handle, e.g. "zx1".
        """
        return ""


@pytest.fixture(autouse=True)
def _fresh_registry() -> Iterator[None]:
    """Each test discovers anew, and leaves no throwaway plugin module behind."""
    registry.clear()
    yield
    for name in PLUGIN_MODULES:
        sys.modules.pop(name, None)
    registry.clear()


@pytest.fixture
def example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The throwaway kind: its module, and the wrapper the generator writes."""
    out = tmp_path / "wrappers"
    with modules_on_path(kinds_package, tmp_path / "kinds", {"example": EXAMPLE}):
        generate = runpy.run_path(str(GENERATOR))["main"]
        arguments = ["--core", "--kind", "example", "--out", str(out)]
        assert generate(arguments) == 0
        assert generate([*arguments, "--check"]) == 0
        # Until boot and the wrapper table read the registry, a kind is listed
        # by what it was on the old layout; the throwaway kind brings stand-ins.
        monkeypatch.setitem(wrappers_package.KINDS, "example", OldExampleWrapper)
        with modules_on_path(wrappers_package, out):
            yield "example"


# ── (a) a kind is its own files ──────────────────────────────────────


def test_a_kind_module_is_found_without_being_imported(tmp_path: Path) -> None:
    with modules_on_path(kinds_package, tmp_path / "kinds", {"example": EXAMPLE}):
        entry = registry.entries()["example"]
        assert entry == registry.KindEntry(
            kind="example",
            code="zx",
            storage="core",
            handler=(f"{registry.PACKAGE}.example", "ExampleHandler"),
        )
        assert entry.handler[0] not in sys.modules
        assert registry.handler_class("example").__name__ == "ExampleHandler"
        assert entry.handler[0] in sys.modules
    assert "example" not in registry.entries()
    assert entry.handler[0] not in sys.modules


def test_every_reader_sees_the_new_kind(
    example: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = registry.handler_class(example)
    assert inventory.content_handlers()[example] is handler
    assert for_type(example) is GENERIC
    monkeypatch.setenv("PRECIS_CORE_KINDS", example)
    assert api.core_kinds() == {example}
    assert api.core_kind_for(example) == example


@pytest.mark.db
def test_a_throwaway_kind_is_served_on_a_copied_database_with_no_file_changed(
    example: str, store: Store, content_db: psycopg.Connection[Any]
) -> None:
    check_core_kind(example, store, content_db, legacy=OldExample)


@pytest.mark.db
def test_the_throwaway_kind_writes_and_reads_through_the_runtime(
    example: str, store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied(example, store, content_db, legacy=OldExample) as (
        runtime,
        recording,
    ):
        body, failed = runtime.dispatch_with_status(
            "put", {"kind": example, "text": "A stored example", "detail": "kept"}
        )
        assert not failed, body
        body, failed = runtime.dispatch_with_status(
            "search", {"kind": example, "q": "stored", "mode": "words"}
        )
        assert not failed and "A stored example" in body, body
        # The old tables are gone for this transaction, whoever asks.
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute("SELECT 1 FROM public.refs LIMIT 1")
        with pytest.raises(AssertionError, match="old store call get_ref"):
            store.get_ref(kind=example, id=1)


# ── (b) the guards ───────────────────────────────────────────────────


def _handler_classes() -> dict[tuple[str, str], Path]:
    """Every class under src/ that descends from ContentHandler and has a
    ``spec``, by ``(module, class name)``. Read from source by base-class
    name, so a module nothing imports is still found."""
    classes: list[tuple[str, str, set[str], bool, Path]] = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        module = ".".join(path.relative_to(ROOT / "src").with_suffix("").parts)
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = {
                base.id if isinstance(base, ast.Name) else base.attr
                for base in node.bases
                if isinstance(base, ast.Name | ast.Attribute)
            }
            has_spec = any(
                registry._assignment(statement)[0] == "spec" for statement in node.body
            )
            classes.append((module, node.name, bases, has_spec, path))
    descendants = {"ContentHandler"}
    while True:
        grown = descendants | {
            name for _, name, bases, _, _ in classes if bases & descendants
        }
        if grown == descendants:
            break
        descendants = grown
    return {
        (module, name): path
        for module, name, bases, has_spec, path in classes
        if has_spec and bases & descendants
    }


def test_every_content_handler_with_a_spec_is_a_registered_kind() -> None:
    registered = {entry.handler for entry in registry.entries().values()}
    stray = {
        f"{module}.{name} ({path.relative_to(ROOT)})"
        for (module, name), path in _handler_classes().items()
        if (module, name) not in registered
    }
    assert not stray, (
        "a ContentHandler subclass with a spec lives outside "
        f"{registry.PACKAGE} and the {registry.GROUP} entry points: {sorted(stray)}"
    )
    assert registered, "no core kind was found"


def _built_in(entry: registry.KindEntry) -> bool:
    """A kind of the package; an entry-point kind is loaded, not read."""
    return entry.handler[0].startswith(f"{registry.PACKAGE}.")


def test_each_kind_is_read_from_source_and_matches_its_class() -> None:
    assert any(_built_in(entry) for entry in registry.entries().values())
    for kind, entry in registry.entries().items():
        module = entry.handler[0]
        cls = registry.handler_class(kind)
        assert issubclass(cls, ContentHandler)
        assert (cls.spec.kind, cls.code) == (kind, entry.code)
        assert entry.storage == "core"
        if not _built_in(entry):
            continue
        text = registry._source(module)
        assert text is not None, f"{module}: no source to read"
        assert registry._declared(text) == (entry.handler[1], kind, entry.code), (
            f"{module}: subclass ContentHandler by name, and write code and "
            "spec = KindSpec(kind=...) as string literals in the class body, so "
            "the kind is found without importing its module"
        )
        assert cls.__module__ == module


def test_a_built_in_kind_lives_in_the_kinds_package_under_its_own_name() -> None:
    plugins = {point.name for point in entry_points(group=registry.GROUP)}
    for kind, entry in registry.entries().items():
        if kind in plugins:
            continue
        assert entry.handler[0] == f"{registry.PACKAGE}.{kind.replace('-', '_')}", (
            f"{entry.handler[0]}: the module of core kind {kind!r} is named for it "
            f"and lives in {registry.PACKAGE}"
        )


def _cold_discovery(plugins: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Ask a fresh interpreter which kinds exist, and what that imported.

    An installed entry-point kind is loaded at discovery, by design, and it
    brings ContentHandler with it: both assertions are about the built-ins.
    ``plugins`` is a directory of installed distributions to put on the path.
    """
    program = (
        "import sys\n"
        "import precis.content as api\n"
        "from precis.content import registry\n"
        "found = registry.entries()\n"
        "prefix = registry.PACKAGE + '.'\n"
        "built_in = [e.handler[0] for e in found.values() if e.handler[0].startswith(prefix)]\n"
        "assert built_in\n"
        "loaded = [module for module in built_in if module in sys.modules]\n"
        "assert not loaded, loaded\n"
        "if len(built_in) == len(found):\n"
        "    assert 'precis.content.handler' not in sys.modules\n"
        "print(*found, *(e.handler[0] for e in found.values()))\n"
    )
    environment = dict(os.environ)
    if plugins is not None:
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(plugins), environment.get("PYTHONPATH")])
        )
    return subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        env=environment,
    )


def test_discovery_imports_no_kind_module() -> None:
    """Asking which kinds exist must not pay for any built-in handler's imports."""
    done = _cold_discovery()
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()


def test_no_built_in_kind_module_is_broken() -> None:
    """A kind module the registry had to leave out fails here, by name, and
    nowhere else: the other kinds' tests do not depend on it."""
    assert not registry.broken(), dict(registry.broken())


def _refused(directory: Path, modules: dict[str, str], message: str) -> None:
    """Each of the modules is left out with that reason; nothing else changes."""
    healthy = set(registry.entries())
    assert healthy and not registry.broken()
    with modules_on_path(kinds_package, directory, modules):
        broken = registry.broken()
        for name in modules:
            reason = broken.get(f"{registry.PACKAGE}.{name}")
            assert reason is not None and re.search(message, reason), dict(broken)
        # The kinds that were fine are still registered, and only they are.
        assert set(registry.entries()) == healthy
    assert not registry.broken()


def test_a_kind_module_that_cannot_be_read_takes_no_other_kind_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Consumer finding: one broken kind module stopped discovery, and with
    it collection and boot, for every kind."""
    caplog.set_level(logging.ERROR, logger=registry.__name__)
    _refused(tmp_path / "kinds", {"unreadable": "def (:\n"}, "SyntaxError")
    assert f"{registry.PACKAGE}.unreadable is not registered" in caplog.text
    # Its kind is unknown, so a switch that names it still stops the boot.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "unreadable")
    with modules_on_path(kinds_package, tmp_path / "again", {"unreadable": "def (:\n"}):
        with pytest.raises(ValueError, match="No content handler.*unreadable"):
            api.core_kinds()
        monkeypatch.setenv("PRECIS_CORE_KINDS", sorted(registry.entries())[0])
        assert api.core_kinds()


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ("raise KeyError('boom')\n", "KeyError"),
        ("raise ValueError('boom')\n", "ValueError"),
        (
            "class KindBroke(Exception):\n    pass\n\nraise KindBroke('boom')\n",
            "KindBroke",
        ),
    ],
)
def test_a_kind_module_that_raises_anything_on_import_is_left_out_with_its_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    source: str,
    error: str,
) -> None:
    """Import runs the module's own code, which can raise any error, a class of
    its own included; discovery names it in broken(), keeps the traceback in
    the log, and every other kind still loads and boots (gr8888353)."""
    caplog.set_level(logging.ERROR, logger=registry.__name__)
    _refused(tmp_path / "kinds", {"explodes": source}, error)
    [record] = [
        r for r in caplog.records if f"{registry.PACKAGE}.explodes" in r.getMessage()
    ]
    assert "is not registered" in record.getMessage()
    assert record.exc_info is not None
    assert getattr(record.exc_info[0], "__name__", None) == error
    healthy = sorted(registry.entries())
    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(healthy))
    with modules_on_path(kinds_package, tmp_path / "boot", {"explodes": source}):
        assert sorted(api.core_kinds()) == healthy


def test_two_modules_cannot_claim_one_kind(tmp_path: Path) -> None:
    again = EXAMPLE.replace('"zx"', '"zy"')
    _refused(
        tmp_path / "kinds",
        {"example": EXAMPLE, "example_again": again},
        "'example' is claimed by both",
    )


def test_two_kinds_cannot_claim_one_code(tmp_path: Path) -> None:
    other = EXAMPLE.replace('type = "example"', 'type = "other"')
    _refused(
        tmp_path / "kinds",
        {"example": EXAMPLE, "other": other},
        "code 'zx' is claimed by both",
    )


def test_a_kind_module_holds_exactly_one_handler(tmp_path: Path) -> None:
    _refused(
        tmp_path / "kinds",
        {"empty": '"""No handler here."""\n'},
        "exactly one ContentHandler",
    )


def test_a_helper_module_is_not_a_kind(tmp_path: Path) -> None:
    before = set(registry.entries())
    helpers = {"_shared": '"""Helpers."""\n'}
    with modules_on_path(kinds_package, tmp_path / "kinds", helpers):
        assert set(registry.entries()) == before


def test_the_hand_list_of_core_kinds_stays_deleted() -> None:
    assert not hasattr(api, "CORE_HANDLERS")
    named = []
    for directory in ("src", "scripts"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Name) and node.id == "CORE_HANDLERS") or (
                    isinstance(node, ast.Attribute) and node.attr == "CORE_HANDLERS"
                ):
                    named.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not named, f"CORE_HANDLERS is back; ask precis.content.registry: {named}"


def test_an_unknown_core_kind_still_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,no-such-kind")
    with pytest.raises(ValueError, match="No content handler.*no-such-kind"):
        api.core_kinds()


def test_an_empty_switch_does_not_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    assert api.core_kinds() == frozenset()
    assert registry._scan.cache_info().currsize == 0


# ── entry points ─────────────────────────────────────────────────────


def _offer(monkeypatch: pytest.MonkeyPatch, *points: EntryPoint) -> None:
    monkeypatch.setattr(registry, "entry_points", lambda **kwargs: list(points))
    registry.clear()


def test_an_entry_point_registers_a_kind_from_another_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "example_plugin.py").write_text(EXAMPLE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    _offer(
        monkeypatch,
        EntryPoint("example", "example_plugin:ExampleHandler", registry.GROUP),
    )
    assert registry.entries()["example"] == registry.KindEntry(
        kind="example",
        code="zx",
        storage="core",
        handler=("example_plugin", "ExampleHandler"),
    )
    assert registry.handler_class("example").__module__ == "example_plugin"


def test_a_built_in_wins_a_clash_and_a_broken_plugin_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    builtin = dict(registry.entries())
    taken = next(iter(builtin.values()))
    clash = EXAMPLE.replace('"example"', f'"{taken.kind}"')
    same_code = EXAMPLE.replace('"zx"', f'"{taken.code}"')
    (tmp_path / "clash_plugin.py").write_text(clash, encoding="utf-8")
    (tmp_path / "code_plugin.py").write_text(same_code, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    caplog.set_level(logging.WARNING, logger=registry.__name__)
    _offer(
        monkeypatch,
        EntryPoint(taken.kind, "clash_plugin:ExampleHandler", registry.GROUP),
        EntryPoint("example", "code_plugin:ExampleHandler", registry.GROUP),
        EntryPoint("absent", "no_such_module_anywhere:Handler", registry.GROUP),
        EntryPoint("misnamed", "code_plugin:ExampleHandler", registry.GROUP),
    )
    assert dict(registry.entries()) == builtin
    logged = caplog.text
    assert f"{taken.kind!r} skipped" in logged and "'example' skipped" in logged
    assert "'absent' failed to load" in logged
    assert "'misnamed' failed to load" in logged
    # Third-party code fails in any way; the log keeps where (gr8888353).
    failed = [r for r in caplog.records if "failed to load" in r.getMessage()]
    assert failed and all(r.exc_info is not None for r in failed)


def test_entry_point_discovery_that_fails_is_logged_with_its_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_metadata(**kwargs: Any) -> list[EntryPoint]:
        raise RuntimeError("bad metadata")

    builtin = dict(registry.entries())
    monkeypatch.setattr(registry, "entry_points", broken_metadata)
    registry.clear()
    caplog.set_level(logging.WARNING, logger=registry.__name__)
    assert dict(registry.entries()) == builtin
    [record] = [r for r in caplog.records if "discovery failed" in r.getMessage()]
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError


def _commenting(source: str, kind: str, code: str, comment_type: str) -> str:
    """The throwaway kind as ``kind`` with ``code``, declaring ``comment_type``."""
    return source.replace('type = "example"', f'type = "{kind}"').replace(
        'code = "zx"', f'code = "{code}"\n    comment_type = "{comment_type}"'
    )


def test_a_second_plugin_cannot_register_a_comment_type_already_claimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The gate judges a comment by its root through its type, so one type
    names one kind: the second plugin to declare it is refused, and the
    warning names both kinds (gr8888940)."""
    for module, kind, code in (
        ("remark_plugin", "remark", "zr"),
        ("remark_plugin_again", "remark-again", "zs"),
    ):
        (tmp_path / f"{module}.py").write_text(
            _commenting(EXAMPLE, kind, code, "remark_comment"), encoding="utf-8"
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    caplog.set_level(logging.WARNING, logger=registry.__name__)
    builtin = dict(registry.entries())
    _offer(
        monkeypatch,
        EntryPoint("remark", "remark_plugin:ExampleHandler", registry.GROUP),
        EntryPoint(
            "remark-again", "remark_plugin_again:ExampleHandler", registry.GROUP
        ),
    )
    found = registry.entries()
    assert found["remark"].comment_type == "remark_comment"
    assert "remark-again" not in found
    assert set(found) == {*builtin, "remark"}
    assert (
        "'remark-again' skipped: comment type 'remark_comment' is already claimed "
        "by core kind 'remark'"
    ) in caplog.text


def test_a_plugin_cannot_register_a_built_in_kind_s_comment_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner, taken = next(
        (kind, entry.comment_type)
        for kind, entry in registry.entries().items()
        if entry.comment_type is not None
    )
    (tmp_path / "remark_plugin.py").write_text(
        _commenting(EXAMPLE, "remark", "zr", taken), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    caplog.set_level(logging.WARNING, logger=registry.__name__)
    _offer(
        monkeypatch,
        EntryPoint("remark", "remark_plugin:ExampleHandler", registry.GROUP),
    )
    assert "remark" not in registry.entries()
    assert registry.entries()[owner].comment_type == taken
    assert (
        f"'remark' skipped: comment type {taken!r} is already claimed by core kind "
        f"{owner!r}"
    ) in caplog.text


def test_two_kind_modules_cannot_claim_one_comment_type(tmp_path: Path) -> None:
    """Both are left out, and the type is still known as a comment type, so
    the gate judges its rows by their root (gr8888940)."""
    modules = {
        "remark": _commenting(EXAMPLE, "remark", "zr", "remark_comment"),
        "remark_again": _commenting(EXAMPLE, "remark_again", "zs", "remark_comment"),
    }
    _refused(
        tmp_path / "kinds",
        modules,
        "comment type 'remark_comment' is claimed by both core kinds "
        "'remark' and 'remark_again'",
    )
    assert "remark_comment" not in registry.comment_types()
    with modules_on_path(kinds_package, tmp_path / "again", modules):
        assert "remark_comment" in registry.comment_types()
        assert all(
            e.comment_type != "remark_comment" for e in registry.entries().values()
        )


def test_every_kind_s_registered_comment_type_is_its_class_s() -> None:
    """The registry's comment type is the class's, and no two kinds share one."""
    declared = [
        entry.comment_type
        for entry in registry.entries().values()
        if entry.comment_type is not None
    ]
    assert declared and len(declared) == len(set(declared))
    for kind, entry in registry.entries().items():
        assert entry.comment_type == registry.handler_class(kind).comment_type


def _nested(source: str) -> str:
    """The throwaway handler as ``Outer.ExampleHandler``, exported as ``Exported``."""
    head, body = source.split("class ExampleHandler", 1)
    nested = textwrap.indent("class ExampleHandler" + body, "    ")
    return f"{head}class Outer:\n{nested}\n\nExported = Outer.ExampleHandler\n"


@pytest.mark.parametrize("attr", ["Exported", "Outer.ExampleHandler"])
def test_an_entry_point_is_looked_up_by_the_path_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attr: str
) -> None:
    """Review repro: ``module:Exported`` for a nested class was discovered and
    then failed in handler_class, which looked for the class's __qualname__
    with one getattr."""
    (tmp_path / "nested_plugin.py").write_text(_nested(EXAMPLE), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    _offer(monkeypatch, EntryPoint("example", f"nested_plugin:{attr}", registry.GROUP))
    assert registry.entries()["example"].handler == ("nested_plugin", attr)
    cls = registry.handler_class("example")
    assert cls.__qualname__ == "Outer.ExampleHandler"
    assert inventory.content_handlers()["example"] is cls


def test_discovery_with_an_installed_plugin_still_imports_no_built_in(
    tmp_path: Path,
) -> None:
    """Review repro: an installed core plugin is loaded at discovery, and the
    cold-import check then failed on ContentHandler being imported."""
    (tmp_path / "example_plugin.py").write_text(EXAMPLE, encoding="utf-8")
    dist = tmp_path / "example_plugin-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: example-plugin\nVersion: 1.0\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text(
        f"[{registry.GROUP}]\nexample = example_plugin:ExampleHandler\n",
        encoding="utf-8",
    )
    done = _cold_discovery(tmp_path)
    assert done.returncode == 0, done.stderr
    assert "example" in done.stdout.split()
    assert "example_plugin" in done.stdout.split()


# ── what the source must prove ───────────────────────────────────────

PROBE = '''"""Not a kind: a plain class that only looks like one."""


def unrelated(**fields):
    return fields


class Probe:
    code = "zz"
    spec = unrelated(kind="probe")
'''


def test_a_class_that_only_looks_like_a_kind_is_not_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review repro: the source reader accepted a plain class with a code and
    a spec-shaped call, so PRECIS_CORE_KINDS=probe passed the switch and
    failed only when the handler was constructed."""
    assert registry._declared(PROBE) is None
    _refused(tmp_path / "kinds", {"probe": PROBE}, "exactly one ContentHandler")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "probe")
    with modules_on_path(kinds_package, tmp_path / "again", {"probe": PROBE}):
        assert "probe" not in registry.entries()
        with pytest.raises(ValueError, match="No content handler.*probe"):
            api.core_kinds()


def test_a_handler_whose_spec_is_not_a_kindspec_is_not_registered(
    tmp_path: Path,
) -> None:
    wrong = EXAMPLE.replace("spec = KindSpec(", "spec = dict(")
    assert registry._declared(wrong) is None
    _refused(tmp_path / "kinds", {"example": wrong}, "exactly one ContentHandler")


def test_ancestry_through_a_shared_base_is_read_from_source(tmp_path: Path) -> None:
    shared = (
        '"""A base several kinds share."""\n\n'
        "from precis.content.handler import ContentHandler\n\n\n"
        "class Shared(ContentHandler):\n"
        '    """Declarations kinds have in common."""\n'
    )
    kind = EXAMPLE.replace(
        "from precis.protocol import KindSpec",
        f"from {registry.PACKAGE}._shared import Shared\n"
        "from precis.protocol import KindSpec",
    ).replace("class ExampleHandler(ContentHandler)", "class ExampleHandler(Shared)")
    modules = {"_shared": shared, "example": kind}
    with modules_on_path(kinds_package, tmp_path / "kinds", modules):
        entry = registry.entries()["example"]
        assert entry.handler == (f"{registry.PACKAGE}.example", "ExampleHandler")
        assert f"{registry.PACKAGE}.example" not in sys.modules
        assert f"{registry.PACKAGE}._shared" not in sys.modules
        assert issubclass(registry.handler_class("example"), ContentHandler)


def test_a_comment_type_inherited_from_a_shared_base_is_read_from_source(
    tmp_path: Path,
) -> None:
    shared = (
        '"""A base several kinds share."""\n\n'
        "from precis.content.handler import ContentHandler\n\n\n"
        "class Shared(ContentHandler):\n"
        '    """Declarations kinds have in common."""\n\n'
        '    comment_type = "example_comment"\n'
    )
    kind = EXAMPLE.replace(
        "from precis.protocol import KindSpec",
        f"from {registry.PACKAGE}._shared import Shared\n"
        "from precis.protocol import KindSpec",
    ).replace("class ExampleHandler(ContentHandler)", "class ExampleHandler(Shared)")
    modules = {"_shared": shared, "example": kind}
    with modules_on_path(kinds_package, tmp_path / "kinds", modules):
        assert registry.entries()["example"].comment_type == "example_comment"
        assert f"{registry.PACKAGE}.example" not in sys.modules
        assert f"{registry.PACKAGE}._shared" not in sys.modules
        assert registry.handler_class("example").comment_type == "example_comment"


def test_ancestry_the_source_cannot_prove_is_checked_on_the_class(
    tmp_path: Path,
) -> None:
    """A base spelled as an attribute proves nothing to the reader; the module
    is imported and the class itself decides. Right answer, higher cost."""
    kind = EXAMPLE.replace(
        "from precis.protocol import KindSpec",
        "import precis.content.handler as base\nfrom precis.protocol import KindSpec",
    ).replace(
        "class ExampleHandler(ContentHandler)",
        "class ExampleHandler(base.ContentHandler)",
    )
    assert registry._declared(kind) is None
    with modules_on_path(kinds_package, tmp_path / "kinds", {"example": kind}):
        assert registry.entries()["example"].code == "zx"
        assert f"{registry.PACKAGE}.example" in sys.modules
