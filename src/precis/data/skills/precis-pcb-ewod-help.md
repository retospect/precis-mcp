---
id: precis-pcb-ewod-help
family: pcb
title: precis — generate an EWOD electrode-array board (ewod_pad_array)
summary: generate a whole EWOD/digital-microfluidics electrode field — pads, neck stubs, via plazas, and a machine-readable capability map — from a few params via a generators block on pcb/put, instead of hand-authoring polygon pads one at a time. Covers grid/pads, variant, derived pitch/gap/via/hv_separation sizing, reserve slots, pad_sizes merges, tenting, and view='capability'.
answers:
  - how do I make an EWOD / digital microfluidics electrode array board?
  - how do I generate a pad field instead of authoring pads by hand?
  - how do I merge several EWOD electrodes into one bigger pad?
  - how do I see which pads and via slots a generated array actually uses?
  - why did my ewod_pad_array pitch/gap/via get rejected?
applies-to: put (kind='pcb', generators block); see also kind='pcb'
status: active
---

# precis-pcb-ewod-help — generate an EWOD electrode field

An EWOD (digital microfluidics) board's top copper is a field of drive
electrodes with via plazas dropping escapes to the bottom layer.
`ewod_pad_array` emits the whole thing — pads, neck stubs, vias, and a
slot ledger — as ONE component from a handful of params, instead of a
polygon-pad-per-electrode authoring pass.

## Generate a pad field

```python
create {"path": "pcb/put", "id": "ewod-board", "generators": [{"name": "ARR1", "generator": "ewod_pad_array", "params": {"grid": [9, 9]}}]}
```

- `grid: [rows, cols]`, or `pads: N` (N must be a perfect square for a
  square field — pass `grid` explicitly for a rectangle or a `rim`).
- `variant: 'full'` (default) or `'rim'` (perimeter pads only, hollow
  interior — "an 8x8 but just the outer rim").
- Every electrode is a pin on component `ARR1` (`R<row>C<col>`) — wire a
  driver to it like any other part's pin
  (`{"net": "CH0", "refdes": "ARR1", "pin": "R0C0"}`).
- Re-`put`ting the same `params` is a no-op; changed params replace the
  whole expansion (old instances retired, new ones inserted).
- A board authored by an older generator version keeps that version's
  copper until its generators entry is put again; `op='place'`/`'route'`
  never re-expand it. Put and `op='place'` responses name such a board
  ("generator output is stale"); `op='route'` **refuses** it outright —
  re-put the entry first. Putting the entry again re-expands it,
  and `"regenerate": true` on the entry forces a re-expansion even when
  nothing changed. Either way, the board's placement and routing are redone.

## Sizing is derived, not chosen

`pitch` (default 2.0mm), `gap` (electrode gap, default 0.10mm), `via`
(`{dia, drill}`), `hv_separation`, and `edge` (`{tooth_depth,
tooth_pitch}`) default from fab capability figures and interact — `put`
rejects a `pitch` under the derived plaza-capacity floor for the given
`gap`/`via`/`hv_separation`, naming the floor in the error. Widen
`pitch`, or loosen `via`/`gap`/`hv_separation` explicitly.

```python
{"grid": [9, 9], "pitch": 2.5, "via": {"dia": 0.5, "drill": 0.25}, "drive_voltage_v": 150}
```

`drive_voltage_v` derives a real HV clearance margin for the plaza
internals and bottom-layer escapes; omit it and `hv_separation` falls
back to the fab's own ordinary copper-spacing floor (the electrode-to-
electrode `gap` itself stays advisory either way — the top coating
carries that insulation).

## Via plazas — no via-in-pad, ever

Every third interior grid position is left pad-less (a "plaza"); its 8
neighbours each neck a short stub into it and drop ONE via to the
bottom layer. No via ever sits under a pad. Override the auto positions
with `plazas: [[r, c], ...]`.

## Withhold a slot for something else

```python
{"grid": [9, 9], "reserve": ["P1_1:N"]}
```

`reserve` names plaza slots (`P<row>_<col>:<N|S|E|W|NE|NW|SE|SW|C>`) to
withhold from electrode escape — the owning electrode is marked
unusable in the capability map rather than silently unrouted. Read
`view='capability'` first to find real slot names for a given board.

## Merge several cells into one bigger pad

```python
{"grid": [9, 9], "pad_sizes": [{"cells": [[0, 0], [0, 1]], "name": "RESERVOIR"}]}
```

- `cells` must form a solid rectangle (no L-shapes or holes); `name` is
  optional (defaults to the covered block's own top-left pin name, e.g.
  `R0C0`).
- The merged pad gets ONE net, ONE stub, ONE via — a reservoir/dispense/
  common electrode is just a bigger version of the same pad, wired the
  same way.
- A merge can never cover a via plaza (or, in `variant='rim'`, a hollow
  interior cell) — `put` rejects it and names the offending cell rather
  than relocating the plaza.

## Zigzag edges — arrays tile against each other

Every internal AND external edge is a complementary zigzag
(`edge.tooth_depth`/`tooth_pitch`), so two boards butt together with no
discontinuity at the seam. `external_edge: 'mesh'` (default) keeps that
profile on the outer boundary too; set `'straight'` for an edge that
will never neighbour another array.

