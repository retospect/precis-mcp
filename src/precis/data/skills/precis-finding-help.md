---
id: precis-finding-help
family: evidence
title: precis — register a citation target so the worker can chase it
summary: citation chasing — register a claim for the worker to source via Unpaywall/arXiv/S2/OPS
answers:
  - how do I register a claim so the worker chases down its source?
  - how do I check if someone already created a finding for this claim?
  - how do I search for claim hubs before minting a new one?
  - how do I preview a directed mint and apply it?
  - how do I resolve a finding with multiple candidate sources?
  - how do I use a finding's handle in my draft?
  - what writer annotation does a machine-written finding or edge need (meta.model/prompt_version/run_id/why)?
applies-to: finding/put, finding/get, search (t=finding)
tags: external-sources, workflow, troubleshooting
kinds: finding
status: active
---

# precis-finding-help — register a citation target and let the chase pull it

A `finding` is a citation target: a claim you want sourced plus a
pointer to where you read it. An ordinary chase finding points to an
in-corpus source; a `STATUS:staged` finding can hold a URL-backed quote
until its paper is imported. For ordinary chase findings, the worker
fetches the cited paper (via Unpaywall / arXiv / S2 for DOIs, or OPS for
patents) and walks the chain back toward the primary source. You get a numeric `id`
back; drop it in your draft as a placeholder and run
`precis resolve` at finalisation to substitute the primary
`cite_key`.

## Keep a finding as a cited draft until its source is imported
## Record a URL-backed finding without fetching the source

Create a draft against an HTTP(S) URL or an existing ref-level web
handle; web chunk handles are not accepted. The quoted source text is
`meta.quote` (defaults to `body`). Verifier metadata is optional; when
present, `verdict`, `verifier`, and `checked_at` must all be nonempty
strings:

```python
create {"path": "finding/put", "title": "<claim>", "body": "<verbatim source quote>", "tags": ["STATUS:staged"], "meta": {"quote": "<verbatim source quote>", "verdict": "supports", "verifier": "<name>", "checked_at": "2026-10-28"}, "cited_in": "https://example.org/article"}
# Or "cited_in": "web:example-article" / the web ref handle.
```

Creation stores `meta.draft_source` and does not fetch. Paper import
matches its canonical URL or normalized DOI, then the normalized first
50 quote characters (minimum 15) against paper chunks. A missing source
or quote match leaves the finding staged; a match replaces a web
frontier with the paper chunk and moves it to `STATUS:tracing`. The saved
source metadata remains as provenance after promotion. Tracing follows
the ordinary chase; a saved verifier verdict does not establish or
upgrade trust.

Find staged (draft) findings with `search {"t": "finding", "status": "staged"}`;
the default
search cohort remains established findings plus claim hubs. `get {"path": "finding/get", "id": "/recent"}` shows `STATUS:staged` in its tags column; `search` results add
a `status` column only when a staged row is present.

## Register a finding so the worker can chase its source
## Create a finding to track an empirical claim
## I have a claim and a citation — log it for sourcing

```python
create {"path": "finding/put", "title": "gate-bias 2.4 kV / 30 s on Si/SiO2", "body": "Device prep: 2.4 kV applied across the 50 nm gate oxide for 30 s on Si/SiO2 MOSCAPs with a Cu top contact (sputtered), N2 ambient, room temp.", "scope": {"electrode": "Cu", "ambient": "N2", "technique": "DC ramp", "substrate": "Si/SiO2"}, "cited_in": "pc42"}
# → created finding id=42  pub_id=ab12c3
#   placeholder: [ab12c3]   (the base32 pub_id; precis resolve
#                            substitutes the cite_key once established)
```

Pass the kind-specific fields `scope`, `cited_in`, `wants`, `provenance`
and `supporters` as flat arguments of the call.

For an ordinary chase finding, required: `title`, `body`, `cited_in`.
Recommended: `scope` (dict —
filters search and dedups identical `(body, scope, cited_in)`
re-submissions so two agents writing the same claim collapse). A
stale `scope` is part of that key: re-submitting or retitling with a
different scope mints a second hub, and nothing merges them. Copy the
existing finding's scope exactly.

