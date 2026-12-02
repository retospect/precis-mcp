"""ChecklistHandler — Checklist-Manifesto gates for LLM agents (``checklist``
kind).

Design-of-record: `me693927` (slice 1: "checklist
kind core"). A checklist is a named, versioned set of **items**; any ref
(pcb, cad, se, ...) can be explicitly **assigned** one or more checklists,
and per-target, per-item **verdicts** accumulate in an append-only ledger
instead of restarting on every re-check.

* ``put(id=<name>, items=[{...}])`` creates a **local** checklist (origin
  is always ``local`` from this verb — ``origin='shipped'`` checklists and
  item revs are created only by :mod:`precis.jobs.checklist_sync`, from
  files under ``src/precis/data/checklists/``).
* ``edit(id=<name>, op=..., ...)`` covers everything else:
  ``add_item`` (insert a new item, or a new rev of an existing item —
  REJECTED when the item's current rev is ``shipped``, with a hint to add
  a local item or file a gripe instead), ``retire_item`` (same rejection
  rule), ``verdict`` (append a verdict row for one target+item),
  ``add_note``/``remove_note`` (the ``se_notes`` argument-thread shape,
  lifted to :mod:`precis.utils.notes`), ``assign``/``unassign`` (the
  target/checklist binding that makes silence honest).
* ``get(id=<name>)`` renders the checklist definition; ``get(id=<name>,
  target=<kind:id>)`` renders the **per-target status view** (derivation
  in :mod:`precis.checklist`): an item with no verdict is "not checked";
  a verdict whose ``item_rev`` is behind the item's current rev is "stale
  (item revised)"; a verdict whose stored fingerprint disagrees with the
  target's current one — computed by the kind's bridge over the verdict's
  ``anchors`` (pcb: over the named sub-objects; memory: over the root's
  body plus its ``part-of`` subtree, anchors refused), or the
  caller-supplied opaque ``fingerprint=`` for
  kinds without a bridge — is "stale (target changed)"; a ``tool`` item
  with a registered checker shows the checker's LIVE result (or ``not run
  (<reason>)``); otherwise the recorded verdict. Below the table, the
  argument threads (open questions first, dangling anchors flagged). An
  unassigned target renders "no checklist assigned", never empty-clean;
  a target whose kind is in the checklist's ``default_for`` counts as
  assigned. ``get(target=<kind:id>)`` alone lists what applies to it.
  ``get(id=<name>, view='links')`` pages the definition's link graph
  (``args={'rel'|'of_kind'|'limit'|'cursor'}`` narrow it).
* ``search(q=...)`` matches checklist names.
* ``link(id=<name>, target=<handle>, rel='derived-from')`` records the
  definition's provenance. A lazily allocated graph ref (a ``ck``
  handle — registry names never consume global cite keys) carries the
  edges, so they render on the source paper/memory reads too;
  ``mode='remove'`` detaches.

Shipped checklists (``src/precis/data/checklists/*.yaml``, first instance
``pcb-tapeout``) arrive via :mod:`precis.jobs.checklist_sync`; the
``checklist_clean`` ``auto_check`` evaluator gates a todo on the same
status. Grammar and workflow: skill ``precis-checklist-help``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from precis.checklist import ItemStatus, bridge_for, compute_statuses
from precis.checklist.status import NOT_CHECKABLE, VERDICTS, default_applies
from precis.corrected_call import retry_call
from precis.dispatch import Hub, InitError
from precis.errors import (
    BadInput,
    NotFound,
    nearest_option,
)
from precis.format import render_agent_table
from precis.handlers._links_render import render_links_section, render_links_view
from precis.handlers._memory_link_receipt import MentionSync, unresolved_notices
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.store import Ref
from precis.store.types import EdgeProposal
from precis.utils.link_tag_ops import (
    apply_link_ops,
    format_link_tag_ack,
    merge_link_reason,
    require_link_target,
    validate_link_mode,
)
from precis.utils.link_target import (
    canonical_python_target,
    check_python_alias,
    parse_link_target,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.notes import (
    NOTE_KINDS,
    NoteError,
    NoteSpec,
    dangling_anchors,
    open_questions,
    validate_about,
)
from precis.utils.relations import validate_relation

if TYPE_CHECKING:
    from psycopg import Connection

_SEVERITIES: tuple[str, ...] = ("blocking", "advisory")
_DECIDABILITY: tuple[str, ...] = ("tool", "judgment")
_VERDICTS: tuple[str, ...] = VERDICTS
_EDIT_OPS: tuple[str, ...] = (
    "add_item",
    "retire_item",
    "verdict",
    "forget",
    "add_note",
    "remove_note",
    "assign",
    "unassign",
)
_VIEWS: tuple[str, ...] = ("page", "links")


@dataclass(frozen=True)
class _Target:
    """Uniform handle for a resolved checklist target — any kind, not
    just checklist's own rows."""

    id: int
    kind: str
    label: str


