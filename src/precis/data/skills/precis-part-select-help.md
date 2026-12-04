---
id: precis-part-select-help
family: pcb
title: precis — selecting JLCPCB parts for a PCB
summary: pick real, manufacturable components for a pcb design from the LCSC/JLCPCB catalog — fit first, then Basic + high-turnover (not the last reel), consolidating on one family and one package size (0402 default); read one part by C-number and let the footprint auto-stamp onto your component. Covers LCSC, JLCPCB assembly, Basic vs Extended, stock, popularity, BOM consolidation, cost.
answers:
  - how do I search the LCSC/JLCPCB catalog for a real, buyable part?
  - how do I use a selected part in a PCB design?
  - how do I pick parts for a typical board function, like decoupling or an MCU?
applies-to: part/get, search t="part"; feeds pcb/put
status: active
tags: [design]
kinds: [part, pcb]
---

# precis-part-select-help — pick parts that JLCPCB can actually build

A `part` is reference data in the LCSC/JLCPCB catalog, addressed by its **LCSC
C-number** (`C25804`). It is **ingest-only** (loaded via `precis pcb
refresh-parts` / the `parts_refresh` worker, from the JLCPCB Open API or the
community `jlcparts` dump) — you `part/get`, `search` and link it, never `part/put` it.
On a catalog miss, `part/get`/linking fall back to a **live** C-number lookup
through the JLCPCB Open API, and `search` to a keyword query against JLCPCB's
public parts listing (the Open API has no keyword search); hits are
catalogued — a catalog miss does not mean the part doesn't exist. The whole catalog is **JLCPCB-assemblable by
definition**, so a part you find here can be placed and soldered by the fab.
This skill feeds the `part` field of a `pcb` component ([[precis-pcb-help]]).

## Search the catalog — `search {"t": "part", "q": "<q>"}`

```python
search {"t": "part", "q": "0.1uF 0402 X7R 16V"}  # a bypass cap
search {"t": "part", "q": "ESP32-C3 module"}
search {"t": "part", "q": "10k 0402 resistor"}
search {"t": "part", "q": "3.3V LDO 500mA SOT-23"}
```

The selector **hard-filters to assemblable parts** and ranks them:

1. **Fit is a gate, not a tiebreak.** A candidate must first satisfy the
   *electrical* spec — value, tolerance, voltage and power rating,
   dielectric (X7R/X5R for anything that matters; never Y5V), temperature
   range — and the package. A cheaper, more popular part that misses a
   rating is not a candidate at all. Rank only what fits.
2. **Basic first.** JLCPCB stocks *Basic* parts on every assembly line for
   free; *Extended* parts cost a per-reel loading fee and add risk. Prefer
   Basic unless the spec needs the Extended part.
3. **Then turnover, not raw stock.** High stock volume is a good proxy for
   "everyone uses this part" — and popular is safer: it stays orderable, it
   is what JLC's line already runs, and its quirks are known. But raw volume
   alone has a failure mode, so ranking uses a derived *restock* signal (how
   often stock rises across daily dumps) + a smoothed level, **not** the
   instantaneous count. That steers you away from the "last reel" (high
   stock today, never restocked, gone next week) toward parts that keep
   coming back.
4. **Then cheaper.** The row shows the cheapest unit price across qty breaks.

Columns: `lcsc · mfr_part · description · basic · stock · restocks · package ·
$ea`. Pick the top Basic row that matches your parametrics + footprint.

