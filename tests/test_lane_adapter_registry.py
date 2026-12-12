"""The lane adapter registry, its declaration and its kit (gr8888411, step 1).

The registry reads each adapter's ``SPEC`` from source and leaves out, by
name and reason, whatever it cannot trust: a duplicate name or placement
token, a spec missing a required field, an unknown capability. The kit
drives the fake adapter through the fake program end to end: argv in,
parsed result out.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import itertools
import os
import shutil
import sys
import textwrap
from collections.abc import Callable, Sequence
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from importlib.metadata import EntryPoint
from importlib.util import find_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from _pytest.assertion.rewrite import AssertionRewritingHook

from precis.lane_adapters import registry as lane_registry
from precis.lane_adapters import testing as kit
from precis.lane_adapters.declare import (
    FIRST_PARTY_CLASS,
    HEALTH_OUTCOMES,
    Failure,
    LaneAdapterSpec,
    SessionResult,
    SpecError,
    Terms,
)
from precis.lane_adapters.registry import Registry, spec_from_source
from tests.lane_adapter_fakes._admitted import admitted_run

FAKES = "tests.lane_adapter_fakes"
#: Every session the kit drives runs admitted, through this test launcher.
RUN: kit.Launcher = admitted_run
_serial = itertools.count()

_SPEC = """\
from precis.lane_adapters.declare import LaneAdapterSpec, Terms

SPEC = LaneAdapterSpec(
    name={name!r},
    program="prog-{name}",
    label={name!r},
    placement_token={token!r},
    vendor_class=(("*", "fake"),),
    model_check="free",
    mcp={mcp!r},
    budget="none",
    instructions_file="AGENTS.md",
    terms=Terms(headless="allowed"),
    confinement={confinement!r},
)
"""

_FUNCTIONS = """
def argv(brief, model, effort, tree, grant):
    return [SPEC.program]
def result(log, exit_code):
    return None
def failure(log):
    return None
def login_present():
    return False
def health():
    return ("unprobed", "x")
"""


def _package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, modules: dict[str, str]
) -> str:
    """A fresh importable package holding ``modules``; returns its name."""
    name = f"lane_pkg_{os.getpid()}_{next(_serial)}"
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    for module, source in modules.items():
        (root / f"{module}.py").write_text(textwrap.dedent(source), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def _spec(
    name: str,
    *,
    token: str | None = None,
    mcp: str = "none",
    confinement: tuple[str, ...] = ("env_scrubbed",),
) -> str:
    return _SPEC.format(
        name=name, token=token or f"{name}_bin", mcp=mcp, confinement=confinement
    )


def _no_points(group: str) -> list[EntryPoint]:
    return []


def _points(*pairs: tuple[str, str]) -> Callable[[str], list[EntryPoint]]:
    def found(group: str) -> list[EntryPoint]:
        return [
            EntryPoint(name=name, value=value, group=group) for name, value in pairs
        ]

    return found


# -- the registry ---------------------------------------------------------


def test_a_spec_is_read_from_source_without_importing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The functions half may fail to import: the spec is still readable."""
    package = _package(
        tmp_path,
        monkeypatch,
        {
            "alpha": _spec("alpha")
            + "\nraise RuntimeError('never imported by the scan')\n"
        },
    )
    found = Registry(package, points=_no_points)
    assert dict(found.broken()) == {}
    assert list(found.entries()) == ["alpha"]
    assert found.spec("alpha").program == "prog-alpha"
    assert found.by_token("alpha_bin") == found.spec("alpha")
    assert found.entries()["alpha"].builtin


class _NoGetSourceFinder:
    """An import hook whose loader cannot give source, as pytest's rewriter.

    pytest claims every module named on its command line; a land names the
    branch's changed files, the fake adapter among them.
    """

    def __init__(
        self, claimed: str, origin: Path | None = None, named: str | None = None
    ) -> None:
        self.claimed = claimed
        self.origin = origin  # a spec pointing elsewhere than the module's file
        self.named = named  # a spec naming another module than the one asked for

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if fullname != self.claimed:
            return None
        if self.origin is not None:
            return spec_from_file_location(
                self.named or fullname, self.origin, loader=_NoGetSourceLoader()
            )
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            found = finder.find_spec(fullname, path, target)
            if found is not None:
                found.loader = _NoGetSourceLoader()
                return found
        return None


