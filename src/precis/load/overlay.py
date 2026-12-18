"""The model-availability display overlay: one validated JSON body (me8892396).

The overlay is display data only. It orders offerings by an explicit
``cleverness_rank``, names each offering's billing class and the
``external_rate_limits`` pool keys it draws on, and carries optional raw
external benchmark scores. It never competes with the authorities:
``llm_catalog`` owns model cards, operating points and the 1–5 capability
ordinals; ``llm_account`` owns entitlement and concurrency. The parser
refuses any key that would restate those (:data:`FORBIDDEN_AUTHORITY_KEYS`).

The body lives in one memory record named ``config:model-availability``
(:mod:`precis.load.overlay_store` reads and seeds it). This module is
stdlib-only and DB-free so the CLI, web view and workers can share it.

Keys are canonical offering keys, the shape of
:func:`precis.utils.llm.decide.offering_key`:
``<model>@<adapter>/<account-or-none>[/<variant>]``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

OVERLAY_VERSION = 1
OVERLAY_ALIAS_SCHEME = "config"
OVERLAY_ALIAS_VALUE = "model-availability"
OVERLAY_ALIAS = "config:model-availability"

BILLING_CLASSES = frozenset({"subscription", "local", "free", "metered"})
OFFERING_GROUPS = ("plan", "exec", "code")
OFFERING_GROUP_SET = frozenset(OFFERING_GROUPS)
FORBIDDEN_AUTHORITY_KEYS = frozenset(
    {
        "entitlement",
        "entitlements",
        "concurrency",
        "ladders",
        "reserve_pct",
        "lane_classes",
        "roles",
        "max_live",
        "use_pct",
    }
)

_ROOT_KEYS = frozenset({"version", "offerings", "_doc"})
_OFFERING_KEYS = frozenset(
    {
        "label",
        "provider",
        "model",
        "effort",
        "cleverness_rank",
        "billing",
        "pools",
        "context_window",
        "benchmarks",
        "price_label",
        "vendor_class",
        "evidence",
        "aliases",
        "run",
        "host",
        "group",
    }
)
_BENCHMARK_FIELDS = ("coding", "reasoning")
_BENCHMARK_KEYS = frozenset({"score", "bench", "version", "scale", "date"})

# model@adapter/account[/variant] — see decide.offering_key.
_KEY_RE = re.compile(r"^(?P<model>[^@\s/]+)@(?P<adapter>[^@\s/]*)/[^@\s/]+(?:/\S+)?$")
_POOL_RE = re.compile(r"^llm:[a-z0-9][a-z0-9_-]*:[a-z0-9][a-z0-9_-]*$")
_ERROR_MAX = 300


@dataclass(frozen=True, slots=True)
class BenchmarkScore:
    """One raw external benchmark score, never a 1–5 catalog ordinal."""

    score: float | None
    bench: str
    version: str | None = None
    scale: str | None = None
    date: str | None = None


@dataclass(frozen=True, slots=True)
class OfferingOverlay:
    """Display facts for one canonical offering key."""

    key: str
    label: str
    provider: str
    model: str
    effort: str | None
    cleverness_rank: int
    billing: str
    pools: tuple[str, ...]
    context_window: int | None = None
    coding: BenchmarkScore | None = None
    reasoning: BenchmarkScore | None = None
    price_label: str | None = None
    vendor_class: str | None = None
    evidence: str | None = None
    aliases: tuple[str, ...] = ()
    run: str | None = None
    host: str | None = None
    group: str | None = None


@dataclass(frozen=True, slots=True)
class DisplayOverlay:
    """The parsed overlay; ``error`` set means it failed closed (no offerings)."""

    version: int
    offerings: tuple[OfferingOverlay, ...]
    source: str
    error: str | None = None


def _forbid(entry: Mapping[str, Any], where: str) -> None:
    bad = sorted(FORBIDDEN_AUTHORITY_KEYS & set(entry))
    if bad:
        raise ValueError(
            f"{where}: {', '.join(bad)} belong to llm_account/llm_catalog, "
            "not the display overlay"
        )


def _text(value: Any, where: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be a non-empty string")
    return value


def _positive_int(value: Any, where: str, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{where} must be a positive integer")
    return value


def _benchmark(value: Any, where: str) -> BenchmarkScore | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"{where} must be an object or null")
    extra = sorted(set(value) - _BENCHMARK_KEYS)
    if extra:
        raise ValueError(f"{where}: unknown keys {', '.join(extra)}")
    score = value.get("score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, int | float):
            raise ValueError(f"{where}.score must be a number or null")
        score = float(score)
        if not math.isfinite(score):
            raise ValueError(f"{where}.score must be finite")
    return BenchmarkScore(
        score=score,
        bench=_text(value.get("bench"), f"{where}.bench") or "",
        version=_text(value.get("version"), f"{where}.version", optional=True),
        scale=_text(value.get("scale"), f"{where}.scale", optional=True),
        date=_text(value.get("date"), f"{where}.date", optional=True),
    )


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    items = tuple(_text(v, f"{where}[{i}]") or "" for i, v in enumerate(value))
    if len(set(items)) != len(items):
        raise ValueError(f"{where} repeats an entry")
    return items


def _offering(key: Any, entry: Any) -> OfferingOverlay:
    where = f"offerings[{key!r}]"
    if not isinstance(key, str) or not (match := _KEY_RE.match(key)):
        raise ValueError(f"{where}: key must be model@adapter/account[/variant]")
    if not isinstance(entry, Mapping):
        raise ValueError(f"{where} must be an object")
    _forbid(entry, where)
    extra = sorted(set(entry) - _OFFERING_KEYS)
    if extra:
        raise ValueError(f"{where}: unknown keys {', '.join(extra)}")
    model = _text(entry.get("model"), f"{where}.model") or ""
    if model != match["model"]:
        raise ValueError(f"{where}.model must match the key's model {match['model']!r}")
    billing = entry.get("billing")
    if billing not in BILLING_CLASSES:
        raise ValueError(f"{where}.billing must be one of {sorted(BILLING_CLASSES)}")
    pools = _strings(entry.get("pools"), f"{where}.pools")
    for pool in pools:
        if not _POOL_RE.match(pool):
            raise ValueError(f"{where}.pools: {pool!r} is not llm:<account>:<window>")
    if billing == "subscription" and not pools:
        raise ValueError(f"{where}.pools must name a pool for a subscription")
    benchmarks = entry.get("benchmarks", {})
    if benchmarks is None:
        benchmarks = {}
    if not isinstance(benchmarks, Mapping):
        raise ValueError(f"{where}.benchmarks must be an object")
    extra = sorted(set(benchmarks) - set(_BENCHMARK_FIELDS))
    if extra:
        raise ValueError(f"{where}.benchmarks: unknown keys {', '.join(extra)}")
    group = _text(entry.get("group"), f"{where}.group", optional=True)
    if group is not None and group not in OFFERING_GROUP_SET:
        raise ValueError(f"{where}.group must be one of {list(OFFERING_GROUPS)}")
    return OfferingOverlay(
        key=key,
        label=_text(entry.get("label"), f"{where}.label") or "",
        provider=_text(entry.get("provider"), f"{where}.provider") or "",
        model=model,
        effort=_text(entry.get("effort"), f"{where}.effort", optional=True),
        cleverness_rank=_positive_int(
            entry.get("cleverness_rank"), f"{where}.cleverness_rank"
        )
        or 0,
        billing=billing,
        pools=pools,
        context_window=_positive_int(
            entry.get("context_window"), f"{where}.context_window", optional=True
        ),
        coding=_benchmark(benchmarks.get("coding"), f"{where}.benchmarks.coding"),
        reasoning=_benchmark(
            benchmarks.get("reasoning"), f"{where}.benchmarks.reasoning"
        ),
        price_label=_text(
            entry.get("price_label"), f"{where}.price_label", optional=True
        ),
        vendor_class=_text(
            entry.get("vendor_class"), f"{where}.vendor_class", optional=True
        ),
        evidence=_text(entry.get("evidence"), f"{where}.evidence", optional=True),
        aliases=_strings(entry.get("aliases", []), f"{where}.aliases"),
        run=_text(entry.get("run"), f"{where}.run", optional=True),
        host=_text(entry.get("host"), f"{where}.host", optional=True),
        group=group,
    )


def parse_overlay_json(raw: str, *, source: str = OVERLAY_ALIAS) -> DisplayOverlay:
    """Parse and strictly validate an overlay body; raise ``ValueError`` on any fault."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"overlay is not JSON (line {error.lineno})") from None
    if not isinstance(data, Mapping):
        raise ValueError("overlay must be a JSON object")
    _forbid(data, "overlay")
    extra = sorted(set(data) - _ROOT_KEYS)
    if extra:
        raise ValueError(f"overlay: unknown keys {', '.join(extra)}")
    version = data.get("version")
    if isinstance(version, bool) or version != OVERLAY_VERSION:
        raise ValueError(f"overlay version must be {OVERLAY_VERSION}")
    offerings = data.get("offerings")
    if not isinstance(offerings, Mapping):
        raise ValueError("overlay offerings must be an object keyed by offering key")
    parsed = [_offering(key, entry) for key, entry in offerings.items()]
    parsed.sort(key=lambda o: (o.cleverness_rank, o.key))
    return DisplayOverlay(
        version=OVERLAY_VERSION, offerings=tuple(parsed), source=source
    )


