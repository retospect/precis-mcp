"""The ``conv`` kind: durable captured chat transcripts.

Delegates to ``precis.handlers.conversation.ConversationHandler`` through the
host (``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "conv"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Conv(Plugin):
    """Captured conversations: immutable turn transcripts, citations, tags."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["transcript", "last-meta"] | None = None,
        recent: int | None = None,
        digest: int | None = None,
        skip_recent: int | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """List conversations, read an overview or transcript, or inline turns.

        A conversation handle is `co<N>` and a turn chunk is `cc<N>`; a legacy
        turn selector is `<slug>~N`, and `<slug>/transcript` reads all turns.
        recent and digest take precedence over view and any turn selector.

        Args:
            id: The conversation slug or handle, optionally with `/transcript` or `~N`; omit it or use "/recent" for recent conversations, e.g. "co73" or "co73~14".
            view: "transcript" for the whole conversation or "last-meta" for the latest turn's author, token counts and stop reason.
            recent: Render this many latest turns verbatim with author, message id and time, e.g. 5.
            digest: Render keyword digests (a text preview while keywords are pending) of this many turns, e.g. 20.
            skip_recent: With digest, leave out this many newest turns so it complements recent, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood around the conversation instead of its page, e.g. "fisheye".

        Returns:
            The recent-conversation list, overview with turn count, one turn, the transcript, or the requested compact context view.

        Example:
            get {"path": "conv/get", "id": "co73/transcript"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        scope: str | None = None,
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
        """Search lexically across captured conversation turns.

        Args:
            q: The words to find; required, e.g. "why we dropped mode".
            scope: Restrict to one conversation slug or handle, e.g. "co73".
            page_size: How many turn matches at most, default 10, e.g. 20.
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
            Matching turns with conversation title, `cc<N>` turn handle, score and excerpt.

        Example:
            search {"q": "tag axis", "t": "conv", "scope": "co73"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        author: str | None = None,
        msg_id: str | None = None,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
        ref_meta: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Append one captured message turn; the first call mints the conversation.

        This is the chat bridge's capture endpoint, not the way an agent
        annotates a conversation; it is refused on a surface limited to one
        conversation. `msg_id` makes a replay a no-op.

        Args:
            id: The stable conversation slug; required, e.g. "discord/guild/channel/thread".
            text: The raw message body; required and non-empty, e.g. "hi, what do we know about X?". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            author: Who wrote the message; default "unknown", e.g. "alice#1234".
            msg_id: The platform message id; a turn already stored with it is not added again, e.g. "1185923456789012345".
            title: Conversation title used only when the first call creates it, e.g. "X discussion".
            meta: Per-turn metadata such as timestamps, as a JSON object, e.g. {"ts": "2026-06-11T10:00:00Z"}.
            ref_meta: Conversation-level platform metadata used only at creation, e.g. {"platform": "discord", "guild_id": "123"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The stored `cc<N>` turn handle and whether it created, appended, or skipped as a duplicate.

        Example:
            create {"path": "conv/put", "id": "discord/guild/channel/thread", "text": "hi, what do we know about X?", "author": "alice#1234", "msg_id": "1185923456789012345"}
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
        """Add or remove open tags on a whole conversation.

        Args:
            id: The conversation slug or handle; turn selectors are refused, e.g. "co73".
            add: Open tags to add; closed workflow prefixes are rejected, e.g. ["topic:api-design", "pivotal"].
            remove: Tags to remove, e.g. ["pivotal"].

        Returns:
            How many tags were added and removed on the conversation.

        Example:
            create {"path": "conv/tag", "id": "co73", "add": ["topic:api-design"]}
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
    ) -> str:
        """Add or remove a link from a whole conversation to another ref.

        Args:
            id: The conversation slug or handle; turn selectors are refused, e.g. "co73".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: The ref or turn to link to, as a handle or kind:id; required, e.g. "memory:88".
            rel: The link relation slug; omit it for the default related-to edge, e.g. "derived-into".

        Returns:
            How many links were added or removed, plus any relation proposal note.

        Example:
            create {"path": "conv/link", "id": "co73", "target": "memory:88", "rel": "derived-into"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))
