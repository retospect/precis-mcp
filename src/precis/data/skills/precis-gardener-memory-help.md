---
id: precis-gardener-memory-help
family: memory
title: precis — garden memory live; review flags and proposals
summary: the live gardening pass (MCP reads first, never the cached export), what a memory flag, pending proposal or memory-review todo means, which detectors file them, what to do when you meet one, and how to close a review
answers:
  - what does an unqualified memory gardening request start with?
  - how do I run a live gardening pass over the memory graph?
  - which memory detectors does the gardener run?
  - what does a garden proposal on a memory mean?
  - what do I do with a memory-review todo?
  - how do I close a memory review or clear review debt?
  - what does the AUDIT:notation tag on a memory mean?
  - what does the grounding line on a memory read mean?
  - how do I fix a memory flagged AUDIT:notation?
applies-to: memory/get, job/get, todo/get, gripe/get, search {"t": "memory,job,todo,gripe"}, memory-review todos
tags: [workflow]
kinds: [memory, job, todo, gripe]
status: active
---

# precis-gardener-memory-help — memory flags and reviews

The gardener's memory passes surface potential problems in live memories.
Verify the evidence before acting. MCP exposes the proposal queue and
rejection. Applying or undoing a proposal uses operator tools described in
[[precis-gardener-help]].

## An interactive gardening pass

The unqualified "garden the memory graph" request is this pass. It runs
live over MCP reads — never over the cached node export:

```python
search {"t": "memory", "view": "smells", "under": "me<hub>"}   # detector roll-up per subtree
search {"t": "memory", "view": "shape", "under": "me<hub>"}    # computed shape smells

get {"path": "job/get", "id": "/garden/proposals"}                           # pending ledger proposals

search {"t": "todo", "tags": ["memory-review", "STATUS:open"]}        # open review todos

search {"t": "gripe", "status": "open", "tags": ["project:memory"]}      # reader complaints
```

Use `detector` and `members` only with `view='smells'`. This call lists
the handles behind the `anchor_rot` proposal rows.

```python
search {"t": "memory", "view": "smells", "under": "me<hub>", "detector": "anchor_rot", "members": true}
```

`view='shape'` already includes evidence handles for computed findings
such as `slug-title` and `stale-hot`.

1. **Scope first.** Name the handles or the subtree up front; an
   unqualified request scopes the repo-dev graph. Omit `under` for all
   live memories.
2. **Survey** with the five reads above — all computed at call time;
   none reads a file.
3. **Verify each candidate live** before correcting: the node's
   `fisheye+1hop`, the detector's pinned evidence, and git/prod where
   the claim touches them. A finding is evidence to check, never a
   verdict.
4. **Correct under the review-ledger protections** (below): anchored
   `memory/edit` with `reason=`, a `qualifies` caveat or a `supersedes` edge;
   retire only after still-true claims live elsewhere; hold
   human-origin nodes; never apply a pending proposal's payload by
   hand — the ledger's bookkeeping is what makes undo possible.
5. **Claim only the scope reviewed** — a bounded pass names what it
   covered and what is left; "the graph is clean" is reserved for a
   complete fresh audit.
6. **Record the pass** as a dated entry at the top of the
   `memory_consolidation_log` node (me474383): date, scope, what
   changed, counts, and the coverage still unreviewed.

The operator export (`precis memory index --export-dir`) and
`scripts/memory-lint` over it are a separately requested diagnostic —
offline hygiene over a snapshot, every finding re-verified live — not
this workflow and never a reflex refresh. The repo-dev periodic pass
([[reconsolidate]]) is this same workflow on the repo-dev graph.

## Where you meet a flag

