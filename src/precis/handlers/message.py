"""MessageHandler — proactive outbound messages.

Numeric-id ref kind (migration 0010). Each message ref is one
outbound proactive send. asa_bot calls
``put(kind='message', target='discord/G/C/T', text='...')`` to ping
the user unprompted; the handler stores the ref AND fires
``pg_notify('precis.messages', {ref_id, target, author})``. asa_bot
LISTENs on that channel, fetches the ref, and posts to the target
transport (``author`` lets it attribute a mirrored conv turn without
a re-fetch).

Every send becomes a stored, searchable ref — "what have I been
nagging the user about this week?" via
``search(kind='message', q='...')``.

State in ``ref.meta``:

- ``target``: ``'discord/<g>/<c>/<t>'`` (transport-prefixed). The
  handler validates the format prefix; the delivery layer is
  responsible for routing.
- ``status``: ``'queued'`` | ``'sent'`` | ``'failed'`` | ``'expired'``.
  New rows start ``'queued'``; asa_bot records delivery or expiry.
- ``reason``: free-form trace (``'cron:42 fired'``, ``'asa response
  to user'``) for audit.
- ``attachments``: optional list of attachment dicts (Q1 — Discord
  files, see precis-message-help).

Body lives as a ``chunk_kind='message_body'`` chunk so the embed +
chunk_keywords workers index it for later retrieval.
"""

from __future__ import annotations

from typing import Any, ClassVar

from precis.errors import BadInput
from precis.handlers._numeric_ref import NumericRefHandler
from precis.mcpd.verbcall import render_verb
from precis.protocol import KindSpec
from precis.response import Response
from precis.store import Tag
from precis.store.types import ChunkInsert
from precis.utils.link_tag_ops import resolve_add_link, validate_relation
from precis.utils.next_block import render_next_section

# Transports we accept on a target=. v1: discord only. The validator
# is permissive on the right-hand side so a Discord guild/channel/thread
# id triplet just rides through; the delivery layer enforces semantics.
_VALID_TARGET_PREFIXES = frozenset({"discord/", "conv:discord/"})


def _validate_target(target: str) -> None:
    """Sanity-check the target= shape. Raises BadInput on miss."""
    t = target.strip()
    if not t:
        raise BadInput(
            "target= is required for the message kind",
            next=[
                "target='discord/<guild>/<channel>/<thread>'",
                'get {"path": "skill/get", "id": "precis-message-help"} for the full surface',
            ],
        )
    if not any(t.startswith(p) for p in _VALID_TARGET_PREFIXES):
        raise BadInput(
            f"unsupported target transport in {target!r}",
            next=[
                "target='discord/<guild>/<channel>/<thread>'",
                'get {"path": "skill/get", "id": "precis-message-help"} for the full surface',
            ],
        )


