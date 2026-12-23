"""The active host serves registered Content kinds and a small operator surface."""

from .handle import Handle
from .job import Job
from .profile import Profile
from .schema import Schema
from .skill import Skill

KINDS = {
    "handle": Handle,
    "job": Job,
    "profile": Profile,
    "schema": Schema,
    "skill": Skill,
}


#: Kinds the host serves from a native plugin; they have no Content wrapper.
NATIVE_KINDS = frozenset({"load"})

#: The entry-point group of plugin wrapper classes.
MCPD_KINDS_GROUP = "precis.mcpd_kinds"


def reserved_names() -> frozenset[str]:
    """The host owns these names even when a built-in kind is disabled."""
    from precis.content.registry import BUILTINS

    return BUILTINS.union(KINDS, NATIVE_KINDS)


def plugin_kinds() -> dict[str, type]:
    """Load unambiguous optional wrappers independently of the core switches."""
    import logging
    from collections import Counter
    from importlib.metadata import entry_points

    from mcp_dispatch import Plugin

    log = logging.getLogger(__name__)
    out: dict[str, type] = {}
    try:
        eps = sorted(entry_points(group=MCPD_KINDS_GROUP), key=lambda e: e.name)
    except Exception as exc:  # metadata comes from installed distributions
        log.warning("%s discovery failed: %s", MCPD_KINDS_GROUP, exc)
        return out
    counts = Counter(ep.name for ep in eps)
    reserved = reserved_names()
    for ep in eps:
        if ep.name in reserved or counts[ep.name] != 1:
            log.warning(
                "%s plugin %r skipped: reserved or duplicate kind",
                MCPD_KINDS_GROUP,
                ep.name,
            )
            continue
        try:
            cls = ep.load()
        except Exception as exc:  # isolate each optional package import
            log.warning(
                "%s plugin %r failed to load (%s): %s",
                MCPD_KINDS_GROUP,
                ep.name,
                type(exc).__name__,
                exc,
            )
            continue
        if isinstance(cls, type) and issubclass(cls, Plugin):
            out[ep.name] = cls
        else:
            log.warning(
                "%s plugin %r is not a Plugin class, skipped", MCPD_KINDS_GROUP, ep.name
            )
    return out


def all_kinds() -> dict[str, type]:
    """Publish a Content wrapper only if the corresponding kind is enabled."""
    from importlib import import_module

    from precis.config import load_config
    from precis.content import core_kinds, registry
    from precis.kind_gate import parse_disabled

    selected: dict[str, type] = dict(KINDS)
    if "load" not in parse_disabled(load_config().kinds_disabled):
        from precis.load.plugin import Load

        selected["load"] = Load
    for kind in sorted(core_kinds() & (registry.BUILTINS | KINDS.keys())):
        module = import_module(f"precis.mcpd.kinds.{kind.replace('-', '_')}_core")
        selected[kind] = module.WRAPPER
    selected.update(plugin_kinds())
    return selected
