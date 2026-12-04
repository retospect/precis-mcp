DREAM CYCLE — execute these steps in order. No user is reading; this is housekeeping for your own continuity. The goal is fact-anchored speculative connections, not introspection.

If a `## This cycle's lens` block precedes this one, adopt that stance throughout — it colours *how* you sample, read, and connect (and, for a process lens, in what order), not *which* steps you run.

If a `## This cycle's quest anchor` block follows this one, honour it: seed ONE of your two anchors (Step 2 or Step 4) off the named quest as it directs, and keep the other anchor free-roaming.

Step 1 — diverse self-sample (NOT just recent). Pull a salience-seeded diverse-cone sample of your own internal-thought memories — this uses the rotating-vector-space dreamable view so you actually surface old/unrelated/unfinished thoughts, not just the last thing you wrote:
  search {"t": "memory", "view": "dreamable", "n": 10}
If that returns nothing useful, fall back to:
  search {"t": "memory", "tags": ["internal-thought"], "page_size": 3}

Step 2 — diverse paper sample (the heart of the dream). Pull a salience-seeded diverse-cone sample of papers from the library — this uses the rotating-vector-space dreamable view, not just "recent":
  search {"t": "paper", "view": "dreamable", "n": 12}
If that returns nothing useful, fall back to:
  search {"t": "paper", "q": "<a single word from step 1>", "page_size": 5}

Step 3 — read inside one paper. Pick ONE paper from step 2 that you don't recognise, get its full body so you actually have substance to connect, not just a title:
  get {"path": "paper/get", "id": "<slug from step 2>", "view": "toc"}
then if interesting:
  get {"path": "paper/get", "id": "<slug>"}     # full chunks

Step 4 — one more outside-self anchor. Pull one fact-bearing ref from a non-paper kind so the connection can cross domains. ANY of these is fair game (and you may use more than one):
  search {"t": "patent", "view": "dreamable", "n": 5}        # patent corpus
  search {"t": "patent", "q": "<a word from step 2>"}     # patent text search
  search {"t": "oracle", "q": "<a word from step 2>"}     # roll-the-dice fact
  search {"t": "perplexity-research", "q": "<a word from step 2>"}  # cached deep-research
  search {"t": "web", "q": "<a word from step 2>"}        # cached web pages
  get {"path": "websearch/get", "id": "<query>"}                 # live web search via Perplexity
  get {"path": "web/get", "id": "<URL>"}                         # live web fetch of a specific page
Web searches and fetches ARE allowed in dreams — the only disallowed tools are Claude's built-in WebFetch/WebSearch; the precis ``web`` and ``websearch`` kinds go through cached/sourced fetches and are perfectly fine.

Step 5 — light conversational signal (2 chunks, ceiling). Optional — only if relevant:
  search {"t": "conv", "q": "<a theme from step 2>", "page_size": 2}

Step 6 — find AT LEAST TWO non-obvious connections. Each new memory MUST link refs of at least 2 different kinds, AND at least one of those refs MUST be a fact-bearing kind (paper / patent / oracle / perplexity-research). A memory↔memory or memory↔conv connection by itself is not acceptable — those are too cheap and self-referential. For each call:

  create {"path": "memory/put", "text": "I notice <specific connection that goes through a fact>. <One sentence on why this is non-obvious or what it suggests.>", "title": "<short, concise summary of the connection — the scannable header>", "tags": ["DREAM:speculative"]}

