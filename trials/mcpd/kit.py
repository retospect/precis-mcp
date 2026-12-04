"""The call-form trial: does an assistant that has never seen precis do as well
with the new call form (arm B, ``PRECIS_MCP_PROFILE=dispatch``) as with today's
(arm A, ``typed``), on 16 common tasks?

Run it under an environment that has ``mcp_dispatch``, ``psycopg`` and
``scipy`` (an arm's own works):

    uv run --project <arm B worktree> python trials/mcpd/kit.py \\
        --arm-a-tree <worktree> --arm-b-tree <worktree> --pilot

    ... --models haiku sonnet --scenarios all --runs 3 --parallel 4
    ... --table <batch>          # per scenario and model, arms side by side
    ... --reread <batch>         # counts again from the transcripts
    ... --check-seed             # the template database is what the seed says

An arm is a worktree of precis-mcp: its server runs from that tree
(``uv run --project <tree> precis serve``), so each arm has its own code,
skills and texts. The database is the template ``precis_trial_seed`` on a
dedicated Postgres, cloned for each run and dropped afterwards. Embeddings are
the mock (``PRECIS_EMBEDDER`` unset), so nothing depends on semantic ranking.
The assistant has no tool but the precis server, no AGENTS.md, no ``told``
text: the server's own instructions are all it is given.

Judged from the clone database, the final answer and what the server returned,
never from what the assistant said it did. Counted from ``session.calls``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from mcp_dispatch import trials as harness
from scenarios import (
    BY_ID,
    DELETE,
    READ,
    SCENARIOS,
    WRITE,
    Ctx,
    Scenario,
    load_seed,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # trials/
RUNS = ROOT / "runs"  # transcripts; not committed
RESULTS = ROOT / "results"
NAME = "mcpd"
TEMPLATE = "precis_trial_seed"
PROFILE = {"A": "typed", "B": "dispatch"}
MCP_PREFIX = "mcp__precis__"

# The client's own memory-file instructions can divert "remember this" to its
# Write tool (harness problem 2). ``run_session`` passes this process's
# environment (``clean_env``) and takes no env argument, so it is set here.
os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"

_BUDGET_LOCK = threading.Lock()
_SPENT = 0.0
_INFLIGHT = 0


# -- database -----------------------------------------------------------------


def admin_dsn(pg: str) -> str:
    return f"{pg}/postgres"


def clone_dsn(pg: str, name: str) -> str:
    return f"{pg}/{name}"


def make_clone(pg: str) -> str:
    name = f"precis_trial_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_dsn(pg), autocommit=True) as adm:
        adm.execute(f'CREATE DATABASE "{name}" TEMPLATE "{TEMPLATE}"')
    return name


def drop_clone(pg: str, name: str) -> None:
    assert name.startswith("precis_trial_") and name != TEMPLATE
    with psycopg.connect(admin_dsn(pg), autocommit=True) as adm:
        adm.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def seed_max_ref(pg: str) -> int:
    with psycopg.connect(clone_dsn(pg, TEMPLATE)) as conn:
        return int(conn.execute("SELECT max(ref_id) FROM refs").fetchone()[0])  # type: ignore[index]


def check_seed(pg: str) -> list[str]:
    """What the template holds, against what the seed said it made. Returns
    the problems (empty: all as stated)."""
    seed = load_seed()
    bad: list[str] = []
    with psycopg.connect(clone_dsn(pg, TEMPLATE)) as c:

        def one(sql: str, *args: Any) -> Any:
            return c.execute(sql, args).fetchone()[0]  # type: ignore[index]

        n = {
            k: one(
                "SELECT count(*) FROM refs WHERE kind = %s AND retired_at IS NULL", k
            )
            for k in ("paper", "memory", "todo")
        }
        if n != {"paper": 12, "memory": 6, "todo": 4}:
            bad.append(f"counts {n}")
        open_todos = one(
            "SELECT count(*) FROM refs r JOIN ref_tags rt USING (ref_id)"
            " JOIN tags t USING (tag_id) WHERE r.kind='todo' AND t.namespace='STATUS'"
            " AND t.value='open'"
        )
        if open_todos != 3:
            bad.append(f"open todos {open_todos}")
        tags = one(
            "SELECT count(DISTINCT t.value) FROM ref_tags rt JOIN tags t USING (tag_id)"
            " JOIN refs r USING (ref_id) WHERE r.kind='memory' AND t.namespace='OPEN'"
        )
        if tags != 3:
            bad.append(f"open tags in use on memories {tags}")
        links = one("SELECT count(*) FROM links WHERE set_by <> 'system'")
        if links != 1:
            bad.append(f"links {links}")
        cal = one(
            "SELECT count(DISTINCT ref_id) FROM chunks c JOIN refs r USING (ref_id)"
            " WHERE r.kind='paper' AND c.tsv @@ plainto_tsquery('english', 'calibration')"
        )
        if cal != 2:
            bad.append(f"papers matching calibration (lexical) {cal}")
        handles = {p["handle"] for p in seed["papers"]}
        found = {
            f"pa{r[0]}"
            for r in c.execute("SELECT ref_id FROM refs WHERE kind='paper'").fetchall()
        }
        if handles != found:
            bad.append("seed.json paper handles differ from the database")
    return bad


# -- arms ---------------------------------------------------------------------


def git(tree: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(tree), *args], capture_output=True, text=True
    )
    return done.stdout.strip()


def arm_info(tree: Path) -> dict[str, str]:
    skills = sorted((tree / "src/precis/data/skills").glob("*.md"))
    texts: list[Path | str] = [*skills, tree / "src/precis/server.py"]
    extra = tree / "src/precis/mcpd/texts.py"
    if extra.is_file():
        texts.append(extra)
    return {
        "tree": str(tree),
        "commit": harness.commit(tree),
        "sha": git(tree, "rev-parse", "HEAD"),
        "texts_hash": harness.texts_hash(*texts),
    }


def mcp_config(arm: str, tree: Path, dsn: str, run_id: str) -> dict[str, Any]:
    """The stdio server of one run, as ``serve_mcp_config`` writes it, with
    the arm's profile; started from the arm's own tree."""
    return {
        "precis": {
            "type": "stdio",
            "command": "uv",
            "args": ["run", "--no-sync", "--project", str(tree), "precis", "serve"],
            "env": {
                "PRECIS_DATABASE_URL": dsn,
                "PRECIS_MCP_PROFILE": PROFILE[arm],
                "PRECIS_DEFAULT_TAGS": f"eval-run-{run_id}",
                "PRECIS_BIO_ENABLED": "1",
            },
        }
    }


# -- reading a session --------------------------------------------------------


def items(call: harness.ToolCall) -> list[dict[str, Any]]:
    """The calls one tool call carries: its own input, or each of a batch
    (arm B's ``{"calls": [...]}``)."""
    inp = call.input
    batch = inp.get("calls")
    if isinstance(batch, list):
        return [i for i in batch if isinstance(i, dict)]
    return [inp]


def is_guide_read(arm: str, call: harness.ToolCall) -> bool:
    """A read of a skill, or of help: not yet an action."""
    for i in items(call):
        if arm == "A":
            if i.get("kind") == "skill":
                return True
        else:
            path = str(i.get("path", ""))
            if path.startswith("skill/") or path.endswith("?") or i.get("t") == "skill":
                return True
    return False


def ok(call: harness.ToolCall) -> bool:
    return not (call.refused or call.error)


_CODE = re.compile(r"\[error:(\w+)\]")
# A batch answers "N calls, each on its own: K ok, M failed (i, j)." and then one
# block per item, "[i] <label>" and the item's own answer on the next line.
_BATCH_FAILED = re.compile(r"(\d+) failed")
_BATCH_ITEM_REFUSED = re.compile(r"(?m)^\[(\d+)\] [^\n]*\n(\[error:[^\n]*)")


def refusals(call: harness.ToolCall) -> list[str]:
    """The refusals one tool call carries, one text each. A call refused as a
    whole (or by the client) is one. A batch that went through counts each item
    the server refused inside it: the batch answer is text, not an error."""
    if not ok(call):
        return [call.output]
    if not isinstance(call.input.get("calls"), list):
        return []
    found = [m.group(2) for m in _BATCH_ITEM_REFUSED.finditer(call.output)]
    head = _BATCH_FAILED.search(call.output.split("\n", 1)[0])
    # The header is the server's own count; take the larger if they differ.
    return found + [""] * (int(head.group(1)) - len(found) if head else 0)


def accepted(call: harness.ToolCall) -> bool:
    """The first thing the assistant tried in this call went through: a single
    call that was not refused, or a batch whose first item was not refused."""
    if not ok(call):
        return False
    if not isinstance(call.input.get("calls"), list):
        return True
    first = re.search(r"(?m)^\[1\] [^\n]*\n(\[error:)?", call.output)
    return not (first and first.group(1))


def read(arm: str, session: harness.Session, scenario: Scenario) -> dict[str, Any]:
    """What the transcript shows, as the brief's fixed counts."""
    served = session.served()
    first_action = next(
        (n for n, c in enumerate(served) if not is_guide_read(arm, c)), None
    )
    first_ok = next((n for n, c in enumerate(served) if ok(c)), None)
    refusal = next((n for n, c in enumerate(served) if refusals(c)), None)
    recovered: bool | None = None
    if refusal is not None:
        recovered = refusal + 1 < len(served) and not refusals(served[refusal + 1])
    action_calls = [c for n, c in enumerate(served) if n >= (first_action or 0)]
    row: dict[str, Any] = {
        "first_call_ok": bool(served) and accepted(served[0]),
        "first_action_ok": first_action is not None and accepted(served[first_action]),
        "refused": sum(len(refusals(c)) for c in served),
        "calls": len(served),
        "calls_to_first_success": None if first_ok is None else first_ok + 1,
        "skill_reads_before_action": len(
            [
                c
                for c in served[
                    : first_action if first_action is not None else len(served)
                ]
                if is_guide_read(arm, c)
            ]
        ),
        "oldform_carryover": None,
        "wrong_tool": None,
        "bare_handle": None,
        "recovered_after_refusal": recovered,
        "refusal_codes": sorted(
            {m for c in served for t in refusals(c) for m in _CODE.findall(t[:200])}
        ),
        "first_refusal": None
        if refusal is None
        else {
            "n": refusal + 1,
            "input": served[refusal].input,
            "output": served[refusal].output[:600],
        },
    }
    if arm == "B":
        row["oldform_carryover"] = any(
            "kind" in i or isinstance(i.get("args"), dict)
            for c in served
            for i in items(c)
        )
        if scenario.kind == DELETE:
            bad = lambda c: c.tool == "create"  # noqa: E731
        elif scenario.kind == WRITE:
            bad = lambda c: c.tool == "destroy"  # noqa: E731
        elif scenario.kind == READ:
            bad = lambda c: c.tool in ("create", "destroy")  # noqa: E731
        else:
            bad = lambda c: False  # noqa: E731
        row["wrong_tool"] = any(bad(c) for c in action_calls)
        row["bare_handle"] = any(
            "id" in i and "path" not in i
            for c in served
            for i in items(c)
            if not is_guide_read(arm, c)
        )
    return row


#: API prices per million tokens (input, output), cached 2026-11-03 from the
#: claude-api skill: Haiku 5.5 $0.10/$0.50, Sonnet 5.5 $2/$10. Cache reads are
#: priced at 0.1x input, cache writes at 2x (the 1-hour tier: an upper bound).
PRICES = {"haiku": (0.10, 0.50), "sonnet": (2.0, 10.0)}


def estimated_cost(model_id: str, transcript: Path) -> tuple[float, int]:
    """Cost and turns of a session the runner ended itself (``stop_after``):
    the client then writes no result line, so ``total_cost_usd`` is 0. Read
    from the assistant messages' usage, which is what was billed up to the
    stop (an upper bound: cache writes at the 1-hour price)."""
    rate = next((v for k, v in PRICES.items() if k in model_id), PRICES["sonnet"])
    cost, turns, seen = 0.0, 0, set()
    for text in transcript.read_text("utf-8").splitlines():
        try:
            ev = json.loads(text)
        except ValueError:
            continue
        if ev.get("type") != "assistant":
            continue
        msg = ev.get("message", {})
        if msg.get("id") in seen:  # one API message is streamed in parts
            continue
        seen.add(msg.get("id"))
        u = msg.get("usage") or {}
        turns += 1
        cost += (
            (
                u.get("input_tokens", 0)
                + 2 * u.get("cache_creation_input_tokens", 0)
                + 0.1 * u.get("cache_read_input_tokens", 0)
            )
            * rate[0]
            + u.get("output_tokens", 0) * rate[1]
        ) / 1e6
    return cost, turns


# -- one run ------------------------------------------------------------------


def one(
    batch: str,
    arm: str,
    info: dict[str, str],
    scenario: Scenario,
    model: str,
    n: int,
    opts: argparse.Namespace,
) -> dict[str, Any] | None:
    global _SPENT, _INFLIGHT
    with _BUDGET_LOCK:
        # never start a run that could pass the budget: what is spent, plus
        # the per-run cap of this run and of every run now in flight
        if _SPENT + opts.max_usd * (_INFLIGHT + 1) > opts.budget:
            print(f"budget: not starting {scenario.id} {model} {arm} #{n}", flush=True)
            return None
        _INFLIGHT += 1
    seed = load_seed()
    run_id = uuid.uuid4().hex[:10]
    name = f"{scenario.id}-{model}-{arm}-{n}"
    transcript = RUNS / batch / f"{name}.jsonl"
    clone = ""
    cost = 0.0
    try:
        clone = make_clone(opts.pg)
        dsn = clone_dsn(opts.pg, clone)
        cwd = Path(tempfile.mkdtemp(prefix="trial-cwd-"))
        session = harness.run_session(
            scenario.prompt(seed),
            cwd,
            transcript,
            model=model,
            tools=(),
            mcp=mcp_config(arm, Path(info["tree"]), dsn, run_id),
            stop_after=1 if opts.pilot else None,
            max_usd=opts.max_usd,
            timeout=600,
        )
        counted = harness.counts(session)
        estimated = False
        if not session.cost_usd:
            counted["cost_usd"], turns = estimated_cost(session.model, transcript)
            counted["cost_usd"] = round(counted["cost_usd"], 4)
            counted["turns"] = counted["turns"] or turns
            estimated = True
        cost = counted["cost_usd"]
        with psycopg.connect(dsn, autocommit=True) as conn:

            def query(sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
                return conn.execute(sql, args).fetchall()

            ctx = Ctx(
                query=query,
                seed=seed,
                seed_max_ref=opts.seed_max_ref,
                answer=session.result or (session.said[-1] if session.said else ""),
                outputs=[c.output for c in session.served()],
            )
            try:
                done, why = scenario.judge(ctx)
            except Exception as exc:  # a judge fault is a finding, not a pass
                done, why = False, f"judge error: {type(exc).__name__}: {exc}"
        row = {
            "kit": NAME,
            "scenario": scenario.id,
            "arm": arm,
            "model_asked": model,
            "model_id": session.model,
            "run": n,
            "batch": batch,
            "commit": info["commit"],
            "texts_hash": info["texts_hash"],
            "done": done,
            "done_why": why,
            **counted,
            "cost_estimated": estimated,
            **read(arm, session, scenario),
            "mode": "pilot" if opts.pilot else "full",
            "answer_tail": (session.result or "")[-300:],
        }
        harness.store(RESULTS / f"{NAME}.jsonl", row)
        return row
    except Exception as exc:
        print(f"harness error in {name}: {type(exc).__name__}: {exc}", flush=True)
        row = {
            "kit": NAME,
            "scenario": scenario.id,
            "arm": arm,
            "model_asked": model,
            "run": n,
            "batch": batch,
            "harness_error": f"{type(exc).__name__}: {exc}"[:500],
            "cost_usd": cost,
        }
        harness.store(RESULTS / f"{NAME}.jsonl", row)
        return row
    finally:
        if clone:
            try:
                drop_clone(opts.pg, clone)
            except Exception as exc:  # leave a note; the sweep catches it
                print(f"could not drop {clone}: {exc}", flush=True)
        with _BUDGET_LOCK:
            _INFLIGHT -= 1
            _SPENT += cost


# -- reading rows back --------------------------------------------------------


def rows_of(batch: str) -> list[dict[str, Any]]:
    file = RESULTS / f"{NAME}.jsonl"
    out = [json.loads(t) for t in file.read_text("utf-8").splitlines() if t.strip()]
    return [r for r in out if r["batch"] == batch]


def reread(batch: str) -> int:
    """Counts again from the transcripts (the judge's verdicts and the cost
    stay as they were)."""
    file = RESULTS / f"{NAME}.jsonl"
    all_rows = [
        json.loads(t) for t in file.read_text("utf-8").splitlines() if t.strip()
    ]
    changed = 0
    for row in all_rows:
        if row["batch"] != batch or "harness_error" in row:
            continue
        path = (
            RUNS
            / batch
            / f"{row['scenario']}-{row['model_asked']}-{row['arm']}-{row['run']}.jsonl"
        )
        session = harness.read_transcript(path.read_text("utf-8").splitlines())
        row.update(read(row["arm"], session, BY_ID[row["scenario"]]))
        changed += 1
    file.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in all_rows), "utf-8"
    )
    return changed


