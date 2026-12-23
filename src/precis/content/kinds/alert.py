"""Alert declarations on the shared Content doors.

An alert is a machine-detected condition raised by a worker through
:func:`precis.alerts.raise_alert`; agents read, search, tag, link and retire
it but never put or edit one. Where each field lives:

* identity: ``data.alert_source`` and ``data.fingerprint`` (the keys the copy
  carried over from the old ``meta``), and the tag ``alert-source:<source>``;
* what the condition says: the title, the text (the detail), ``data.severity`` with one ``severity:`` tag,
  ``data.rule_id``, ``data.subject_ref_id`` and any caller ``extra_meta``.
  These change only when the condition changes, so the record's hash does;
* lifecycle: the single-valued ``alert-state:`` tag (open or resolved);
* sightings, acknowledgement, resolution, which
  change without the condition changing: record state (:data:`SEEN`,
  :data:`ACKED`, :data:`RESOLVED`). A sighting every minute
  must not edit the record, or every pass would change its hash and queue
  derive work again.

Deduplication is the name ``alert-open:<source>/<fingerprint>`` (scheme
:data:`NAME_SCHEME`), held by the open alert of that condition. A name is
unique in the database, so two concurrent raises cannot both create one.
Resolving releases the name; the next raise creates a new alert.

Beyond declarations the kind overrides two doors, because the generic ones
would bypass that lifecycle. ``tag`` sends ``alert-state:`` and ``ack``
tags through the producer's own operations in the request's transaction:
resolving releases the name and stamps the resolution, reopening takes
the name back and is refused while the condition is open as another
alert, and ``ack:<N>m|h|d`` / ``remove=['ack']`` silence and unsilence.
``get`` serves ``/open`` and a failure id ``<source>/<fingerprint>``.
Both still ask the gate (tests/test_content_gate_sweep.py): the lifecycle
tags pass ``gate.check_write``, and the records behind both listings are
filtered by ``gate.check_read`` as reached rows (asked=False: the per-id
credential applies) before anything is derived from them, so a refused
alert is neither listed nor counted in a history.

Alerts are not embedded, summarised or keyworded: their text is a title
and a detector's detail line.
"""

from datetime import UTC, datetime
from typing import Any

from mcp_dispatch_pg import Record

from precis.content import _relations, gate
from precis.content.handler import ContentHandler
from precis.derive.policy import DerivePolicy
from precis.errors import BadInput, NotFound
from precis.protocol import KindSpec, Response

#: Name scheme of the open alert of one condition: ``<source>/<fingerprint>``.
NAME_SCHEME = "alert-open"
#: State ``{"count": n, "at": iso}``: sightings and the last one written.
SEEN = "alert.seen"
#: State ``{"until": iso, "by": who}``: silenced until then, still open.
ACKED = "alert.acked"
#: State ``{"at": iso, "by": who}``: when and by whom it was resolved.
RESOLVED = "alert.resolved"


