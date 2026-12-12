"""The contract every lane adapter passes, as one function over its name.

    check_adapter(name, launcher=..., registry=None)

One parametrised test runs it over every registered adapter, the way
``mcp_dispatch_store.testing.check_store`` holds every store to one
contract. It needs no vendor binary and no login: :func:`install_fake`
puts the fake program (``_fake_agent.py``) on PATH under the adapter's
declared ``program`` name, and the adapter's recorded logs replay through
it.

The kit starts no process itself. Every session it drives goes through the
caller's :class:`Launcher`, a bounded run the kit hands
:data:`HANG_BOUND_S` as its timeout: this repo's tests pass one that runs
through ``precis.workers.admission``; a third-party author passes their own.
Nothing in this package imports ``subprocess``.

What it proves (the design's kit, section 4, items 1 to 5):

1. The module imports nothing first-party at module level but
   :mod:`precis.lane_adapters.declare`, read from its source text as the
   registry reads ``SPEC`` (:func:`import_time_imports`), its imported
   ``SPEC`` equals the one read from source, and it defines the required
   functions. The source-text import check is a layering conformance check
   (a vendor module must be readable without the worker stack); it proves
   nothing about what a module does at import.
2. ``argv(brief, model, effort, tree, grant)`` is a list of strings that
   starts with the program (bare, or resolved to the fake: argv() runs with
   PATH holding the fake alone, and an argv naming any other binary is
   refused before anything runs), carries the model and the effort, holds
   no ``terms.forbid_flags`` and no secret: a canary sits in every
   ``env_secrets`` name and in the grant (whatever ``mcp`` says), and argv
   is searched for it.
3. Launched through the fake program, the brief reaches the session (on
   stdin when ``stdin(brief)`` names a file, in argv otherwise) and the
   session starts in the tree.
4. Every fixture case of the adapter's index replays through the fake and
   reads back as recorded: ``result(log, exit_code)`` gives the expected
   ``ok`` (and ``authored`` where given), ``failure(log)`` the expected
   class. The cases of :data:`REQUIRED_CASES` must each be there or say in
   the index why the program cannot produce one.
5. ``login_present()`` and ``health()`` against the fake: logged in
   (``ok``), logged out (``auth``), binary missing and hung (``unprobed``,
   lane_health's vocabulary); each call returns within :data:`HANG_BOUND_S`.

Fixtures live beside the module: ``<package>/fixtures/`` for an adapter
that is a package, ``fixtures/<name>/`` next to a plain module. The index,
``index.json``, maps a case to ``{"log": <file>, "exit": <code>, "ok":
<bool>, "authored": <bool, optional>, "failure": <class or null>}``, or to
``{"absent": "<why>"}``. At the top level, ``"no_effort": "<why>"`` and
``"no_model_argv": "<why>"`` excuse a program that takes no effort setting
or takes its model outside argv, and ``"probes"`` gives the fake's replies
to the login probe (see :func:`_probe_replies`).
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol

from precis.lane_adapters.declare import (
    FAILURE_CLASSES,
    HEALTH_OUTCOMES,
    Failure,
    LaneAdapterSpec,
    SessionResult,
)
from precis.lane_adapters.registry import Registry, default

__all__ = [
    "HANG_BOUND_S",
    "REQUIRED_CASES",
    "Case",
    "Launch",
    "Launcher",
    "check_adapter",
    "drive",
    "fixture_index",
    "import_time_imports",
    "install_fake",
]

#: The fixture cases every adapter records, or says why it cannot.
REQUIRED_CASES = (
    "success",
    "success_no_final",
    "auth",
    "rate_limit",
    "timeout",
    "empty",
)
#: How long a probe of a hung program may take before the kit fails it.
HANG_BOUND_S = 30.0
#: Values the kit plants where a secret would be; argv must carry neither.
SECRET_CANARY = "canary-secret-4f1c9e"
GRANT_CANARY = "canary-grant-7b2d0a"
#: What the kit asks every adapter to run.
MODEL = "kit-model-1"
EFFORT = "high"
BRIEF = "kit brief: make the change, commit, and stop.\n"

_FAKE = Path(__file__).with_name("_fake_agent.py")
#: The fake program's controls; never inherited from the caller's environment.
_FAKE_ENV = frozenset(
    {"FAKE_AGENT_RECORD", "FAKE_AGENT_REPLAY", "FAKE_AGENT_SLEEP", "FAKE_AGENT_EXIT"}
)


#: The one first-party module a spec module may import while it loads.
_DECLARE = "precis.lane_adapters.declare"
#: Calls that import, or run code, out of sight of the source read.
_DYNAMIC = frozenset(
    {
        "__import__",
        "import_module",
        "exec",
        "eval",
        "exec_module",
        "load_module",
        "run_path",
        "run_module",
    }
)


class Launcher(Protocol):
    """A bounded run, supplied by the caller: the kit itself starts nothing.

    Runs ``argv`` in ``cwd`` with exactly ``env``, ``stdin`` bytes on its
    standard input (``None``: nothing), and returns ``(returncode, stdout,
    stderr)``. It raises when the run outlasts ``timeout`` seconds.
    """

    def __call__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        cwd: Path,
        timeout: float,
        *,
        stdin: bytes | None = None,
    ) -> tuple[int, bytes, bytes]: ...


@dataclass(frozen=True)
class Case:
    """One recorded run of the program and what the adapter must read from it."""

    name: str
    log: Path
    exit_code: int
    ok: bool
    authored: bool | None
    failure: str | None


@dataclass(frozen=True)
class Launch:
    """One session driven through the fake: what was launched and what came back.

    ``log`` is the session's standard output, ``stderr`` its error stream.
    """

    argv: list[str]
    record: dict[str, Any]
    log: str
    exit_code: int
    stderr: str = ""


def install_fake(bin_dir: Path, program: str) -> Path:
    """Put the fake program on ``bin_dir`` under the name ``program``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / program
    shim.write_text(
        f"#!{sys.executable}\n"
        "import runpy, sys\n"
        f"sys.argv[0] = {str(shim)!r}\n"
        f"runpy.run_path({str(_FAKE)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


@contextmanager
def _environ(**values: str | None) -> Iterator[None]:
    """Set (or, for None, remove) environment variables for the block."""
    saved = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def fixtures_dir(module: ModuleType, spec: LaneAdapterSpec) -> Path:
    """Where an adapter module keeps its recorded logs."""
    origin = Path(str(module.__file__))
    if origin.name == "__init__.py":
        return origin.parent / "fixtures"
    return origin.parent / "fixtures" / spec.name


def fixture_index(
    module: ModuleType, spec: LaneAdapterSpec
) -> tuple[dict[str, Case], dict[str, Any]]:
    """The adapter's fixture cases, and the index itself; asserts it is complete."""
    root = fixtures_dir(module, spec)
    index_path = root / "index.json"
    assert index_path.is_file(), f"{spec.name}: no fixture index at {index_path}"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    raw = index.get("cases")
    assert isinstance(raw, dict), f"{spec.name}: the index has no 'cases' object"
    cases: dict[str, Case] = {}
    for name, entry in raw.items():
        assert isinstance(entry, dict), f"{spec.name}: case {name!r} is not an object"
        if "absent" in entry:
            assert isinstance(entry["absent"], str) and entry["absent"].strip(), (
                f"{spec.name}: case {name!r} is absent without saying why"
            )
            continue
        log = root / str(entry.get("log", ""))
        assert log.is_file(), f"{spec.name}: case {name!r} has no log file {log}"
        failure = entry.get("failure")
        assert failure is None or failure in FAILURE_CLASSES, (
            f"{spec.name}: case {name!r} expects unknown failure class {failure!r}"
        )
        assert isinstance(entry.get("ok"), bool), (
            f"{spec.name}: case {name!r} has no 'ok'"
        )
        authored = entry.get("authored")
        assert authored is None or isinstance(authored, bool)
        cases[name] = Case(
            name=name,
            log=log,
            exit_code=int(entry.get("exit", 0)),
            ok=entry["ok"],
            authored=authored,
            failure=failure,
        )
    for required in REQUIRED_CASES:
        assert required in raw, (
            f"{spec.name}: fixture case {required!r} is neither recorded nor "
            "marked absent with a reason"
        )
    return cases, index


def drive(
    module: ModuleType,
    spec: LaneAdapterSpec,
    work: Path,
    *,
    launcher: Launcher,
    replay: Path | None = None,
    exit_code: int = 0,
    model: str = MODEL,
    effort: str | None = EFFORT,
) -> Launch:
    """Launch one session of ``module`` through the fake program in a scratch tree.

    The brief goes in, the fake records what it was given and replays
    ``replay`` as the session's output, and the log and exit code come back
    for ``result()``/``failure()`` to read. ``launcher`` runs it, bounded by
    :data:`HANG_BOUND_S`.
    """
    work.mkdir(parents=True, exist_ok=True)
    tree = work / "tree"
    tree.mkdir(exist_ok=True)
    brief = work / "brief.md"
    brief.write_text(BRIEF, encoding="utf-8")
    bin_dir = work / "bin"
    shim = install_fake(bin_dir, spec.program)
    record_path = work / "record.json"
    record_path.unlink(missing_ok=True)
    secrets = {name: SECRET_CANARY for name in spec.env_secrets}
    # PATH is the fake alone, both while argv() resolves the program and
    # while the session runs: no host binary can be found or started.
    with _environ(PATH=str(bin_dir), **secrets):
        argv = module.argv(brief, model, effort, tree, GRANT_CANARY)
    assert isinstance(argv, list) and argv, f"{spec.name}: argv() gave {argv!r}"
    assert all(isinstance(arg, str) for arg in argv), (
        f"{spec.name}: argv is not a list of strings: {argv!r}"
    )
    assert argv[0] == spec.program or Path(argv[0]).resolve() == shim.resolve(), (
        f"{spec.name}: argv starts with {argv[0]!r}, not the program "
        f"{spec.program!r} on PATH; the kit will not run it"
    )
    stdin_fn = getattr(module, "stdin", None)
    stdin_path = stdin_fn(brief) if callable(stdin_fn) else None
    env = {key: value for key, value in os.environ.items() if key not in _FAKE_ENV}
    env.update(secrets)
    env.update(
        {
            "PATH": str(bin_dir),
            "FAKE_AGENT_RECORD": str(record_path),
            "FAKE_AGENT_EXIT": str(exit_code),
        }
    )
    if replay is not None:
        env["FAKE_AGENT_REPLAY"] = str(replay)
    given = Path(stdin_path).read_bytes() if stdin_path is not None else None
    returncode, out, err = launcher(argv, env, tree, HANG_BOUND_S, stdin=given)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    return Launch(
        argv=argv,
        record=record,
        log=out.decode("utf-8", errors="replace"),
        exit_code=returncode,
        stderr=err.decode("utf-8", errors="replace"),
    )


def _import_time(tree: ast.Module) -> Iterator[ast.AST]:
    """Every node of ``tree`` that runs while the module loads.

    Function and lambda bodies run only when called and are skipped; their
    decorators and default values run at definition and are kept. Class
    bodies run at definition and are kept.
    """
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            if not isinstance(node, ast.Lambda):
                stack.extend(node.decorator_list)
            stack.extend(node.args.defaults)
            stack.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        stack.extend(ast.iter_child_nodes(node))


def _stdlib(name: str) -> bool:
    return name.split(".")[0] in sys.stdlib_module_names


def import_time_imports(source: str, where: str) -> list[str]:
    """What ``source`` imports while it loads beyond the standard library and
    :mod:`precis.lane_adapters.declare`, one line per breach; empty is clean.

    Read from the text, as :func:`~precis.lane_adapters.registry.spec_from_source`
    reads ``SPEC``: no interpreter starts and nothing is imported. A relative
    import and a dynamic one (``importlib.import_module``, ``__import__``,
    ``exec``, ``runpy``) are breaches too, since the text does not say what
    they load. What this cannot see: an import inside a function the module
    calls while it loads (a top-level call, a decorator, a default value),
    and what a standard-library module does when imported.
    """
    try:
        tree = ast.parse(source, filename=where)
    except SyntaxError as error:
        return [f"{where}: does not parse: {error}"]
    found: list[str] = []
    for node in _import_time(tree):
        line = f"{where}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not (_stdlib(alias.name) or alias.name == _DECLARE):
                    found.append(f"{line}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                found.append(f"{line}: relative import from {'.' * node.level}{module}")
            elif module == "precis.lane_adapters":
                found.extend(
                    f"{line}: from {module} import {alias.name}"
                    for alias in node.names
                    if alias.name != "declare"
                )
            elif not (module == _DECLARE or _stdlib(module)):
                found.append(f"{line}: from {module} import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            called = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else None
            )
            if called in _DYNAMIC:
                found.append(f"{line}: {called}() while loading")
    return found


def _check_module_imports(module: ModuleType) -> None:
    """Item 1: at module level, only the standard library and ``declare``."""
    origin = getattr(module, "__file__", None)
    assert origin, f"{module.__name__} has no source file to read"
    source = Path(origin).read_text(encoding="utf-8")
    found = import_time_imports(source, origin)
    assert not found, (
        f"{module.__name__} imports more than the standard library and "
        f"{_DECLARE} at module level: " + "; ".join(found)
    )


def _check_argv(
    module: ModuleType,
    spec: LaneAdapterSpec,
    work: Path,
    index: dict[str, Any],
    launcher: Launcher,
) -> None:
    """Items 2 and 3: the command line, and the session it starts."""
    launch = drive(module, spec, work, launcher=launcher)
    argv = launch.argv
    joined = "\n".join(argv)
    if "no_model_argv" not in index:
        assert MODEL in joined, f"{spec.name}: argv does not carry the model: {argv!r}"
    if "no_effort" not in index:
        # ``--effort high``, ``--effort=high`` or ``-c reasoning_effort=high``.
        assert any(arg == EFFORT or arg.endswith("=" + EFFORT) for arg in argv[1:]), (
            f"{spec.name}: argv does not carry the effort: {argv!r}"
        )
    for canary in (SECRET_CANARY, GRANT_CANARY):
        assert canary not in joined, f"{spec.name}: argv carries a secret value"
    for flag in spec.terms.forbid_flags:
        assert not any(arg == flag or arg.startswith(flag + "=") for arg in argv), (
            f"{spec.name}: argv carries the forbidden flag {flag}"
        )
    record = launch.record
    assert Path(record["cwd"]).resolve() == (work / "tree").resolve(), (
        f"{spec.name}: the session started in {record['cwd']}, not the tree"
    )
    stdin_fn = getattr(module, "stdin", None)
    if callable(stdin_fn) and stdin_fn(work / "brief.md") is not None:
        assert record["stdin"] == BRIEF, (
            f"{spec.name}: the brief did not arrive on stdin"
        )
    else:
        brief = str(work / "brief.md")
        assert BRIEF in record["argv"] or any(brief in arg for arg in record["argv"]), (
            f"{spec.name}: the brief reaches the session neither on stdin nor in argv"
        )


def _check_cases(
    module: ModuleType,
    spec: LaneAdapterSpec,
    work: Path,
    cases: dict[str, Case],
    launcher: Launcher,
) -> None:
    """Item 4: every recorded run reads back as the index says."""
    for case in cases.values():
        launch = drive(
            module,
            spec,
            work / case.name,
            launcher=launcher,
            replay=case.log,
            exit_code=case.exit_code,
        )
        assert launch.exit_code == case.exit_code
        assert launch.log == case.log.read_text(encoding="utf-8", errors="replace"), (
            f"{spec.name}/{case.name}: the replayed log differs from the fixture"
        )
        read = module.result(launch.log, launch.exit_code)
        assert isinstance(read, SessionResult), (
            f"{spec.name}: result() gave {type(read).__name__}, not a SessionResult"
        )
        assert read.ok is case.ok, f"{spec.name}/{case.name}: result().ok is {read.ok}"
        if case.authored is not None:
            assert read.authored is case.authored, (
                f"{spec.name}/{case.name}: result().authored is {read.authored}"
            )
        failed = module.failure(launch.log)
        assert failed is None or isinstance(failed, Failure), (
            f"{spec.name}: failure() gave {type(failed).__name__}, not a Failure"
        )
        got = failed.cls if failed is not None else None
        assert got == case.failure, (
            f"{spec.name}/{case.name}: failure() is {got!r}, expected {case.failure!r}"
        )


def _timed[T](spec: LaneAdapterSpec, scenario: str, call: Callable[[], T]) -> T:
    """Run one probe; fail when it outlasts :data:`HANG_BOUND_S`."""
    started = time.monotonic()
    value = call()
    took = time.monotonic() - started
    assert took < HANG_BOUND_S, (
        f"{spec.name}: a probe took {took:.0f}s ({scenario}); "
        f"the bound is {HANG_BOUND_S:.0f}s"
    )
    return value


def _probe_replies(
    spec: LaneAdapterSpec, index: dict[str, Any], root: Path
) -> dict[str, dict[str, str]] | None:
    """The fake's reply per probe scenario, from the index's ``probes``.

    ``{"logged_in": {"log": <file>, "exit": 0}, "logged_out": {...}}``
    replays what the real program prints to its probe; each defaults to no
    output with exit 0 (logged in) or 1 (logged out). ``{"absent":
    "<why>"}`` skips the probe check for a program the probes do not run
    (a key check, say). None means skip.
    """
    probes = index.get("probes", {})
    assert isinstance(probes, dict), (
        f"{spec.name}: the index's 'probes' is not an object"
    )
    if "absent" in probes:
        assert isinstance(probes["absent"], str) and probes["absent"].strip(), (
            f"{spec.name}: the probe check is absent without saying why"
        )
        return None
    replies: dict[str, dict[str, str]] = {}
    for scenario, default_exit in (("logged_in", 0), ("logged_out", 1)):
        entry = probes.get(scenario, {})
        reply = {"FAKE_AGENT_EXIT": str(int(entry.get("exit", default_exit)))}
        if entry.get("log"):
            log = root / str(entry["log"])
            assert log.is_file(), f"{spec.name}: probe reply {log} is missing"
            reply["FAKE_AGENT_REPLAY"] = str(log)
        replies[scenario] = reply
    return replies


def _check_probes(
    module: ModuleType, spec: LaneAdapterSpec, work: Path, index: dict[str, Any]
) -> None:
    """Item 5: the probes against the fake, logged in and out, missing, hung.

    The outcomes are lane_health's: a missing binary and a hung probe are
    ``unprobed`` (lane_health parks a lane on anything but ``ok`` and
    ``unprobed``, and a host without the program is no reason to park).
    """
    replies = _probe_replies(spec, index, fixtures_dir(module, spec))
    if replies is None:
        return
    bin_dir = work / "probe-bin"
    install_fake(bin_dir, spec.program)
    empty = work / "empty-bin"
    empty.mkdir(parents=True, exist_ok=True)
    hang = {"FAKE_AGENT_SLEEP": str(int(HANG_BOUND_S) + 5)}
    scenarios = {
        "logged in": (str(bin_dir), replies["logged_in"], True, "ok"),
        "logged out": (str(bin_dir), replies["logged_out"], False, "auth"),
        "binary missing": (str(empty), {}, False, "unprobed"),
        "hung": (str(bin_dir), hang, False, "unprobed"),
    }
    for scenario, (path, fake, present, outcome) in scenarios.items():
        env: dict[str, str | None] = dict.fromkeys(_FAKE_ENV)
        env.update({"PATH": path, **fake})
        with _environ(**env):
            got = _timed(spec, scenario, module.login_present)
            health = _timed(spec, scenario, module.health)
        assert got is present, f"{spec.name}: login_present() is {got} ({scenario})"
        assert (
            isinstance(health, tuple)
            and len(health) == 2
            and health[0] in HEALTH_OUTCOMES
            and (health[1] is None or isinstance(health[1], str))
        ), f"{spec.name}: health() gave {health!r} ({scenario})"
        assert health[0] == outcome, (
            f"{spec.name}: health() is {health[0]!r} ({scenario}), expected {outcome!r}"
        )


def check_adapter(
    name: str,
    *,
    launcher: Launcher,
    registry: Registry | None = None,
    work: Path | None = None,
) -> None:
    """Hold adapter ``name`` to the contract; raises AssertionError on the first breach.

    ``launcher`` runs every session the kit drives; the kit starts none itself.
    """
    registry = registry if registry is not None else default()
    assert name in registry.entries(), (
        f"{name} is not a registered lane adapter: {dict(registry.broken())}"
    )
    module = registry.load(name)
    spec = registry.spec(name)
    _check_module_imports(module)
    cases, index = fixture_index(module, spec)
    if work is None:
        with tempfile.TemporaryDirectory(prefix=f"lane-kit-{name}-") as scratch:
            _run(module, spec, Path(scratch), cases, index, launcher)
    else:
        _run(module, spec, work, cases, index, launcher)


def _run(
    module: ModuleType,
    spec: LaneAdapterSpec,
    work: Path,
    cases: dict[str, Case],
    index: dict[str, Any],
    launcher: Launcher,
) -> None:
    _check_argv(module, spec, work / "argv", index, launcher)
    _check_cases(module, spec, work / "cases", cases, launcher)
    _check_probes(module, spec, work / "probes", index)