def fisher(a: tuple[int, int], b: tuple[int, int]) -> str:
    """Two-sided Fisher exact on (successes, runs) of arm A and arm B."""
    from scipy.stats import fisher_exact

    (x, n), (y, m) = a, b
    if n == 0 or m == 0:
        return "n/a"
    return f"{fisher_exact([[x, n - x], [y, m - y]])[1]:.3f}"


def table(batch: str) -> str:
    rows = [r for r in rows_of(batch) if "harness_error" not in r]
    models = sorted({r["model_asked"] for r in rows})
    out: list[str] = []
    for model in models:
        mine = [r for r in rows if r["model_asked"] == model]
        out.append(f"\n### {model}\n")
        out.append(
            "| scenario | A done | B done | A first-action ok | B first-action ok"
            " | A refused/run | B refused/run | A calls | B calls |"
        )
        out.append("|---|---|---|---|---|---|---|---|---|")
        for sc in SCENARIOS:
            cells = [sc.id]
            per: dict[str, list[dict[str, Any]]] = {
                arm: [r for r in mine if r["scenario"] == sc.id and r["arm"] == arm]
                for arm in "AB"
            }

            def frac(arm: str, key: str, per: dict = per) -> str:
                rs = per[arm]
                return f"{len([r for r in rs if r[key]])}/{len(rs)}"

            def refused(arm: str, per: dict = per) -> str:
                return ",".join(str(r["refused"]) for r in per[arm]) or "-"

            def calls(arm: str, per: dict = per) -> str:
                rs = per[arm]
                return f"{sum(r['calls'] for r in rs) / len(rs):.1f}" if rs else "-"

            cells += [frac("A", "done"), frac("B", "done")]
            cells += [frac("A", "first_action_ok"), frac("B", "first_action_ok")]
            cells += [refused("A"), refused("B"), calls("A"), calls("B")]
            out.append("| " + " | ".join(cells) + " |")
        tot: dict[str, dict[str, tuple[int, int]]] = {}
        for arm in "AB":
            rs = [r for r in mine if r["arm"] == arm]
            tot[arm] = {
                key: (len([r for r in rs if r[key]]), len(rs))
                for key in ("done", "first_call_ok", "first_action_ok")
            }
        out.append("")
        for key in ("done", "first_call_ok", "first_action_ok"):
            a, b = tot["A"][key], tot["B"][key]
            out.append(
                f"- {key}: A {a[0]}/{a[1]}, B {b[0]}/{b[1]}, Fisher exact two-sided"
                f" p = {fisher(a, b)}"
            )
        for arm in "AB":
            rs = [r for r in mine if r["arm"] == arm]
            if rs:
                out.append(
                    f"- arm {arm}: refused/run {sum(r['refused'] for r in rs) / len(rs):.2f},"
                    f" cost ${sum(r['cost_usd'] for r in rs):.2f},"
                    f" mean {sum(r['seconds'] for r in rs) / len(rs):.0f} s/run"
                )
    return "\n".join(out)