class _NoGetSourceLoader(Loader):
    def create_module(self, spec: ModuleSpec) -> None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        raise AssertionError("the scan must not import the adapter")


def test_a_spec_is_read_through_a_loader_without_get_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(tmp_path, monkeypatch, {"alpha": _spec("alpha")})
    monkeypatch.setattr(
        sys, "meta_path", [_NoGetSourceFinder(f"{package}.alpha"), *sys.meta_path]
    )
    found = Registry(package, points=_no_points)
    assert dict(found.broken()) == {}
    assert found.spec("alpha").program == "prog-alpha"


def test_a_module_pytest_claims_and_one_it_does_not_are_both_read_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest's own rewrite hook claims alpha; beta keeps the plain loader."""
    never = "\nraise RuntimeError('never imported by the scan')\n"
    package = _package(
        tmp_path,
        monkeypatch,
        {"alpha": _spec("alpha") + never, "beta": _spec("beta") + never},
    )
    assert any(isinstance(f, AssertionRewritingHook) for f in sys.meta_path), (
        "pytest's assertion rewriting is off, so this test checks nothing"
    )
    pytest.register_assert_rewrite(f"{package}.alpha")
    claimed = find_spec(f"{package}.alpha")
    plain = find_spec(f"{package}.beta")
    assert claimed is not None and isinstance(claimed.loader, AssertionRewritingHook)
    assert not hasattr(claimed.loader, "get_source")
    assert plain is not None and hasattr(plain.loader, "get_source")
    found = Registry(package, points=_no_points)
    assert dict(found.broken()) == {}
    assert list(found.entries()) == ["alpha", "beta"]
    assert f"{package}.alpha" not in sys.modules
    assert f"{package}.beta" not in sys.modules


@pytest.mark.parametrize("target", ["outside_py", "outside_txt", "sibling"])
def test_a_symlink_to_another_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """The fallback reads only the module's own file, symlinks resolved."""
    package = _package(tmp_path, monkeypatch, {"alpha": _spec("alpha")})
    outside = tmp_path / "outside"
    outside.mkdir()
    pointed = {
        "outside_py": outside / "secret.py",
        "outside_txt": outside / "secret.txt",
        "sibling": tmp_path / package / "alpha.py",
    }[target]
    if target != "sibling":
        pointed.write_text(_spec("leak"), encoding="utf-8")
    (tmp_path / package / "leak.py").symlink_to(pointed)
    monkeypatch.setattr(
        sys, "meta_path", [_NoGetSourceFinder(f"{package}.leak"), *sys.meta_path]
    )
    found = Registry(package, points=_no_points)
    assert "is not its own .py source" in found.broken()[f"{package}.leak"]
    assert list(found.entries()) == ["alpha"]


@pytest.mark.parametrize("elsewhere", ["outside", "pyc"])
def test_a_finder_naming_another_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elsewhere: str
) -> None:
    package = _package(
        tmp_path, monkeypatch, {"alpha": _spec("alpha"), "beta": _spec("beta")}
    )
    if elsewhere == "outside":
        origin = tmp_path / "outside" / "beta.py"
        origin.parent.mkdir()
        origin.write_text(_spec("beta"), encoding="utf-8")
    else:
        origin = tmp_path / package / "beta.pyc"
        origin.write_bytes(b"\0" * 16)
    monkeypatch.setattr(
        sys,
        "meta_path",
        [_NoGetSourceFinder(f"{package}.beta", origin=origin), *sys.meta_path],
    )
    found = Registry(package, points=_no_points)
    assert "is not its own .py source" in found.broken()[f"{package}.beta"]
    assert list(found.entries()) == ["alpha"]