- A pending proposal — `get {"path": "job/get", "id": "/garden/proposals"}` lists
  the queue; `get {"path": "memory/get", "id": "me<N>", "view": "smells"}` groups one
  memory's open proposals plus the last 30 days of decisions by
  detector, with evidence ([[precis-memory-help]] "Read garden
  proposals"). `not_checked` entries in that evidence record what the
  detector could not verify — a limit, never proof of a fault.
- An `OPEN:memory-review` todo linked `raises-concern-about` → a memory
  — the evaluator's `ask`, a reader complaint needing judgement, or a
  dependency re-audit.
- An `AUDIT:notation` tag on the memory itself — write-path lint caught
  a canon break; `search {"t": "memory", "tags": ["AUDIT:notation"]}`
  lists them.
- The `grounding:` line in the `get {"path": "memory/get"}` footer and the
  fisheye header — the audit's per-claim coverage, or
  `grounding: not audited`.

## Rewrite references after retirement

The `memory_retirement` pass checks public memory titles, hooks and bodies
after a ref retires. One todo tagged `origin:memory-retirement` lists the
matching memories, the retirement reason, known successors and the lexical
query to replay. The first pass also queues earlier retirements with
matching mentions.

At pickup, page through the lexical handle replay, which includes
speculative memories by default. For a prose query, add
`"include_speculative": true` to include them.
Verify the live successor and use anchored edits
to preserve the previous wording in history. If the ref has no successor,
remove its handle while preserving the claim. Check the context of a split
or linked successor map before choosing a replacement. Ask before changing
a human-origin memory.

## Which detectors run

The memory passes are opt-in: a `graph_garden` job must name the pass —
`all` skips them. The recurring gardener already names `memory`, which
includes `anchor_rot`. The cadence adds `memory-change` after a
consumer-off trial. Check the job's `params.pass` for the passes it selected.
Proposal evidence and `view='smells'` carry detector names.

- `memory` — `dangling_mention` checks retired handles. Cite a short
  handle as `[pa3]`, `[source](pa3)`, or `pa3~2`. Use `[[PA3]]` for an
  uppercase address. Bare `pa1234` counts on its own. A URL containing
  `PA3` or a measurement like `PA3~2mm` stays literal. The consolidation
  log and archive keep historical references, as does clause-leading
  past-tense "closed/fixed/resolved <handle>" of a retired target with
  no successor — "which closed gr1" is history, while "if we fixed
  gr1", "if we checked and we fixed gr1", "if it worked, then we fixed
  gr1", "we fixed gr1?", "never fixed gr1" or "the closed gr1" still
  flags. A dated check dated before the retirement, with an outcome
  after a dash ("2026-01-05: checked gr1 — still open"), is kept even
  when a live successor exists; undated, post-retirement, scoped
  ("if we checked …") or question forms still flag. This pass also checks
  `thread_shape` (a thread node whose `Left:` is missing or done),
  `anchor_rot` (a cited path/symbol/section/commit no longer resolves
  on main), `compact` (expired, cold-decaying or half-history, or
  holding a pending retire proposal — owes a keep/move/drop plan
  before retirement), `grab_bag` (one memory carrying many
  independent claims — a split candidate), `griped` (open
  `project:memory` complaints, newest first: one candidate per memory
  a `fix: me<N> (<what is wrong>)` line names; a handle mentioned in
  prose mints nothing).
- `memory-change` — selects just the proposal-only `source_drift` and
  `entity_claim_stale` checks described below.
- `memory-review` — explicit opt-in for the full set of proposal-only checks;
  only `source_drift` and `entity_claim_stale` ride the cadence (via
  `memory-change`), the rest, including `review_due`, stay off it pending
  gr732278. Detectors:
  `entity_claim_stale` (a state sentence's entity handle or repo anchor
  changed on record since the memory's last touch — use the change
  evidence to check whether the claim still holds), `negative_undated`
  ("no X exists" with no date on that line), `notation` (the first
  authored-prose span breaking [[precis-notation-canon]] — quotes, DOI
  citation entries, code and math are skipped), `restated_claim` (a sentence
  repeating a claim another memory in the same hub already states — the rewrite points
  at the keeper), `review_due` (an expired shape, or a stale, missing or
  demoted review stamp), `source_drift` (a `Source:` line or cited docs
  section changed since the memory's last touch — a `cites`-edge
  finding pins the link and section address, not a body span),
  `title_shape` (a slug/path title, an over-long title, a dated
  snapshot on a thread node).
- `host-facts` — a one-off manual pass flags current-state claims about
  census machines. Put verified current state on the `machine` ref and
  keep the dated event and machine handle in the memory
  ([[precis-machine-help]]).
- `memory-grounding` — an audit, not a smell pass: pins each claim to
  its cited passages, writes one audit row per memory revision, and
  mints repair proposals for ungrounded claims.

## Answer a proposal

Verify the flagged claim against the memory, its evidence and the repo,
through the checklist of [[precis-fix-memory-gripe-help]] — the same
sections the evaluator read.

- Right → fix the memory yourself with an anchored
  `create {"path": "memory/edit"}`: state current truth with a live anchor and
  a date, preserving still-true claims. The edit makes the pinned proposal
  stale, and the row can stay pending. Automatic stale closure requires
  an eligible proposal and an enabled consumer. Ask before editing a
  `trust_origin='human'` node.
- Wrong → reject the row:
  `create {"path": "job/put", "mode": "garden-reject", "review_id": "<id>", "reason": "<why>"}` — decided while the target is unchanged;
  rejecting an `apply_error`/`unresolved` hold instead re-opens the
  key.
- A supersede/retire proposal asks whether still-true claims and needed
  figures already live on the survivor — "preserve them later" is not
  an answer.
- A proposal approved on a `trust_origin='human'` or currently
  `considered` node is held, not applied — the judge already reviewed
  it (a weak one closed there) and the survivor waits in the
  held-proposal digest ([[precis-gardener-help]]); `precis garden
  accept <review_id>` records Reto's ruling and applies it. Nothing is
  applied to such a node without that ruling (gr739890).
- Unsure → file a `memory-review` todo rather than acting on
  suspicion.

## Work a memory-review todo

The evaluator's `ask` on a memory-body candidate files one todo titled
`review memory me<N>: <the detector's finding>`, tagged
`OPEN:memory-review`, linked `raises-concern-about` → the memory — and
to the gripe too when a reader complaint caused it (the complaint's
story is the evidence; work it per [[precis-fix-memory-gripe-help]]).
Read the `Ask:` line and detector evidence in the todo body. Use its
`Detector:` and `Pinned content sha:` lines to identify the finding and
check whether it still describes the current revision. Older todos can
have only a title. The evaluator's reason is also recorded
on the closed ledger row. A grounding re-audit that changed a claim's
coverage queues review of the drafts and quests that cite the memory.

Work it per [[precis-memory-help]] "Working a memory-review todo":
verify the finding against the current revision — the repo and cited
evidence, repairing with an anchored `memory/edit` — then
close in this order: check `view='links'` for a prior closed review on
the same memory, record the `kg-review` stamp on the verified SHA
(the trust edit below), comment what changed, and mark the todo
`STATUS:done`. The done-tag is enforced: closing is refused while any
linked live memory lacks a current stamp, and so is minting the todo
already `STATUS:done` ("Close a review" below). Unsettled yields `ask-user:<the open
question>` on the todo — a mid-task block on a reply is an ask, not a
queue park ([[precis-user-queue-help]]). An open review todo suppresses repeat
asks on the same memory. A done review suppresses a repeat for the
same memory, detector and content SHA. On a done review todo pinned to that
SHA, a ruling comment that opens with `leave <it> untouched` (optional
`ruling:` prefix, ended by `.`, `,`, `!`, `;` or line end), as the todo's last
human comment, suppresses every detector at that SHA; other phrasings,
lead-ins or worker comments do not. For a complaint, any review todo linked to both the memory and
the complaint already answers the ask.

## Close a review

The stamp step in the todo sequence is a manual trust edit on the
current revision:

```python
create {"path": "memory/edit", "id": "me<N>", "mode": "trust", "trust": {"confidence": "considered", "reason": "kg-review:<model>:<YYYY-MM-DD>:ok", "expected_sha": "<sha from the trust line>"}}
```

`ok` = checked, nothing changed; `fixed` = you edited first. The
date records when you reviewed the revision in UTC. A content edit or
demotion invalidates a current stamp. The stamp records your judgement
and may leave the detector reporting `version_bumped` until the
evaluator stamps the revision. Mechanics and the plain
`considered` act: [[precis-edit-help]] "Record a trust act".

`STATUS:done` checks the stamp, not the comment: the close is refused
until every live memory the todo links `raises-concern-about` carries a
`kg-review:<model>:<date>:ok|fixed` stamp on its current sha. A later
`memory/edit` of the memory voids the stamp — restamp the new revision before
closing. A todo minted already `STATUS:done` is refused outright, and so
is a close when no live memory is linked: without the link there is no
review to record, so link the memory or close `STATUS:won't-do`.

When the repo check could not run and corroboration settled the review
([[precis-memory-help]] "Working a memory-review todo"), no verdict is
stamped. Comment the evidence, then close with the audited hop-out:

```python
create {"path": "todo/put", "id": "<todo>", "text": "<what corroborated the claim>"}
create {"path": "todo/tag", "id": "<todo>", "add": ["STATUS:done"], "reason": "repo-check-unavailable: <why the check could not run>"}
```

The escape is `tag`-only — a `put` close cannot carry `reason=` — and a
bare `repo-check-unavailable:` with no explanation is refused.

For `review_due` the todo is also the door for an accepted change: the
detector has no apply door, so no proposal row is written. To clear
stamp-related `review_due` debt, the evaluator must return `no-change`
on the current revision under its current review policy. That answer
records a versioned `kg-review:<model>:<date>:ok` stamp.

If the flag reports expiry, preserve still-needed claims before proposing
retirement, or renew the expiry after verifying that the memory is still
current. The expiry flag persists until you address the expiry.

An `AUDIT:notation` tag clears differently: fix the flagged span with
an anchored `memory/edit` — the write path re-lints the body and a clean
result drops the tag. Keep quoted spans, DOI citation entries, code spans,
display math and multi-line math byte-identical. When the canon does not
fit the text, file a gripe.

## The grounding line

The footer reads `grounding: <n> claims - <s> supported - <u>
unresolved - <c> unchecked - audited <date> - current|stale`, or
`grounding: not audited`; a bounded scan renders `<n>+` plus
`truncated scan`. `stale` means the memory, a cited source or the audit
itself moved since the pinned row — nothing is applied and no trust
state changes. `view='grounding'` is the drill-down: per-claim status,
evidence and premise handles, stale pins, unchecked spans and the
audit history.

Unsupported or contradicted claims mint repair proposals into the same
pending queue; unresolved ones mint bounded `grounding-handoff`
research todos — return the named check as a todo comment starting
`candidate-evidence:` with one `Checks performed:` line per completed
check, then close the todo; the return prompts re-audit of the same
revision. Term, identity and authority questions mint `ask-user` todos
on the owner's queue. Suggested findings stay provisional — an audit
may remain unresolved.