class AlertHandler(ContentHandler):
    """A raised condition: read, triaged by tags and links, never hand-authored."""

    type = "alert"
    code = "al"
    derive_policy = DerivePolicy(vector=False, keyword=False, summary=False)
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Alert",
        description=(
            "Machine-detected operational or health condition, raised by "
            "background passes and never hand-authored. Lifecycle is the "
            "alert-state: tag (open, resolved); source and severity are "
            "alert-source: and severity: tags. Not embedded."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )

    def _actor_name(self) -> str:
        return str(self._actor() if callable(self._actor) else self._actor)

    def tag(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **unsupported: Any,
    ) -> Response:
        """Tag alerts; lifecycle and ack tags run the alert operations."""
        from precis import alerts
        from precis.alerts import _is_ack, _parse_ack

        self._refuse(unsupported)
        adds, removes = _relations._tags(add, "add"), _relations._tags(remove, "remove")

        def lifecycle(tag: str) -> bool:
            return tag.startswith("alert-state:") or _is_ack(tag)

        if not any(map(lifecycle, adds + removes)):
            return super().tag(id=id, add=add, remove=remove)
        for tag in (t for t in adds + removes if t.startswith("alert-state:")):
            if tag not in (alerts.STATE_OPEN, alerts.STATE_RESOLVED):
                raise BadInput(
                    f"{tag!r}: alert-state is open or resolved",
                    next="add alert-state:resolved to resolve, alert-state:open to reopen",
                )
        resolve = alerts.STATE_RESOLVED in adds or (alerts.STATE_OPEN in removes)
        reopen = alerts.STATE_OPEN in adds
        if resolve and reopen:
            raise BadInput(
                "add either alert-state:open or alert-state:resolved",
                next="send one lifecycle change per call",
            )
        acks = [_parse_ack(t) for t in adds if _is_ack(t)]
        unack = "ack" in removes
        if (
            alerts.STATE_RESOLVED in removes
            or any(_is_ack(t) and t != "ack" for t in removes)
            or len(acks) > 1
            or (acks and unack)
            or ((resolve or reopen) and (acks or unack))
        ):
            raise BadInput(
                "Contradictory alert lifecycle or acknowledgement",
                next="send one of resolve, reopen, ack:<duration> or remove=['ack']",
            )
        now = datetime.now(UTC)
        actor = self._actor_name()
        with self._request() as content:

            def subjects() -> list[Record]:
                seen = {}
                for handle in self._handles(id):
                    found = content.get(handle, follow=False, mark=None)
                    if (
                        not found
                        or found[0].retired_at
                        or found[0].type != self.type
                        or not gate.readable(
                            self._principal(), found[0], door=self, asked=True
                        )
                    ):
                        raise NotFound(
                            f"{handle} is absent", next="choose a live alert"
                        )
                    seen[found[0].id] = found[0]
                return list(seen.values())

            rows = subjects()
            content.lock(sorted(r.id for r in rows), wait=True)
            rows = subjects()
            if not rows:
                raise NotFound(f"{id} is absent", next="check the handle and try again")
            # The lifecycle tags are a tag write like any other: the gates
            # (system tags, the kind's tag rules) judge them before the
            # producer's operations run.
            gate.check_write(
                self._principal(),
                gate.Write(
                    "tag",
                    subjects=rows,
                    add=[t for t in adds if lifecycle(t)],
                    remove=[t for t in removes if lifecycle(t)],
                ),
                door=self,
                content=content,
            )
            lines = []
            for row in rows:
                if resolve:
                    done = alerts.resolve_core(content, row.id, resolved_by=actor)
                    lines.append(f"{row.handle}: {'resolved' if done else 'not open'}")
                if reopen:
                    done = alerts.reopen_core(content, row.id)
                    lines.append(
                        f"{row.handle}: {'reopened' if done else 'not resolved'}"
                    )
                for ttl in acks:
                    if not alerts.ack_core(
                        content, row.id, until=now + ttl, acked_by=actor
                    ):
                        raise BadInput(
                            f"{row.handle} is not open; only an open alert is acked",
                            next="ack an open alert",
                        )
                    lines.append(
                        f"{row.handle}: acked until {now + ttl:%Y-%m-%dT%H:%MZ}"
                    )
                if unack:
                    if not alerts.ack_core(content, row.id, until=now, acked_by=""):
                        raise BadInput(
                            f"{row.handle} is not open",
                            next="clear an ack on an open alert",
                        )
                    lines.append(f"{row.handle}: ack cleared")
            plain_add = [t for t in adds if not lifecycle(t)]
            plain_remove = [t for t in removes if not lifecycle(t)]
            if plain_add or plain_remove:
                lines.append(
                    super().tag(id=id, add=plain_add, remove=plain_remove).body
                )
        return Response(
            body="\n".join(lines),
            ref_id=rows[0].id if len(rows) == 1 else None,
            result_ids=[row.id for row in rows],
            result_count=len(rows),
        )

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        depth: int | None = None,
        limit: int | None = None,
        mark: str | None = "read",
        **unsupported: Any,
    ) -> Response:
        """Read handles, the /open listing or a <source>/<fingerprint> history."""
        from precis import alerts

        def readable(rows: list[Record]) -> list[Record]:
            # Rows a query produced, not records the caller named: judged
            # as reached (asked=False), so the credential's per-id verdict
            # applies to each. A refused alert counts nowhere.
            masks = gate.check_read(self._principal(), rows, door=self)
            return [row for row, mask in zip(rows, masks, strict=True) if not mask]

        if id == "/open":
            self._refuse(unsupported)
            with self._request() as content:
                rows = alerts.open_core(content, shown=readable)
            shown = rows[: 50 if limit is None else limit]
            lines = [
                f"- al{r['ref_id']} [{r['severity']}] {r['source']}/{r['fingerprint']}"
                f" — {r['title']} (seen {r['seen_count']}×, last {r['updated_at']:%Y-%m-%dT%H:%MZ})"
                + (f" — {r['detail']}" if r["detail"] else "")
                for r in shown
            ]
            head = f"{len(rows)} open alert(s)" + (
                f", {len(shown)} shown" if len(shown) < len(rows) else ""
            )
            return Response(
                body="\n".join([head, *lines]),
                result_ids=[r["ref_id"] for r in shown],
                result_count=len(shown),
            )
        if (
            isinstance(id, str)
            and "/" in id
            and not id.startswith(("/", f"{NAME_SCHEME}:"))
        ):
            self._refuse(unsupported)
            source, _, fingerprint = id.partition("/")
            with self._request() as content:
                history = alerts.history_core(
                    content,
                    source=source,
                    fingerprint=fingerprint,
                    shown=readable,
                )
            lines = [
                f"{source}/{fingerprint}: {history['state']}",
                f"recurrence: {history['recurrence']}",
            ]
            for key in ("first_seen", "last_seen", "last_resolved_at"):
                if history[key] is not None:
                    lines.append(f"{key}: {history[key]:%Y-%m-%dT%H:%MZ}")
            live = history["open"]
            if live:
                lines.append(
                    f"open: al{live['ref_id']} [{live['severity']}] {live['title']}"
                    f" (seen {live['seen_count']}×) — {live['detail']}"
                )
            return Response(
                body="\n".join(lines),
                ref_id=live["ref_id"] if live else None,
                result_count=1 if live else 0,
                result_ids=[live["ref_id"]] if live else [],
            )
        return super().get(
            id=id, view=view, depth=depth, limit=limit, mark=mark, **unsupported
        )
