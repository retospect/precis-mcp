"""precis.handlers.quest.QuestHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "quest"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Quest(Plugin):
    """Perpetual strivings that pull work, evidence and exploration into their service."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['considerations', 'dossier', 'frontier', 'gaps', 'kinetics-summary', 'leaderboard', 'links', 'literature', 'log', 'logbook', 'measures', 'pourbaix', 'results', 'series', 'served', 'tick-dryrun', 'tree']
        view: str | None = None,
        q: str | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
        since: str | int | None = None,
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
        tag_prefixes: str | None = None,
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        max_bytes: int | str | None = None,
        axis: str | None = None,
        budget: int | None = None,
        class_: str | None = None,
        columns: list[str] | None = None,
        format: str | None = None,
        has_fulltext: bool | None = None,
        kinds: str | None = None,
        offset: int | None = None,
        page_size: int | None = None,
        args_q: str | None = None,
        seed: int | None = None,
        signal: str | None = None,
        sort: str | list[str | list[str]] | None = None,
        top_frac: int | float | None = None,
        trials: int | None = None,
        trusted: bool | None = None,
        until: str | None = None,
        where: dict[str, Any] | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a quest, its logbook, serving graph, candidate tables, gaps or exploration health.

        A bare read is the statement plus a short logbook tail; table and ledger views need one quest id.

        Args:
            id: The quest handle or number, a batch list, or a list shorthand: "/active",
                "/dormant", "/abandoned", "/recent", "/gaps" or "/roots", e.g. "qu7".
            view: The read shape: "tree", "gaps", "synthesis", "dossier", "frontier", "leaderboard", "results", "series", "measures", "logbook", "literature", "pourbaix", "status", "rubric", "served", "meta", "replay", "kinetics-summary", "considerations", "tick-dryrun", or generic "links", "log" and "raw", e.g. "status".
            q: Find this text inside the quest rather than reading it whole, e.g. "subsurface hydrogen".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            rel: With view "links", only this relation, e.g. "serves".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "in".
            since: With "logbook" or "literature", start the window at this ISO date or relative span; with generic diff it is the comparison point, e.g. "7d".
            closed_since: On a closure list view, only closures after this ISO date or time, e.g. "2026-11-20".
            closed_until: On a closure list view, only closures before this ISO date or time, e.g. "2026-12-01".
            meta_key: With view "raw", show only this one meta field in full, e.g. "rubric_objectives".
            depth: With view "dependants", how many dependency steps to walk, e.g. 2.
            limit: Page size for a logbook, considerations history, dependants or candidate-table lens, e.g. 50.
            cursor: Continue a candidate table or generic paged walk with this token, e.g. "20.ab12cd".
            reason: With view "links" or id "/links", "missing" lists links whose reason is absent, e.g. "missing".
            relation: In the missing-link reasons read, only this relation, e.g. "serves".
            src_kind: In the missing-link reasons read, only links starting at this kind, e.g. "todo".
            dst_kind: In the missing-link reasons read, only links ending at this kind, e.g. "quest".
            include_structural: In the missing-link reasons read, include structural and system provenance links.
            count: In the missing-link reasons read, return only the number.
            space: In the missing-link reasons read, only refs tagged with this SPACE value, e.g. "repo-dev".
            under: In the missing-link reasons read, only refs in this subtree, root included, e.g. "qu7".
            endpoint: In the missing-link reasons read, which end kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: On a batch list, comma-separated tag axes to show as chips, e.g. "STATUS,PRIO".
            event_id: With a single-ref view "log", read this event in full, e.g. 1204.
            payload_offset: With event_id, the character offset into the event payload, e.g. 4000.
            max_bytes: On a batch read, the byte bound after which the answer pages, e.g. 65536.
            axis: With view "frontier", expand one measure into trusted or untrusted candidate handles, e.g. "barrier".
            budget: Token budget for "results", "series" or "tick-dryrun", as a positive integer, e.g. 2500.
            class_: On "results", an equality shorthand such as trusted=yes or engine=0.50.0; on frontier axis handles, "trusted" or "untrusted", e.g. "trusted=yes".
            columns: On results, leaderboard or frontier, only these table columns, e.g. ["handle", "engine"].
            format: With view "results", "toon" (default) or the fixed-width "text" copy, e.g. "text".
            has_fulltext: With view "served", true keeps only refs whose body chunks are held; false keeps those without.
            kinds: With view "literature", either "paper" or "finding"; omitted means both, e.g. "paper".
            offset: Row offset for view "literature" or the considerations history, e.g. 100.
            page_size: Accepted in quest arguments, but no quest read currently uses it; use limit or offset for paging, e.g. 20.
            args_q: With view "logbook", rank entries matching this text instead of showing newest-first, e.g. "trusted anchor".
            seed: With view "replay", seed of the random baseline, a non-negative integer, e.g. 1.
            signal: With view "logbook", only entries whose meta carries this signal, e.g. "lit-search".
            sort: On candidate tables, a measure key such as "barrier" or a table-column sort such as "-energy", e.g. "barrier".
            top_frac: With view "replay", the top fraction benchmarked, in (0, 1], e.g. 0.05.
            trials: With view "replay", random-baseline trials, a non-negative integer, e.g. 200.
            trusted: On results, leaderboard or frontier, keep only candidates with an affirmative trust verdict.
            until: With "logbook" or "literature", end the window before this ISO date or relative span, e.g. "2026-12-01".
            where: On candidate tables, filters by column as value, list or inclusive min/max range, e.g. {"band": "provisional"}.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the quest neighbourhood at this eye-ladder rung instead of the page, e.g. "fisheye+1hop".

        Returns:
            The quest digest or requested view. Candidate tables page through a cursor footer; the logbook's
            next line names the older page.

        Example:
            get {"path": "quest/get", "id": "qu7", "view": "status"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['roots']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        scope: str | int | None = None,
        within: str | int | None = None,
        chunk_scope: str | None = None,
        sort: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        roots: bool | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_speculative: bool | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        project: str | None = None,
        tag_prefixes: str | None = None,
        offset: int | str | None = None,
        comments: int | str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        uncited: str | None = None,
        cited: str | None = None,
        novel_for: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search quest statements, or rank entries inside one quest's logbook.

        `scope` or `within` pins one quest, needs `q`, and refuses every filter that selects quests;
        view "roots" draws the serves DAG from its roots.

        Args:
            view: "index" or "list" gives compact rows, "ids" bare handles, "count" totals, and "roots" the top-level striving forest, e.g. "roots".
            q: Plain words matched against quest statements, or logbook entries when scoped, e.g. "subsurface hydrogen co-doping".
            mode: Retrieval mode: hybrid, lexical-only, semantic-only, or exact verbatim text.
            scope: The one quest whose logbook entries are searched, as qu<N>, a logbook handle or number, e.g. "qu7".
            within: Alias for scope; if both are passed they must agree, e.g. "qu7".
            chunk_scope: Normally "title" or "body"; a quest handle here is also treated as that quest's logbook scope, e.g. "qu7".
            sort: Scoped searches take "relevance" or "recency"; queryless browse can use an accepted browse sort, e.g. "recency".
            page_size: How many results on one page, up to 100, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            exclude_ref_ids: Refs to leave out of the results, by number, e.g. [12, 13].
            include_ref_ids: Only these refs may appear in the results, by number, e.g. [12, 13].
            roots: True selects the same corpus-wide forest as view "roots".
            status: Only quests with this STATUS value: active, dormant or abandoned, e.g. "active".
            tags: Require these tags, each plain or AXIS:value, e.g. ["STATUS:active"].
            link: Only quests linked to this exact ref, as a handle or kind:id, e.g. "todo:42".
            group_by: With view "count", count by state, meta.<key> or tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.cost".
            since: Only quests created after this date or relative span in a queryless listing, e.g. "2026-11-01".
            until: Only quests created before this date or relative span in a queryless listing, e.g. "2026-12-01".
            closed_since: Only quests closed after this date or time in a closure listing, e.g. "2026-11-20".
            closed_until: Only quests closed before this date or time in a closure listing, e.g. "2026-12-01".
            semantic_exclude_ref_ids: Refs to leave out of the meaning-based part of the search, by number, e.g. [12, 13].
            include_speculative: Also search text marked speculative.
            id_min: Only refs whose number is at least this, e.g. 1000.
            id_max: Only refs whose number is at most this, e.g. 2000.
            project: Not a quest filter; passing it is refused because only gripe has a project axis, e.g. "mcpd".
            tag_prefixes: Comma-separated tag axes to show as chips on rows, e.g. "STATUS,PRIO".
            offset: Not a quest paging control; passing it is refused outside gripe exports, e.g. 0.
            comments: Not a quest field; passing it is refused outside gripe exports, e.g. 5.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            uncited: Leave out sources this draft already cites, by draft handle, e.g. "dr12".
            cited: Only sources this draft already cites, by draft handle, e.g. "dr12".
            novel_for: Leave out sources judged not useful for this memory or question, by handle, e.g. "me12".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Ranked quest rows, ql-entry handles in a scoped logbook search, or the roots forest/count view.

        Example:
            search {"q": "nitric oxide ammonia catalyst", "t": "quest"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        entry: str | None = None,
        by: str | None = None,
        cost: float | None = None,
        prio: int | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a quest, or append one dated entry to an existing quest's logbook.

        Creation omits id; appending uses id plus text, with entry/by/cost classifying the ledger row.

        Args:
            id: Omit to create; pass the quest to append a logbook entry, e.g. "qu7".
            mode: Not accepted on quest put; lifecycle changes use edit pause/resume or tag, e.g. "replace".
            text: The striving statement on create, or the logbook entry text on append, e.g. "A NO-to-NH3 catalyst with no external energy". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags on creation, such as STATUS:dormant or PRIO:high; not accepted when appending, e.g. ["STATUS:active"].
            untags: Not accepted on quest put; remove tags with tag, e.g. ["STATUS:dormant"].
            link: A ref to link atomically with the create or append, as a handle or kind:id, e.g. "fi42".
            unlink: A link to remove atomically with the append, as a handle or kind:id, e.g. "fi41".
            rel: Relation for the accompanying link or unlink, e.g. "serves".
            entry: Only when appending. Logbook entry type, default note: note, observation,
                hypothesis, result, decision, dead-end, milestone, reflection or cost,
                e.g. "milestone".
            by: Only when appending. Logbook author, default human: human, agent, dream or
                system, e.g. "agent".
            cost: Only when appending. Spend recorded by this entry, feeding the quest tote,
                e.g. 1.5.
            prio: Creation priority from 1 (hottest) to 10 (coldest); not accepted when appending, e.g. 3.
            idem_key: Caller key that makes a blind retry return the first quest or logbook entry,
                e.g. "catalyst-quest-2026-12".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new quest id and status, or the logbook entry's linkable block handle.

        Example:
            create {"path": "quest/put", "text": "A NO-to-NH3 catalyst with no external energy", "prio": 3}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "pause", "resume", "trust"] | None = None,
        text: str | dict[str, str] | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite a quest statement, patch allowlisted quest meta, or pause/resume the quest.

        Pause and resume take only id; meta patching may be done without rewriting the statement.

        Args:
            id: The quest to change, e.g. "qu7".
            mode: "replace" rewrites text; "pause" parks the quest and its strategic roots; "resume" reverses a quest pause. "trust" records a trust act (see trust) instead of an edit.
            text: Replacement founding striving statement, e.g. "A NO-to-NH3 catalyst with no external energy". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            meta: Patch-merged into the quest's meta; only allowlisted keys (compute_lane,
                quest_type, lit_lane, lit_gate, quest_body, rubric_objectives, demand, supply,
                operating_conditions, environment_space, reaction_config and a few budget
                keys) are accepted, any other key is refused, e.g. {"compute_lane": "off"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the rewrite or meta keys patched, or which strategic roots pause/resume touched.

        Example:
            create {"path": "quest/edit", "id": "qu7", "meta": {"compute_lane": "off"}}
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
        writer: dict[str, str] | None = None,
    ) -> str:
        """Retire a quest while preserving its record and audit trail.

        Prefer STATUS:abandoned when the striving should remain visible as renounced rather than retired.

        Args:
            id: The quest to retire, e.g. "qu7".
            reason: Why it is retired, kept with the change, e.g. "duplicate of qu12".
            dry_run: Show what retirement would do and change nothing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retirement plan or acknowledgement, including dependent work warnings.

        Example:
            destroy {"path": "quest/delete", "id": "qu7", "reason": "duplicate of qu12", "dry_run": true}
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
        prio: int | None = None,
        reason: str | None = None,
    ) -> str:
        """Add or remove quest tags, or set the striving priority.

        Quest STATUS is only active, dormant or abandoned; done is rejected because a quest never completes.

        Args:
            id: The quest to change, e.g. "qu7".
            add: Tags to add, including STATUS:active/dormant/abandoned or a PRIO tag, e.g. ["STATUS:dormant"].
            remove: Tags to remove; a PRIO tag here clears the priority column, e.g. ["STATUS:dormant"].
            prio: Set priority directly from 1 (hottest) to 10 (coldest), winning over a PRIO tag, e.g. 3.
            reason: Why the tag change is made, kept with the change, e.g. "pause while the lane is down".

        Returns:
            The tags or priority changed on the quest.

        Example:
            create {"path": "quest/tag", "id": "qu7", "prio": 3}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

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
        """Link a quest to work or evidence in its service, or remove a link.

        A `serves` edge points from the serving ref to the quest; quest links also carry consideration metadata.

        Args:
            id: The quest at one end of the edge, e.g. "qu7".
            mode: "add" creates the link (the default); "remove" deletes it.
            target: The other ref, as a handle or kind:id, e.g. "todo:42".
            rel: The relation, commonly "serves", "served-by", "part-of" or "considered", e.g. "serves".
            meta: Edge metadata; a considered verdict carries verdict, reason and depth, e.g. {"verdict": "useful", "reason": "directly measures the barrier", "depth": "fulltext"}.
            reason: Reason stored on the edge, folded into meta, e.g. "project directly serves the quest".

        Returns:
            Confirmation of the edge added, reused or removed.

        Example:
            create {"path": "quest/link", "id": "qu7", "target": "todo:42", "rel": "served-by"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