class MessageHandler(NumericRefHandler):
    spec: ClassVar[KindSpec] = KindSpec(
        kind="message",
        title="Message",
        description=(
            'Proactive outbound message. create {"path": "message/put", "target": "discord/<g>/<c>/<t>", "text": "..."}'
            " stores the ref "
            "and fires pg_notify('precis.messages'); asa_bot LISTENs "
            "and delivers. Every send is searchable history."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
        # put() recognises mode= (it's a declared kwarg below) but
        # rejects every value — messages are immutable, so there's no
        # create/import-style mode axis at all (gr343755).
        modes=(),
    )

    kind: ClassVar[str] = "message"
    sense: ClassVar[str] = "message"

    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        target: str | None = None,
        reason: str | None = None,
        author: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        status: str | None = None,
        error: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Queue a proactive outbound message, or stamp its delivery result.

        Delivery stamp (asa_bot only): ``put(kind='message', id=N,
        status='sent'|'failed'|'expired', error='<reason>')`` merges ``status``
        (and ``error`` on failure) into ``meta`` and nothing else.

        Required: ``text`` (body), ``target`` (where to deliver).

        Optional:
          - ``reason``: short trace string ("cron:42 fired",
            "asa noticed PR was stale") for audit / debugging.
          - ``author``: who is speaking (default ``'asa'``); echoed
            in the notify payload so asa_bot can attribute a mirrored
            conv turn without a re-fetch.
          - ``attachments``: list of attachment specs the delivery
            layer fetches and posts inline. Shape:
            ``[{filename, content_type, archive_path}]`` —
            asa_bot reads each path from NFS and uploads.

        The handler stores the ref then fires
        ``pg_notify('precis.messages', '{ref_id, target, author}')`` so
        the delivery layer wakes immediately. asa_bot reads the
        notification, fetches the ref + chunks + meta, and posts.

        State transitions: every new send starts
        ``meta.status='queued'``. asa_bot stamps ``'sent'`` (or
        ``'failed'`` with a ``meta.error`` note) after delivery
        attempt. On listener recovery, pending messages older than 24 hours
        are stamped ``'expired'``. Failed deliveries require manual retry.
        """
        if id is not None and status is not None:
            return self._stamp_delivery(id, status, error)
        if id is not None:
            raise BadInput(
                f"put on existing message id={id!r} is not supported",
                next=[
                    "messages are immutable once queued; create a new one",
                    'get {"path": "skill/get", "id": "precis-message-help"} for the full surface',
                ],
            )
        # mode= rejection: KindSpec.modes=() on this handler (gr343755)
        # — the dispatch-level gate rejects any supplied mode= before
        # this method is ever called.
        if untags is not None:
            raise BadInput(
                "untags= is not accepted on put",
                next='use create {"path": "message/tag", "id": "<N>", "remove": []}',
            )
        if unlink is not None:
            raise BadInput(
                "unlink= is not accepted on put",
                next='use create {"path": "message/link", "id": "<N>", "mode": "remove"}',
            )
        if text is None or not str(text).strip():
            raise BadInput(
                'create {"path": "message/put"} requires text= (the message body)',
                next=[
                    'create {"path": "message/put", "text": "hi", "target": "discord/<g>/<c>/<t>"}',
                    'get {"path": "skill/get", "id": "precis-message-help"} for the full surface',
                ],
            )
        if target is None:
            raise BadInput(
                'create {"path": "message/put"} requires target=',
                next=[
                    'create {"path": "message/put", "text": "...", "target": "discord/<g>/<c>/<t>"}',
                    'get {"path": "skill/get", "id": "precis-message-help"} for the full surface',
                ],
            )
        _validate_target(str(target))

        if attachments is not None and not isinstance(attachments, list):
            raise BadInput(
                f"attachments= must be a list of dicts, got {type(attachments).__name__}",
                next=(
                    "attachments=[{'filename':'a.png', 'content_type':'image/png', "
                    "'archive_path':'/opt/asa/.../a.png'}, ...]"
                ),
            )

        # Every message ref is a proactive outbound send; stamp author +
        # proactive so asa_bot can attribute the mirrored conv turn (the
        # notify payload carries author too, sparing it a fetch).
        meta: dict[str, Any] = {
            "status": "queued",
            "target": str(target).strip(),
            "author": str(author).strip() if author is not None else "asa",
            "proactive": True,
        }
        if reason is not None:
            meta["reason"] = str(reason).strip()
        if attachments is not None:
            meta["attachments"] = attachments

        # Tag + link prep (parent shape).
        all_tag_strs: list[str] = list(self.default_tags_on_create)
        if tags:
            all_tag_strs.extend(tags)
        parsed_tags = [Tag.parse_strict(t, kind=self.kind) for t in all_tag_strs]
        if rel is not None and link is None:
            raise BadInput(
                "rel= requires link= on create",
                next=(
                    'create {"path": "message/put", "text": "...", "target": "...", "link": "conv:discord/...", "rel": "derived-from"}'
                ),
            )
        relation = validate_relation(rel, store=self.store)
        # Taxon hierarchy rules (me693578) and the relation's constraint
        # row: this create path writes its own link, so it calls the
        # shared resolver (gr753894).
        link_target = (
            resolve_add_link(
                self.store, None, link, relation, src_kind=self.kind, hub=self.hub
            )
            if link is not None
            else None
        )

        text_str = str(text)
        with self.store.tx() as conn:
            ref = self.store.insert_ref(
                kind=self.kind,
                slug=None,
                title=text_str[:200],
                meta=meta,
                conn=conn,
            )
            self.store.chunks.insert_chunks(
                ref.id,
                [
                    ChunkInsert(
                        ord=0,
                        text=text_str,
                        meta={"chunk_kind": "message_body"},
                    )
                ],
                conn=conn,
            )
            for tag in parsed_tags:
                self.store.add_tag(
                    ref.id,
                    tag,
                    set_by="agent",
                    replace_prefix=(tag.namespace == "closed"),
                    conn=conn,
                )
            if link_target is not None:
                self.store.add_link(
                    src_ref_id=ref.id,
                    dst_ref_id=link_target.ref_id,
                    dst_pos=link_target.pos,
                    relation=relation,
                    conn=conn,
                )
            # Fire the delivery notification *inside* the same tx so it
            # commits with the ref. psycopg's auto-commit-NOTIFY model
            # sends on transaction commit, which is what we want — a
            # rolled-back insert won't ship a phantom notification.
            import json

            conn.execute(
                "SELECT pg_notify('precis.messages', %s)",
                (
                    json.dumps(
                        {
                            "ref_id": ref.id,
                            "target": meta["target"],
                            "author": meta["author"],
                        }
                    ),
                ),
            )

        return self._render_create_ack(ref.id, target=meta["target"])

    def _stamp_delivery(
        self, id: str | int, status: str, error: str | None
    ) -> Response:
        if status not in ("sent", "failed", "expired"):
            raise BadInput(
                f"status={status!r} not accepted; use 'sent', 'failed' or 'expired'",
                next='create {"path": "message/put", "id": "<N>", "status": "<sent|failed|expired>"}',
            )
        try:
            ref_id = int(id)
        except (TypeError, ValueError):
            raise BadInput(
                f"message id must be numeric, got {id!r}",
                next='create {"path": "message/put", "id": "<N>", "status": "sent"} with the '
                "integer id from the queued ack",
            ) from None
        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        if ref is None:
            raise BadInput(
                f"no message with id={ref_id}",
                next=f"{render_verb('get', 'message', id=ref_id)} to confirm; the stamp "
                "applies only to a queued message",
            )
        updates: dict[str, Any] = {"status": status}
        if status == "failed":
            updates["error"] = (error or "unknown")[:500]
        else:
            updates["error"] = None
        self.store.stamp_ref_meta(ref_id, updates)
        return Response(body=f"message id={ref_id} status={status}")

    def _render_create_ack(
        self,
        ref_id: int,
        target: str | None = None,
    ) -> Response:
        body = f"queued message id={ref_id}"
        if target:
            body += f" → {target}"
        body += render_next_section(
            [
                (
                    f"{render_verb('get', 'message', id=ref_id)}",
                    "read the queued message",
                ),
                (
                    f"{render_verb('delete', 'message', id=ref_id)}",
                    "cancel before delivery",
                ),
                ('get {"path": "message/get", "id": "/recent"}', "list recent sends"),
            ]
        )
        return Response(body=body, ref_id=ref_id)

    def _render_one(self, ref: Any, tags: list[Any]) -> str:
        meta = ref.meta or {}
        lines = [f"# message {ref.id}", ref.title]
        lines.append("")
        lines.append(f"status: {meta.get('status', 'unknown')}")
        target = meta.get("target")
        if target:
            lines.append(f"target: {target}")
        reason = meta.get("reason")
        if reason:
            lines.append(f"reason: {reason}")
        if meta.get("error"):
            lines.append(f"error: {meta['error']}")
        attachments = meta.get("attachments") or []
        if attachments:
            lines.append(f"attachments: {len(attachments)}")
            for a in attachments:
                if isinstance(a, dict):
                    fn = a.get("filename", "?")
                    ct = a.get("content_type", "?")
                    lines.append(f"  - {fn} ({ct})")
        if tags:
            lines.append("")
            lines.append("tags: " + ", ".join(str(t) for t in tags))
        return "\n".join(lines)
