"""Data a kind package contributes to the core: directories and plan templates.

A kind that ships as its own package (``precis-pcb``, ``precis-se``) carries
more than a handler. Three more things the core reads by directory or table
are given the same entry-point treatment as handlers and job types, so an
installed package supplies them and an absent one costs nothing:

``precis.checklists``
    A directory of checklist definitions (``*.yaml``, the format of
    :mod:`precis.jobs.checklist_sync`). The boot sync reconciles them after
    the core's own.

``precis.skill_evals``
    A directory of skill-eval case files (``<skill>.yaml``, the format of
    :mod:`precis.skill_eval.cases`). ``load_cases()`` with no directory reads
    them after the shipped corpus.

``precis.plan_templates``
    Plan templates and loop bodies, see :class:`PlanPlugin`.

A directory entry point's value may be a ``pathlib.Path``/``str``, a package
or module (its directory), a ``importlib.resources`` ``Traversable``, or a
zero-argument callable returning one of those. A plugin that fails to load
is logged and skipped, never fatal; entries are read in name order so the
result is stable.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

CHECKLISTS_GROUP = "precis.checklists"
SKILL_EVALS_GROUP = "precis.skill_evals"
PLAN_TEMPLATES_GROUP = "precis.plan_templates"

#: What listing or loading an entry point can raise; the plugin is skipped.
_EP_ERRORS = (OSError, ValueError, TypeError)
_LOAD_ERRORS = (
    ImportError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
)


def _entry_points(group: str) -> list[Any]:
    from importlib.metadata import entry_points

    try:
        return sorted(entry_points(group=group), key=lambda e: e.name)
    except _EP_ERRORS as exc:
        log.warning("%s discovery failed: %s", group, exc)
        return []


def _as_dir(value: Any) -> Path | None:
    if (
        callable(value)
        and not isinstance(value, type)
        and not hasattr(value, "__path__")
    ):
        value = value()
    if isinstance(value, (str, Path)):
        return Path(value)
    if hasattr(value, "__path__") or hasattr(value, "__file__"):
        name = getattr(value, "__name__", None)
        return Path(str(resources.files(name))) if name else None
    try:
        return Path(str(value))
    except (TypeError, ValueError):
        return None


def plugin_data_dirs(group: str) -> list[Path]:
    """The existing directories the installed plugins of ``group`` provide."""
    out: list[Path] = []
    for ep in _entry_points(group):
        try:
            path = _as_dir(ep.load())
        except _LOAD_ERRORS as exc:
            log.warning(
                "%s plugin %r failed to load (%s): %s",
                group,
                ep.name,
                type(exc).__name__,
                exc,
            )
            continue
        if path is None or not path.is_dir():
            log.warning("%s plugin %r names no directory (%r)", group, ep.name, path)
            continue
        out.append(path)
    return out


@dataclass(frozen=True)
class PlanPlugin:
    """What a ``precis.plan_templates`` entry point provides.

    ``templates`` are :class:`precis.plans.templates.Template` objects (the
    ``template=`` names ``put(kind='todo', mode='plan')`` accepts); ``bodies``
    maps a loop body name to its ``mint(store, loop_todo_id, ...)`` callable
    (what ``{"loop": {"body": <name>}}`` re-mints each iteration). The entry
    point's value is a ``PlanPlugin`` or a zero-argument callable returning
    one.
    """

    templates: Iterable[Any] = field(default_factory=tuple)
    bodies: Mapping[str, Callable[..., Any]] = field(default_factory=dict)


def plugin_plans() -> list[PlanPlugin]:
    """The ``PlanPlugin`` of every installed ``precis.plan_templates`` entry."""
    out: list[PlanPlugin] = []
    for ep in _entry_points(PLAN_TEMPLATES_GROUP):
        try:
            obj = ep.load()
            if not isinstance(obj, PlanPlugin) and callable(obj):
                obj = obj()
        except _LOAD_ERRORS as exc:
            log.warning(
                "%s plugin %r failed to load (%s): %s",
                PLAN_TEMPLATES_GROUP,
                ep.name,
                type(exc).__name__,
                exc,
            )
            continue
        if not isinstance(obj, PlanPlugin):
            log.warning(
                "%s plugin %r did not produce a PlanPlugin; skipping",
                PLAN_TEMPLATES_GROUP,
                ep.name,
            )
            continue
        out.append(obj)
    return out