@pytest.mark.parametrize(
    ("named_other", "reason"),
    [(False, "is not its own .py source"), (True, "the import system's spec names")],
)
def test_a_plugin_spec_pointing_at_a_same_leaf_file_in_another_package_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_other: bool, reason: str
) -> None:
    """The plugin's roots are its own parent's, whatever the spec names."""
    package = _package(tmp_path, monkeypatch, {})
    plugin = _package(tmp_path, monkeypatch, {"mod": _spec("epsilon")})
    other = _package(tmp_path, monkeypatch, {"mod": _spec("epsilon")})
    # The other package is imported, so its __path__ is there to be (wrongly) trusted.
    importlib.import_module(other)
    monkeypatch.setattr(
        sys,
        "meta_path",
        [
            _NoGetSourceFinder(
                f"{plugin}.mod",
                origin=tmp_path / other / "mod.py",
                named=f"{other}.mod" if named_other else None,
            ),
            *sys.meta_path,
        ],
    )
    found = Registry(package, points=_points(("epsilon", f"{plugin}.mod")))
    assert list(found.entries()) == []
    assert reason in found.broken()[f"entry point epsilon = {plugin}.mod"]


def test_two_builtins_claiming_one_placement_token_are_both_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(
        tmp_path,
        monkeypatch,
        {
            "alpha": _spec("alpha", token="shared_bin"),
            "beta": _spec("beta", token="shared_bin"),
            "gamma": _spec("gamma"),
        },
    )
    found = Registry(package, points=_no_points)
    assert list(found.entries()) == ["gamma"]
    assert set(found.broken()) == {f"{package}.alpha", f"{package}.beta"}
    assert "shared_bin" in found.broken()[f"{package}.alpha"]


def test_a_spec_named_unlike_its_module_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two modules cannot claim one name: the name is the module's own."""
    package = _package(tmp_path, monkeypatch, {"alpha": _spec("beta")})
    found = Registry(package, points=_no_points)
    assert dict(found.entries()) == {}
    assert "not the module's name" in found.broken()[f"{package}.alpha"]


def test_a_plugin_claiming_a_builtin_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A built-in wins a clash with a plugin, and the plugin is named, not dropped."""
    package = _package(
        tmp_path,
        monkeypatch,
        {"alpha": _spec("alpha")},
    )
    plugin = _package(
        tmp_path, monkeypatch, {"other": _spec("alpha", token="other_bin")}
    )
    found = Registry(package, points=_points(("alpha", f"{plugin}.other")))
    assert found.entries()["alpha"].module == f"{package}.alpha"
    assert any("held by a built-in" in reason for reason in found.broken().values())


def test_two_plugins_claiming_one_name_are_both_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(tmp_path, monkeypatch, {})
    plugin = _package(
        tmp_path,
        monkeypatch,
        {
            "one": _spec("delta", token="one_bin"),
            "two": _spec("delta", token="two_bin"),
        },
    )
    found = Registry(
        package, points=_points(("delta", f"{plugin}.one"), ("delta", f"{plugin}.two"))
    )
    assert dict(found.entries()) == {}
    assert len(found.broken()) == 2
    assert all("also claimed" in reason for reason in found.broken().values())


def test_a_plugin_is_registered_from_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(tmp_path, monkeypatch, {})
    plugin = _package(tmp_path, monkeypatch, {"mod": _spec("epsilon")})
    found = Registry(package, points=_points(("epsilon", f"{plugin}.mod")))
    assert dict(found.broken()) == {}
    assert not found.entries()["epsilon"].builtin


def test_a_spec_missing_a_required_field_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _spec("alpha").replace('    program="prog-alpha",\n', "")
    package = _package(tmp_path, monkeypatch, {"alpha": source})
    found = Registry(package, points=_no_points)
    assert dict(found.entries()) == {}
    assert "program" in found.broken()[f"{package}.alpha"]


def test_an_unknown_capability_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(
        tmp_path,
        monkeypatch,
        {"alpha": _spec("alpha", mcp="admin"), "beta": _spec("beta")},
    )
    found = Registry(package, points=_no_points)
    assert list(found.entries()) == ["beta"]
    assert "not a known capability" in found.broken()[f"{package}.alpha"]


def test_an_unknown_field_is_refused() -> None:
    source = _spec("alpha").replace(
        '    budget="none",\n', '    budget="none",\n    gpu=True,\n'
    )
    with pytest.raises(SpecError, match="gpu"):
        spec_from_source(source)


@pytest.mark.parametrize(
    "value",
    ['"prog-" + "alpha"', "PROGRAM", '["prog-alpha"][0]', 'f"prog-alpha"'],
)
def test_a_spec_that_needs_code_is_refused(value: str) -> None:
    """``plans/`` reads the spec without running code: plain values only."""
    source = _spec("alpha").replace('"prog-alpha"', value)
    with pytest.raises(SpecError, match="plain value"):
        spec_from_source(source)


def test_a_module_without_a_spec_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stray module in the package is named, never silently skipped."""
    package = _package(
        tmp_path, monkeypatch, {"helpers": "X = 1\n", "_private": "X = 1\n"}
    )
    found = Registry(package, points=_no_points)
    assert set(found.broken()) == {f"{package}.helpers"}