## See what you actually got — `view='capability'`

```python
get {"path": "pcb/get", "id": "ewod-board", "view": "capability"}  # SVG schematic
get {"path": "pcb/get", "id": "ewod-board", "view": "capability", "format": "ledger"}  # table form
get {"path": "pcb/get", "id": "ewod-board", "view": "capability", "name": "ARR1"}  # pick one generator
```

Usable vs. unusable/reserved pads, each plaza's 8+1 slot allocation,
pin names, and the computed sizing figures — a legend for "which pads
can I actually drive," not exact fab geometry. `name="<name>"` is
required once a design has more than one generator call.
`view='svg'` with `level="fab"` is the render that matches the
exported gerbers bit-for-bit.

## Other params

`tenting: 'on'|'off'` (plaza vias, default `'on'` — no filled/capped
vias either way), `corner_radius` (recorded, not drawn — fab's own
corner rounding already does the job).

### `sink_grid` — bottom-side driver instances

Live, not a stub: it emits one bottom-side component per
`channels_per_sink` usable electrode escapes, wires each channel pin to
its electrode net, daisy-chains the sinks `DIN`->`DOUT`, and declares
each instance's channel pins as one pin-swap group. Needs exactly one of
`part` (an LCSC C-number) or `footprint` (a local footprint from this
same `pcb/put`'s `footprints` block) — the generator wires the sink, it
never authors the sink's own geometry — plus `channel_pins`. Shares are
balanced by chain order, not by spatial block (`per_tiles` is removed
and refused by name).

`fixed: 'xy'|'rot'|'both'` (default: **omitted — the placer owns the
position**). Each sink is emitted at the centre of the bounding box of
its own share's plaza vias (so a pad ring that encloses the via field
clears it equally on every side), but that is a SEED the annealer may
leave. Set `fixed` only when a sink's pose is a mechanical constraint
rather than a routing preference — the same reason nuts, screw holes,
alignment pins and board-edge connectors get pinned. Pinning a sink
under the electrode array is what put one board's solder lands on top
of its own authored plaza vias, so prefer the default.

**Control pins.** `clk_pin`, `le_pin`, `bl_pin`, `pol_pin`, `dir_pin`
(pin names on the sink part) are *driven* lines: each named one gets a
shared `{name}_clk` / `_le` / `_bl` / `_pol` / `_dir` net bussed to every
sink, for a board-level `connections` entry to wire the controller to.
A line that is *tied* (e.g. DIR choosing shift direction) goes in `power`
instead, never also as `<ctl>_pin` — a pin named twice (control, `power`,
channel, serial, top-plate) is refused, naming both keys. Unset keys emit
nothing.

**Top plate on a switched channel.** `top_plate_channel: "<channel pin>"`
puts the ITO plate on one HV output instead of a fixed rail: sink 0 wires
that pin to the top-plate net, and no sink assigns it to an electrode
(`channels_per_sink` defaults to the remaining pins). It requires
`pol_pin`, so the plate and every pixel invert together on the shared
`{name}_pol` net (complement drive, no droplet polarization); it is
refused together with `top_plate_pin`.

### `tape_land` — copper-tape landing for the ITO top plate

```python
{"grid": [9, 9], "tape_land": {"edge": "N", "length_mm": 20, "width_mm": 5, "offset_mm": 0}}
```

One drill-free rect pad on F.Cu along one array edge, pin `top_plate`,
`role: tape_land`, mask open, no paste, wired to the top-plate net
(`sink_grid.top_plate_net`, default `{name}_top_plate`). `edge`
`N|S|E|W` (default `N`, the +y side); `length_mm` defaults to that edge's
full extent; `width_mm` (default 5, outward thickness) must be > 0;
`offset_mm` (default 0, flush with the mask opening) must be >= 0. A
pad already named `top_plate` collides and is refused. The fab bundle
gains `<name>-fab-notes.txt` (parylene process order; mask the tape land
during deposition — a coated land is an open circuit).

### HV net class

With `drive_voltage_v` set and a top-plate net (a sink's `top_plate_pin`
or `top_plate_channel`, or `tape_land`), that net joins an
`ewod_{name}_hv` class carrying `working_voltage_v` = the drive voltage. Its clearance derives from
IPC-2221B (coated column) and is an **ERROR** floor, not a warning; add
other HV nets via `op='class_rules'`. Class keys: [[precis-pcb-help]] (the
`net_classes` `{name: rules}` dict).

## See also

```python
get {"path": "skill/get", "id": "precis-pcb-help"}  # netlist/placement surface the array's pins plug into
get {"path": "skill/get", "id": "precis-net-class-help"}  # classes — an ewod HV net's class keys ride net_classes
```

## Parylene coater size

The lab coater takes boards up to 200 x 200 mm (house default,
`coating_extent_mm` in `pcb_capabilities.json`). `view='drc'` on a board
with an `ewod_pad_array` errors `coating_extent_exceeded` when the outline
does not fit in either orientation. The generator also refuses an electrode
array that alone exceeds it. If the figure is ever cleared to null, the DRC
warns `coating_extent_unknown` instead: the board size has NOT been screened.
Boards without an EWOD array get neither.
