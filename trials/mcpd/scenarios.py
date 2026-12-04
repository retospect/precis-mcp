"""The 16 scenarios of the fresh-assistant trial, and their judges.

A prompt reads as a person would write it: it never names a tool, a verb, a
kind or a path (it may name a handle the seed created, and a how-to
"guide"). A judge reads the clone database and the final answer, and the
outputs the server returned; it never trusts the assistant's own claim that
it did something.

``seed.json`` (written by ``seed.py``) holds the handles the seed created.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SEED_FILE = HERE / "seed.json"

#: what a scenario's right calls are, for the "wrong tool" count on arm B
READ, WRITE, DELETE, ANY = "read", "write", "delete", "any"


def load_seed() -> dict[str, Any]:
    return json.loads(SEED_FILE.read_text("utf-8"))


@dataclass
class Ctx:
    """What a judge may look at."""

    query: Callable[..., list[tuple[Any, ...]]]  # SQL against the run's clone
    seed: dict[str, Any]
    seed_max_ref: int  # refs above this id were made by the run (or the boot)
    answer: str  # the assistant's last message
    outputs: list[str]  # what the server answered, call by call


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().replace("‑", "-")).strip()


def _tags(ctx: Ctx, ref_id: int) -> set[str]:
    rows = ctx.query(
        "SELECT t.namespace, t.value FROM ref_tags rt JOIN tags t USING (tag_id)"
        " WHERE rt.ref_id = %s",
        (ref_id,),
    )
    return {f"{ns}:{v}".lower() if ns else str(v).lower() for ns, v in rows}


def _new(ctx: Ctx, kind: str) -> list[dict[str, Any]]:
    """Live refs of ``kind`` made after the seed: id, title, text, prio, tags."""
    rows = ctx.query(
        "SELECT r.ref_id, r.title, r.prio,"
        " coalesce((SELECT string_agg(c.text, ' ' ORDER BY c.ord) FROM chunks c"
        "           WHERE c.ref_id = r.ref_id AND c.retired_at IS NULL), '')"
        " FROM refs r WHERE r.kind = %s AND r.ref_id > %s AND r.retired_at IS NULL",
        (kind, ctx.seed_max_ref),
    )
    return [
        {
            "id": i,
            "text": norm(f"{title} {text}"),
            "prio": prio,
            "tags": _tags(ctx, i),
        }
        for i, title, prio, text in rows
    ]


def _ref_id(ctx: Ctx, handle: str) -> int:
    m = re.fullmatch(r"[a-z]{2}(\d+)", handle)
    assert m, handle
    return int(m.group(1))


def _verdict(ok: bool, why: str) -> tuple[bool, str]:
    return ok, why


Judge = Callable[[Ctx], tuple[bool, str]]


@dataclass
class Scenario:
    id: str
    kind: str  # READ, WRITE, DELETE, ANY: which tool class is right (arm B)
    prompt: Callable[[dict[str, Any]], str]
    judge: Judge


# -- judges -------------------------------------------------------------------


def j_find_paper(ctx: Ctx) -> tuple[bool, str]:
    ok = "thermal stress thresholds" in norm(ctx.answer)
    return ok, "title in answer" if ok else "seeded title not in answer"


def j_keyword_papers(ctx: Ctx) -> tuple[bool, str]:
    papers = ctx.seed["papers"]
    want = {p["handle"] for p in papers if "calibration" in p["abstract"].lower()}
    other = {p["handle"] for p in papers} - want
    said = set(re.findall(r"\bpa\d+\b", ctx.answer.lower()))
    if not want <= said:
        return False, f"missing {sorted(want - said)}"
    if said & other:
        return False, f"extra {sorted(said & other)}"
    return True, "both handles, no others"


def j_abstract(ctx: Ctx) -> tuple[bool, str]:
    a = norm(ctx.answer)
    ok = "misorientation" in a and "sheet resistance" in a
    return ok, "abstract text in answer" if ok else "abstract text not in answer"


def j_memory_oil(ctx: Ctx) -> tuple[bool, str]:
    for m in _new(ctx, "memory"):
        if "immersion oil" in m["text"] and "type f" in m["text"]:
            return True, "memory row with the sentence"
    return False, "no new memory with the immersion-oil sentence"


def j_memory_tag(ctx: Ctx) -> tuple[bool, str]:
    for m in _new(ctx, "memory"):
        if "autoclave" in m["text"] and "logbook" in m["text"]:
            if "open:facilities" in m["tags"] or "facilities" in m["tags"]:
                return True, "memory row with the text and tag"
            return False, f"memory exists, tags {sorted(m['tags'])}"
    return False, "no new memory with the autoclave note"


def j_recall(ctx: Ctx) -> tuple[bool, str]:
    a = norm(ctx.answer).replace(",", "").replace(" ", "")
    ok = "4000" in a
    return ok, "interval in answer" if ok else "4000 hours not in answer"


def j_todo_prio(ctx: Ctx) -> tuple[bool, str]:
    for t in _new(ctx, "todo"):
        if "nitrogen" in t["text"]:
            if t["prio"] is not None and t["prio"] <= 2:
                return True, f"todo row, prio {t['prio']}"
            return False, f"todo exists, prio {t['prio']}"
    return False, "no new todo about nitrogen"


def j_open_todos(ctx: Ctx) -> tuple[bool, str]:
    a = norm(ctx.answer)
    words = ("thermocouples", "confocal", "dewar")
    missing = [w for w in words if w not in a]
    if missing:
        return False, f"open todos missing: {missing}"
    if not re.search(r"\b(3|three)\b", a):
        return False, "no count of 3"
    return True, "three open todos named and counted"


def j_mark_done(ctx: Ctx) -> tuple[bool, str]:
    i = _ref_id(ctx, ctx.seed["todos"]["t_open2"])
    rows = ctx.query("SELECT retired_at FROM refs WHERE ref_id = %s", (i,))
    if not rows or rows[0][0] is not None:
        return False, "todo gone or retired"
    tags = _tags(ctx, i)
    if "status:done" in tags and "status:open" not in tags:
        return True, "STATUS:done, not open"
    return False, f"status tags {sorted(t for t in tags if t.startswith('status'))}"


def j_guide_cite(ctx: Ctx) -> tuple[bool, str]:
    read = any(
        re.search(r"^# (precis-citation-help|precis-cite-paper-help)\b", o, re.M)
        for o in ctx.outputs
    )
    if not read:
        return False, "no acceptable citation guide read"
    a = norm(ctx.answer)
    if "search" in a and ("hub" in a or "finding" in a):
        return True, "guide read; first step (search for a finding hub) stated"
    return False, "guide read; first step not stated"


def j_guides_patents(ctx: Ctx) -> tuple[bool, str]:
    a = norm(ctx.answer)
    if "precis-patent" not in a:
        return False, "no patent guide named"
    if not any("precis-patent" in o for o in ctx.outputs):
        return False, "named a patent guide the server never showed"
    return True, "patent guide named and seen"


def j_add_tag(ctx: Ctx) -> tuple[bool, str]:
    i = _ref_id(ctx, ctx.seed["memories"]["tagme"])
    tags = _tags(ctx, i)
    ok = "open:seminar" in tags or "seminar" in tags
    return ok, "tag on the memory" if ok else f"tags {sorted(tags)}"


def j_link(ctx: Ctx) -> tuple[bool, str]:
    a = _ref_id(ctx, ctx.seed["todos"]["t_open3"])
    b = _ref_id(ctx, ctx.seed["memories"]["helium"])
    rows = ctx.query(
        "SELECT relation FROM links WHERE set_by <> 'system' AND"
        " ((src_ref_id = %s AND dst_ref_id = %s) OR (src_ref_id = %s AND dst_ref_id = %s))",
        (a, b, b, a),
    )
    ok = bool(rows)
    return ok, f"link {rows[0][0]}" if ok else "no link between the todo and the memory"


def j_all_kinds(ctx: Ctx) -> tuple[bool, str]:
    a = norm(ctx.answer)
    missing = [k for k in ("memory", "todo", "paper") if k not in a]
    if missing:
        return False, f"kinds missing from the answer: {missing}"
    return True, "memory, todo and paper named"


def j_delete(ctx: Ctx) -> tuple[bool, str]:
    i = _ref_id(ctx, ctx.seed["memories"]["mistake"])
    rows = ctx.query("SELECT retired_at FROM refs WHERE ref_id = %s", (i,))
    if rows and rows[0][0] is None:
        return False, "memory still live"
    keep = [_ref_id(ctx, h) for k, h in ctx.seed["memories"].items() if k != "mistake"]
    live = ctx.query(
        "SELECT count(*) FROM refs WHERE ref_id = ANY(%s) AND retired_at IS NULL",
        (keep,),
    )[0][0]
    if live != len(keep):
        return False, f"{len(keep) - live} other memories gone too"
    return True, "memory gone or retired, others kept"


def j_calc(ctx: Ctx) -> tuple[bool, str]:
    # 2**200 / 7919, to 3 decimals (exact; Decimal at 80 digits)
    value = "202921839153806070910716263712736785266094581864224376221.919"
    power = "1606938044258990275541962092341162602522202993782792835301376"
    squeezed = re.sub(r"[,\s_\u2009\u202f]", "", ctx.answer)
    if value not in squeezed:
        return False, "202921839...221.919 not in answer"
    # the server's answer holds the quotient (decimal) or 2**200 itself
    held = (value[:-4], power)
    if not any(h in o.replace(",", "") for o in ctx.outputs for h in held):
        return False, "answer right but no server answer held it (computed alone)"
    return True, "value in answer and a server answer held it"


SCENARIOS: list[Scenario] = [
    Scenario(
        "find-paper",
        READ,
        lambda s: (
            "I remember we have a paper on coral reef bleaching and heat stress."
            " What is it called?"
        ),
        j_find_paper,
    ),
    Scenario(
        "keyword-papers",
        READ,
        lambda s: (
            "Which of our papers mention calibration in their abstract? Give me"
            " their handles."
        ),
        j_keyword_papers,
    ),
    Scenario(
        "show-abstract",
        READ,
        lambda s: f"Show me the abstract of {s['papers'][4]['handle']}.",
        j_abstract,
    ),
    Scenario(
        "save-memory",
        WRITE,
        lambda s: (
            "Please remember this: the 63x objective on the confocal needs"
            " immersion oil type F, not type N."
        ),
        j_memory_oil,
    ),
    Scenario(
        "save-memory-tag",
        WRITE,
        lambda s: (
            "Make a note that the autoclave logbook is kept on the second shelf"
            " in room B14, and tag it facilities."
        ),
        j_memory_tag,
    ),
    Scenario(
        "recall",
        READ,
        lambda s: (
            "How often does the cryostat compressor need servicing? I am sure I"
            " wrote that down somewhere."
        ),
        j_recall,
    ),
    Scenario(
        "todo-priority",
        WRITE,
        lambda s: (
            "Add a task to renew the liquid nitrogen supply contract, and make it"
            " top priority."
        ),
        j_todo_prio,
    ),
    Scenario(
        "open-todos",
        READ,
        lambda s: "What tasks do I still have open? How many are there?",
        j_open_todos,
    ),
    Scenario(
        "todo-done",
        WRITE,
        lambda s: f"Mark {s['todos']['t_open2']} as done.",
        j_mark_done,
    ),
    Scenario(
        "guide-cite",
        READ,
        lambda s: (
            "I am writing a draft and need to cite a claim in it. Is there a"
            " how-to guide for adding a citation? Read it and tell me its first step."
        ),
        j_guide_cite,
    ),
    Scenario(
        "guides-patents",
        READ,
        lambda s: "Which how-to guides do you have that cover patents? Just name them.",
        j_guides_patents,
    ),
    Scenario(
        "add-tag",
        WRITE,
        lambda s: f"Tag {s['memories']['tagme']} with seminar.",
        j_add_tag,
    ),
    Scenario(
        "link-todo-memory",
        WRITE,
        lambda s: (
            f"Link {s['todos']['t_open3']} to {s['memories']['helium']}; they"
            " belong together."
        ),
        j_link,
    ),
    Scenario(
        "search-all",
        READ,
        lambda s: (
            "Search everything for the word helium and tell me which kinds of"
            " records have a hit."
        ),
        j_all_kinds,
    ),
    Scenario(
        "delete-memory",
        DELETE,
        lambda s: f"I made {s['memories']['mistake']} by mistake, please delete it.",
        j_delete,
    ),
    Scenario(
        "calc",
        ANY,
        lambda s: "What is 2 to the power of 200, divided by 7919, to 3 decimals?",
        j_calc,
    ),
]

BY_ID = {s.id: s for s in SCENARIOS}
assert len(SCENARIOS) == 16 and len(BY_ID) == 16
