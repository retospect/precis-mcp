"""``precis mesh`` — local-mesh-upkeep slice 0 surfaces.

    precis mesh eval --set <jsonl> --endpoint-url <url> --model <id>
        [--judge-endpoint-url <url> --judge-model <id>] [--pack N]
    precis mesh usefulness [--database-url DSN | --prod]
    precis mesh retest <dumpA> <dumpB> [--campaign norr-her-meta]
    precis mesh competency [--quest HANDLE] [--json]
    precis mesh competency-draft --quest HANDLE
    precis mesh grounding [--criteria F] [--cases F] [--repairs] [--json]

``eval`` runs a frozen mesh-eval set against any OpenAI-compatible
endpoint (a local vLLM/llama-swap bench or a hosted arm) and prints the
per-lane accuracy + Wilson CI, judged acceptance, reviewer cost, and the
two bars. ``usefulness`` prints the mesh-health metrics read-only.
``retest`` recomputes the frontier's folded-key test-retest between two
taxonomy discovery dumps — the auto-apply bar's reference leg.
``grounding`` replays the grounding-auditor false-approval corpus (gr634496):
per-category and per-stage tables with Wilson intervals; pass/fail only
when ``--criteria`` names owner-set limits. No model call, no database.
``loop clusters|stats`` is the kg-mesh-loop slice 1 surface: the SQL
cluster selector and the per-quest coverage metrics, read-only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from precis.errors import BadInput
from precis.utils.db import with_tcp_keepalive


def add_parser(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "mesh", help="Mesh upkeep evals + usefulness metrics (local-mesh-upkeep)."
    )
    sub = p.add_subparsers(dest="mesh_cmd", required=True)

    ev = sub.add_parser(
        "eval",
        help="Score a model on a frozen mesh-eval set — per-lane accuracy + "
        "CI, judged acceptance, the two bars. EXPENSIVE: real model calls.",
    )
    ev.add_argument(
        "--set",
        dest="sets",
        action="append",
        required=True,
        metavar="JSONL",
        help="Frozen eval set (repeatable — one per lane).",
    )
    ev.add_argument("--endpoint-url", required=True, help="OpenAI-compatible base url.")
    ev.add_argument("--model", required=True, help="Served model id.")
    ev.add_argument(
        "--api-key-env",
        default=None,
        help="Env var holding the endpoint key (default: none/dummy).",
    )
    ev.add_argument("--pack", type=int, default=1, help="categorise hubs per call.")
    ev.add_argument("--limit", type=int, default=None, help="Items per set (smoke).")
    ev.add_argument(
        "--judge-endpoint-url",
        default=None,
        help="Judge endpoint (the frontier arm); enables the acceptance read.",
    )
    ev.add_argument("--judge-model", default=None, help="Judge model id.")
    ev.add_argument(
        "--judge-api-key-env", default=None, help="Env var holding the judge key."
    )
    ev.add_argument("--out", default=None, help="Write the per-item results JSON here.")

    u = sub.add_parser(
        "usefulness",
        help="Mesh-usefulness metrics: orphans, dup candidates, "
        "stale nodes, next-hop follow-through. Read-only.",
    )
    u.add_argument("--database-url", default=None, help="Postgres DSN override.")
    u.add_argument(
        "--prod",
        action="store_true",
        help="Read PROD via the agent_ro role (the secrets-file DSN, rewritten "
        "and verified read-only).",
    )
    u.add_argument("--stale-days", type=int, default=90)
    u.add_argument("--hop-days", type=int, default=30)

    rt = sub.add_parser(
        "retest",
        help="Folded-key test-retest between two discovery dumps "
        "(the frontier self-agreement reference).",
    )
    rt.add_argument(
        "dump_a", metavar="DUMP_A", help="Run dir holding discovered.jsonl."
    )
    rt.add_argument("dump_b", metavar="DUMP_B")
    rt.add_argument("--campaign", default="norr-her-meta")
    rt.add_argument("--top", type=int, default=12)

    re_ = sub.add_parser(
        "retrieval",
        help="Retrieval eval (gardener value): search vs fisheye arms over "
        "a quest's rubric-question gold set — recall@10 + tokens-to-first-gold.",
    )
    re_.add_argument("--gold", required=True, metavar="JSONL")
    re_.add_argument(
        "--arm",
        choices=["search", "fisheye", "both"],
        default="both",
        help="Which arm(s) to run (default: both).",
    )
    re_.add_argument("--k", type=int, default=30, help="Search hits per question.")
    re_.add_argument("--database-url", default=None, help="Postgres DSN override.")
    re_.add_argument(
        "--prod",
        action="store_true",
        help="Read PROD via the agent_ro role (secrets-file DSN, rewritten "
        "and verified read-only).",
    )
    re_.add_argument("--out", default=None, help="Write the report JSON here.")

    rc = sub.add_parser(
        "retrieval-compare",
        help="Compare two retrieval-eval reports across a gardener pass "
        "(keep / no effect).",
    )
    rc.add_argument("before", metavar="BEFORE", help="Report JSON before the pass.")
    rc.add_argument("after", metavar="AFTER", help="Report JSON after the pass.")

    for name, helptext in (
        (
            "competency",
            "Per-question pass/warn/fail/regressed for quest "
            "competency questions (read-only; the nightly cadence alerts).",
        ),
        (
            "competency-draft",
            "Print model-drafted candidate expected handles "
            "for a quest's questions; writes nothing.",
        ),
    ):
        cp = sub.add_parser(name, help=helptext)
        cp.add_argument(
            "--quest",
            default=None,
            metavar="HANDLE",
            required=name == "competency-draft",
        )
        cp.add_argument("--database-url", default=None, help="Postgres DSN override.")
        cp.add_argument(
            "--prod", action="store_true", help="Read PROD via the agent_ro role."
        )
        if name == "competency":
            cp.add_argument("--json", action="store_true", help="Emit JSON.")

    gr = sub.add_parser(
        "grounding",
        help="Grounding-auditor false-approval eval: replay the held-out "
        "corpus, print per-category and per-stage tables (Wilson 95%). "
        "Report only unless --criteria is given. No model, no DB.",
    )
    gr.add_argument(
        "--criteria",
        default=None,
        metavar="JSON",
        help="Owner-written limits; pass/fail (exit 1) only with this flag. "
        "Null values are not judged.",
    )
    gr.add_argument("--cases", default=None, metavar="JSONL", help="Corpus override.")
    gr.add_argument(
        "--repairs", action="store_true", help="Add the repair-proposal suite."
    )
    gr.add_argument("--json", action="store_true", help="Emit JSON, not tables.")

    lp = sub.add_parser(
        "loop",
        help="kg-mesh-loop slice 1: cluster selector + coverage metrics. "
        "Read-only SQL.",
    )
    lsub = lp.add_subparsers(dest="loop_cmd", required=True)
    for name, helptext in (
        (
            "clusters",
            "Rank qualifying quest clusters (>=8 hubs, <1 stance edge "
            "per hub). SQL only.",
        ),
        (
            "stats",
            "Per-quest coverage metrics: hubs, stamped, stance density, "
            "proposed/accepted/reverted writes, tokens, agreement.",
        ),
    ):
        lp2 = lsub.add_parser(name, help=helptext)
        lp2.add_argument("--database-url", default=None, help="Postgres DSN override.")
        lp2.add_argument(
            "--prod",
            action="store_true",
            help="Read PROD via the agent_ro role (secrets-file DSN, "
            "rewritten and verified read-only).",
        )
        lp2.add_argument(
            "--min-hubs",
            type=int,
            default=None,
            help="Cluster qualifier: minimum hub count (default 8).",
        )
        lp2.add_argument(
            "--max-stance-per-hub",
            type=float,
            default=None,
            metavar="N",
            help="Cluster qualifier: stance edges per hub must be < N (default 1.0).",
        )
        lp2.add_argument(
            "--quest",
            default=None,
            metavar="ID",
            help="Pin one quest (e.g. qu164903): select its cluster "
            "regardless of rank; refuses when it doesn't qualify.",
        )
        lp2.add_argument(
            "--json", action="store_true", help="Emit JSON instead of the table."
        )


def _judge_fn(cfg: Any) -> Any:
    """Build a frontier judge: ask the judge endpoint to accept/reject a reply."""

    from precis.mesh_eval.runner import (
        CallResult,
        JudgeVerdict,
        endpoint_caller,
    )
    from precis.mesh_eval.sets import MeshItem

    caller = endpoint_caller(cfg)

    def _judge(item: MeshItem, response: str) -> JudgeVerdict:
        prompt = (
            "You are the reviewer for an automated graph-upkeep worker.\n\n"
            "TASK GIVEN TO THE WORKER:\n"
            f"{(item.prompt or '')[:6000]}\n\n"
            "WORKER'S REPLY:\n"
            f"{response[:4000]}\n\n"
            "The correct answer (gold):\n"
            f"{json.dumps(item.gold, ensure_ascii=False)[:4000]}\n\n"
            "Judge the worker's reply against the gold: does it get the "
            "materially same answer (same entities, relations, verdict — "
            "allowing different wording)? Reply with a JSON object and "
            'nothing else: {"accept": true} or {"accept": false, '
            '"reason": "<short>"}.'
        )
        res: CallResult = caller([{"role": "user", "content": prompt}], 512)
        if res.error:
            raise RuntimeError(f"judge call failed: {res.error}")
        from precis.mesh_eval.scorers import _last_json

        data = _last_json(res.text, (dict,))
        if not isinstance(data, dict) or not isinstance(data.get("accept"), bool):
            raise RuntimeError(f"judge reply unparseable: {res.text[:200]!r}")
        return JudgeVerdict(
            accepted=data["accept"],
            input_tokens=res.input_tokens,
            output_tokens=res.output_tokens,
            cost_usd=res.cost_usd,
        )

    return _judge


def _cmd_eval(args: argparse.Namespace) -> None:
    import os

    from precis.mesh_eval.runner import (
        EndpointConfig,
        endpoint_caller,
        render_report,
        run_set,
    )
    from precis.mesh_eval.sets import load_set

    api_key = os.environ.get(args.api_key_env, "dummy") if args.api_key_env else "dummy"
    cand = endpoint_caller(
        EndpointConfig(
            base_url=args.endpoint_url,
            model=args.model,
            api_key=api_key,
        )
    )
    judge = None
    if args.judge_endpoint_url:
        if not args.judge_model:
            raise BadInput("--judge-endpoint-url needs --judge-model")
        jkey = (
            os.environ.get(args.judge_api_key_env, "dummy")
            if args.judge_api_key_env
            else "dummy"
        )
        judge = _judge_fn(
            EndpointConfig(
                base_url=args.judge_endpoint_url,
                model=args.judge_model,
                api_key=jkey,
            )
        )

    reports = []
    references: dict[str, dict[str, Any]] = {}
    for path in args.sets:
        eset = load_set(path)
        references[eset.lane] = eset.reference
        reports.append(
            run_set(
                eset,
                cand,
                model=args.model,
                judge_fn=judge,
                limit=args.limit,
                pack=args.pack,
            )
        )
    print(render_report(reports, references=references))
    if args.out:
        out = Path(args.out)
        out.write_text(
            json.dumps(
                [
                    {
                        "lane": r.lane,
                        "model": r.model,
                        "n": r.n,
                        "errors": r.errors,
                        "accuracy": r.accuracy,
                        "ci": [r.ci_lo, r.ci_hi],
                        "n_judged": r.n_judged,
                        "n_accepted": r.n_accepted,
                        "per_item": [
                            {
                                "item_id": i.item_id,
                                "score": i.score,
                                "error": i.error,
                                "detail": i.detail,
                                "judge_accepted": i.judge_accepted,
                                "judge_error": i.judge_error,
                            }
                            for i in r.per_item
                        ],
                    }
                    for r in reports
                ],
                indent=1,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        print(f"per-item results -> {out}", file=sys.stderr)


def _prod_ro_dsn() -> str:
    """The secrets-file DSN rewritten to ``agent_ro`` and verified on a real
    connection (same path ``scripts/guide-web`` uses). Loaded by file path:
    ``import precis_web`` pulls fastapi, absent in a non-web env."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "readonly_dsn",
        Path(__file__).resolve().parents[3] / "src" / "precis_web" / "readonly_dsn.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    dsn_file = Path.home() / ".secrets" / "pw" / "PRECIS_DATABASE_URL"
    ro = mod.rewrite_dsn(dsn_file.read_text(encoding="utf-8"))
    mod.verify_read_only(ro)
    return ro


