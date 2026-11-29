"""Every secret name the code reads has a ``SecretSpec`` on the /secrets page.

A key the code resolves but the registry does not list can neither be
provisioned from the page nor probed by the weekly credential check
(``/whatneedsdoing``), so its expiry surfaces only as a failing job
(gr496305). The scan is static: it reads ``src/`` with ``ast`` and never
resolves a secret.

Names it can see: string literals, and bare names bound to a string constant
at module level anywhere in ``src/`` (``MP_API_KEY_SECRET``), including dict
values read through ``.items()`` or ``.values()`` loops. Computed names
(f-strings, ``NAME:<login>`` per-user credentials) are
invisible to it by design; per-user credentials are managed on ``/account``.
"""

from __future__ import annotations

import ast
import unicodedata
from functools import cache
from pathlib import Path

import pytest

from precis import secret_status

_SRC = Path(__file__).resolve().parents[2] / "src"

_READERS = frozenset({"get_secret", "require_secret", "reveal_unbound"})

#: Secrets the code reads that are deliberately not on the page, each with
#: the reason. Adding a name here needs the same justification as a SecretSpec.
_NOT_LISTED: dict[str, str] = {}


def _py_files(src: Path) -> list[Path]:
    return sorted(src.rglob("*.py"))


def _strs(value: ast.expr) -> set[str]:
    """String constants a module-level value holds: a literal, or a dict's values."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return {value.value}
    if isinstance(value, ast.Dict):
        return {
            v.value
            for v in value.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        }
    return set()


def _module_constants(tree: ast.Module) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        for t in targets:
            if isinstance(t, ast.Name):
                out.setdefault(t.id, set()).update(_strs(value))
    return out


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")


@cache
def _scan(src: Path) -> dict[str, frozenset[str]]:
    trees: dict[Path, ast.Module] = {}
    local: dict[Path, dict[str, set[str]]] = {}
    # A name imported from another module resolves against every module's
    # constant of that name; a name the module defines itself never does
    # (``ENV_VAR`` is a different string in each of several modules).
    imported: dict[str, set[str]] = {}
    for path in _py_files(src):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        consts = _module_constants(tree)
        local[path] = consts
        for name, values in consts.items():
            imported.setdefault(name, set()).update(values)
        # Walking ~6M AST nodes per file set cost ~40 s a pass and held ~1 GB
        # per xdist worker — a scan in each of five tests pushed the macOS
        # nightly leg over the pytest-timeout kill (gr804717). Python applies
        # NFKC to identifiers before exposing them in the AST, so the text
        # filter must also accept normalized spellings. Parse the original
        # text to preserve literals and source positions.
        normalized = unicodedata.normalize("NFKC", text)
        if any(reader in normalized for reader in _READERS):
            trees[path] = tree
    found: dict[str, set[str]] = {}
    for path, tree in trees.items():
        fors: list[ast.For] = []
        calls: list[ast.Call] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.For):
                fors.append(node)
            elif isinstance(node, ast.Call):
                calls.append(node)
        loop_values: dict[str, set[str]] = {}
        for node in fors:
            if not (
                isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Attribute)
                and isinstance(node.iter.func.value, ast.Name)
            ):
                continue
            method = node.iter.func
            target = node.target
            if (
                method.attr == "items"
                and isinstance(target, ast.Tuple)
                and len(target.elts) == 2
                and all(isinstance(elt, ast.Name) for elt in target.elts)
            ):
                target = target.elts[1]
            elif method.attr != "values":
                continue
            if isinstance(target, ast.Name):
                constant = node.iter.func.value.id
                values = local[path].get(constant) or imported.get(constant, set())
                loop_values.setdefault(target.id, set()).update(values)
        for node in calls:
            if _callee(node) not in _READERS or not node.args:
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Subscript):  # VAULT_SECRET[role]
                arg = arg.value
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                names = {arg.value}
            elif isinstance(arg, ast.Name):
                names = (
                    local[path].get(arg.id)
                    or imported.get(arg.id)
                    or loop_values.get(arg.id, set())
                )
            else:
                continue
            site = f"{path.relative_to(src)}:{node.lineno}"
            for name in names:
                found.setdefault(name, set()).add(site)
    return {name: frozenset(sites) for name, sites in found.items()}


def read_secret_names() -> dict[str, set[str]]:
    """secret name -> ``{path:line}`` sites, for every statically visible read."""
    return {name: set(sites) for name, sites in _scan(_SRC).items()}


def test_scan_sees_the_known_readers() -> None:
    names = read_secret_names()
    assert {"ANTHROPIC_API_KEY", "PRECIS_MP_API_KEY", "ORCID_CLIENT_ID"} <= set(names)


@pytest.mark.parametrize("callee", ["ｇet_secret", "vault.ｇet_secret"])
def test_scan_sees_normalized_reader_identifiers(tmp_path: Path, callee: str) -> None:
    (tmp_path / "reader.py").write_text(f'{callee}("TEST_KEY")\n', encoding="utf-8")
    assert _scan(tmp_path) == {"TEST_KEY": frozenset({"reader.py:1"})}


@pytest.mark.parametrize("name", ["OPENROUTER_API_KEY", "DEEPINFRA_API_KEY"])
def test_scan_sees_dict_driven_provider_keys(name: str) -> None:
    names = read_secret_names()
    assert name in names
    assert any(site.startswith("precis/utils/llm/router.py:") for site in names[name])


@pytest.mark.parametrize(
    "method, target", [("items", "host, secret"), ("values", "secret")]
)
@pytest.mark.parametrize("imported", [False, True])
def test_scan_sees_dict_loop_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    target: str,
    imported: bool,
) -> None:
    constant: str = 'KEYS = {"host": "TEST_PROVIDER_KEY"}\n'
    reader: str = f"for {target} in KEYS.{method}():\n    get_secret(secret)\n"
    if imported:
        (tmp_path / "constants.py").write_text(constant, encoding="utf-8")
        reader = "from constants import KEYS\n" + reader
    else:
        reader = constant + reader
    (tmp_path / "reader.py").write_text(reader, encoding="utf-8")
    monkeypatch.setattr(__name__ + "._SRC", tmp_path)
    names = read_secret_names()
    assert "TEST_PROVIDER_KEY" in names
    assert all(site.startswith("reader.py:") for site in names["TEST_PROVIDER_KEY"])


def test_every_secret_the_code_reads_has_a_spec() -> None:
    registry = {s.name for s in secret_status.KNOWN_SECRETS}
    missing = {
        name: sorted(sites)
        for name, sites in read_secret_names().items()
        if name not in registry and name not in _NOT_LISTED
    }
    assert not missing, (
        "get_secret() names with no SecretSpec in precis.secret_status."
        f"KNOWN_SECRETS (add one, or justify it in _NOT_LISTED): {missing}"
    )


def test_not_listed_entries_are_still_read_and_still_unlisted() -> None:
    registry = {s.name for s in secret_status.KNOWN_SECRETS}
    read = read_secret_names()
    for name, reason in _NOT_LISTED.items():
        assert reason.strip()
        assert name in read, f"{name} is no longer read; drop it from _NOT_LISTED"
        assert name not in registry, f"{name} has a spec now; drop it from _NOT_LISTED"
