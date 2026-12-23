"""Query aliases and the common interface used by runtime mixins."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from precis.dispatch import Hub
    from precis.errors import PrecisError
    from precis.hints import HintBus
    from precis.store import Store

CROSS_KIND_WILDCARD = "*"

# English aliases for the wildcard, accepted from agent callers who
# write the most natural shorthand they know. Every entry behaves
# identically to ``CROSS_KIND_WILDCARD``: it expands to every
# search-hits-capable kind.
CROSS_KIND_ALIASES: frozenset[str] = frozenset({"*", "", "all", "any", "*all*"})

# ``kind='source'`` (the read-for-question loop slice 5, the ``kind='source'``
# fan-out): papers + live claim hubs in one RRF-fused table — the "settled
# claim or raw passage" question a drafting agent asks first. Unlike
# :data:`CROSS_KIND_ALIASES` (which all expand to *every* search-hits kind),
# this expands to exactly the two kinds below, never more, never fewer.
CROSS_KIND_SOURCE_ALIAS = "source"
CROSS_KIND_SOURCE_KINDS: tuple[str, ...] = ("paper", "finding")


class RuntimeShape:
    """The runtime supplies these properties and methods to each mixin."""

    hub: Hub
    default_tags_resolved: tuple[str, ...]
    boot_migration_head: str | None

    # ``store`` / ``hints`` are read-only properties on ``PrecisRuntime``
    # (delegating to ``self.hub``), not plain settable fields — declared
    # the same way here so the override is property-over-property, not
    # property-over-writable-attribute (mypy's ``override`` check).
    @property
    def store(self) -> Store | None:
        raise NotImplementedError

    @property
    def hints(self) -> HintBus:
        raise NotImplementedError

    # ── error.py (ErrorMixin) ────────────────────────────────────────────
    def render_error(self, err: PrecisError) -> str:
        raise NotImplementedError

    # ── hints.py (HintsMixin) ────────────────────────────────────────────
    def _maybe_add_skill_hint(
        self, err: PrecisError, verb: str, args: dict[str, Any]
    ) -> None:
        raise NotImplementedError

    def _maybe_add_kind_skills_hint(
        self, err: PrecisError, verb: str, args: dict[str, Any]
    ) -> None:
        raise NotImplementedError
