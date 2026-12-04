"""precis.handlers.skill.SkillHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "skill"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "search": {
        "view": "search accepts view only to refuse it or fold index; use q, scope, or get views"
    }
}


class Skill(Plugin):
    """Skill."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=['full', 'rulings', 'toc', 'usage'] skills=['usage']
        view: Literal["full", "rulings", "toc", "usage"] | None = None,
        q: str | None = None,
        full: bool | None = None,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
        by: str | None = None,
        category: str | None = None,
        have: str | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one skill, a batch of skills, or the grouped skill catalogue.

        With no id this is the catalogue (with q and no id, a search). A skill over
        about 6 KB opens as a section index: read one section with ~N, or all with extent "verbatim".

        Args:
            id: Skill slug, optionally with ~N, ~A..B (sections) or /toc, or a list of
                them; omit for the catalogue, e.g. "precis-python-help~2" or
                ["precis-python-help", "precis-memory-help"]. A worktree's skills read
                as "wt-<tree>/<slug>".
            view: toc gives the section map, rulings the front-matter rulings,
                usage the usage report, and full is the deprecated whole-body spelling.
            q: Text to find inside the addressed skill; with no id it starts a
                catalogue search instead, e.g. "write a spec".
            full: Deprecated whole-body spelling; prefer extent="verbatim".
            tag: One exact skill tag used to filter the catalogue or the
                synthesized catalogue contents, e.g. "workflow".
            tags: Tag or list of tags used to intersect-filter the catalogue or
                the synthesized catalogue contents, e.g. ["workflow"].
            kinds: One long kind name used to filter catalogue entries,
                e.g. "python".
            family: One skill family used to filter catalogue entries or the
                usage report, e.g. "work".
            by: Grouping axis for the synthesized catalogue contents; only
                family is accepted, e.g. "family".
            category: Category drill-down for the synthesized catalogue contents,
                matched case-insensitively as a substring, e.g. "workflow".
            have: Revision from an earlier whole-skill read; when unchanged, returns
                a short unchanged stub instead of the body, e.g. "a1b2c3d4".
            max_bytes: Caller-stated byte bound for a batch read before paging,
                e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: "verbatim" reads the complete body; a fisheye rung shows the
                skill's wikilink neighbours, e.g. "fisheye".

        Returns:
            The requested skill body or section, catalogue/table/report, or batch
            blocks. Whole-skill reads end in the current revision and show the slug.

        Example:
            get {"path": "skill/get", "id": "precis-python-help"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        scope: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
        configured_only: bool | None = None,
        queries: list[str] | str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Rank skills by a goal, or fuse several phrasings of that goal.

        q may be omitted for a filtered catalogue. scope changes the call to a
        find inside one skill and cannot combine with queries.

        Args:
            q: Goal or text to search for; empty or omitted lists the filtered
                catalogue, e.g. "restore a postgres backup".
            mode: hybrid merges lexical and semantic hits, lexical uses keywords,
                semantic uses embeddings, and verbatim requires the whole phrase.
            scope: One skill slug to search inside; requires q and cannot combine
                with queries, e.g. "precis-python-help".
            page_size: Maximum hits on one page; on the fused form it only tightens
                its fixed result cap, e.g. 20.
            page: Results page counting from 1; fused queries never paginate, e.g. 2.
            tag: One exact skill tag restricting the search set, e.g. "workflow".
            tags: Tag or list of tags intersect-filtering the search set,
                e.g. ["workflow"].
            kinds: One long kind name restricting the search set, e.g. "python".
            family: One skill family restricting the search set, e.g. "work".
            configured_only: Drops skills whose optional dependency or configuration
                is unavailable on this server.
            queries: Additional phrasings of the same goal; each is searched and
                their section hits are rank-fused, e.g. ["restore a database",
                "test whether backups work"].
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Ranked skill and section hits with slugs and next-read calls, or the
            filtered catalogue when q is absent. Hits name the slugs to pass to get.

        Example:
            search {"q": "restore a postgres backup", "t": "skill"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))