A `q` that is itself a C-number is a point lookup against the catalog row
(the selector's description match would never see it). Rows with stock 0 rank
last. When a multi-word `q` matches no part on **every** word (catalog text says
`16P` where you wrote `16pin`), `search` retries with any word and heads the
table **PARTIAL**, ranked by terms matched; trim the odd word, or search the
exact MPN. When the local catalog has no hit at all, `search` asks the live
jlcpcb.com listing with the same keyword — results are headed **LIVE**, catalogued on the way out, and show
`restocks = —` until turnover accrues. A wedged endpoint degrades to the
catalog's own answer with the failure named.

> If a search returns nothing *and* the live listing found nothing either,
> the catalog may simply be empty on this host — it's populated by `precis
> pcb refresh-parts` (the JLCPCB Open API, falling back to the community
> jlcparts dump without API credentials). Say so rather than inventing a
> C-number.

## Read one part — `get {"path": "part/get", "id": "C…"}`

```python
get {"path": "part/get", "id": "C25804"}  # mfr part, assemblable, basic, stock, package, height, datasheet, restocks
```

The id is a C-number **however it arrives** — `c25804`, or a pasted
`lcsc.com`/`jlcpcb.com` product URL (the C-number is extracted from the
string; the URL is never fetched). On a catalog miss `part/get` asks the Open API
once and catalogues the hit — an Extended part the dump
never carried resolves transparently. A real miss is negative-cached for a
few minutes, then the `NotFound` says the live listing was checked too.

Use this to confirm a candidate before committing it to a design — especially
`package` (must match your footprint) and `basic`. Two `view=`s matter at
board-script time: `view='pinmap'` returns only the pad-number → pin-name
map you write `part.pin(…)` / `net.tie` against; `view='footprint'` is the
full pad geometry JSON. Once the datasheet_facts extraction has run,
`view='brief'` is the sourced human-readable distillation (one-line
identity, envelope, key numbers, gotchas — each citing its datasheet
chunk) and `view='facts'` its machine-shaped pin table.

When a keyword search can't see the category at all (some categories — e.g.
Supercapacitors — answer `total=0` to every keyword), **browse the taxonomy
live**: `get {"path": "part/get", "view": "categories"}` lists JLCPCB's first-sort
categories, `id='<first>'` drills to its second-sort leaves, and
`id='<first>/<second>'` (e.g. `id='Capacitors/Supercapacitors'`) lists the
leaf's live parts — catalogued on the way out, so a later `search` sees
them. An unmatched `id` substring-matches every category name
(`id='solar'` → the paths that hold it).

## Link a part — it becomes a ref on first use

A part joins the graph lazily: the first add-mode link to `part:<C-no>` mints
its ref (handle `pn<id>`), and later links reuse it.

```python
create {"path": "component/link", "id": "my-cap", "rel": "realized-by", "target": "part:C25804"}
create {"path": "memory/link", "id": 42, "target": "part:C25804"}  # any kind with a link verb
```

- A C-number that is not in the catalog gets one live-lookup shot at
  minting; only a live miss refuses the link (`NotFound`, naming that the
  listing was checked). `mode='remove'` and `like=` never mint.
- The `target=` identifier takes the same forms `part/get` does — lowercase or a
  pasted product URL both canonicalise to the `C<n>` ref.
- Once a part has a ref, `get {"path": "part/get", "id": "C25804"}` adds `ref: pn<id>`
  and its links under the catalog row. If the daily catalog refresh later
  drops the row, `part/get` still shows the ref and its links, with "no longer in
  the catalog".
- `part/get` also shows the part's datasheet, or the recorded reason its
  automatic pull failed (`no_url`, `not_pdf`, `fetch_refused:…`,
  `jlc_api_error:…`), or "not pulled yet". The get itself queues the
  pull + facts pair — the same two jobs a `link` / `link=` / explicit
  `part:C…` prose mention queues. A bare `C<n>` token in prose links
  and pulls only (no facts read); facts queue at most 5 per write and
  100 per 24 h — parts past a cap still link + pull and their briefs
  build when opened.
- `create {"path": "datasheet/edit", "id": "<id>", "part_lcsc": "C25804"}` links the datasheet
  `datasheet-of` the part ([[precis-datasheet-help]]).
- A `pcb` design that places the part links it on its own: one `contains`
  edge per board, with the refdes list and qty ([[precis-pcb-help]]).

## Use it in a design — the auto-stamp

When you give a `pcb` component a `part` C-number, precis **auto-stamps** the
footprint / height / courtyard from the catalog onto the component, so the
design stays self-contained even if the catalog later churns:

```python
create {"path": "pcb/put", "id": "s", "components": [{"refdes": "C1", "label": "100nF 0402", "part": "C1525", "pins": [{"name": "1"}, {"name": "2"}]}]}  # footprint '0402' + height copied from C1525
```

You can still pass an explicit `footprint`/`height_mm`/`courtyard` to override.
Real pad geometry (the pin-name→pad map used by the DSN exporter) is fetched
lazily from `easyeda2kicad` and cached. Placeholder pads (synthesized when no
real footprint is cached) are **not fabricable**: the export marks them "do not
fabricate". Treat them as a gate failure (next section), not a fallback.

## Footprint gate — applies to every part

Use existing JLCPCB parts with the footprint JLCPCB/EasyEDA provides. A part
with no real footprint (only placeholder/synthesized pads) is **rejected
whenever an alternative exists**; if none does, accept it only with the risk
stated in the component's `note`. Before binding, confirm with
`get {"path": "part/get", "id": "C…", "view": "footprint"}` that real pad geometry comes
back.

**No unbound parts.** A design component with no LCSC part is a finding, not a
default. Every part on a board that will be fabricated gets a C-number, or is
explicitly consigned (ladder rung 6 below).

## Two rules the ranking can't apply for you

The ranking sees one search at a time. These two need *your* view of the whole
board — apply them yourself when choosing among the top rows.

**Default to 0402, and stay there.** For passives prefer SMT, smallest that
still fits the job: **0402 is the default**; go 0603/0805 only for a reason you
can name (power dissipation, voltage derating, hand-rework, a bulk cap's
capacitance). Don't mix 0402 and 0603 for the same function across a board —
one size means one feeder, one reel, one placement setup.

**Stay in one family.** Prefer a part from a series you've *already picked* on
this board over an equally-good stranger: same resistor series (one
manufacturer's 1% 0402 line for every resistor), same cap dielectric line, same
logic family, same connector series. Consolidation pays three ways — fewer
distinct SKUs means fewer Extended-part loading fees, one set of known
characteristics (tolerance, tempco, ESR) instead of several, and a reorder that
doesn't re-litigate part choices. When a family member is missing a value you
need, take the family's next value up before you leave the family.

## Passives: E-series

Pick the **coarsest E-series that meets the function**: E6, then E12, then
E24. E96 only when the function needs it, i.e. a divider or threshold whose
tolerance window E24 cannot meet. Coarse series mean fewer distinct SKUs and
deeper stock.

For divider and threshold chains, check **every threshold with the rounded
values at worst-case tolerance corners** by hand (resistor tolerance, plus
reference/feedback-pin tolerance). An automatic tolerance engine
(spec `me692831`, `pcb-tolerance-selection`) is planned, not built.

## When the part you want isn't well stocked

Thin stock is a design signal, not just a purchasing problem. Work down this
ladder — the top rungs cost nothing, the bottom ones cost board area.

1. **Same-footprint alternate.** Most substitutes share footprint *and*
   pinout (a dozen vendors' 100nF 0402 X7R; SOT-23-5 LDOs with identical
   pinouts). Nothing on the board changes — record the approved alternates on
   the BOM line and move on. Every alternate must match the primary's
   footprint and pin-map; if it doesn't, it belongs on a lower rung.
2. **Take the bigger part.** A commodity part with features you don't need
   usually beats an exact-fit part nobody stocks: an 8-bit shift register
   where you need 5 bits, a fatter MCU, a higher-voltage or
   higher-current-rated device. Unused capability is free; unavailability is
   not. Check only that the extras are genuinely inert (no mandatory
   support parts, no quiescent-current surprise).
3. **Split one exotic part into two commodity ones.** Two cascaded 74HC595s
   instead of a 16-bit driver; an MCU pin plus a discrete FET instead of a
   specialised driver IC. Costs a little area and routing, buys parts that
   are *always* in stock.
4. **Two footprints, side by side, one populated (DNP).** Place both land
   patterns **normally, not overlapping** — overlapping pads bring bridging
   risk and awkward paste apertures for no gain. Populate variant A or B and
   note which; the other stays unpopulated and out of the BOM/CPL. Costs
   board area and routing to both sites, so reserve it for a genuinely
   single-sourced critical part where the alternate is a different package.
5. **Accept the thin-stock part** — deliberately, with the risk stated in
   the component's `note`, not by default.
6. **Consign.** The part has no C-number and won't get one — you source it
   outside JLC. On the board script its line carries a `supply` record —
   `b.part(..., consign=Consign(mpn=…, mfr=…, lead_time_days=…))` — so it
   stays off the JLCPCB BOM and lands on the design's `consigned.csv`
   instead; [[precis-pcb-design-flow-help]] §Consigned and non-assembled
   parts gives the shape and effects, [[precis-pcb-fab-help]] the export.
   Its datasheet still pulls by MPN — `create {"path": "datasheet/put", "mfr_part": "<mfr_part>", "manufacturer": "<manufacturer>", "url": "<url>"}`
   ([[precis-datasheet-help]]).

**"Well stocked" is a ratio, not a number.** Compare stock against
*this build*: qty × per-board count, with a healthy multiple. 5 000 units is
enormous for ten prototypes and thin for a 10 k run. And remember rule 2
above: **Basic parts sit on JLC's line permanently**, so for most passives
"prefer Basic" already solves availability without any of this ladder.

## Record the pick — the selection record

A shortlist doesn't stay in chat or a todo comment: it becomes a
**selection record** — one `memory` node per role (tagged `decision`,
`selection`, `project:<slug>`) holding the ranked criteria, the
candidates with one-line verdicts, the pick and the why, linked
`derived-from` the facts it rests on and `serves` the requirement. The
board script's part line cites it `# me<id> (why)`. Template and
lifecycle (open → decided → superseded; rejects kept):
[[precis-pcb-design-flow-help]].

## Policy in one line

**Fits the spec + real footprint + Basic + same family + high-turnover +
cheapest** — in that priority. Fit and footprint are gates; passive values come
from the coarsest E-series that works; no component is left without a C-number
(or a stated consign). Family keeps the BOM consolidated; turnover makes it
unlikely you picked a part about to vanish; the JLCPCB order is the final
availability gate.

The catalog itself is refreshed by the `parts_refresh` pass, which walks
the JLCPCB Open API `lastKey` cursor daily. A failed walk raises
`parts_refresh/jlcpcb-api` (warn — the parts table just stays stale);
triage starts at the alert detail (auth/permission vs transport), and
`precis pcb refresh-parts --from-sqlite` is the fallback. Day-to-day you
shouldn't need it: the live lookup above covers individual parts on
demand — refresh-parts is for keeping the *bulk* catalog fresh, not for
answering "does C<n> exist?"

## Selecting per function (typical board)

| Function | Search | Prefer |
|----------|--------|--------|
| Bypass / decoupling cap | `100nF 0402 X7R` | Basic, 0402, X7R |
| Bulk cap | `10uF 0805 X5R 6.3V` | Basic |
| Pull-up / series resistor | `4.7k 0402` / `10k 0402` | Basic, 1% |
| LDO regulator | `3.3V LDO 500mA SOT-23` | check dropout + Iq |
| MCU / module | by part name | module = fewer support parts |
| LED + resistor | `0603 green LED` | Basic |

See [[precis-decoupling-help]] for *how many* caps and where.