**For an ordinary chase finding, `cited_in=` is the SOURCE you read
the claim in — a paper/patent chunk handle — never the plan/deck/project
you're writing into.** Draft mode accepts an HTTP(S) URL or web handle
as described above.
`cited_in='deck-hook'` (a plan slug) is wrong and fails with
`requires cited_in=…`; so does omitting `title=`. `finding` is not a
free-text note tied to your current plan the way `memory`/`gripe`
are — both `title=` and a source-chunk `cited_in=` are mandatory on
ordinary chase `finding/put`s. Patent sources work the same way:
`cited_in='patent:ep1234567b1'`.

## What `cited_in=` accepts
## Pointer formats for the source of the claim
## How do I reference the paper or patent I'm citing?

For an ordinary chase, `cited_in=` takes a **handle** — the chunk
where you read the claim (`pc<id>` / `pk<id>`, copied from
search/get output):

```python
"cited_in": "pc42"  # paper chunk handle — what output hands you back
"cited_in": "pk42"  # patent chunk handle (pk<id> from patent output)
"cited_in": "patent:ep1234567b1"  # patent source, by DOCDB
"cited_in": "patent:ep1234567b1~7"  # patent source, one chunk
```

**A bare `doi:`/`arxiv:` is NOT accepted** — `cited_in='doi:10.1234/xyz'`
fails with `unknown kind 'doi' in link target`. `cited_in` resolves
through the link parser, which only knows corpus kinds. Draft mode
instead accepts an HTTP(S) URL or web handle; it does not accept a bare
DOI. For ordinary chase, if the source isn't in the corpus yet, stub
it and wait for ingest first
(`create {"path": "paper/put", "doi": "10.1234/xyz"}` + a `paper_ingested` waiting
todo — see precis-cite-paper-help), then point `cited_in=` at the
resulting paper's chunk.

## When to create a finding

A claim you can trace to a corpus chunk (`cited_in`, below), or a
URL-backed draft awaiting import, **and**
that meets one of two grounds:

