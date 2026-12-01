"""``email_account`` CRUD — the email kind's per-account registry.

Mixin on :class:`precis.store.Store`. Backs slice 1 of
`me690001`. Migration ``0075_email_account.sql`` defines
the table: one row per mailbox account, with a JSONB ``config`` bag and a
poll high-water mark (``last_uid`` guarded by ``uidvalidity``). The secret
(password / OAuth token) is NOT here — ``secret_name`` is a vault key; the reader resolves it with :func:`precis.secrets.get_secret`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from precis.errors import Conflict
from precis.store._secret_scope import SECRET_PREFIX
from precis.store.types import Tag


@dataclass(frozen=True, slots=True)
class EmailAccount:
    """One row from ``email_account``.

    ``config`` is the open-ended JSONB bag (imap/smtp host+port+tls, folders,
    poll_seconds, auth mode, scan_policy); the typed accessors on
    :class:`precis.mail.account.Account` interpret it. ``secret_name`` is the
    vault key holding the password/token, never the secret itself. The
    ``last_polled_at`` / ``consecutive_errors`` / ``last_status`` trio is the
    ``mail_poll`` pass's bookkeeping (slice 3; migration 0076).
    """

    account: str
    enabled: bool
    secret_name: str
    last_uid: int
    uidvalidity: int | None
    config: dict[str, Any] = field(default_factory=dict)
    updated_at: datetime | None = None
    last_polled_at: datetime | None = None
    consecutive_errors: int = 0
    last_status: str | None = None
    #: ``web_users.id`` of the mailbox owner (migration 0379); ``None`` is an
    #: unmigrated legacy row, which resolves no secret.
    owner_id: int | None = None


@dataclass(frozen=True, slots=True)
class EmailScan:
    """One row from ``email_scan`` — a per-message injection-scan verdict.

    No body is stored (IMAP is source of truth); only the verdict, the depth
    of scan that produced it (0 = ``mail_poll`` regex), and the ``evidence``
    bag (which signals fired + scanner version). Keyed by
    (account, folder, uidvalidity, uid).
    """

    account: str
    folder: str
    uidvalidity: int
    uid: int
    verdict: str
    depth: int
    evidence: dict[str, Any] = field(default_factory=dict)
    scanned_at: datetime | None = None


_ACCT_COLS = (
    "account, enabled, secret_name, last_uid, uidvalidity, config, updated_at, "
    "last_polled_at, consecutive_errors, last_status, owner_id"
)


def _row_to_account(row: tuple[Any, ...]) -> EmailAccount:
    return EmailAccount(
        account=str(row[0]),
        enabled=bool(row[1]),
        secret_name=str(row[2]),
        last_uid=int(row[3]),
        uidvalidity=None if row[4] is None else int(row[4]),
        config=dict(row[5] or {}),
        updated_at=row[6],
        last_polled_at=row[7],
        consecutive_errors=int(row[8] or 0),
        last_status=None if row[9] is None else str(row[9]),
        owner_id=None if row[10] is None else int(row[10]),
    )


_SCAN_COLS = "account, folder, uidvalidity, uid, verdict, depth, evidence, scanned_at"


def _row_to_scan(row: tuple[Any, ...]) -> EmailScan:
    return EmailScan(
        account=str(row[0]),
        folder=str(row[1]),
        uidvalidity=int(row[2]),
        uid=int(row[3]),
        verdict=str(row[4]),
        depth=int(row[5]),
        evidence=dict(row[6] or {}),
        scanned_at=row[7],
    )


# UPSERT the config half of a row (add / re-configure an account). The poll
# high-water marks (``last_uid`` / ``uidvalidity``) are deliberately NOT
# touched here — they're owned by the poll loop's advance path, so re-running
# ``precis email add`` to tweak config never rewinds the mailbox cursor.
_UPSERT_ACCOUNT = (
    "INSERT INTO email_account (account, enabled, secret_name, config, owner_id) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (account) DO UPDATE SET "
    "  enabled = EXCLUDED.enabled, "
    "  secret_name = EXCLUDED.secret_name, "
    "  owner_id = EXCLUDED.owner_id, "
    "  config = EXCLUDED.config, "
    "  updated_at = now()"
)

# Advance the poll high-water mark. Guarded on uidvalidity: only move
# ``last_uid`` forward, and reset it to the given floor when uidvalidity
# changes (folder resync). The caller decides the values; this is the write.
_SET_HIGHWATER = (
    "UPDATE email_account SET last_uid = %s, uidvalidity = %s, updated_at = now() "
    "WHERE account = %s"
)

# Accounts whose next mail_poll tick is due. Cadence = config.poll_seconds
# (default 900), multiplied by 2^consecutive_errors for exponential backoff on
# a failing account, capped at one day — the news_sources/fetch/chase
# discipline. A never-polled account (last_polled_at IS NULL) is always due.
# The backoff stays in double precision and is capped by ``least`` BEFORE any
# int cast: a permanently-failing account would otherwise drive
# ``poll_seconds * 2^errors`` past int4's range (~21 errors) and throw, taking
# the whole poll pass down. make_interval(secs => …) accepts the double.
_DUE_ACCOUNTS = (
    f"SELECT {_ACCT_COLS} FROM email_account "
    "WHERE enabled = true AND ("
    "  last_polled_at IS NULL OR "
    "  now() - last_polled_at >= make_interval(secs => least("
    "    COALESCE(NULLIF(config->>'poll_seconds', '')::int, 900) "
    "      * power(2, consecutive_errors), 86400))) "
    "ORDER BY account"
)

# Record a poll outcome: stamp last_polled_at, reset the error counter on
# success or increment it on failure (drives the backoff above).
_RECORD_POLL = (
    "UPDATE email_account SET last_polled_at = now(), last_status = %s, "
    "consecutive_errors = CASE WHEN %s = 0 THEN 0 ELSE consecutive_errors + 1 END "
    "WHERE account = %s"
)

# Record a depth-0 verdict. INSERT-if-absent: a message is scanned exactly once
# (the high-water advances past it), and DO NOTHING guarantees depth-0 never
# clobbers a deeper (depth >= 1) verdict a later inject_scan pass wrote.
_INSERT_SCAN = (
    "INSERT INTO email_scan "
    "(account, folder, uidvalidity, uid, verdict, depth, evidence) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (account, folder, uidvalidity, uid) DO NOTHING"
)

# Upgrade a verdict to a deeper depth (slice 4 inject_scan). The
# ``depth < %(depth)s`` guard is a compare-and-swap: a depth-1 write only lands
# on a still-depth-0 row, a depth-2 write only over a depth-1 row — so a deeper
# verdict is never clobbered by a shallower re-scan, and a concurrent runner
# or a re-run is an idempotent no-op (rowcount 0). This is the lock-free claim:
# ``pending_email_scans`` selects depth-0 rows without a row lock, and the CAS
# here resolves any race at write time.
_UPGRADE_SCAN = (
    "UPDATE email_scan SET verdict = %(verdict)s, depth = %(depth)s, "
    "evidence = %(evidence)s, scanned_at = now() "
    "WHERE account = %(account)s AND folder = %(folder)s "
    "AND uidvalidity = %(uidvalidity)s AND uid = %(uid)s AND depth < %(depth)s"
)

# The slice-4 lease target: messages a deeper (depth >= 1) scan hasn't reached
# (the email_scan_pending_idx partial index). Oldest-scanned first so a backlog
# drains in arrival order. No FOR UPDATE — the CAS in _UPGRADE_SCAN is the
# race-guard, so this stays a cheap lock-free read. ``next_attempt_at`` (migration
# 0110) is the claim-time cooldown a prior model-call failure leaves behind
# (``record_email_scan_attempt``) — excluded while it's still in the future,
# so a persistently-unparseable message isn't re-fetched + re-scored every
# sweep (OPEN-ITEMS "Unbraked LLM-pass cluster").
_PENDING_SCANS = (
    f"SELECT {_SCAN_COLS} FROM email_scan "
    "WHERE depth < 1 AND (next_attempt_at IS NULL OR next_attempt_at <= now()) "
    "ORDER BY scanned_at LIMIT %s"
)

# Claim-time attempt stamp — called BEFORE the model call (mirrors
# ``chunk_claims``' claim-before-call ordering) so a raise, or an unparseable
# reply, still leaves the row braked for ``cooldown_min`` regardless of
# outcome. Deliberately NOT used for a bare IMAP fetch failure (an
# intentional "retry every tick" transient-network path, unchanged).
_STAMP_ATTEMPT = (
    "UPDATE email_scan SET attempts = attempts + 1, "
    "next_attempt_at = now() + (%(cooldown_min)s * interval '1 minute') "
    "WHERE account = %(account)s AND folder = %(folder)s "
    "AND uidvalidity = %(uidvalidity)s AND uid = %(uid)s"
)

# Verdicts for a set of UIDs in one folder (browse-handler badges). Keyed on
# the account's current uidvalidity so a resync's stale rows don't leak badges.
_SCAN_VERDICTS = (
    "SELECT uid, verdict FROM email_scan "
    "WHERE account = %s AND folder = %s AND uidvalidity = %s AND uid = ANY(%s)"
)


class EmailAccountMixin:
    """``email_account`` reads/writes for :class:`precis.store.Store`."""

    pool: Any  # provided by Store
    insert_ref: Any
    get_ref: Any
    add_tag: Any

    def upsert_email_account(
        self,
        account: str,
        *,
        secret_name: str,
        config: dict[str, Any],
        enabled: bool = True,
        owner_id: int | None = None,
    ) -> None:
        """Create or re-configure an account (leaves poll cursor untouched).

        Refuses to re-own an account that belongs to someone else: the
        upsert only lands when the row is new, unowned, or already
        ``owner_id``'s.
        """
        existing = self.get_email_account(account)
        if (
            existing is not None
            and existing.owner_id is not None
            and existing.owner_id != owner_id
        ):
            raise PermissionError(f"email account {account!r} belongs to another user")
        from psycopg.types.json import Jsonb

        with self.pool.connection() as conn:
            conn.execute(
                _UPSERT_ACCOUNT,
                (account, enabled, secret_name, Jsonb(config), owner_id),
            )

    def get_email_account(self, account: str) -> EmailAccount | None:
        with self.pool.connection() as conn:
            cur = conn.execute(
                f"SELECT {_ACCT_COLS} FROM email_account WHERE account = %s",
                (account,),
            )
            row = cur.fetchone()
        return None if row is None else _row_to_account(row)

    def list_email_accounts(
        self, *, enabled_only: bool = False, owner_id: int | None = None
    ) -> list[EmailAccount]:
        """Accounts, optionally only ``owner_id``'s (never another user's)."""
        conds = ["enabled"] if enabled_only else []
        params: list[Any] = []
        if owner_id is not None:
            conds.append("owner_id = %s")
            params.append(owner_id)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        with self.pool.connection() as conn:
            cur = conn.execute(
                f"SELECT {_ACCT_COLS} FROM email_account {where} ORDER BY account",
                params,
            )
            rows = cur.fetchall()
        return [_row_to_account(r) for r in rows]

    def delete_email_account(self, account: str) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute(
                "DELETE FROM email_account WHERE account = %s RETURNING account",
                (account,),
            )
            return cur.fetchone() is not None

    def disable_email_accounts_of(self, owner_id: int) -> int:
        """Disable every account ``owner_id`` owns; returns the row count."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "UPDATE email_account SET enabled = false, updated_at = now() "
                "WHERE owner_id = %s AND enabled",
                (owner_id,),
            )
            return cur.rowcount

    def set_email_account_highwater(
        self, account: str, *, last_uid: int, uidvalidity: int | None
    ) -> None:
        """Advance the poll cursor (owned by the poll loop, slice 3)."""
        with self.pool.connection() as conn:
            conn.execute(_SET_HIGHWATER, (last_uid, uidvalidity, account))

    def due_email_accounts(self, *, limit: int | None = None) -> list[EmailAccount]:
        """Enabled accounts whose next ``mail_poll`` tick is due (cadence+backoff)."""
        sql = _DUE_ACCOUNTS + (f" LIMIT {int(limit)}" if limit is not None else "")
        with self.pool.connection() as conn:
            rows = conn.execute(sql).fetchall()
        return [_row_to_account(r) for r in rows]

    def record_email_poll(self, account: str, *, status: str) -> None:
        """Stamp a poll outcome; ``status == 'ok'`` clears the backoff counter."""
        err = 0 if status == "ok" else 1
        with self.pool.connection() as conn:
            conn.execute(_RECORD_POLL, (status[:200], err, account))

    def record_email_scan(
        self,
        account: str,
        *,
        folder: str,
        uidvalidity: int,
        uid: int,
        verdict: str,
        depth: int,
        evidence: dict[str, Any],
    ) -> bool:
        """Persist a depth-0 verdict; returns False if a row already existed."""
        from psycopg.types.json import Jsonb

        with self.pool.connection() as conn:
            cur = conn.execute(
                _INSERT_SCAN,
                (account, folder, uidvalidity, uid, verdict, depth, Jsonb(evidence)),
            )
            return cur.rowcount > 0

    def get_email_scan(
        self, account: str, *, folder: str, uidvalidity: int, uid: int
    ) -> EmailScan | None:
        with self.pool.connection() as conn:
            cur = conn.execute(
                f"SELECT {_SCAN_COLS} FROM email_scan "
                "WHERE account = %s AND folder = %s AND uidvalidity = %s AND uid = %s",
                (account, folder, uidvalidity, uid),
            )
            row = cur.fetchone()
        return None if row is None else _row_to_scan(row)

    def pending_email_scans(self, *, limit: int) -> list[EmailScan]:
        """Tier-0 verdicts a deeper ``inject_scan`` hasn't reached (slice 4).

        Excludes a row still under a claim-time attempt cooldown
        (``record_email_scan_attempt`` — migration 0110)."""
        with self.pool.connection() as conn:
            rows = conn.execute(_PENDING_SCANS, (int(limit),)).fetchall()
        return [_row_to_scan(r) for r in rows]

    def record_email_scan_attempt(
        self,
        account: str,
        *,
        folder: str,
        uidvalidity: int,
        uid: int,
        cooldown_min: float,
    ) -> None:
        """Claim-time attempt stamp — call BEFORE the model call so a raise,
        or an unparseable reply, still leaves the row braked from
        ``pending_email_scans`` for ``cooldown_min`` regardless of outcome
        (OPEN-ITEMS "Unbraked LLM-pass cluster"). A subsequent successful
        ``upgrade_email_scan`` naturally drops the row out of the pending
        set (its ``depth`` advances past 0) without needing to clear this."""
        with self.pool.connection() as conn:
            conn.execute(
                _STAMP_ATTEMPT,
                {
                    "account": account,
                    "folder": folder,
                    "uidvalidity": uidvalidity,
                    "uid": uid,
                    "cooldown_min": cooldown_min,
                },
            )

    def upgrade_email_scan(
        self,
        account: str,
        *,
        folder: str,
        uidvalidity: int,
        uid: int,
        verdict: str,
        depth: int,
        evidence: dict[str, Any],
    ) -> bool:
        """Deepen a verdict; the ``depth < new_depth`` CAS never clobbers a
        deeper verdict. Returns True when this call actually moved the row."""
        from psycopg.types.json import Jsonb

        with self.pool.connection() as conn:
            cur = conn.execute(
                _UPGRADE_SCAN,
                {
                    "verdict": verdict,
                    "depth": depth,
                    "evidence": Jsonb(evidence),
                    "account": account,
                    "folder": folder,
                    "uidvalidity": uidvalidity,
                    "uid": uid,
                },
            )
            return cur.rowcount > 0

    def list_email_scan_verdicts(
        self, account: str, *, folder: str, uidvalidity: int, uids: list[int]
    ) -> dict[int, str]:
        """``{uid: verdict}`` for the given UIDs (browse-handler badges)."""
        if not uids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                _SCAN_VERDICTS, (account, folder, uidvalidity, list(uids))
            ).fetchall()
        return {int(r[0]): str(r[1]) for r in rows}

    def ensure_email_ref(
        self,
        *,
        account: str,
        folder: str,
        uidvalidity: int,
        uid: int,
        owner_login: str,
        owner_abbrev: str,
    ) -> int:
        """Find-or-mint the lazy anchor ``refs(kind='email', slug=<key>)``.

        gr702976: email messages are IMAP-live — the handler mirrors
        nothing, so the row is only an anchor for links. Chunkless, so the
        embed/summary cascade never sees it. The anchor is minted only for
        the account's owner (the ``_lazy_link_target`` caller checks) and is
        tagged ``user_secret:<owner>`` in the same transaction, so every
        read path (get/list/search/backlinks/fisheye) hides it from every
        other viewer. The CALLER validates the account and ownership — an
        account the caller does not own must never mint. Race: two first
        links both miss the probe and both insert; the loser's ``cite_key``
        claim is refused (:meth:`insert_ref`'s ``Conflict``), its savepoint
        rolls back and it re-probes onto the winner (as
        ``ensure_part_ref``). The ``user_secret`` re-tag on the race path is
        skipped: the winner's transaction already wrote it.
        """
        slug = email_ref_slug(account, folder=folder, uidvalidity=uidvalidity, uid=uid)
        with self.pool.connection() as conn:
            hit = self.email_ref_id(slug, conn=conn)
            if hit is not None:
                return hit
            try:
                with conn.transaction():
                    ref = self.insert_ref(
                        kind="email",
                        slug=slug,
                        title=f"{folder}/{uid} ({account})",
                        meta={
                            "set_by": "system",
                            "account": account,
                            "folder": folder,
                            "uidvalidity": uidvalidity,
                            "uid": uid,
                        },
                        owner_login=owner_login,
                        conn=conn,
                    )
                    self.add_tag(
                        ref.id,
                        Tag.open(f"{SECRET_PREFIX}{owner_abbrev}"),
                        set_by="system",
                        conn=conn,
                    )
                    return int(ref.id)
            except Conflict:
                won = self.email_ref_id(slug, conn=conn)
                if won is not None:
                    return won
                raise

    def email_ref_id(self, slug: str, *, conn: Any | None = None) -> int | None:
        """The live ``kind='email'`` anchor's ref_id for ``slug``, or None.

        Unfenced on purpose: the ``user_secret:`` gate belongs to readers;
        the mint must see its own row even when the calling context carries
        a principal but no ``user:`` revision actor (the ``user_secret``
        read fence resolves viewers from the actor, not the principal —
        :func:`precis.store._secret_scope.viewer_handle`). Callers needing
        the viewer-gated read use :meth:`get_ref`.
        """
        sql = (
            "SELECT r.ref_id FROM refs r "
            "JOIN ref_identifiers ri ON ri.ref_id = r.ref_id "
            "AND ri.id_kind = 'cite_key' "
            "WHERE r.kind = 'email' AND r.retired_at IS NULL "
            "AND ri.id_value = %s"
        )
        if conn is not None:
            row = conn.execute(sql, (slug,)).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, (slug,)).fetchone()
        return int(row[0]) if row is not None else None


def email_ref_slug(account: str, *, folder: str, uidvalidity: int, uid: int) -> str:
    """The cite_key an email anchor carries — keyed on account + uidvalidity +
    uid (gr702976), so a resync (new uidvalidity) never re-keys an anchor onto
    a different message."""
    return f"{account}:{folder}/{uidvalidity}/{uid}"