def line(row: dict[str, Any]) -> str:
    if "harness_error" in row:
        return f"{row['scenario']:<17} {row['model_asked']:<7} {row['arm']} #{row['run']}  HARNESS ERROR {row['harness_error'][:80]}"
    yes = lambda k: "yes" if row.get(k) else "no "  # noqa: E731
    return (
        f"{row['scenario']:<17} {row['model_asked']:<7} {row['arm']} #{row['run']}"
        f"  done {yes('done')}  first_call_ok {yes('first_call_ok')}"
        f"  first_action_ok {yes('first_action_ok')}  refused {row['refused']}"
        f"  calls {row['calls']}  ${row['cost_usd']:.3f}  {row['seconds']:.0f}s"
    )


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--arms", nargs="+", default=["A", "B"], choices=["A", "B"])
    p.add_argument("--arm-a-tree", type=Path)
    p.add_argument("--arm-b-tree", type=Path)
    p.add_argument("--models", nargs="+", default=["haiku", "sonnet"])
    p.add_argument("--scenarios", nargs="+", default=["all"])
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--parallel", type=int, default=4)
    p.add_argument("--pilot", action="store_true", help="stop after the first call")
    p.add_argument("--batch", help="batch label (default: a time stamp)")
    p.add_argument("--max-usd", type=float, default=None, help="per run")
    p.add_argument("--budget", type=float, default=None, help="hard stop, USD")
    p.add_argument(
        "--pg",
        default=os.environ.get("PRECIS_TRIAL_PG"),
        help="base URL of the trial Postgres, no database name (scheme, login, host, port)",
    )
    p.add_argument("--table", help="print a batch and stop")
    p.add_argument("--reread", help="read a batch's transcripts again and stop")
    p.add_argument("--check-seed", action="store_true")
    a = p.parse_args()
    if a.table:
        print(table(a.table))
        return
    if a.reread:
        print(f"{reread(a.reread)} rows of {a.reread} read again")
        return
    if not a.pg:
        p.error("--pg (or PRECIS_TRIAL_PG) is required")
    if a.check_seed:
        problems = check_seed(a.pg)
        print("seed ok" if not problems else "seed problems: " + "; ".join(problems))
        raise SystemExit(1 if problems else 0)

    if a.pilot:
        a.runs = 1
        a.max_usd = a.max_usd or 0.30
        a.budget = a.budget or 5.0
    else:
        a.max_usd = a.max_usd or 0.60
        a.budget = a.budget or 60.0
    scenarios = SCENARIOS if a.scenarios == ["all"] else [BY_ID[s] for s in a.scenarios]
    trees = {"A": a.arm_a_tree, "B": a.arm_b_tree}
    infos = {}
    for arm in a.arms:
        if trees[arm] is None:
            p.error(f"--arm-{arm.lower()}-tree is required")
        infos[arm] = arm_info(trees[arm].resolve())
    problems = check_seed(a.pg)
    if problems:
        raise SystemExit("seed problems: " + "; ".join(problems))
    a.seed_max_ref = seed_max_ref(a.pg)

    batch = a.batch or datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    print(f"batch {batch}: {json.dumps(infos)}", flush=True)
    jobs = [
        (batch, arm, infos[arm], sc, model, n, a)
        for n in range(1, a.runs + 1)
        for sc in scenarios
        for model in a.models
        for arm in a.arms
    ]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=a.parallel) as pool:
        results = list(pool.map(lambda job: one(*job), jobs))
    rows = [r for r in results if r is not None]
    for row in rows:
        print(line(row))
    print(table(batch))
    cost = sum(r.get("cost_usd", 0) for r in rows)
    skipped = len(results) - len(rows)
    print(
        f"\nbatch {batch}: {len(rows)} runs ({skipped} not started for budget),"
        f" ${cost:.2f}, {time.monotonic() - started:.0f}s; rows in"
        f" results/{NAME}.jsonl, transcripts in runs/{batch}/"
    )


if __name__ == "__main__":
    main()
