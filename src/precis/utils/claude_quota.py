"""Refresh + parse the Claude.ai OAuth quota snapshot.

Invokes ``claude -p "say ok" --max-turns 1 --output-format stream-json
--verbose`` and harvests the ``rate_limit_event`` events the CLI emits
during the call (one per API response the headers ride on). Each
event has the shape::

    {"type": "rate_limit_event",
     "rate_limit_info": {
       "status": "allowed" | "warning" | "exceeded",
       "resetsAt": 1750005540,
       "rateLimitType": "five_hour" | "seven_day" | ...,
       "unifiedWindows": {
         "five_hour": {"utilization": 0.55, "resetsAt": 1750005540},
         "seven_day":  {"utilization": 0.50, "resetsAt": 1750232340}}}}

``rate_limit_info.unifiedWindows`` carries every window's live
``utilization`` (a 0..1 fraction → ``used_percentage`` = x100) and
``resetsAt`` — the only percentage the stream shape offers. Older
events had flat ``rateLimitType``/``resetsAt``/``status`` fields and
no ``unifiedWindows``; the ``--output-format json`` envelope carried
``rate_limits.<window>.used_percentage`` instead. The parser accepts
all of those shapes and folds whatever percentages they report into
the snapshot.

Persists to ``claude_quota_snapshot`` (scope='unified'). The probe is
one `claude -p` call per refresh interval (its cost is unmeasured); the value is the headers Anthropic returns. Claude Code
does the same trick under its ``/usage`` slash command (binary strings
show a dedicated ``WkO`` function with ``source: "quota_check"``).

Failure modes are non-fatal: if the binary isn't installed, the OAuth
state is unreachable, or the shape changed, the helper logs and
returns ``None`` so the cascade keeps running. The Status panel falls
back to "snapshot unavailable" when nothing's been written yet.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from precis.utils._claude_subprocess import ClaudeProcessError, run_claude
from precis.utils.claude_oauth import (
    LOGGED_OUT_MARKERS,
    logged_out_banner_present,
    token_resolvable,
)

log = logging.getLogger(__name__)


class RefreshOutcome(StrEnum):
    """Why a :func:`refresh_snapshot` attempt ended — drives auth alerting.

    The quota pass cares about one thing beyond the numbers: can ``claude
    -p`` authenticate at all? A stale/revoked OAuth token 401s every
    agentic call cluster-wide (plan_tick, reviewers, dream, figure) but
    was invisible for a whole day behind an unrelated outage. So the pass
    classifies the outcome and raises/clears an ``alert`` on the auth axis.
    """

    #: Snapshot parsed + persisted (or at least a clean 200 came back) —
    #: auth is healthy.
    OK = "ok"
    #: ``claude -p`` returned cleanly but carried no rate_limits payload
    #: (free-tier / no-Max account). Auth is fine; just no numbers.
    NO_LIMITS = "no_limits"
    #: ``claude -p`` failed with an authentication signature (401 /
    #: "not logged in"). THIS is the pageable condition.
    AUTH_FAILED = "auth_failed"
    #: Binary missing, timeout, or a non-auth non-zero exit. Auth state
    #: unknown — neither raise nor clear (avoids flapping on a blip).
    UNAVAILABLE = "unavailable"


#: Substrings (lower-cased) that mark a ``claude -p`` auth failure in its
#: stdout/stderr. The CLI reports 401s as a stream-json error event on
#: stdout ("Invalid authentication credentials") or the classic
#: "Not logged in · Please run /login" — stderr is usually empty.
_AUTH_FAILURE_MARKERS: tuple[str, ...] = (
    "invalid authentication credentials",
    "not logged in",
    "please run /login",
    "failed to authenticate",
    "authentication_error",
    "401",
)


def raise_auth_alert(store: Any, *, host: str) -> None:
    """Raise (once) the critical claude-auth alert and page on first sight.

    Shared by the two detectors that can prove an auth/token failure:
    :mod:`precis.workers.quota_check` (the probe's ``AUTH_FAILED`` outcome)
    and the router's reactive-quota guard (gr635459 — a quota-worded
    refusal from a run that could not present the token). One fingerprint
    per host, so either detector pages once and either one's healthy read
    resolves the same alert. Keep only THIS host's fingerprint live so a
    stale alert from a recovered host resolves; single-runner today, but
    correct if either caller ever runs on more than one agent node.
    """
    from precis.alert_ids import RULES_BY_ID
    from precis.alerts import (
        notify_critical_alert,
        raise_alert,
        resolve_stale_alerts,
    )

    source = RULES_BY_ID["quota_check:auth/{host}:claude-oauth"].rule
    fingerprint = f"{host}:claude-oauth"
    title = f"[claude-auth] claude -p can't authenticate on {host} (401)"
    detail = (
        "The Claude OAuth token is stale/revoked — or was never loaded "
        "from the secret store, so claude answered off fallback "
        "credentials and any quota wording it produced is NOT the "
        "subscription's window (gr635459). plan_tick, quest_tick, "
        "doctor_tick, the reviewers, dream, and the /figure editor all "
        "fail. Rotate CLAUDE_CODE_OAUTH_TOKEN in the secrets VAULT (the "
        "per-user ~/.claude_oauth_token file is retired — see "
        "utils/claude_oauth — so re-dropping a file fixes nothing and "
        "silently shadows a rotation), then restart the agent worker: "
        "launchctl bootout + bootstrap, NOT kickstart -k, which keeps the "
        "old env."
    )
    _ref, is_new = raise_alert(
        store,
        source=source,
        fingerprint=fingerprint,
        title=title,
        detail=detail,
        severity="critical",
    )
    resolve_stale_alerts(store, source=source, live_fingerprints={fingerprint})
    if is_new:
        notify_critical_alert(store, title, detail, fingerprint=fingerprint)


def _looks_like_auth_failure(*texts: str) -> bool:
    """True if any text carries a ``claude -p`` authentication-failure mark.

    For the **non-zero-exit** path only: ``claude -p`` already failed, so a
    loose marker set (``"401"`` included) is the right sensitivity.
    """
    haystack = " ".join(t for t in texts if t).lower()
    return any(marker in haystack for marker in _AUTH_FAILURE_MARKERS)


#: The logged-out markers the CLI prints on a **clean (exit 0)** run —
#: deliberately the narrow subset of :data:`_AUTH_FAILURE_MARKERS`, and the
#: same pair ``claude_agent._build_agent_result`` guards on (one definition,
#: ``claude_oauth.LOGGED_OUT_MARKERS``). The loose set must NOT be reused
#: here: it matches the bare substring ``"401"``, which occurs inside
#: ordinary numbers in a successful quota payload (a ``1401``-token count,
#: an epoch timestamp) and would page on a healthy refresh.
_LOGGED_OUT_MARKERS: tuple[str, ...] = LOGGED_OUT_MARKERS


def _looks_like_logged_out(stdout: str) -> bool:
    """True if a clean-exit ``claude -p`` stdout says it is not logged in.

    Plain-text lines only (``claude_oauth.logged_out_banner_present``): the
    banner is never inside a stream-json event, whereas a quota payload or
    an echoed tool result can carry the phrase as *content*.
    """
    return logged_out_banner_present(stdout)


#: Scope key used by the singleton row. Future multi-OAuth deployments
#: would add scopes like ``hermes`` / ``deploy``.
DEFAULT_SCOPE = "unified"

#: Seconds between forced quota refreshes. The dispatcher's check
#: short-circuits when the snapshot's ``ts`` is younger than this.
REFRESH_INTERVAL_S = 600  # 10 min


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    """Parsed view of the Anthropic rate-limit headers.

    ``windows`` keys: ``"five_hour"`` (always present when the account
    is on a Pro/Max plan), ``"seven_day"`` (weekly all-models),
    ``"seven_day_sonnet"`` (weekly Sonnet only — present only when
    that's the binding window), ``"overage"`` (pay-per-use overage —
    present only when enabled).

    Each window's value is any of ``{"used_percentage": float,
    "resets_at": iso8601_str, "status": str}`` — stream-json events
    supply all three (the percentage via ``unifiedWindows.utilization``
    x100); older shapes may carry only a subset. Reset times are
    normalised to UTC ISO 8601 here; rendering does the tz translation.
    """

    ts: datetime
    windows: dict[str, dict[str, Any]]
    representative_claim: str | None


#: Window keys we render in fixed order; everything else lands at the
#: bottom alphabetically. Status panel reuses this for sort + label.
_KNOWN_WINDOWS: tuple[str, ...] = (
    "five_hour",
    "seven_day",
    "seven_day_sonnet",
    "seven_day_opus",
    "overage",
)


def _normalise_resets(value: Any) -> str | None:
    """Coerce a unix-epoch (int|float|str) into UTC ISO 8601."""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _parse_envelope(envelope: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Pull rate_limits out of an ``--output-format json`` envelope.

    Returns an empty dict when the envelope shape is unfamiliar. Used
    as a fallback when the input wasn't NDJSON (legacy single-blob
    JSON output, or older Claude Code versions).
    """
    rl = envelope.get("rate_limits")
    if not isinstance(rl, dict) or not rl:
        return {}
    windows: dict[str, dict[str, Any]] = {}
    for key in _KNOWN_WINDOWS:
        bucket = rl.get(key)
        if not isinstance(bucket, dict):
            continue
        used = bucket.get("used_percentage")
        resets = bucket.get("resets_at")
        if used is None and resets is None:
            continue
        entry: dict[str, Any] = {}
        if used is not None:
            try:
                entry["used_percentage"] = float(used)
            except (TypeError, ValueError):
                pass
        iso = _normalise_resets(resets)
        if iso is not None:
            entry["resets_at"] = iso
        if entry:
            windows[key] = entry
    return windows


