"""The ``machine`` kind: one ref per host of the fleet.

Delegates to ``precis.handlers.machine.MachineHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward

KIND = "machine"

#: wrapper argument -> the key the handler reads, by verb. ``machine`` renames
#: nothing; once ``precis.mcpd.renames`` lands this line becomes
#: ``RENAMES = for_kind(KIND)`` (an empty table for this kind).
RENAMES: dict[str, dict[str, str]] = {}

#: handler arguments left out of the wrapper on purpose, by verb, each with the
#: reason. A reviewer reads every line; tests/data/mcpd_wrapper_exclusions.txt
#: repeats them so that adding one shows in a diff of its own.
EXCLUDED: dict[str, dict[str, str]] = {}


class Machine(Plugin):
    """Hosts of the fleet: stable facts, live load and heartbeat, daemon cohort."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["daemons", "links", "thermal"] | None = None,
        q: str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one host, or the fleet's temperatures or release daemons.

        With no `view`, `id` gives the host's facts and its live status.

        Args:
            id: The host, e.g. "ma_alpha", "alpha" or "mh12".
            view: "daemons" is the live release daemons (no id), "links" the
                host's links (needs id), "thermal" every host's temperature (no id).
            q: Narrows the host list when there is no id, e.g. "alpha".
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to this kind, e.g. "memory".
            limit: With view "links", how many at most, e.g. 20.
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the host instead of its page, e.g. "fisheye".

        Returns:
            The host's facts with status, load, temperature and last seen; or the
            view's table.

        Example:
            get {"path": "machine/get", "id": "ma_alpha"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        platform: str | None = None,
        role: str | None = None,
        status: str | None = None,
        view: Literal["daemons"] | None = None,
        page_size: int | None = None,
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
        """List hosts, filtered by platform, role or heartbeat status.

        Args:
            q: Matches the host name, e.g. "alpha".
            platform: Substring of the platform, any case, e.g. "linux".
            role: Substring of the role, e.g. "worker".
            status: Heartbeat state: "live", "stale" or "no heartbeat", e.g. "stale".
            view: "daemons" gives the live release daemons instead; no filters with it.
            page_size: How many hosts at most, default 50, e.g. 20.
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
            One row per host with its status.

        Example:
            search {"q": "alpha", "t": "machine"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["sync"] | None = None,
        hosts: list[str] | str | None = None,
        platform: str | None = None,
        role: str | None = None,
        gpu: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        rel: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Record the facts of one host, or refresh every host from the heartbeat.

        Args:
            id: The host to create or update, e.g. "gamma". Not with mode "sync".
            mode: "sync" makes one ref per host the heartbeat knows; no id with it.
            hosts: With mode "sync", more hosts that never beat, e.g. ["gamma"].
            platform: What the host runs on, e.g. "Linux".
            role: What the host does, e.g. "worker".
            gpu: The host's GPU, e.g. "none".
            tags: Tags to add, e.g. ["SPACE:fleet"].
            link: A thing to link the host to, e.g. "memory:me47".
            rel: The link's relation, e.g. "related-to".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The host's id and what changed.

        Example:
            create {"path": "machine/put", "id": "gamma", "platform": "Linux", "role": "worker"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on a host.

        Args:
            id: The host to change, e.g. "ma_alpha".
            add: Tags to add, e.g. ["SPACE:fleet"].
            remove: Tags to remove, e.g. ["SPACE:old"].

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "machine/tag", "id": "ma_alpha", "add": ["SPACE:fleet"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        target: str | None = None,
        mode: Literal["add", "remove"] | None = None,
        rel: str | None = None,
    ) -> str:
        """Link a host to another thing, or remove that link.

        Args:
            id: The host, e.g. "ma_alpha".
            target: What to link to, as kind:id, e.g. "memory:me47".
            mode: "add" makes the link (the default), "remove" takes it away.
            rel: The relation, e.g. "related-to".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "machine/link", "id": "ma_alpha", "target": "memory:me47"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
