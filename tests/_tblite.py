"""tblite availability checks that never dlopen the wheel (gr829790).

``pytest.importorskip("tblite")`` loads tblite's bundled OpenMP runtimes
into the calling xdist worker; a process that already carries another
OMP carrier — or that later loads one (torch, sklearn's vendored
libomp) — aborts on the second dlopen, and xdist reports the recurring
``worker 'gwN' crashed while running`` signature on the hosted macOS
legs against whatever innocent test was scheduled (gr495146, gr778235,
td778401). On those CI runners torch is installed, so
``_xtb_needs_isolation`` routes the real backend into
``IsolatedTBLite``'s spawned child and the worker never needs the
import at all — a test only needs to know the package is resolvable,
which ``find_spec`` answers without loading it. On Darwin without torch,
``_xtb_needs_isolation`` selects the native in-process path. Loading the
wheel in a worker still requires that no conflicting OpenMP runtime
be loaded there, including from scikit-learn.
"""

from __future__ import annotations

import importlib.util

import pytest


def skip_unless_tblite() -> None:
    """Skip when tblite is not installed — without importing it."""
    if importlib.util.find_spec("tblite") is None:
        pytest.skip("tblite is not installed")