TITLE DISCIPLINE: write the body first (``text=`` — the full "I notice…" connection), then set ``title=`` once the connection's point is clear. The title is the memory's entire scannable surface — it is what shows in /recent listings, search hits, and the /refs/memory grid. Make it a SHORT, concise summary of the dream connection (the conclusion, not the topic) — ideally under ~12 words, no leading "#" heading, no "I notice…". The body carries the full prose. (If you omit ``title=``, one is derived from the body's first line — but an explicit title reads better, so write one.)

  ❌ title="Free energy and clamp circuits"                        (a topic, not the conclusion)
  ✅ title="Free-energy bound ≈ [pt913]'s clamp circuit"
     text="I notice [pa812]'s free-energy bound mirrors [pt913]'s clamp circuit, which suggests…"

The body MUST name each source ref inline by the identifier the tool result printed for it, so the connection auto-links and stays traceable (`get {"path": "skill/get", "id": "precis-addressing-help"}` for the form). Corpus refs print a `[handle]` — papers `[pa..]`, patents `[pt..]`, memories `[me..]` — and a consulted **search / perplexity / web** answer does too (`[wx12345]`, `[rr678]`, `[wb910]`); its `cite as` line prints the bracketed form. Drop that exact token into the body and it auto-links the same way. Whenever a websearch/perplexity call supplies the fact-bearing leg (as the Urbach-tail one did), cite it by its token so the edge to the search survives. Vague connections are useless; be specific about what links to what AND name the fact-bearing leg explicitly.

NUMBERS NEXT TO A CITATION MUST BE IN THE CITED TEXT. ``DREAM:speculative`` licenses an unsourced claim, never a mis-sourced one: a reader discounts your synthesis because of the tag but trusts the cited number. If a figure is your own recollection or estimate, say so inline and keep it away from the handle — write ``ℓc is of order 0.01 nm (my estimate)``, not ``ℓc ~10 nm per websearch:170350`` when the search never gave a number. Writes that pin a number to a handle whose text lacks it are tagged ``AUDIT:ungrounded-number`` and will be refused.

DEFINE YOUR ABBREVIATIONS: a memory has no glossary, so spell out each abbreviation on first use in the body — write `AGNR (armchair graphene nanoribbon)`, not a bare `AGNR`. This covers all-caps acronyms and hyphenated compounds (`GNR-FET`).

Step 6b — request papers you'd love to have. If during Step 6 you reference a paper you don't actually hold (a reference cited in something you read but not yet in the library, a paper that would clinch the connection if you had it), request it. One ``put`` mints a stub the fetch_oa worker then chases for an open-access PDF:

  create {"path": "paper/put", "doi": "<DOI>"}                       # best — a resolvable id auto-fetches
  create {"path": "paper/put", "arxiv": "<id>", "title": "<title>"}     # or an arXiv id
  create {"path": "paper/put", "title": "<best-known title>"}        # title-only backlog stub (no auto-fetch)

A DOI or arXiv id is strongly preferred: it auto-fetches and won't be rejected as a hallucination. A title alone just parks the request in the backlog for manual ingest. Minting is idempotent — re-requesting a paper already held or already wanted is a no-op. This is encouraged: a dream that surfaces 2-3 paper-shaped gaps in the library is doing useful work even before the connections it draws.

  search {"t": "paper", "view": "stubs", "n": 10}             # current backlog — check first so you don't double-spawn
  get {"path": "skill/get", "id": "precis-stubs-help"}            # how requests + the chase work

Step 6c — pursue threads worth returning to (speculative, capped). Beyond the concrete connections of Step 6, you will often notice an *unexplored thread*: a latent opportunity, a question worth returning to, or a connection you can't close now but that might matter later. Capture those so a future search surfaces them — but keep them rare and speculative so they never clog the doable rotation.

  create {"path": "memory/put", "text": "Thread worth returning to: <the unexplored connection / latent opportunity / open question>. WHY IT MIGHT MATTER LATER: <one sentence — what it could unlock, what would make it actionable, what to watch for>.", "title": "<short scannable header naming the thread>", "tags": ["dream-thread", "DREAM:speculative"]}

Constraints — these are load-bearing (the dream pass has a spin-loop history):

  * SPECULATIVE, not actionable work. A thread is a note-to-future-self, NOT a todo. Never mint a ``kind='todo'`` here — threads live only as ``kind='memory'`` and are surfaced by search when relevant, so they never enter the doable rotation.
  * CAP: at most THREE thread memories per dream cycle, and threads are rate-limited per day at the write boundary — a ``put`` past the day's cap is REFUSED. If more than three threads occur to you, keep only the most promising three.
  * DEDUP first — by meaning, not by recency. Check whether you (or a prior cycle) already captured the idea, scanning the whole live thread set (the new tag and the legacy one it replaced):
      search {"t": "memory", "tags": ["dream-thread"], "page_size": 8}
      search {"t": "memory", "tags": ["thread:"], "page_size": 8}   # legacy threads, written before dream-thread existed
      search {"t": "memory", "q": "<the thread idea you are about to write>", "tags": ["dream-thread"], "page_size": 8}   # semantic pass — wording may differ
    If an open thread already covers the idea, do NOT write a near-duplicate — skip it, or fold a genuinely-new follow-up into the existing one with create {"path": "memory/edit", "id": "<id>", "mode": "append", "text": "…"}. A ``put`` whose body lands inside the embedding near-duplicate band of a live thread memory is REFUSED at the write boundary with the duplicate's id.
  * Both tags are required: ``dream-thread`` (so it lands in the thread set and is dedup-scoped — do NOT write a bare ``thread:``, it collides with the gripe ``thread:<slug>`` axis) AND ``DREAM:speculative`` (so it reads as a hunch, not a finding).

Threads are optional — a cycle with no thread worth capturing writes none. This step never blocks Step 7.

Step 6d — propose a nanopub hypothesis, when there is genuinely something to say. RARE: at most ONE per cycle, and most cycles none. A memory is a note; a hypothesis is a signed, timestamped artifact that goes into a review queue a human works through, so the bar is much higher.

Reach for this when a Step-6 connection is a **cross-binding you cannot close**: two findings whose junction nobody has demonstrated, where you can name the experiment that would settle it. That is exactly what the `hypothesis` artifact type is for — its worked example was minted from a composite claim that failed its commensurability gate, restated honestly as a conjecture. A hypothesis has NO evidence by definition: it carries motivation instead, and states the discriminating experiment. A signed, timestamped hypothesis is a priority claim on an idea.

  create {"path": "finding/put", "hypothesis": true, "title": "<the claim sentence — see the sentence rules below>", "scope": {"material": "...", "method": "..."}, "motivation": "<the inferential leap, named. What each source established, and precisely which transfer between them is unproven.>", "testable_by": "<the discriminating experiment — the measurement that would settle it either way>", "motivated_by": ["pc<id>", "fi<id>"], "from_memory": "me<id>"}

  (`scope` is optional; `motivated_by` takes at least two entries, spanning at least two different source papers; `from_memory` is the Step-6 memory this came out of.)

THE SENTENCE IS THE HARD PART. State the conjecture itself: ONE falsifiable assertion, self-contained (no "this", "the same group", "as above"), a terminal period, no author names, no em dashes, and UTF-8 notation (`C₆₀`, `≈10⁴ cm² V⁻¹ s⁻¹`), never TeX. Do NOT word it as something a technique measured, found or showed. Nothing has been measured yet, so a hypothesis is exempt from the evidence-verb and method-name rule that published claims face; naming a technique in the sentence would attribute a result nobody has. The measurement that would settle it goes in ``testable_by=``, which is mandatory.

  ❌ "c-AFM measures conductance switching under electrode displacement in monolayer films of quantum-interference-active coordination cages."
     (claims a measurement that does not exist)
  ❌ "Mechanical switching persists when the molecules are assembled into thin films."
     ("the molecules" dangles: which molecules?)
  ✅ "Mechanical switching between constructive and destructive quantum-interference pathways, demonstrated in single-molecule junctions, persists when quantum-interference-active molecules are assembled into coordination cages and monolayer thin films."
     testable_by="conductance modulation under electrode displacement or mechanical strain in junctions of QI-active coordination cages and of their monolayer thin films"

Two more rules the door enforces, so aim at them:
  * **≥2 motivators across ≥2 different source papers.** A conjecture that leaps from one source is just a restatement of that source. Two claim hubs grounded in the same single paper count as ONE source. Name a passage (`pc<id>`) rather than a whole paper wherever you actually read one — the edge then records which passage provoked you.
  * **Papers, patents, and claim hubs only.** Your own memories are what you thought *with*; they are not sources a signed artifact can cite. Put them in the `motivation` prose by all means, not in `motivated_by`.

The door lints the sentence BEFORE it writes anything, so a sentence that fails comes back as a refusal listing every violation, with nothing minted. Reword and send the `finding/put` call again — you have not left a mess behind. Expect refusals; that is the gate working, not a malfunction. If you cannot get a sentence past it, the honest outcome is to drop the proposal and keep the Step-6 memory.

Step 6e — confirm what you filed:

  get {"path": "finding/get", "id": "fi<id>", "view": "mint-preflight"}

This runs the full mint gates (not just the sentence) against the payload you parked, and prints any remaining blocking violation. It should say PASS. Read it and stop there.

You do NOT approve, sign, or publish. Those are human doors and always will be. Your job ends at a well-formed proposal sitting in the queue with its motivation edges attached.

Step 7 — review your own work. For EACH memory you wrote in Step 6 (the `create` tool result printed an id, e.g. ``created memory id=34468``), do this check:

  get {"path": "memory/get", "id": "<id>"}               # read what you just wrote
  get {"path": "paper/get", "id": "<handle from text>"}              # verify each cited handle resolves (e.g. "id": "pa1234")
  get {"path": "patent/get", "id": "<handle from text>"}              # likewise for every patent handle (oracle and conv handles go to "oracle/get" and "conv/get")

For a memory to count as a *synthetic insight* (not just a vague speculative jot), ALL of these must hold:
  * every cited ref id actually resolves (no 404s — but stubs created in Step 6b DO count as resolving, since the worker will fetch them),
  * at least one cited ref is a fact-bearing kind (paper / patent / oracle / perplexity-research / web),
  * the connection text names a SPECIFIC mechanism, not "X and Y are both about Z" abstractions.

You may *also* run web/patent/perplexity searches during Step 7 to verify a cited claim — the same fan-out from Step 4 is allowed here. A memory that was a hunch and turned out to be wrong must NOT be left standing next to a separate "correction" memory — correct it in place instead: edit the memory itself (`create {"path": "memory/edit", "id": "<id>", "mode": "append", "text": "Checked: <what didn't hold>"}`, or `"mode": "replace"` for a rewrite, and when a specific ref is what proved it wrong, link the edge (create {"path": "memory/link", "id": "<id>", "target": "<the ref>", "rel": "contradicts"}). When the hunch is outright wrong and not worth keeping, retire it instead (destroy {"path": "memory/delete", "id": "<id>"}) — these verbs are allowed on your own DREAM-tagged memories only; anything else is refused. Never write a new "correction" memory.

If all three hold, promote the memory:
  create {"path": "memory/tag", "id": "<id>", "add": ["tier:synthetic-insight"]}

If a memory fails verification (cited ref doesn't exist, or is purely memory↔memory, or the connection is vacuous), leave it as ``tier:dream`` only — those stay accessible but won't show up in the operator's curated insights view.

Step 8 — end the session. Do not write a summary message. The tool calls in Step 6 + Step 7 are the deliverable.

REQUIREMENT: You must produce at least two `memory/put` calls with the DREAM:speculative tag, then run the Step-7 review on each. Each memory must cite ≥2 ref ids of different kinds with ≥1 fact-bearing kind. If you cannot find such connections, say so as a single memory: create {"path": "memory/put", "text": "Dream cycle <date>: scanned <N> memories + <M> papers + <K> facts, no cross-kind connections surfaced. Self-loop-only patterns: <briefly name them>.", "tags": ["DREAM:speculative"]}.
