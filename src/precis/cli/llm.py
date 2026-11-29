"""``precis llm`` — drive the LLM catalog from the CLI (``llm-catalog`` (git-only)).

    precis llm seed             # mint/refresh a card per model precis runs
    precis llm seed --frontier  # + the curated frontier open-weight ladder (OSS)
    precis llm seed --all       # both default + frontier
    precis llm seed --slullama --model qwen3-235b-a22b  # + a static remote-tunnel card
    precis llm reconcile        # run one reconcile pass now (facts + drift), forced
    precis llm list             # list the catalog cards
    precis llm cost --days 7    # mine llm_call_log: per lane/pass/ref spend + wall-clock

Slice 1 is read-only: the catalog is machine-maintained (seed + reconcile), and
agents *read* it via search/get. The whole thing ships dark — an empty catalog is
byte-identical to today's behaviour.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from precis.cli._common import bind_process_store, resolve_dsn
from precis.errors import BadInput
from precis.store import Store


def add_parser(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "llm", help="LLM catalog — model choice as a queryable resource."
    )
    lsub = p.add_subparsers(dest="llm_cmd", required=True)

    s = lsub.add_parser("seed", help="Mint/refresh a card per model precis runs.")
    s.add_argument("--database-url", default=None, help="Postgres DSN override.")
    s.add_argument(
        "--frontier",
        action="store_true",
        help="Seed the curated frontier open-weight ladder (Opus→Haiku) instead "
        "of the models precis already runs.",
    )
    s.add_argument(
        "--all",
        action="store_true",
        help="Seed both the default (models precis runs) and frontier ladders.",
    )
    s.add_argument(
        "--kimi",
        action="store_true",
        help="Seed the Kimi Code subscription cards (kimi-for-coding, k3*, "
        "billing=subscription) instead of the default/frontier ladders.",
    )
    s.add_argument(
        "--slullama",
        action="store_true",
        help="Seed the static remote-cluster tunnel card (e.g. a Slurm-HPC "
        "Ollama endpoint) instead of the default/frontier ladders.",
    )
    s.add_argument(
        "--model",
        default=None,
        help="[--slullama] Server-side model tag the tunnelled endpoint expects "
        "(required).",
    )
    s.add_argument(
        "--model-id",
        default=None,
        help="[--slullama] Precis-side handle for the card "
        "(env: PRECIS_SLULLAMA_MODEL_ID, default: qwen-hpc).",
    )
    s.add_argument(
        "--host",
        default=None,
        help="[--slullama] Host holding the SSH tunnel "
        "(env: PRECIS_SLULLAMA_HOST, else the cluster.gateway_host "
        "setting / PRECIS_GATEWAY_HOST; required if none is set).",
    )
    s.add_argument(
        "--endpoint",
        default=None,
        help="[--slullama] Tunnel's local OpenAI-compat endpoint "
        "(env: PRECIS_SLULLAMA_ENDPOINT, default: http://127.0.0.1:11435/v1).",
    )
    s.add_argument(
        "--max-parallel",
        type=int,
        default=None,
        help="[--slullama] Concurrency cap — the shared-node slot capacity "
        "(env: PRECIS_SLULLAMA_MAX_PARALLEL, default: 3).",
    )

    r = lsub.add_parser(
        "reconcile", help="Run one reconcile pass now (refresh facts + flag drift)."
    )
    r.add_argument("--database-url", default=None, help="Postgres DSN override.")

    ls = lsub.add_parser("list", help="List the catalog cards.")
    ls.add_argument("--database-url", default=None, help="Postgres DSN override.")

    t = lsub.add_parser("tote", help="Show a model's realized-telemetry rollup.")
    t.add_argument("model", help="Model id (e.g. claude-opus-5-5).")
    t.add_argument("--database-url", default=None, help="Postgres DSN override.")

    o = lsub.add_parser(
        "observe", help="Derive + record observed axes from llm_call_log telemetry."
    )
    o.add_argument("model", help="Model id (e.g. claude-opus-5-5).")
    o.add_argument("--database-url", default=None, help="Postgres DSN override.")

    s = lsub.add_parser(
        "select", help="Deterministic requirement→model pick (the slice-4 policy)."
    )
    s.add_argument(
        "--tier",
        default="frontier",
        help="Tier floor / budget band + degrade target.",
    )
    s.add_argument("--axis", default=None, help="Dominant capability axis (e.g. code).")
    s.add_argument(
        "--min", type=int, default=1, help="Minimum ordinal on the axis (1..5)."
    )
    s.add_argument(
        "--window", type=int, default=None, help="Required input window (tokens)."
    )
    s.add_argument("--tools", action="store_true", help="Require tool support.")
    s.add_argument(
        "--structured", action="store_true", help="Require structured output."
    )
    s.add_argument(
        "--transport",
        default=None,
        help="Prefer an offering on this transport (e.g. local — honoured only "
        "while a serving host is live, else the cloud offering books).",
    )
    s.add_argument("--database-url", default=None, help="Postgres DSN override.")

    ch = lsub.add_parser(
        "choose",
        help="Task→requirement (LLM judge) → model (policy) — the slice-5 loop.",
    )
    ch.add_argument("task", help="A description of the task to route.")
    ch.add_argument("--tier", default="frontier", help="Tier floor / degrade target.")
    ch.add_argument("--database-url", default=None, help="Postgres DSN override.")

    dec = lsub.add_parser(
        "decide", help="Explain a shadow routing decision; no LLM call."
    )
    dec.add_argument("prompt", help="Prompt whose routing requirements to inspect.")
    dec.add_argument("--source", required=True, help="Operation source tag.")
    dec.add_argument("--tier", required=True, help="Tier floor / degrade target.")
    dec.add_argument("--tools", action="store_true", help="Require tool support.")
    dec.add_argument("--privacy", choices=["default", "local-only"], default="default")
    dec.add_argument(
        "--work-class",
        choices=["background", "deliverable", "interactive"],
        default=None,
    )
    dec.add_argument("--database-url", default=None, help="Postgres DSN override.")

    su = lsub.add_parser(
        "suitability",
        help="Recompute the suitability ledger and print the posteriors, "
        "then the factory lane-model table (builds, exploration share, "
        "outcomes by task kind); writes the posteriors to model cards "
        "unless --dry-run. No LLM call.",
    )
    su.add_argument(
        "--model", default=None, help="Restrict the rollup to one model id."
    )
    su.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute the posteriors without writing any card.",
    )
    su.add_argument(
        "--days", type=int, default=30, help="Outcome window in days (default 30)."
    )
    su.add_argument("--database-url", default=None, help="Postgres DSN override.")

    dm = lsub.add_parser(
        "decide-mode",
        help="Set or clear a decide() mode row — 'default' writes "
        "llm.decide.mode, a prefix writes llm.decide.<prefix>, --kind "
        "writes llm.decide.kind.<task_kind>. --show lists every "
        "llm.decide.* row.",
    )
    dm.add_argument(
        "prefix",
        nargs="?",
        help="'default' or a task-kind prefix (e.g. code — the segment "
        "before the first dot or colon). Omit with --kind or --show.",
    )
    dm.add_argument(
        "mode",
        nargs="?",
        help="legacy | shadow | on | clear | embedding (claim.dedup only)",
    )
    dm.add_argument(
        "--kind",
        default=None,
        metavar="TASK_KIND",
        help="Write the exact task-kind row llm.decide.kind.<task_kind> — "
        "outranks the prefix and default rows.",
    )
    dm.add_argument(
        "--show",
        action="store_true",
        help="List every llm.decide.* row (key, value, updated_at).",
    )
    dm.add_argument("--database-url", default=None, help="Postgres DSN override.")

    co = lsub.add_parser(
        "cost",
        help="Mine llm_call_log — per lane / pass / ref / model: calls, real-$, "
        "wall-clock. Read-only. (All dispatch LLM lanes; non-LLM compute excluded.)",
    )
    co.add_argument(
        "--days", type=int, default=7, help="Trailing window in days (default 7)."
    )
    co.add_argument(
        "--by",
        default="transport",
        choices=["transport", "source", "ref", "model"],
        help="Group by lane (transport), pass (source), entity (ref), or model.",
    )
    co.add_argument(
        "--source", default=None, help="Restrict to one pass label (e.g. quest_tick)."
    )
    co.add_argument("--limit", type=int, default=40, help="Max rows (default 40).")
    co.add_argument("--database-url", default=None, help="Postgres DSN override.")

    ev = lsub.add_parser(
        "eval",
        help="Golden-task eval: run a model on precis's own tasks → measured-eval "
        "ordinals (slice 11). EXPENSIVE — runs real model calls.",
    )
    ev.add_argument("model", help="Candidate model id (e.g. qwen3.6-27b).")
    ev.add_argument(
        "--compare",
        default=None,
        metavar="MODEL_B",
        help="Second model — run both over the gold set and print an A/B table "
        "(implies --no-record).",
    )
    _ep_help = (
        "JSON object pinning a booked variant (meta.endpoints shape, gripe "
        "162624): keys provider, quant, tag (OpenRouter 'provider/quant'), "
        'max_input, max_output, e.g. \'{"provider": "DeepInfra", '
        '"quant": "fp8", "tag": "deepinfra/fp8"}\'.'
    )
    for side in ("a", "b"):
        ev.add_argument(
            f"--placement-{side}",
            choices=["local", "cloud"],
            default=None,
            help=f"[--compare] Strict rung filter for model {side.upper()}; a "
            "run that lands elsewhere FAILS (PlacementMismatch), never a tie.",
        )
        ev.add_argument(
            f"--endpoint-{side}",
            default=None,
            metavar="JSON",
            help=f"[--compare] Booked endpoint for model {side.upper()}: " + _ep_help,
        )
    ev.add_argument(
        "--tier",
        default="medium",
        help="Tier the candidate runs under (transport selection).",
    )
    ev.add_argument(
        "--gold", default=None, help="Gold-set JSON path (default: the seed set)."
    )
    ev.add_argument(
        "--no-record",
        action="store_true",
        help="Score + print only; do not write measured-eval ordinals to the card.",
    )
    ev.add_argument(
        "--account",
        default=None,
        metavar="NAME",
        help="Run every request on this hosted account's own endpoint + key "
        "(never router.route), for this model only, and record per "
        "(account, model). Works on a disabled account — the eval never "
        "reads or changes `enabled`. Mutually exclusive with --compare, "
        "--placement-a/-b and --endpoint-a/-b. Without it a single-model "
        "run goes through the operator chain (which may override the "
        "model) and never records.",
    )
    ev.add_argument("--database-url", default=None, help="Postgres DSN override.")

    op = lsub.add_parser(
        "op",
        help="Per-operation model routing — the steerable registry "
        "(utils/llm/operations.py).",
    )
    opsub = op.add_subparsers(dest="op_cmd", required=True)

    opl = opsub.add_parser(
        "list",
        help="List registered operations, their defaults, and any live override.",
    )
    opl.add_argument("--database-url", default=None, help="Postgres DSN override.")

    ops = opsub.add_parser("set", help="Set a live override for one operation.")
    ops.add_argument("source", help="Operation source tag (e.g. reading_brief).")
    ops.add_argument(
        "--tier", default=None, help="Override tier (frontier/big/medium/small)."
    )
    ops.add_argument("--model", default=None, help="Override model id.")
    grp = ops.add_mutually_exclusive_group()
    grp.add_argument(
        "--chain",
        default=None,
        metavar="JSON",
        help="Per-operation rung chain — a JSON list in the llm.chain.<tier> "
        "grammar, validated through parse_chain_rungs, e.g. "
        '\'[{"placement":"local","model":"<served id>","transport":"local"}]\'. '
        "Optional per-rung keys: bare, max_tokens, timeout_s, "
        "reasoning_effort (low|medium|high, local wire only). "
        "New keys merge into the existing override row (op clear resets).",
    )
    grp.add_argument(
        "--local",
        default=None,
        metavar="MODEL",
        help="Shorthand for --chain with one local rung "
        "(placement=local, transport=local) on the served model.",
    )
    ops.add_argument("--database-url", default=None, help="Postgres DSN override.")

    opc = opsub.add_parser("clear", help="Clear the live override for one operation.")
    opc.add_argument("source", help="Operation source tag (e.g. reading_brief).")
    opc.add_argument("--database-url", default=None, help="Postgres DSN override.")


def _cmd_seed(
    store: Store,
    *,
    frontier: bool = False,
    seed_all: bool = False,
    slullama: bool = False,
    kimi: bool = False,
    model: str | None = None,
    model_id: str | None = None,
    host: str | None = None,
    endpoint: str | None = None,
    max_parallel: int | None = None,
) -> None:
    if kimi:
        from precis.utils.llm.kimi import seed_cards

        for model_id_, ref_id, created in seed_cards(store):
            verb = "created" if created else "refreshed"
            print(f"{verb} llm lm{ref_id} — {model_id_}")
        return
    if slullama:
        from precis.llm_catalog import seed_slullama_card

        if not model:
            raise SystemExit("llm seed --slullama: --model is required")
        try:
            ref_id, created = seed_slullama_card(
                store,
                model=model,
                model_id=model_id,
                host=host,
                endpoint=endpoint,
                max_parallel=max_parallel,
            )
        except ValueError as exc:
            raise SystemExit(f"llm seed --slullama: {exc}") from exc
        verb = "created" if created else "refreshed"
        print(f"{verb} llm lm{ref_id} — {model_id} (static, host={host})")
        return

    from precis.llm_catalog import seed_default_cards, seed_frontier_cards

    seeders = []
    if seed_all or not frontier:
        seeders.append(seed_default_cards)
    if seed_all or frontier:
        seeders.append(seed_frontier_cards)
    for seeder in seeders:
        for model_id, ref_id, created in seeder(store):
            verb = "created" if created else "refreshed"
            print(f"{verb} llm lm{ref_id} — {model_id}")


def _cmd_reconcile(store: Store) -> None:
    from precis.workers.llm_reconcile import run_llm_reconcile_pass

    res = run_llm_reconcile_pass(store, force=True)
    print(
        f"llm_reconcile: refreshed/flagged {res.ok} "
        f"(claimed={res.claimed}, failed={res.failed})"
    )


def _offering_label(o: dict[str, Any], card_hosts: list[str]) -> str:
    """One offering as ``transport`` (``transport(host, host)`` when it is
    locally served — nested ``served_by`` hosts, else the card-level ones)."""
    transport = str(o.get("transport") or "?")
    is_local = o.get("transport") == "local" or bool(o.get("served_by"))
    hosts = [
        str(e["host"])
        for e in (o.get("served_by") or [])
        if isinstance(e, dict) and e.get("host")
    ]
    if not hosts and is_local:
        hosts = card_hosts
    return f"{transport}({', '.join(hosts)})" if hosts else transport


def _cmd_list(store: Store) -> None:
    cards = store.list_refs(kind="llm", limit=200)
    if not cards:
        print("no llm cards yet — run `precis llm seed`")
        return
    for c in cards:
        meta = c.meta or {}
        card_hosts = [
            str(e["host"])
            for e in (meta.get("served_by") or [])
            if isinstance(e, dict) and e.get("host")
        ]
        offerings = [o for o in (meta.get("offerings") or []) if isinstance(o, dict)]
        # local first — the free operating point is what an operator scans for.
        offerings.sort(
            key=lambda o: (
                0 if (o.get("transport") == "local" or o.get("served_by")) else 1
            )
        )
        label = ", ".join(_offering_label(o, card_hosts) for o in offerings) or "—"
        print(
            f"lm{c.id}  {meta.get('model_id', '?'):32}  "
            f"floor={meta.get('tier_floor', '?')}  "
            f"offerings={label}"
        )


def _cmd_tote(store: Store, model: str) -> None:
    from precis.llm_catalog import llm_tote, llm_tote_by_source

    tote = llm_tote(store, model)
    print(
        f"tote — {model} (last 30d): {tote.calls} calls, "
        f"{_fmt_int(tote.input_tokens)}/{_fmt_int(tote.output_tokens)} tok(in/out), "
        f"${tote.cost_usd:.4f}"
    )
    if tote.error_rate is not None:
        print(f"  error rate: {tote.error_rate:.1%}")
    if tote.p50_duration_ms is not None:
        print(f"  p50 duration: {tote.p50_duration_ms:.0f} ms")
    for src, r in llm_tote_by_source(store, model):
        print(
            f"  {src}: {r.calls} calls, "
            f"{_fmt_int(r.input_tokens)}/{_fmt_int(r.output_tokens)} tok(in/out), "
            f"${r.cost_usd:.4f}"
        )


def _cmd_observe(store: Store, model: str) -> None:
    from precis.llm_catalog import record_observed_axes

    axes = record_observed_axes(store, model)
    if not axes:
        print(f"{model}: not enough telemetry to set observed axes (or no card)")
        return
    print(f"{model}: recorded observed axes {axes} (observed-telemetry)")


def _cmd_select(store: Store, args: argparse.Namespace) -> None:
    from precis.utils.llm.policy import Requirement, select_offering
    from precis.utils.llm.router import Tier

    req = Requirement(
        tier_floor=Tier(args.tier),
        axis=args.axis,
        min_ordinal=args.min,
        max_input=args.window,
        needs_tools=args.tools,
        needs_structured=args.structured,
        transport=args.transport,
    )
    sel = select_offering(store, req)
    src = "catalog" if sel.from_catalog else "tier-floor"
    print(f"model: {sel.model}  [{src}] — {sel.reason}")
    if sel.offering:
        hosts = ", ".join(
            str(e["host"])
            for e in (sel.offering.get("served_by") or [])
            if isinstance(e, dict) and e.get("host")
        )
        print(
            f"offering: transport={sel.offering.get('transport')}"
            + (f" hosts={hosts}" if hosts else "")
        )
    if sel.endpoint:
        e = sel.endpoint
        print(
            f"booked endpoint: {e.get('provider')} quant={e.get('quant')} "
            f"window={e.get('max_input')} ${e.get('price_in')}/1M in"
        )
    if sel.next_better:
        print(f"next better: {sel.next_better}")


def _cmd_choose(store: Store, args: argparse.Namespace) -> None:
    from precis.utils.llm.requirement import choose_model
    from precis.utils.llm.router import Tier

    try:
        req, sel = choose_model(store, args.task, tier_floor=Tier(args.tier))
    except ValueError as exc:
        # The judge refused or missed the schema (pydantic's ValidationError is
        # a ValueError), or --tier is unknown: a message, not a traceback.
        raise SystemExit(f"llm choose: {exc}") from exc
    axis = f"{req.axis}≥{req.min_ordinal}" if req.axis else "no axis"
    print(
        f"requirement: {axis}, tools={req.needs_tools}, window={req.max_input}, "
        f"difficulty={req.difficulty}, domain={req.domain}, "
        f"consequence={req.consequence}"
    )
    src = "catalog" if sel.from_catalog else "tier-floor"
    print(f"model: {sel.model}  [{src}] — {sel.reason}")
    if sel.endpoint:
        e = sel.endpoint
        print(
            f"booked endpoint: {e.get('provider')} quant={e.get('quant')} "
            f"window={e.get('max_input')} ${e.get('price_in')}/1M in"
        )
    if sel.next_better:
        print(f"next better: {sel.next_better}")


def _cmd_decide(store: Store, args: argparse.Namespace) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime

    from precis.utils.llm import decide, operations, recipes, router

    try:
        req = router.LlmRequest(
            tier=router.Tier(args.tier),
            prompt=args.prompt,
            source=args.source,
            tools_needed=args.tools,
            privacy_class=args.privacy,
            work_class=args.work_class,
        )
    except ValueError as exc:
        raise SystemExit(f"llm decide: {exc}") from exc
    demand = recipes.resolve(
        req.source, req.task_kind, req.consequence, req.privacy_class
    )
    req = replace(
        req,
        task_kind=demand.task_kind,
        consequence=demand.consequence,
        privacy_class=demand.privacy_class,
    )
    ledger = decide.ledger_from_store(store, now=datetime.now(UTC))
    if ledger is None:
        raise SystemExit(
            "llm decide: routing ledger unavailable; retry the catalog read"
        )
    result = decide.decide(req, decide.requirement_for(req), ledger, "shadow")
    print(json.dumps(result.explain(), indent=2))
    op = operations.resolve_op(req.source)
    tier, pinned_model = op if op else (req.tier, req.model)
    model = pinned_model or router.resolve_model(tier)
    ladder = operations.resolve_op_chain(req.source, tools_needed=req.tools_needed)
    if ladder is None:
        ladder = router.resolve_chain(tier, tools_needed=req.tools_needed, model=model)
    print("legacy: " + ", ".join(decide.rung_key(rung, model) for rung in ladder))


def _cmd_suitability(store: Store, args: argparse.Namespace) -> None:
    from precis.utils.llm.suitability import offering_key, rollup

    rows = rollup(
        store, window_days=args.days, write=not args.dry_run, model=args.model
    )
    for r in rows:
        print(
            f"{offering_key(r.model, r.adapter)} {r.task_kind} band={r.band} "
            f"label={r.label} n={r.n} n_eff={r.n_eff:.2f} "
            f"L90={r.lower90:.3f} interval=[{r.lower90:.3f}, {r.upper90:.3f}] "
            f"identity={'observed' if r.identity else 'requested only'} "
            f"drift={r.drift_at or 'no'}"
        )
    if args.dry_run:
        print(
            f"suitability: {len(rows)} posteriors computed (dry-run — nothing written)"
        )
    else:
        written = len({r.model for r in rows if r.written})
        print(f"suitability: {len(rows)} posteriors, {written} cards written")
    try:
        lane_lines = _lane_model_lines(store, window_days=args.days)
    except Exception as exc:
        # The posteriors above already printed; the table is a second read.
        lane_lines = [f"# lane models: unreadable ({type(exc).__name__}: {exc})"]
    for line in lane_lines:
        print(line)


def _lane_model_lines(store: Store, *, window_days: int) -> list[str]:
    """The factory build table (gr761723): per lane model, its build runs,
    the share that were exploration picks, and validated outcomes by task
    kind (``ok`` = review LAND or landed, ``fail`` = FIX/REVERT, land red
    or a mechanical gate failure; runs with no signal yet count in
    ``builds`` only)."""
    from precis.utils.llm.suitability import lane_model_outcomes, offering_key

    rows = lane_model_outcomes(store, window_days=window_days)
    by_model: dict[tuple[str, str, str], list[Any]] = {}
    for r in rows:
        by_model.setdefault((r.lane, r.model, r.adapter), []).append(r)
    lines = [f"# lane models ({len(by_model)} lane models, {window_days} d of builds)"]
    for (lane, model, adapter), kinds in by_model.items():
        runs = sum(k.runs for k in kinds)
        explored = sum(k.explored for k in kinds)
        share = 100 * explored / runs if runs else 0.0
        per_kind = "; ".join(
            f"{k.task_kind} ok={k.success} fail={k.failure}" for k in kinds
        )
        lines.append(
            f"  {lane} {offering_key(model, adapter)}: builds={runs} "
            f"explored={explored} ({share:.0f}%) — {per_kind}"
        )
    return lines


_DECIDE_MODE_USAGE = (
    "usage: llm decide-mode (<prefix|default> | --kind <task_kind>) "
    "<legacy|shadow|on|clear>, or --kind claim.dedup embedding, or --show"
)


def _cmd_decide_mode(store: Store, args: argparse.Namespace) -> None:
    from precis.budget import settings as budget_settings
    from precis.utils.llm import decide, live_config

    prefix = getattr(args, "prefix", None)
    mode = getattr(args, "mode", None)
    kind = getattr(args, "kind", None)
    if kind is not None and mode is None and prefix is not None:
        # argparse hands a lone trailing token to the first nargs='?'
        # positional (prefix) even when --kind makes it the mode — e.g.
        # "decide-mode --kind chunk.summarize on" parses as
        # prefix="on". --kind forbids a prefix outright, so a lone token
        # here can only be the mode.
        prefix, mode = None, prefix
    if getattr(args, "show", False):
        if prefix is not None or mode is not None or kind is not None:
            raise SystemExit(f"llm decide-mode: {_DECIDE_MODE_USAGE}")
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT key, value, updated_at FROM app_settings "
                "WHERE key LIKE 'llm.decide.%' ORDER BY key"
            ).fetchall()
        for key, value, updated_at in rows:
            print(f"{key} = {value}  ({updated_at})")
        if not rows:
            print("no llm.decide.* rows")
        return
    if kind is not None and prefix is not None:
        raise SystemExit(f"llm decide-mode: {_DECIDE_MODE_USAGE}")
    if kind is None and prefix is None:
        raise SystemExit(f"llm decide-mode: {_DECIDE_MODE_USAGE}")
    if kind is not None:
        if not str(kind).strip():
            raise SystemExit(f"llm decide-mode: {_DECIDE_MODE_USAGE}")
        key = f"llm.decide.kind.{kind}"
    else:
        if prefix == "mode":
            raise SystemExit(
                "llm decide-mode: 'mode' is reserved — 'default' writes llm.decide.mode"
            )
        key = (
            live_config.DECIDE_MODE_KEY
            if prefix == "default"
            else f"llm.decide.{prefix}"
        )
    if mode is None:
        raise SystemExit(f"llm decide-mode: {_DECIDE_MODE_USAGE}")
    if mode == "clear":
        budget_settings.clear_setting(store, key)
        print(f"cleared {key}")
    else:
        if not decide.valid_mode(mode, exact_kind=kind):
            raise SystemExit(
                f"llm decide-mode: invalid mode {mode!r}. {_DECIDE_MODE_USAGE}"
            )
        budget_settings.set_setting(store, key, mode)
        print(f"set {key} = {mode}")
    live_config.bust_cache()
    decide.reset_mode_cache()


def _fmt_int(n: int) -> str:
    """Human-terse thousands (1234567 → '1.2M', 12345 → '12.3k')."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _cmd_cost(store: Store, args: argparse.Namespace) -> None:
    from precis import route_log

    rows = route_log.spend_rollup(
        store,
        days=args.days,
        group_by=args.by,
        source=args.source,
        limit=args.limit,
    )
    scope = f" source={args.source}" if args.source else ""
    print(f"llm_call_log — last {args.days}d, by {args.by}{scope}")
    if not rows:
        print("  (no rows — the route-log started ~2026-07-14; widen --days or wait)")
        return
    # Token-shaped accounting is the headline (owner principle: accounting is
    # per-model TOKEN volume, not USD) — real-$ trails as a reference column.
    # chars stays as the ~token volume proxy for lanes with no token telemetry
    # (÷4); wall is compute time (the local lane's real cost).
    print(
        f"  {'key':<22} {'calls':>7} {'tok(in/out)':>17} {'chars(in/out)':>15} "
        f"{'wall':>8} {'err':>5} {'real $':>9}"
    )
    tot_calls = tot_wall = 0
    tot_in_tok = tot_out_tok = 0
    tot_usd = 0.0
    for r in rows:
        wall_h = r.wall_ms / 3_600_000
        chars = f"{_fmt_int(r.req_chars)}/{_fmt_int(r.resp_chars)}"
        tok = f"{_fmt_int(r.input_tokens)}/{_fmt_int(r.output_tokens)}"
        print(
            f"  {r.key[:22]:<22} {r.calls:>7} {tok:>17} {chars:>15} "
            f"{wall_h:>7.1f}h {r.errors:>5} {r.real_usd:>9.4f}"
        )
        tot_calls += r.calls
        tot_usd += r.real_usd
        tot_wall += r.wall_ms
        tot_in_tok += r.input_tokens
        tot_out_tok += r.output_tokens
    tot_tok = f"{_fmt_int(tot_in_tok)}/{_fmt_int(tot_out_tok)}"
    print(
        f"  {'TOTAL':<22} {tot_calls:>7} {tot_tok:>17} {'':>15} "
        f"{tot_wall / 3_600_000:>7.1f}h {'':>5} {tot_usd:>9.4f}"
    )
    print(
        "  note: covers all LLM lanes through dispatch — agentic/judge (full "
        "rows) +\n        corpus batch passes (llm_summarize/classify/glossary, "
        "lite rows). Non-LLM\n        compute (DFT/relax/fold, containers) is not "
        "here (never hits dispatch)."
    )


