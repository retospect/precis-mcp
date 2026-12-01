"""Reconcile prose mentions after a ref-backed handler write."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from precis.handlers._memory_link_receipt import MentionSync
from precis.store._secret_scope import secret_fence
from precis.utils import handle_registry
from precis.utils.mentions import NO_REFERENCE_KINDS

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.response import Response
    from precis.store import Store

log = logging.getLogger(__name__)

# These handlers own the text boundaries, transaction and special edge or
# receipt semantics. They use the same mention resolver as this fallback.
_HANDLER_SYNC = frozenset({"checklist", "draft", "finding", "memory", "todo"})


def _address_ref_id(
    store: Store, kind: str, address: Any, conn: Connection
) -> int | None:
    """Resolve a caller-supplied address within the requested kind.

    A handler receipt names a refs PK. An edit may omit it and address
    the ref through the caller's own ``id=`` spelling — and dispatch
    rewrites only a scalar handle before the handler runs, so a batch
    element (``id=['gr1', ...]`` under an explicit ``kind=``), a
    ``kind:``-prefixed handle (``id='taxon:tn42'``) and a plan node's
    ``pe<N>`` chunk handle all arrive here unrewritten. ``get_ref``'s
    string path resolves cite keys only, so those spellings need the
    handle decoder, kind-checked against the write's kind (gr746600
    review: they used to skip reconciliation silently).
    """
    if isinstance(address, int):
        ref = store.get_ref(kind=kind, id=address, conn=conn)
        return ref.id if ref is not None else None
    if not isinstance(address, str):
        return None
    text = address.split("~", 1)[0].strip()
    prefix = f"{kind}:"
    if text.startswith(prefix):
        text = text[len(prefix) :].strip()
    if not text:
        return None
    if text.isascii() and text.isdecimal():
        ref = store.get_ref(kind=kind, id=int(text), conn=conn)
        return ref.id if ref is not None else None
    ref = store.get_ref(kind=kind, id=text, conn=conn)
    if ref is not None:
        return ref.id
    parsed = handle_registry.parse(handle_registry.normalize(text))
    if parsed is None or parsed[0] != kind:
        return None
    resolved = store.resolve_handle(text, conn=conn)
    return int(resolved.ref_id) if resolved is not None else None


def sync_write_mentions(
    store: Store | None,
    verb: str,
    kind: str,
    args: dict[str, Any],
    response: Response,
) -> Response:
    """Reconcile the persisted prose of a successful put or edit."""
    if (
        store is None
        or kind in _HANDLER_SYNC | NO_REFERENCE_KINDS
        or args.get("dry_run")
        or response.reused
    ):
        return response
    ident = args.get("id")
    addresses: list[Any]
    if response.ref_id is not None:
        addresses = [response.ref_id]
    elif verb == "edit" or ident is not None:
        addresses = ident if isinstance(ident, list) else [ident]
    else:
        return response
    notices: list[str] = []
    for address in addresses:
        if not isinstance(address, (int, str)):
            continue
        try:
            with store.atomic() as conn:
                # A handler receipt names the result, which may have a
                # different kind (or even PK) after conversion.
                ref_id = response.ref_id
                if ref_id is None:
                    ref_id = _address_ref_id(store, kind, address, conn)
                if ref_id is None:
                    continue
                # Serialize reconciliation for this source. Read the text
                # only after obtaining the lock, so an older dispatch
                # finishing late cannot overwrite a newer edge set.
                row = conn.execute(
                    "SELECT kind, title, meta->>'hook', meta->>'definition' "
                    "FROM refs WHERE ref_id = %s AND retired_at IS NULL "
                    f"AND {secret_fence('refs', path='get')} FOR NO KEY UPDATE",
                    (ref_id,),
                ).fetchone()
                if row is None or row[0] in _HANDLER_SYNC | NO_REFERENCE_KINDS:
                    continue
                chunks = store.chunks.list_chunks_for_ref(ref_id, conn=conn)
                text = "\n\n".join(
                    value
                    for value in (*row[1:], *(chunk.text for chunk in chunks))
                    if value
                )
                sync = MentionSync(store, ref_id, replace_links=True)
                sync.apply(sync.resolve(text), conn=conn, skip_invalid=True)
                notices.extend(sync.notices)
        except Exception:
            # The handler has already committed. Disclose the failed
            # reconciliation without presenting its write as retryable.
            log.warning("mention sync failed for %s:%s", kind, address, exc_info=True)
            notices.append(f"Could not reconcile mention links for {kind}:{address}.")
    if notices:
        return replace(response, body=response.body + "\n\n" + "\n\n".join(notices))
    return response