def test_load_imports_and_checks_the_functions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(
        tmp_path,
        monkeypatch,
        {
            "alpha": _spec("alpha") + _FUNCTIONS,
            "beta": _spec("beta") + _FUNCTIONS.replace("def health", "def other"),
        },
    )
    found = Registry(package, points=_no_points)
    assert found.spec("alpha") == found.load("alpha").SPEC
    with pytest.raises(SpecError, match="health"):
        found.load("beta")
    with pytest.raises(KeyError):
        found.load("gamma")


def test_the_builtin_registry_has_nothing_broken() -> None:
    """Guard: every module of precis.lane_adapters is an adapter or the machinery."""
    lane_registry.clear()
    assert dict(lane_registry.broken()) == {}
    assert "fake_tree" not in lane_registry.entries()


# -- the declaration ------------------------------------------------------


def _valid(**change: object) -> LaneAdapterSpec:
    fields: dict[str, Any] = {
        "name": "zeta",
        "program": "zeta",
        "label": "zeta",
        "placement_token": "zeta_bin",
        "vendor_class": (("claude-", "claude"), ("gpt-", "openai"), ("*", "google")),
        "model_check": "allowlist",
        "mcp": "none",
        "budget": "none",
        "instructions_file": "AGENTS.md",
        "terms": Terms(headless="ruled:td573681", forbid_flags=("-m",)),
        "pools": ("llm:{account}:weekly",),
        "confinement": ("env_scrubbed",),
    }
    fields.update(change)
    return LaneAdapterSpec(**fields)


#: The two kinds of spec a field check must run for: the outside-vendor
#: rule must not be the only path through the checks.
_BASES: dict[str, dict[str, object]] = {
    "first_party": {"vendor_class": (("*", FIRST_PARTY_CLASS),)},
    "outside_vendor": {},
}


def test_the_bases_are_valid() -> None:
    for base in _BASES.values():
        _valid(**base)


def test_the_vendor_class_follows_the_model() -> None:
    spec = _valid()
    assert spec.class_of("claude-opus-5-5") == "claude"
    assert spec.class_of("gpt-6") == "openai"
    assert spec.class_of("gemini-3") == "google"
    assert spec.class_of(None) == "google"
    assert spec.pool_names("agy-gemini") == ("llm:agy-gemini:weekly",)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"vendor_class": (("claude-", "claude"),)}, "vendor_class"),
        ({"vendor_class": (("*", "x"), ("gpt-", "y"))}, "vendor_class"),
        ({"model_check": "prefix:"}, "model_check"),
        ({"model_check": "prefix:   "}, "model_check"),
        ({"model_check": "sometimes"}, "model_check"),
        ({"budget": "unlimited"}, "budget"),
        ({"pools": ("llm:weekly",)}, "account"),
        ({"pools": ("llm:{acct}:weekly",)}, "account"),
        ({"pools": ("llm:{account}:{account}",)}, "account"),
        ({"pools": ("llm:{account:bad}:weekly",)}, "format spec"),
        ({"pools": ("llm:{account!r}:weekly",)}, "format spec"),
        ({"pools": ["llm:{account}:weekly"]}, "tuple"),
        ({"pools": ("no-placeholder",)}, "account"),
        ({"env_secrets": ("lower_case",)}, "env_secrets"),
        ({"env_secrets": ("lower case",)}, "env_secrets"),
        ({"env_allow": "PATH"}, "env_allow"),
        ({"instructions_file": "../AGENTS.md"}, "inside the tree"),
        ({"pushes": 1}, "pushes"),
        ({"name": "Has-Dash"}, "name"),
        ({"terms": "allowed"}, "Terms"),
        ({"confinement": ("chroot",)}, "confinement"),
        ({"confinement": ("env_scrubbed", "env_scrubbed")}, "repeats"),
        ({"confinement": ["env_scrubbed"]}, "tuple"),
        ({"private_data": "no"}, "private_data"),
    ],
)
@pytest.mark.parametrize("base", sorted(_BASES))
def test_the_declaration_refuses_a_bad_value(
    base: str, change: dict[str, object], match: str
) -> None:
    """Every field check runs for a first-party and an outside-vendor spec."""
    with pytest.raises(SpecError, match=match):
        _valid(**{**_BASES[base], **change})


