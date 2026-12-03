"""Generic guard: every ``put``/``edit`` handler kwarg must be reachable over MCP.

**Schema diet (docs/backlog/mcp-verb-schema-diet.md).** The advertised MCP
tool is now a slim twin (``precis.tools.mcp_slim``) of ``tools/core.py``'s
verb: only a core set is top-level, everything else rides ``args={...}``,
which the slim wrapper promotes to the full verb's parameter when it has one
and otherwise forwards on the ``__extras__`` channel through the dispatcher's
accepted-kwargs gate. So a handler kwarg missing from the full verb
signature is no longer silently dropped -- it is reachable through ``args``.
``test_args_only_kwargs_are_reachable_through_args`` proves that over the slim
path for every ledger entry. The ledger (now ``_ARGS_ONLY``, formerly
``_KNOWN_GAPS``) keeps its ratchet semantics unchanged: it lists the handler
kwargs that are reachable *only* through ``args`` (no explicit full-verb
parameter), and still fails in both directions.

Original rationale: ``tools/core.py::put`` and ``::edit`` each double as the
FastMCP schema and a hand-maintained dispatch payload.

``tools/core.py::put`` and ``::edit`` each double as (a) the FastMCP-derived
JSON Schema advertised over MCP and (b) a hand-maintained dispatch payload
dict. A handler kwarg declared on ``FooHandler.put``/``.edit`` but missing
from either side of that verb function is unreachable over MCP with no
error at all — every handler carries a ``**_kw: Any`` catch-all, so the
dropped kwarg just vanishes. That is not hypothetical: it happened at
least three times before this guard existed (``put(kind='job',
parent_id=…)`` — ``test_mcp_put_parent_id.py``; the hypothesis-proposal
kwargs — ``test_mcp_put_hypothesis_kwargs.py``; ``put``'s missing
``wants``/``provenance`` + ``edit``'s missing ``doi``/``arxiv`` — gripe
262482 / gripe 250273, fixed alongside this test).

Those three tests each pin one already-discovered instance. This one is
the class-level guard the diagnoses on gr262482/gr250273 asked for: it
walks every registered handler's ``put``/``edit`` method via
``inspect.signature`` (the real handler registry, not a hardcoded kind
list — a hardcoded list would rot exactly like the hand-maintained schema
did) and fails loudly if any named parameter isn't in the matching
``tools/core.py`` verb's signature, instead of the silent ``**_kw`` drop.

It does not (and cannot, generically) verify the payload dict *forwards*
every declared parameter to ``_dispatch`` — that half of the bug needs a
value round-tripped through a live call. ``test_mcp_put_edit_kwarg_doors.py``
does that for the two doors this fix opens; the class guard here only
covers the schema half, which is where every recorded instance actually
broke.

**The ratchet.** Turning this guard on the first time found 71 pre-existing
instances across 25 kinds — real product debt the diagnoses didn't scope
this fix to fix. Rather than block on all 71 (a separate, judgment-heavy
job — see docs/backlog/mcp-verb-schema-diet.md for the triage) or silently
allowlist them into meaninglessness, ``_ARGS_ONLY`` freezes exactly that
set. The test fails if the live gap set drifts either direction: grows (a
NEW gap — someone must fix it or make a deliberate ``_EXEMPT`` call) or
shrinks without the ledger being updated (a gap got fixed but the entry
was left behind, which would otherwise let the *next* regression on that
same kwarg sneak back in unnoticed). Entries leave ``_ARGS_ONLY`` only by
being wired through (fixed) — never just deleted to silence a failure.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from typing import Any

import pytest

from precis.dispatch import Hub, boot
from precis.store import Store
from precis.tools import core as tools_core

# The two verbs whose tools/core.py function is a hand-maintained
# (signature, dispatch-payload) pair per kind — the recurring bug class.
# get/search/delete/tag/link don't carry this per-kind kwarg block.
_GUARDED_VERBS = ("put", "edit")

#: Deliberate, reviewed exemptions: handler kwargs that are legitimately
#: NOT reachable through the MCP put/edit surface. Keyed by
#: ``(kind, verb, param)``. Every entry here is a decision, not an
#: accident — adding to this set silences the guard, so do it with a
#: one-line reason in the comment, same discipline as an inline `noqa`.
#:
#: The rule (gr515828): a kwarg that IS reachable through ``args=`` —
#: the dispatcher flattens args= keys into handler kwargs, so any
#: declared handler kwarg without a verb-level parameter qualifies —
#: belongs in ``_ARGS_ONLY`` (where the reachability test proves it
#: works), never here. ``_EXEMPT`` is only for a kwarg deliberately
#: unreachable over MCP at all.
_EXEMPT: frozenset[tuple[str, str, str]] = frozenset(
    {
        # turn= is the design-chat transcript handle stamped on a revision
        # (precis_web.design_turn mints it: ``design-chat-<slug>~<ordinal>``).
        # Only the web workbench can hold a valid handle; an agent passing
        # one through MCP edit would forge provenance, so the kwarg is
        # deliberately web-only (2026-09-18, design-workbench build).
        ("se", "edit", "turn"),
        ("structure", "edit", "turn"),
    }
)

#: Ratchet ledger: the 71 pre-existing (kind, verb, param) gaps this guard's
#: introduction (gr262482/gr250273) surfaced, beyond the four kwargs that
#: gripe pair asked to be fixed (``finding.put``'s ``wants``/``provenance``,
#: ``paper.edit``'s ``doi``/``arxiv`` — already wired and NOT in this set).
#: Triage (real gap / high-impact / unclear) lives in
#: docs/backlog/mcp-verb-schema-diet.md — this set is just the ledger.
#:
#: Entries may only be REMOVED, by wiring the kwarg through tools/core.py's
#: signature + dispatch payload dict (mirroring the surrounding kwarg
#: blocks) and deleting its line here. Never add an entry to silence a
#: NEW failure — that's what _EXEMPT is for, and only after a deliberate
#: look. The test below fails in both directions: a gap not listed here
#: (new regression) OR a listed gap that's no longer reproducible (fixed
#: but the ledger wasn't updated, which would let a *future* regression on
#: that exact kwarg slip back in unnoticed).
_ARGS_ONLY: frozenset[tuple[str, str, str]] = frozenset(
    {
        # -- put: cache-decay refresh knob, six numeric-ref-ish kinds ----
        ("anki", "put", "auto_refresh_days"),
        ("concept", "put", "auto_refresh_days"),
        ("folder", "put", "auto_refresh_days"),
        ("memory", "put", "auto_refresh_days"),
        ("taxon", "put", "auto_refresh_days"),
        ("todo", "put", "auto_refresh_days"),
        # Anki portraits use args.image as documented in precis-anki-help.
        ("anki", "put", "image"),
        # -- put: draft chunk creation (figure/table/narration fields) ---
        ("draft", "put", "copy_of"),
        ("draft", "put", "image"),
        ("draft", "put", "lang"),
        ("draft", "put", "mime"),
        ("draft", "put", "permission"),
        ("draft", "put", "voice"),
        # -- checklist: kind-scoping and pcb anchors, args= like fleet
        # (97b07bd96 landed them undeclared; anchors is documented in
        # precis-checklist-help).
        ("checklist", "put", "default_for"),
        ("checklist", "edit", "anchors"),
        # -- alias: pair fields ride args= by design (precis-alias-help
        # documents args={'a':…, 'b':…}); rel/scope already have
        # verb-level doors, the rest stay off the shared put/edit schema.
        ("alias", "put", "a"),
        ("alias", "put", "b"),
        ("alias", "put", "expires"),
        ("alias", "put", "gripe"),
        ("alias", "put", "note"),
        ("alias", "edit", "expires"),
        ("alias", "edit", "gripe"),
        ("alias", "edit", "note"),
        ("alias", "edit", "rel"),
        ("alias", "edit", "scope"),
        # -- fleet: collector report + coordinator fields, args= by design
        # (2026-10-09, fleet step 2): a script and the coordinator are the
        # only callers, both reading precis-fleet-help; declaring them would
        # put five fleet-only params in every agent's tools/list.
        ("fleet", "put", "host"),
        ("fleet", "put", "report"),
        ("fleet", "edit", "assigned"),
        ("fleet", "edit", "note"),
        ("fleet", "edit", "slice"),
        # -- put: gripe create-only flags, args= by design --------------
        # new=/observation= are served as ``args={'new': True}`` /
        # ``args={'observation': True}`` (precis-gripe-help); declared
        # handler kwargs, so the dispatcher flattens args= into kwargs
        # and the reachability test below proves it. Kept off the
        # top-level verb schema on purpose: two rarely-used booleans
        # are not worth advertised schema weight (gr515828 — they sat
        # in _EXEMPT, the deliberately-unreachable ledger, which was
        # the wrong rule and verified nothing).
        ("gripe", "put", "new"),
        ("gripe", "put", "observation"),
        # -- gripe: edit(mode='fix') loop-state keys (gr519361), args= by
        # design — the coordinator is the only caller (precis-gripe-loop-help)
        # and eight fix-loop params would sit in every agent's tools/list.
        # (``review`` is already a full-verb param — draft's sign-off.)
        ("gripe", "edit", "batch"),
        ("gripe", "edit", "brief"),
        ("gripe", "edit", "findings"),
        ("gripe", "edit", "handoff"),
        ("gripe", "edit", "host"),
        ("gripe", "edit", "landed"),
        ("gripe", "edit", "session"),
        ("gripe", "edit", "tree"),
        # -- gripe: summary/stage ledger keys (gr595551, da3cb4580), args=
        # by design — ``put(id=N, text=…, args={'stage': '<slug>'})``
        # appends a pipeline-stage entry and ``edit(id=N, mode='summary',
        # args={'summary': …, 'through': N})`` drives the small-model fold
        # (precis-gripe-help); the pipeline is the only writer and three
        # params are not worth top-level schema weight.
        ("gripe", "put", "stage"),
        ("gripe", "edit", "summary"),
        ("gripe", "edit", "through"),
        # -- todo: edit(mode='gate') sha-in-prod fill (gr597921), args= by
        # design — a rare ops door, not worth advertised schema weight.
        ("todo", "edit", "sha"),
        ("todo", "edit", "landed_by"),
        # -- put: diagram kinds ------------------------------------------
        ("figure", "put", "viewbox"),
        ("figure", "put", "vocab"),
        ("mermaid", "put", "viewbox"),
        ("mermaid", "put", "vocab"),
        # -- put: job submission gating -----------------------------------
        # requires= WIRED THROUGH (docs/backlog/job-put-requires-passthrough.md):
        # tools/core.py::put now declares + forwards it (the handler has
        # accepted it since 47671907).
        ("job", "put", "select"),
        # mode='extend' (td626662): seconds=/under= ride args= by design —
        # ``args={'seconds': …, 'reason': …}`` / ``args={'under': …}``
        # (precis-job-help); operator-only audited door, two rarely-used
        # params not worth schema weight in every agent's tools/list.
        ("job", "put", "seconds"),
        ("job", "put", "under"),
        # mode='garden-reject' (td697991): review_id= rides args= by design,
        # ``args={'review_id': N, 'reason': …}`` (precis-gardener-help); one
        # operator door, not worth schema weight in every tools/list.
        ("job", "put", "review_id"),
        # id='/settings' (gr635487): confirmation and revert fields ride
        # args= by design, as documented in precis-job-observe-help.
        ("job", "put", "motivating_ref"),
        ("job", "put", "confirmed_by_user"),
        ("job", "put", "user_said"),
        ("job", "put", "revert"),
        # -- put: llm catalog mint (the whole variant-precise surface) ---
        ("llm", "put", "capability"),
        ("llm", "put", "model_id"),
        ("llm", "put", "offerings"),
        ("llm", "put", "served_by"),
        ("llm", "put", "tier_floor"),
        # -- put: memory D3-shortcut argument-graph kwargs ----------------
        ("memory", "put", "rule"),
        ("memory", "put", "warrant"),
        # -- put: message thread attachments -------------------------------
        ("message", "put", "attachments"),
        # -- put: paper acquire() conveniences -----------------------------
        # WIRED THROUGH 2026-10-24 (gr484234): verify=, citation= and
        # context_ref_id= are declared on tools/core.py::put and forwarded
        # in its payload — args=-only reachability (cc1b88ffc's widened
        # ARGS_KEYS) left them off the verb while acquire's own BadInput
        # hint spells "pass verify=False".
        # -- edit: the args= extras tunnel, still unwired on edit ---------
        # `put(args=)` was closed 2026-08-28 (gr267461): every pcb write
        # op — place, route, plane_net, pin_side — travels through `args`,
        # so the whole pcb write surface was unreachable from the MCP
        # tool. edit's args/ops tunnel was wired through 2026-08-31 when
        # the nm kind's edit surface would otherwise have grown two NEW
        # copies of the same gap — ("structure","edit","args") and
        # ("structure","edit","ops") left this ledger by being fixed
        # (tools/core.py::edit now declares + forwards both).
        # -- put: in-process planner state ---------------------------------
        ("plan", "put", "belief"),
        # -- put: protein (AlphaFold) + reaction-route mint -----------------
        # WIRED THROUGH 2026-09-13: engine/max_steps/requested_by/sequence/
        # seeds (and the new route constraints=) are now declared on
        # tools/core.py::put and forwarded in its payload, so the whole
        # precis-chem / precis-bio mint surface is reachable over MCP. The
        # eight entries that used to sit here left the ledger by being
        # fixed, not deleted — which is the only way out per this module's
        # docstring.
        # -- put: structure (crystal/molecule) edit ops ---------------------
        ("structure", "put", "normalize"),
        # -- edit: bibliographic-metadata repair, paper-like kinds --------
        ("datasheet", "edit", "part_lcsc"),
        ("datasheet", "edit", "subtype"),
        ("datasheet", "edit", "vendor"),
        ("pres", "edit", "bibtex_type"),
        ("pres", "edit", "date"),
        ("pres", "edit", "note"),
        # ("pres","edit","url") left the ledger 2026-10-25 (gr515469):
        # tools/core.py::edit now declares + forwards url= for the
        # paper locator fields, so pres's url= is top-level-reachable.
        ("pres", "edit", "venue"),
        # -- edit: draft metadata repair -----------------------------------
        # ("draft","edit","meta") / ("pres","edit","meta") fixed gr301897:
        # tools/core.py::edit now declares meta= and routes it through the
        # __extras__ accepted-kwargs gate.
        ("draft", "edit", "list_kind"),
        ("draft", "edit", "source"),
        ("draft", "edit", "style"),
        # char_target= (33b29a545): args= by design, declared in
        # DraftHandler.ARGS_KEYS; word_target= is the verb-level sibling.
        ("draft", "edit", "char_target"),
        # -- edit: draft table TOON patch/replace + structure ops
        # (spreadsheet-tables 1b), args= by design — a dozen
        # chunk_kind='table'-only params are not worth advertised schema
        # weight on every agent's tools/list; skills document the door.
        ("draft", "edit", "patch"),
        ("draft", "edit", "toon"),
        ("draft", "edit", "base"),
        ("draft", "edit", "add_column"),
        ("draft", "edit", "drop_column"),
        ("draft", "edit", "rename_column"),
        ("draft", "edit", "move_column"),
        ("draft", "edit", "move_row"),
        ("draft", "edit", "rows"),
        ("draft", "edit", "at"),
        ("draft", "edit", "drop_rows"),
        ("draft", "edit", "sort"),
        # -- edit: draft figure recipe rewrite (gr592839), args= by
        # design — chunk_kind='figure'-only params, same reasoning as
        # the table ops above.
        ("draft", "edit", "view"),
        ("draft", "edit", "render"),
        ("draft", "edit", "plots"),
        # -- edit: draft cite-gap coverage (gr690331), args= by design —
        # draft-only, the same value the ref-meta door accepts.
        ("draft", "edit", "covers"),
        # -- edit: finding acquisition-mode's dead-end flip side ----------
        ("finding", "edit", "unacquirable_mode"),
        ("finding", "edit", "unacquirable_note"),
        # -- edit: claim-hub merge door, args= by design (gr684893 ruling:
        # args={'merge_into': 'fi<winner>', 'reason': …}, the paper fold's
        # spelling). A verb-level merge_into would be promoted out of
        # args= for every kind and miss paper's args-dict door.
        ("finding", "edit", "merge_into"),
        # -- edit: published-claim reopen / successor doors, args= by
        # design (precis-nanopub-help: args={'reopen': True, 'reason': …},
        # args={'supersede': True, 'reason': …}); finding-only flags.
        ("finding", "edit", "reopen"),
        ("finding", "edit", "supersede"),
        # -- edit: memory D3-shortcut argument-graph kwargs ---------------
        ("memory", "edit", "rule"),
        ("memory", "edit", "warrant"),
        # args={'replace_all': True} by design (td831997): an alias for the
        # verb-level match='all', so it adds no verb parameter.
        ("memory", "edit", "replace_all"),
        # -- edit: in-process planner state --------------------------------
        ("plan", "edit", "belief"),
        ("plan", "edit", "cursor"),
        ("plan", "edit", "status"),
        # -- make-tree step state (mirrors plan's status decision: not in
        # the core verb schema; MCP callers set it via meta={'status': …}
        # on put, and step-status flips ride the same in-process path) ----
        ("make", "edit", "status"),
    }
)


def _accepted_handler_kwargs(method: Any) -> set[str]:
    """Named kwargs ``method`` accepts, minus ``self`` and any catch-all.

    Mirrors ``DispatchMixin._accepted_kwargs`` (the same rule the live
    dispatcher uses to validate ``args=`` extras) — ``**_kw`` doesn't
    count, only real positional-or-keyword / keyword-only parameters.
    """
    sig = inspect.signature(method)
    return {
        name
        for name, p in sig.parameters.items()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        and name != "self"
    }


@pytest.fixture
def full_hub(store: Store) -> Iterator[Hub]:
    """Every store-backed handler registered — the real dispatch registry
    (:func:`precis.dispatch.boot`), not a hand-picked subset. Kinds gated
    on an optional dependency (sympy, habanero, ...) that isn't installed
    simply don't register — same as production; the guard only ever walks
    what's actually live."""
    yield boot(store=store)


