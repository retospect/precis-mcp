"""Blind ``except`` ratchet — the count may only go down (gr692049).

Broad ``except Exception`` handlers hide bugs and, inside a loop or
worker tick, build spin loops: a persistent failure is caught, swallowed
and retried at full rate forever. Ruff's BLE001 (blind-except) can name
every site — 1226 at this ratchet's landing — but can't be switched on
in ``select`` without reddening the gate on all of them, so this test
re-implements the rule's semantics as an AST scan and pins the offenders
in a baseline that only shrinks. When the count reaches zero, BLE001
moves into ``select`` and this file retires.

Ruff semantics reproduced (``flake8_blind_except`` port, verified against
ruff 0.17.3):

* flagged: an ``except`` whose type resolves to ``Exception`` or
  ``BaseException``, alone or inside a tuple. A bare ``except:`` is NOT a
  BLE001 site (that is E722's job) and is not counted;
* exempt: the handler body re-raises — a bare ``raise``, or ``raise
  <name>`` / ``raise ... from <name>`` naming the ``as`` binding;
* exempt: the body logs the exception — an expression-statement call
  ``<logger>.exception(...)``, or ``<logger>.<method>(..., exc_info=<not
  provably false>)`` for the standard logging methods, where
  ``<logger>``'s last dotted segment starts with ``log``/``LOG`` or ends
  with ``logger``/``logging``/``LOGGER``/``LOGGING``, or the receiver is
  an inline ``*.getLogger(...)``/``*.Logger(...)`` call;
* scanned: every ``*.py`` plus extensionless files with a ``python``
  shebang (ruff covers those too, e.g. under ``scripts/``);
* neither visitor descends into a nested ``try``, ``def`` or ``class``
  inside the handler, matching ruff's statement walker.

A ``# noqa: BLE001`` on the ``except`` line does NOT drop a site from the
count: the annotation documents acceptability for the day BLE001 is
enabled, it never hides a site from the inventory — otherwise a new
blind catch could dodge the ratchet by arriving pre-annotated.

Existing offenders are pinned in ``tests/data/blind_except_baseline.json``
as a ONE-WAY floor keyed ``file::enclosing function::Exception|BaseException``
-> count (no line numbers, so unrelated edits do not churn it). The test
fails when

* a key's count rises or a new key appears: catch a typed set, or
  re-raise, or log the exception — annotate ``# noqa: BLE001 — <why>``
  only where the catch-all is the design (a plugin/poison-pill boundary
  is named in the spec);
* a count falls: lower the baseline (it only ever goes down).

Enforcement: the baseline may never rise against ``origin/main``'s copy
(``test_baseline_not_raised_against_main``), so a new violation cannot ship
with a matching baseline bump. ``--inventory`` lists every site as
``risk file:line function`` (risk: ``loop`` = inside a loop/worker tick,
the spin-loop shape; ``swallow`` = silent pass/continue; ``handled``), and
``test_inventory_warns_by_risk`` emits the per-class totals as a pytest
warning (BLE001 as a warning, never red).

Rollout (gr692049): fix ``loop`` sites first (typed catch + logged, counted
failure that backs off), then ``swallow`` (log at minimum), ~20 sites per
land; the rest are ``handled`` and get ``# noqa: BLE001 — <why>`` or a
typed catch. RUF012 and B905 stay in ruff's ``ignore`` list for now (165
hits together, mostly autofix-unsafe); each needs per-package review and is
a separate follow-up, not part of this ratchet.

Regenerate only downwards: ``uv run python
tests/test_blind_except_ratchet.py --write`` refuses to raise or add any
entry.
"""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import warnings
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType

# ``python tests/test_blind_except_ratchet.py --write`` puts ``tests/``
# on sys.path, not the repo root — re-root so the sibling import works
# both standalone and under pytest.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests._policy_scan import NOT_A_VERDICT, ScanIncomplete, read_text

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "data" / "blind_except_baseline.json"

_TREES = ("src", "scripts", "tests", "deploy", "docker", "bench")
_SKIP = {".claude", ".venv", "node_modules", "build", ".git", "__pycache__"}
# Leave room for diagnostics before pytest-timeout's 300s worker deadline.
_SCAN_TIMEOUT = 120