def _cmd_grounding(args: argparse.Namespace) -> None:
    from precis.mesh_eval.grounding import (
        build_report,
        evaluate_criteria,
        format_report,
        load_cases,
        load_criteria,
        run_case,
        score_repairs,
    )

    cases = load_cases(args.cases)
    runs = [run_case(c) for c in cases]
    report = build_report(runs)
    repairs = score_repairs(runs) if args.repairs else None
    rows = None
    if args.criteria:
        rows = evaluate_criteria(report, load_criteria(args.criteria))
    if args.json:
        out: dict[str, Any] = report.to_json()
        if rows is not None:
            out["criteria"] = rows
        if repairs is not None:
            out["repairs"] = {
                "claims": repairs.claims,
                "correct": [repairs.correct.k, repairs.correct.n],
                "rows": repairs.rows,
            }
        print(json.dumps(out, indent=1, ensure_ascii=False))
    else:
        print(format_report(report, criteria_rows=rows, repairs=repairs))
    if rows and not all(r["passed"] for r in rows):
        raise SystemExit(1)


def _cmd_usefulness(args: argparse.Namespace) -> None:
    from precis.mesh_eval.usefulness import collect_usefulness, format_usefulness

    if args.prod:
        dsn = _prod_ro_dsn()
    else:
        from precis.cli._common import resolve_dsn

        dsn = resolve_dsn(args.database_url)

    import psycopg

    with psycopg.connect(with_tcp_keepalive(dsn)) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rep = collect_usefulness(
            conn, stale_days=args.stale_days, hop_days=args.hop_days
        )
        conn.rollback()
    print(format_usefulness(rep))


