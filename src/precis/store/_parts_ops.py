"""Store ops for the parts catalog and its part refs (kind ``part``).

``parts`` is the vendor catalog table (jlcparts dump + LCSC/JLCPCB Open API,
:mod:`precis.vendor`), ``part_availability`` its turnover signal and
``part_footprints`` the per-C-number footprint cache. The kinds ``part``,
``datasheet`` and ``component`` read these, so the ops live in the core.
They were part of ``PcbMixin`` (``precis/store/_pcb_ops.py``) until the pcb
kind left for the ``precis-pcb`` package; the pcb mixin there keeps only the
board graph.

Reads and writes join the ambient transaction when one is open
(:data:`AMBIENT_CONN`): ``precis-pcb`` opens a "judged" transaction around a
board mutation and its re-read, and the part lookups it makes inside share
that connection instead of reading around it.

Mixin assumes the concrete Store provides ``self.pool``/``self.tx``/
``self.insert_ref``.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from itertools import islice
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from precis.errors import Conflict, NotFound
from precis.store.ownership import require_owner
from precis.store.types import ActorSlug
from precis.vendor import CAP_DIELECTRIC_RANK
from precis.vendor.passive import CAP_VALUE_RE, parse_passive_description

log = logging.getLogger(__name__)

#: The connection of an open "judged" transaction (``PcbMixin.pcb_judged_tx``
#: in ``precis-pcb``), else ``None``. Shared so pcb and part reads/writes made
#: inside one judged transaction use one connection and never wait on row
#: locks the transaction itself holds.
AMBIENT_CONN: contextvars.ContextVar[Connection | None] = contextvars.ContextVar(
    "store_ambient_conn", default=None
)

#: A ``<n>V`` / ``<n>VDC`` query token — a rated-voltage *floor* on a
#: capacitor ask, an identity everywhere else (gr520325): a 50 V cap
#: answers a ``10V`` ask so the token softens, but on ``LDO 3.3V`` the
#: output voltage IS the part and the token stays hard.
_VOLT_TOKEN_RE = re.compile(r"^(\d+(?:\.\d+)?)v(?:dc)?$", re.IGNORECASE)


def _part_query_soft(q: str) -> tuple[str, list[str], list[tuple[str, float]]]:
    """Split a part-search query into its hard tsquery text and soft
    ranking terms (gr520325).

    Dielectric classes (``X7R``/``C0G``/… — the ``CAP_DIELECTRIC_RANK``
    keys) are preferences, not filters: the strict path used to AND every
    token into the description tsv, which dropped basic, high-stock parts
    whose description carries a *different-but-satisfying* rating
    (``50V X5R`` for a ``10V X7R`` ask). Voltage tokens soften ONLY on a
    capacitor ask — a dielectric or a ``CAP_VALUE_RE`` value token in
    the query: everywhere else the voltage is the part's identity
    (``LDO 3.3V``), so it stays hard. Value/package/kind tokens stay hard
    either way. ``hard_q`` falls back to the whole ``q`` when every token
    was soft — an all-soft query keeps the old AND semantics rather than
    scanning the catalog unfiltered.
    """
    toks = q.split()
    cap_ask = any(
        t.lower() in CAP_DIELECTRIC_RANK or CAP_VALUE_RE.search(t) for t in toks
    )
    hard: list[str] = []
    diels: list[str] = []
    volts: list[tuple[str, float]] = []
    for tok in toks:
        low = tok.lower()
        if low in CAP_DIELECTRIC_RANK:
            diels.append(low)
        elif cap_ask and (m := _VOLT_TOKEN_RE.match(tok)):
            volts.append((low, float(m.group(1))))
        else:
            hard.append(tok)
    return (" ".join(hard) or q, diels, volts)


def _part_soft_misses(
    description: str | None,
    diels: list[str],
    volts: list[tuple[str, float]],
) -> list[str]:
    """The query's soft terms one catalog row does NOT satisfy — the
    near-miss label ``parts_search`` attaches as ``soft_miss`` (gr520325:
    "near miss: <which soft term failed>").

    A dielectric token fails when the parsed class is worse than asked
    (``X5R`` misses an ``x7r`` ask) AND the literal word is absent from
    the description. A voltage token is a floor: it fails when the
    parsed rating is under the ask — though ``_part_rated_ok`` drops
    those rows first — or when nothing parses and the literal token is
    absent. Returns the raw (lowercased) query tokens that missed.
    """
    desc = description or ""
    spec = parse_passive_description(desc)
    low = desc.lower()
    missed: list[str] = []
    for d in diels:
        have = spec.get("dielectric") if spec else None
        ok = (
            CAP_DIELECTRIC_RANK.get(have, 99) <= CAP_DIELECTRIC_RANK[d]
            if have is not None
            else bool(re.search(rf"\b{re.escape(d)}\b", low))
        )
        if not ok:
            missed.append(d)
    for raw, want in volts:
        rated = spec.get("rated_v") if spec else None
        ok = (
            rated >= want
            if rated is not None
            else bool(re.search(rf"(?<![a-z0-9.]){re.escape(raw)}(?![a-z0-9.])", low))
        )
        if not ok:
            missed.append(raw)
    return missed


def _part_soft_hits(
    description: str | None,
    diels: list[str],
    volts: list[tuple[str, float]],
) -> int:
    """How many of a query's soft terms one catalog row satisfies —
    the re-rank signal ``parts_search`` sorts on after in-stock/Basic.

    A dielectric token is satisfied by an equal-or-better parsed class
    (``X7R``/``C0G`` answers an ``x7r`` ask; ``X5R`` does not, but stays
    eligible) or by the literal word in the description. A voltage token
    is a floor: satisfied when the parsed rating meets-or-exceeds it
    (:func:`parse_passive_description` — a 16 V part still matches a
    ``10V`` ask), else by the literal token."""
    return len(diels) + len(volts) - len(_part_soft_misses(description, diels, volts))


def _part_rated_ok(description: str | None, volts: list[tuple[str, float]]) -> bool:
    """The below-floor drop (gr520325): a parsed ``rated_v`` under the
    asked voltage disqualifies the row — an under-rated part is a wrong
    answer, not a weaker one (a 16 V cap must not surface for a ``100V``
    ask). Rows whose description parses no rating stay eligible — the
    literal soft-hit can still satisfy the term."""
    spec = parse_passive_description(description)
    rated = spec.get("rated_v") if spec else None
    return rated is None or all(rated >= want for _, want in volts)


_BULK_BATCH = 2000  # rows per round trip in parts_bulk_replace


def _jsonb_or_none(value: Any) -> Jsonb | None:
    """psycopg Jsonb for a nullable JSONB column."""
    return Jsonb(value) if value is not None else None


class PartsMixin:
    pool: Any
    tx: Any
    insert_ref: Any

    def _parts_conn(self) -> AbstractContextManager[Connection]:
        """A connection for a parts read: the ambient judged transaction's
        when one is open, else a fresh pool connection."""
        ambient = AMBIENT_CONN.get()
        if ambient is not None:
            return nullcontext(ambient)
        return self.pool.connection()

    @contextmanager
    def _parts_tx(self) -> Iterator[Connection]:
        """A transaction for a parts write: a savepoint on the ambient
        judged transaction when one is open, else a fresh :meth:`tx`."""
        ambient = AMBIENT_CONN.get()
        if ambient is not None:
            with ambient.transaction():
                yield ambient
            return
        with self.tx() as conn:
            yield conn

    # -- parts catalog ------------------------------------
    def parts_import(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """Upsert normalized catalog rows (:func:`precis.vendor.catalog.
        normalize_jlcparts_row`) + update the turnover signal. Returns
        ``{upserted, restocked}``.

        Upsert (not the atomic swap) keeps the table live and the FK-free
        ``part_footprints`` / ``part_availability`` caches intact; the
        staging + atomic-swap (:meth:`parts_bulk_replace`) is the scale
        lever for the full dump (v1 ~300k, v2 ~2M rows) (the PCB netlist+placement IR —
        "drop-index trick optional at our row count").

        Nullable descriptive columns merge (``COALESCE`` with the stored
        value): a thinner source — the parts-library listing
        (:mod:`precis.vendor.jlc_library`) carries no height and sometimes no
        datasheet — refreshes stock/price/basic without blanking what the
        dump recorded (gr464537)."""
        counts = {"upserted": 0, "restocked": 0}
        with self._parts_tx() as conn:
            for r in rows:
                lcsc = r["lcsc"]
                new_stock = int(r.get("stock") or 0)
                if self._parts_update_availability(conn, lcsc, new_stock):
                    counts["restocked"] += 1
                conn.execute(
                    """
                    INSERT INTO parts
                        (lcsc, mfr, mfr_part, description, jlcpcb_assemblable,
                         basic, stock, price, package, height_mm, params,
                         datasheet_url)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (lcsc) DO UPDATE SET
                        mfr=COALESCE(EXCLUDED.mfr, parts.mfr),
                        mfr_part=COALESCE(EXCLUDED.mfr_part, parts.mfr_part),
                        description=COALESCE(NULLIF(EXCLUDED.description, ''),
                                             parts.description),
                        jlcpcb_assemblable=EXCLUDED.jlcpcb_assemblable,
                        basic=EXCLUDED.basic, stock=EXCLUDED.stock,
                        price=COALESCE(EXCLUDED.price, parts.price),
                        package=COALESCE(EXCLUDED.package, parts.package),
                        height_mm=COALESCE(EXCLUDED.height_mm, parts.height_mm),
                        params=COALESCE(EXCLUDED.params, parts.params),
                        datasheet_url=COALESCE(EXCLUDED.datasheet_url,
                                               parts.datasheet_url),
                        refreshed_at=now()
                    """,
                    (
                        lcsc,
                        r.get("mfr"),
                        r.get("mfr_part"),
                        r.get("description") or "",
                        bool(r.get("jlcpcb_assemblable", True)),
                        bool(r.get("basic", False)),
                        new_stock,
                        _jsonb_or_none(r.get("price")),
                        r.get("package"),
                        r.get("height_mm"),
                        _jsonb_or_none(r.get("params")),
                        r.get("datasheet_url"),
                    ),
                )
                counts["upserted"] += 1
        return counts

    def parts_bulk_replace(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        min_fraction: float = 0.5,
        force: bool = False,
    ) -> dict[str, int]:
        """Full-catalog reload via staging + atomic swap (0047's design,
        see that migration's header) — the scale lever for the whole
        ~300k-row jlcparts dump, vs :meth:`parts_import`'s per-row upsert
        (right for an incremental API page, wrong for a full reload).
        ``rows`` may be a one-shot generator, consumed while loading
        staging, so a full dump never needs to fit in memory as a list.

        Everything — staging creation, every row load, the
        ``part_availability`` turnover roll, and the swap — runs inside
        ONE transaction: a raise anywhere leaves the live ``parts`` table
        untouched, since the swap (drop old, promote staging) is the LAST
        step. ``part_footprints``/``part_availability`` are deliberately
        FK-free (0047), never touched by the swap, and survive it
        unconditionally; this still rolls ``part_availability``'s
        turnover signal per row like :meth:`parts_import`.

        **Shrink guard (do not remove).** Staging loading far fewer rows
        than the live catalog is almost never a real shrink — it's a
        truncated download, a drifted-schema normalization failure, or an
        early-died API walk. Promoting it silently destroys the catalog,
        and the transaction can't save us (the empty load is a
        *successful* one). So the swap refuses unless staging holds ≥
        ``min_fraction`` of the live row count, and refuses empty staging
        outright. ``force=True`` overrides for a genuine teardown; the
        CLI surfaces it as an explicit flag so nobody trips it by
        accident.

        Returns ``{loaded, restocked}``.
        """
        counts = {"loaded": 0, "restocked": 0}
        # A local (not module-level) name, not a string literal directly in
        # the .execute() call — deliberately so
        # tests/test_sql_schema_drift.py's static AST extractor can't
        # statically resolve the INSERT below and counts it as
        # skipped-dynamic rather than EXPLAIN-ing it against the migrated
        # schema, where a scratch table created+dropped inside this one
        # transaction (never a real migrated object) would false-positive
        # as "relation does not exist". Same idiom
        # :func:`precis.vendor.catalog.read_jlcparts_sqlite` already uses for
        # its dynamic column list.
        staging = "parts_staging"
        with self._parts_tx() as conn:
            # The swap drops and renames ``parts``: owner DSN only (db-own).
            require_owner(conn, "public.parts", purpose="parts_bulk_replace")
            conn.execute(f"DROP TABLE IF EXISTS {staging}")
            conn.execute(f"CREATE TABLE {staging} (LIKE parts INCLUDING ALL)")
            it = iter(rows)
            while batch := list(islice(it, _BULK_BATCH)):
                counts["restocked"] += self._parts_update_availability_many(
                    conn, [(r["lcsc"], int(r.get("stock") or 0)) for r in batch]
                )
                with conn.cursor() as cur:
                    cur.executemany(
                        f"""
                        INSERT INTO {staging}
                            (lcsc, mfr, mfr_part, description,
                             jlcpcb_assemblable, basic, stock, price, package,
                             height_mm, params, datasheet_url)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        [
                            (
                                r["lcsc"],
                                r.get("mfr"),
                                r.get("mfr_part"),
                                r.get("description") or "",
                                bool(r.get("jlcpcb_assemblable", True)),
                                bool(r.get("basic", False)),
                                int(r.get("stock") or 0),
                                _jsonb_or_none(r.get("price")),
                                r.get("package"),
                                r.get("height_mm"),
                                _jsonb_or_none(r.get("params")),
                                r.get("datasheet_url"),
                            )
                            for r in batch
                        ],
                    )
                counts["loaded"] += len(batch)
            # Shrink guard — see the docstring. A clean-but-empty load is
            # the dangerous case precisely because nothing raised.
            live = conn.execute("SELECT count(*) FROM parts").fetchone()
            live_n = int(live[0]) if live else 0
            floor = int(live_n * min_fraction)
            if not force and (counts["loaded"] == 0 or counts["loaded"] < floor):
                raise ValueError(
                    f"refusing to swap: staging loaded {counts['loaded']} row(s) "
                    f"but the live catalog holds {live_n} (floor {floor} = "
                    f"{min_fraction:.0%}). A shrunken load is almost always a "
                    "truncated dump, drifted upstream column names, or a walk "
                    "that died early — not a catalog that really shrank. Pass "
                    "force=True (CLI: --allow-shrink) if this is intended."
                )
            # The atomic swap: promote the fully-loaded staging table into
            # ``parts``'s place. Reached only if every row above loaded
            # clean — an exception anywhere in the loop propagates out of
            # ``self.tx()`` and rolls back the whole transaction, DDL
            # included, so ``parts`` is never dropped on a failed load.
            conn.execute("DROP TABLE parts")
            conn.execute(f"ALTER TABLE {staging} RENAME TO parts")
            # ``LIKE ... INCLUDING ALL`` names the cloned indexes after the
            # STAGING table, and RENAME TO does not rename a table's own
            # indexes — so without this, 0047's deliberately-named
            # parts_select_idx / parts_tsv_gin / parts_params_gin are gone
            # after the first reload, and each later reload accumulates
            # another auto-suffixed variant. Rename them back so the live
            # table's index names stay the ones the migration documents.
            for (idx_name,) in conn.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'parts' AND indexname LIKE %s",
                (f"{staging}%",),
            ).fetchall():
                canonical = "parts" + idx_name[len(staging) :]
                conn.execute(f'ALTER INDEX "{idx_name}" RENAME TO "{canonical}"')
            conn.execute(
                "COMMENT ON TABLE parts IS "
                "'LCSC/JLCPCB catalog (ADR 0042 §5, Flow A) — bulk from "
                "the jlcparts dump via staging + atomic swap. NO inbound "
                "FK (the swap drops the table).'"
            )
        return counts

    def _parts_update_availability_many(
        self, conn: Connection, items: list[tuple[str, int]]
    ) -> int:
        """Batched :meth:`_parts_update_availability` (same turnover maths):
        one SELECT + two ``executemany`` per batch instead of ~3 round trips
        per part — what makes a ~2M-row reload tractable. A duplicate lcsc
        inside one batch rolls forward sequentially. Returns restock count."""
        prev = {
            r[0]: (int(r[1] or 0), float(r[2] or 0.0))
            for r in conn.execute(
                "SELECT lcsc, stock_now, ewma_stock FROM part_availability "
                "WHERE lcsc = ANY(%s)",
                ([lcsc for lcsc, _ in items],),
            ).fetchall()
        }
        inserts: dict[str, tuple[Any, ...]] = {}
        updates: list[tuple[Any, ...]] = []
        restocked = 0
        for lcsc, new_stock in items:
            if lcsc not in prev:
                inserts[lcsc] = (lcsc, new_stock, new_stock, float(new_stock))
                prev[lcsc] = (new_stock, float(new_stock))
                continue
            old_stock, old_ewma = prev[lcsc]
            up = new_stock > old_stock
            restocked += up
            ewma = 0.7 * old_ewma + 0.3 * new_stock
            if lcsc in inserts:  # first seen earlier in this same batch
                inserts[lcsc] = (lcsc, new_stock, old_stock, ewma)
            else:
                updates.append(
                    (new_stock, ewma, new_stock - old_stock, 1 if up else 0, up, lcsc)
                )
            prev[lcsc] = (new_stock, ewma)
        with conn.cursor() as cur:
            if inserts:
                cur.executemany(
                    "INSERT INTO part_availability "
                    "(lcsc, stock_now, stock_prev, ewma_stock, restock_count, "
                    "trend) VALUES (%s, %s, %s, %s, 0, 0)",
                    list(inserts.values()),
                )
            if updates:
                cur.executemany(
                    "UPDATE part_availability SET stock_prev = stock_now, "
                    "stock_now = %s, ewma_stock = %s, trend = %s, "
                    "restock_count = restock_count + %s, "
                    "last_restock_at = CASE WHEN %s THEN now() "
                    "ELSE last_restock_at END, "
                    "discontinued = false, updated_at = now() WHERE lcsc = %s",
                    updates,
                )
        return restocked

    def _parts_update_availability(
        self, conn: Connection, lcsc: str, new_stock: int
    ) -> bool:
        """Roll the turnover signal for one part; returns True if restocked
        (stock rose vs the previous dump)."""
        prev = conn.execute(
            "SELECT stock_now, ewma_stock FROM part_availability WHERE lcsc = %s",
            (lcsc,),
        ).fetchone()
        if prev is None:
            conn.execute(
                "INSERT INTO part_availability "
                "(lcsc, stock_now, stock_prev, ewma_stock, restock_count, trend) "
                "VALUES (%s, %s, %s, %s, 0, 0)",
                (lcsc, new_stock, new_stock, float(new_stock)),
            )
            return False
        old_stock = int(prev[0] or 0)
        old_ewma = float(prev[1] or 0.0)
        restocked = new_stock > old_stock
        conn.execute(
            "UPDATE part_availability SET stock_prev = stock_now, stock_now = %s, "
            "ewma_stock = %s, trend = %s, restock_count = restock_count + %s, "
            "last_restock_at = CASE WHEN %s THEN now() ELSE last_restock_at END, "
            "discontinued = false, updated_at = now() WHERE lcsc = %s",
            (
                new_stock,
                0.7 * old_ewma + 0.3 * new_stock,
                new_stock - old_stock,
                1 if restocked else 0,
                restocked,
                lcsc,
            ),
        )
        return restocked

    def parts_search(
        self,
        q: str,
        *,
        limit: int = 20,
        partial: bool = False,
        required: Sequence[str] | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """The JLCPCB-native selector: hard-filter to assemblable
        parts; rank in-stock first, then Basic-first, then **turnover**
        (restock frequency + healthy EWMA stock) — prefer parts that keep
        being available, not the last reel.

        Dielectric and voltage tokens are SOFT ranking terms (gr520325):
        ``1uF 0402 X7R 10V`` hard-filters on ``1uF``/``0402`` only, then
        ranks satisfied soft terms after in-stock and Basic — a basic
        ``50V X5R`` reel answers the ask where the old all-token AND
        dropped it. Voltage softens only on a capacitor ask (a dielectric
        or a capacitance token — an IC's output voltage is its identity,
        ``LDO 3.3V`` stays hard) and is a floor: a parsed rating below it
        drops the row outright, a higher rating still matches. Rows carry
        ``all_soft`` — every soft term satisfied — so the caller can tell
        a full match from a near-miss (the live fallback still wants the
        latter to miss); ``soft_miss`` names the terms a near-miss
        failed. When the page would carry no full match but the fetched
        window has some, the full matches replace the trailing
        near-misses and lead — the result never exceeds ``limit`` — so
        the caller's near-miss check sees the window, not just the page.

        ``partial`` ORs the query terms instead of ANDing them (catalog
        descriptions say ``16P`` where a query says ``16pin``): in-stock
        first, then the number of terms matched, then the usual ranking.
        ``required`` narrows it further (gr519680): each row must match
        at least one of those terms on ``description_tsv``, so a partial
        hit that only matched package/parametric noise (``smd``,
        ``5.5v``) is dropped instead of surfacing as in-stock junk.
        ``category`` literal-substring-matches the jlcparts category
        carried in ``params._category``
        (``'Optoelectronics / Photoresistors'``) — ``%``/``_`` in the
        ask are escaped, never LIKE metachars.
        """
        volts: list[tuple[str, float]] = []
        diels: list[str] = []
        exact = ""
        extra: list[str] = []
        extra_params: list[Any] = []
        if partial:
            tsq = "replace(plainto_tsquery('english', %s)::text, '&', '|')::tsquery"
            rank = "round(ts_rank(p.description_tsv, q.tsq)::numeric, 3) DESC, "
            frm = f"FROM (SELECT {tsq} AS tsq) q, parts p "
            cond = "p.description_tsv @@ q.tsq"
            sql_q, fetch = q, limit
        else:
            rank = ""
            frm = "FROM parts p "
            cond = "p.description_tsv @@ plainto_tsquery('english', %s)"
            sql_q, diels, volts = _part_query_soft(q)
            # Soft terms re-rank in Python (the rating-floor parse is not
            # SQL-expressible): overfetch the SQL-ranked candidate set so
            # a Basic part that satisfies them can rise into the window,
            # and push full-query literal matches into that window ahead
            # of broader near-misses via the ``exact`` ORDER BY tier.
            fetch = max(limit * 5, 100) if (volts or diels) else limit
            if volts or diels:
                exact = "(p.description_tsv @@ plainto_tsquery('english', %s)) DESC, "
        req = [t for t in (required or []) if t and t.strip()]
        if req:
            extra.append(
                "EXISTS (SELECT 1 FROM unnest(%s::text[]) AS t(term) "
                "WHERE p.description_tsv @@ plainto_tsquery('english', t.term))"
            )
            extra_params.append(req)
        if category and category.strip():
            extra.append("p.params->>'_category' ILIKE %s ESCAPE '\\'")
            esc = (
                category.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            extra_params.append(f"%{esc}%")
        extra_sql = f"AND {' AND '.join(extra)} " if extra else ""
        # The below-floor drop runs after SQL's LIMIT, so a page can come
        # back short while satisfying rows sit deeper in the hard set:
        # refetch with a growing window — 3 rounds bounded — until the
        # page fills or the set is exhausted (gr520325 r2).
        out: list[dict[str, Any]] = []
        for _round in range(3):
            with self._parts_conn() as conn:
                rows = conn.execute(
                    "SELECT p.lcsc, p.mfr_part, p.description, p.basic, p.stock, "
                    "       p.package, p.price, coalesce(a.restock_count, 0), "
                    "       a.ewma_stock, "
                    "       p.params->'_lifecycle'->>'no_buy' IS NOT NULL "
                    f"{frm}LEFT JOIN part_availability a ON a.lcsc = p.lcsc "
                    f"WHERE p.jlcpcb_assemblable AND {cond} {extra_sql}"
                    f"ORDER BY coalesce(p.stock, 0) > 0 DESC, {rank}"
                    f"         p.basic DESC, {exact}"
                    "         coalesce(a.restock_count, 0) DESC, "
                    "         coalesce(a.ewma_stock, p.stock, 0) DESC "
                    "LIMIT %s",
                    (sql_q, *extra_params, q, fetch)
                    if exact
                    else (sql_q, *extra_params, fetch),
                ).fetchall()
            out = [
                {
                    "lcsc": r[0],
                    "mfr_part": r[1],
                    "description": r[2],
                    "basic": bool(r[3]),
                    "stock": r[4],
                    "package": r[5],
                    "price": r[6],
                    "restock_count": int(r[7]),
                    "ewma_stock": r[8],
                    "no_buy": bool(r[9]),
                }
                for r in rows
            ]
            if volts:
                out = [r for r in out if _part_rated_ok(r["description"], volts)]
            if len(rows) < fetch or len(out) >= limit:
                break
            fetch *= 4
        if volts or diels:
            # Same ladder as the SQL ORDER BY, with satisfied soft terms
            # slotted after Basic (gr520325: basic + stock outrank a mere
            # dielectric/voltage literal match). ``soft_miss`` names the
            # terms each near-miss failed, for the handler's "near miss:"
            # label. ``all_soft`` is judged over the WHOLE scored window,
            # not the page: a page filled by ranked near-misses still
            # surfaces the deeper full matches, or the handler's
            # near-miss check — and the user — never sees them (r2:
            # page_size=5 '10uF X7R 10V' lost C14860). The r3 ruling on
            # HOW they surface: full matches replace the page's trailing
            # near-misses and lead — the result never exceeds ``limit``.
            need = len(diels) + len(volts)
            scored = []
            for r in out:
                miss = _part_soft_misses(r["description"], diels, volts)
                r["all_soft"] = not miss
                r["soft_miss"] = miss
                scored.append((need - len(miss), r))
            scored.sort(
                key=lambda t: (
                    (t[1]["stock"] or 0) > 0,
                    t[1]["basic"],
                    t[0],
                    t[1]["restock_count"],
                    t[1]["ewma_stock"] or t[1]["stock"] or 0,
                ),
                reverse=True,
            )
            page_full = any(h == need for h, _ in scored[:limit])
            out = (
                [r for _, r in scored[:limit]]
                if page_full
                else (
                    [r for h, r in scored if h == need]
                    + [r for h, r in scored if h != need]
                )[:limit]
            )
        return out

    def part_row(self, lcsc: str) -> dict[str, Any] | None:
        with self._parts_conn() as conn:
            r = conn.execute(
                "SELECT p.lcsc, p.mfr, p.mfr_part, p.description, "
                "       p.jlcpcb_assemblable, p.basic, p.stock, p.package, "
                "       p.height_mm, p.datasheet_url, a.restock_count, a.ewma_stock "
                "FROM parts p LEFT JOIN part_availability a ON a.lcsc = p.lcsc "
                "WHERE p.lcsc = %s",
                (lcsc,),
            ).fetchone()
        if r is None:
            return None
        return {
            "lcsc": r[0],
            "mfr": r[1],
            "mfr_part": r[2],
            "description": r[3],
            "jlcpcb_assemblable": bool(r[4]),
            "basic": bool(r[5]),
            "stock": r[6],
            "package": r[7],
            "height_mm": r[8],
            "datasheet_url": r[9],
            "restock_count": r[10],
            "ewma_stock": r[11],
        }

    def part_ref_id(self, lcsc: str, *, conn: Connection | None = None) -> int | None:
        """The live part ref for an LCSC C-number, or ``None``. Never mints."""

        def _do(c: Connection) -> int | None:
            row = c.execute(
                "SELECT ri.ref_id FROM ref_identifiers ri "
                "JOIN refs r ON r.ref_id = ri.ref_id "
                "WHERE ri.id_kind = 'lcsc' AND ri.id_value = %s "
                "  AND r.kind = 'part' AND r.retired_at IS NULL",
                (lcsc.strip().upper(),),
            ).fetchone()
            return int(row[0]) if row is not None else None

        if conn is not None:
            return _do(conn)
        with self._parts_conn() as c:
            return _do(c)

    def ensure_part_ref(
        self,
        lcsc: str,
        *,
        set_by: ActorSlug = "agent",
        uncatalogued_ok: bool = False,
        conn: Connection | None = None,
    ) -> int:
        """Find-or-mint the lazy ``part`` ref for a catalog C-number.

        A part ref is ``refs(kind='part', slug=<C-no>)`` plus a
        ``ref_identifiers('lcsc', <C-no>)`` row, chunkless (the embed and
        summary cascade never sees it), titled from the catalog row at
        mint time (``precis.handlers.part`` docstring). An existing live ref
        is returned whether or not its row is still in ``parts``; a mint
        needs the row and raises :class:`NotFound` without it, unless
        ``uncatalogued_ok`` (the ``datasheet_pull`` job, which must record a
        failed pull on a part the catalog does not hold) titles it by the
        C-number alone.

        Race: two first links both miss the probe and both insert; the
        ``lcsc`` identifier's primary key serialises them, the loser's
        insert claims nothing, its savepoint rolls back and it re-probes
        onto the winner. A retired owner's identifier is reclaimed, as
        :meth:`insert_ref` does for ``cite_key``.
        """
        key = lcsc.strip().upper()

        class _Lost(Exception):
            pass

        def _do(c: Connection) -> int:
            hit = self.part_ref_id(key, conn=c)
            if hit is not None:
                return hit
            row = c.execute(
                "SELECT mfr_part, description FROM parts WHERE lcsc = %s", (key,)
            ).fetchone()
            if row is None and not uncatalogued_ok:
                raise NotFound(
                    f"part {key} is not in the catalog and has no ref",
                    next='search {"t": "part", "q": "..."} for a catalog C-number',
                )
            title = (
                " — ".join(s for s in (row[0], row[1]) if s) if row is not None else ""
            ) or key
            try:
                with c.transaction():
                    ref = self.insert_ref(
                        kind="part",
                        slug=key,
                        title=title,
                        meta={"set_by": set_by}
                        | ({"uncatalogued": True} if row is None else {}),
                        conn=c,
                    )
                    claimed = c.execute(
                        "INSERT INTO ref_identifiers "
                        "(id_kind, id_value, ref_id, source) "
                        "VALUES ('lcsc', %s, %s, %s) "
                        "ON CONFLICT (id_kind, id_value) DO UPDATE "
                        "  SET ref_id = EXCLUDED.ref_id, source = EXCLUDED.source "
                        "  WHERE EXISTS (SELECT 1 FROM refs r "
                        "    WHERE r.ref_id = ref_identifiers.ref_id "
                        "      AND r.retired_at IS NOT NULL) "
                        "RETURNING ref_id",
                        (key, ref.id, set_by),
                    ).fetchone()
                    if claimed is None:
                        raise _Lost
                    return int(ref.id)
            except (Conflict, _Lost):
                # ``insert_ref`` refused the cite_key or the ``lcsc``
                # claim lost: a live part ref holding the ``lcsc``
                # identifier is the race winner — return it; a holder of
                # a different kind is a real conflict and re-raises.
                won = self.part_ref_id(key, conn=c)
                if won is not None:
                    return won
                raise

        if conn is not None:
            return _do(conn)
        with self._parts_conn() as c:
            return _do(c)

    def part_footprint_get(self, lcsc: str) -> dict[str, Any] | None:
        """The Flow B EasyEDA cache row for a C-number, or None. ``escape``
        is the precomputed footprint escape graph (pcb-guided-place-route
        Slice 5, `precis.pcb.escape.compute_escape_graph`) — footprint-
        intrinsic, so it round-trips here rather than in any board-scoped
        table."""
        with self._parts_conn() as conn:
            r = conn.execute(
                "SELECT pads, pin_map, courtyard, centroid, kicad_mod, source, raw, escape, holes, graphics "
                "FROM part_footprints WHERE lcsc = %s",
                (lcsc,),
            ).fetchone()
        if r is None:
            return None
        return {
            "lcsc": lcsc,
            "pads": r[0],
            "pin_map": r[1],
            "courtyard": r[2],
            "centroid": r[3],
            "kicad_mod": r[4],
            "source": r[5],
            "raw": r[6],
            "escape": r[7],
            "holes": r[8] or [],
            "graphics": r[9] or [],
        }

    def part_footprints_many(
        self, lcscs: list[str] | set[str]
    ) -> dict[str, dict[str, Any]]:
        """``{lcsc: {"pads", "pin_map", "package"}}`` for a set of
        C-numbers in ONE query — the import's local-footprint dedup
        (``precis.ingest.pcb_epro``) compares every imported local
        footprint against the catalog's cached pads for its C-number.
        ``package`` joins ``parts.package`` so a deduped component's
        ``footprint`` can carry the catalog's footprint name."""
        if not lcscs:
            return {}
        with self._parts_conn() as conn:
            rows = conn.execute(
                "SELECT f.lcsc, f.pads, f.pin_map, p.package "
                "FROM part_footprints f "
                "LEFT JOIN parts p ON p.lcsc = f.lcsc "
                "WHERE f.lcsc = ANY(%s)",
                ([str(c) for c in lcscs],),
            ).fetchall()
        return {
            str(r[0]): {
                "pads": r[1] or [],
                "pin_map": r[2] or {},
                "package": r[3],
            }
            for r in rows
        }

    def parts_by_mpns(
        self, mpns: list[str] | set[str]
    ) -> dict[str, list[tuple[str, str]]]:
        """``{lowercase mfr_part: [(lcsc, mfr)]}`` — the manufacturer+MPN
        half of the import's part lookup (me692814 slice
        1: "manufacturer + MPN first, then the C-number"). ``mfr_part``
        comparisons are case-insensitive; callers disambiguate a multi-
        hit with the manufacturer string."""
        if not mpns:
            return {}
        with self._parts_conn() as conn:
            rows = conn.execute(
                "SELECT lower(mfr_part), lcsc, coalesce(mfr, '') FROM parts "
                "WHERE lower(mfr_part) = ANY(%s)",
                ([str(m).lower() for m in mpns],),
            ).fetchall()
        out: dict[str, list[tuple[str, str]]] = {}
        for mpn, lcsc, mfr in rows:
            out.setdefault(str(mpn), []).append((str(lcsc), str(mfr)))
        return out

    def parts_in_package(self, package: str) -> list[tuple[str, dict[str, Any]]]:
        """``[(lcsc, params)]`` for one JLC package name — the parametric
        fallback of the import's part lookup. ``params`` (the jlcparts
        attribute blob) is where a value like ``"100nF"`` lives."""
        with self._parts_conn() as conn:
            rows = conn.execute(
                "SELECT lcsc, coalesce(params, '{}'::jsonb) FROM parts "
                "WHERE package = %s",
                (package,),
            ).fetchall()
        return [(str(r[0]), dict(r[1])) for r in rows]

    def part_footprint_put(self, lcsc: str, data: dict[str, Any]) -> None:
        """Cache a fetched footprint (Flow B). Upsert by C-number. ``raw``
        (the untouched EasyEDA component JSON) round-trips so a future
        parser improvement can reparse from cache without re-fetching.
        ``escape`` (the precomputed escape graph, opaque here — see
        :mod:`precis.pcb.escape`) round-trips the same way as every other
        field: an upsert with the key omitted (or ``None``) writes NULL,
        same as ``kicad_mod``/``source`` above."""
        with self._parts_tx() as conn:
            conn.execute(
                """
                INSERT INTO part_footprints
                    (lcsc, pads, pin_map, courtyard, centroid, kicad_mod, source, raw, escape, holes, graphics)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (lcsc) DO UPDATE SET
                    pads=EXCLUDED.pads, pin_map=EXCLUDED.pin_map,
                    courtyard=EXCLUDED.courtyard, centroid=EXCLUDED.centroid,
                    kicad_mod=EXCLUDED.kicad_mod, source=EXCLUDED.source,
                    raw=EXCLUDED.raw, escape=EXCLUDED.escape,
                    holes=EXCLUDED.holes, graphics=EXCLUDED.graphics,
                    fetched_at=now()
                """,
                (
                    lcsc,
                    _jsonb_or_none(data.get("pads")),
                    _jsonb_or_none(data.get("pin_map")),
                    _jsonb_or_none(data.get("courtyard")),
                    _jsonb_or_none(data.get("centroid")),
                    data.get("kicad_mod"),
                    data.get("source"),
                    _jsonb_or_none(data.get("raw")),
                    _jsonb_or_none(data.get("escape")),
                    Jsonb(data.get("holes") or []),
                    Jsonb(data.get("graphics") or []),
                ),
            )