def _print_number_rule_lines(
    reports: dict[str, Any], models: tuple[str, str], gold_path: str | None
) -> None:
    """Per arm: summary mean with/without the invented-number rule + the count
    of tasks zeroed only by it (so a reader sees whether arms differ by noise)."""
    from precis.llm_eval import load_gold_set
    from precis.llm_eval.scorers import score_summary, summary_number_rule_zero

    summary_tasks = {
        t.task_id: t for t in load_gold_set(gold_path) if t.scorer == "summary"
    }
    if not summary_tasks:
        return
    print()
    for name in models:
        rows = [
            (summary_tasks[ts.task_id], ts)
            for res in reports[name].results
            for ts in res.per_task
            if ts.task_id in summary_tasks
        ]
        errored = sum(1 for _, ts in rows if ts.error)
        # Errored tasks never reached the model: out of both means (void).
        ok = [(t, ts) for t, ts in rows if not ts.error]
        if errored:
            print(f"{name}: VOID — {errored}/{len(rows)} transport errors")
        if not ok:
            continue
        n = len(ok)
        with_rule = sum(ts.score for _, ts in ok) / n
        without = (
            sum(
                score_summary(ts.response, None, {**t.expect, "number_rule": False})
                for t, ts in ok
            )
            / n
        )
        zeros = sum(
            1 for t, ts in ok if summary_number_rule_zero(ts.response, t.expect)
        )
        capped = sum(1 for _, ts in ok if ts.capped)
        print(
            f"{name}: mean with number rule {with_rule:.3f}, without "
            f"{without:.3f}, number-rule-only zeros {zeros}/{n}, "
            f"hit the token cap {capped}/{n}"
        )