_BLIND = {"Exception", "BaseException"}
#: ``ruff ... is_logger_method_name`` — the logging methods that exempt a
#: blind catch only when ``exc_info`` is enabled.
_LOG_METHODS = {
    "debug",
    "info",
    "warning",
    "warn",
    "error",
    "exception",
    "critical",
    "fatal",
    "log",
}


def _blind_type(type_: ast.expr | None) -> str | None:
    """``'Exception'``/``'BaseException'`` when the handler type is blind.

    A bare ``except:`` (``type_`` None) is not a BLE001 site — ruff
    returns early — and neither is a tuple without a blind member.
    """
    if type_ is None:
        return None
    elts = type_.elts if isinstance(type_, ast.Tuple) else [type_]
    for elt in elts:
        if isinstance(elt, ast.Name) and elt.id in _BLIND:
            return elt.id
        if isinstance(elt, ast.Attribute) and elt.attr in _BLIND:
            return elt.attr
    return None


def _imports(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    """``(imported names, logging-module aliases, logging from-imports)``.

    ``imported`` is every name an ``import``/``from-import`` binds —
    ruff's ``resolve_qualified_name`` answers for these, and only a
    ``logging`` target makes a logger candidate. ``logging_names`` is
    the aliases bound to the ``logging`` module itself (``import
    logging``, ``import logging as lg``, ``import logging.handlers``
    binds ``logging``). ``from_logging`` is names from-imported out of
    ``logging`` (``from logging import exception``)."""
    imported: set[str] = set()
    logging_names: set[str] = set()
    from_logging: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                imported.add(bound)
                if alias.name == "logging" or alias.name.startswith("logging."):
                    logging_names.add(bound)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                imported.add(bound)
                if node.module == "logging":
                    from_logging.add(bound)
    return imported, logging_names, from_logging


def _logger_tail(
    expr: ast.expr,
    imported: set[str],
    logging_names: set[str],
    from_logging: set[str],
) -> bool:
    """``is_logger_candidate`` for name/dotted receivers.

    Ruff first resolves the receiver to a qualified name: a binding that
    resolves (an import) is a candidate only when it lands on ``logging``
    itself — a ``from x import log`` used as a logger does NOT exempt.
    Unresolvable names (locals, parameters, module-level logger globals)
    fall to the name check: the last dotted segment starts with
    ``log``/``LOG`` or ends with ``logger``/``logging``/``LOGGER``/
    ``LOGGING``. An inline ``*.getLogger(...)``/``*.Logger(...)`` call
    receiver counts too."""
    if isinstance(expr, ast.Call):
        func = ast.unparse(expr.func)
        head = func.split(".", 1)[0]
        if head in imported and head not in logging_names | from_logging:
            return False
        return func.endswith("getLogger") or func.endswith("Logger")
    segs: list[str] = []
    node: ast.expr = expr
    while isinstance(node, ast.Attribute):
        segs.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return False
    head = node.id
    if head in imported:
        # Resolves to a qualified name: candidate only when the binding
        # IS the logging module (``import logging``/``import logging as
        # lg``); every other import — even one named ``log`` — is not.
        return head in logging_names
    tail = segs[0] if segs else head
    return (
        tail.startswith("log")
        or tail.startswith("LOG")
        or tail.endswith("logger")
        or tail.endswith("logging")
        or tail.endswith("LOGGER")
        or tail.endswith("LOGGING")
    )


def _exc_info_enabled(call: ast.Call) -> bool:
    """``exc_info`` present and not provably false — ruff's
    ``Truthiness ... != Some(false)``: only a literal falsy constant
    (or a name provably false, unresolvable here) fails."""
    for kw in call.keywords:
        if kw.arg == "exc_info":
            if isinstance(kw.value, ast.Constant):
                return bool(kw.value.value)
            return True
    return False


def _exempt(
    handler: ast.ExceptHandler,
    bound: str | None,
    imported: set[str],
    logging_names: set[str],
    from_logging: set[str],
) -> bool:
    """Ruff's two exemptions: a matching ``raise`` or an exception-logging
    call, found among the handler's statements at any depth EXCEPT inside
    a nested ``try``/``def``/``class`` (ruff's visitors skip those)."""
    seen = False

    def visit_stmt(stmt: ast.stmt) -> None:
        nonlocal seen
        if seen or isinstance(
            stmt,
            ast.Try
            | ast.TryStar
            | ast.FunctionDef
            | ast.AsyncFunctionDef
            | ast.ClassDef,
        ):
            return
        if isinstance(stmt, ast.Raise):
            if (stmt.exc is None and stmt.cause is None) or (
                bound is not None
                and (
                    (isinstance(stmt.exc, ast.Name) and stmt.exc.id == bound)
                    or (isinstance(stmt.cause, ast.Name) and stmt.cause.id == bound)
                )
            ):
                seen = True
            return
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            func = call.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _LOG_METHODS
                and _logger_tail(func.value, imported, logging_names, from_logging)
                and (func.attr == "exception" or _exc_info_enabled(call))
            ):
                seen = True
                return
            # A bare ``exception(...)`` exempts only when it resolves to
            # ``logging.exception`` — i.e. was from-imported.
            if (
                isinstance(func, ast.Name)
                and func.id == "exception"
                and "exception" in from_logging
            ):
                seen = True
                return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                visit_stmt(child)

    for stmt in handler.body:
        visit_stmt(stmt)
    return seen


