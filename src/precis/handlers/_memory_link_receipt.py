"""Net link effects from the mention synchronizer, scoped to one edit call.

The sync hands this collector the links returned by successful additions;
an edit never removes a generated mention edge. When the rewritten text
drops the last mention of a handle, the edge stays and the receipt hints
at it — naming the handles and the explicit ``link(..., mode='remove')``
call that drops each — because removing a link is always an explicit
step, never a side effect of rewording (gr826807, Reto's ruling). The
hint fires only for a mention *this* edit removed: the sync compares the
pre-edit prose (``previous_text``) with the rewritten text, so a later
unrelated edit does not re-report an edge an earlier edit already kept,
and a retired target is reported only when its handle leaves the text. A caller that cannot
supply the pre-edit prose (a post-commit reconcile) keeps the edges
silently — the keep is the ruling, the hint is the courtesy. Preview
uses the same selection and resolver, without minting parts, queuing jobs
or writing links. Retained mention edges keep their row (and its
``asserted_fingerprint``) — an edge the rewritten text still names is not
a graph change, not even a remove+re-add the receipt could hide. The sync
also flags explicit handle mentions that resolve to nothing live (a
``[meN]`` bracket naming a not-yet-existing node) into its notices, so
the write-time ack names the dead handle instead of letting a later mint
under the same number leave the stale bracket pointing at the wrong node
(gr570723). A handle written bare in prose (``me5`` without brackets) is
the same mention — it links the same and warns the same (gr702966); the
notice says "written bare" so the ack echoes the form the author actually
typed.
Context-local collection keeps handler instances safe for concurrent requests;
a retry replaces its prior attempt's collector. Rendering lives here so memory
authoring lanes need only a decorator and a preview hook in the handler.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.utils import handle_registry, mentions

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store
    from precis.store.types import Link
    from precis.utils.mentions import LinkTarget


def unresolved_notices(store: Store, text: str, *, dry_run: bool = False) -> list[str]:
    notices: list[str] = []
    # Surface dead handles at write time (gr570723): a bracketed
    # ``[meN]`` or bare ``meN`` (gr702966) that never existed mints no
    # edge and used to pass silently, so a later mint under the same
    # number would leave the stale mention pointing at the wrong node.
    verb = "would be" if dry_run else "was"
    for token, bracketed in mentions.unresolved_handle_mentions(store, text):
        written = f"[{token}]" if bracketed else f"{token} written bare"
        notice = (
            f"Mention {written} does not resolve to a live ref; no "
            f"mention edge {verb} created for it. Fix the handle or "
            "create the target, then edit to re-link."
        )
        if notice not in notices:
            notices.append(notice)
    return notices


@dataclass(frozen=True)
class Edge:
    src: int
    dst: int
    pos: int | None
    relation: str
    meta: dict[str, Any]

    @property
    def key(self) -> tuple[int, int, int | None, str]:
        return self.src, self.dst, self.pos, self.relation

    @classmethod
    def from_link(cls, link: Link) -> Edge:
        return cls(
            link.src_ref_id,
            link.dst_ref_id,
            link.dst_ord,
            link.relation,
            link.meta,
        )


def mention_edge_handle(refs: dict[int, Any], link: Link) -> str:
    """The handle a keep-hint names for one kept generated edge.

    ``refs`` maps every ``link.dst_ref_id`` to its fetched ref (retired
    rows included). A chunk-pinned edge names a chunk handle or a
    kind-qualified ordinal so the hinted unlink can resolve it.
    """
    dst = refs[link.dst_ref_id]
    handle = handle_registry.try_format(dst.kind, dst.id) or (
        f"{dst.kind}:{dst.public_id}"
    )
    if link.dst_ord is not None:
        chunk_handle = handle_registry.try_format(
            dst.kind, link.dst_chunk_id, chunk=True
        )
        handle = chunk_handle or f"{dst.kind}:{dst.public_id}~{link.dst_ord}"
    return handle


_COLLECT: ContextVar[dict[int, MentionSync] | None] = ContextVar(
    "memory_edit_link_effects", default=None
)


class MentionSync:
    """One sync attempt's selected links and successful net effects."""

    def __init__(
        self,
        store: Store,
        ref_id: int,
        *,
        replace_links: bool,
        previous_text: str | None = None,
    ) -> None:
        self.store = store
        self.ref_id = ref_id
        self.dry_run = False
        self.collecting = _COLLECT.get() is not None
        self.notices: list[str] = []
        # The pre-edit prose, when the caller has it: the keep-hint fires
        # only for a mention this edit removed, so the sync compares the
        # old text's resolved targets with the rewritten text's. ``None``
        # (a post-commit reconcile never sees the old prose) keeps every
        # edge silently — the keep is the ruling, the hint the courtesy.
        self.previous_text = previous_text
        self._previous_named: set[tuple[int, int | None]] | None = None
        # Only ref-level outgoing sources are touched by the sync's add
        # calls. links_for may also return an inverse-relation row.
        links: list[Link] = (
            [
                link
                for link in store.links_for(
                    ref_id, direction="out", relation="related-to"
                )
                if link.src_ref_id == ref_id and link.src_ord is None
            ]
            if replace_links
            else []
        )
        self.before = {Edge.from_link(link).key: Edge.from_link(link) for link in links}
        self.after = dict(self.before)
        self.generated = [
            link
            for link in links
            if replace_links and (link.meta or {}).get("auto") == "mention"
        ]
        self.kept_unmentioned: list[Link] = []
        sink = _COLLECT.get()
        if sink is not None:
            sink[ref_id] = self

    def resolve(self, text: str) -> list[LinkTarget]:
        targets = mentions.resolve_link_targets(
            self.store, text, exclude_ref_id=self.ref_id
        )
        self.notices.extend(unresolved_notices(self.store, text, dry_run=self.dry_run))
        return targets

    def _named_by_previous(self) -> set[tuple[int, int | None]]:
        """Targets the pre-edit prose named, resolved lazily once.

        Include retired targets for comparison only. The add path still
        resolves live endpoints.
        """
        if self._previous_named is None:
            if self.previous_text is None:
                self._previous_named = set()
            else:
                targets = mentions.resolve_link_targets(
                    self.store,
                    self.previous_text,
                    exclude_ref_id=self.ref_id,
                    include_retired=True,
                )
                self._previous_named = {(t.dst_ref_id, t.dst_pos) for t in targets}
        return self._previous_named

    def unmentioned_kept(self, text: str, targets: Iterable[LinkTarget]) -> list[Link]:
        """Generated edges whose mention *this edit* removed; they stay.

        They stay (gr826807): dropping a link is an explicit
        ``link(mode='remove')`` step, never a side effect of rewording.
        The receipt names them so the author can drop them deliberately;
        a kept row also keeps its ``asserted_fingerprint`` — only a
        reviewed re-link may refresh that (gr568170). An edge qualifies
        only when the pre-edit prose named its target and the rewritten
        text does not — an edge an earlier edit already kept, or one
        whose retired target still sits in the text, earns no repeated
        hint.
        """
        named = {(t.dst_ref_id, t.dst_pos) for t in targets}
        dropped = [
            link
            for link in self.generated
            if (link.dst_ref_id, link.dst_ord) not in named
        ]
        if not dropped:
            return []
        previously = self._named_by_previous()
        if not previously.intersection(
            (link.dst_ref_id, link.dst_ord) for link in dropped
        ):
            return []
        named_with_retired = {
            (t.dst_ref_id, t.dst_pos)
            for t in mentions.resolve_link_targets(
                self.store, text, exclude_ref_id=self.ref_id, include_retired=True
            )
        }
        lost = previously - named_with_retired
        return [link for link in dropped if (link.dst_ref_id, link.dst_ord) in lost]

    def _kept_hint(self) -> str:
        """Name the edges kept although the edit removed their mentions."""
        kept = self.kept_unmentioned
        if not kept:
            return ""
        refs = self.store.fetch_refs_by_ids(
            sorted({self.ref_id, *(link.dst_ref_id for link in kept)}),
            include_deleted=True,
        )
        src = refs[self.ref_id]
        # The link door's id spelling differs per kind: a checklist door
        # addresses a definition by name, never by its graph ref's
        # numeric id (the ref title carries that name); a slug kind's
        # door resolves the slug, not the numeric id (a plan hint naming
        # the id fails its own removal call).
        src_id: int | str = src.id
        if src.kind == "checklist" and src.title:
            src_id = src.title
        elif src.slug:
            src_id = src.slug
        handles = [mention_edge_handle(refs, link) for link in kept]
        call = f"{render_verb('link', src.kind, id=src_id, target='<handle>', rel='related-to', mode='remove')}"
        if len(kept) == 1:
            subject, mention, pronoun = "this link", "a mention", "it"
        else:
            subject = f"these {len(kept)} links"
            mention, pronoun = "mentions", "them"
        if self.dry_run:
            verb = "comes" if len(kept) == 1 else "come"
            when = "this edit removes"
        else:
            verb, when = "came", "you just removed"
        return (
            f"{subject} {verb} from {mention} {when}: {', '.join(handles)}. "
            f"Keep {pronoun} (default) or drop {pronoun}: {call}"
        )

    def added(self, link: Link) -> None:
        edge = Edge.from_link(link)
        self.after[edge.key] = edge

    def apply(
        self,
        targets: list[LinkTarget],
        *,
        text: str,
        conn: Connection,
        skip_invalid: bool = False,
    ) -> None:
        """Add the mentions' missing edges; never remove one (gr826807)."""
        self.kept_unmentioned = self.unmentioned_kept(text, targets)
        # The hint precedes the add loop: a failed add aborts the strict
        # path, and the kept edges (and their hint) are still true.
        hint = self._kept_hint()
        if hint:
            self.notices.append(hint)
        for target in targets:
            try:
                with conn.transaction() if skip_invalid else nullcontext():
                    added = self.store.add_link(
                        src_ref_id=self.ref_id,
                        dst_ref_id=target.dst_ref_id,
                        dst_pos=target.dst_pos,
                        relation="related-to",
                        set_by="agent",
                        meta={"auto": "mention"},
                        preserve_fingerprint=True,
                        conn=conn,
                    )
            except (BadInput, NotFound) as exc:
                if not skip_invalid:
                    raise
                self.notices.append(f"Mention link skipped: {exc.cause}")
                continue
            if self.collecting:
                self.added(added)

    def preview(self, text: str) -> None:
        from precis.store._links_ops import (
            _machine_edge_admission,
            _machine_write_context,
            _resolve_chunk_id_for_link,
        )

        self.dry_run = True
        for lcsc in mentions.extract_part_lcscs(text):
            if self.store.part_ref_id(lcsc) is None:
                self.notices.append(
                    f"Mention preview: part:{lcsc} has no live ref; apply may mint "
                    "it and add a generated related-to edge."
                )
        targets = self.resolve(text)
        self.kept_unmentioned = self.unmentioned_kept(text, targets)
        for target in targets:
            machine_writer = _machine_write_context() is not None
            if target.dst_pos is not None or machine_writer:
                try:
                    with self.store.pool.connection() as conn:
                        chunk_id = _resolve_chunk_id_for_link(
                            conn, target.dst_ref_id, target.dst_pos
                        )
                        if machine_writer:
                            # For the sync's fixed related-to relation this
                            # admission is a pure refusal, never the explains
                            # routing branch that can write a claim edge.
                            _machine_edge_admission(
                                self.store,
                                conn,
                                relation="related-to",
                                src_ref_id=self.ref_id,
                                dst_ref_id=target.dst_ref_id,
                                src_chunk_id=None,
                                dst_chunk_id=chunk_id,
                                meta={"auto": "mention"},
                                set_by="agent",
                            )
                except BadInput as exc:
                    # The best-effort sync stops at the first failed add;
                    # earlier additions still reach its commit.
                    self.notices.append(f"Mention sync would stop: {exc.cause}")
                    break
            edge = Edge(
                self.ref_id,
                target.dst_ref_id,
                target.dst_pos,
                "related-to",
                {"auto": "mention"},
            )
            # add_link's conflict path leaves explicit provenance untouched.
            self.after.setdefault(edge.key, edge)
        hint = self._kept_hint()
        if hint:
            self.notices.append(hint)

    def notices_block(self) -> str:
        return "".join(f"\n\n{notice}" for notice in self.notices)

    def render(self) -> str:
        added = [v for k, v in self.after.items() if k not in self.before]
        notices = self.notices_block()
        if not added:
            return notices
        refs = self.store.fetch_refs_by_ids(
            sorted({e.src for e in added} | {e.dst for e in added}),
            include_deleted=True,
        )
        lines = ["", "", "Links:"]
        verb = "would add" if self.dry_run else "added"
        for edge in added:
            src = refs[edge.src]
            dst = refs[edge.dst]
            source = handle_registry.try_format(src.kind, src.id) or (
                f"{src.kind}:{src.public_id}"
            )
            target = handle_registry.try_format(dst.kind, dst.id) or (
                f"{dst.kind}:{dst.public_id}"
            )
            suffix = f"~{edge.pos}" if edge.pos is not None else ""
            origin = (
                "generated mention edge"
                if edge.meta.get("auto") == "mention"
                else "explicit/provenance edge"
            )
            lines.append(
                f"- {verb} {edge.relation} {source} -> {target}{suffix} ({origin})"
            )
        return "\n".join(lines) + notices