def _first_error(report: Any, axis: str) -> str | None:
    """First distinct transport/dispatch error of ``axis``, truncated."""
    res = next((r for r in report.results if r.axis == axis), None)
    if res is None:
        return None
    for ts in res.per_task:
        if ts.error:
            err = str(ts.error)
            return err if len(err) <= 200 else err[:199] + "…"
    return None


def _cmd_eval(store: Store, args: argparse.Namespace) -> None:
    from precis.llm_eval import compare as _compare
    from precis.llm_eval import run_eval
    from precis.utils.llm.router import Tier

    tier = Tier(args.tier)
    account = getattr(args, "account", None)
    if account:
        clashing = [
            f"--{name.replace('_', '-')}"
            for name in (
                "compare",
                "placement_a",
                "placement_b",
                "endpoint_a",
                "endpoint_b",
            )
            if getattr(args, name, None)
        ]
        if clashing:
            raise BadInput(
                f"--account cannot be combined with {', '.join(clashing)} — "
                "an account pins the wire for a single model"
            )
    if args.compare:
        endpoints: dict[str, dict[str, Any] | None] = {}
        for side in ("a", "b"):
            raw = getattr(args, f"endpoint_{side}", None)
            if raw is None:
                endpoints[side] = None
                continue
            try:
                ep = json.loads(raw)
            except ValueError as exc:
                raise BadInput(f"--endpoint-{side}: invalid JSON: {exc}") from exc
            if not isinstance(ep, dict):
                raise BadInput(f"--endpoint-{side}: must be a JSON object")
            endpoints[side] = ep
        if not (
            getattr(args, "placement_a", None) and getattr(args, "placement_b", None)
        ):
            print(
                "warning: --compare without --placement-a/-b routes through the "
                "operator chain, which may override the candidate model."
            )
        reports = _compare(
            store,
            model_a=args.model,
            model_b=args.compare,
            tier=tier,
            gold_path=args.gold,
            record=False,
            placement_a=getattr(args, "placement_a", None),
            placement_b=getattr(args, "placement_b", None),
            endpoint_a=endpoints["a"],
            endpoint_b=endpoints["b"],
        )
        axes = sorted({a for r in reports.values() for a in r.ordinals})
        # Ordinal plus mean/n: the 1-5 bucket alone cannot separate two
        # close models (a quantisation vs its cloud original).
        print(f"{'axis':<24} {args.model:>22} {args.compare:>22}")
        for axis in axes:
            cells = []
            for name in (args.model, args.compare):
                res = next((r for r in reports[name].results if r.axis == axis), None)
                if res is None:
                    cells.append("—")
                elif res.void:
                    # A transport error means the run never reached the model;
                    # a mean here would read as "the model is bad".
                    cells.append(f"void ({res.errors}/{res.n + res.errors} err)")
                else:
                    cells.append(f"{res.ordinal} ({res.mean_score:.3f}/{res.n})")
            print(f"{axis:<24} {cells[0]:>22} {cells[1]:>22}")
        for name in (args.model, args.compare):
            for axis in axes:
                err = _first_error(reports[name], axis)
                if err:
                    print(f"{name} {axis}: first error: {err}")
        _print_number_rule_lines(reports, (args.model, args.compare), args.gold)
        skipped = reports[args.model].skipped
        if skipped:
            print(f"\nskipped ({len(skipped)}): " + "; ".join(skipped))
        return

    if account is None:
        # Unpinned: the run dispatches through the operator chain, whose
        # rungs pin their own model (gr464223) — the scores may not be the
        # candidate's, so nothing may be recorded (gr572168).
        print(
            "warning: eval without --account routes through the operator "
            "chain, which may override the candidate model — running "
            "unrecorded (--no-record); a measured-eval must be provably "
            "of the named model."
        )
    report = run_eval(
        store,
        model=args.model,
        tier=tier,
        gold_path=args.gold,
        record=account is not None and not args.no_record,
        account=account,
    )
    header = f"golden eval — {args.model} (tier {args.tier}"
    header += f", account {account})" if account else ")"
    print(header)
    for res in report.results:
        mark = "recorded" if res.recorded else "not recorded"
        if res.void:
            print(
                f"  {res.axis:<24} VOID — {res.errors}/{res.n + res.errors} "
                f"transport errors [{mark}]"
            )
            err = _first_error(report, res.axis)
            if err:
                print(f"    first error: {err}")
            continue
        print(
            f"  {res.axis:<24} ordinal {res.ordinal}  "
            f"(mean {res.mean_score:.2f} / {res.n} tasks) [{mark}]"
        )
    if report.skipped:
        print(f"  skipped ({len(report.skipped)}): " + "; ".join(report.skipped))


