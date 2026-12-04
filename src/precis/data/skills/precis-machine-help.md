---
id: precis-machine-help
family: work
title: precis — the machine kind (one ref per fleet host)
summary: the machine kind — one ref per host (id ma_<host>); stable facts in the body, live load/temperature/last-seen overlaid from the heartbeat at read time; sync mints the refs
answers:
  - how do I point a job or memory at the host it ran on?
  - which hosts are live, stale, or have no heartbeat?
  - how do I list machines by platform or role?
  - how do I see the code SHA each live worker daemon is actually booted on?
  - where does this host's memory go — reserve, use, peak and headroom per lane?
  - how do I create or refresh the machine refs?
  - where do load and temperature come from, and why does a host show 'no heartbeat'?
  - how do I record a host's platform, role or GPU?
applies-to: machine/get, search t="machine", machine/put, machine/tag, machine/link
status: active
tags: [workflow]
kinds: [machine]
---

# precis-machine-help — the `machine` kind

One ref per host in the fleet, `ma_<host>` (also `mh<N>`). The body holds
**stable facts only** — `host`, `platform`, `role`, `gpu` — so jobs,
memories and web pages have something durable to link. Live state (load
average, CPU temperature, last-seen) is **read at request time** from the
heartbeat reporter and overlaid on `machine/get` — it is never stored on the ref,
so a one-minute collector never churns the graph.

## Read one host

```python
get {"path": "machine/get", "id": "ma_alpha"}     # or id='alpha', id='mh12'
```

Body shows the stable facts, then the overlay:

- `status: live` — heartbeat within ~10 min · `stale` — older ·
  `no heartbeat` — the host has no reporter row at all. A daemon-free host
  reads `no heartbeat`, never `down`.
- `load (1/5/15m)`, `temp_c` (`n/a (no sensor)` where unreadable), and the
  last-seen timestamp UTC + age.

## Memory — where a host's RAM goes

The same `machine/get` joins the beat's memory sample (gr813107): a host line,
then one row per service cgroup and container, biggest consumer first.

```
memory: 48.0 / 128.0 GiB used (38%) — peak 112.6 GiB (14d log) — admitted 12.0 GiB — headroom 64.0 GiB (after 10.0 GiB OS reserve)
```

- `reserve_gib` — the deployed cap: cgroup `MemoryMax` for a unit, the
  container limit for a container; `—` = uncapped. This is the memory
  budget's per-lane reserve as actually applied on the host.
- `used_gib` / `peak_gib` — `MemoryCurrent` / `MemoryPeak` since unit
  start (docker stats for containers; `—` where the platform can't say).
- `headroom_gib` — reserve − used; uncapped rows show `—`, never a
  fictional number.
- Host line: used/total now, peak over the retained 14-day
  `host_heartbeat_log`, the admission ledger's `admitted` holds, and
  live `headroom` (MemAvailable minus the OS reserve — what a new
  admission may actually spend).

The sample is collected per beat on Linux (services) and wherever a
container runtime answers; a beat from an older heartbeat renders no
memory section, and every missing figure reads `—`, never 0.

## List / filter

```python
search {"t": "machine"}                          # every ref, status per row
search {"t": "machine", "platform": "linux"}        # case-insensitive substring on the fact
search {"t": "machine", "role": "worker"}
search {"t": "machine", "status": "stale"}          # live | stale | 'no heartbeat'
search {"t": "machine", "q": "alpha"}               # match on host name
```

## Host temperatures

`get {"path": "machine/get", "view": "thermal"}` lists the latest temperature in
degrees Celsius and heartbeat freshness for each reporting host,
including hosts without machine refs. See [[precis-status-help]].

## Daemon cohort — release attestation

```python
get {"path": "machine/get", "view": "daemons"}      # the live release daemon cohort
search {"t": "machine", "view": "daemons"}   # same read via search
```

One row per live host that attests for a deploy — the cohort
`release_confirm` counts. With a published `deploy.fleet` `covered`
list only those configured members attest; without one, worker
evidence (installed units, recorded activity, or a pre-snapshot beat)
decides. Each row carries the heartbeat `code_sha` (**the last-beating
process's boot version** — host-wide, last writer wins) and beat time
beside the installed `worker_units` snapshot (**installed metadata**,
not the running version — never read one as the other). The
`processes` column shows each named process's own `@<sha>` and beat
age from `meta.code_sha_by_process`; names marked 'persistent keys'
have no per-process evidence — a stopped process's merge key survives,
so key presence is never liveness. Ephemeral, container-id and
>60-min-stale beats are excluded; live non-attestors show as a note,
never counted. A single host's `machine/get` overlays the same `code_sha` /
units lines. The header shows the ledger's deployed sha when published.

## Create or refresh refs — run by hand

```python
create {"path": "machine/put", "mode": "sync"}                # one ref per host the heartbeat knows
create {"path": "machine/put", "mode": "sync", "hosts": ["gamma"]}   # + hosts that never beat
create {"path": "machine/put", "id": "gamma", "platform": "Linux", "role": "worker", "gpu": "none"}
```

`sync` refreshes `platform`/`release` from the reporter and preserves
hand-set `role`/`gpu`. The single-host form is the upsert for facts the
collector can't see. Nothing runs sync for you — call it when the fleet
changes. Host role/status claims found in memory prose are the gardener's
`host-facts` pass (gr560767): it proposes the fact moved onto this ref
plus the memory sentence rewritten to a dated event plus your handle.

## Link to it

```python
create {"path": "job/link", "id": 55, "target": "machine:ma_alpha"}          # "ran on alpha"
create {"path": "machine/link", "id": "ma_alpha", "target": "memory:me47"}   # host facts -> a note
get {"path": "machine/get", "id": "ma_alpha", "view": "links"}
```

## Distinct from

`fleet` host rows are agent-quota coordination state, not searchable.
`machine` is the durable, linkable, searchable host identity — the two
share only the heartbeat collector.
