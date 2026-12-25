"""Kind enablement gate: prohibition + resource present.

The boot composition root (:func:`precis.dispatch.boot`) consults
:func:`gate` before each ``_try(cls, ...)`` call to decide whether a
handler should be constructed at all. Outcomes feed
:attr:`precis.dispatch.Hub.loadabilities` so
:func:`precis.server._build_instructions` can render an honest
``Kinds unavailable:`` summary with short reasons.

Predicate:

    loaded(kind) = layout_available(kind) AND NOT prohibited(kind) AND resources_present(kind)

- ``layout_available(kind)`` — after a completed copy, a handler using old
  content tables must have a selected core implementation. The hub caches
  copy completion at boot and supplies it to every gate call.

- ``prohibited(kind)`` — ``kind`` appears in ``PRECIS_KINDS_DISABLED``
  (parsed via :func:`parse_disabled`).
- ``resources_present(kind)`` — every env var in
  :attr:`precis.protocol.KindSpec.requires_env` is set non-empty.
  Store / embedder / file root checks happen inside the handler's
  ``__init__`` and surface as :class:`precis.dispatch.InitError`; we
  translate the caught exception into a :class:`Loadability` via
  :func:`loadability_from_exception`.

The gate runs **before** construction, so a prohibited or
resource-missing kind never imports its handler module, never opens
sockets, and never raises a confusing late-binding error. The
``Kinds unavailable:`` banner line tells the operator (and the
connected agent) precisely why each absent kind is absent.

See ``docs/conventions/kind-enablement.md`` for the handler-author
contract and ``docs/backlog/mcp-cold-start-token-budget.md`` Phase 4
for the design context.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from precis.protocol import KindSpec


@dataclass(frozen=True, slots=True)
class Loadability:
    """Verdict for a kind at boot time.

    ``loaded=True`` means the handler was constructed and registered;
    ``loaded=False`` means it was skipped, and :attr:`reason` carries
    a short tag suitable for the cold-start banner
    (``prohibited``, ``missing <ENV>``, ``store required``,
    ``optional dep not installed``, ...).
    """

    kind: str
    loaded: bool
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.loaded and self.reason is not None:
            raise ValueError(
                f"loaded=True must not carry a reason; got reason={self.reason!r}"
            )
        if not self.loaded and not self.reason:
            raise ValueError("loaded=False must carry a non-empty reason")


def parse_disabled(value: str | None) -> frozenset[str]:
    """Parse ``PRECIS_KINDS_DISABLED`` into a deduped frozen set of kinds.

    Whitespace around commas is tolerated. Empty entries (``a,,b``)
    are dropped. Unknown kind names are accepted — they're a no-op
    against the live registry; treating typos as a hard error would
    create a deployment-time footgun every time a kind is renamed
    or removed.

    An entry may carry an inline *reason* after a colon
    (``tex:write into the bound draft instead``) — the reason is
    **stripped here** (this returns only the kind names) and read
    separately by :func:`parse_disabled_reasons`. A kind name never
    contains a colon, so the split is unambiguous; the reason may
    (it splits on the first colon only). Reasons must not contain a
    comma (the entry delimiter).
    """
    if not value:
        return frozenset()
    kinds: set[str] = set()
    for raw in value.split(","):
        kind = raw.split(":", 1)[0].strip()
        if kind:
            kinds.add(kind)
    return frozenset(kinds)


def parse_disabled_reasons(value: str | None) -> dict[str, str]:
    """Extract the inline ``kind:reason`` hints from ``PRECIS_KINDS_DISABLED``.

    Returns ``{kind: reason}`` for every entry that carries a non-empty
    reason after its first colon; entries with no colon are omitted.
    The companion to :func:`parse_disabled` (which returns the kind
    names). A producer that disables a kind *conditionally* — e.g.
    ``plan_tick`` turning off the prose-file kind when a draft is bound
    — uses the reason to tell the agent what to do instead; it surfaces
    verbatim in the ``Unsupported`` error the kind's verbs then raise.
    """
    if not value:
        return {}
    reasons: dict[str, str] = {}
    for raw in value.split(","):
        if ":" not in raw:
            continue
        kind, reason = raw.split(":", 1)
        kind = kind.strip()
        reason = reason.strip()
        if kind and reason:
            reasons[kind] = reason
    return reasons


def gate(
    spec: KindSpec,
    *,
    disabled: frozenset[str],
    reasons: dict[str, str] | None = None,
    copied_database: bool = False,
) -> Loadability:
    """Compute the pre-construction loadability verdict.

    Checks, in order:

    A copied database first refuses ``uses_legacy_content`` handlers without
    a selected core implementation: ``not on the new layout yet``.

    1. ``spec.kind`` in ``disabled`` → ``Loadability(loaded=False,
       reason=…)``. Honours operator intent over resource
       availability — a prohibited kind that *could* load is still
       skipped. The reason is ``reasons[spec.kind]`` when a caller
       supplied an inline hint (see :func:`parse_disabled_reasons`),
       else the bare tag ``'prohibited'``.
    2. Every env var in ``spec.requires_env`` is set non-empty →
       proceed. Missing envs → ``Loadability(loaded=False,
       reason='missing <ENV1>, <ENV2>')``.
    3. Every name in ``spec.requires_secret`` resolves via
       :func:`precis.secrets.is_available` → proceed. Missing →
       ``reason='missing secret <NAME1>, <NAME2>'``.
    4. Every key in ``spec.requires_setting`` resolves via
       :func:`precis.settings.is_available` (DB row → registry env
       var → compiled default) → proceed. Missing/false → ``reason=
       'missing setting: <key1>, <key2>'``.

    Between 1 and 2, a plugin's ``spec.plugin_api`` is checked against
    :data:`precis.protocol.PLUGIN_API_MIN` ..
    :data:`precis.protocol.PLUGIN_API`; outside it →
    ``reason='built for plugin API N; ...'`` naming which side to upgrade.
    See :func:`plugin_api_mismatch`.

    Returns ``Loadability(loaded=True)`` when the handler should be
    constructed. Further checks (store presence, file-root validity,
    optional-dep imports) happen inside the handler's ``__init__``
    and surface as :class:`precis.dispatch.InitError` /
    :class:`ImportError` / :class:`ValueError`; the caller
    translates those via :func:`loadability_from_exception`.
    """
    from precis.content import core_kind_for

    if copied_database and spec.uses_legacy_content and not core_kind_for(spec.kind):
        return Loadability(spec.kind, False, "not on the new layout yet")
    if spec.kind in disabled:
        reason = (reasons or {}).get(spec.kind) or "prohibited"
        return Loadability(kind=spec.kind, loaded=False, reason=reason)
    mismatch = plugin_api_mismatch(spec)
    if mismatch:
        return Loadability(kind=spec.kind, loaded=False, reason=mismatch)
    missing = [env for env in spec.requires_env if not os.environ.get(env)]
    if missing:
        return Loadability(
            kind=spec.kind,
            loaded=False,
            reason="missing " + ", ".join(missing),
        )
    # requires_secret resolves through the secrets vault (env → vault.reveal →
    # file), so a kind gated on a secret stays available once the env
    # var is pulled and the value lives only in the DB vault. Checked lazily so
    # kind_gate keeps no hard dependency on the resolver / store.
    if spec.requires_secret:
        from precis import secrets as _secrets

        missing_secrets = [
            name for name in spec.requires_secret if not _secrets.is_available(name)
        ]
        if missing_secrets:
            return Loadability(
                kind=spec.kind,
                loaded=False,
                reason="missing secret " + ", ".join(missing_secrets),
            )
    # requires_setting resolves through precis.settings (DB row → registry
    # env var → compiled default), so a kind gated on a setting stays
    # available fleet-wide once the DB row lands, regardless of which
    # launcher spawned this process. Checked lazily, mirroring
    # requires_secret above.
    if spec.requires_setting:
        from precis import settings as _settings

        missing_settings = [
            key for key in spec.requires_setting if not _settings.is_available(key)
        ]
        if missing_settings:
            return Loadability(
                kind=spec.kind,
                loaded=False,
                reason="missing setting: " + ", ".join(missing_settings),
            )
    return Loadability(kind=spec.kind, loaded=True)


def plugin_api_mismatch(spec: KindSpec) -> str | None:
    """The banner reason when ``spec`` was built for a plugin contract this
    core does not provide, else ``None``.

    The reason names the side to upgrade, because that is the only action
    the reader — an agent reading the banner, or the operator — can take.
    A built-in (``plugin_api is None``) always matches.
    """
    from precis.protocol import PLUGIN_API, PLUGIN_API_MIN

    wanted = spec.plugin_api
    if wanted is None or PLUGIN_API_MIN <= wanted <= PLUGIN_API:
        return None
    if wanted > PLUGIN_API:
        return (
            f"built for plugin API {wanted}; this precis provides "
            f"{PLUGIN_API} - upgrade precis-mcp"
        )
    return (
        f"built for plugin API {wanted}; this precis needs >= "
        f"{PLUGIN_API_MIN} - upgrade the {spec.kind} plugin"
    )


def loadability_from_exception(spec: KindSpec, exc: BaseException) -> Loadability:
    """Translate a caught construction-time exception into a verdict.

    Strips the leading ``"<kind>: "`` prefix the existing
    :class:`InitError` convention uses (``"paper: store required"``
    → ``"store required"``) so the banner line reads as
    ``Kinds unavailable: paper (store required)`` rather than
    ``paper (paper: store required)``.

    Long reasons are truncated to keep the banner line readable; the
    full exception is already logged by :func:`precis.dispatch._try`
    via ``log.warning``, so the operator can grep stderr for the
    untruncated stack trace.
    """
    msg = str(exc).strip()
    prefix = f"{spec.kind}:"
    if msg.startswith(prefix):
        msg = msg[len(prefix) :].strip()
    if not msg:
        msg = type(exc).__name__
    if len(msg) > 60:
        msg = msg[:57] + "..."
    return Loadability(kind=spec.kind, loaded=False, reason=msg)


def format_unavailable(verdicts: dict[str, Loadability]) -> str:
    """Render the ``Kinds unavailable:`` banner line.

    Returns the empty string when every recorded verdict is
    ``loaded=True`` (i.e. nothing went wrong). Kinds skipped for the
    same reason are named together and the reason is written once:
    every connecting agent reads this line, and after a copy one reason
    darks most kinds (55 kinds: 2,026 characters as ``kind (reason)``
    pairs, 514 grouped). Kinds are sorted inside a group, groups by
    their first kind, and ``;`` separates the groups:

    ::

        Kinds unavailable: math (missing WOLFRAM_APP_ID); paper, patent (prohibited).
    """
    by_reason: dict[str | None, list[str]] = {}
    for verdict in verdicts.values():
        if not verdict.loaded:
            by_reason.setdefault(verdict.reason, []).append(verdict.kind)
    if not by_reason:
        return ""
    groups = sorted(by_reason.items(), key=lambda group: min(group[1]))
    entries = [f"{', '.join(sorted(kinds))} ({reason})" for reason, kinds in groups]
    return "Kinds unavailable: " + "; ".join(entries) + "."