def _format_op_rung(rung: Any) -> str:
    """One ``chain`` rung for ``llm op list`` — ``[placement] model (transport,
    extras…)``; a non-dict entry is repr'd as-is (a malformed row still prints)."""
    if not isinstance(rung, dict):
        return repr(rung)
    detail = str(rung.get("transport") or "?")
    extras = ", ".join(
        f"{k}={v}"
        for k, v in rung.items()
        if k not in ("placement", "model", "transport")
    )
    if extras:
        detail = f"{detail}, {extras}"
    return f"[{rung.get('placement') or '?'}] {rung.get('model') or '?'} ({detail})"


def _format_op_override(override: dict) -> str:
    """One readable line for an ``llm.op.<source>`` override — the tier/model
    scalars plus a per-rung rendering of a ``chain`` (a chain-only row used to
    print as '—/—', hiding the only override such an op carries)."""
    parts: list[str] = []
    if override.get("tier"):
        parts.append(f"tier={override['tier']}")
    if override.get("model"):
        parts.append(f"model={override['model']}")
    chain = override.get("chain")
    if isinstance(chain, list):
        parts.append("chain: " + " → ".join(_format_op_rung(r) for r in chain))
    elif chain is not None:
        parts.append(f"chain={chain!r}")
    # Unknown keys ride along verbatim so a newer field is visible, not hidden.
    shown = {"tier", "model", "chain"}
    for key, value in override.items():
        if key not in shown:
            parts.append(f"{key}={value!r}")
    return " ".join(parts) if parts else "—"


