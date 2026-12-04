"""precis.handlers.finding.FindingHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "finding"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class FindingKind(Plugin):
    """Citation chases and evidence-backed claim hubs."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['fisheye+1hop', 'merge-plan', 'mint-preflight', 'nanopub', 'publish-preflight', 'titles']
        view: str | None = None,
        q: str | None = None,
        payload: dict[str, Any] | None = None,
        loser: str | int | None = None,
        page: int | None = None,
        page_size: int | None = None,
        since: str | int | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        meta_key: str | None = None,
        depth: int | str | None = None,
        limit: int | str | None = None,
        cursor: str | None = None,
        reason: str | None = None,
        relation: str | None = None,
        src_kind: str | None = None,
        dst_kind: str | None = None,
        include_structural: bool | None = None,
        count: bool | None = None,
        space: str | None = None,
        under: str | int | None = None,
        endpoint: str | None = None,
        tag_prefixes: Any | None = None,
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one finding or claim hub, or a batch, list, log, evidence or graph view.

        Use the finding handle (`fi42`), number, or publication placeholder; many views need one id.

        Args:
            id: The finding to read; a batch list reads several, e.g. "fi42".
            view: The read shape, e.g. "evidence"; also "links", "log", "raw", "history", "diff", "titles", "judgments", "nanopub", "mint-preflight", "publish-preflight", "similar" or "merge-plan". Hub views need one id.
            q: Find this text inside one finding instead of reading it whole, e.g. "gate oxide".
            payload: With view "mint-preflight", the candidate claim payload to gate, e.g. {"title": "A claim"}.
            loser: With view "merge-plan", the duplicate hub that would retire; id is the surviving hub, e.g. "fi43".
            page: With view "judgments", which page of the judgment history, counting from 1, e.g. 2.
            page_size: With view "judgments", how many rows on one page, e.g. 25.
            since: With view "diff", the content hash or revision point to compare from, e.g. "9f3a2c".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            rel: With view "links", only this relation, e.g. "derived-from".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            closed_since: Refused on finding, which has no closing status; omit it, e.g. "2026-11-20".
            closed_until: Refused on finding, which has no closing status; omit it, e.g. "2026-12-01".
            meta_key: With view "raw", show only this one meta field in full, e.g. "scope".
            depth: With view "dependants", how many dependency steps to walk, e.g. 2.
            limit: With view "dependants" or a missing-link reasons read, how many rows at most, e.g. 20.
            cursor: Continue a paged dependants or missing-link read with this token, e.g. "20.ab12cd".
            reason: With view "links" or id "/links", the value "missing" lists links whose reason is absent, e.g. "missing".
            relation: In the missing-link reasons read, only this relation, e.g. "supports".
            src_kind: In the missing-link reasons read, only links starting at this kind, e.g. "finding".
            dst_kind: In the missing-link reasons read, only links ending at this kind, e.g. "paper".
            include_structural: In the missing-link reasons read, include structural and system provenance links.
            count: In the missing-link reasons read, return only the number.
            space: In the missing-link reasons read, only refs tagged with this SPACE value, e.g. "repo-dev".
            under: In the missing-link reasons read, only refs in this subtree, root included, e.g. "qu7".
            endpoint: In the missing-link reasons read, which end kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: On a batch list, comma-separated tag axes to show as chips, e.g. "thread,fix".
            event_id: With a single-ref view "log", read this event in full, e.g. 1204.
            payload_offset: With event_id, the character offset into the event payload, e.g. 4000.
            max_bytes: On a batch read, the byte bound after which the answer pages, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the finding's neighbourhood at this eye-ladder rung instead of the page, e.g. "fisheye+1hop".

        Returns:
            The finding's claim, scope, source chain, status and publication token, or the requested view.

        Example:
            get {"path": "finding/get", "id": "fi42"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['index']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        status: str | None = None,
        trust: str | None = None,
        tags: list[str] | None = None,
        page_size: int | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search findings and claim hubs by claim text, lifecycle, trust or tags.

        Without `status`, results are established findings plus claim hubs.

        Args:
            view: "index" gives one compact line per hit; "count" gives totals and facets, e.g. "index".
            q: Plain words matched against titles and claim text, e.g. "amine CO2 capacity".
            mode: Retrieval mode: hybrid, lexical-only, semantic-only, or exact verbatim text.
            status: One chase status, such as "staged", "tracing", "established" or "refuted", an exact
                filter that leaves out claim hubs; "*" for all needs q or tags, e.g. "established".
            trust: Keep claims at this point on the trust axis: "signed", "verified", "disputed" or "any"; the page
                can come back short, and view "count" refuses it, e.g. "verified".
            tags: Require these tags, each plain or AXIS:value, e.g. ["TAPROOT:claim"].
            page_size: How many results at most, default 10, e.g. 20.
            group_by: With view "count", count by state, meta.<key> or tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.cost".
            since: With view "count", only findings created after this date or relative span, e.g. "2026-11-01".
            until: With view "count", only findings created before this date or relative span, e.g. "2026-12-01".
            id_min: Only refs whose number is at least this, e.g. 1000.
            id_max: Only refs whose number is at most this, e.g. 2000.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Ranked rows with id, title, setup and primary source; claim hubs also show publish state,
            support and flags. The count view returns totals rather than rows.

        Example:
            search {"q": "amine CO2 capacity", "t": "finding"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["directed_mint"] | None = None,
        title: str | None = None,
        body: str | None = None,
        scope: dict[str, Any] | None = None,
        cited_in: str | None = None,
        supporters: list[dict[str, Any]] | None = None,
        dedup: bool | str | None = None,
        wants: list[dict[str, Any]] | None = None,
        provenance: str | None = None,
        hypothesis: bool | None = None,
        motivation: str | None = None,
        testable_by: str | None = None,
        motivated_by: list[str] | None = None,
        llm_models: list[str] | None = None,
        from_memory: str | None = None,
        meta: dict[str, Any] | None = None,
        parent_id: int | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        rel: str | None = None,
        untags: list[str] | None = None,
        unlink: str | None = None,
        text: str | dict[str, str] | None = None,
        dry_run: bool | str | None = None,
        proposed: str | None = None,
        source_handle: str | None = None,
        demand: str | None = None,
        apply: bool | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a chase finding, acquisition request, claim hub or directed-mint preview.

        Choose exactly one evidence mode: `cited_in`, `wants` plus `provenance`, `supporters`, or hypothesis.

        Args:
            id: Must be omitted for a create; an existing finding is changed with edit, tag or link, e.g. "fi42".
            mode: "directed_mint" qualifies `proposed` against `source_handle` and previews placement
                unless apply is true; give only those, demand and apply with it.
            title: The claim sentence or short claim title, one line, e.g. "Gate bias of 2.4 kV for 30 s on Si/SiO2".
            body: The claim and setup as prose; required for ordinary chase findings, e.g. "Device prep: 2.4 kV applied across the 50 nm gate oxide for 30 s.".
            scope: Structured setup used for filtering and duplicate detection, e.g. {"electrode": "Cu", "ambient": "N2"}.
            cited_in: The corpus chunk or source handle where the claim was read; in staged draft mode an HTTPS URL or web handle, e.g. "pc42".
            supporters: Evidence rows for a claim hub, each naming a paper and usually a passage, e.g. [{"paper": "pa5", "source_handle": "pc293"}].
            dedup: Hub mode only: false skips deduplication; "force" mints despite a match; "attach:fi<N>" attaches supporters to that hub, e.g. "attach:fi42".
            wants: Paper descriptors for acquisition mode, each with doi, arxiv, or title plus url, e.g. [{"doi": "10.1234/xyz"}].
            provenance: The ref or chunk where this ungrounded claim came from, required with wants, e.g. "pc17".
            hypothesis: Mint a conjecture rather than a grounded finding; combine with motivation, testable_by, motivated_by and llm_models.
            motivation: Why the hypothesis is plausible or worth testing, e.g. "Two independent pathways imply the same intermediate.".
            testable_by: The observation or experiment that could falsify the hypothesis, e.g. "Measure isotope substitution at 300 K.".
            motivated_by: At least two independent source handles motivating a hypothesis, e.g. ["pc293", "st123"].
            llm_models: Model ids that authored a hypothesis, e.g. ["claude-sonnet-4-5"].
            from_memory: The memory or quest whose reasoning scope should carry a dedup-converge observation, e.g. "me123".
            meta: Extra JSON fields; machine writers use model, prompt_version, run_id and why, e.g. {"model": "claude-sonnet-4-5", "why": "literature sweep"}.
            parent_id: Numeric parent ref for this finding; omit to use the ambient task when there is one, e.g. 12345.
            tags: Tags for the new finding, each plain or AXIS:value; STATUS:established is refused,
                and STATUS:staged needs an HTTPS cited_in and no other evidence mode, e.g. ["TAPROOT:claim"].
            link: An extra target to link the new finding to, as a handle or kind:id, e.g. "qu7".
            rel: Relation for that extra link, e.g. "serves".
            untags: Not accepted when creating a finding, e.g. ["STATUS:open"].
            unlink: Not accepted when creating a finding, e.g. "qu7".
            text: Alias for body, e.g. "Device prep: 2.4 kV applied for 30 s.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            dry_run: List the nearest existing findings to title and body and write nothing, e.g. true.
            proposed: With mode "directed_mint", the claim sentence to qualify, e.g. "Subsurface hydrogen lowers NO dissociation on Pd(111).".
            source_handle: With mode "directed_mint", the live evidence passage handle, e.g. "pc293".
            demand: With mode "directed_mint", the requesting task or authoring need, e.g. "td123".
            apply: With mode "directed_mint", apply the reviewed placement instead of only previewing it.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created or reused finding id, publication placeholder, initial status and frontier; directed mint
            returns a qualification and placement report.

        Example:
            create {"path": "finding/put", "title": "Gate bias of 2.4 kV for 30 s on Si/SiO2", "body": "Device prep: 2.4 kV applied across the 50 nm gate oxide for 30 s.", "cited_in": "pc42"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "find-replace", "trust"] | None = None,
        find: str | None = None,
        text: str | dict[str, str] | None = None,
        before: str | None = None,
        after: str | None = None,
        where: str | None = None,
        match: str | None = None,
        nth: int | None = None,
        pick_candidate: str | int | None = None,
        title: str | None = None,
        unacquirable_note: str | None = None,
        unacquirable_mode: str | None = None,
        testable_by: str | None = None,
        motivation: str | None = None,
        reason: str | None = None,
        reopen: bool | None = None,
        supersede: bool | None = None,
        meta: dict[str, Any] | None = None,
        dry_run: bool | str | None = None,
        refine: str | None = None,
        merge_into: str | int | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit claim prose or perform one mutually exclusive finding operation.

        Pass one operation per call, except hypothesis sharpening fields may combine and scope may combine with title.

        Args:
            id: The finding or claim hub; a list applies the same edit to each, except merge_into, e.g. "fi42".
            mode: "replace" rewrites the whole body; "find-replace" (the default) rewrites anchored text.
                Body edits are for plain findings; a claim hub is retitled with title. "trust" records a trust act (see trust) instead of an edit.
            find: The body text to find; it must be unique unless match says otherwise, e.g. "overreaching clause".
            text: Replacement body text, e.g. "the measured configuration tolerated 2.4 kV for 30 s". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            before: Anchor text before which the match must occur, e.g. "Device prep:".
            after: Anchor text after which the match must occur, e.g. "N2 ambient".
            where: Put replacement text "before" or "after" the matched text rather than overwriting it, e.g. "after".
            match: Which occurrence to act on: "unique", "first", "all" or "nth", e.g. "first".
            nth: With match "nth", which occurrence, counting from 1, e.g. 2.
            pick_candidate: Resolve a multi-candidate chase by cite key or ref id; "self" closes a dead chain at its held paper, e.g. "miller23a".
            title: Retitle a claim hub in place; not for a plain chase finding, e.g. "Subsurface hydrogen lowers NO dissociation on Pd(111).".
            unacquirable_note: Claim-level note explaining why an unobtainable source is still cited, e.g. "print-only 1962 monograph".
            unacquirable_mode: Trust override for that note: "abstract" or "vouched", e.g. "abstract".
            testable_by: Replacement falsification terms for an unsigned hypothesis, e.g. "Measure isotope substitution at 300 K.".
            motivation: Replacement motivation for an unsigned hypothesis, e.g. "Two independent pathways imply the intermediate.".
            reason: Audit reason required for candidate self-close, reopen, supersede and hub merge, e.g. "same claim, minted twice".
            reopen: Return a reviewed or signed publication to candidate; needs reason, no dry_run.
            supersede: Stage a successor for an anchored unpublished row; needs reason, no dry_run.
            meta: With a hub identity edit, {"scope": {...}} replaces scope; with title it may also carry string writer fields, e.g. {"scope": {"system": "aqueous"}}.
            dry_run: Preview the diff or plan and write nothing, e.g. true.
            refine: Only "now"; synchronously rerun the evidence-refine pass on one claim hub, e.g. "now".
            merge_into: The surviving claim hub when merging id, the duplicate, away; both must be
                candidates and nothing else is passed except reason and dry_run, e.g. "fi41".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edit acknowledgement, a preview when dry_run is set, or the operation's merge/refine report.

        Example:
            create {"path": "finding/edit", "id": "fi42", "mode": "replace", "text": "Device prep: 2.4 kV was applied across the 50 nm gate oxide for 30 s."}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        dry_run: bool | None = None,
        superseded_by: str | None = None,
        force: bool | None = None,
        retire_published: bool | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Retire a finding or claim hub, preserving an audit trail.

        A hub beyond candidate state needs the published-retirement procedure, not force.

        Args:
            id: The finding to retire, e.g. "fi42".
            reason: Why it is retired, kept with the retirement, e.g. "duplicate of fi41".
            dry_run: Show what retirement would do and change nothing.
            superseded_by: The replacement ref a later reader should follow, e.g. "fi41".
            force: Retire although live prose mentions block it and no successor is named.
            retire_published: Run the recorded retirement procedure for a hub past candidate state.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retirement plan or acknowledgement, including what still depends on the finding.

        Example:
            destroy {"path": "finding/delete", "id": "fi42", "reason": "duplicate of fi41", "dry_run": true}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        reason: str | None = None,
    ) -> str:
        """Add or remove tags on one finding or a batch.

        STATUS:established is refused (the chase worker sets it); STATUS:staged needs a URL-cited put.

        Args:
            id: The finding or list of findings to change, e.g. "fi42".
            add: Tags to add, e.g. ["reviewed-by:reto"].
            remove: Tags to remove, e.g. ["reviewed-by:reto"].
            reason: Why the tag change is made, kept with the change, e.g. "manual triage".

        Returns:
            How many tags were added and removed for each finding.

        Example:
            create {"path": "finding/tag", "id": "fi42", "add": ["reviewed-by:reto"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        note: str | None = None,
    ) -> str:
        """Link a finding to evidence, another claim or any other ref, or remove a link.

        Claim-hub evidence edges route through admission checks; one source finding per call.

        Args:
            id: The source finding or claim hub, e.g. "fi42".
            mode: "add" creates the link (the default); "remove" deletes it.
            target: The target handle or kind:id: a paper or paper chunk for evidence, a claim hub for
                "refines" or "explains", e.g. "pc293".
            rel: The relation, such as "establishes", "corroborates", "disputes", "refines" or "explains";
                "contradicts" is refused, use "disputes", e.g. "establishes".
            meta: Edge metadata, including evidence pins or machine-writer model, prompt_version, run_id and why, e.g. {"evidence": ["pc293"], "why": "passage states the claim"}.
            reason: Reason stored on the edge, e.g. "passage states the claim".
            note: Alias for reason; if both are passed they must agree; refused on remove, e.g. "passage states the claim".

        Returns:
            Confirmation of the evidence or graph edge added, reused or removed.

        Example:
            create {"path": "finding/link", "id": "fi42", "target": "pc293", "rel": "establishes"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