def test_args_only_kwargs_are_reachable_through_args(
    full_hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every ``_ARGS_ONLY`` kwarg, passed as ``args={param: v}`` to the slim
    (advertised) verb, reaches the dispatch payload -- top-level or in
    ``__extras__`` -- and the real handler's accepted-kwargs gate admits it.
    """
    from precis.runtime.dispatch import _handler_accepted_kwargs
    from precis.tools.mcp_slim import make_slim_verb

    sentinel = object()
    seen: dict[str, Any] = {}

    def fake_dispatch(verb: str, payload: dict[str, Any], ctx: object = None) -> str:
        seen.clear()
        seen.update(payload)
        return "ok"

    monkeypatch.setattr(tools_core, "_dispatch", fake_dispatch)
    slim = {v: make_slim_verb(v, getattr(tools_core, v)) for v in _GUARDED_VERBS}

    unreachable: list[str] = []
    for kind, verb, param in sorted(_ARGS_ONLY):
        handler = full_hub.handlers.get(kind)
        if handler is None:  # optional-dependency kind not installed here
            continue
        kwargs: dict[str, Any] = {"kind": kind, "args": {param: sentinel}}
        if verb == "edit":
            kwargs["id"] = "x"
        slim[verb](**kwargs)
        reached = seen.get(param) is sentinel or (
            (seen.get("__extras__") or {}).get(param) is sentinel
        )
        admitted = param in _handler_accepted_kwargs(handler.__class__, verb)
        if not (reached and admitted):
            unreachable.append(
                f"{kind}.{verb}({param}=) reached={reached} gate={admitted}"
            )
    assert not unreachable, unreachable


def test_put_and_edit_handler_kwarg_gap_set_matches_the_ratchet(
    full_hub: Hub,
) -> None:
    """The live (kind, verb, param) gap set must equal ``_ARGS_ONLY``
    exactly — no new silent-drop instance, and no stale ledger entry for a
    gap that's already been fixed."""
    core_params = {
        "put": set(inspect.signature(tools_core.put).parameters),
        "edit": set(inspect.signature(tools_core.edit).parameters),
    }
    live_gaps: set[tuple[str, str, str]] = set()
    for verb in _GUARDED_VERBS:
        for kind in sorted(full_hub.handlers):
            handler = full_hub.handlers[kind]
            if not handler.spec.supports(verb):
                continue
            method = getattr(handler, verb, None)
            if method is None:
                continue
            for name in _accepted_handler_kwargs(method):
                key = (kind, verb, name)
                if key in _EXEMPT:
                    continue
                if name not in core_params[verb]:
                    live_gaps.add(key)

    new_gaps = sorted(live_gaps - _ARGS_ONLY)
    stale_ledger = sorted(_ARGS_ONLY - live_gaps)

    problems: list[str] = []
    if new_gaps:
        fmt = ", ".join(f"{k}.{v}({p}=)" for k, v, p in new_gaps)
        problems.append(
            "NEW handler kwargs silently dropped by tools/core.py's verb "
            "signature (add to the signature + dispatch payload dict, or "
            "to _EXEMPT with a reason if deliberate): " + fmt
        )
    if stale_ledger:
        fmt = ", ".join(f"{k}.{v}({p}=)" for k, v, p in stale_ledger)
        problems.append(
            "STALE _ARGS_ONLY entries — already fixed but not removed "
            "from the ledger (remove the line, and update "
            "docs/backlog/mcp-verb-schema-diet.md): " + fmt
        )
    assert not problems, "\n".join(problems)