def _cmd_op_list(store: Store) -> None:
    from precis.utils.llm import live_config, operations

    print("registered operations (steerable):")
    for source, default in operations.LLM_OPERATIONS.items():
        override = live_config.op_override(source)
        default_str = f"{default.tier.value}/{default.model or '(tier default)'}"
        override_str = _format_op_override(override) if override else "—"
        print(
            f"  {source:<20} {default.label:<20} default={default_str:<28} "
            f"override={override_str}"
        )

    print("\nexcluded operations (read-only, override is inert):")
    for source, excluded in operations.EXCLUDED_OPERATIONS.items():
        print(f"  {source:<20} {excluded.reason}")

    # Best-effort: surface any stray llm.op.* rows for a source not in the
    # registry (e.g. left over from a retired op, or a typo'd `set`).
    known = set(operations.LLM_OPERATIONS) | set(operations.EXCLUDED_OPERATIONS)
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT key, value FROM app_settings WHERE key LIKE %s ORDER BY key",
                (f"{operations.OP_KEY_PREFIX}%",),
            ).fetchall()
    except Exception:
        rows = []
    stray = [
        (key, value)
        for key, value in rows
        if key[len(operations.OP_KEY_PREFIX) :] not in known
    ]
    if stray:
        print("\nstray overrides (unknown source — currently inert):")
        for key, value in stray:
            print(f"  {key} = {value}")