def empty_overlay(source: str, error: str) -> DisplayOverlay:
    if len(error) > _ERROR_MAX:
        error = error[: _ERROR_MAX - 1] + "…"
    return DisplayOverlay(
        version=OVERLAY_VERSION, offerings=(), source=source, error=error
    )


def load_overlay_safe(
    raw: str | None, *, source: str = OVERLAY_ALIAS
) -> DisplayOverlay:
    """Fail closed: an empty overlay with an ``error`` banner instead of raising."""
    if raw is None or not raw.strip():
        return empty_overlay(source, f"overlay missing ({OVERLAY_ALIAS})")
    try:
        return parse_overlay_json(raw, source=source)
    except (ValueError, TypeError, RecursionError) as error:
        return empty_overlay(source, f"overlay invalid ({OVERLAY_ALIAS}): {error}")


def adapt_coordinator_offerings(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Read mcpd-coord ``offerings.json`` v1 for its identity fields only.

    Returns ``{coordinator id: {provider, model, effort, pools, aliases,
    evidence, vendor_class}}``. Ladders, reserves, lane classes, roles and
    use/concurrency priors are the coordinator's policy and are dropped.
    """
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"unsupported offerings.json version {version!r}")
    rows = data.get("offerings")
    if not isinstance(rows, list):
        raise ValueError("offerings.json offerings must be a list")
    out: dict[str, dict[str, Any]] = {}
    for i, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"offerings[{i}] must be an object")
        ident = _text(row.get("id"), f"offerings[{i}].id") or ""
        pool = row.get("pool")
        pools = row.get("pools")
        if pools is None:
            pools = [] if pool in (None, "") else [pool]
        aliases = row.get("aliases")
        out[ident] = {
            "provider": row.get("cli"),
            "model": row.get("model"),
            "effort": row.get("effort") or None,
            "pools": tuple(_strings(pools, f"offerings[{i}].pools")),
            "aliases": tuple(
                _strings([] if aliases is None else aliases, f"offerings[{i}].aliases")
            ),
            "evidence": row.get("evidence"),
            "vendor_class": row.get("class"),
        }
    return out


#: Public Dec 2026 benchmark priors keyed by canonical ``evidence`` id:
#: ``(Terminal-Bench 4.1 %, HLE-Diamond %)``. ``None`` = unpublished / unverified.
_BENCH_BY_EVIDENCE: Mapping[str, tuple[float | None, float | None]] = {
    "gpt-6.3-astra": (68.2, 66.9),
    "claude-fable-5-2": (65.8, 72.4),
    "claude-opus-5-5": (65.8, None),
    "gemini-4-carbon": (64.5, None),
    "gemini-4-neon-high": (61.2, 65.3),
    "claude-sonnet-5-5": (63.9, None),
    "kimi-k3.1-pro": (None, 29.5),
    "swe-2.1": (50.0, None),
}


def _entry(
    *,
    label: str,
    provider: str,
    model: str,
    rank: int,
    billing: str,
    pools: list[str],
    effort: str | None = None,
    context_window: int | None = None,
    vendor_class: str | None = None,
    evidence: str | None = None,
    aliases: list[str] | None = None,
    price_label: str | None = None,
    run: str | None = None,
    host: str | None = None,
    group: str | None = None,
) -> dict[str, Any]:
    ev = evidence or model
    code_score, reas_score = _BENCH_BY_EVIDENCE.get(ev, (None, None))
    entry: dict[str, Any] = {
        "label": label,
        "provider": provider,
        "model": model,
        "effort": effort,
        "cleverness_rank": rank,
        "billing": billing,
        "pools": pools,
        "context_window": context_window,
        "benchmarks": {
            "coding": {
                "score": code_score,
                "bench": "terminal-bench",
                "version": "4.1",
                "scale": "pct",
                "date": "2026-12",
            },
            "reasoning": {
                "score": reas_score,
                "bench": "hle-diamond",
                "version": "1.0",
                "scale": "pct",
                "date": "2026-12",
            },
        },
        "vendor_class": vendor_class,
        "evidence": ev,
        "aliases": aliases or [],
    }
    if price_label is not None:
        entry["price_label"] = price_label
    if run is not None:
        entry["run"] = run
    if host is not None:
        entry["host"] = host
    if group is not None:
        entry["group"] = group
    return entry


_CLAUDE_SUB = ["llm:claude-sub:5h", "llm:claude-sub:7d"]
_CLAUDE_FABLE = ["llm:claude-sub:fable", "llm:claude-sub:5h", "llm:claude-sub:7d"]
_CODEX = ["llm:codex:5h", "llm:codex:weekly"]
_AGY_3P = ["llm:agy:3p5h", "llm:agy:3pweekly"]
_AGY_GEMINI = ["llm:agy:gemini5h", "llm:agy:geminiweekly"]
_DEVIN_FREE = ["llm:devin:sessions"]
_DEVIN_PAID = ["llm:devin:acu"]


def _devin_metered(
    model: str,
    label: str,
    *,
    price: str,
    vendor_class: str,
    group: str,
    context_window: int | None = None,
    effort: str | None = None,
    evidence: str | None = None,
) -> tuple[str, dict[str, Any]]:
    return (
        f"{model}@devin_tree/devin",
        dict(
            label=f"{label} (Devin)",
            provider="devin",
            model=model,
            effort=effort,
            billing="metered",
            pools=_DEVIN_PAID,
            context_window=context_window,
            vendor_class=vendor_class,
            evidence=evidence or model,
            price_label=price,
            run=f"devin -p --model {model}",
            group=group,
        ),
    )


def default_overlay_payload() -> dict[str, Any]:
    """The seed overlay: Reto's fleet in capability order (me8891697)."""
    specs: list[tuple[str, dict[str, Any]]] = [
        (
            "gpt-6.3-astra@codex_exec/codex/xhigh",
            dict(
                label="Astra 6.3 (xhigh)",
                provider="codex",
                model="gpt-6.3-astra",
                effort="xhigh",
                billing="subscription",
                pools=_CODEX,
                context_window=258_400,
                vendor_class="openai",
                aliases=["astra"],
                run="codex exec -m gpt-6.3-astra",
                group="plan",
            ),
        ),
        _devin_metered(
            "gpt-6-3-astra-xhigh",
            "Astra 6.3",
            price="$8/$40 per 1M",
            vendor_class="openai",
            group="plan",
            context_window=1_050_000,
            effort="xhigh",
            evidence="gpt-6.3-astra",
        ),
        (
            "claude-fable-5-2@claude_p/claude-sub",
            dict(
                label="Fable",
                provider="claude",
                model="claude-fable-5-2",
                billing="subscription",
                pools=_CLAUDE_FABLE,
                context_window=1_000_000,
                vendor_class="claude",
                aliases=["fable"],
                run="claude -p --model fable",
                group="plan",
            ),
        ),
        _devin_metered(
            "claude-fable-5-2-max",
            "Fable",
            price="$8/$40 per 1M",
            vendor_class="claude",
            group="plan",
            context_window=1_000_000,
            effort="max",
            evidence="claude-fable-5-2",
        ),
        (
            "claude-opus-5-5@claude_p/claude-sub",
            dict(
                label="Opus",
                provider="claude",
                model="claude-opus-5-5",
                billing="subscription",
                pools=_CLAUDE_SUB,
                context_window=1_000_000,
                vendor_class="claude",
                aliases=["opus"],
                run="claude -p --model opus",
                group="plan",
            ),
        ),
        (
            "claude-opus-5-5-high@agy/agy",
            dict(
                label="Opus (agy)",
                provider="agy",
                model="claude-opus-5-5-high",
                effort="high",
                billing="subscription",
                pools=_AGY_3P,
                context_window=1_000_000,
                vendor_class="claude",
                evidence="claude-opus-5-5",
                aliases=["agy-opus"],
                run="agy --model claude-opus-5-5-high -p",
                group="plan",
            ),
        ),
        _devin_metered(
            "claude-opus-5-5-high",
            "Opus",
            price="$4/$20 per 1M",
            vendor_class="claude",
            group="plan",
            context_window=1_000_000,
            effort="high",
            evidence="claude-opus-5-5",
        ),
        (
            "gemini-4-neon-high@agy/agy",
            dict(
                label="Neon (agy)",
                provider="agy",
                model="gemini-4-neon-high",
                effort="high",
                billing="subscription",
                pools=_AGY_GEMINI,
                context_window=1_050_000,
                vendor_class="google",
                aliases=["neon"],
                run="agy --model gemini-4-neon-high -p",
                group="plan",
            ),
        ),
        _devin_metered(
            "gemini-4-neon-high",
            "Neon",
            price="$3/$15 per 1M",
            vendor_class="google",
            group="plan",
            context_window=1_050_000,
            effort="high",
            evidence="gemini-4-neon-high",
        ),
        (
            "gemini-4-carbon@agy/agy",
            dict(
                label="Carbon (agy)",
                provider="agy",
                model="gemini-4-carbon",
                billing="subscription",
                pools=_AGY_GEMINI,
                context_window=1_050_000,
                vendor_class="google",
                aliases=["carbon"],
                run="agy --model gemini-4-carbon-high -p",
                group="exec",
            ),
        ),
        _devin_metered(
            "gemini-4-carbon-high",
            "Carbon",
            price="$4/$20 per 1M",
            vendor_class="google",
            group="exec",
            context_window=1_050_000,
            effort="high",
            evidence="gemini-4-carbon",
        ),
        _devin_metered(
            "gemini-4-argon-high",
            "Argon",
            price="$4/$20 per 1M",
            vendor_class="google",
            group="exec",
            context_window=1_050_000,
            effort="high",
            evidence="gemini-4-argon",
        ),
        (
            "claude-sonnet-5-5@claude_p/claude-sub",
            dict(
                label="Sonnet",
                provider="claude",
                model="claude-sonnet-5-5",
                billing="subscription",
                pools=_CLAUDE_SUB,
                context_window=1_000_000,
                vendor_class="claude",
                aliases=["sonnet"],
                run="claude -p --model sonnet",
                group="exec",
            ),
        ),
        (
            "claude-sonnet-5-5-high@agy/agy",
            dict(
                label="Sonnet (agy)",
                provider="agy",
                model="claude-sonnet-5-5-high",
                effort="high",
                billing="subscription",
                pools=_AGY_3P,
                context_window=1_000_000,
                vendor_class="claude",
                evidence="claude-sonnet-5-5",
                aliases=["agy-sonnet"],
                run="agy --model claude-sonnet-5-5-high -p",
                group="exec",
            ),
        ),
        _devin_metered(
            "claude-sonnet-5-5-high",
            "Sonnet",
            price="$2/$10 per 1M",
            vendor_class="claude",
            group="exec",
            context_window=1_000_000,
            effort="high",
            evidence="claude-sonnet-5-5",
        ),
        (
            "gpt-6.2-sol@codex_exec/codex",
            dict(
                label="Sol",
                provider="codex",
                model="gpt-6.2-sol",
                billing="subscription",
                pools=_CODEX,
                context_window=475_000,
                vendor_class="openai",
                aliases=["sol"],
                run="codex exec -m gpt-6.2-sol",
                group="exec",
            ),
        ),
        _devin_metered(
            "gpt-6-2-sol-high",
            "Sol",
            price="$2/$10 per 1M",
            vendor_class="openai",
            group="exec",
            context_window=1_050_000,
            effort="high",
            evidence="gpt-6.2-sol",
        ),
        _devin_metered(
            "muse-wonder-1-0-high",
            "Muse Wonder",
            price="$4/$20 per 1M",
            vendor_class="muse",
            group="exec",
            context_window=1_050_000,
            effort="high",
            evidence="muse-wonder",
        ),
        _devin_metered(
            "grok-4-7-high",
            "Grok 4.7",
            price="$2/$6 per 1M",
            vendor_class="xai",
            group="exec",
            context_window=500_000,
            effort="high",
            evidence="grok-4.7",
        ),
        (
            "kimi@kimi_tree/kimi",
            dict(
                label="Kimi K3.1 Pro",
                provider="kimi",
                model="kimi",
                billing="subscription",
                pools=["llm:kimi:5h", "llm:kimi:monthly"],
                context_window=1_000_000,
                vendor_class="moonshot",
                evidence="kimi-k3.1-pro",
                aliases=["kimi"],
                run="kimi",
                group="code",
            ),
        ),
        _devin_metered(
            "kimi-k3-1-pro-max",
            "Kimi K3.1 Pro",
            price="$2/$10 per 1M",
            vendor_class="moonshot",
            group="code",
            context_window=1_050_000,
            effort="max",
            evidence="kimi-k3.1-pro",
        ),
        _devin_metered(
            "deepseek-v4-pro-max",
            "DeepSeek V4 Pro",
            price="$1.32/$3.96 per 1M",
            vendor_class="deepseek",
            group="code",
            context_window=1_050_000,
            effort="max",
            evidence="deepseek-v4-pro",
        ),
        _devin_metered(
            "glm-5-3-high",
            "GLM-5.3",
            price="$1.4/$4.4 per 1M",
            vendor_class="zhipu",
            group="code",
            context_window=1_050_000,
            effort="high",
            evidence="glm-5.3",
        ),
        _devin_metered(
            "gemini-4-hydrogen-high",
            "Hydrogen",
            price="$1.5/$7.5 per 1M",
            vendor_class="google",
            group="code",
            context_window=1_050_000,
            effort="high",
            evidence="gemini-4-hydrogen",
        ),
        _devin_metered(
            "ergo-1-0-high",
            "Ergo 1.0",
            price="$1/$3 per 1M",
            vendor_class="ergo",
            group="code",
            context_window=1_000_000,
            effort="high",
            evidence="ergo-1.0",
        ),
        (
            "swe-2-1-max@devin_tree/devin",
            dict(
                label="SWE-2.1 (Devin)",
                provider="devin",
                model="swe-2-1-max",
                effort="max",
                billing="free",
                pools=_DEVIN_FREE,
                context_window=262_144,
                vendor_class="cognition",
                evidence="swe-2.1",
                run="devin -p --model swe-2-1-max",
                group="code",
            ),
        ),
        (
            "swe-2@devin_tree/devin",
            dict(
                label="SWE-2 (Devin)",
                provider="devin",
                model="swe-2",
                billing="free",
                pools=_DEVIN_FREE,
                context_window=262_144,
                vendor_class="cognition",
                run="devin -p --model swe-2-high",
                group="code",
            ),
        ),
        (
            "swe-2-flash-high@devin_tree/devin",
            dict(
                label="SWE-2 Flash (Devin)",
                provider="devin",
                model="swe-2-flash-high",
                effort="high",
                billing="free",
                pools=_DEVIN_FREE,
                context_window=262_144,
                vendor_class="cognition",
                evidence="swe-2-flash",
                run="devin -p --model swe-2-flash-high",
                group="code",
            ),
        ),
        _devin_metered(
            "gemini-3-8-flash-high",
            "Gemini 3.8 Flash",
            price="$0.75/$3.75 per 1M",
            vendor_class="google",
            group="code",
            context_window=1_050_000,
            effort="high",
            evidence="gemini-3.8-flash",
        ),
        _devin_metered(
            "nemotron-3-ultra-high",
            "Nemotron 3 Ultra",
            price="$0.6/$2.4 per 1M",
            vendor_class="nvidia",
            group="code",
            context_window=1_000_000,
            effort="high",
            evidence="nemotron-3-ultra",
        ),
        _devin_metered(
            "adaptive",
            "Adaptive",
            price="$0.5/$2 per 1M",
            vendor_class="cognition",
            group="code",
            evidence="adaptive",
        ),
        _devin_metered(
            "deepseek-v4-1-flash-1214-max",
            "DeepSeek V4.1 Flash",
            price="$0.3/$1.2 per 1M",
            vendor_class="deepseek",
            group="code",
            context_window=1_050_000,
            effort="max",
            evidence="deepseek-v4.1-flash",
        ),
        _devin_metered(
            "nemotron-3-5-super-high",
            "Nemotron 3.5 Super",
            price="$0.2/$0.5 per 1M",
            vendor_class="nvidia",
            group="code",
            context_window=1_050_000,
            effort="high",
            evidence="nemotron-3.5-super",
        ),
        _devin_metered(
            "claude-haiku-5-5-high",
            "Haiku 5.5",
            price="$0.1/$0.5 per 1M",
            vendor_class="claude",
            group="code",
            context_window=1_000_000,
            effort="high",
            evidence="claude-haiku-5-5",
        ),
        _devin_metered(
            "gpt-6-luna-high",
            "GPT-6 Luna",
            price="$0.1/$0.5 per 1M",
            vendor_class="openai",
            group="code",
            context_window=1_000_000,
            effort="high",
            evidence="gpt-6-luna",
        ),
        _devin_metered(
            "deepseek-v4-flash-max",
            "DeepSeek V4 Flash",
            price="$0.14/$0.28 per 1M",
            vendor_class="deepseek",
            group="code",
            context_window=1_050_000,
            effort="max",
            evidence="deepseek-v4-flash",
        ),
        _devin_metered(
            "glm-5-3-flash-high",
            "GLM-5.3 Flash",
            price="$0.15/$0.5 per 1M",
            vendor_class="zhipu",
            group="code",
            context_window=1_000_000,
            effort="high",
            evidence="glm-5.3-flash",
        ),
        _devin_metered(
            "nemotron-3-5-lightning-high",
            "Nemotron 3.5 Lightning",
            price="$0.05/$0.2 per 1M",
            vendor_class="nvidia",
            group="code",
            context_window=1_050_000,
            effort="high",
            evidence="nemotron-3.5-lightning",
        ),
        (
            "local-model@local/local",
            dict(
                label="Local (serving)",
                provider="local",
                model="local-model",
                billing="local",
                pools=[],
                context_window=131_072,
                vendor_class="local",
                run="sglang-ask",
                group="code",
            ),
        ),
        (
            "openrouter-example@openai_compat/openrouter",
            dict(
                label="OpenRouter (example)",
                provider="openrouter",
                model="openrouter-example",
                billing="metered",
                pools=["llm:openrouter:credits"],
                vendor_class="openrouter",
                price_label="per token (OpenRouter list price)",
                run="precis router (openrouter)",
                group="code",
            ),
        ),
    ]
    rows = [(key, _entry(rank=i, **kw)) for i, (key, kw) in enumerate(specs, start=1)]
    return {
        "_doc": (
            "Display overlay for the model-availability view (me8892396). "
            "Display order and pool wiring only; llm_catalog and llm_account "
            "remain the source of truth."
        ),
        "version": OVERLAY_VERSION,
        "offerings": dict(rows),
    }
