"""Generate disposable wrappers and exercise the contract the dispatch host sees."""

from __future__ import annotations

import ast
import importlib
import json
import runpy
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, get_type_hints

import pytest

from precis.mcpd._inventory import (
    STATIC_SERVED,
    argument_set,
    handler_kinds,
    runtime_keys,
    supported_verbs,
)
from precis.mcpd.renames import RENAMES
from precis.runtime.dispatch import _handler_accepted_kwargs

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/gen_mcpd_wrappers.py"
_KINDS = ("machine", "memory", "pcb")


@pytest.fixture(scope="module")
def generator() -> Any:
    return runpy.run_path(str(_SCRIPT))["main"]


def test_generated_packages_register_and_forward(
    generator: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "generated_kinds"
    selection = [
        "--kind",
        "machine",
        "--kind",
        "memory",
        "--kind",
        "pcb",
        "--out",
        str(out),
    ]
    assert generator(selection) == 0
    assert generator([*selection, "--check"]) == 0
    monkeypatch.syspath_prepend(str(tmp_path))
    for module_name, name, value in (
        ("_common", "Ids", str | int | list[str | int]),
        (
            "_forward",
            "forward",
            lambda call, verb, kind, frame, renames: call(verb, kind, frame, renames),
        ),
    ):
        stub = ModuleType(module_name)
        setattr(stub, name, value)
        monkeypatch.setitem(sys.modules, f"precis.mcpd.kinds.{module_name}", stub)

    handlers = handler_kinds()
    packages = importlib.import_module("generated_kinds").KINDS
    assert list(packages) == sorted(_KINDS)
    dispatch = importlib.import_module("mcp_dispatch").Dispatch()
    for kind, plugin in packages.items():
        dispatch.add(kind, plugin)
        package = dispatch.registry.package(kind)
        module = importlib.import_module(plugin.__module__)
        actions = dict(package.actions)
        if package.search:
            actions["search"] = package.search
        assert set(actions) == set(supported_verbs(handlers[kind]))
        for verb, action in actions.items():
            renames = module.RENAMES.get(verb, {})
            names = [p.name for p in action.params]
            assert {renames.get(n, n) for n in names} == argument_set(
                handlers[kind], verb
            ).keys()
            assert list(action.doc.args) == names
            assert all(p.default is None and not p.required for p in action.params)
            tool, example = action.doc.example.split(" ", 1)
            assert dispatch.registry.resolve(tool, json.loads(example))
    pcb = packages["pcb"]()
    hints = get_type_hints(pcb.put)
    assert hints["meta"] == dict[str, Any] | None
    assert hints["args_meta"] == Any | None
    verb, kind, values, names = pcb.put(
        lambda *parts: parts, from_="A1", meta={"core": 1}, args_meta={"board": 2}
    )
    assert (kind, verb, values["from_"], names["from_"]) == ("pcb", "put", "A1", "from")
    assert values["meta"] == {"core": 1}
    assert values["args_meta"] == {"board": 2}
    assert names.get("meta", "meta") == "meta"
    assert names["args_meta"] == "args.meta"


def test_check_all_renamed_wrappers(generator: Any, tmp_path: Path) -> None:
    selection = ["--out", str(tmp_path)]
    for kind in sorted(RENAMES.keys() - STATIC_SERVED):
        selection.extend(["--kind", kind])
    assert generator(selection) == 0
    assert generator([*selection, "--check"]) == 0


def test_inventory_uses_dispatch_and_args_declarations() -> None:
    kinds = handler_kinds()
    for kind in _KINDS:
        cls = kinds[kind]
        for verb in supported_verbs(cls):
            needed = (
                (_handler_accepted_kwargs(cls, verb) - {"args"})
                | cls.ARGS_KEYS.get(verb, set())
                | set(runtime_keys(cls, verb))
            )
            if verb == "get":
                needed = needed | {"extent"}
            if kind == "pcb" and verb == "put":
                needed = needed | {"args.meta"}
            assert set(argument_set(cls, verb)) == {
                name for name in needed if not name.startswith("_")
            }
    args = argument_set(kinds["machine"], "get")
    assert args["extent"].source == "verb"
    assert args["view"].annotation == str | None
    assert args["limit"].source == "param"
    pcb_put = argument_set(kinds["pcb"], "put")
    assert pcb_put["from"].source == "args"
    assert pcb_put["meta"].source == "verb"
    assert pcb_put["args.meta"].source == "args"
    assert argument_set(kinds["quest"], "get")["q"].source == "param"
    assert "kind" in argument_set(kinds["handle"], "get")
    assert "kind" in argument_set(kinds["se"], "get")
    # a handler parameter named kind (agentlog's /traces filter) is one too
    assert argument_set(kinds["agentlog"], "get")["kind"].source == "param"
    # keys the runtime reads above the handler: where they reach, typed
    memory_search = argument_set(kinds["memory"], "search")
    assert memory_search["canon"].source == "verb"
    assert "exhausted" not in memory_search
    assert "exhausted" in argument_set(kinds["paper"], "search")
    assert "under" not in argument_set(kinds["patent"], "search")
    assert argument_set(kinds["memory"], "put")["text"].annotation == (
        str | dict[str, str] | None
    )


def test_static_packages_and_reserved_names(generator: Any, tmp_path: Path) -> None:
    assert {"calc", "time"} == STATIC_SERVED
    assert (
        generator(
            [
                "--kind",
                "random",
                "--kind",
                "chem",
                "--kind",
                "se",
                "--out",
                str(tmp_path),
            ]
        )
        == 0
    )
    for kind in ("chem", "random"):
        tree = ast.parse((tmp_path / f"{kind}.py").read_text(encoding="utf-8"))
        wrapper = next(n for n in tree.body if isinstance(n, ast.ClassDef))
        assert isinstance(wrapper.bases[0], ast.Name)
        assert any(
            isinstance(n, ast.ImportFrom)
            and n.module == f"precis_static.{kind}"
            and n.names[0].asname == wrapper.bases[0].id
            for n in tree.body
        )
        if kind == "random":
            get = next(
                n
                for n in wrapper.body
                if isinstance(n, ast.FunctionDef) and n.name == "get"
            )
            # the runtime reads ring and extent on every kind's get
            assert [a.arg for a in get.args.kwonlyargs] == ["ring", "extent"]
    se = (tmp_path / "se.py").read_text(encoding="utf-8")
    assert all(
        f"{name}:" in se for name in ("from_", "with_", "node_kind", "file_path")
    )


def test_a_float_parameter_takes_a_json_number_unchanged() -> None:
    """``min=20`` must reach the handler as 20, not 20.0 (a bare ``float``
    makes pydantic convert it, and any message echoing it shows 20.0)."""
    type_text = runpy.run_path(str(_SCRIPT))["type_text"]
    assert type_text(float | None) == "int | float | None"
    assert type_text(float | str | None) == "int | float | str | None"
    assert type_text(int | float | None) == "int | float | None"
    assert type_text(list[float] | None) == "list[int | float] | None"
    hints = get_type_hints(
        importlib.import_module("precis.mcpd.kinds.component").Component.search
    )
    assert hints["min"] == hints["max"] == int | float | None


def test_memory_search_takes_the_labelled_batch() -> None:
    assert "batch" in argument_set(handler_kinds()["memory"], "search")
    assert "batch" not in argument_set(handler_kinds()["paper"], "search")


def test_regeneration_preserves_finished_work_and_check_reports_drift(
    generator: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--kind", "machine", "--out", str(tmp_path)]
    assert generator(argv) == 0
    path = tmp_path / "machine.py"
    original = path.read_text(encoding="utf-8")
    before = path.stat().st_mtime_ns
    assert generator(argv) == 0
    assert path.stat().st_mtime_ns == before
    assert generator(["--kind", "pcb", "--out", str(tmp_path)]) == 0
    assert '"machine": Machine' in (tmp_path / "__init__.py").read_text(
        encoding="utf-8"
    )
    finished = original.replace("TODO(mcpd)", "Reviewed")
    path.write_text(finished, encoding="utf-8")
    assert generator(argv) == 1
    assert path.read_text(encoding="utf-8") == finished
    assert generator([*argv, "--check"]) == 0
    drifted = finished.replace("cursor:", "typo:")
    path.write_text(drifted, encoding="utf-8")
    assert generator([*argv, "--check"]) == 1
    diagnostics = capsys.readouterr().out
    assert "missing cursor" in diagnostics and "unexpected argument typo" in diagnostics
    assert path.read_text(encoding="utf-8") == drifted
    assert generator([*argv, "--force"]) == 0
    assert path.read_text(encoding="utf-8") == original
    assert generator(["--print-stub", "pcb", "put", "from"]) == 0
    assert "from_:" in capsys.readouterr().out


def test_glossary_and_skill_examples_feed_the_skeleton(
    generator: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "scripts/data"
    data.mkdir(parents=True)
    skill = tmp_path / "src/precis_pathway/skills"
    skill.mkdir(parents=True)
    (skill / "example.md").write_text(
        'Try `get {"path": "machine/get", "view": "thermal"}`.\n', encoding="utf-8"
    )
    monkeypatch.setitem(generator.__globals__, "ROOT", tmp_path)
    monkeypatch.setitem(generator.__globals__, "DATA", data)
    views = data / "mcpd_skill_views.json"
    assert generator(["--skill-views-out", str(views)]) == 0
    assert json.loads(views.read_text(encoding="utf-8")) == {
        "machine": {"get": ["thermal"]}
    }
    (data / "mcpd_glossary.toml").write_text(
        '[id]\ntext = "The host"\nexample = \'"ma_alpha"\'\n'
        '[mode]\ntext = "Refresh the fleet"\nexample = "unused"\n',
        encoding="utf-8",
    )
    out = tmp_path / "kinds"
    assert generator(["--kind", "machine", "--out", str(out)]) == 0
    machine = (out / "machine.py").read_text(encoding="utf-8")
    assert 'id: The host, e.g. "ma_alpha".' in machine
    assert "mode: Refresh the fleet.\n" in machine
    assert "skills=['thermal']" in machine
