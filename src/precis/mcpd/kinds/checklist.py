"""precis.handlers.checklist.ChecklistHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "checklist"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Checklist(Plugin):
    """Checklist."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['page', 'links'] accepted=[] skills=[]
        view: Literal["page", "links"] | None = None,
        target: str | int | None = None,
        fingerprint: str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """List checklists, read a definition, or read per-target check status.

        With target but no id, lists assignments applying to that target. links
        pages the definition's graph edges and does not combine with target.

        Args:
            id: Checklist name, e.g. "pcb-tapeout". Omit it to list checklists
                or, with target, the checklists applying to one target.
            view: page is the ordinary definition/status page; links pages the
                checklist definition's graph edges.
            target: Target as kind:id, kind:handle, or bare numeric ref id,
                e.g. "pcb:sensor-node" or "memory:me676794".
            fingerprint: With id and target, your own opaque fingerprint of the target,
                to detect change yourself, e.g. "sha256:abc123".
            rel: With view="links", only this relation, e.g. "derived-from".
            of_kind: With view="links", only linked refs of this kind, e.g. "memory".
            limit: Maximum link rows on one page, e.g. 20.
            cursor: Continuation token from the previous links page,
                e.g. "<cursor from the answer>".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the neighbourhood instead of the plain page, e.g. "fisheye".

        Returns:
            The checklist list, a definition table with item revisions and sources,
            assignment rows for a target, or a per-target gate summary and item
            statuses plus argument-thread notes. links returns ck ref edge rows.

        Example:
            get {"path": "checklist/get", "id": "pcb-tapeout", "target": "pcb:sensor-node"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        page_size: int | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Find checklists by name text.

        q is required.

        Args:
            q: Text matched against checklist names, e.g. "tapeout".
            page_size: Maximum matches returned, e.g. 20.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Matching checklist names and whether each is shipped or local.

        Example:
            search {"q": "tapeout", "t": "checklist"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        items: list[dict[str, Any]] | None = None,
        default_for: list[str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a local checklist with its initial item revisions.

        id is required and must be unused. Every item needs a prevents statement;
        omitting items creates an empty checklist.

        Args:
            id: New checklist name, e.g. "bench-fixture-preflight".
            items: Item objects. Each requires name and prevents; optional phase,
                severity blocking|advisory, decidability tool|judgment, applies,
                and body, e.g. [{"name": "probe-clearance", "phase": "layout", "severity": "advisory", "prevents": "a test point cannot be probed"}].
            default_for: Kind names this checklist applies to without explicit
                assignment, e.g. ["pcb"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Creation acknowledgement naming the checklist, local origin, item
            count and item names; mentions in item prose may create source links.

        Example:
            create {"path": "checklist/put", "id": "bench-fixture-preflight", "default_for": ["pcb"], "items": [{"name": "probe-clearance", "phase": "layout", "severity": "advisory", "prevents": "a test point is buried under a tall part and cannot be probed"}]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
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
        anchors: list[str] | str | None = None,
        checked_by: str | None = None,
        inputs: dict[str, Any] | None = None,
        consumed: str | None = None,
        name: str | None = None,
        note_kind: str | None = None,
        re: str | None = None,
        about: list[str] | str | None = None,
        origin: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Change items or assignments, record verdicts, or append argument notes.

        op selects the operation: add_item, retire_item, verdict, forget, add_note,
        remove_note, assign, or unassign. Shipped items cannot be changed, and an
        assignment that comes from a kind default cannot be removed.

        Args:
            id: Checklist name; a list repeats the same edit per checklist in one
                transaction, e.g. "pcb-tapeout".
            op: One of add_item, retire_item, verdict, forget, add_note,
                remove_note, assign, unassign, e.g. "verdict".
            item: Item name for item and verdict operations; optional narrowing on
                forget or note scope, e.g. "connector-mates-counterpart".
            target: Target as kind:id, kind:handle, or bare numeric ref id,
                required by verdict, forget, notes, assign and unassign, and optional
                on add_item to scope that item, e.g. "pcb:sensor-node".
            phase: Phase label for add_item or an item revision, e.g. "layout".
            severity: blocking or advisory; omitted on a revision keeps the current
                value, defaulting to advisory, e.g. "blocking".
            decidability: tool or judgment; omitted on a revision keeps the current
                value, defaulting to judgment, e.g. "judgment".
            prevents: Failure the item catches; required for a new item or when a
                revision would otherwise have none, e.g. "the battery lead plugs in reversed".
            applies: Hint saying when the item applies, used to justify n/a verdicts,
                e.g. "boards with a battery".
            body: Longer item text on add_item, or required note text on add_note,
                e.g. "Check connector, cable, and footprint orientation together.".
            verdict: pass, fail, n/a, waived, or not checkable for op="verdict",
                e.g. "pass". waived requires evidence.rationale; not checkable
                requires evidence.reason.
            evidence: Free-form verdict evidence and reasoning, e.g. {"reasoning": "J1 mates the PH cable in the BOM", "datasheet": "da123456"}.
            fingerprint: Opaque target fingerprint for targets other than pcb and memory,
                which compute their own; those other kinds refuse anchors,
                e.g. "sha256:abc123".
            anchors: Anchor name or list of target subobjects the verdict covers;
                omit for the whole target, e.g. ["J1", "J2"]. Memory targets take none.
            checked_by: Free-text checker attribution stored with the verdict,
                e.g. "agent".
            inputs: Input names and revisions the verdict consumed; a changed input
                later marks the verdict stale, e.g. {"margin:fixed-derating": 1}.
            consumed: Input name narrowing op="forget" to machine verdicts that
                consumed it, e.g. "margin:fixed-derating".
            name: Note name required by add_note and remove_note, e.g. "q-u3-vdda".
            note_kind: question, answer, or decision for add_note, e.g. "question".
            re: Name of the question a note answers or decides, e.g. "q-u3-vdda".
            about: Anchor or item name, or list of them, associated with a note;
                dangling names are reported at read time, e.g. ["U3", "VDDA"].
            origin: For op="verdict", "human" (the default) or "machine"; a machine
                verdict is disposable and forget removes it, e.g. "machine".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the checklist, item or note, revision where
            relevant, target, verdict and fingerprint scope; sync notices also name
            source links retained after prose changes.

        Example:
            create {"path": "checklist/edit", "id": "pcb-tapeout", "target": "pcb:sensor-node", "op": "verdict", "item": "connector-mates-counterpart", "verdict": "pass", "anchors": ["J1", "J2"], "evidence": {"reasoning": "J1 mates the PH cable in the BOM"}, "checked_by": "agent"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str:
        """Attach or remove provenance and reference edges on a checklist definition.

        The edge belongs to the definition, not to one target. The first added edge
        mints the checklist's ck handle when needed.

        Args:
            id: Checklist name, e.g. "automated-loop-design".
            mode: add creates the edge; remove detaches the matching edge.
            target: Target handle or kind:id spelling, e.g. "me711200".
            rel: Link relation slug; on remove it selects among edges to the same
                target, e.g. "derived-from".
            meta: Extra edge metadata as a JSON object, e.g. {"note": "source of the rule"}.
            reason: Why the link changes; merged into the edge metadata,
                e.g. "rule came from this memory".

        Returns:
            A link acknowledgement for the checklist name with counts of edges
            added or removed and any validation proposals.

        Example:
            create {"path": "checklist/link", "id": "automated-loop-design", "target": "me711200", "rel": "derived-from"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