class ChecklistHandler(Handler):
    #: ``edit(id=[...])`` repeats the same edit per id in one transaction
    #: (gr514482); the method itself keeps its scalar-id signature.
    edit_id_list: ClassVar[str] = "repeat"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="checklist",
        title="Checklist",
        description=(
            "A named, versioned check ledger — Checklist-Manifesto-style "
            "argued gates. put(id=<name>, items=[{'name':..., "
            "'prevents':'the failure this catches', 'severity':"
            "'blocking'|'advisory', 'decidability':'tool'|'judgment', "
            "'phase':..., 'applies':..., 'body':...}]) creates a local "
            "checklist. edit(id=<name>, op=..., ...) covers add_item, "
            "retire_item, verdict, forget, add_note, remove_note, assign, "
            "unassign — op='add_item'/'retire_item' on a shipped item rev "
            "is REJECTED (add a local item or file a gripe instead). "
            "op='verdict' takes item=, verdict=pass|fail|n/a|waived|"
            "'not checkable' (the evidence is missing; needs "
            "evidence={'reason':...}; never a pass, keeps a blocking item "
            "open), "
            "evidence={...}, anchors=[refdes/net names] (pcb: narrows the "
            "change fingerprint to those sub-objects), origin='machine' "
            "for a disposable verdict, inputs={name: revision} the "
            "consumed inputs it re-derives against (a bumped input marks "
            "it stale). op='forget' drops the live machine-origin "
            "verdicts on target= — item=/consumed= narrow it; human "
            "verdicts are kept. get(id=<name>) "
            "renders the definition; get(id=<name>, target='<kind>:<id>') "
            "the per-target status view (not checked / stale / live tool "
            "result / verdict per item, then the argument threads — an "
            "unassigned target says so, never empty-clean); "
            "get(target=...) lists the checklists that apply. "
            "search(q=...) matches checklist names. link(id=<name>, "
            "target=<handle>, rel='derived-from') records definition provenance. See "
            "precis-checklist-help."
        ),
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_search=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        placement="artifact",
        corpus_role="none",
        views=_VIEWS,
        # NOT edit_modes=_EDIT_OPS: checklist's edit() selector is
        # op=, a distinct kwarg from mode= (edit() has no mode=
        # parameter at all — **_kw swallows the tools/core.py wrapper's
        # forced mode='find-replace' default silently). edit_modes is
        # specifically the mode= vocabulary; declaring _EDIT_OPS there
        # was dead metadata before gr343755 gave the field a live
        # dispatch-level reader, and would now falsely reject every
        # checklist edit() call under a wrong mode= framing. See
        # KindSpec.edit_modes / _EDIT_OPS's own use in the op=
        # validation just below.
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("checklist: store required")
        self.store = hub.store
        self.hub = hub

    def link(
        self,
        *,
        id: str | int | None = None,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        target = require_link_target("checklist", target)
        validate_link_mode(mode)
        meta = merge_link_reason(meta, reason, mode=mode)
        checklist = self._get_definition(str(id).strip() if id is not None else "")
        ref_id = self.store.checklist_graph_ref_id(checklist["id"])
        if mode == "add" and ref_id is None:
            ref_id = self.store.checklist_ensure_graph_ref(checklist["id"])
        added, removed = 0, 0
        proposals: list[EdgeProposal] = []
        if ref_id is not None:
            added, removed, proposals = apply_link_ops(
                self.store,
                ref_id,
                link=target if mode == "add" else None,
                unlink=target if mode == "remove" else None,
                rel=rel,
                meta=meta,
                merge_meta=meta is not None,
                hub=self.hub,
            )
        else:
            # No graph ref means apply_link_ops never ran; validate the
            # target the way its unlink door does so the
            # ``python:<module>::<member>`` spelling resolves the joined
            # qualname here too (gr743290).
            validate_relation(rel, store=self.store)
            target = canonical_python_target(
                target, hub=self.hub, store=self.store, remove=mode == "remove"
            )
            check_python_alias(target, hub=self.hub)
            parse_link_target(target, store=self.store, include_retired=True)
        return Response(
            body=format_link_tag_ack(
                kind="checklist",
                ref_label=checklist["name"],
                n_links_added=added,
                n_links_removed=removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # ── put ──────────────────────────────────────────────────────────────

    def put(
        self,
        *,
        id: str | int | None = None,
        items: list[dict[str, Any]] | None = None,
        default_for: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        if id is None or not str(id).strip():
            raise BadInput(
                "put(kind='checklist') requires id=<name>",
                next=(
                    "put(kind='checklist', id='my-checklist', items=["
                    "{'name': 'item-one', 'prevents': "
                    "'what breaks if this is skipped'}])"
                ),
            )
        name = str(id).strip()
        if self.store.checklist_get(name) is not None:
            raise BadInput(
                f"checklist {name!r} already exists",
                next=(
                    f"edit(kind='checklist', id={name!r}, op='add_item', "
                    "item=..., prevents=...) to add items to it"
                ),
            )
        if items is not None and not isinstance(items, list):
            raise BadInput(
                "put(kind='checklist') items= must be a list of dicts",
                next=(
                    "put(kind='checklist', id=<name>, items=[{'name': "
                    "'item-one', 'prevents': 'what breaks if skipped'}])"
                ),
            )
        payloads = [_validate_item_payload(raw) for raw in (items or [])]
        kinds = _validate_kinds(default_for)

        with self.store.atomic() as conn:
            row = self.store.checklist_create(
                name=name, origin="local", default_for=kinds, conn=conn
            )
            for p in payloads:
                self.store.checklist_item_add_rev(
                    checklist_id=row["id"],
                    name=p["name"],
                    rev=1,
                    phase=p["phase"],
                    severity=p["severity"],
                    decidability=p["decidability"],
                    prevents=p["prevents"],
                    applies=p["applies"],
                    body=p["body"],
                    origin="local",
                    conn=conn,
                )
            notices = self._sync_sources(row["id"], conn)
        names = ", ".join(p["name"] for p in payloads) or "(none yet)"
        return Response(
            body=(
                f"created checklist {name!r} (local) with {len(payloads)} "
                f"item(s): {names}{notices}"
            ),
            ref_id=row["id"],
        )

    # ── edit ─────────────────────────────────────────────────────────────

    def edit(
        self,
        *,
        id: str | int | None = None,
        op: str | None = None,
        item: str | None = None,
        target: str | int | None = None,
        phase: str | None = None,
        severity: str | None = None,
        decidability: str | None = None,
        prevents: str | None = None,
        applies: str | None = None,
        body: str | None = None,
        verdict: str | None = None,
        evidence: dict[str, Any] | None = None,
        fingerprint: str | None = None,
        anchors: Any = None,
        checked_by: str | None = None,
        inputs: dict[str, Any] | None = None,
        consumed: str | None = None,
        name: str | None = None,
        note_kind: str | None = None,
        re: str | None = None,
        about: Any = None,
        origin: str = "user",
        **_kw: Any,
    ) -> Response:
        if id is None or not str(id).strip():
            raise BadInput(
                "edit(kind='checklist') requires id=<name>",
                next="search(kind='checklist', q='<name>') to find it",
            )
        checklist_name = str(id).strip()
        checklist = self.store.checklist_get(checklist_name)
        if checklist is None:
            raise NotFound(
                f"checklist {checklist_name!r} not found",
                next="get(kind='checklist') lists all names",
            )
        if op not in _EDIT_OPS:
            raise BadInput(
                f"edit(kind='checklist') op={op!r} must be one of {list(_EDIT_OPS)}",
                options=list(_EDIT_OPS),
            )
        if op == "add_item":
            return self._edit_add_item(
                checklist,
                item=item,
                target=target,
                phase=phase,
                severity=severity,
                decidability=decidability,
                prevents=prevents,
                applies=applies,
                body=body,
            )
        if op == "retire_item":
            return self._edit_retire_item(checklist, item=item)
        if op == "verdict":
            return self._edit_verdict(
                checklist,
                target=target,
                item=item,
                verdict=verdict,
                evidence=evidence,
                fingerprint=fingerprint,
                anchors=anchors,
                checked_by=checked_by,
                inputs=inputs,
                origin=origin,
            )
        if op == "forget":
            return self._edit_forget(
                checklist, target=target, item=item, consumed=consumed
            )
        if op == "add_note":
            return self._edit_add_note(
                checklist,
                target=target,
                name=name,
                note_kind=note_kind,
                body=body,
                item=item,
                re=re,
                about=about,
                origin=origin,
            )
        if op == "remove_note":
            return self._edit_remove_note(checklist, target=target, name=name)
        if op == "assign":
            return self._edit_assign(checklist, target=target)
        if op == "unassign":
            return self._edit_unassign(checklist, target=target)
        raise BadInput(  # pragma: no cover — guarded above
            f"unhandled op {op!r}",
            options=list(_EDIT_OPS),
        )

    def _reject_if_shipped(
        self, checklist: dict[str, Any], item_name: str
    ) -> dict[str, Any] | None:
        """Current live rev of ``item_name``, or ``None``. Raises when the
        current rev is shipped — the write-ownership boundary: git owns
        shipped content, ``edit()`` never rewrites it."""
        current = self.store.checklist_item_current(checklist["id"], item_name)
        if current is not None and current["origin"] == "shipped":
            raise BadInput(
                f"item {item_name!r} rev {current['rev']} on checklist "
                f"{checklist['name']!r} is shipped — edit() cannot rewrite "
                "shipped content (git owns it)",
                next=(
                    "add a local item under a new name for this target's own "
                    "concern, or put(kind='gripe', ...) to propose changing "
                    "the shipped checklist"
                ),
            )
        return current

    def _edit_add_item(
        self,
        checklist: dict[str, Any],
        *,
        item: str | None,
        target: str | int | None,
        phase: str | None,
        severity: str | None,
        decidability: str | None,
        prevents: str | None,
        applies: str | None,
        body: str | None,
    ) -> Response:
        if item is None or not str(item).strip():
            raise BadInput(
                "edit(kind='checklist', op='add_item') requires item=<name>",
                next=(
                    f"edit(kind='checklist', id={checklist['name']!r}, "
                    "op='add_item', item='<item-name>', prevents=...)"
                ),
            )
        item_name = str(item).strip()
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            current = self._reject_if_shipped(checklist, item_name)

            resolved_severity = severity or (
                current["severity"] if current else "advisory"
            )
            if resolved_severity not in _SEVERITIES:
                raise BadInput(
                    f"severity={severity!r} must be one of {list(_SEVERITIES)}",
                    options=list(_SEVERITIES),
                )
            resolved_decidability = decidability or (
                current["decidability"] if current else "judgment"
            )
            if resolved_decidability not in _DECIDABILITY:
                raise BadInput(
                    f"decidability={decidability!r} must be one of {list(_DECIDABILITY)}",
                    options=list(_DECIDABILITY),
                )
            resolved_prevents = prevents or (current["prevents"] if current else None)
            if not resolved_prevents or not str(resolved_prevents).strip():
                raise BadInput(
                    f"item {item_name!r} requires prevents= (the failure this "
                    "item catches) — no failure statement, no item",
                    next=(
                        "edit(kind='checklist', id=..., op='add_item', "
                        f"item={item_name!r}, prevents='what breaks if this is "
                        "skipped')"
                    ),
                )
            resolved_phase = (
                phase if phase is not None else (current["phase"] if current else None)
            )
            resolved_applies = (
                applies
                if applies is not None
                else (current["applies"] if current else None)
            )
            resolved_body = (
                body if body is not None else (current["body"] if current else None)
            )
            target_ref_id = current["target_ref_id"] if current else None
            if target is not None:
                target_ref_id = self._resolve_target(target).id

            rev = (
                self.store.checklist_item_max_rev(checklist["id"], item_name, conn=conn)
                + 1
            )
            # A revise can drop a mention the prior rev carried; snapshot
            # the pre-mutation prose so the keep-hint names only what this
            # edit removed (gr826807). A fresh item only adds prose.
            prior = (
                self._sources_text(checklist["id"], conn)
                if current is not None
                else None
            )
            row = self.store.checklist_item_add_rev(
                checklist_id=checklist["id"],
                name=item_name,
                rev=rev,
                phase=resolved_phase,
                severity=resolved_severity,
                decidability=resolved_decidability,
                prevents=str(resolved_prevents).strip(),
                applies=resolved_applies,
                body=resolved_body,
                origin="local",
                target_ref_id=target_ref_id,
                conn=conn,
            )
            notices = self._sync_sources(checklist["id"], conn, previous_text=prior)
        return Response(
            body=(
                f"added {checklist['name']}.{item_name} rev {row['rev']} (local){notices}"
            )
        )

    def _edit_retire_item(
        self, checklist: dict[str, Any], *, item: str | None
    ) -> Response:
        if item is None or not str(item).strip():
            raise BadInput(
                "edit(kind='checklist', op='retire_item') requires item=<name>",
                next=f"get(kind='checklist', id={checklist['name']!r}) lists live items",
            )
        item_name = str(item).strip()
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            self._reject_if_shipped(checklist, item_name)
            prior = self._sources_text(checklist["id"], conn)
            removed = self.store.checklist_item_retire(
                checklist_id=checklist["id"], name=item_name, conn=conn
            )
            if not removed:
                raise NotFound(
                    f"item {item_name!r} has no live rev on checklist {checklist['name']!r}",
                    next=f"get(kind='checklist', id={checklist['name']!r}) lists live items",
                )
            notices = self._sync_sources(checklist["id"], conn, previous_text=prior)
        return Response(body=f"retired {checklist['name']}.{item_name}{notices}")

    @staticmethod
    def _lock_definition(checklist_id: int, conn: Connection) -> None:
        conn.execute(
            "SELECT id FROM checklists WHERE id = %s FOR UPDATE", (checklist_id,)
        )

    def _sources_text(self, checklist_id: int, conn: Connection) -> str:
        """The checklist's full mention-bearing prose, as one string."""
        items = self.store.checklist_items_current(
            checklist_id, all_targets=True, conn=conn
        )
        texts = [
            item[field]
            for item in items
            for field in ("name", "prevents", "applies", "body")
            if item[field]
        ]
        # The argument threads are prose too: a source named only in a
        # note body or a current verdict's evidence still grounds the
        # checklist, so it links (and dangles) like an item mention.
        texts.extend(self.store.checklist_note_bodies(checklist_id, conn=conn))
        texts.extend(
            self.store.checklist_verdict_evidence_texts(checklist_id, conn=conn)
        )
        return "\n\n".join(texts)

    def _sync_sources(
        self, checklist_id: int, conn: Connection, *, previous_text: str | None = None
    ) -> str:
        """Reconcile while holding the definition lock acquired before edits.

        ``previous_text`` is the pre-mutation :meth:`_sources_text`: an op
        that can remove prose (a revised or retired item, a re-checked or
        forgotten verdict, a removed note) snapshots it first, so the
        keep-hint names only a mention this edit removed (gr826807) —
        the dropped mention's generated edge stays either way.
        """
        from precis.utils.mentions import resolve_link_targets

        text = self._sources_text(checklist_id, conn)
        ref_id = self.store.checklist_graph_ref_id(checklist_id, conn=conn)
        targets = resolve_link_targets(self.store, text, exclude_ref_id=ref_id)
        if targets and ref_id is None:
            ref_id = self.store.checklist_ensure_graph_ref(checklist_id, conn=conn)
        notices = unresolved_notices(self.store, text)
        if ref_id is not None:
            sync = MentionSync(
                self.store, ref_id, replace_links=True, previous_text=previous_text
            )
            sync.apply(targets, text=text, conn=conn, skip_invalid=True)
            notices.extend(sync.notices)
        return "".join(f"\n\n{notice}" for notice in notices)

    def _edit_verdict(
        self,
        checklist: dict[str, Any],
        *,
        target: str | int | None,
        item: str | None,
        verdict: str | None,
        evidence: dict[str, Any] | None,
        fingerprint: str | None,
        anchors: Any,
        checked_by: str | None,
        inputs: dict[str, Any] | None = None,
        origin: str = "user",
    ) -> Response:
        if item is None or not str(item).strip():
            raise BadInput(
                "edit(kind='checklist', op='verdict') requires item=<name>",
                next=f"get(kind='checklist', id={checklist['name']!r}) lists live items",
            )
        if verdict not in _VERDICTS:
            raise BadInput(
                f"edit(kind='checklist', op='verdict') verdict={verdict!r} "
                f"must be one of {list(_VERDICTS)}",
                options=list(_VERDICTS),
            )
        if evidence is not None and not isinstance(evidence, dict):
            raise BadInput(
                "evidence= must be a dict",
                next="evidence={'reason': 'what was observed'}",
            )
        if inputs is not None and not isinstance(inputs, dict):
            raise BadInput(
                "inputs= must be a dict {input-name: revision} — the "
                "consumed inputs a re-derivation staleness-check compares, "
                "e.g. {'margin:fixed-derating': 1}",
                next="inputs={'margin:fixed-derating': 1}",
            )
        # The op's shared ``origin`` kwarg defaults to 'user' (the notes
        # vocabulary); a verdict's lifecycle class is human|machine.
        vorigin = "human" if origin == "user" else origin
        if vorigin not in ("human", "machine"):
            raise BadInput(
                f"op='verdict' origin={origin!r} must be 'human' or "
                "'machine' — machine verdicts are disposable "
                "(op='forget' drops them), human ones are kept",
                options=["human", "machine"],
            )
        if verdict == "waived" and not (evidence or {}).get("rationale"):
            raise BadInput(
                "verdict='waived' requires evidence={'rationale': ...} — a "
                "waiver is the argued outlet for an item deliberately not met",
                next="evidence={'rationale': 'why this board does not need it'}",
            )
        if verdict == NOT_CHECKABLE and not (evidence or {}).get("reason"):
            raise BadInput(
                "verdict='not checkable' requires evidence={'reason': ...} "
                "naming the evidence that is missing",
                next="evidence={'reason': 'no datasheet facts for U3 (C2040)'}",
            )
        item_name = str(item).strip()
        try:
            anchor_list = validate_about(anchors)
        except NoteError as exc:
            raise BadInput(
                f"anchors= {exc}",
                next="anchors=['U3', 'VCC'] — refdes/net names as they appear on the target",
            ) from exc
        ref = self._resolve_target(target)
        current = self.store.checklist_item_current(checklist["id"], item_name)
        if current is None:
            raise NotFound(
                f"item {item_name!r} has no live rev on checklist {checklist['name']!r}",
                next=f"get(kind='checklist', id={checklist['name']!r}) lists live items",
            )
        fp = str(fingerprint).strip() if fingerprint else None
        note = ""
        bridge = bridge_for(ref.kind)
        if bridge is not None and (fp is None or anchor_list):
            # A supplied fingerprint= never bypasses anchor validation —
            # the bridge alone decides which anchor names exist (memory
            # resolves none), so an unvalidated anchor would record a
            # verdict that reads stale from the moment it lands.
            computed = bridge.fingerprint(self.store, ref.id, anchor_list)
            if computed.missing:
                raise NotFound(
                    f"anchors not found on {ref.kind}:{ref.label}: "
                    f"{', '.join(computed.missing)}",
                    next=_anchors_next(ref.kind),
                )
            if fp is None:
                fp = computed.digest
                scope = ", ".join(anchor_list) if anchor_list else "whole target"
                note = f"; fingerprint over {scope}"
        elif anchor_list and bridge is None:
            raise BadInput(
                f"anchors= needs a kind with a fingerprint bridge (pcb); "
                f"{ref.kind} has none — supply an opaque fingerprint= instead",
                next="fingerprint='<digest>' — anchors= resolves only via a kind's bridge",
            )
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            # A re-check replaces the current verdict's evidence prose;
            # snapshot it so the keep-hint names only a mention this
            # verdict dropped (gr826807).
            prior = self._sources_text(checklist["id"], conn)
            self.store.checklist_verdict_insert(
                target_ref_id=ref.id,
                checklist_id=checklist["id"],
                item_name=item_name,
                item_rev=current["rev"],
                verdict=verdict,
                evidence=evidence,
                fingerprint=fp,
                checked_by=checked_by,
                anchors=anchor_list,
                origin=vorigin,
                inputs=inputs,
            )
            notices = self._sync_sources(checklist["id"], conn, previous_text=prior)
        return Response(
            body=(
                f"recorded {checklist['name']}.{item_name} = {verdict} for "
                f"{ref.kind}:{ref.label} (item rev {current['rev']}{note}){notices}"
            )
        )

    def _edit_forget(
        self,
        checklist: dict[str, Any],
        *,
        target: str | int | None,
        item: str | None,
        consumed: str | None,
    ) -> Response:
        """``op='forget'`` — slice 4's re-derivation lever: retire the
        live MACHINE-origin verdicts on one target so the next pass
        recomputes them. ``item=`` narrows to one item, ``consumed=`` to
        verdicts that recorded that input (a bumped rule/policy
        revision). Human verdicts are never dropped — they go stale and
        stay shown until a human re-confirms."""
        ref = self._resolve_target(target)
        item_name = str(item).strip() if item else None
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            # Forgotten evidence leaves the synced prose, so a source only
            # it named keeps its generated link, hinted (gr826807);
            # snapshot the pre-mutation prose for the before/after diff.
            prior = self._sources_text(checklist["id"], conn)
            dropped = self.store.checklist_verdicts_forget(
                target_ref_id=ref.id,
                checklist_id=checklist["id"],
                item_name=item_name,
                input_name=str(consumed).strip() if consumed else None,
            )
            notices = (
                self._sync_sources(checklist["id"], conn, previous_text=prior)
                if dropped
                else ""
            )
        scope = []
        if item_name:
            scope.append(f"item {item_name!r}")
        if consumed:
            scope.append(f"consumed {str(consumed).strip()!r}")
        scoped = f" ({', '.join(scope)})" if scope else ""
        if not dropped:
            return Response(
                body=(
                    f"no live machine verdicts on {checklist['name']} for "
                    f"{ref.kind}:{ref.label}{scoped} — nothing forgotten "
                    "(human verdicts are never dropped)"
                )
            )
        return Response(
            body=(
                f"forgot {len(dropped)} item(s) of machine verdicts on "
                f"{checklist['name']} for {ref.kind}:{ref.label}{scoped}: "
                + ", ".join(dropped)
                + " — the next pass re-derives them; human verdicts kept"
                + notices
            )
        )

    def _edit_add_note(
        self,
        checklist: dict[str, Any],
        *,
        target: str | int | None,
        name: str | None,
        note_kind: str | None,
        body: str | None,
        item: str | None,
        re: str | None,
        about: Any,
        origin: str,
    ) -> Response:
        if name is None or not str(name).strip():
            raise BadInput(
                "edit(kind='checklist', op='add_note') requires name=<note-name>",
                next=(
                    f"edit(kind='checklist', id={checklist['name']!r}, "
                    "op='add_note', name='<note-name>', note_kind='question', "
                    "body=...)"
                ),
            )
        if note_kind not in NOTE_KINDS:
            raise BadInput(
                f"note_kind={note_kind!r} must be one of {list(NOTE_KINDS)}",
                options=list(NOTE_KINDS),
            )
        if body is None or not str(body).strip():
            raise BadInput(
                "edit(kind='checklist', op='add_note') requires body=",
                next=(
                    f"edit(kind='checklist', id={checklist['name']!r}, "
                    "op='add_note', name=..., note_kind='question', "
                    "body='<the note text>')"
                ),
            )
        ref = self._resolve_target(target)
        item_name = str(item).strip() if item else None
        if item_name is not None:
            if self.store.checklist_item_current(checklist["id"], item_name) is None:
                raise NotFound(
                    f"item {item_name!r} has no live rev on checklist "
                    f"{checklist['name']!r}",
                    next=f"get(kind='checklist', id={checklist['name']!r}) lists live items",
                )
        try:
            about_list = validate_about(about)
        except NoteError as exc:
            raise BadInput(
                str(exc),
                next="about=['<item-name>' or an anchor name] — a list of strings",
            ) from exc
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            note_id = self.store.checklist_note_insert(
                target_ref_id=ref.id,
                checklist_id=checklist["id"],
                name=str(name).strip(),
                kind=note_kind,
                body=str(body).strip(),
                item_name=item_name,
                re=(str(re).strip() if re else None),
                about=about_list,
                origin=origin,
            )
            notices = self._sync_sources(checklist["id"], conn)
        return Response(
            body=(
                f"added {note_kind} {name!r} on {checklist['name']} "
                f"(id={note_id}){notices}"
            )
        )

    def _edit_remove_note(
        self,
        checklist: dict[str, Any],
        *,
        target: str | int | None,
        name: str | None,
    ) -> Response:
        if name is None or not str(name).strip():
            raise BadInput(
                "edit(kind='checklist', op='remove_note') requires name=<note-name>",
                next=(
                    f"edit(kind='checklist', id={checklist['name']!r}, "
                    "op='remove_note', name='<note-name>', target='<kind>:<id>')"
                ),
            )
        ref = self._resolve_target(target)
        with self.store.atomic() as conn:
            self._lock_definition(checklist["id"], conn)
            prior = self._sources_text(checklist["id"], conn)
            removed = self.store.checklist_note_remove(
                target_ref_id=ref.id,
                checklist_id=checklist["id"],
                name=str(name).strip(),
            )
            if not removed:
                raise NotFound(
                    f"no live note {name!r} on {checklist['name']!r}",
                    next=(
                        f"get(kind='checklist', id={checklist['name']!r}, "
                        f"target='{ref.kind}:{ref.label}') lists its notes"
                    ),
                )
            notices = self._sync_sources(checklist["id"], conn, previous_text=prior)
        return Response(body=f"removed note {name!r} from {checklist['name']}{notices}")

    def _edit_assign(
        self, checklist: dict[str, Any], *, target: str | int | None
    ) -> Response:
        ref = self._resolve_target(target)
        created = self.store.checklist_assign(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        verb = "assigned" if created else "already assigned"
        return Response(body=f"{verb} {checklist['name']} to {ref.kind}:{ref.label}")

    def _edit_unassign(
        self, checklist: dict[str, Any], *, target: str | int | None
    ) -> Response:
        ref = self._resolve_target(target)
        removed = self.store.checklist_unassign(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        if not removed:
            if default_applies(self.store, checklist, ref.kind, ref.id):
                raise BadInput(
                    f"{checklist['name']!r} applies to this {ref.kind} by kind "
                    "default — there is no explicit assignment to remove",
                    next="record n/a or waived verdicts (with rationale) instead",
                )
            raise NotFound(
                f"{checklist['name']!r} is not assigned to {ref.kind}:{ref.label}",
                next=(
                    f"edit(kind='checklist', id={checklist['name']!r}, "
                    f"op='assign', target='{ref.kind}:{ref.label}') creates it"
                ),
            )
        return Response(
            body=f"unassigned {checklist['name']} from {ref.kind}:{ref.label}"
        )

    # ── get ──────────────────────────────────────────────────────────────

    def get(
        self,
        *,
        id: str | int | None = None,
        target: str | int | None = None,
        fingerprint: str | None = None,
        view: str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        **_kw: Any,
    ) -> Response:
        v = (view or "").strip().lower()
        if v and v not in _VIEWS:
            near = nearest_option(v, _VIEWS)
            corrected = (
                retry_call("get", kind="checklist", id=id, view=near) if near else None
            )
            nexts = [corrected] if corrected else []
            nexts.append("omit view=")
            raise BadInput(f"unknown checklist view {view!r}", next=nexts)
        if id is None or (isinstance(id, str) and id.strip() in ("", "/")):
            if v == "links":
                raise BadInput(
                    "checklist links view requires a checklist name",
                    next="get(kind='checklist', id=<name>, view='links')",
                )
            if target is not None:
                return self._render_for_target(self._resolve_target(target))
            return self._render_list()
        checklist = self._get_definition(str(id).strip())
        if v == "links":
            if target is not None:
                raise BadInput(
                    "checklist links belong to the definition",
                    next="get(kind='checklist', id=<name>, view='links')",
                )
            ref = self._graph_ref(checklist)
            if ref is None:
                return Response(
                    body=(
                        f"# checklist {checklist['name']} - links\n\n(no links)\n\n"
                        f"add one with: link(kind='checklist', "
                        f"id={checklist['name']!r}, target='kind:identifier', "
                        "rel='related-to')"
                    )
                )
            if rel is not None:
                rel = validate_relation(str(rel), store=self.store)
            return render_links_view(
                self.store, ref, rel=rel, of_kind=of_kind, limit=limit, cursor=cursor
            )
        if target is None:
            return self._render_definition(checklist)
        ref_target = self._resolve_target(target)
        return self._render_status(checklist, ref_target, fingerprint=fingerprint)

    def _get_definition(self, name: str) -> dict[str, Any]:
        checklist = self.store.checklist_get(name)
        if checklist is None:
            raise NotFound(
                f"checklist {name!r} not found",
                next="get(kind='checklist') lists all names",
            )
        return checklist

    def _graph_ref(self, checklist: dict[str, Any]) -> Ref | None:
        ref_id = self.store.checklist_graph_ref_id(checklist["id"])
        return (
            self.store.get_ref(kind="checklist", id=ref_id)
            if ref_id is not None
            else None
        )

    def _render_list(self) -> Response:
        rows = self.store.checklist_list(limit=50)
        if not rows:
            return Response(
                body="no checklists yet\n\nNext: put(kind='checklist', "
                "id='my-checklist', items=[{'name': 'item-one', "
                "'prevents': 'what breaks if this is skipped'}])"
            )
        table = [{"checklist": r["name"], "origin": r["origin"]} for r in rows]
        return Response(
            body=f"# {len(rows)} checklist(s)\n"
            + render_agent_table(table, schema=["checklist", "origin"])
        )

    def _render_for_target(self, ref: _Target) -> Response:
        rows = self.store.checklist_assignments_for_target(ref.id, target_kind=ref.kind)
        head = f"# checklists for {ref.kind}:{ref.label}"
        if not rows:
            return Response(
                body=f"{head}\n\nno checklist assigned\n\nNext: "
                "edit(kind='checklist', id=<name>, op='assign', "
                f"target='{ref.kind}:{ref.label}')"
            )
        table = [
            {
                "checklist": r["name"],
                "origin": r["origin"],
                "via": (
                    "kind default"
                    if default_applies(self.store, r, ref.kind, ref.id)
                    else "explicit"
                ),
            }
            for r in rows
        ]
        return Response(
            body=f"{head}\n"
            + render_agent_table(table, schema=["checklist", "origin", "via"])
            + f"\n\nNext: get(kind='checklist', id={rows[0]['name']!r}, "
            f"target='{ref.kind}:{ref.label}')"
        )

    def _render_definition(self, checklist: dict[str, Any]) -> Response:
        items = self.store.checklist_items_current(checklist["id"])
        head = f"# checklist {checklist['name']} ({checklist['origin']})"
        if checklist["default_for"]:
            head += f" — default for {', '.join(checklist['default_for'])}"
        ref = self._graph_ref(checklist)
        links = (
            render_links_section(self.store, ref, limit=20) if ref is not None else ""
        )
        if not items:
            return Response(
                body=f"{head}\n\n(no items yet){links}\n\nNext: edit(kind='checklist', "
                f"id={checklist['name']!r}, op='add_item', item=..., "
                "prevents=...)"
            )
        table = [
            {
                "phase": it["phase"] or "—",
                "item": it["name"],
                "rev": it["rev"],
                "severity": it["severity"],
                "decidability": it["decidability"],
                "origin": it["origin"],
                "prevents": (it["prevents"] or "—")[:60],
            }
            for it in items
        ]
        return Response(
            body=f"{head}\n"
            + render_agent_table(
                table,
                schema=[
                    "phase",
                    "item",
                    "rev",
                    "severity",
                    "decidability",
                    "origin",
                    "prevents",
                ],
            )
            + links
        )

    def _render_status(
        self,
        checklist: dict[str, Any],
        ref: _Target,
        *,
        fingerprint: str | None,
    ) -> Response:
        head = f"# checklist {checklist['name']} — {ref.kind}:{ref.label}"
        explicit = self.store.checklist_assignment_live(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        if not explicit and not default_applies(
            self.store, checklist, ref.kind, ref.id
        ):
            return Response(
                body=f"{head}\n\nno checklist assigned\n\nNext: "
                f"edit(kind='checklist', id={checklist['name']!r}, "
                f"op='assign', target={ref.kind!r} + ':' + "
                f"{ref.label!r})"
            )
        if not explicit:
            head += f" (kind default for {ref.kind})"
        items = self.store.checklist_items_current(
            checklist["id"], target_ref_id=ref.id
        )
        if not items:
            return Response(body=f"{head}\n\nassigned — zero items defined")
        verdicts = self.store.checklist_verdicts_latest_for_target(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        statuses = compute_statuses(
            self.store,
            items=items,
            verdicts=verdicts,
            kind=ref.kind,
            ref_id=ref.id,
            caller_fingerprint=fingerprint,
        )
        table = [
            {
                "phase": st.item["phase"] or "—",
                "item": st.name,
                "severity": st.item["severity"],
                "status": st.status,
                "evidence": _evidence_summary(st),
                "checked_at": (
                    str(st.verdict["checked_at"])
                    if st.verdict is not None and st.source == "ledger"
                    else ("live" if st.source == "tool" else "—")
                ),
            }
            for st in statuses
        ]
        body = f"{head}\n{_summary_line(statuses)}\n" + render_agent_table(
            table,
            schema=["phase", "item", "severity", "status", "evidence", "checked_at"],
        )
        body += self._render_threads(checklist, ref, items)
        return Response(body=body)

    def _render_threads(
        self, checklist: dict[str, Any], ref: _Target, items: list[dict[str, Any]]
    ) -> str:
        rows = self.store.checklist_notes_list(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        if not rows:
            return ""
        specs = [
            NoteSpec(
                name=r["name"],
                kind=r["kind"],
                body=r["body"],
                re=r["re"],
                about=list(r["about"] or []),
                origin=r["origin"],
                created_at=r["created_at"],
            )
            for r in rows
        ]
        item_names = {it["name"] for it in items}
        bridge = bridge_for(ref.kind)

        def _resolves(anchor: str) -> bool:
            if anchor in item_names:
                return True
            if bridge is None:
                return False
            return bool(bridge.anchor_exists(self.store, ref.id, anchor))

        dangling = {(n, a) for n, a in dangling_anchors(specs, _resolves)}
        open_q = {n.name for n in open_questions(specs)}
        out = [f"\n\n## argument ({len(rows)} note(s), {len(open_q)} open question(s))"]
        for r in rows:
            scope = r["item_name"] or "(run)"
            flags = []
            if r["name"] in open_q:
                flags.append("OPEN")
            bad = [a for a in (r["about"] or []) if (r["name"], a) in dangling]
            if bad:
                flags.append("dangling: " + ", ".join(bad))
            re_part = f" re {r['re']}" if r["re"] else ""
            about_part = f" about {', '.join(r['about'])}" if r["about"] else ""
            flag_part = f" [{'; '.join(flags)}]" if flags else ""
            out.append(
                f"- {scope} · {r['kind']} {r['name']}{re_part}{about_part}"
                f"{flag_part}: {r['body']}"
            )
        return "\n".join(out)

    # ── search ───────────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        page_size: int = 20,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        if q is None or not str(q).strip():
            raise BadInput(
                "search(kind='checklist') needs q=",
                next="search(kind='checklist', q='tapeout')",
            )
        rows = self.store.checklist_list(q=str(q).strip(), limit=page_size)
        if not rows:
            return Response(body=f"no checklist matches for {q!r}")
        table = [{"checklist": r["name"], "origin": r["origin"]} for r in rows]
        return Response(
            body=f"# {len(rows)} checklist match(es) for {q!r}\n"
            + render_agent_table(table, schema=["checklist", "origin"])
        )

    # ── target resolution ────────────────────────────────────────────────

    def _resolve_target(self, target: str | int | None) -> _Target:
        """Resolve ``target=`` (``'<kind>:<id>'``, ``'<kind>:<handle>'``
        — e.g. ``memory:me676794``, gr677471 — or a bare ref id) to a
        uniform handle — checklist targets are generic (pcb, cad, se,
        memory, ...), unlike ``rxn``'s closed ``_SOURCE_KINDS`` list."""
        if target is None or not str(target).strip():
            raise BadInput(
                "target=<kind>:<id> (or a bare ref id) is required",
                next="target='pcb:my-board'",
            )
        t = str(target).strip()
        if ":" in t:
            kind, _, ident = t.partition(":")
            kind = kind.strip()
            ident = ident.strip()
            ref = self.store.get_ref(kind=kind, id=ident)
            if ref is None:
                try:
                    ref = self.store.get_ref(kind=kind, id=int(ident))
                except ValueError:
                    ref = None
            if ref is None:
                # Handle form (gr677471): ``memory:me676794`` — the ident
                # is a universal handle, not a slug or a bare number.
                handle = self.store.resolve_handle(ident)
                if (
                    handle is not None
                    and handle.chunk_id is None
                    and handle.kind == kind
                ):
                    return _Target(
                        id=handle.ref_id,
                        kind=handle.kind,
                        label=handle.public_id or str(handle.ref_id),
                    )
                raise NotFound(
                    f"target {t!r} not found",
                    next=(
                        f"search(kind={kind!r}, q='<name>') to find the ref"
                        + _handle_hint(kind)
                    ),
                )
            return _Target(id=ref.id, kind=ref.kind, label=ref.slug or str(ref.id))
        try:
            ref_id = int(t)
        except ValueError as exc:
            raise BadInput(
                f"target={target!r} must be '<kind>:<id>' or a bare ref id",
                next="target='pcb:my-board'",
            ) from exc
        resolved = self.store.checklist_resolve_ref_any_kind(ref_id)
        if resolved is None:
            raise NotFound(
                f"target ref {ref_id} not found",
                next="target='<kind>:<id>' names the ref's kind explicitly",
            )
        rid, kind, _title = resolved
        return _Target(id=rid, kind=kind, label=str(rid))


def _summary_line(statuses: list[ItemStatus]) -> str:
    """One line a gate can read: blocking failures, unsettled blocking
    items, and the per-status tally — never "clean" by omission."""
    tally: dict[str, int] = {}
    for st in statuses:
        key = st.status.split(" (")[0]
        tally[key] = tally.get(key, 0) + 1
    blocking_fail = sum(1 for st in statuses if st.blocking and st.status == "fail")
    blocking_open = sum(1 for st in statuses if st.blocking and not st.settled)
    blocking_nc = sum(
        1 for st in statuses if st.blocking and st.status == NOT_CHECKABLE
    )
    parts = [f"{k} {v}" for k, v in sorted(tally.items())]
    if blocking_fail:
        verdict = f"BLOCKED — {blocking_fail} blocking failure(s)"
    elif blocking_open:
        verdict = f"INCOMPLETE — {blocking_open} blocking item(s) unsettled" + (
            f" ({blocking_nc} not checkable)" if blocking_nc else ""
        )
    else:
        verdict = "blocking items settled"
    return f"{verdict} · {', '.join(parts)}"


def _evidence_summary(st: ItemStatus) -> str:
    ev = st.evidence
    if not ev:
        return "—"
    if st.source == "tool":
        bits = []
        if "run_id" in ev:
            bits.append(f"run {ev['run_id']}")
        for key in (
            "errors",
            "warnings",
            "nets",
            "unconnected_pin_count",
            "dangling_net_count",
        ):
            if key in ev:
                bits.append(f"{key} {ev[key]}")
        if ev.get("pending"):
            bits.append("pending " + ", ".join(ev["pending"][:5]))
        return "; ".join(bits) or "—"
    keys = ", ".join(sorted(str(k) for k in ev))
    rationale = ev.get("rationale")
    if rationale:
        return f"rationale: {str(rationale)[:60]}"
    if st.verdict is not None and st.verdict.get("verdict") == NOT_CHECKABLE:
        return f"missing: {str(ev.get('reason') or '?')[:80]}"
    correction = ev.get("correction")
    if correction:
        # gr521605: a fail verdict's stated fix is the column's actionable
        # content — the fixing agent reads it here, not the reason keys.
        return f"fix: {str(correction)[:80]}"
    return keys[:60]


def _anchors_next(kind: str) -> str:
    """The ``next=`` on a verdict's anchors NotFound — per bridged kind,
    since the anchor vocabulary is the kind's own (a memory node has no
    named sub-objects at all)."""
    if kind == "memory":
        return (
            "a memory target takes no anchors= — its fingerprint covers "
            "the root plus its part-of subtree"
        )
    return "anchors= names refdes or nets as they appear on the target"


def _handle_hint(kind: str) -> str:
    """The ``", or pass its handle: target='<kind>:<code><id>'"`` clause
    for the target NotFound — kinds with a universal handle code name the
    handle form (memory nodes have no slug, only ``me<id>``)."""
    from precis.utils import handle_registry

    try:
        code = handle_registry.code_for_kind(kind)
    except KeyError:
        return ""
    return f", or pass its handle: target='{kind}:{code}<id>'"


def _validate_kinds(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(
        isinstance(k, str) and k.strip() for k in items
    ):
        raise BadInput(
            "default_for= must be a list of ref kind slugs, e.g. ['pcb']",
            next="default_for=['pcb']",
        )
    return [k.strip() for k in items]


def _validate_item_payload(raw: Any) -> dict[str, Any]:
    """Vet one ``put(items=[...])`` element. Mandatory ``prevents`` is the
    cargo-cult filter (design doc: "no failure statement, no item")."""
    if not isinstance(raw, dict):
        raise BadInput(
            "put(kind='checklist') items= entries must be dicts",
            next="items=[{'name': 'item-one', 'prevents': 'what breaks if skipped'}]",
        )
    name = str(raw.get("name") or "").strip()
    if not name:
        raise BadInput(
            "put(kind='checklist') each item requires name=",
            next="items=[{'name': '<item-name>', 'prevents': ...}]",
        )
    prevents = raw.get("prevents")
    if not prevents or not str(prevents).strip():
        raise BadInput(
            f"item {name!r} requires prevents= (the failure this item "
            "catches) — no failure statement, no item",
            next=(
                "put(kind='checklist', id=..., items=[{'name': "
                f"{name!r}, 'prevents': 'what breaks if this is skipped'}}])"
            ),
        )
    severity = raw.get("severity") or "advisory"
    if severity not in _SEVERITIES:
        raise BadInput(
            f"severity={severity!r} must be one of {list(_SEVERITIES)}",
            options=list(_SEVERITIES),
        )
    decidability = raw.get("decidability") or "judgment"
    if decidability not in _DECIDABILITY:
        raise BadInput(
            f"decidability={decidability!r} must be one of {list(_DECIDABILITY)}",
            options=list(_DECIDABILITY),
        )
    return {
        "name": name,
        "phase": (str(raw["phase"]).strip() if raw.get("phase") else None),
        "severity": severity,
        "decidability": decidability,
        "prevents": str(prevents).strip(),
        "applies": (str(raw["applies"]).strip() if raw.get("applies") else None),
        "body": (str(raw["body"]).strip() if raw.get("body") else None),
    }