def _cmd_retrieval(args: argparse.Namespace) -> None:
    from precis.mesh_eval.retrieval import (
        load_gold,
        render_report,
        run_retrieval,
    )

    if args.prod:
        dsn = _prod_ro_dsn()
    else:
        from precis.cli._common import resolve_dsn

        dsn = resolve_dsn(args.database_url)

    from precis.config import load_config
    from precis.store import Store

    gold = load_gold(args.gold)
    arms = ("search", "fisheye") if args.arm == "both" else (args.arm,)
    store = Store.connect(dsn)
    try:
        embedder = None
        if "search" in arms:
            from precis.cli._common import cli_embedder

            # needed=False: hybrid degrades to lexical-only, the same call
            # the verb makes when the embedder is down.
            embedder = cli_embedder(
                load_config(), store, needed=False, prog="precis mesh retrieval"
            )
        report = run_retrieval(
            store,
            gold,
            arms=arms,
            k=args.k,
            embedder=embedder,
            gold_path=str(args.gold),
        )
    finally:
        store.close()
    print(render_report(report))
    if args.out:
        out = Path(args.out)
        out.write_text(
            json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8"
        )
        print(f"report -> {out}", file=sys.stderr)


def _cmd_competency(args: argparse.Namespace) -> None:
    from precis.config import load_config
    from precis.mesh_eval import competency
    from precis.store import Store

    if args.prod:
        dsn = _prod_ro_dsn()
    else:
        from precis.cli._common import resolve_dsn

        dsn = resolve_dsn(args.database_url)
    store = Store.connect(dsn)
    try:
        from precis.cli._common import cli_embedder

        embedder = cli_embedder(
            load_config(), store, needed=False, prog="precis mesh competency"
        )
        try:
            if args.mesh_cmd == "competency-draft":
                print(competency.draft(store, args.quest, embedder=embedder))
            else:
                print(
                    competency.report(
                        store, args.quest, as_json=args.json, embedder=embedder
                    )
                )
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
    finally:
        store.close()


