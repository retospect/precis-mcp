"""precis.handlers.llm.LlmHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "llm"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Llm(Plugin):
    """LLM catalog: one card per model, plus routing and account readouts."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['reviews', 'stats', 'tote']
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
        privacy: str | None = None,
        source: str | None = None,
        task_kind: str | None = None,
        tier: str | None = None,
        tools: bool | None = None,
        window_days: int | None = None,
        work_class: str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a model card, or one of the catalog's routing and account readouts.

        The id picks which: a model slug reads a card, "/preview" and the other slash
        ids read catalog views, "op:<source>" reads one op's call statistics.

        Args:
            id: A card as its model slug, numeric id, "llm:<int>" or lm<N> handle;
                "op:<source>" for one operation's call statistics (the source is the
                op's <pass>:<step> tag); "/accounts", "/pools", "/decisions",
                "/suitability", "/decide-modes", "/breaker", "/ops", "/placement",
                "/preview" or "/health" for a catalog readout; a bare operation source
                reads its stored route override, e.g. "claude-opus-5-5".
            view: "tote" rolls up one card's realized calls, cost and errors; "reviews"
                lists its typed evidence entries; "stats" is the only view an op: id
                takes; on one card the generic raw/full/meta/tags/log/history/diff/
                links/dependants/retired views also apply, e.g. "tote".
            q: Find matching passages inside one card, e.g. "quantization".
            of_kind: With view "links" on one card, only links to refs of this kind, e.g.
                "memory".
            rel: With view "links" on one card, only links of this relation, e.g.
                "related-to".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g.
                "out".
            since: With view "diff" on one card, the content hash to compare from, e.g.
                "9f4c2a".
            closed_since: Not meaningful for llm, which has no closure state; omit, e.g.
                "2026-11-20".
            closed_until: Not meaningful for llm, which has no closure state; omit, e.g.
                "2026-12-01".
            meta_key: With view "raw" on one card, show only this one meta field, whole,
                e.g. "offerings".
            depth: With view "dependants" on one card, how many link steps to walk, e.g.
                2.
            limit: With view "dependants" or the missing-reason queue, the maximum rows,
                e.g. 20.
            cursor: Continue a dependants or missing-reason page at the cursor its
                previous answer printed, e.g. "eyJvZmZzZXQiOjIwfQ".
            reason: In the missing-reason link queue, the reason state to filter by,
                e.g. "missing".
            relation: In the missing-reason link queue, only this relation, e.g.
                "part-of".
            src_kind: In the missing-reason link queue, only links from this kind, e.g.
                "memory".
            dst_kind: In the missing-reason link queue, only links to this kind, e.g.
                "finding".
            include_structural: In the missing-reason link queue, also include structural
                and system provenance links.
            count: In the missing-reason link queue, give only the number of matching
                links.
            space: In the missing-reason link queue, only refs carrying this SPACE value,
                e.g. "repo-dev".
            under: In the missing-reason link queue, only refs in the subtree below this
                ref, e.g. "me568215".
            endpoint: Which end of a link the kind and space filters apply to: "src",
                "dst" or "either", e.g. "src".
            tag_prefixes: Not used: llm takes no id list, so there are no rows to show
                chips on; omit, e.g. "thread,fix".
            event_id: With view "log" on one card, read this one event in full, e.g.
                1204.
            payload_offset: With event_id, the character offset where the event payload
                read starts, e.g. 4000.
            max_bytes: Byte bound for a batch read; llm has no batch read, so omit, e.g.
                65536.
            privacy: Only with id "/preview": the privacy class of the demand, "default"
                (the default) or "local-only", e.g. "local-only".
            source: Only with id "/preview": the operation source whose routing is
                previewed, an alternative to task_kind, e.g. "graph_garden:propose".
            task_kind: Only with id "/preview": the task kind to preview routing for;
                task_kind or source is required, e.g. "code".
            tier: Only with id "/preview": the demanded tier, one of "frontier", "big",
                "medium", "small"; required when no registered operation gives one, e.g.
                "small".
            tools: Only with id "/preview": whether the demand needs tool use.
            window_days: Only with id "/health": the call-log window in days, 1 to 30,
                7 by default, e.g. 14.
            work_class: Only with id "/preview": who waits on the call, "background" (the
                default), "deliverable" or "interactive", e.g. "interactive".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the graph neighbourhood instead of the plain page; a fisheye
                rung, e.g. "fisheye+1hop".

        Returns:
            One card's prose, facts and tags; the tote or reviews ledger; an op's or
            the fleet's routing readout. Card handles are lm<N>.

        Example:
            get {"path": "llm/get", "id": "claude-opus-5-5", "view": "tote"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        sort: str | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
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
        """Search live llm model cards by their capability prose.

        Describe what the task needs in plain words. One of q, tags or link is required.

        Args:
            view: "count" gives totals, "ids" bare handles, "list" one-line rows; omit it
                for ranked hits, e.g. "list".
            q: What to look for, in plain words, e.g. "careful SQL migration reasoning".
            mode: How to match: "hybrid" (the default), "lexical", "semantic" or
                "verbatim".
            status: Only cards with this STATUS tag value; cards carry none by default, so
                omit it, e.g. "open".
            tags: Only cards carrying these tags, each plain or AXIS:value, e.g.
                ["SPACE:repo-dev"].
            link: Only cards linked to this ref, as a handle or kind:id, e.g. "me47".
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            sort: Always refused for llm; omit, e.g. "recency".
            group_by: With view "count", what to count by: state, meta.<key> or
                tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, a figure to work out per group, as avg,
                sum, min or max of a meta key, e.g. "avg:meta.cost".
            since: With view "count" or no q: only cards created after this date or span
                such as 30d, e.g. "2026-11-01".
            until: With view "count" or no q: only cards created before this date or
                span, e.g. "2026-12-01".
            closed_since: Not meaningful for llm, which has no closure state; omit, e.g.
                "2026-11-20".
            closed_until: Not meaningful for llm, which has no closure state; omit, e.g.
                "2026-12-01".
            exclude_ref_ids: Cards to leave out of the results, by number, e.g. [12, 13].
            semantic_exclude_ref_ids: Cards to leave out of the meaning-based part of
                the search, by number, e.g. [12, 13].
            include_ref_ids: Only these cards may appear in the results, by number, e.g.
                [12, 13].
            chunk_scope: No effect on llm cards; omit, e.g. "title".
            include_speculative: No effect on llm cards; omit.
            id_min: Only cards whose number is at least this, e.g. 1000.
            id_max: Only cards whose number is at most this, e.g. 2000.
            project: Always refused: only gripe has a project axis, e.g. "td575121".
            tag_prefixes: Tag axes to show as row chips, comma-separated, e.g.
                "thread,fix".
            offset: Always refused for llm (it is for gripe exports); use page, e.g. 0.
            comments: Always refused for llm (it is for gripe exports); omit, e.g. 5.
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
            A page of matching cards with lm<N> handles and a hit count, or the count
            breakdown view "count" asks for.

        Example:
            search {"q": "careful SQL migration reasoning", "t": "llm"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        model_id: str | None = None,
        tier_floor: str | None = None,
        offerings: list[dict[str, Any]] | None = None,
        capability: dict[str, Any] | None = None,
        served_by: list[dict[str, Any]] | None = None,
        provenance: Any = None,
        entry: str | None = None,
        by: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        rel: str | None = None,
        account: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or refresh a model card, append a review entry, or write an account.

        Three separate uses: with id it appends one review entry to that card; without
        id it creates or refreshes the card model_id names and needs text; account is
        the owner-only credential write and takes no id.

        Args:
            id: The card to append a review to: model slug, numeric id, "llm:<int>" or
                lm<N> handle; omit it for a card create or an account write, e.g.
                "claude-opus-5-5".
            text: On a review append, the observation text; on a card create, the
                capability prose the search matches, e.g. "careful SQL migration
                reasoning, strong on schema rewrites". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            model_id: On a card create, the canonical model slug the card is keyed by,
                e.g. "claude-opus-5-5".
            tier_floor: On a card create, the lowest router tier this model can back:
                "frontier", "big", "medium" or "small", e.g. "big".
            offerings: On a card create, the operating points the policy ranks: a list
                of dicts with keys from effort, transport, endpoint, max_input,
                max_output, price_in, price_out, quant, served_by, billing, e.g.
                [{"transport": "openai_compat", "endpoint": "openrouter", "max_input":
                200000, "price_in": 5.0, "price_out": 25.0}].
            capability: On a card create, the coarse 1-5 ordinal per axis: code,
                long-context-recall, tool-structured, reasoning-convergence,
                summarize-extract; a bare int or a {score, confidence, provenance}
                dict per axis, e.g. {"code": 5, "reasoning-convergence": 4}.
            served_by: On a card create, the local-serving hosts: a list of dicts with
                host required plus endpoint, max_parallel, model, source, e.g. [{"host":
                "gamma", "endpoint": "http://localhost:8080", "max_parallel": 2}].
            provenance: Where the facts came from; on a review append a string, on a
                card create the free-form provenance kept in meta, e.g.
                "openrouter-reconcile 2026-11".
            entry: On a review append, the evidence band: "agent-review" (the default),
                "measured-eval", "observed-telemetry" or "published-benchmark", e.g.
                "measured-eval".
            by: On a review append, who is making the observation, e.g. "agent".
            tags: Ignored by llm put; use the tag action, e.g. ["SPACE:repo-dev"].
            link: Ignored by llm put; use the link action, e.g. "me47".
            rel: Ignored by llm put; use the link action, e.g. "related-to".
            account: The owner-only credential write: a dict keyed by a lowercase-slug
                name with vendor/plan/adapter on first create plus any of profile,
                api_key_ref, concurrency, task_classes, models, default_model, enabled,
                entitlement, privacy, promo_expiry, pools, endpoint, limits; a new
                account is created disabled and a second write enables it, e.g.
                {"name": "groq-free", "vendor": "groq", "plan": "free", "adapter":
                "openai_compat"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Which card or account was written: the created/refreshed lm<N> handle and
            model slug, the review entry number, or the account upsert result.

        Example:
            create {"path": "llm/put", "id": "claude-opus-5-5", "text": "excellent at SQL-migration reasoning", "entry": "agent-review", "by": "agent"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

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
        """Soft-delete a model card.

        The card leaves search and routing input but remains recoverable as a
        tombstone.

        Args:
            id: The card by numeric id, "llm:<int>" or lm<N> handle (a model slug is
                not accepted here), e.g. "lm12".
            reason: Why the card is retired, kept with the tombstone, e.g. "duplicate of
                lm31".
            dry_run: Say what would change, with the dependants block, and change
                nothing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement, or the preview when dry_run is set.

        Example:
            destroy {"path": "llm/delete", "id": "lm12", "reason": "duplicate of lm31"}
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
        """Add or remove tags on a model card.

        At least one of add or remove is required; llm takes one card per call, by
        numeric id or lm<N> handle (a model slug is not accepted here).

        Args:
            id: The card by numeric id, "llm:<int>" or lm<N> handle, e.g. "lm12".
            add: Tags to add, e.g. ["topic:sql-migration"].
            remove: Tags to remove, e.g. ["temporary"].
            reason: Why the tags change, kept in the card's event log, e.g. "bookmark
                cleanup".

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "llm/tag", "id": "lm12", "add": ["topic:sql-migration"]}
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
        """Link a model card to another thing, or remove that link.

        The card is addressed by numeric id or lm<N> handle; a model slug is not
        accepted here.

        Args:
            id: The card by numeric id, "llm:<int>" or lm<N> handle, e.g. "lm12".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "memory:me812".
            rel: The link relation, a slug, e.g. "see-also".
            meta: Not accepted on an llm link; passing it is refused, e.g. {"axis":
                "composition"}.
            reason: Not accepted on an llm link; passing it is refused, e.g. "the gripe
                that motivated the note".

        Returns:
            Confirmation of the added or removed link.

        Example:
            create {"path": "llm/link", "id": "lm12", "target": "memory:me812", "rel": "see-also"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
