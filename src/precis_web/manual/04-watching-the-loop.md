# Watching the loop

A **quest** is a striving that keeps working while you are not looking:
it reads, proposes candidates, runs simulations on them, ranks the
results onto a Pareto frontier, writes down what it learned, and goes
around again. This chapter is about seeing what it did.

> Two different things are called "sims" here. The **compute lane**
> inside a quest — candidates turned into structure and pathway
> simulations, ranked into a frontier — is what the dashboard below
> shows. The separate **`precis sim` harness**, which drives external
> Pareto-simulation repositories, is command-line only and has no web
> view at all; see the end of this chapter.

## The dashboard

Open a quest from the **Quests** nav link, or go to `/refs/quest/<id>`.
Reading top to bottom:

**Header** — the striving itself, its status and priority, and a
**momentum** badge: `active`, `warming`, or `stalled`, computed from
how much has actually happened lately (recent logbook entries and
recent activity from the work serving this quest). Hover it for the
counts behind the verdict. If you look at one number on this page, look
at this one — `stalled` on a quest you believe is running means
something is wrong.

**Lineage** — the quests above and below this one. Strivings serve
other strivings; this is where you see the chain.

**Happening now** — the recent-activity callout: what was dispatched
and what came back measured.

**Dossier** — the living synthesis, which is the quest's actual
output. Two parts: a **narrative** it rewrites as understanding
changes, and a **ledger** of everything attempted, as a tree, with
outcomes. The ledger is the honest record — including the things that
did not work, which is usually the more valuable half.

**Logbook** — the append-only trail, newest first. Nothing is ever
edited out of it.

**Frontier — Pareto candidates** — the scatter plot of every candidate
against the objectives being traded off. The marker grammar:

| Marker | Meaning |
|---|---|
| ★ star | on the Pareto frontier |
| ● circle | off it |
| filled blue | confirmed — the simulation is trusted |
| hollow | provisional or awaiting simulation |

**Provisional** matters. A candidate whose simulation threw a warning —
a pathway that didn't converge, a molecule that came unstuck from the
surface — is excluded from the confirmed frontier and can never
graduate, but its measured numbers are still shown, in their own band,
with the reasons named. The loop is never allowed to hide a measurement
from you just because it doesn't trust it.

**Gaps** — the exploration queue: what this quest knows it doesn't
know.

**Retinue** — everything currently in this quest's service, by kind.

**🔍 Spy on last session** — jumps into the full transcript of the most
recent tick. When you want to know *why* it did something rather than
what it did, this is the door.

## Reading a pathway

The collapsible **Environment** box sits left of the diagram. Its tabs share
one set of controls: temperature, potential vs RHE (with SHE beside it), pH,
total and per-gas pressures, and dissolved-ion concentration. **Pourbaix**
shows the stored surface map when available; clicking it moves U and pH.
The other tabs say **not built yet**. The map link and **copy link** carry
the environment. Snaps select U_L, bounded U_opt, a recorded quest operating
point, a validated stored sweep optimum, or the centre of the widest
connected window on the stored staircase map, when available.

Every control distinguishes **closed-form**, **stored**, and **not-computed**.
U re-tilts the profile; pH uses the released-product protonation model.
PCET at fixed RHE stays pH-flat, and kinetics has no U dependence. A stored
sweep bracket names its temperature and pressure bounds; no interpolated
rate is displayed. Temperature and gas-pressure profile repricing are not
built yet: the profile is hidden off its stored footing. Ion concentration
applies only to the bulk verdict and spectator reservoirs, which this
embedded surface map does not evaluate. Missing computation names its job
beside the control; the cart buttons are labelled unavailable until the
compute cart is built. Moving a control never queues work.

On a pathway page, **Annotation layers** above the reaction diagram has
checkboxes for H* supply legs, proton/electron feeds, species energies,
desorption labels, Ea labels, measured humps, BEP humps, fork percentages,
low-confidence styling, and the states table. Hover a checkbox for its
meaning. These layers start on; **copy link** preserves your choices together with
the selected state, route, potential, and pH.

Turning off H* supply legs combines adsorption and hydrogenation into
one PCET rung. Hiding a hump leaves a connector, with its stored barrier
still on hover. Ea labels and fork percentages can be hidden separately.
Species energies print beside the name when uncertainty is recorded;
hover the level for its energy otherwise. Hiding low-confidence styling
leaves the warning reasons on hover and does not change the trust checks
used to calculate fork percentages.