@dataclass(frozen=True)
class Site:
    """One blind catch for the inventory (file:line + enclosing function)."""

    file: str
    line: int
    scope: str
    kind: str
    risk: str
    annotated: bool


#: Risk classes, highest first (the spec's fix order, gr692049):
#: ``loop`` — inside a loop/worker tick, the spin-loop shape; ``swallow``
#: — the body neither logs nor re-raises nor returns anything but a
#: sentinel (pass/continue/bare return); ``handled`` — anything else.
RISKS = ("loop", "swallow", "handled")


def _risk(handler: ast.ExceptHandler, in_loop: bool) -> str:
    if in_loop:
        return "loop"
    silent = all(
        isinstance(s, ast.Pass | ast.Continue | ast.Break)
        or (isinstance(s, ast.Return) and s.value is None)
        or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        for s in handler.body
    )
    return "swallow" if silent else "handled"


def _has_noqa(lines: list[str], lineno: int) -> bool:
    return 0 < lineno <= len(lines) and "noqa: BLE001" in lines[lineno - 1]


class _Scan:
    """One file's blind-except offenders, keyed ``file::qualname::kind``."""

    def __init__(self, rel: str, source: str) -> None:
        self.bad: Counter[str] = Counter()
        self.sites: list[Site] = []
        self._rel = rel
        tree = ast.parse(source)
        self._lines = source.splitlines()
        self._imported, self._logging_names, self._from_logging = _imports(tree)
        self._visit(tree, [], False)

    def _visit(self, node: ast.AST, stack: list[str], in_loop: bool) -> None:
        for ch in ast.iter_child_nodes(node):
            inner_stack = stack
            inner_loop = in_loop or isinstance(ch, ast.For | ast.AsyncFor | ast.While)
            if isinstance(ch, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner_stack = [*stack, ch.name]
                inner_loop = False  # a def starts a fresh loop context
            if isinstance(ch, ast.ExceptHandler):
                kind = _blind_type(ch.type)
                if kind is not None and not _exempt(
                    ch, ch.name, self._imported, self._logging_names, self._from_logging
                ):
                    scope = ".".join(stack) or "<module>"
                    self.bad[f"{self._rel}::{scope}::{kind}"] += 1
                    self.sites.append(
                        Site(
                            self._rel,
                            ch.lineno,
                            scope,
                            kind,
                            _risk(ch, in_loop),
                            _has_noqa(self._lines, ch.lineno),
                        )
                    )
            self._visit(ch, inner_stack, inner_loop)


def scan_source(rel: str, source: str) -> _Scan:
    return _Scan(rel, source)


def _is_python_script(p: Path) -> bool:
    """An extensionless file with a ``python`` shebang (ruff lints these)."""
    if p.suffix:
        return False
    try:
        with p.open("rb") as fh:
            head = fh.readline(200)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ScanIncomplete(exc, f"opening {p}") from exc
    return head.startswith(b"#!") and b"python" in head


def _is_test_harness(p: Path) -> bool:
    return p.relative_to(ROOT).parts[:3] == ("src", "precis", "testing")


def _files(tree: str) -> list[Path]:
    """Python sources under ``tree`` in one walk that prunes ``_SKIP`` dirs.

    Prune skipped directories before opening them. Use explicit stat calls
    for candidate files so an unreadable path cannot disappear from the scan.
    """
    root = ROOT / tree
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            return []
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ScanIncomplete(exc, f"probing {root}") from exc

    for attempt in (1, 2):
        out: list[Path] = []
        try:
            pending = [root]
            while pending:
                directory = pending.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.name in _SKIP:
                            continue
                        p = directory / entry.name
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(p)
                            continue
                        python_name = entry.name.endswith(".py")
                        if not python_name and p.suffix:
                            continue
                        try:
                            mode = entry.stat().st_mode
                        except FileNotFoundError:
                            # A removed file or dangling symlink has no source.
                            continue
                        if stat.S_ISREG(mode) and (python_name or _is_python_script(p)):
                            out.append(p)
        except FileNotFoundError as exc:
            # a sibling test's scratch dir vanished mid-walk: retry once
            if attempt == 2:
                raise ScanIncomplete(exc, f"walking {root}") from exc
        except OSError as exc:
            raise ScanIncomplete(exc, f"walking {root}") from exc
        else:
            # ``precis.testing`` is test-harness code (it was tests/conftest.py)
            return sorted(p for p in out if not _is_test_harness(p))
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class _TreeScan:
    paths: frozenset[str]
    sites: tuple[Site, ...]
    counts: Mapping[str, int]


def _scan_trees(trees: tuple[str, ...]) -> _TreeScan:
    parsed: set[str] = set()
    sites: list[Site] = []
    counts: Counter[str] = Counter()
    for tree in trees:
        print(f"walking {tree}/", file=sys.stderr, flush=True)
        for p in _files(tree):
            rel = str(p.relative_to(ROOT))
            print(f"scanning {rel}", file=sys.stderr, flush=True)
            try:
                source = read_text(p)
            except UnicodeDecodeError:
                continue
            if not source:
                continue
            try:
                result = scan_source(rel, source)
            except SyntaxError:
                continue
            parsed.add(rel)
            sites.extend(result.sites)
            counts.update(result.bad)
    return _TreeScan(frozenset(parsed), tuple(sites), MappingProxyType(counts))


@cache
def _scans(*trees: str) -> _TreeScan:
    """Keep full scans outside the pytest worker (gr829792).

    A fatal parser exit or a stalled scan becomes an ordinary test error
    with the child status and recent paths. Cache successful results only.
    """
    command = [sys.executable, "-X", "faulthandler", __file__, "--scan-trees", *trees]
    try:
        child = subprocess.run(
            command, capture_output=True, timeout=_SCAN_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        progress = (exc.stderr or b"")[-4000:].decode("utf-8", errors="replace")
        raise RuntimeError(
            f"blind-except scan exceeded {_SCAN_TIMEOUT}s; {NOT_A_VERDICT}\n{progress}"
        ) from exc
    except OSError as exc:
        raise ScanIncomplete(exc, "starting the blind-except scanner") from exc
    if child.returncode:
        status = (
            f"killed by signal {-child.returncode}"
            if child.returncode < 0
            else f"exited with status {child.returncode}"
        )
        progress = child.stderr[-4000:].decode("utf-8", errors="replace")
        raise RuntimeError(
            f"blind-except scanner {status}; {NOT_A_VERDICT}\n{progress}"
        )
    payload = json.loads(child.stdout)
    return _TreeScan(
        frozenset(payload["paths"]),
        tuple(Site(**site) for site in payload["sites"]),
        MappingProxyType(payload["counts"]),
    )


def inventory() -> list[Site]:
    """Every blind-catch site, ordered highest risk first then file:line."""
    return sorted(
        _scans(*_TREES).sites, key=lambda s: (RISKS.index(s.risk), s.file, s.line)
    )


def scan() -> dict[str, int]:
    return dict(sorted(_scans(*_TREES).counts.items()))


def _prior_baseline() -> dict[str, int] | None:
    """The baseline as ``origin/main`` pins it — the floor a branch may not
    raise, so a new violation cannot ride in with a matching baseline bump.
    ``None`` when git/the ref/the file is unavailable (shallow CI clone,
    first landing) — the in-tree comparison still runs."""
    try:
        res = subprocess.run(
            ["git", "show", "origin/main:tests/data/blind_except_baseline.json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    try:
        return dict(json.loads(res.stdout)["baseline"])
    except (ValueError, KeyError, TypeError):
        return None


def _baseline() -> dict[str, int]:
    return dict(json.loads(BASELINE.read_text(encoding="utf-8"))["baseline"])


def test_checker_flags_synthetic_violations() -> None:
    flagged = {
        # The plain blind catch.
        "def f():\n    try: x()\n    except Exception: pass\n": "::Exception",
        "def f():\n    try: x()\n    except BaseException: pass\n": "::BaseException",
        # A blind member inside a tuple is still blind.
        "def f():\n    try: x()\n    except (KeyError, Exception): pass\n": "::Exception",
        # ``log.warning`` without exc_info does not exempt.
        "def f():\n    try: x()\n    except Exception: log.warning('x')\n": "::Exception",
        # A non-logger receiver does not exempt.
        "def f():\n    try: x()\n    except Exception: foo.exception('x')\n": "::Exception",
        # ``raise SomeOther()`` without the bound name does not exempt.
        "def f():\n    try: x()\n    except Exception as e: raise Boom()\n": "::Exception",
        # A ``log`` imported from a non-logging module resolves to a
        # qualified name, so ruff never treats it as a logger (the real
        # sites: src/precis/cli/_worker_passes.py's four catches).
        "from x import log\n"
        "def f():\n    try: x()\n    except Exception: log.exception('x')\n": "::Exception",
        # An exemption inside a nested try does not count for the outer
        # handler (ruff's visitors skip nested try/def/class bodies).
        "def f():\n    try: x()\n    except Exception:\n"
        "        try: log.exception('x')\n        except OSError: pass\n": "::Exception",
    }
    for src, suffix in flagged.items():
        scan = scan_source("x.py", src)
        assert any(k.endswith(suffix) for k in scan.bad), (
            f"{suffix} not flagged: {dict(scan.bad)}"
        )
    exempt_srcs = (
        "def f():\n    try: x()\n    except Exception: raise\n",
        "def f():\n    try: x()\n    except Exception as e: raise e\n",
        "def f():\n    try: x()\n    except Exception as e: raise Boom() from e\n",
        "def f():\n    try: x()\n    except Exception: log.exception('x')\n",
        "def f():\n    try: x()\n    except Exception: log.error('x', exc_info=True)\n",
        "def f():\n    try: x()\n    except Exception:\n"
        "        if cond: log.exception('x')\n",
        "def f():\n    try: x()\n    except Exception:\n"
        "        for i in y: LOGGER.exception('x')\n",
        "import logging\n"
        "def f():\n    try: x()\n    except Exception: logging.exception('x')\n",
        "import logging as lg\n"
        "def f():\n    try: x()\n    except Exception: lg.exception('x')\n",
        # Not blind: a typed catch and a bare except (E722's job).
        "def f():\n    try: x()\n    except KeyError: pass\n",
        "def f():\n    try: x()\n    except: pass\n",
    )
    for src in exempt_srcs:
        assert not scan_source("x.py", src).bad, f"flagged: {src}"


def test_baseline_not_raised_against_main() -> None:
    prior = _prior_baseline()
    if prior is None:
        return  # no origin/main baseline to compare (shallow clone / first land)
    raised = {
        k: (prior.get(k, 0), n) for k, n in _baseline().items() if n > prior.get(k, 0)
    }
    assert not raised, (
        "baseline raised or extended versus origin/main (main -> branch): "
        f"{raised}. The baseline only goes down; fix the handlers instead."
    )


def test_inventory_warns_by_risk() -> None:
    """BLE001 as a warning: a classified summary of the open inventory (the
    full file:line list is ``--inventory``). Loud, never red."""
    sites = inventory()
    by_risk = Counter(s.risk for s in sites)
    warnings.warn(
        "BLE001 blind-except inventory: "
        + ", ".join(f"{r}={by_risk.get(r, 0)}" for r in RISKS)
        + f" (total {len(sites)}; `python tests/test_blind_except_ratchet.py "
        "--inventory` lists file:line)",
        stacklevel=1,
    )
    assert all(s.risk in RISKS for s in sites)


def test_scan_covers_extensionless_python() -> None:
    assert "scripts" in _TREES, "ratchet scan must include scripts/"
    files = _files("scripts")
    bare = {str(p.relative_to(ROOT)) for p in files if not p.name.endswith(".py")}
    assert bare, "no extensionless python script found under scripts/"
    # Coverage, not offenders: every extensionless python script must reach
    # the parser. Asserting a scan KEY instead would go permanently red the
    # day the ratchet fixes the last blind catch in one of these files.
    missing = bare - _scans("scripts").paths
    assert not missing, (
        "extensionless python script(s) skipped by the scan (undecodable "
        f"or unparseable): {sorted(missing)}"
    )
    # The extensionless scan must add to the ``*.py`` scan, not replace it.
    suffixed = {str(p.relative_to(ROOT)) for p in files if p.name.endswith(".py")}
    assert suffixed, "no *.py file found under scripts/"
    assert suffixed & _scans("scripts").paths, "scripts/*.py files were not scanned"


def test_risk_classification() -> None:
    src = (
        "def f():\n"
        "    for i in y:\n"
        "        try: x()\n"
        "        except Exception: pass\n"
        "    try: x()\n"
        "    except Exception: pass\n"
        "    try: x()\n"
        "    except Exception as e: return str(e)\n"
    )
    risks = [s.risk for s in scan_source("x.py", src).sites]
    assert risks == ["loop", "swallow", "handled"]


def test_no_new_blind_excepts() -> None:
    base = _baseline()
    now = scan()
    worse = {k: (base.get(k, 0), n) for k, n in now.items() if n > base.get(k, 0)}
    assert not worse, (
        "blind except(s) beyond the frozen baseline (pinned -> now): "
        f"{worse}. Catch a typed set, re-raise, or log the exception — "
        "# noqa: BLE001 — <why> only where the catch-all is the design "
        "(and it stays in the inventory either way)."
    )


def test_baseline_only_goes_down() -> None:
    base = _baseline()
    now = scan()
    stale = {k: (n, now.get(k, 0)) for k, n in base.items() if now.get(k, 0) < n}
    assert not stale, (
        "baseline is higher than the tree (pinned -> now): "
        f"{stale}. Lower it: uv run python "
        "tests/test_blind_except_ratchet.py --write"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--scan-trees"]:
        result = _scan_trees(tuple(sys.argv[2:]))
        print(
            json.dumps(
                {
                    "paths": sorted(result.paths),
                    "sites": [asdict(site) for site in result.sites],
                    "counts": dict(result.counts),
                }
            )
        )
    elif "--write" in sys.argv:
        now = scan()
        if BASELINE.is_file():
            baseline = _baseline()
            lowered = {
                k: n for k, n in now.items() if k in baseline and n < baseline[k]
            }
            raised = {k: n for k, n in now.items() if n > baseline.get(k, 0)}
            if raised:
                sys.exit(
                    "refusing to raise/add baseline entries: "
                    + ", ".join(sorted(raised))
                    + " — fix or annotate those handlers instead"
                )
            merged = {**baseline, **lowered}
            merged = {k: n for k, n in merged.items() if k in now}
        else:
            merged = now
        BASELINE.write_text(
            json.dumps({"baseline": merged}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(
            f"baseline written: {sum(merged.values())} sites across {len(merged)} keys"
        )
    elif "--inventory" in sys.argv:
        for s in inventory():
            note = " [noqa]" if s.annotated else ""
            print(f"{s.risk:8} {s.file}:{s.line} {s.scope} {s.kind}{note}")
    else:
        print(json.dumps(scan(), indent=2, sort_keys=True))
