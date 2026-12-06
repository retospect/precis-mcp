# precis-geom — run a workspace script locally

The construction core the structure workspaces run: `precis_geom.trace`
(the construction trace), `precis_geom.out` (a run's `out/` in the importer's
layout), `precis_geom.assembly` / `precis_geom.mol`, with the hexfold builder
installed as a dependency (`hexfold>=0.3.6`). This wheel supplies `precis_diag`
for hexfold's explicit `diag` and `probe` adapters.
This is the recipe for the dev loop: build with hexfold, trace, write the run's `out/`.

**What this wheel does not carry.** The pcb and se kinds ship as the
precis-pcb and precis-se packages, and the wheel is built without them. Absent
from a sandbox script until those packages are installed beside the wheel:
`precis_geom.pcb` and its helpers (the `Board` builder), the `precis.pcb`
kernel, `out.board` and `out.probe` on a board, and the se generators behind
`mol.generate(...)`, `mol.lib('c60')` and the Net path of `mol.cap`; those
raise `BadInput` ("... needs precis-se"). Recipes for them live with those
packages.

## Install

In a repo checkout there is nothing to install — the dev env already
imports `precis_geom` (`uv run python -c "import precis_geom"`).
The wheel the sandbox runs is built with `scripts/ws-promote geom`, or
directly — either way the wheel lands in `packaging/geom/dist/`
(gitignored):

```text
$ uv build --wheel packaging/geom
Building wheel...
Successfully built packaging/geom/dist/precis_geom-0.1.0-py3-none-any.whl
```

An index-backed install resolves hexfold with the other dependencies.
`scripts/ws-promote` copies only the built wheel to the local workspace
index. Before an offline sandbox install, that index or the staged wheel
directory also needs hexfold and its dependency wheels. Provisioning that
offline set is an operator decision; this build does not populate it.

## Atomic scene generators

The generators (`hexfold_scene`, `cnt`, `fullerene`, `cyclodextrin`) belong to
precis-se. With it installed beside the wheel, `precis_se.atomic.generators`
registers itself with `precis_geom.mol._generators` and `mol.generate(...)`
works; without it the call refuses and says so. The stub package that used to
ship in its place is gone with the se kind.

## Trace and out

`trace.run(work_root=...)` records the construction — `work_root` is
the dir that counts as user code (calls under it mint `user` frames);
`tr.dump()` is the trace document:

```python
from hexfold.prism import prism_tube
from precis_geom import trace

with trace.run(work_root=".") as tr:
    net, tube = prism_tube(8, 4, 2, "++++++")
doc = tr.dump()
assert doc["frames"], "the run recorded frames"
```

`out.run(name)` wraps a run in the importer's layout — a bare name lands
under `scratch/out/<name>/` (an explicit path is used as-is), and exit
writes `manifest.json` plus `trace.json` of everything traced inside
(`o.block(...)`/`o.instance(...)`/`o.connect(...)` calls land `blocks/`
geometry files; the hexfold section below does it end to end).

If the body raises, `out.run` still writes the record — `manifest.json`
carries `status: "failed"` plus the error anchored at the user frame,
`trace.json` keeps the error-marked frames (a previous good one moves
to `trace.prev.json`), and a `failed -> …/trace.json` line lands on
stderr.

## Build an atomic structure (hexfold)

The atomic builder is the installed `hexfold` package. Its examples are
package resources at `importlib.resources.files("hexfold") / "examples"`.
`hexfold.prism.prism_tube(periods, rows, strip_rows, seams)` closes a
polygonal tube of flat wall strips joined at equal-120 seam lines, each
seam's third sheet an outward fin (`+`) or an inward rib (`-`). `seams`
is the sign string — closure needs `#plus − #minus = 6` (the plain
hexagonal prism is `"++++++"`), `rows` must be even, and the argument
bounds are in `hexfold.prism.prism_tube`. It returns `(net, tube)` —
the atom/bond `Net` plus the seam bookkeeping:

```python
from hexfold.prism import prism_tube

net, tube = prism_tube(8, 4, 2, "++++++")
print("atoms", len(net.atoms), "bonds", len(net.bonds), "ok", net.report.ok)
```

```text
atoms 768 bonds 1068 ok True
```

The same `pga.geom` → `out.run` + `o.block` hand-off lands the geometry
in `scratch/out/<name>/` — the `.extxyz` block file plus its
`.bonds.json` sidecar:

```python
import precis_geom.assembly as pga
from precis_geom import out

with out.run("hexprism") as o:
    o.block("prism", pga.geom(net), desc="hexagonal prism tube, 6 fin seams")
print(o.root)
print(sorted(p.name for p in o.root.iterdir()))
print(sorted(p.name for p in (o.root / "blocks").iterdir()))
```

```text
scratch/out/hexprism: fit: ok
scratch/out/hexprism: chem: 1 error(s), 1 warning(s) -> check.json
scratch/out/hexprism
['.fitcache', 'blocks', 'check.json', 'fit.json', 'manifest.json', 'trace.json']
['prism.bonds.json', 'prism.extxyz']
```

`finish()` also runs the atomic chemistry check (`check.json`, each finding
naming its `main.py:<line>`; `out.run(..., check=False)` opts out together
with the fit check) — here the bare tube's open edges are reported as
`open_valence` (on the edge atoms only — the sp2 interior is full) until they
are capped (`mol.cap`) or declared ports; the warning is `pi_twist` at the fin
junctions, where a sheet meets the wall at a right angle. The importer runs the
same function on arrival and echoes the same text.

`pga.geom(net)` exports `net.seed3` — the seed placement, NOT a relaxed
geometry; relaxation is the SE side's job after import.