def preview_link_effects(
    store: Store, ref_id: int, text: str, *, previous_text: str | None = None
) -> None:
    """Resolve the sync's proposed links using read-only paths only."""
    MentionSync(store, ref_id, replace_links=True, previous_text=previous_text).preview(
        text
    )


def link_effect_receipt[**P](fn: Callable[P, Response]) -> Callable[P, Response]:
    """Append effects only after the edit has completed successfully."""

    @wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> Response:
        if _COLLECT.get() is not None:
            # Batch edits keep only each nested response's first line.
            # Collect into the outer call and render once after it succeeds.
            return fn(*args, **kwargs)
        effects: dict[int, MentionSync] = {}
        token = _COLLECT.set(effects)
        try:
            response = fn(*args, **kwargs)
            suffix = "".join(effect.render() for effect in effects.values())
            return (
                replace(response, body=response.body + suffix) if suffix else response
            )
        finally:
            _COLLECT.reset(token)

    return wrapped


def unresolved_mention_notice[**P](fn: Callable[P, Response]) -> Callable[P, Response]:
    """Append unresolved-handle notices to a create ack (gr570723).

    Sibling of :func:`link_effect_receipt` for the create path: the write
    already collects each ``MentionSync``'s notices while ``_COLLECT`` is
    set, but a create ack has never listed its mention edges and that
    stays so — only the notices render. No-op when nothing dangles, so
    ordinary creates are byte-identical to before.
    """

    @wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> Response:
        if _COLLECT.get() is not None:
            return fn(*args, **kwargs)
        effects: dict[int, MentionSync] = {}
        token = _COLLECT.set(effects)
        try:
            response = fn(*args, **kwargs)
            suffix = "".join(effect.notices_block() for effect in effects.values())
            return (
                replace(response, body=response.body + suffix) if suffix else response
            )
        finally:
            _COLLECT.reset(token)

    return wrapped