def _cmd_retrieval_compare(args: argparse.Namespace) -> None:
    from precis.mesh_eval.retrieval import (
        compare,
        load_report,
        render_comparison,
    )

    cmp = compare(load_report(args.before), load_report(args.after))
    print(render_comparison(cmp))


def _cmd_loop(args: argparse.Namespace) -> None:
    """``mesh loop clusters|stats`` — read-only SQL on the same DSN path
    as ``mesh usefulness`` (``--prod`` reuses :func:`_prod_ro_dsn`, the
    ``agent_ro`` rewrite + verified-refusal guard)."""
    from precis.graph.mesh_loop.clusters import (
        DEFAULT_MAX_STANCE_PER_HUB,
        DEFAULT_MIN_HUBS,
    )

    min_hubs = args.min_hubs if args.min_hubs is not None else DEFAULT_MIN_HUBS
    max_density = (
        args.max_stance_per_hub
        if args.max_stance_per_hub is not None
        else DEFAULT_MAX_STANCE_PER_HUB
    )
    pin: int | None = None
    if args.quest is not None:
        raw = args.quest.strip().lower()
        raw = raw[2:] if raw.startswith("qu") else raw
        try:
            pin = int(raw)
        except ValueError:
            raise BadInput(
                f"--quest needs a quest id or handle, got {args.quest!r}",
                next="e.g. --quest 164903 or --quest qu164903",
            ) from None

    if args.prod:
        dsn = _prod_ro_dsn()
    else:
        from precis.cli._common import resolve_dsn

        dsn = resolve_dsn(args.database_url)

    import psycopg

    with psycopg.connect(with_tcp_keepalive(dsn)) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        if args.loop_cmd == "clusters":
            from precis.graph.mesh_loop.clusters import (
                cluster_for_quest,
                clusters_json,
                format_clusters,
                select_clusters,
            )

            rows = (
                [
                    cluster_for_quest(
                        conn,
                        pin,
                        min_hubs=min_hubs,
                        max_stance_per_hub=max_density,
                    )
                ]
                if pin is not None
                else select_clusters(
                    conn, min_hubs=min_hubs, max_stance_per_hub=max_density
                )
            )
            if args.json:
                print(json.dumps(clusters_json(rows), indent=1, ensure_ascii=False))
            else:
                print(
                    format_clusters(
                        rows, min_hubs=min_hubs, max_stance_per_hub=max_density
                    )
                )
        elif args.loop_cmd == "stats":
            from precis.graph.mesh_loop.clusters import cluster_for_quest
            from precis.graph.mesh_loop.stats import (
                LoopStats,
                collect_stats,
                format_stats,
                stats_json,
            )

            rep = collect_stats(conn, min_hubs=min_hubs, max_stance_per_hub=max_density)
            if pin is not None:
                cluster_for_quest(
                    conn,
                    pin,
                    min_hubs=min_hubs,
                    max_stance_per_hub=max_density,
                )
                rep = LoopStats(
                    rows=[r for r in rep.rows if r.cluster.quest_id == pin],
                    clusters_left=rep.clusters_left,
                    active_quests=rep.active_quests,
                )
            if args.json:
                print(json.dumps(stats_json(rep), indent=1, ensure_ascii=False))
            else:
                print(format_stats(rep))
        else:  # pragma: no cover - argparse enforces required=True
            raise BadInput(f"unknown mesh loop subcommand {args.loop_cmd!r}")
        conn.rollback()


def _cmd_retest(args: argparse.Namespace) -> None:
    from precis.mesh_eval.retest import folded_agreement, format_retest
    from precis.taxonomy.config import load_campaign

    config = load_campaign(args.campaign)
    r = folded_agreement(args.dump_a, args.dump_b, config.measurand_aliases)
    print(format_retest(r))


def run(args: argparse.Namespace) -> None:
    if args.mesh_cmd == "eval":
        _cmd_eval(args)
    elif args.mesh_cmd == "grounding":
        _cmd_grounding(args)
    elif args.mesh_cmd == "usefulness":
        _cmd_usefulness(args)
    elif args.mesh_cmd == "retest":
        _cmd_retest(args)
    elif args.mesh_cmd == "retrieval":
        _cmd_retrieval(args)
    elif args.mesh_cmd == "retrieval-compare":
        _cmd_retrieval_compare(args)
    elif args.mesh_cmd in ("competency", "competency-draft"):
        _cmd_competency(args)
    elif args.mesh_cmd == "loop":
        _cmd_loop(args)
    else:  # pragma: no cover - argparse enforces required=True
        raise BadInput(f"unknown mesh subcommand {args.mesh_cmd!r}")