- **Contestable** — a later reader could disagree or a later paper
  contradict it. Quantitative or empirical claims whose **setup
  context** matters (*"X = 2.4 kV"*, *"0.1 mol/L NaCl"*, *"12% of
  patients responded"*), but also methodological or architectural
  claims a paper reports without numbers (*"infill location comes from
  the highest-fidelity surrogate, fidelity level from the cheapest
  accurate-enough model"*) and qualitative negative-capability claims
  (*"current MLLMs do not reliably separate plausible from implausible
  scenes"*).
- **Attribution-worthy** — you cite it for priority or standard
  vocabulary, not support: a definitional claim a paper introduced or
  fixed (*"an over-approximation is sound for proving a property
  absent, not present"*). It cannot be refuted by experiment, only
  shown misattributed or non-standard; state the source and term
  precisely so a reader can check that.

Opinions, speculation and your own synthesis do not become ordinary chase
findings by citing related material. The source must actually state the claim.
The explicit cross-source hypothesis mode is separate: see
[[precis-read-for-question]] Step 6.

Different setups need different findings even when the bare number
is identical: 2.4 kV on Cu / N₂ is not the same finding as 2.4 kV on
Ag / Ar.

**`cited_in` is mandatory for an ordinary chase finding.**
An ordinary chase finding points at the corpus chunk you read the claim
in. For an unimported web source, create a `STATUS:staged` finding as
above. If neither source form is available, do *not* retry the same
ordinary `finding/put` — use acquisition mode or record synthesis in a
draft/memory:

- source in the corpus → cite it (`cited_in='pc42'`);
- source not ingested yet → `search {"t": "paper", "q": "…"}` to find it,
  or stub it (`create {"path": "paper/put", "doi": "…"}`) and cite the result;
- your own synthesis with no single source → write the account in a draft or
  memory, or use the explicit hypothesis workflow when its requirements fit;
  do not invent a `cited_in` passage for a conclusion the source never stated.

## The claim's source isn't in the corpus yet — acquisition mode

If you have a claim but no in-corpus chunk to cite, do **not** retry
`cited_in=` with a guessed handle. Mint the finding in **acquisition
mode** instead: pass `wants=` (paper descriptors) and `provenance=`
(where the claim came from) in place of `cited_in=`.

```python
create {"path": "finding/put", "title": "gate-bias 2.4 kV / 30 s on Si/SiO2", "body": "Device prep: 2.4 kV applied across the 50 nm gate oxide for 30 s on Si/SiO2 MOSCAPs, N2 ambient.", "wants": [{"doi": "10.1234/xyz"}], "provenance": "pc17"}  # or {'arxiv':…} or {'title':…,'url':…}; the research note / hunt todo / citing chunk
# → created finding id=43  pub_id=de45f6
#   status: STATUS:acquiring
#   awaiting evidence from 1 paper(s):
#     pa88 (minted)
```

A descriptor whose DOI/arXiv id already sits on a held paper with a
disjoint title (≥4 content words each, none shared) is refused, not
silently claimed: it is skipped and listed as `skipped: paper
identifier/title conflict on pa<N> …` under the awaiting list, and the
count covers only minted/tracked stubs. If every descriptor conflicts the
put raises `Conflict` and mints nothing; repair `pa<N>`'s identity first.

`wants=` is a list of ≥1 descriptor dicts, each one of `{'doi':…}`,
`{'arxiv':…}`, or `{'title':…, 'url':…}` — one per paper the claim
expects grounding from. The call **atomically** mints a `DREAM:acquire`
paper stub per descriptor and links it `awaits-evidence`; a doi/arxiv
stub is auto-claimed by `fetch_oa`, a title+url one waits on the hand-
download queue. `provenance=` is a ref/chunk handle — required, and
distinct from `cited_in=`: it's where *this claim* came from (a
research note, a lit-hunt todo, the chunk that cited the not-yet-held
paper), not a pointer into a paper the corpus already holds. Spelling it
as `link=` plus a `derived-from` rel (or the `provenance` spelling) folds
into `provenance=`; a `link=` with any other `rel=` mints an extra edge
and does not fill it.

The chase worker polls the linked stub(s); once one lands a PDF with
chunks, it grounds the finding — best-matching passage via embedding
search when the chase pass has an embedder configured (opt-in,
`PRECIS_TAPROOT_CHASE_ENABLED` + `--with-llm`/`PRECIS_CHASE_LLM`; off by
default, so a stock deployment falls back to the same deterministic
lexical-overlap heuristic the ordinary chase uses), plus the STANCE
verifier under `--with-llm` — sets `cited_in`/the chain, and flips
`STATUS:acquiring` → `STATUS:tracing` — the rest of the lifecycle
proceeds exactly as an ordinary finding's. If every linked stub is
still unfetched after `PRECIS_ACQUIRE_GRACE_DAYS` (default 7) with no
live fetch attempt still in flight, the finding gives up honestly:
`STATUS:dead_chain(reason=unacquirable)`, and its stub(s) surface in
the `/drive` hand-download queue. The give-up also files a
`Fetch by hand: …` todo on the owner's queue — tagged `want-paper` +
`waiting-for:<owner>`, linked to the finding and its unacquired stubs —
so the human sees the claim is waiting on a manual download
(gr635726, `precis-user-queue-help`).

Omitting `provenance=`, or passing an empty `wants=`, is a `BadInput`
naming the missing piece — acquisition mode never mints a thin-air
claim, it just weakens "traceable to a corpus chunk" to "traceable to
*something*" at mint time.

`acquiring` findings are excluded from the default
`search {"t": "finding"}` cohort (same as `tracing`) — filter explicitly
with `status='acquiring'` to see the backlog.

## Find an existing finding before creating one
## Search findings to avoid duplicates
## Has someone already chased this claim?

```python
search {"t": "finding", "q": "2.4 kV gate dielectric 30 s"}
```

Read the `setup` column of every hit. If one matches, reuse its
`id` rather than spawning a parallel chase; attach your own context
with `create {"path": "memory/put", "link": "finding:<id>"}`.

## How settled is this claim? — the `trust=` axis
## Which of these claims can I lean on in a draft?
## Is this claim evidence-backed, or just published?

`status=` is the **chase lifecycle** (how far the citation chase got).
It says nothing about whether anyone checked the claim. `trust=` is the
second axis — but it is **not one ladder**, and reading it as one is the
common mistake:

- `'verified'` asks **did anything check this** — evidence edges with
  affirmative verdicts and no live `contradicts`. This is the trust
  tier that answers "can I lean on it".
- `'signed'` asks **has this been frozen and attributed** — an
  immutability ladder (`signed`/`anchored` = frozen bytes), not an
  evidence tier. It is provenance, *not* a higher evidence bar.

Neither dominates the other. An unminted hub is one nobody has pushed
through the publication pipeline. "Unminted" ≠ unvetted.

| `trust=` | keeps a hit when |
|---|---|
| `'signed'` | a human attesting key stands behind it (`signed`/`anchored`/`published`) |
| `'verified'` | ≥1 edge whose verdict is **affirmative** (`yes`/`partial`, or a human sign-off) **and** no live `contradicts` edge |
| `'disputed'` | it holds a live `contradicts` edge — the inspection cohort |
| `'any'` / omitted | no filter |

`trust='disputed'` reads the **adjudicated, blocking** `contradicts`
edge only — a live `disputes` edge (non-blocking open question, free
to file) doesn't move a hub off `'verified'` or into this tier; it
surfaces instead as the `open-questions:<n>` flag below.

```python
search {"t": "finding", "q": "amine CO2 capacity", "trust": "verified"}  # lean-on-able
search {"t": "finding", "q": "amine CO2 capacity", "trust": "disputed"}  # what's opposed?
search {"t": "finding", "q": "amine CO2 capacity", "trust": "signed"}  # rare: 4 hubs
```

An ordinary chase finding has no publish posture and never will, so it
fails every trust tier but `'any'` — "give me settled claims" never answers
with a row that was never on the ladder. The filter runs after
retrieval, so a page can come back short; that is the honest answer
when little is settled, not a reason to widen. Ordering is untouched —
relevance stays the ranking signal.

**Read the whole row, not just the state.** Once any hit is a claim
hub the table widens to `id | title | state | support | flags | setup |
primary`:

- `state` — the publish rung, or `unminted`.
- `support` — `2✓ 1✗ 1?`: two edges carry an **affirmative** verdict,
  one carries a **negative** one (an edge can be verified and refuting —
  `support: "no"` on a `corroborates` edge is a real shape), one is
  **withheld** (the publish preflight will refuse it).
- `flags` — `disputed` (a live, **adjudicated** `contradicts` edge —
  blocking), `drifted` (the claim was reworded out from under its
  frozen string), `refuted` (every judged edge came back negative —
  nothing verified affirms the claim; a hub with only *unjudged*
  evidence is unverified, not refuted, and does not get this flag), and
  `open-questions:<n>` (`n` live `disputes` edges — never blocking, a
  question for a human, not a demerit; distinct from `disputed`, which
  is the adjudicated, blocking shape).

The negatives ride in the same row as the hit deliberately. A claim
layer that showed only its promotions is how a contradicted claim gets
laundered into a draft.

**A claim can move backwards.** When the widening pass attaches a
`contradicts` edge, the hub's publish posture follows the evidence: a
`reviewed`/`signed` hub reopens to `candidate` (it must earn approval
again). Anchored or published claims raise an alert. For explicit corrections,
use the reopen or successor edit in [[precis-nanopub-help]], which also explains
when a human must handle the claim. Re-check the current state before citing.

## Read a finding
## Look up a finding by id
## What does finding 42 say?

Read by the finding's handle `fi<id>` (copy it from output):

```python
get {"path": "finding/get", "id": "fi42"}  # by handle (prefix infers kind)
get {"path": "finding/get", "id": "fi42", "view": "log"}  # chase event history
get {"path": "finding/get", "id": "fi42", "view": "evidence"}  # direct and inherited evidence, plus open disputes
get {"path": "finding/get", "id": "fi42", "extent": "fisheye+1hop"}  # the hub's claim-graph neighborhood
get {"path": "finding/get", "id": "fi42", "view": "judgments"}  # what the refine judges withheld or removed, and why
```

The evidence view prefers passage handles and groups inherited evidence by
conjunct. It shows `contradicts` when there are contradictors and lists open
disputes separately. Use `view='links'` for the full list when the dispute
section reports a row cap.

```text
# finding 42
title: gate-bias 2.4 kV / 30 s on Si/SiO2
claim:
  Device prep: 2.4 kV applied across the 50 nm gate oxide
  for 30 s on Si/SiO2 MOSCAPs with Cu top contact, N2 ambient.
scope:
  ambient: N2
  electrode: Cu
primary: fischer13
begat by:                     (oldest → newest)
  fischer13
  miller23a  (primary)
status: STATUS:established
```

`view='titles'` (batch only, ≤50 ids) returns each title whole, never cut like the summary or `view='list'` — use it for title-drift checks. Output pages under ~20 KB: unread ids come back as the `next:` call.

```python
get {"path": "finding/get", "id": [42, 43], "view": "titles"}  # full titles, one per id
search {"t": "finding", "q": "..."}  # default: established findings + claim hubs
search {"t": "finding", "q": "...", "status": "tracing"}
search {"t": "finding", "status": "staged"}  # URL-backed, awaiting paper import
search {"t": "finding", "q": "...", "status": "*"}  # all states
```

## Find claim hubs — taproot's cross-paper evidence aggregation (opt-in)

Behind `axis:taproot` (default-OFF; `PRECIS_AXES_ENABLED` seeds the boot
default, `/categorizers` is the live switch), a finding classifies `TAPROOT:claim` (a grounded
world-claim other papers' evidence can attach to) or `TAPROOT:review`
(an editorial note on a draft, excluded from the claim graph).

```python
search {"t": "finding", "tags": ["TAPROOT:claim"]}  # every claim hub
```

Claim hubs surface in the **default** `finding` search — no `status=`
needed. A hub mints `STATUS:canonical` (off the chase-status lifecycle,
never `tracing`/`established`), and the default cohort unions hubs in by
their `TAPROOT:claim` tag alongside `established` findings. Drill one with
`view='evidence'` (above).

**A computed `pathway` can be evidence too, at a weaker tier.** A pathway
whose own trust summary reports the barrier available attaches to a hub as
`corroborates` only (never `establishes`), and the edge carries
`tier: computed` plus the pathway's content key, so a re-dispatch that
supersedes it makes the citation visibly stale instead of silently wrong.
A pathway with the barrier unavailable, already `superseded`, or minted
before content-key stamping is refused with the field named — a simulation
is not the world, and the edge says so.

### Read a hub as its neighborhood — the eye ladder

`view=` also takes the extent ladder
`kwd|summary|verbatim|fisheye|fisheye+1hop` (same vocabulary as a draft
node — `precis-fisheye-help`). The rungs below `fisheye+1hop` render the
hub as a note (title → gist → claim text); `fisheye+1hop` adds its
**claim-graph neighborhood** one edge out, both directions, each line
labelled with its relation: `establishes` / `corroborates` /
`contradicts` evidence papers, the `refines` chain, `conjunct-of`
atoms-or-composite, and `motivated-by`. Groups are capped — an overflow
line names what it withheld rather than silently truncating.

Every rung is prefixed with the hub's trust posture:

```text
◆ claim hub — state: reviewed · support: 3✓ 1✗ · flags: disputed
```

Read that line first. `support` is `affirmative✓ negative✗ withheld?`,
and a hub whose evidence is merely *unjudged* is unverified, not
supported — see the verdict semantics above. `view='evidence'` remains
the way to see *which* papers carry which verdict; the eye is for seeing
the claim's shape in the graph. When the refine judges kept a passage out
or took an edge off, the line ends `· withheld 2 · removed 1`;
`view='judgments'` lists each, newest first, with the judge's reason and
the two setups it compared.

`create {"path": "finding/put"}` has distinct modes: `supporters=` (no `cited_in`/
`wants=`) mints/converges a claim hub; `cited_in=` makes an ordinary
chase-target finding, as above; `wants=`+`provenance=` mints an
acquisition-mode finding (above). Explicit `hypothesis=True` is the separate
conjecture workflow in [[precis-read-for-question]] Step 6; it carries motivation,
not grounding evidence. Mixing modes errors. A hub is
citable by its finding handle, `[fi<id>]`, the same handle you'd
`get {"path": "finding/get", "id": "fi42"}` with; a bare `pub_id` also works as a get id — handy
when all you hold is the placeholder token from a citation. Full mint
contract, the `pub_id`/dedup semantics, evidence attach, and the
living-citation pin grammar (`[fi<id>>pa5,pc293]`, `[fi<id>+pa5]`):
[[precis-taproot-mint-help]] and [[precis-taproot-help]].

## Preview and apply a directed claim mint {write}

Call `create {"path": "finding/put", "mode": "directed_mint"}` with
`proposed=` (the claim) and `source_handle=` (a live paper, patent,
EDGAR, or datasheet body chunk) in `args`. Optional `demand=` records
the requesting task handle. Review the preview's qualification, quote,
and placement, then repeat the call with `apply=True` in `args` to
re-qualify against the live passage and apply placement. See
[[precis-taproot-mint-help]] for the call and outcomes.

## Export finding citations to standalone files

Keep project claims in linked memories or a bound draft first. Compile/export
only when requested. This is the standalone `precis resolve` CLI for explicit
`.tex`/`.md` exports — it cites by base32 `[<pub_id>]`. It does not apply
inside a `draft` document, where you cite a finding by its
`[fi<id>]` handle instead (see `precis-draft-help`); the two surfaces
don't interoperate.

Drop the pub_id in square brackets:

> The gate was held at 2.4 kV for 30 s [ab12c3].

At finalisation:

```bash
precis resolve manuscript.tex --format latex --strict
# → \cite{fischer13} substituted where established
#   in-flight placeholders kept as \cite{ab12c3}\,\textsuperscript{⏳}
#   --strict exits 3 if anything still in flight (CI gate)
```

`--keep-id` annotates dead-chain findings; `--ascii` swaps the
unicode ⏳ for `*` on non-xetex/luatex engines.

## Resolve a multi-candidate finding

`STATUS:multi_candidate` means the source chunk had `[12,13]`-style
multi-cites the chase can't disambiguate. Pick the right one:

```python
create {"path": "finding/edit", "id": 42, "pick_candidate": "miller23a"}
create {"path": "finding/edit", "id": 42, "pick_candidate": 42}  # or by ref_id
```

Add `dry_run=True` to preview a pick: it names the picked and the
dropped candidates, the chain frontier swap and the status flip, and
writes nothing. `'self'` (below) has no preview and rejects `dry_run`.

## Close a dead chain against its held terminal paper

Read the live status before choosing `pick_candidate='self'`:

```python
get {"path": "finding/get", "id": "fi42"}
```

Use `'self'` only when the finding is `STATUS:dead_chain`, its chain
has a terminal paper, and that paper has fetched body text supporting
the claim. It links `derived-from` the held terminal paper and flips
the finding to `STATUS:established`. `reason=` records the evidence
for this close-out as `meta.close_out_reason`:

```python
create {"path": "finding/edit", "id": 42, "reason": "held paper chunk states the figure; dead_chain stale", "pick_candidate": "self"}
```

For `STATUS:established`, no chase close-out is needed. For
`STATUS:multi_candidate`, select a listed candidate as above; for other
statuses, inspect the finding and its chase log. Do not retag a finding
as dead_chain to force this operation. `'self'` does not approve or verify
a claim: omit `verdict=` and body-edit `mode=`. Claim review and publication
follow [[precis-nanopub-help]].

`'self'` also refuses when the frontier paper isn't held (a stub the fetch
never filled is still a dead end) — if a fetch never ran, ask the user
to run `precis worker --only fetch` first.

## Fix the claim prose — the body edit

A plain finding's body (the `finding_body` chunk — claim + setup as
flowing prose) rewrites in place, same anchored grammar as the file
kinds:

```python
create {"path": "finding/edit", "id": "fi42", "find": "overreaching clause", "text": "hedged clause"}
create {"path": "finding/edit", "id": "fi42", "mode": "replace", "text": "…whole new body…", "reason": "clause overstated the scope"}
```

`find`/`text` plus `before=`/`after=`/`match=`/`nth=` anchors;
`dry_run=True` previews the diff; `reason=` lands on the `body_replaced`
event that keeps the old text. Same id, links and chase state stay put —
no delete+re-put. An edge pinned on the `finding_body` chunk itself
re-points onto the rewritten chunk; an edge whose re-point would land on
an identical surviving edge, or self-loop, drops instead — the ack and
the `dry_run` preview say so. The chunk citation is re-validated: if the
chunk the claim was read in is gone, the edit refuses and nothing is
written. A
`TAPROOT:claim` hub is refused — its body IS the claim's identity, so
reword it through `title=` (below), which keeps `refs.title`, the chunk
and the `pub_id` in sync.

**`create {"path": "finding/edit"}` accepts exactly one of** a body edit
(`find=`/`text=` with `mode='find-replace'|'replace'`) | `pick_candidate=`
(above) | `title=` | `meta={'scope': {...}}` | `unacquirable_note=` |
`testable_by=`/`motivation=` — passing more than one errors
(`testable_by=`/`motivation=` may combine with each other, and
`meta={'scope': …}` with `title=`). Every op previews with
`dry_run=True` and writes nothing: the body edit shows the diff, a
candidate pick names the dropped candidates and the status flip, a
retitle shows old/new sentence and `pub_id`, rescoping shows old/new
scope and `pub_id`, a sharpening shows the prior → new payload, and an
unacquirable override shows the mode, note and any override it would
replace. `pick_candidate='self'` is the one op with no preview — it
rejects `dry_run`. `title=` retitles a `TAPROOT:claim`
hub in place (rejects a plain finding); see `precis-taproot-mint-help`'s
"Reword a hub in place". `meta={'scope': {...}}` replaces a hub's scope
(`{}` clears it). Scope is part of the hub's
identity, so a scope change re-derives the
`pub_id` and keeps the old one as an alias, like a retitle; see
`precis-taproot-hub-edit-help`'s "Rescope a hub". `testable_by=`/`motivation=`
sharpen an unsigned (`candidate`/`reviewed`) hypothesis's falsification terms.
Unsigned edits reopen its review and flag/list consumers; signed claims refuse.
See `precis-nanopub-help`'s "Sharpening".

With `title=`, `meta=` also accepts string writer fields `model`,
`prompt_version`, `run_id`, and `why`. They are saved atomically with
the title or scope change. If both are unchanged, existing attribution
stays as is. Unsupported keys and non-string writer values raise
`BadInput`.

## Merge a duplicate claim hub

```python
create {"path": "finding/edit", "id": "fi<dup>", "merge_into": "fi<survivor>", "reason": "same claim, minted twice", "dry_run": true}  # the hub that retires; the plan; drop it to apply
```

Evidence edges and draft `[fi<dup>]` cites move to the survivor and the
duplicate retires. Both hubs must still be at `candidate`; `reason` is
required; no other edit kwarg alongside. Plan contents and refusals:
[[precis-taproot-hub-edit-help]] "Merge duplicate hubs".

## Record an unacquirable source

`unacquirable_note=`
records a **claim-level** declaration — an author assertion about THIS
claim, never inherited from its source paper — that a print-only/
undigitized source is legitimately citeable despite no digital copy being
obtainable:

```python
create {"path": "finding/edit", "id": 42, "unacquirable_note": "print-only 1962 monograph"}
create {"path": "finding/edit", "id": 42, "unacquirable_note": "abstract states the figure", "unacquirable_mode": "abstract"}
```

`unacquirable_mode=` picks the trust state: `'abstract'` → **Ⓐ** (the
abstract on file backs THIS claim, full text unread) vs `'vouched'`
(**✍**, the default when omitted) — either way it no longer folds the
claim all the way to **clean**: no one read the full text.

**Five trust states**, read by the smartdraft badge and the exporters,
least→most confident-that-something's-wrong:
`clean` (full text read, backs it) ‹ `abstract` (**Ⓐ** — the abstract
backs it, full text unread) ‹ `vouched` (**✍** — source unobtainable,
author vouches) ‹ `unverified` (**⚠** — not checked yet) ‹ `unsupported`
(**‼** — read and contradicts). A block badge takes the worst-of its
cites; `unsupported` is never softened by any override.

**Declaring a source paper unacquirable is a fact, not a claim-backing
assertion — it never yields Ⓐ/✍ by itself.** The *source paper's* **Meta
tab** (`Can't get it`) writes a plain `{note, by, at}` fact ("I tried hard
and could not obtain this; the metadata is correct"): trust derivation
reads it two ways — it *hardens* a clean `TAPROOT:claim` hub whose every
print-visible grounding paper carries one down to `unverified` (never
straight to Ⓐ/✍ — that would fabricate an assertion nobody made), and it
enriches an unverified lifecycle finding's note with why its blocking
source can't be obtained. To actually soften a claim to Ⓐ/✍, declare it
at the **claim level**: the per-finding `unacquirable_note=`/
`unacquirable_mode=` above, or — for a `TAPROOT:claim` hub — the same
control on its `/claim/<head>` web page.

## The inbound counterpart — who cites *this* paper (dark, opt-in)

Everything above is outbound: X cites Y, chase it down to Y's
supporting chunk. The inbound pass (dark behind the
`inbound_chase.enabled` settings flag, flippable via
`create {"path": "job/put", "id": "/settings"}` after your explicit confirmation per
`precis-job-observe-help`; a per-host service_config priority stays
the operator's stop) runs the other
direction — once a paper has been read, it exhaustively
resolves every corpus-intersecting citer at chunk granularity, no
todo/finding needed. Nothing to register from the agent side; read
`view='links'` on the cited paper for the paper-level edges, or a
citing chunk directly for its "Cites (verified):" sidecar. See
`precis-paper-help`.

## Annotate a machine-written finding — the writer annotation
## meta={model, prompt_version, run_id, why} on a finding
## Who wrote this finding — a person or a pass?

A machine writer (a gardener/mesher/scout pass, any run under a
`generated`/`computed` trust origin) annotates what it mints with
**who produced it**: `meta={'model': '<model id>',
'prompt_version': '<prompt>', 'run_id': '<run>', 'why': '<reason>'}`
on `create {"path": "finding/put"}` merges into the new ref's meta. On a
dedup converge no row is minted, so the annotation rides the run's
**observation edge** instead: the hub door writes a `considered`
link from the run's scope to the matched hub — verdict `useful`,
the run's `why` as its reason, every supporter's identity on the
edge (grounded `pc` pins in `passages`, the full set incl.
ref-level sources in `supporters`) — and every judgment lands an
append-only `considerations` history row carrying that run's own
block (`supporters` included — re-judging or a merge replaces the
edge's block, never the history's), so two runs converging
on one finding each keep their own reasoned link for fix-forward
audit. The scope resolves from `from_memory=` (the memory/quest
that reasoned here), then `meta.run_id`'s agentlog, then the
env-attributed run; a put with no run identity records none.
`meta.run` names the run — `run_id` verbatim, else the
env-attributed agentlog — so a memory-scoped verdict still knows
its writer. The edge shares the converge's transaction: a failed
observation write fails the put outright rather than dropping the
run's reason silently. The same annotation gates machine-written
*edges* (`finding/link` calls under a writer context): evidence pins in
`meta.evidence` plus `meta.{model,prompt_version,run_id,why}` — the
admission rules and which rels are human-only are in
[[precis-link-help]] §Machine-written edges.

## See also

- [[precis-citation-help]] — verifier-write side of citations
- [[precis-paper-help]] — chunk-handle grammar (~N, ~A..B)
- [[precis-search-help]] — query mechanics
- [[precis-bibliography-help]] — who cites this paper
- [[precis-taproot-help]] — claim hubs, evidence edges, living citation
- [[precis-overview]] — verbs and kinds

## Bound the result shape

`search {"t": "finding", "q": "catalysis", "view": "index"}` lists one title, fi handle and STATUS per line, in the same order as the default search.
