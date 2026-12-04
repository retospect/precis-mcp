---
id: precis-draft-cite-help
family: evidence
title: precis — citing and cross-referencing inside a draft (handles route by what they name)
summary: in draft prose a [fi<id>] finding hub is a citation and every other handle ([dc<id>], [me<id>]) is a link — except a typed software/dataset record, cited whole as [pa<id>]; cite the hub, never its paper or chunk; never fabricate or type a bare DOI/arXiv id; a paper not held is requested and the citing work parked behind the ingest, never faked
answers:
  - how do I cite a paper I don't have yet without faking the reference?
  - which handles count as citations in a draft and which are only links?
  - why was my put/edit refused with an unresolved handle?
  - can I type a DOI or arXiv id into draft prose?
  - why is get {"path": "todo/get"} on the job id minted under my todo NotFound?
applies-to: draft/put, draft/edit, finding/get, paper/get
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-cite-help — references in draft prose

How a reference written into a `draft` chunk is read: as a citation, a
link, or a refused fabrication. Authoring the chunk itself is
[[precis-draft-help]]; which hub to cite when none exists is
[[precis-cite-paper-help]].

## References in prose — handles route by what they name

Prose is **markdown**. Copy `[<handle>]` from search/get (never guess);
`[text](<handle>)` adds display words. References route by target:

| write | route | means | renders / exports |
|---|---|---|---|
| `[fi<id>]` finding hub (grounded on `[pc<id>]` paper / `[pk<id>]` patent chunks) | **citation** | this hub's evidence supports the claim | `cites` edge + one bibliography entry per originator paper at export |
| `[dc<id>]` draft chunk, `[me<id>]` memory, any other kind | **link** | provenance / cross-ref | `related-to` backlink; never in the bibliography |
| `[text](<handle>)` / `[text](https://…)` | (either) / web | display text / web link | hyperlink |

Cite the **finding hub** (`[fi41]`), never its paper/chunk: it names exact
grounding chunks (`source_handle='pc234'`). Multiple hubs can support one
sentence (`[fi41][fi92]`). Export resolves hubs to originator papers and
creates `\cite{}` plus one bibliography entry per paper; never type `\cite{}`.
Convert legacy `[pc<id>]`/`[pa<id>]` cites via backfill or
`precis-citation-help`. Links (`[me<id>]`, cross-draft `[dc<id>]`) are
provenance, not citations; intra-draft refs stay document-internal (TOC/`\ref`).

**Rigor.** Read hub evidence (`get {"path": "finding/get", "id": "fi<id>", "view": "evidence"}`) and its
grounding chunk (`get {"path": "paper/get", "id": "pc<id>"}`); both must directly support the claim.
If weak, soften it or find a better source, preferably primary. Never cite
related-but-non-supporting work or overstate evidence: one study calls for a
tentative claim; replication, reviews or meta-analyses can support stronger
ones. The cite popover shows the chunk verbatim. A bare paper mention exposes
only keywords; find a missing chunk with
`get {"path": "paper/get", "id": "<slug>~lo..hi", "view": "toc"}`, then narrow the range.

**Backfill raw cites to a living hub cite** via a todo:
`create {"path": "todo/put", "text": "taproot backfill <slug>", "meta": {"executor": "claude_inproc", "job_type": "taproot_backfill", "params": {"scope": "<slug-or-dc>"}}}` — converts `[pc<id>]`/`[pa<id>]`
cites to `[fi<id>]` claim-hub cites on the cluster worker. The put acks
`created todo td<todo-id>` — the `jo<job-id>` job arrives later, minted under the
todo on the minter's next pass (`job-minted` event;
`get {"path": "todo/get", "id": "td<todo-id>", "view": "tree"}` shows it with a `⚙` marker).
Poll that child with `get {"path": "job/get", "id": "jo<job-id>"}` — the job's number
is a job id, not a todo id: `get {"path": "todo/get", "id": "<job-id>"}` is NotFound.
Copy each handle with its prefix intact. See
`precis-taproot-backfill-help`.

**A retitled hub drifts every cite of it.** A `[fi<id>]` cite pins the
hub's wording at write time; a later hub reword marks each citing chunk
*drifted* (`view='hygiene'` quotes old and new) and **blocks export**
until the passage is rewritten to the hub's current sentence — a
whole-chunk `mode='replace'` re-pins even when the prose still stands.
The reword side: [[precis-taproot-hub-edit-help]].

## Cite a software / dataset record — the one whole-ref exception

A **record** — a paper ref typed `record_type` `software` or `dataset`
carrying **no passages** (a Zenodo software release, a dataset landing
page) — is cited **whole** as `[pa<id>]`. No `pc<id>` exists to ground a
hub on, so the whole-ref cite is the canonical form, not a fallback: the
`cites` edge is stamped `cite_mode='record'`, the whole-paper hint and the
hygiene list skip it, and exports emit `@software` / `@dataset` (EndNote
Computer Program / Dataset) with `version` and `publisher`.

```python
create {"path": "paper/put", "doi": "10.5281/zenodo.22863181"}  # registers typed from DataCite
create {"path": "paper/put", "id": "pa496283", "record_type": "software"}  # declare / correct
search {"t": "paper", "q": "…", "record_type": "software"}  # list records
get {"path": "paper/get", "id": "pa496283"}  # shows "software record — cite whole"
```

`record_type=` takes only `software` | `dataset` and is refused on a paper
that has passages — normal papers stay on the hub rules. A claim *about*
the software's behaviour still grounds on a passage (its README, its
paper).