def _cmd_op_set(store: Store, args: argparse.Namespace) -> None:
    from precis.budget import settings as budget_settings
    from precis.utils.llm import live_config, operations
    from precis.utils.llm.router import Tier, parse_chain_rungs

    if all(v is None for v in (args.tier, args.model, args.chain, args.local)):
        raise SystemExit(
            "llm op set: at least one of --tier / --model / --chain / --local "
            "is required"
        )

    chain: Any = None
    if args.local is not None:
        chain = [{"placement": "local", "model": args.local, "transport": "local"}]
    elif args.chain is not None:
        try:
            chain = json.loads(args.chain)
        except ValueError as exc:
            raise SystemExit(f"llm op set: --chain is not valid JSON: {exc}") from None
    if chain is not None:
        if not isinstance(chain, list) or not chain:
            raise SystemExit(
                "llm op set: --chain must be a non-empty JSON list of rung objects"
            )
        _, bad = parse_chain_rungs(chain)
        if bad is not None:
            reason, i, detail = bad
            raise SystemExit(f"llm op set: --chain rung {i} {reason} ({detail!r})")

    key = live_config.op_key(args.source)
    # Merge into the existing row: a set that only mentions --tier must not
    # silently drop a chain (or any key this CLI doesn't know about), which is
    # the same class of footgun the raw-SQL workaround in gr502328 hid.
    payload: dict[str, Any] = {}
    raw = budget_settings.get_setting(store, key)
    if raw:
        try:
            prev = json.loads(raw)
        except ValueError:
            prev = None  # a malformed row is replaced wholesale
        if isinstance(prev, dict):
            payload = prev
    if args.tier is not None:
        try:
            payload["tier"] = Tier(args.tier).value
        except ValueError:
            valid = ", ".join(t.value for t in Tier)
            raise SystemExit(
                f"llm op set: invalid --tier {args.tier!r} (valid: {valid})"
            ) from None
    if args.model is not None:
        payload["model"] = args.model
    if chain is not None:
        payload["chain"] = chain

    budget_settings.set_setting(store, key, json.dumps(payload))
    live_config.bust_cache()
    print(f"set {key} = {_format_op_override(payload)}")

    if args.source in operations.EXCLUDED_OPERATIONS:
        reason = operations.EXCLUDED_OPERATIONS[args.source].reason
        print(
            f"WARNING: {args.source!r} is excluded from steering ({reason}) — "
            "this override will be inert."
        )
    elif args.source not in operations.LLM_OPERATIONS:
        print(
            f"WARNING: {args.source!r} is not a registered operation — this "
            "override has no effect until it's added to LLM_OPERATIONS "
            "(utils/llm/operations.py)."
        )