# Each Terms(...) is built inside the test: a refused one built in a
# parametrize list raises while the module is imported, and no test runs.
@pytest.mark.parametrize(
    ("terms", "match"),
    [
        ({"headless": "maybe"}, "headless"),
        ({"headless": "ruled:"}, "headless"),
        ({"headless": "ruled:   "}, "headless"),
        ({"headless": "allowed", "forbid_flags": ("m",)}, "not a flag"),
    ],
)
def test_terms_refuse_a_bad_value(terms: dict[str, Any], match: str) -> None:
    with pytest.raises(SpecError, match=match):
        Terms(**terms)


def test_the_vocabularies_are_lane_health_and_run_slice_words() -> None:
    """health() speaks lane_health's words; failure() takes run_slice's classes."""
    assert HEALTH_OUTCOMES == ("ok", "auth", "outage", "unprobed")
    for cls in ("auth", "rate", "quota", "vendor", "outage", "timeout"):
        assert Failure(cls, "k").cls == cls
    with pytest.raises(SpecError, match="failure class"):
        Failure("missing", "k")


# -- the kit and the fake agent -------------------------------------------


@pytest.fixture
def fakes() -> Registry:
    return Registry(FAKES, points=_no_points)


def test_the_fake_registry_reads_the_fake_adapter(fakes: Registry) -> None:
    assert dict(fakes.broken()) == {}
    assert list(fakes.entries()) == ["fake_tree"]


def test_the_fake_agent_drives_through_the_kit_end_to_end(
    fakes: Registry, tmp_path: Path
) -> None:
    """argv in, the fake program runs in the tree with the brief, parsed result out."""
    module = fakes.load("fake_tree")
    spec = fakes.spec("fake_tree")
    replay = kit.fixtures_dir(module, spec) / "success.log"
    launch = kit.drive(module, spec, tmp_path, launcher=RUN, replay=replay, exit_code=0)
    assert launch.argv[0] == "fake-lane"
    assert launch.record["argv"] == launch.argv[1:]
    assert launch.record["stdin"] == kit.BRIEF
    assert Path(launch.record["cwd"]).resolve() == (tmp_path / "tree").resolve()
    read = module.result(launch.log, launch.exit_code)
    assert read == SessionResult(
        ok=True,
        text="Committed 1a2b3c4. No rate limit hit; nothing returned 401.",
        is_error=False,
        authored=True,
    )
    # The session's own words never read as an outage (gr8888086).
    assert module.failure(launch.log) is None


def test_the_fake_adapter_passes_the_kit(fakes: Registry, tmp_path: Path) -> None:
    kit.check_adapter("fake_tree", launcher=RUN, registry=fakes, work=tmp_path)


