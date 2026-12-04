"""precis.handlers.measure.MeasureHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "measure"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Measure(Plugin):
    """Measure."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one sourced measurement row with its run, evidence and review ledger.

        id is required. measure rows are append-only and have no eye neighbourhood.

        Args:
            id: Numeric measure id or mx handle, e.g. "mx12".
            view: Always refused: a measure has no views; omit it, e.g. "list".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Always refused: a measure is a row with no neighbourhood; omit it,
                e.g. "fisheye".

        Returns:
            One row: value in display and SI units, measurand and subject handles,
            condition rows with their mx handles, tier/origin/status fields, flags,
            anchor and table cell details, reviews, and the supersession chain.

        Example:
            get {"path": "measure/get", "id": "mx12"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        property: str | None = None,
        min: float | None = None,
        max: float | None = None,
        unit: str | None = None,
        status: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        paper: str | int | None = None,
        serves: str | int | None = None,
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
        """Find measurement rows by measurand, value range, conditions, subject or scope.

        At least one of property, meaningful q, paper, or serves is required.
        min/max require property and are compared as interval overlap after unit conversion.

        Args:
            q: Condition comparisons such as name=value, name<value or name>value,
                plus subject or anchor words, e.g. "product=NH3 potential<-0.5V Cu".
            property: Measurand taxon handle or path; includes specialising
                descendants, e.g. "measurand/faradaic-efficiency".
            min: Lower numeric bound in unit, or in the measurand display unit
                when unit is omitted; requires property, e.g. 90.
            max: Upper numeric bound on the same scale as min, e.g. 99.
            unit: Unit of min/max and of the rendered output, e.g. "%". A
                currency token such as "USD2015/t" restricts that currency-year group.
            status: live keeps only live rows; all also includes superseded,
                ambiguous, escalated and anchor-lost rows. Omit for live rows, with
                escalated rows included on a paper-scoped search, e.g. "live".
            page: Which page of rows, counting from 1, e.g. 2.
            page_size: Rows per page; a nonpositive value falls back to the default,
                e.g. 20.
            paper: Paper id, handle or slug whose subject or anchor chunks scope
                the search, e.g. "pa452964".
            serves: Quest id or handle; keeps rows whose subject or anchor paper
                serves it directly or through sub-quests, e.g. "quest:42".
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
            A header with the total and one line per output row: mx id, subject,
            measurand value, conditions, tier and paper handle. Rows in another
            currency-year group left out by a range are counted in a footer.

        Example:
            search {"q": "product=NH3 potential<-0.5V", "t": "measure", "property": "measurand/faradaic-efficiency", "min": 90, "unit": "%"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["recheck"] | None = None,
        text: str | dict[str, str] | None = None,
        meta: dict[str, Any] | None = None,
        items: list[dict[str, Any]] | None = None,
        dry_run: bool | str | None = None,
        detail: bool | str | None = None,
        page: int | str | None = None,
        page_size: int | str | None = None,
        papers: list[str | int] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Write one measurement run, preview it, or recheck extraction-guard rows.

        A normal write needs text and meta, plus optional items, in one transaction.
        mode="recheck" needs papers, takes no text, meta, items or id, and only lists
        refusals unless dry_run is false.

        Args:
            id: Always refused: rows are append-only, so a correction is a new row with
                meta.supersedes, e.g. "mx12".
            mode: recheck re-runs current table-recipe guards over papers and either
                lists refusals or, with dry_run false, records rejected reviews.
            text: Required on a normal write: the output value's printed literal exactly
                as sourced, e.g. "95". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            meta: Required on a normal write: the output's fields as an object.
                measurand and subject are required in it;
                common fields are reported_unit, reference, tier, anchor, value_num,
                subject_label and supersedes, e.g. {"measurand": "measurand/faradaic-efficiency", "subject": "pa12", "reported_unit": "%", "tier": "measured"}.
            items: Input condition rows for the same run. Each gives measurand and
                literal plus optional reported_unit, reference, condition and role,
                e.g. [{"measurand": "measurand/potential", "literal": "-0.5", "reported_unit": "V", "reference": "RHE"}].
            dry_run: Previews a normal write without persisting it; on recheck it
                decides whether refused rows merely list (true, the default) or receive
                rejected reviews (false), e.g. true.
            detail: On recheck, true pages a per-row listing instead of the compact
                summary; strings true, 1 and yes count as true, e.g. true.
            page: Recheck detail page counting from 1, e.g. 2.
            page_size: Recheck detail rows per page, defaulting to 50, e.g. 20.
            papers: Paper ids or pa handles for mode="recheck",
                e.g. ["pa452964"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            For a write, the run key and one line per written output/input row with
            its mx id, extraction status and flags; dry_run prefixes the same rows
            as a rolled-back preview. Recheck returns counts or paged rows and their
            refusal reasons.

        Example:
            create {"path": "measure/put", "text": "95", "meta": {"measurand": "measurand/faradaic-efficiency", "subject": "pa12", "subject_label": "Cu NWA", "reported_unit": "%", "reference": "RHE", "tier": "measured", "anchor": {"chunk": "pc678", "anchor_scheme": "sentence", "span": "s3"}}, "items": [{"measurand": "measurand/potential", "literal": "-0.5", "reported_unit": "V", "reference": "RHE"}, {"measurand": "measurand/reaction-product", "literal": "NH3", "condition": "product"}]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        review: str | None = None,
        verdict: str | None = None,
        text: str | dict[str, str] | None = None,
        meta: dict[str, Any] | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Append one human or model review to a measurement row.

        This is the only edit: measure rows themselves are append-only. review,
        verdict and id are required; correcting a number means putting a superseding row.

        Args:
            id: Numeric measure id or mx handle, or a list for the same review
                repeated in one transaction, e.g. "mx12".
            review: Reviewer kind: human or model, e.g. "model".
            verdict: approved or rejected; there is no default, e.g. "approved".
            text: Optional note explaining the review, e.g. "literal and unit match the anchored sentence". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            meta: Review metadata only. A model review requires model and may carry
                version; a human review may carry actor but not model, e.g. {"model": "claude-opus-4-7", "version": "1"}.
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The reviewed mx handle, new review id, verdict, actor/model and the
            content sha prefix the review applies to.

        Example:
            create {"path": "measure/edit", "id": "mx12", "review": "model", "verdict": "approved", "meta": {"model": "claude-opus-4-7"}, "text": "literal and unit match the anchored sentence"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))