**Kinetics on transitions** controls labels at each transition. Barrier
source starts on; forward/reverse Ea, k_f, k_b, net flux, reversibility
z_i, rate control X_RC and product selectivity each have an optional
checkbox. The choices round-trip in the URL. Hover a transition for all
quantities, including those whose labels are hidden. Missing values read
“absent”, not zero. BEP sources show the recorded fit band when available.

Each number names its solve and stored environment: v1 chain rates can
appear beside v2 mean-field rate control. Moving U or pH changes the
energy diagram, not these stored kinetic numbers. Desorption selectivity
is the released product’s share of production, not a branching probability
for that particular edge.

When a stored temperature sweep has positive turnover at three or more
distinct temperatures at fixed pressure and composition, hovering or
focusing a transition opens an Arrhenius inset below the diagram:
ln(turnover) against 1/T, labeled **apparent, whole network**. Per-step
rates are not stored in sweeps. The inset uses the pressure and composition
set with the most qualifying temperatures and reports its fitted apparent
prefactor and apparent Ea, plus read-offs at the stored solve temperature
±10 K inside the sampled range. With fewer than three qualifying temperatures,
or no sweep, there is no inset. The fit approximates stored mean-field
turnover; it is not a new solve or an extrapolation. The note below the
diagram explains the Eyring ledger, BEP fallback, sticking and entropy assumptions.

The collapsible **Visual filters** box to the right walks the graph from
the start material. A state remains visible if any uncut route reaches
it. A cut step gets a ⊣ glyph with the reason on hover, and its route
button says **cut at** the step.

**Barrier threshold** starts off so the existing diagram stays visible.
Enable it or move the slider to hide steps above the chosen energy. The
initial slider position is the thermal equivalent of **1 second**;
buttons for 1 ms, 1 s and 1 h move with temperature. Measured barriers
always count; BEP estimates count only while **BEP humps** is on. A step
with neither is listed as **no barrier known** and stays visible under
this filter.

**Turnover floor** starts at **1e-10 /s/site**. It uses stored v2 per-step
rates where present, otherwise the v1 chain's `net_rate`, and names the
source and stored conditions. Missing rates leave steps visible. Moving
the environment does not recompute flux: the box labels it **not computed
at the selected environment** and says which stored temperature and
pressures it uses; re-solve kinetics to update those rates. Both filters
and their thresholds are preserved by **copy link**.

## What the dashboard does not tell you yet

It shows momentum, but not **cadence**. There is currently no place in
the web UI that says *when the loop last came around*, when it is due
next, whether it is resting and why, or whether a proposal is in flight
holding the next tick back. The loop is deliberately one-proposal-at-a-
time: after it dispatches work it waits for the simulations to land
before ticking again, and it also rests — with a lengthening backoff —
after a tick that found nothing new.

All of that is visible from the command line:

    precis quest status <id>

which reports the recent tick events, the simulation jobs under this
quest's candidates and their states, the candidate rows, a logbook tail,
and what the quest has spent on model calls.

Closing this gap is a known piece of work; until it lands, a quest that
looks quiet on the dashboard is best diagnosed with `quest status`
rather than assumed dead.

## Other command-line views

    precis quest frontier <id>     # the frontier as text
    precis quest dossier <id>      # narrative + ledger
    precis quest gaps <id>         # the exploration queue
    precis quest figure <id>       # static Pareto/profile plots for a paper

`quest figure` is the one to reach for when the frontier needs to go
*into* a document — it renders publication-quality plots and freezes
the data behind them, so the figure in the paper and the numbers on the
dashboard cannot drift apart.

## The external sim harness

`precis sim` is separate machinery: plain command-line, no jobs, no
workers, for driving simulation repositories that live outside precis
and have their own Pareto studies.

    precis sim list                # registered sims
    precis sim ingest <slug>       # pull its prose + CSV outputs into the corpus
    precis sim verify <slug> --dry-run

`verify` is the interesting one. Each sim declares claims it is
uncertain about; verify searches the corpus for support, has a model
judge whether the found source actually settles it, and — when it does —
writes the citation back into the sim's own repository on a branch, mints
the supporting objects, and logs a deed against the quest. `--dry-run`
shows you the diff and writes nothing, which is how you should run it
the first time.

There is no web view for any of this. If you want to see what a
registered sim is doing, the command line is the only surface today.