def test_the_kit_catches_a_secret_in_argv(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fakes.load("fake_tree")
    honest = module.argv
    monkeypatch.setattr(
        module,
        "argv",
        lambda *a: [*honest(*a), "--key", os.environ["FAKE_LANE_API_KEY"]],
    )
    with pytest.raises(AssertionError, match="secret"):
        kit.check_adapter("fake_tree", launcher=RUN, registry=fakes, work=tmp_path)


def test_the_kit_catches_trust_in_the_exit_code(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit 0 after a denied action is not a success."""
    module = fakes.load("fake_tree")
    honest = module.result
    monkeypatch.setattr(
        module,
        "result",
        lambda log, exit_code: dataclasses.replace(
            honest(log, exit_code), ok=exit_code == 0
        ),
    )
    with pytest.raises(AssertionError, match="denied_exit0"):
        kit.check_adapter("fake_tree", launcher=RUN, registry=fakes, work=tmp_path)


def test_the_kit_catches_a_forbidden_flag(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fakes.load("fake_tree")
    honest = module.argv
    monkeypatch.setattr(module, "argv", lambda *a: [*honest(*a), "--yolo"])
    with pytest.raises(AssertionError, match="--yolo"):
        kit.check_adapter("fake_tree", launcher=RUN, registry=fakes, work=tmp_path)


def test_the_kit_never_runs_a_binary_other_than_the_fake(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An argv that resolves to a host binary is refused before anything runs."""
    marker = tmp_path / "ran"
    module = fakes.load("fake_tree")
    monkeypatch.setattr(
        module,
        "argv",
        lambda *a: [sys.executable, "-c", f"open({str(marker)!r}, 'w')", "kit-model-1"],
    )
    with pytest.raises(AssertionError, match="will not run it"):
        kit.drive(module, fakes.spec("fake_tree"), tmp_path / "work", launcher=RUN)
    assert not marker.exists()


def test_argv_resolves_the_program_to_the_fake(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """argv() sees PATH holding the fake alone, so which() finds the fake."""
    module = fakes.load("fake_tree")
    honest = module.argv

    def resolved(*a: Any) -> list[str]:
        found = shutil.which("fake-lane")
        assert found is not None
        return [found, *honest(*a)[1:]]

    monkeypatch.setattr(module, "argv", resolved)
    launch = kit.drive(module, fakes.spec("fake_tree"), tmp_path, launcher=RUN)
    assert Path(launch.argv[0]).parent == tmp_path / "bin"
    assert launch.record["stdin"] == kit.BRIEF


def test_the_kit_ignores_the_callers_fake_controls(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_AGENT_SLEEP", "600")
    monkeypatch.setenv("FAKE_AGENT_REPLAY", str(tmp_path / "nowhere.log"))
    module = fakes.load("fake_tree")
    launch = kit.drive(module, fakes.spec("fake_tree"), tmp_path, launcher=RUN)
    assert launch.exit_code == 0
    assert launch.log == ""


def test_the_kit_catches_a_grant_in_argv_whatever_mcp_says(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fakes.load("fake_tree")
    honest = module.argv
    monkeypatch.setattr(
        module,
        "argv",
        lambda brief, model, effort, tree, grant: [
            *honest(brief, model, effort, tree, grant),
            f"--token={grant}",
        ],
    )
    monkeypatch.setattr(module, "SPEC", dataclasses.replace(module.SPEC, mcp="none"))
    with pytest.raises(AssertionError, match="secret"):
        kit._check_argv(module, module.SPEC, tmp_path, {}, RUN)


def test_the_kit_reads_an_effort_given_as_key_value(
    fakes: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fakes.load("fake_tree")
    honest = module.argv

    def joined(*a: Any) -> list[str]:
        argv = honest(*a)
        at = argv.index("--effort")
        return [*argv[:at], f"--effort={argv[at + 1]}", *argv[at + 2 :]]

    monkeypatch.setattr(module, "argv", joined)
    kit._check_argv(module, fakes.spec("fake_tree"), tmp_path, {}, RUN)


def test_a_plugin_whose_package_raises_is_named_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(tmp_path, monkeypatch, {"alpha": _spec("alpha")})
    bad = _package(tmp_path, monkeypatch, {"mod": _spec("omega")})
    (tmp_path / bad / "__init__.py").write_text(
        "raise RuntimeError('broken plugin package')\n", encoding="utf-8"
    )
    found = Registry(package, points=_points(("omega", f"{bad}.mod")))
    assert list(found.entries()) == ["alpha"]
    assert any("broken plugin package" in r for r in found.broken().values())


def test_the_kit_wants_every_required_case(fakes: Registry, tmp_path: Path) -> None:
    module = fakes.load("fake_tree")
    spec = fakes.spec("fake_tree")
    cases, _ = kit.fixture_index(module, spec)
    assert set(kit.REQUIRED_CASES) <= set(cases)
    assert "denied_exit0" in cases


@pytest.mark.parametrize(
    ("source", "breach"),
    [
        ("import precis.workers\n", "import precis.workers"),
        ("from precis.utils import x\n", "from precis.utils"),
        ("from precis.lane_adapters import registry\n", "import registry"),
        ("from . import helpers\n", "relative import"),
        (
            "import importlib\nm = importlib.import_module('precis.store')\n",
            "import_module",
        ),
        ("m = __import__('precis.store')\n", "__import__"),
        (
            "try:\n    import requests\nexcept ImportError:\n    pass\n",
            "import requests",
        ),
        ("class C:\n    import precis.jobs\n", "import precis.jobs"),
        ("def f(x=__import__('precis')):\n    pass\n", "__import__"),
    ],
)
def test_the_kit_reads_module_level_imports_from_source(
    source: str, breach: str
) -> None:
    found = kit.import_time_imports(source, "mod.py")
    assert any(breach in line for line in found), found


def test_the_kit_allows_the_standard_library_declare_and_lazy_imports() -> None:
    source = textwrap.dedent(
        """\
        from __future__ import annotations
        import json, os.path
        import precis.lane_adapters.declare
        from precis.lane_adapters import declare
        from precis.lane_adapters.declare import LaneAdapterSpec

        def health():
            import precis.utils
            return ("ok", None)
        """
    )
    assert kit.import_time_imports(source, "mod.py") == []


def test_the_lane_adapters_package_starts_no_process() -> None:
    """The kit takes its launcher from the caller; nothing here launches."""
    package = Path(lane_registry.__file__).parent
    launchers = {"subprocess", "multiprocessing", "pty", "concurrent.futures"}
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not launchers & set(names), f"{path.name} imports {names}"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert not (
                    node.value.id == "os"
                    and node.attr.startswith(
                        ("system", "popen", "fork", "spawn", "exec")
                    )
                ), f"{path.name} calls os.{node.attr}"


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"confinement": ("fs_sandbox", "network_off")}, "confinement"),
        ({"private_data": True}, "private_data"),
    ],
)
def test_an_outside_vendor_spec_is_refused_unconfined_or_with_private_data(
    change: dict[str, object], match: str
) -> None:
    """A spec naming a class other than the first party's declares a scrubbed
    environment and no private data, or it does not construct (the
    fleet-tool rules, as data; step 2 enforces them at launch)."""
    with pytest.raises(SpecError, match=match):
        _valid(**change)
    first_party = (("*", FIRST_PARTY_CLASS),)
    # The same declaration from the first party alone constructs.
    assert _valid(vendor_class=first_party, **change).vendor_class == first_party


def test_a_plugin_breaking_the_outside_vendor_rule_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package(tmp_path, monkeypatch, {})
    plugin = _package(tmp_path, monkeypatch, {"mod": _spec("eta", confinement=())})
    found = Registry(package, points=_points(("eta", f"{plugin}.mod")))
    assert dict(found.entries()) == {}
    assert any("lacks env_scrubbed" in r for r in found.broken().values())


def test_every_registered_outside_adapter_is_confined_and_gets_no_private_data(
    fakes: Registry,
) -> None:
    """Guard over what is registered, beside the constructor's refusal: every
    adapter of the default and the fake registries naming a class other than
    the first party's declares env_scrubbed and no private data. fake_tree
    must be among them, so the guard never runs empty."""
    entries = {
        **{f"default:{n}": e.spec for n, e in lane_registry.entries().items()},
        **{f"fake:{n}": e.spec for n, e in fakes.entries().items()},
    }
    outside = {
        key: spec
        for key, spec in entries.items()
        if any(vendor != FIRST_PARTY_CLASS for _, vendor in spec.vendor_class)
    }
    assert "fake:fake_tree" in outside, (
        "fake_tree must name an outside class, or this guard checks nothing"
    )
    for key, spec in outside.items():
        assert "env_scrubbed" in spec.confinement, key
        assert spec.private_data is False, key


@pytest.mark.parametrize("name", sorted(lane_registry.entries()))
def test_every_registered_adapter_passes_the_kit(name: str, tmp_path: Path) -> None:
    """Empty until step 2 moves the first vendor into precis.lane_adapters."""
    kit.check_adapter(name, launcher=RUN, work=tmp_path)
