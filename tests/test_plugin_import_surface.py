"""Names the released plugin packages import from precis stay importable.

precis-pcb 0.1.0 and precis-se 0.1.0 are on the package index and cannot be
changed. Each ``from precis.x import name`` in them is a promise this
package made by releasing a version they require: taking the name away
breaks an installation that upgrades precis-mcp and keeps its plugin, and
no plugin release can repair that one.

``tests/data/plugin_import_surface.txt`` holds every such import, one
``module name`` to a line (a line with a module alone is ``import module``).
A name leaves the list only when the plugin's requirement on precis-mcp
excludes the release that drops it, and ``docs/upgrading.md`` says so.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

_LIST = Path(__file__).parent / "data" / "plugin_import_surface.txt"


def _surface() -> list[tuple[str, str]]:
    pairs = []
    for line in _LIST.read_text(encoding="utf-8").splitlines():
        module, _, name = line.partition(" ")
        pairs.append((module, name))
    return pairs


def test_the_list_of_plugin_imports_is_there_and_sorted():
    pairs = _surface()
    assert len(pairs) > 300
    assert pairs == sorted(set(pairs))


@pytest.mark.parametrize(
    "module",
    sorted({module for module, _ in _surface()}),
)
def test_every_name_a_released_plugin_imports_is_still_importable(module):
    held = importlib.import_module(module)
    missing = []
    for owner, name in _surface():
        if owner != module or not name or hasattr(held, name):
            continue
        try:
            importlib.import_module(f"{module}.{name}")
        except ImportError:
            missing.append(name)
    assert not missing, (
        f"{module} no longer has {missing}; a released plugin imports "
        "them, so keep the names or exclude this release in the plugin"
    )
