"""pytest plugin: put extra kind modules on the scan path before collection.

Only ``tests/test_content_brandnew_kind.py`` uses it, to run the shared test
files in a fresh interpreter as a lane would see them with one more kind
landed: ``python -m pytest -p tests.extra_kinds_plugin ...`` with
``PRECIS_TEST_EXTRA_KINDS`` naming a directory that holds

- ``kinds/<kind>.py``: kind modules for ``precis.content.kinds``;
- ``wrappers/<kind>_core.py``: their generated wrappers;
- ``seeds/test_content_<kind>.py``: what the kind's own test module would
  hold, loaded as ``tests.test_content_<kind>``.

The shared files parametrize over the registry at collection, so the kinds
have to be there before any test module is imported; a fixture is too late.
Without the variable the plugin does nothing.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path


def install(root: Path) -> None:
    """Add the directory's kinds, wrappers and seed modules to this process."""
    import precis.content.kinds as kinds
    import precis.mcpd.kinds as wrappers
    from precis.content import registry

    kinds.__path__.append(str(root / "kinds"))
    wrappers.__path__.append(str(root / "wrappers"))
    for path in sorted((root / "seeds").glob("test_content_*.py")):
        name = f"tests.{path.stem}"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    importlib.invalidate_caches()
    registry.clear()


_ROOT = os.environ.get("PRECIS_TEST_EXTRA_KINDS")
if _ROOT:
    install(Path(_ROOT))