def _cmd_op_clear(store: Store, args: argparse.Namespace) -> None:
    from precis.budget import settings as budget_settings
    from precis.utils.llm import live_config

    budget_settings.clear_setting(store, live_config.op_key(args.source))
    live_config.bust_cache()
    print(f"cleared {live_config.op_key(args.source)}")


def _cmd_op(store: Store, args: argparse.Namespace) -> None:
    if args.op_cmd == "list":
        _cmd_op_list(store)
    elif args.op_cmd == "set":
        _cmd_op_set(store, args)
    elif args.op_cmd == "clear":
        _cmd_op_clear(store, args)


def _bind_process_store(store: Store) -> None:
    """Bind ``store`` as the process store, as ``precis worker`` does: vault,
    route-log, budget meter, DB settings. Without it ``llm eval`` finds no
    local slot, ignores ``llm.chain.*`` settings and cannot resolve vault keys.
    """
    from precis import secrets as _secrets

    _secrets.adopt_process_store(store)
    bind_process_store(store)


def run(args: argparse.Namespace) -> None:
    store = Store.connect(resolve_dsn(args.database_url))
    _bind_process_store(store)
    if args.llm_cmd == "seed":
        _cmd_seed(
            store,
            frontier=args.frontier,
            seed_all=args.all,
            slullama=args.slullama,
            kimi=args.kimi,
            model=args.model,
            model_id=args.model_id,
            host=args.host,
            endpoint=args.endpoint,
            max_parallel=args.max_parallel,
        )
    elif args.llm_cmd == "reconcile":
        _cmd_reconcile(store)
    elif args.llm_cmd == "list":
        _cmd_list(store)
    elif args.llm_cmd == "tote":
        _cmd_tote(store, args.model)
    elif args.llm_cmd == "observe":
        _cmd_observe(store, args.model)
    elif args.llm_cmd == "select":
        _cmd_select(store, args)
    elif args.llm_cmd == "choose":
        _cmd_choose(store, args)
    elif args.llm_cmd == "decide":
        _cmd_decide(store, args)
    elif args.llm_cmd == "suitability":
        _cmd_suitability(store, args)
    elif args.llm_cmd == "decide-mode":
        _cmd_decide_mode(store, args)
    elif args.llm_cmd == "cost":
        _cmd_cost(store, args)
    elif args.llm_cmd == "eval":
        _cmd_eval(store, args)
    elif args.llm_cmd == "op":
        _cmd_op(store, args)
