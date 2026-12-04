"""``PatentHandler`` — read-only patent kind backed by EPO OPS.

Phase 1 surface (deferred items: `me694332`):

- ``search(q=..., tags=..., scope=..., page_size=...)`` — merged local +
  remote OPS hits with ``[local]`` markers.
- ``get(id=...)`` — fetch-as-ingest. First call hits OPS, parses,
  stores; subsequent calls render from the local store.
- ``get(id='/recent' | '/published')`` — list views.
- ``put(...)`` raises ``Unsupported`` (patents are read-only;
  watches and link/tag ops land in phase 2 / a follow-up).

The handler is hidden from the agent boundary unless the EPO
credentials (``EPO_OPS_CLIENT_KEY`` / ``EPO_OPS_CLIENT_SECRET``,
resolved through the secrets vault, ``KindSpec.requires_secret``) are
available — the one genuinely-scarce gate. The on-disk OPS-XML mirror
root is an incidental cache dir that defaults via
``config.patent_raw_root()`` when ``PRECIS_PATENT_RAW_ROOT`` is unset
(factory-console slice 5), so it no longer gates availability.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, ClassVar

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound, Unsupported, Upstream
from precis.format import render_agent_table
from precis.handlers._patent_cql import build_cql
from precis.handlers._slug_ref_shared import resolve_live_slug_ref
from precis.mcpd.verbcall import render_verb
from precis.patent.claims import classify_claim
from precis.patent.ingest import (
    AWAITING_FULLTEXT_TAG,
    FULLTEXT_UNAVAILABLE_TAG,
    ingest_patent,
)
from precis.patent.ops import (
    OpsAuthError,
    OpsClientMissing,
    OpsClientProto,
    OpsError,
    OpsHttpError,
    OpsLocalStorageError,
    OpsQuotaError,
)
from precis.patent.slug import looks_like_docdb, parse_docdb_id
from precis.patent.xml import OpsHit, parse_search_response
from precis.protocol import Handler, KindSpec, tolerates_extra_kwargs
from precis.response import Response
from precis.store import SEMANTIC_DISTANCE_FLOOR, Ref, Tag
from precis.store._mappers import _REFS_COLS_ALIASED, _row_to_ref
from precis.store.types import ChunkRow
from precis.utils import handle_registry
from precis.utils.embed_query import embed_query
from precis.utils.match_all import fold_match_all_q
from precis.utils.search_merge import (
    SearchHit,
    block_hits_to_search_hits,
    merge_and_render,
    scores_are_distances,
)
from precis.utils.text import excerpt as _excerpt

# ---------------------------------------------------------------------------
# Spec
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)

_SUPPORTED_VIEWS: tuple[str, ...] = (
    "biblio",
    "abstract",
    "description",
    "claims",
    "toc",
    "bibtex",
    "links",
)

# EPO credentials resolve through the secrets vault — the one
# genuinely-scarce gate (real credentials). The raw-root is an *incidental*
# cache dir that any host can create, so it is no longer a required env
# (factory-console slice 5): it defaults via ``config.patent_raw_root()``.
_REQUIRED_SECRETS: tuple[str, ...] = (
    "EPO_OPS_CLIENT_KEY",
    "EPO_OPS_CLIENT_SECRET",
)

# Conservative cap on local list views so the agent's context
# isn't blown by a large patent corpus.
_LIST_PAGE_LIMIT = 50

# Default page size for the OPS remote leg.
_DEFAULT_REMOTE_PAGE = 20
_OPS_STORAGE_NEXT = (
    "ask the operator to restore write access to the patent-ops cache and retry"
)


def _remote_error_label(exc: OpsError) -> str:
    """``<class>: <cause>`` for the failed-remote-leg footer and log.

    The class alone hid the cause (gr746659), so a fixed phrase names
    it. The phrase is picked from the exception *type*, never from
    ``str(exc)``: the shim's messages quote the upstream body, and a
    ``requests`` error there reads ``… for url: https://<host>/…?q=…``,
    which would put the upstream host, the query string and the
    response body into an agent-facing footer.
    """
    if isinstance(exc, OpsClientMissing):
        cause = "client not installed"
    elif isinstance(exc, OpsLocalStorageError):
        cause = "local cache unavailable"
    elif isinstance(exc, OpsAuthError):
        cause = "auth"
    elif isinstance(exc, OpsQuotaError):
        cause = "rate limit/quota"
    elif isinstance(exc, OpsHttpError):
        cause = (
            "upstream 5xx"
            if 500 <= exc.status <= 599
            else f"upstream HTTP {exc.status}"
        )
    else:
        cause = "upstream error"
    return f"{type(exc).__name__}: {cause}"


class PatentHandler(Handler):
    """Slug-addressed, read-only patent handler.

    Stored data: each patent is a ``refs`` row with kind='patent', a
    block per description paragraph and per claim, and structured
    bibliographic metadata in ``refs.meta``. The OPS XML for each
    fetched patent is mirrored on disk under
    ``$PRECIS_PATENT_RAW_ROOT/<cc>/<num>/<kind>/`` so the parser can
    be re-run without re-fetching.
    """

    #: ingest of third-party patents: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True

    spec: ClassVar[KindSpec] = KindSpec(
        kind="patent",
        title="Patent",
        description=(
            "Patent record from EPO OPS. Slug-addressed by lowercased "
            "DOCDB id (e.g. ep1234567b1). Search merges local + remote "
            'OPS hits; get {"path": "patent/get", "id": "<id>"} fetches and stores from OPS.'
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=False,
        is_numeric=False,
        id_required=False,
        # A patent is citable evidence in the document family.
        corpus_role="evidence",
        placement="corpus",
        views=_SUPPORTED_VIEWS,
        requires_secret=_REQUIRED_SECRETS,
    )

    def __init__(
        self,
        *,
        hub: Hub,
        ops: OpsClientProto | None = None,
        raw_root: Path | None = None,
    ) -> None:
        if hub.store is None:
            raise InitError("patent: store required")
        self.store = hub.store
        self.embedder = hub.embedder
        # Credential + OPS-client resolution is deferred to first use (see
        # ``ops`` / ``raw_root`` properties + ``_ensure_creds`` below)
        # rather than done here. ``EPO_OPS_CLIENT_KEY``/``SECRET`` route
        # through the secrets vault, which is a DB round trip on a cache
        # miss — a psycopg ``OperationalError`` there is NOT an ``OSError``
        # subclass, so it used to be able to escape ``__init__`` straight
        # past ``dispatch._try``'s caught tuple and take the whole MCP
        # server down on a transient vault/DB hiccup (gr343391 — the same
        # failure shape as gr341576, whose fix is
        # ``MdHandler.vector_cache``; mirrored here). Deferring means a
        # down vault only fails the first OPS-touching call (``get()`` on
        # an unseen patent, or ``search``'s remote leg) — local-only calls
        # (list, view an already-stored patent, local-only search) never
        # touch OPS and are unaffected. The outcome (success, or the
        # specific missing-secret message) is cached in
        # ``self._creds_error`` so a persistently-down vault degrades
        # every call instead of re-probing the DB each time. Test path:
        # callers pass explicit ``ops=`` / ``raw_root=`` so a fake OPS
        # client can stand in for the network — resolution never runs.
        self._ops: OpsClientProto | None = ops
        self._raw_root: Path | None = raw_root
        self._creds_resolved = ops is not None and raw_root is not None
        self._creds_error: str | None = None

    def _ensure_creds(self) -> None:
        """Resolve ``self._ops`` / ``self._raw_root`` on first use.

        Runs at most once per handler instance (see module docstring on
        ``__init__``); a failure caches its message in
        ``self._creds_error`` rather than re-probing the vault on every
        subsequent OPS-touching call.
        """
        if self._creds_resolved:
            return
        self._creds_resolved = True
        import os

        import psycopg

        from precis import secrets as _secrets
        from precis.config import patent_raw_root
        from precis.patent.ops import OpsClient

        try:
            key = _secrets.get_secret("EPO_OPS_CLIENT_KEY")
            secret = _secrets.get_secret("EPO_OPS_CLIENT_SECRET")
        except psycopg.OperationalError as exc:
            # ``get_secret`` already swallows a vault/DB hiccup
            # internally (``_reveal`` catches broadly and returns
            # ``None``) — this is a defensive second net so this
            # handler never assumes that forever (gr343391).
            log.warning(
                "patent: credential lookup hit a DB error, degrading "
                "OPS access to unavailable: %s",
                exc,
            )
            self._creds_error = f"patent: credential lookup failed ({exc})"
            return
        # The raw-root is an incidental cache dir (defaults if unset); only
        # the EPO credentials are a real gate (kind_gate already enforced
        # them via requires_secret at boot, but stay defensive against a
        # vault outage between boot and this first real use).
        if not (key and secret):
            missing = [s for s in _REQUIRED_SECRETS if not _secrets.is_available(s)]
            self._creds_error = "patent: missing " + ", ".join(missing)
            return
        if self._ops is None:
            self._ops = OpsClient(
                key=key,
                secret=secret,
                user_agent=os.environ.get("EPO_OPS_USER_AGENT"),
            )
        if self._raw_root is None:
            self._raw_root = patent_raw_root()

    @property
    def ops(self) -> OpsClientProto:
        self._ensure_creds()
        if self._ops is None:
            raise Upstream(
                self._creds_error or "patent: EPO OPS credentials unavailable",
                next="check EPO OPS credentials and quota",
            )
        return self._ops

    @property
    def raw_root(self) -> Path:
        self._ensure_creds()
        if self._raw_root is None:
            raise Upstream(
                self._creds_error or "patent: EPO OPS credentials unavailable",
                next="check EPO OPS credentials and quota",
            )
        return self._raw_root

    # ── verbs ──────────────────────────────────────────────────────────

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        limit: Any = None,
        cursor: str | None = None,
        **_kw: Any,
    ) -> Response:
        # List views — bare get() and the slash-prefixed handles.
        if id is None or id == "/" or id == "/recent":
            return self._render_list(order="recent")
        if id == "/published":
            return self._render_list(order="published")

        if not isinstance(id, str):
            raise BadInput(
                f"patent id must be a string DOCDB slug, got {type(id).__name__}",
                next='get {"path": "patent/get", "id": "ep1234567b1"}',
            )

        slug, chunk = _parse_patent_id(id)

        # Existing? Render local. Missing? Trigger ingest.
        ref = self.store.get_ref(kind="patent", id=slug)
        if ref is None:
            try:
                result = ingest_patent(
                    slug,
                    store=self.store,
                    ops=self.ops,
                    embedder=self.embedder,
                    raw_root=self.raw_root,
                )
            except OpsLocalStorageError as e:
                log.warning("patent OPS local storage failed", exc_info=True)
                raise Upstream(
                    str(e),
                    next=_OPS_STORAGE_NEXT,
                ) from e
            except OpsError as e:
                next_step = (
                    "check EPO OPS credentials and quota"
                    if isinstance(e, (OpsAuthError, OpsQuotaError))
                    else f"{render_verb('get', 'patent', id=slug)}"
                )
                raise Upstream(
                    f"could not fetch patent {slug!r} from OPS ({type(e).__name__})",
                    next=next_step,
                ) from e
            ref = self.store.get_ref(kind="patent", id=result.slug)
            if ref is None:
                # Should be unreachable — ingest commits before returning.
                raise NotFound(
                    f"patent {slug!r} ingest succeeded but ref missing",
                    next="file a gripe — the ingest ack lied about the ref",
                )

        if chunk is not None:
            return self._render_chunks(ref, chunk)

        if view is not None:
            return self._render_view(ref, view, limit=limit, cursor=cursor)

        return self._render_overview(ref)

    def search(
        self,
        *,
        q: str | None = None,
        tags: list[str] | None = None,
        scope: str | None = None,
        page_size: int = 10,
        reach: str = "both",
        mode: str | None = None,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        # Tag normalisation. Per-kind axis enforcement: closed tags
        # outside ``{SRC, CACHE}`` raise BadInput at the agent boundary.
        normalized_tags = Tag.normalize_filter(tags, kind="patent")

        # ``reach=`` picks which leg(s) run. ``'remote'`` additionally
        # filters out hits whose DOCDB id is already in the local
        # store, so the agent sees only patents it hasn't fetched yet
        # — the natural "prior-art sweep" mode. See
        # `me693699` §7.
        if reach not in ("both", "local", "remote"):
            raise BadInput(
                f"invalid reach={reach!r} - expected 'both', 'local', or 'remote'",
                next='search {"t": "patent", "q": "...", "reach": "remote"}',
            )

        scope_ref_id: int | None = None
        if scope is not None:
            scope_ref = resolve_live_slug_ref(
                self.store,
                kind="patent",
                id=scope,
                next_hint='search {"t": "patent", "q": "..."} to find one',
            )
            scope_ref_id = scope_ref.id

        # Local leg: hybrid (lex + semantic) over patent blocks.
        # Skipped when the caller asked for remote-only; scope= implies
        # local-only (searching one specific patent remotely makes no
        # sense) so the local leg always runs when scope is set.
        local_hits: list[tuple[Any, Ref, float]] = []
        local_distances = False
        if reach != "remote" or scope_ref_id is not None:
            local_query_vec: list[float] | None = None
            if q and str(q).strip() and (mode or "").strip().lower() != "lexical":
                local_query_vec = embed_query(self.embedder, q)
            local_hits = self._search_local(
                q=q,
                scope_ref_id=scope_ref_id,
                tags=normalized_tags,
                page_size=page_size,
                query_vec=local_query_vec,
                mode=mode,
            )
            local_distances = scores_are_distances(mode, local_query_vec)

        # Remote leg: only when q= or a CQL-liftable tag is present
        # AND scope is None (scope is local-only — searching one
        # specific patent doesn't make sense remotely) AND the caller
        # didn't ask for local-only.
        remote_hits: list[OpsHit] = []
        remote_error: str | None = None
        cql_used: str | None = None
        if scope_ref_id is None and reach != "local":
            try:
                cql = build_cql(q=q, tags=tags, store=self.store)
            except BadInput:
                # No q= and no liftable tag — local-only search is fine.
                cql = None
            if cql is not None:
                cql_used = cql
                try:
                    ops_response = self.ops.search(
                        cql,
                        range_start=1,
                        range_end=max(page_size, _DEFAULT_REMOTE_PAGE),
                    )
                    remote_hits, _total = parse_search_response(ops_response.xml)
                except OpsHttpError as e:
                    # HTTP 400 = OPS rejected the CQL itself (syntax,
                    # unknown field, malformed value). This is *caller*
                    # error — silently empty-ing the remote leg made
                    # the user see "no patents match" when the truth was
                    # "your query is invalid". Surface the upstream
                    # complaint so they can fix the query. Other HTTP
                    # failures (5xx, 403 quota, network) stay best-
                    # effort below — UNLESS reach='remote', where the
                    # remote leg is the *entire* search (see :262, the
                    # local leg never ran) and swallowing it renders
                    # indistinguishable from a genuine zero-result
                    # search (gr340056).
                    if e.status == 400:
                        raise BadInput(
                            f"OPS rejected the CQL query "
                            f"{cql!r}: {e.body_preview[:300]}",
                            next=(
                                "bare phrases auto-promote to "
                                '(ti="..." OR ab="..."); for explicit '
                                "CQL use field=value with OPS field names "
                                "(ti / ab / pa / pact / cpc / ipc / pd / "
                                "famn). Reference: "
                                "https://worldwide.espacenet.com/help. "
                                'Skill: get {"path": "skill/get", "id": "precis-patent-help"}'
                            ),
                        ) from e
                    if reach == "remote":
                        raise Upstream(
                            f"remote OPS search failed ({type(e).__name__}, "
                            f"HTTP {e.status}): {e}",
                            next="retry shortly, or check EPO OPS status",
                        ) from e
                    remote_error = _remote_error_label(e)
                    remote_hits = []
                except OpsError as e:
                    # Network/auth/quota — best-effort when there's a
                    # local leg to fall back on (reach='both'): the
                    # remote leg empties rather than failing the whole
                    # search, but failures must NOT masquerade as "no
                    # patents matched" — record ``remote_error`` so the
                    # response marks the leg as failed (gr648500) and
                    # log so a misconfigured sweep is diagnosable.
                    # reach='remote' skips the local leg entirely
                    # (:262) — an OPS failure there IS the whole
                    # search, so it must not render as an ordinary
                    # zero-result response (gr340056).
                    if reach == "remote":
                        if isinstance(e, OpsLocalStorageError):
                            raise Upstream(str(e), next=_OPS_STORAGE_NEXT) from e
                        raise Upstream(
                            f"remote OPS search failed ({type(e).__name__}): {e}",
                            next=("retry shortly, or check EPO OPS credentials/quota"),
                        ) from e
                    remote_error = _remote_error_label(e)
                    remote_hits = []
                if remote_error is not None:
                    log.warning(
                        "patent remote search leg failed (%s); "
                        "returning local-only results",
                        remote_error,
                    )

        # reach='remote' — dedupe against local so the caller sees
        # only patents they haven't fetched yet. One point lookup per
        # remote hit; the OPS page size caps this at a few dozen.
        if reach == "remote" and remote_hits:
            remote_hits = [
                h
                for h in remote_hits
                if self.store.get_ref(kind="patent", id=h.docdb_id) is None
            ]

        response = self._render_search_response(
            q=q,
            cql=cql_used,
            local_hits=local_hits,
            remote_hits=remote_hits,
            remote_error=remote_error,
            page_size=page_size,
            score_is_distance=local_distances,
        )

        # DOCDB-shaped query that found nothing → mirror paper's
        # DOI-shape branch (paper.py:397-426): the caller is hunting
        # for a specific publication, not running a topic search.
        # Route them at the finding-chase + OPS fetch pipeline so the
        # next step is a single action, not 3-5 keyword retries.
        if not local_hits and not remote_hits and q is not None and looks_like_docdb(q):
            from precis.utils.next_block import render_next_section

            docdb = re.sub(r"[\s.]", "", q.lower())
            trailer = render_next_section(
                [
                    (
                        f"{render_verb('get', 'patent', id=docdb)}",
                        "fetch this patent from OPS directly",
                    ),
                    (
                        f"{render_verb('put', 'finding', title='<short claim>', body='<claim + setup>', cited_in=f'patent:{docdb}', scope={'...': '...'})}",
                        "register as a chase target if OPS doesn't have it",
                    ),
                ]
            )
            response = Response(
                body=response.body + "\n\n" + trailer,
                cost=response.cost,
                result_count=response.result_count,
                result_ids=response.result_ids,
            )

        return response

    @tolerates_extra_kwargs
    def put(self, **_kw: Any) -> Response:
        # Unconditional reject regardless of what's in ``_kw`` (gr334695:
        # opted out of the dispatch strictness gate on purpose, so the
        # domain-specific "read-only" message below always wins over a
        # generic "unrecognized kwarg" one).
        raise Unsupported(
            "patent kind is read-only",
            next=(
                'use get {"path": "patent/get", "id": "<docdb-slug>"} to fetch a '
                'patent from OPS, or search {"t": "patent", "q": "..."} '
                "to find one"
            ),
        )

    # ── search-helper internals ────────────────────────────────────────

    def _search_local(
        self,
        *,
        q: str | None,
        scope_ref_id: int | None,
        tags: list[str] | None,
        page_size: int,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        hard_cut: bool = False,
    ) -> list[tuple[Any, Ref, float]]:
        """Run the mode-dispatched lex/semantic search over patent blocks.

        Returns an empty list when q= is empty AND no scope/tags are
        set — there's nothing to rank against.

        ``query_vec=`` arrives caller-resolved (the runtime cross-kind
        dispatcher pre-supplies it to avoid an embed_one(q) per kind in
        the fan-out): ``None`` here means the lexical leg, never "embed
        now" — a retry inside this helper would hand the store a vector
        the caller's ``scores_are_distances`` flag doesn't know about
        (gr614312).
        ``mode='lexical'`` forces the keyword leg (no embed).
        ``hard_cut`` drops uncorroborated semantic hits past the shared
        query-relative gap/corpus boundary; the cross-kind stream sets it.
        """
        if not (q and q.strip()):
            return []
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        return self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind="patent",
            scope_ref_id=scope_ref_id,
            tags=tags,
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
            semantic_only_cut=hard_cut,
        )

    # ── rendering helpers ──────────────────────────────────────────────

    def _render_list(self, *, order: str) -> Response:
        """List local patents — by ingest time or publication date."""
        if order == "published":
            refs = self._list_by_publication_date(limit=_LIST_PAGE_LIMIT)
            heading = f"# {len(refs)} patent{'s' if len(refs) != 1 else ''} (by publication date)"
        else:
            refs = self.store.list_refs(kind="patent", limit=_LIST_PAGE_LIMIT)
            heading = f"# {len(refs)} patent{'s' if len(refs) != 1 else ''} (most recently ingested)"

        if not refs:
            return Response(
                body=(
                    "no patents ingested yet - "
                    'use `get {"path": "patent/get", "id": "ep1234567b1"}` to ingest one'
                )
            )

        lines = [heading]
        table_rows = []
        for r in refs:
            meta = r.meta or {}
            pub = meta.get("publication_date") or "?"
            applicants = (
                ", ".join(
                    a.get("name", "")
                    for a in meta.get("applicants", [])
                    if isinstance(a, dict)
                )[:40]
                or "?"
            )
            table_rows.append(
                {
                    "slug": r.slug or "?",
                    "published": pub,
                    "applicants": applicants,
                    "title": (r.title or "")[:80],
                }
            )
        lines.append(
            render_agent_table(
                table_rows, schema=["slug", "published", "applicants", "title"]
            )
        )

        body = "\n".join(lines)
        return Response(body=body)

    def _list_by_publication_date(self, *, limit: int) -> list[Ref]:
        """List patents sorted by ``meta->>'publication_date' DESC, cite_key ASC``.

        Stable secondary sort on cite_key — matches the spec's
        confirmed tie-break rule. v2 has no ``refs.slug`` column; the
        cite_key handle comes from ``ref_identifiers``, so
        the ORDER BY plumbs through that lookup.
        """
        sql = f"""
            SELECT {_REFS_COLS_ALIASED}
            FROM   refs r
            WHERE  r.kind = 'patent' AND r.retired_at IS NULL
            ORDER BY (r.meta->>'publication_date') DESC NULLS LAST,
                     (SELECT id_value FROM ref_identifiers
                       WHERE ref_id = r.ref_id AND id_kind = 'cite_key'
                       ORDER BY created_at, id_value LIMIT 1) ASC
            LIMIT  %s
        """
        with self.store.pool.connection() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [_row_to_ref(r) for r in rows]

    def _render_overview(self, ref: Ref) -> Response:
        meta = ref.meta or {}
        slug = ref.slug or "?"
        handle = handle_registry.format_handle("patent", ref.id)
        pub_date = meta.get("publication_date")
        family = meta.get("family_id")
        applicants = ", ".join(
            a.get("name", "") for a in meta.get("applicants", []) if isinstance(a, dict)
        )
        cpc = meta.get("cpc_classes") or []

        lines = [f"# {handle}", f"_{ref.title}_"]
        if applicants:
            lines.append(applicants)
        bib_line: list[str] = []
        if pub_date:
            bib_line.append(f"published: {pub_date}")
        if family:
            bib_line.append(f"family: {family}")
        if bib_line:
            lines.append(" · ".join(bib_line))
        if cpc:
            lines.append(f"CPC: {', '.join(cpc[:5])}")
        # Full-text status. Silent for fully-ingested patents —
        # agents discover the ``~N`` chunk range via views. Surfaces
        # one sentence only when OPS didn't serve description or
        # claims at ingest time, so the agent knows what happened
        # and whether to expect an auto-retry.
        ref_tags = self.store.tags_for(ref.id)
        open_tags = {t.value for t in ref_tags if t.namespace == "open"}
        if FULLTEXT_UNAVAILABLE_TAG in open_tags:
            lines.append("")
            lines.append(
                "_full text unavailable from OPS - "
                "searchable by abstract + biblio only_"
            )
        elif AWAITING_FULLTEXT_TAG in open_tags:
            retry_at = meta.get("fulltext_retry_at") or ""
            when = retry_at[:10] if retry_at else "soon"
            lines.append("")
            lines.append(
                f"_full text not yet indexed by OPS - queued for auto-retry on {when}_"
            )

        # gr515633: the categorizer hint line — for patents this is the
        # topic: axis (ref-level axes claim papers only); marked as a
        # machine filter hint, not curated truth.
        from precis.categorizers import ref_hint_line

        hint = ref_hint_line(self.store, ref, tags=ref_tags)
        if hint:
            lines.append(hint)

        abstract = meta.get("abstract")
        if abstract:
            lines.append("")
            lines.append(_excerpt(str(abstract), limit=500))

        # Espacenet attribution footer (legal-attribution rule).
        lines.append("")
        lines.append(f"_Source: EPO OPS - {_espacenet_url(slug, family_id=family)}_")
        return Response(body="\n".join(lines))

    def _render_view(
        self, ref: Ref, view: str, *, limit: Any = None, cursor: str | None = None
    ) -> Response:
        meta = ref.meta or {}
        slug = ref.slug or "?"
        handle = handle_registry.format_handle("patent", ref.id)

        if view == "abstract":
            abstract = meta.get("abstract")
            if not abstract:
                return Response(body=f"no abstract on file for {slug}")
            return Response(body=str(abstract))

        if view == "biblio":
            return Response(body=_format_biblio(ref, meta))

        if view in ("description", "claims"):
            blocks = self.store.chunks.list_chunks_for_ref(ref.id)
            if not blocks:
                return Response(body=f"no body blocks stored for {slug}")
            want = "claim" if view == "claims" else "description"
            # Blocks ingested since slice 1 carry a ``patent_block`` meta
            # marker (me690333); filter to the
            # requested section, and prefix each claim with its number +
            # independent/dependent structure. Patents ingested before the
            # marker have none — fall back to the historical full dump so
            # they still render (a re-get re-ingests with markers).
            marked = [b for b in blocks if (b.meta or {}).get("patent_block")]
            selected = (
                [b for b in blocks if (b.meta or {}).get("patent_block") == want]
                if marked
                else blocks
            )
            section = "Description" if view == "description" else "Claims"
            lines = [f"# {handle} - {section}"]
            for b in selected:
                if want == "claim" and marked:
                    number, shape = _claim_label(b)
                    lines.append(f"**Claim {number}** ({shape}):")
                lines.append(b.text)
                lines.append("")
            return Response(body="\n".join(lines).rstrip())

        if view == "toc":
            return self._render_toc(ref, handle=handle)

        if view == "bibtex":
            return Response(body=_format_bibtex(ref, meta))

        if view == "links":
            # Graph-completeness audit item 1 (OPEN-ITEMS.md 🕸️) — sweep of
            # every Handler-direct kind alongside the paper fix.
            # args={'limit'|'cursor'} page it (gr627629).
            from precis.handlers._links_render import render_links_view

            return render_links_view(
                self.store,
                ref,
                sense="patent",
                limit=limit,
                cursor=cursor,
            )

        raise Unsupported(
            f"unknown view {view!r} for the patent kind",
            options=list(_SUPPORTED_VIEWS),
            next=f"see precis-patent-help - try views: {', '.join(_SUPPORTED_VIEWS)}",
        )

    def _render_toc(self, ref: Ref, *, handle: str) -> Response:
        """``view='toc'`` — a structural map: the description block range
        and one row per claim (number + independent/dependent shape), so a
        caller can pick a ``~N..M`` range without dumping a section
        (gr489412 — agents kept guessing 'toc' from the paper surface)."""
        slug = ref.slug or "?"
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        if not blocks:
            return Response(body=f"no body blocks stored for {slug}")
        lines = [f"# {handle} — TOC ({len(blocks)} blocks)"]
        marked = [b for b in blocks if (b.meta or {}).get("patent_block")]
        if marked:
            desc = [b for b in marked if b.meta["patent_block"] == "description"]
            claims = [b for b in marked if b.meta["patent_block"] == "claim"]
            if desc:
                lines.append(
                    f"  ~{desc[0].ord}..{desc[-1].ord}  "
                    f"description ({len(desc)} paragraphs)"
                )
            for b in claims:
                number, shape = _claim_label(b)
                lines.append(f"  ~{b.ord}  claim {number} ({shape})")
            unmarked = [b for b in blocks if not (b.meta or {}).get("patent_block")]
            if unmarked:
                lines.append(
                    f"  ~{unmarked[0].ord}..{unmarked[-1].ord}  "
                    f"unmarked blocks ({len(unmarked)})"
                )
        else:
            # Pre-marker ingest — no claim structure to enumerate.
            lines.append(
                f"  ~{blocks[0].ord}..{blocks[-1].ord}  "
                "(no block markers — view='description' / 'claims' dump "
                "the sections; a re-ingest restores markers)"
            )
        lines.append("")
        lines.append(
            f"read a range: {render_verb('get', 'patent', id=f'{slug}~LO..HI')}; "
            "whole sections: view='description' / 'claims'"
        )
        return Response(body="\n".join(lines))

    def _render_chunks(self, ref: Ref, chunk: tuple[int, int]) -> Response:
        lo, hi = chunk
        handle = handle_registry.format_handle("patent", ref.id)
        blocks = self.store.chunks.list_chunks_for_ref(ref.id, pos_range=(lo, hi))
        if not blocks:
            total = self.store.chunks.count_chunks(ref.id)
            raise NotFound(
                f"no blocks in {ref.slug} for range ~{lo}..{hi}"
                + (
                    f" — {ref.slug} has {total} blocks, valid: ~0..{total - 1}"
                    if total
                    else f" — {ref.slug} has no body blocks"
                ),
                next=(
                    f"{render_verb('get', None, id=f'{handle}~{max(0, total - 10)}..{total - 1}')}"
                    if total
                    else f"{render_verb('get', None, id=handle)}"
                ),
            )
        slug = ref.slug or "?"
        lines: list[str] = []
        for b in blocks:
            lines.append(
                f"# {handle_registry.chunk_head_label(ref.kind, b.id, b.ord, slug)}"
            )
            lines.append(b.text)
            lines.append("")
        return Response(body="\n".join(lines).rstrip())

    def _render_search_response(
        self,
        *,
        q: str | None,
        cql: str | None,
        local_hits: list[tuple[Any, Ref, float]],
        remote_hits: list[OpsHit],
        page_size: int,
        remote_error: str | None = None,
        score_is_distance: bool = False,
    ) -> Response:
        """Merge local + remote hits into one rendered response.

        Delegates to :func:`merge_and_render` so the rank-dedupe-
        label-render pipeline is shared with cross-kind search.
        Local hits keep priority (mode='priority'); remote hits
        whose DOCDB id is already present locally drop via the
        ``dedupe_key`` field rather than the previous bespoke
        ``local_slugs`` set.
        """
        # ``ref_level_dedupe=True`` collapses the local stream's
        # dedup identity to the DOCDB slug (one identity per
        # patent ref, not per block) so the OPS remote stream's
        # ``dedupe_key='patent:<docdb>'`` matches and remote rows
        # for already-local patents drop. Block-level dedup would
        # never collide with the ref-keyed remote stream.
        local_stream: list[SearchHit] = block_hits_to_search_hits(
            local_hits,
            kind="patent",
            reach="local",
            excerpt=200,
            ref_level_dedupe=True,
            score_is_distance=score_is_distance,
        )
        remote_stream: list[SearchHit] = [
            _ops_hit_to_search_hit(h) for h in remote_hits
        ]

        response = merge_and_render(
            [local_stream, remote_stream],
            page_size=page_size,
            query=q or cql,
            header_noun="patent hit",
            mode="priority",
            empty_body=f"no patents match {(q or cql or '(no query)')!r}",
        )

        # Espacenet attribution for the search itself.
        if cql:
            response = Response(
                body=response.body
                + f"\n\n_See Espacenet: {_espacenet_search_url(cql)}_",
                cost=response.cost,
                result_count=response.result_count,
                result_ids=response.result_ids,
            )
        if remote_error is not None:
            # In-band marker: a failed remote leg must render
            # distinguishably from a remote leg that ran and found
            # nothing (gr648500 — reach='both' used to drop the leg
            # silently, so "all hits [local]" looked like a genuine
            # zero-remote-hit answer).
            response = Response(
                body=response.body + f"\n\n_remote OPS leg failed ({remote_error}) - "
                "local hits only; retry shortly or check EPO OPS status_",
                cost=response.cost,
                result_count=response.result_count,
                result_ids=response.result_ids,
            )
        return response

    # ── search_hits: structured form for cross-kind merge ──────────

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        tags: list[str] | None = None,
        page_size: int = 10,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        """Local-only block-level search returned as ``SearchHit``s.

        Cross-kind merge intentionally skips the OPS remote leg —
        upstream calls cost money and shouldn't fire on every
        cross-kind search. Operators who want OPS hits run the
        single-kind ``search(kind='patent', q=...)`` directly.

        ``query_vec=`` may be pre-supplied by the runtime cross-kind
        dispatcher (computed once for all kinds).
        """
        if not (q and q.strip()):
            return []
        normalized_tags = Tag.normalize_filter(tags, kind="patent")
        # Resolve the vector here (not inside ``_search_local``) so the
        # distance flag below knows whether the semantic leg ran.
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        elif query_vec is None:
            query_vec = embed_query(self.embedder, q)
        triples = self._search_local(
            q=q,
            scope_ref_id=None,
            tags=normalized_tags,
            page_size=page_size,
            query_vec=query_vec,
            mode=mode,
            hard_cut=True,
        )
        return block_hits_to_search_hits(
            triples,
            kind="patent",
            score_is_distance=scores_are_distances(mode, query_vec),
        )


# ---------------------------------------------------------------------------
# Slug + chunk parsing
# ---------------------------------------------------------------------------

# DOCDB slug at the agent boundary. We reuse the same DOCDB regex
# the parser exposes; here we just split slug from optional chunk
# selector. (Path-form views like ``slug/abstract`` are not
# supported in phase 1 — use the ``view=`` kwarg instead.)
_CHUNK_RE = re.compile(r"^(\d+)$")
_RANGE_RE = re.compile(r"^(\d+)\.\.(\d+)$")


def _parse_patent_id(raw: str) -> tuple[str, tuple[int, int] | None]:
    """Split ``raw`` into ``(slug, chunk_range)``.

    Recognised forms:
        ``ep1234567b1``         → (slug, None)
        ``ep1234567b1~5``       → (slug, (5, 5))
        ``ep1234567b1~5..12``   → (slug, (5, 12))

    Validates ``slug`` via ``parse_docdb_id`` so the agent gets the
    same recovery hint shape on bad ids whether they call ``get``
    directly or pass through ``search(scope=...)``.
    """
    slug_part, _, chunk_part = raw.partition("~")
    docdb = parse_docdb_id(slug_part)
    slug = docdb.slug

    if not chunk_part:
        return slug, None

    rm = _RANGE_RE.match(chunk_part)
    if rm is not None:
        lo, hi = int(rm.group(1)), int(rm.group(2))
        if lo > hi:
            raise BadInput(
                f"invalid chunk range ~{lo}..{hi} (lo > hi)",
                next=f"try {slug}~{hi}..{lo}",
            )
        return slug, (lo, hi)

    cm = _CHUNK_RE.match(chunk_part)
    if cm is not None:
        n = int(cm.group(1))
        return slug, (n, n)

    raise BadInput(
        f"invalid chunk selector {chunk_part!r}",
        next=f"try {slug}~5 or {slug}~5..12",
    )


# ---------------------------------------------------------------------------
# Render helpers
# ---------------------------------------------------------------------------


def _ops_hit_to_search_hit(hit: OpsHit) -> SearchHit:
    """Adapt an OPS remote-search hit into a ``SearchHit``.

    ``reach='ops'`` so the renderer marks remote rows with
    ``[ops]`` (mirroring the local rows' ``[local]`` marker).
    The DOCDB id becomes both the ``slug`` (for the citation
    handle) and the ``dedupe_key`` (so a remote hit that's
    already in the local store drops in priority-merge mode).
    """
    applicants = ", ".join(hit.applicants[:2])
    pub = hit.publication_date or ""
    extras: tuple[str, ...] = ()
    if applicants or pub:
        extras = (" · ".join(p for p in (applicants, pub) if p),)
    return SearchHit(
        # OPS doesn't return a relevance score, so use a sentinel
        # zero — the rank position within the remote stream is the
        # only ranking signal merge_and_render uses anyway in
        # priority mode.
        score=0.0,
        kind="patent",
        slug=hit.docdb_id,
        title=hit.title,
        preview=hit.abstract_preview or "",
        reach="ops",
        extra_lines=extras,
        dedupe_key=f"patent:{hit.docdb_id}",
    )


def _claim_label(block: ChunkRow) -> tuple[str, str]:
    """Use the current classifier for previously ingested claim text."""
    meta = block.meta or {}
    number = meta.get("claim_number")
    if type(number) is int and number > 0:
        structure = classify_claim(block.text, number)
        independent, deps = structure.independent, structure.depends_on
    else:
        independent = bool(meta.get("claim_independent"))
        deps = meta.get("depends_on") or []
    if independent:
        shape = "independent"
    else:
        shape = (
            "depends on claim " + ", ".join(str(d) for d in deps)
            if deps
            else "dependent"
        )
    return str(number), shape


def _format_biblio(ref: Ref, meta: dict[str, Any]) -> str:
    slug = ref.slug or "?"
    handle = handle_registry.format_handle("patent", ref.id)
    lines = [f"# {handle} - Bibliographic data", f"_{ref.title}_", ""]
    pairs: list[tuple[str, str]] = []
    pairs.append(("DOCDB id", slug.upper()))
    if meta.get("publication_date"):
        pairs.append(("Published", str(meta["publication_date"])))
    if meta.get("application_date"):
        pairs.append(("Applied", str(meta["application_date"])))
    if meta.get("family_id"):
        pairs.append(("Family id", str(meta["family_id"])))
    if meta.get("country"):
        pairs.append(("Country", str(meta["country"]).upper()))
    if meta.get("kind_code"):
        pairs.append(("Kind", str(meta["kind_code"]).upper()))
    apps = meta.get("applicants") or []
    if apps:
        pairs.append(
            (
                "Applicants",
                "; ".join(a.get("name", "") for a in apps if isinstance(a, dict)),
            )
        )
    invs = meta.get("inventors") or []
    if invs:
        pairs.append(
            (
                "Inventors",
                "; ".join(a.get("name", "") for a in invs if isinstance(a, dict)),
            )
        )
    cpc = meta.get("cpc_classes") or []
    if cpc:
        pairs.append(("CPC", ", ".join(cpc)))
    ipc = meta.get("ipc_classes") or []
    if ipc:
        pairs.append(("IPC", ", ".join(ipc)))
    width = max(len(k) for k, _ in pairs) if pairs else 0
    for k, v in pairs:
        lines.append(f"  {k:<{width}}  {v}")
    return "\n".join(lines)


def _format_bibtex(ref: Ref, meta: dict[str, Any]) -> str:
    """Minimal BibTeX entry for a patent (``@misc`` with type=patent)."""
    slug = ref.slug or "?"
    pub_date = str(meta.get("publication_date") or "")
    year = pub_date[:4] if len(pub_date) >= 4 else ""
    apps = meta.get("applicants") or []
    author = " and ".join(a.get("name", "") for a in apps if isinstance(a, dict))
    lines = [
        f"@misc{{{slug},",
        f"  title  = {{{ref.title}}},",
    ]
    if author:
        lines.append(f"  author = {{{author}}},")
    if year:
        lines.append(f"  year   = {{{year}}},")
    lines.append("  note   = {Patent " + slug.upper() + "},")
    lines.append(
        f"  url    = {{{_espacenet_url(slug, family_id=meta.get('family_id'))}}},"
    )
    lines.append("}")
    return "\n".join(lines)


def _espacenet_url(slug: str, *, family_id: str | None) -> str:
    """Espacenet deep-link for a single record."""
    if family_id:
        return (
            f"https://worldwide.espacenet.com/patent/search/family/"
            f"{family_id}/publication/{slug.upper()}"
        )
    return f"https://worldwide.espacenet.com/patent/search?q={slug.upper()}"


def _espacenet_search_url(cql: str) -> str:
    from urllib.parse import quote

    return f"https://worldwide.espacenet.com/patent/search?q={quote(cql)}"


__all__ = ["PatentHandler"]