**Never fabricate handles.** A `draft/put`/`draft/edit` introducing an unresolved
handle-shaped ref (e.g. numeric `[45650]` or typo `[dc…]`) is refused with
`BadInput` and writes nothing. Exception: a standalone one-to-four-digit
bracketed number (`[001]`, `[110]`, `[12]`) is ordinary prose and writes
literally; the five-digit cutoff is a lint heuristic, not a handle rule. Copy handles from search/get. Deliberate
forward refs use `finding #<slug>`; verbatim reads flag them **⚠ unresolved**
and they never autolink or export. Use `[fi<id>]`, creating the finding first
with `create {"path": "finding/put"}` if needed.

**Formatting.** `` `code` ``, `$…$`/`$$…$$` math (KaTeX), `<sub>`/`<sup>`
for chemistry/units (`NH<sub>2</sub>`, `g<sup>-1</sup>`); no emphasis
markup (see `precis-draft-help` *Add prose*). Citations/cross-refs render as a
compact superscript, so handles don't clutter the sentence. A chunk
cross-ref uses the target's `dc<id>` handle, never a numeric id like
`[45650]` (refused on write). Math must actually be math: a `$…$` span
with unbalanced `{ }`, or two money-dollars accidentally pairing across
prose (`$10-50 …, versus $200`), is demoted to escaped literal text by
both exporters and trips a `⚠ math that won't render` hint on write —
escape a literal dollar as `\$`.

## Cite by handle, not by arXiv id or DOI

Do not type an arXiv id or DOI into prose: cite the claim's hub
`[fi<id>]` (a software or dataset record: `[pa<id>]`) and the export
renders the identifier and link. A raw id never resolves,
joins the cite graph, or follows a preprint to its published version. A
bare id trips a `⚠ bare identifier in prose` hint on write (a hint, not a
refusal; ignore it when a chunk quotes an identifier format on purpose).

A cited preprint's bibliography entry follows a verified publication once
the upgrade sweep links it. Passage handles still reach the held preprint
text. Verify the passage in the held publication before changing its anchor.

## Cite a paper we don't have yet — request it, don't fake it

1. **Re-check the corpus.** `search {"t": "paper", "q": "<q>"}` — may already be
   held under another slug/cite_key.
2. **Find the source, never cite the finder.** Mine bibliographies of
   held papers, or `get {"path": "semanticscholar/get", "id": "<refs:<doi>|cites:<doi>|title or topic>"}`;
   `get {"path": "perplexity-research/get", "q": "<question>"}` as fallback — convert
   whatever it names to a resolvable id and ingest that, never cite the
   web page itself.
3. **Request it + park the citing work behind the ingest.**

   ```python
   create {"path": "paper/put", "doi": "10.1038/nature10352"}  # idempotent request
   create {"path": "todo/put", "text": "[auto] wait for 10.1038/nature10352 ingested+indexed", "meta": {"auto_check": {"type": "paper_ingested", "doi": "10.1038/nature10352", "timeout_at": "<ISO-8601, e.g. +7d>"}}}
   # Copy the new wait todo's td handle from the put acknowledgment.
   create {"path": "todo/link", "id": "td<citing-todo-id>", "target": "td<wait-todo-id>", "rel": "blocked-by"}
   ```

4. **No resolvable id, only a fuzzy claim?** `create {"path": "finding/put", "text": "<claim>"}`; `finding_chase` resolves it, then cite on a re-tick.
5. **Still nothing?** Soften the claim to match the evidence, or drop it.

Never invent a paper-chunk handle or write `paper:slug` for a paper not
held — cite the in-flight chase `[fi<id>]` until the paper lands and a
hub is grounded on it. See
`precis-stubs-help`, `precis-auto-todo-help`, `precis-paper-help`.

## Audit a draft's citations — lifecycle and two-draft diff

```python
get {"path": "draft/get", "id": "<slug>", "view": "citations"}  # lifecycle + inclusive coverage
get {"path": "draft/get", "id": "<slug>", "view": "citations", "against": "<other-draft>"}
```

The coverage line counts papers cited directly plus those reached one
hop through cited `[fi]` hubs. `against=` diffs two drafts on that
inclusive set — counts for both, then `only in A`/`only in B` lists
(each paper marked `direct` or `via fi<N>`). Compare inclusively: a
draft citing through hubs reads as a mass cite-drop under direct counts
alone.


## Count finding citations in a draft

```python
get {"path": "draft/get", "id": "<slug>", "view": "cites", "handles": ["fi123", "fi456"], "by_section": "dc789"}
```

One row per requested finding, including zero counts. Every literal
`[fi123]` in live draft text counts, including repeated markers in a
single chunk. Pass a heading handle from `view='toc'` as `by_section`
to split the total between that heading and its descendants
(`in_section`) and the rest of the draft (`elsewhere`). Omit
`by_section` for whole-draft totals only.

## See also

- [[precis-draft-help]] — author a living document: create, search, edit, review, audit.
- [[precis-cite-paper-help]] — the cite-a-paper router: hub exists / paper held / paper not held.
- [[precis-citation-help]] — citation kind + verifier workflow.
- [[precis-paper-help]] — read, cite, search held papers.
- [[precis-stubs-help]] — request a paper we don't have (acquisition backlog).
- [[precis-finding-help]] — flag a claim / chase an un-ingested DOI.
- [[precis-auto-todo-help]] — wait-on-ingest (`paper_ingested`) leaf pattern.
- [[precis-taproot-help]] — cite a claim hub (living `[fi<id>]`).
- [[precis-taproot-backfill-help]] — backfill `[pc<id>]`/`[pa<id>]` cites to hub cites.
- [[precis-draft-export-help]] — what export does with citations.