def _parse_stream_events(text: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Walk NDJSON Claude Code stream-json output.

    Yields one dict per event; we keep ``rate_limit_event`` entries and
    fold them into a windows dict. Also returns the binding-window
    name when a ``rate_limit_status`` field surfaces on the trailing
    result envelope (some Claude Code versions tuck it there).
    """
    windows: dict[str, dict[str, Any]] = {}
    representative: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        # The CLI nests the actual Anthropic event under "message" for
        # some types; we tolerate either nesting.
        candidate = ev
        if ev.get("type") in {"system", "result", "assistant"}:
            inner = ev.get("message") or ev.get("event")
            if isinstance(inner, dict):
                candidate = inner
        if candidate.get("type") == "rate_limit_event":
            # As of Claude Code 2.1.x the per-window fields are nested
            # under ``rate_limit_info`` on the event:
            #   {"type":"rate_limit_event",
            #    "rate_limit_info":{
            #       "status":"allowed", "resetsAt":..., "rateLimitType":"...",
            #       "unifiedWindows":{
            #         "<window>": {"utilization": 0..1, "resetsAt": ...}},
            #       "overageStatus":..., ...}}
            # Older versions had the fields flat on the event. Look in
            # the nested envelope first; fall back to flat for forward
            # compat with both shapes.
            info = candidate.get("rate_limit_info")
            if not isinstance(info, dict):
                info = candidate
            key = info.get("rateLimitType") or info.get("rate_limit_type")
            if isinstance(key, str):
                entry: dict[str, Any] = windows.setdefault(key, {})
                iso = _normalise_resets(info.get("resetsAt") or info.get("resets_at"))
                if iso is not None:
                    entry["resets_at"] = iso
                status = info.get("status")
                if isinstance(status, str):
                    entry["status"] = status
                used = info.get("used_percentage")
                if used is not None:
                    try:
                        entry["used_percentage"] = float(used)
                    except (TypeError, ValueError):
                        pass
            # ``unifiedWindows`` reports every live window's
            # ``utilization`` (0..1) — fold each into that window's
            # ``used_percentage`` (x100) and ``resets_at``. A window is
            # worth recording even without a ``rateLimitType`` key on
            # the event itself.
            unified = info.get("unifiedWindows") or info.get("unified_windows")
            if isinstance(unified, dict):
                for wname, wbucket in unified.items():
                    if not isinstance(wname, str) or not isinstance(wbucket, dict):
                        continue
                    went = windows.setdefault(wname, {})
                    util = wbucket.get("utilization")
                    if util is not None:
                        try:
                            # 0.55 * 100 is 55.000…01 in float; round so
                            # the snapshot displays clean percent figures.
                            went["used_percentage"] = round(float(util) * 100, 2)
                        except (TypeError, ValueError):
                            pass
                    wiso = _normalise_resets(
                        wbucket.get("resetsAt") or wbucket.get("resets_at")
                    )
                    if wiso is not None:
                        went["resets_at"] = wiso
        if isinstance(ev.get("rate_limit_status"), str):
            representative = ev["rate_limit_status"]
    return windows, representative


def parse_rate_limits(stdout: str) -> QuotaSnapshot | None:
    """Extract rate-limit windows from ``claude -p`` stdout.

    Accepts two shapes:

    * ``--output-format stream-json --verbose`` — NDJSON, one event per
      line. The parser walks ``rate_limit_event`` events.
    * ``--output-format json`` — single JSON object with an optional
      ``rate_limits`` map (legacy shape).

    Returns ``None`` when the input is unparseable, both shapes turn
    up empty, or every window is null.
    """
    if not stdout or not stdout.strip():
        return None

    # Always try the NDJSON walk first — bad lines are skipped silently,
    # so this is safe to run on single-envelope JSON too (it just won't
    # find any rate_limit_event entries and we fall back below).
    stripped = stdout.strip()
    windows, representative = _parse_stream_events(stdout)

    if not windows:
        # No stream events found. Try the single-envelope shape — the
        # legacy --output-format json output, or some future shape that
        # tucks rate_limits onto the trailing result envelope.
        try:
            envelope = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            envelope = None
        if isinstance(envelope, dict):
            windows = _parse_envelope(envelope)
            rep = envelope.get("rate_limit_status")
            if isinstance(rep, str):
                representative = rep
            elif isinstance(envelope.get("rate_limits"), dict):
                inner_rep = envelope["rate_limits"].get("representative_claim")
                if isinstance(inner_rep, str):
                    representative = inner_rep

    if not windows:
        return None

    return QuotaSnapshot(
        ts=datetime.now(UTC),
        windows=windows,
        representative_claim=representative,
    )


def refresh_snapshot(
    # store stays Any: tests pass a hand-rolled fake narrower than Store
    store: Any,
    *,
    binary: str | None = None,
    timeout_s: float = 30.0,
    vault_only: bool = False,
) -> tuple[QuotaSnapshot | None, RefreshOutcome]:
    """Shell out to ``claude -p "say ok" ...`` and persist the snapshot.

    Returns ``(snapshot, outcome)``. ``snapshot`` is the parsed numbers
    (``None`` when unavailable); ``outcome`` (:class:`RefreshOutcome`) tells
    the caller whether ``claude -p`` *authenticated* — the axis the auth
    alert watches, orthogonal to whether rate-limit numbers came back.

    Cost: one turn — ``--max-turns 1`` bounds the probe to a single API
    call, which is all it takes for the response headers to arrive as a
    ``rate_limit_event``. ``--max-turns 0`` used to mean "no turns" but
    Claude Code 2.1.x reads it as *unbounded*: the probe ran a full
    agentic session with tools before anyone noticed. One turn with a
    reply-only prompt is the cheapest call that still emits the event.
    The binding utilisation figure is a side-effect of the response
    headers; the prompt content doesn't matter so long as the API
    actually returns headers (free-tier accounts return nothing — we
    no-op gracefully but auth is still OK).
    """
    cmd_binary = binary or os.environ.get("PRECIS_CLAUDE_BIN", "claude")
    env = None
    if vault_only:
        from precis.secrets import VaultSecretUnavailable, require_vault_secret
        from precis.utils.claude_oauth import ENV_VAR

        try:
            token = require_vault_secret(ENV_VAR, store=store)
        except VaultSecretUnavailable:
            log.warning("claude_quota: vault credential unavailable")
            return None, RefreshOutcome.UNAVAILABLE
        # A worker must never charge another account through an ambient API key.
        keep = ("HOME", "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env[ENV_VAR] = token
    # run_claude is the chokepoint: it copies the env, disarms session
    # hooks, bootstraps the OAuth token (the 2026-07-12 incident — a
    # launchd daemon's ``claude -p`` otherwise falls back to stale
    # keychain creds and 401s), and on timeout TERMs before it KILLs —
    # under the run-user wrapper a bare subprocess.run(timeout=) SIGKILLs
    # sudo and leaves claude running as a uid nothing on the host can
    # signal.
    try:
        res = run_claude(
            [
                cmd_binary,
                "-p",
                "say ok",
                "--max-turns",
                "1",
                "--output-format",
                "stream-json",
                "--verbose",
            ],
            binary=cmd_binary,
            label="claude -p (quota probe)",
            timeout_s=timeout_s,
            error_cls=ClaudeProcessError,
            env=env,
            bootstrap_oauth=not vault_only,
        )
    except ClaudeProcessError as exc:
        if exc.returncode is None:
            # timeout / missing binary — auth state unknown.
            log.warning("claude_quota: refresh failed (%s)", exc)
            return None, RefreshOutcome.UNAVAILABLE
        auth = _looks_like_auth_failure(exc.stdout, exc.stderr)
        log.warning(
            "claude_quota: claude -p exited %d (auth_failure=%s)",
            exc.returncode,
            auth,
        )
        return None, (
            RefreshOutcome.AUTH_FAILED if auth else RefreshOutcome.UNAVAILABLE
        )

    # A clean exit does NOT prove auth: ``claude -p`` exits 0 and prints
    # "Not logged in · Please run /login" on stdout when the OAuth state is
    # stale, which reads as a quiet cost=$0 success. ``claude_agent``'s
    # ``_build_agent_result`` has guarded that silent-failure shape since it
    # was found; this path did not, so the one watchdog built to page on a
    # stale token both missed the signature AND resolved its own alert on
    # the way past (``workers.quota_check`` clears on a non-AUTH_FAILED
    # outcome). That is how the 2026-09-10 agent-host token expiry ran two
    # days dark, taking every doctor_tick with it.
    if _looks_like_logged_out(res.stdout or ""):
        log.warning(
            "claude_quota: claude -p exited 0 but stdout carries an auth-failure "
            "marker — treating as AUTH_FAILED, not a clean refresh"
        )
        return None, RefreshOutcome.AUTH_FAILED

    # A clean exit with no logged-out banner still proves only that SOME
    # credential authenticated — not that it was the subscription's. When
    # no OAuth token resolves on this host the probe ran on fallback
    # credentials (the gr635459 key-management failure), so the windows it
    # reports — or a quiet no-limits reply — belong to another principal:
    # persisting them would write foreign quota, and OK/NO_LIMITS would
    # clear the shared auth alert (``workers.quota_check`` resolves the
    # alert on either). Classify the run as AUTH_FAILED before accepting
    # those outcomes.
    if not vault_only and not token_resolvable():
        log.warning(
            "claude_quota: claude -p exited 0 but no OAuth token resolves on "
            "this host — the reply is a fallback credential's, not the "
            "subscription's (gr635459) — treating as AUTH_FAILED"
        )
        return None, RefreshOutcome.AUTH_FAILED

    # Subscription-token authenticated from here on, regardless of whether
    # rate_limits parse or the DB persist succeeds.
    snapshot = parse_rate_limits(res.stdout)
    if snapshot is None:
        log.info("claude_quota: response had no rate_limits payload")
        return None, RefreshOutcome.NO_LIMITS

    try:
        store.record_claude_quota(
            scope=DEFAULT_SCOPE,
            data={
                "windows": snapshot.windows,
                "representative_claim": snapshot.representative_claim,
            },
        )
    except Exception:
        log.exception("claude_quota: persist failed")
        return None, RefreshOutcome.OK

    return snapshot, RefreshOutcome.OK


__all__ = [
    "DEFAULT_SCOPE",
    "REFRESH_INTERVAL_S",
    "QuotaSnapshot",
    "RefreshOutcome",
    "parse_rate_limits",
    "raise_auth_alert",
    "refresh_snapshot",
]
