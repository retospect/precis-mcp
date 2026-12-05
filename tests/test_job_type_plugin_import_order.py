"""The plugin job type's service row lands whichever module is imported first.

``precis.workers.registry`` asks for the plugin job types when it is imported,
and a plugin job-type module imports the registry. A process that asks for a
job type before it imported the registry loads the plugin first; the row of
that very job type must still be in the registry afterwards. Each order runs
in a fresh interpreter with a stand-in plugin behind a faked entry point.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_STANDIN_PLUGIN = """
from precis.workers.job_types import JobTypeSpec
from precis.workers.registry import ServiceKind, ServiceSpec


def make():
    return JobTypeSpec(
        name="standin_job",
        params_schema={"type": "object"},
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        description="stand-in",
        run=lambda *a, **k: None,
        service=ServiceSpec(
            name="standin_job",
            label="Stand-in (job)",
            category="jobs",
            kind=ServiceKind.JOB,
            uses_model=True,
            cost_sources=("standin",),
        ),
    )
"""

_DRIVER_HEAD = """
import importlib
import importlib.metadata as md

_real = md.entry_points


class _Ep:
    name = "standin_job"

    def load(self):
        return importlib.import_module("standin_plugin").make


def _fake(*args, **kwargs):
    if kwargs.get("group") == "precis.job_types":
        return [_Ep()]
    return _real(*args, **kwargs)


md.entry_points = _fake
"""

_REGISTRY = "from precis.workers.registry import SERVICES_BY_NAME\n"
_JOB_TYPES = "from precis.workers.job_types import get_job_type\n"


@pytest.mark.parametrize(
    "imports",
    [
        _REGISTRY + _JOB_TYPES,
        _JOB_TYPES + _REGISTRY,
        # the plugin's own module first: it imports the job types, which
        # import the registry, while the plugin module is half initialised
        "import standin_plugin\n" + _REGISTRY + _JOB_TYPES,
    ],
    ids=["registry-first", "job-types-first", "plugin-module-first"],
)
def test_the_plugin_row_lands_in_either_import_order(
    imports: str, tmp_path: Path
) -> None:
    (tmp_path / "standin_plugin.py").write_text(_STANDIN_PLUGIN, encoding="utf-8")
    driver = (
        _DRIVER_HEAD
        + imports
        + "assert get_job_type('standin_job') is not None\n"
        + "row = SERVICES_BY_NAME.get('standin_job')\n"
        + "assert row is not None and row.cost_sources == ('standin',), row\n"
        + "from precis.workers import registry\n"
        + "assert any(s.name == 'standin_job' for s in registry.all_services())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", driver],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "failed to load" not in done.stderr, done.stderr[-2000:]


# A job type of this tree's own plugin packages, imported before the registry:
# precis_bio.jobs (fold) and precis_chem.jobs (retrosynth) pull the executors,
# which pull the registry, while the entry points are not yet read.
_REAL_ORDER = """
import importlib.metadata as md
import logging
import sys

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
names = {ep.name for ep in md.entry_points(group="precis.job_types")}
if "%(name)s" not in names:
    sys.exit(77)  # this image's metadata predates the entry point
import %(module)s
from precis.workers.job_types import get_job_type
from precis.workers.registry import SERVICES_BY_NAME

assert get_job_type("%(name)s") is not None, "%(name)s lost"
%(row)s"""


@pytest.mark.parametrize(
    ("module", "name"),
    [("precis_bio.jobs", "fold"), ("precis_chem.jobs", "retrosynth")],
)
def test_a_plugin_job_module_imported_first_keeps_its_job_type(
    module: str, name: str
) -> None:
    # fold has a service row of its own; retrosynth is a bare job type
    row = (
        f'assert "{name}" in SERVICES_BY_NAME, "{name} has no service row"\n'
        if name == "fold"
        else ""
    )
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _REAL_ORDER % {"module": module, "name": name, "row": row},
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode == 77:
        pytest.skip(f"the installed metadata does not list {name}")
    assert done.returncode == 0, done.stderr[-2000:]
    assert "failed to load" not in done.stderr, done.stderr[-2000:]
