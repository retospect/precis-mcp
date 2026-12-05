"""The ``precis.web`` plugin seam: how a plugin package adds web routes.

A plugin advertises a callable in its own ``pyproject.toml``::

    [project.entry-points."precis.web"]
    pcb = "precis_pcb.web:register"

and ``register(app)`` receives the FastAPI app once, after the core routers
are included. Through it a plugin can

- ``app.include_router(router)`` — its pages and JSON routes;
- :func:`add_template_dir` — a directory of Jinja templates, searched after
  the core's own (a core template name wins a clash);
- :func:`add_template_filter` — a Jinja filter, also carried by any fresh
  environment (:func:`precis_web.deps._make_jinja_env`);
- :func:`add_static_dir` — a directory of static files, served at
  ``/ext/<name>/...`` (the core ``/static`` mount is the core's).

The core never imports the plugin: it only loads the entry points
(:func:`load_web_plugins`). Failure semantics follow
:func:`precis.dispatch._load_plugins`: every ``Exception`` from loading or
calling a plugin is logged and skipped, so one broken plugin cannot take the
web app down. Routes a plugin adds are still behind the app's auth
middleware: it guards by path, not by who registered the route.

The kind a plugin serves may be absent from this server (not installed):
the core's own pages then simply have nothing to link to. A plugin route
for a kind whose handler did not load answers as its own code decides.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from importlib.metadata import entry_points as _entry_points
from pathlib import Path
from typing import Any

import jinja2
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

log = logging.getLogger(__name__)

#: The entry-point group.
WEB_GROUP = "precis.web"

#: Template directories plugins added, in registration order.
PLUGIN_TEMPLATE_DIRS: list[Path] = []

#: Jinja filters plugins added.
TEMPLATE_FILTERS: dict[str, Callable[..., Any]] = {}


class PluginTemplateLoader(jinja2.BaseLoader):
    """Looks a template up in :data:`PLUGIN_TEMPLATE_DIRS` at call time, so
    a directory added after an environment was built is still found."""

    def get_source(
        self, environment: jinja2.Environment, template: str
    ) -> tuple[str, str | None, Callable[[], bool] | None]:
        for directory in list(PLUGIN_TEMPLATE_DIRS):
            try:
                return jinja2.FileSystemLoader(str(directory)).get_source(
                    environment, template
                )
            except jinja2.TemplateNotFound:
                continue
        raise jinja2.TemplateNotFound(template)

    def list_templates(self) -> list[str]:
        names: set[str] = set()
        for directory in list(PLUGIN_TEMPLATE_DIRS):
            names.update(jinja2.FileSystemLoader(str(directory)).list_templates())
        return sorted(names)


def add_template_dir(path: str | Path) -> None:
    """Search ``path`` for templates, after the core's directory."""
    p = Path(path)
    if p not in PLUGIN_TEMPLATE_DIRS:
        PLUGIN_TEMPLATE_DIRS.append(p)


def add_template_filter(name: str, fn: Callable[..., Any]) -> None:
    """Register a Jinja filter on the shared environment and on every
    environment minted later."""
    from precis_web import deps

    TEMPLATE_FILTERS[name] = fn
    deps.templates.env.filters[name] = fn


def add_static_dir(app: FastAPI, name: str, path: str | Path) -> str:
    """Serve ``path`` at ``/ext/<name>``; returns that URL prefix."""
    prefix = f"/ext/{name}"
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    app.mount(prefix, StaticFiles(directory=directory), name=f"ext-{name}")
    return prefix


_EP_ERRORS = (OSError, ValueError, TypeError)
_PLUGIN_LOAD_ERRORS = (
    ImportError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
)


def load_web_plugins(app: FastAPI) -> list[str]:
    """Call every ``precis.web`` entry point's ``register(app)``. Returns
    the names that registered cleanly."""
    try:
        eps = sorted(_entry_points(group=WEB_GROUP), key=lambda e: e.name)
    except _EP_ERRORS as exc:  # defensive — importlib surface is stable
        log.warning("precis.web discovery failed: %s", exc)
        return []
    loaded: list[str] = []
    for ep in eps:
        try:
            register = ep.load()
            register(app)
        except _PLUGIN_LOAD_ERRORS as exc:
            log.warning(
                "precis.web plugin %r failed (%s): %s", ep.name, type(exc).__name__, exc
            )
            continue
        loaded.append(ep.name)
    if loaded:
        log.info("precis.web plugins registered: %s", ", ".join(loaded))
    return loaded
