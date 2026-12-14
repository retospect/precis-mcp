"""Keep the SDK range compatible with the FastMCP API Precis imports.

Check the requirement in the project metadata and the resolution in the
lock. An incompatible major would break installs made without the lock.
"""

from __future__ import annotations

import re
import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent


def _mcp_requirement() -> Requirement:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["dependencies"]
    (found,) = [Requirement(d) for d in deps if re.match(r"mcp(\[|[<>=!~ ]|$)", d)]
    return found


def test_the_range_excludes_mcp_2() -> None:
    spec = _mcp_requirement().specifier
    assert Version("2.0.0") not in spec
    assert Version("2.3.0") not in spec
    assert Version("1.30.0") in spec
    assert Version("1.29.0") not in spec


def test_the_installed_mcp_is_in_the_range() -> None:
    assert Version(version("mcp")) in _mcp_requirement().specifier


def test_the_lock_records_the_same_range() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (root,) = [p for p in lock["package"] if p["name"] == "precis-mcp"]
    (entry,) = [
        d
        for d in root["metadata"]["requires-dist"]
        if d["name"] == "mcp" and d.get("extras") == ["cli"]
    ]
    assert SpecifierSet(entry["specifier"]) == _mcp_requirement().specifier
    (locked,) = [p for p in lock["package"] if p["name"] == "mcp"]
    assert Version(locked["version"]) in _mcp_requirement().specifier
