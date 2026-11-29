---
roster: active
pillar: local-compute
effort: medium
---
# local compute

## Resume

- **Next:** Reto deploys `49a-sglang.yml` on the local-serving node (replacing the hand-run `sglang-trial` container, `docker rm -f sglang-trial` first — port 8000 conflict) and lands this branch (`local_serving` bounded wait + remote spill + rung `max_tokens`). Then apply the staged settings writes in the 2026-10-14 thread block — `llm.op.llm_summarize` and `llm.chain.small` — and read `/placement` after 24 h. `chase:verify` is separately routed through its local per-operation chain per Reto's 2026-10-22 ruling; the old tier-wide `llm.chain.medium` candidate is superseded.
- **Blocked by:** Reto's deploy + settings writes (above). NAS role shares (local-compute-12) still await Reto. Meluxina: the LLM tunnel key (local-compute-16) is deprioritised; the storage question is answered in Do next 2b (bytes are not the constraint, inodes are).
- **Unblocks:** Local serving for knowledge-mesh (me693314) and graph maintenance.
- **Acceptance:** Use [the latest handoff](#thread-context) and llm-capacity-plan (me695246); verify the summarise-only chain’s placement and local-vs-cloud measurements.
- **Worktree:** `local-compute`
- **Builds:** Not estimated here; use the owning item's current slice estimate.
- **Detail:** [Ranked work](#do-next) · [Horizon](#horizon) · [Coordination map](INDEX.md).

## Thread context

Current declared activity: the `roster:` front matter above; dated allocation decisions below are historical.

**Local coding (gr573338):** `scripts/aider-local` uses chat completions and text diffs. Claude Code's shim can return 502 when the server drops a Harmony tool call, and Codex has stopped after receiving a call as plain JSON text. The launcher verifies that HEAD advances with a net change to at least one named file, that all changed paths were named, and that the worktree is clean.

**Local serving, 2026-10-11 (Reto):** model picked by ruling: **gpt-oss 120B** (vLLM; superseded 2026-10-16: SGLang, 49a-sglang.yml), skipping the km-8 quality gate. The local-serving node serves it via `49-vllm.yml` (`vllm.service`, port 8000, `--max-num-seqs 64`, gpu-memory-utilization 0.70 until the local-serving node leaves the science lanes, then 0.80). Tool calling verified from the agent host over the LAN. Card lm162513 carries a `source="static"` `served_by` (max_parallel 32) and prod `resource_slots` has `<serving-node> | llm:openai/gpt-oss-120b | 32`. No chain routes to it yet. The overlay does not yet carry the `vllm_serving` group; the run used a layered extra inventory. The local-serving node exclusive (autocatpath/aizynth → the second DGX node, compute/sandbox units stopped) is ruled and queued for the round-24 deploy with the coordinator. Stale DeepSeek-V4-Flash `served_by` (dead the local-serving node :8080) and its the database host slot row removed.

**Host lanes, 2026-10-15 (Reto):** The local-serving node = vLLM (superseded 2026-10-16: SGLang, 49a-sglang.yml) + heartbeat only (out of `compute` and `agent_sandbox_hosts`; no compute fallback lane); the second DGX node + the GPU node = autocatpath/MACE seeds; fold and dft on the second DGX node; retrosynth, `job_claude_docker` and image builds on the GPU node. The repo enforces it: `host_lane_exclusive_groups` keeps an LLM host out of `compute`, and the per-host budget (`docs/runbooks/oom-lockout-hardening.md`) fails a play past 121 GiB. The overlay move and apply order are in /tmp/gripe-fleet/host-lanes-overlay.sh; the 0.80 raise stays open until the local-serving node runs measured clean at 0.60/0.70 without the science lanes.

**Flipped 2026-10-12 ~19:20Z (Reto: "can we flip soonish"):** `llm.op.llm_summarize` rung 0 is now `openai/gpt-oss-120b` local (the local-serving node, slot 32), rung 1 the agent host's `glm-4.7-flash` local, rung 2 cloud. Verification read is the llm_call_log model/placement/error split for `llm_summarize` after the flip. REVERTED 20:58Z the same day: the local-serving node produced corrupted output after its restart to a 131072 window (see me695114); re-flip once a local-serving node window is shown sound by three identical temperature-0 replies. Next flips, in order: `llm.chain.small` rung 0 to the local-serving node; medium (`chase:verify`) after the 40-task compare.

**Rule, Reto 2026-10-12 (chat):** "cold machine is useless machine." The local-serving node never idles: coding helpers (`scripts/claude-local`, item 0 above) and librarian lanes share it. Librarian lanes already specified and waiting on the local-serving node, in order: taxonomy-bootstrap agreement test (knowledge-mesh Do next 2, $0 on the local-serving node), local-mesh-upkeep slice 0 categorise set (its eval doubles as the quality gate for every lane below), then op overrides to the local-serving node for `taproot:classify` (claim_type), `conflict_search:negate`, `taproot:reground-judge` ($64/30 d on Haiku), and `chase:verify` after the 40-task compare. The 30-day spend read (2026-10-12): dream $429 (Sonnet, 29k chars/call), chase:verify $205, review:structural $66, quest_tick $66, doctor_tick $66, reground-judge $65, summarise $56 (now local). Nine BIG sources average 45k–90k request chars, above the local-serving node's 16k context until the restart raises it.

**Still open:** the `llm_summarize` placement read (summarise chain live since 2026-10-11 11:53Z; first 24 h 3,521 local / 16,416 overflowed to cloud at the agent host's capacity-4 slot). Revert: delete `llm.op.llm_summarize`.

**classify → the local-serving node, 2026-10-23 (Reto 4-step go, tree g4-classify):** `classify` left EXCLUDED_OPERATIONS for the op registry (SMALL, `env=PRECIS_CLASSIFY_MODEL`; the worker pass had already dropped the `summarizer` pin, so default routing is unchanged). The Tier-2 escalate client moved to `classify:escalate` — unregistered on purpose so `PRECIS_CLASSIFY_ESCALATE_MODEL`'s pin survives (the re-judge must differ from tier 1). Step (b): ~200-chunk gold check the local-serving node gpt-oss-120b (`reasoning_effort low`, `max_tokens 512`) vs the glm `llm.chain.small` row before any prod `llm.op.classify` write.

**The local-serving node sound again + the 69% fall-through fixed, 2026-10-14 (Reto: "lets fix the local compute", "take local llm traffic off the agent host and put it on one of the [GB10 nodes]"):**

- **Corruption root cause:** not the 131072 window — vLLM 0.20.1's Marlin MXFP4 kernel is broken on GB10/SM121 (vllm-project/vllm#37030; stray leading `!`, flat first-token logits, nondeterministic temp-0). `VLLM_MARLIN_USE_ATOMIC_ADD=1` did not fix it. Fix: swap the engine — new `deploy/roles/sglang` + `deploy/playbooks/49a-sglang.yml` (a121538d4) runs `lmsysorg/sglang:latest-cu130` on gpt-oss-120b with `--mem-fraction-static 0.80` + `--max-running-requests 32` (the 0.86/64 trial hung the local-serving node under load 2026-10-14 — scheduler 100% CPU; weights need ≥0.80 of the box), `--context-length 131072` (fp8 KV measured a 211k-token pool at 0.86; smaller at 0.80), the runai streaming loader + drop-cache (plain load earlyooms a GB10), gpt-oss reasoning/tool parsers. **Soundness (3× same prompt, temp 0): identical + sane at ~1k, ~16k and ~66k context**; tool-call and `/v1/messages` paths clean. vLLM stays in the role but is parked; no need to debug it further unless SGLang regresses.
- **Placement (c7be07641):** small tier moves off the big Mac onto the local-serving node — `openai/gpt-oss-120b` absorbs `small` (the same SGLang endpoint serves both model names; the lm162513 card + `<serving-node> | llm:openai/gpt-oss-120b | 32` slot row already exist, no DB row changes). The second DGX node stays science-only. This departs from the ruled "Agreed layout plan, NOT scheduled" (which kept glm on the agent host) — noted for Reto in `llm-capacity-plan (me695246)`.
- **Routing fix (this branch):** `local_serving.acquire` now (a) waits up to `PRECIS_LOCAL_SLOT_WAIT_S` (default 10 s, `0` restores old behavior) for a slot to free, and (b) spills to every other LAN-routable `served_by` host for the model — before the router ever sees `paused` and overflows to cloud. This is the cap-4 cause of the ~78% routed-local→cloud fall-through.
- **A real blocker the eval exposed:** the `local` wire's default `max_tokens` is the summarizer's 220; gpt-oss spends it all on reasoning and returns empty content, every call. Rungs now carry an optional `max_tokens` (parsed into `Rung`, applied when the request doesn't pin one). **The staged writes below carry `"max_tokens":1600`; under the pre-branch code that key is silently ignored — apply only after this branch is deployed.**
- **chase:verify eval (40-task gold `chase_verify_v1`, each arm twice, scratch DB — no prod writes):**

  | arm | agreement vs incumbent verdicts | per stratum (yes/no_other/no_contra/partial) | unparseable | p50 | cost/80 calls |
  |-----|------|------|-----|------|------|
  | gpt-oss-120b local (cap 1600) | **0.812** (65/80) | 24/24 · 20/20 · 10/12 · 11/24 | 1 | 27.5 s | $0 |
  | claude-haiku-4-5 cloud rerun | 0.875 (70/80) | 24/24 · 20/20 · 10/12 · 16/24 | 0 | 22.1 s | $2.57 |
  | gpt-oss-120b local (cap 220 — the artifact run) | 0.000 | — | 40 | 8.3 s | $0 |

  gpt-oss is 6 points under the incumbent's own rerun self-agreement, with the whole gap in the fuzzy `partial` stratum (haiku self-agrees only 16/24 there). Reads: fine for summarize/small, a judgment call for medium — Reto decides, per the 2026-10-03 keep-judgment-on-Claude plan.

- **chase:verify batch eval, landed 2026-10-21:** batch verify shipped 7c769aebd; Reto ruled on 2026-10-22 to route this plain completion to the local-serving node, so the 200-item eval is a regression record, not a gate. `scripts/llm_eval/chase_verify_batch_eval.py` (re-created 73c26dd06 — the WIP f3ce89000 was unreachable) samples logged verifies, regroups items by claim block into ≤6-item batch prompts via the real templates, replays them on the candidate rung (`--model`/`--endpoint-url`, or `--op-chain` for the `llm.op.chase:verify` rung 0) and the FRONTIER rung, and writes agreement + Wilson CI + confusion to `gold_set/local/`. The live op chain already points to the local-serving node local model; a six-item fixture measured 1,177 prompt tokens/item for singles vs 2,021 total (337/item) batched, a 71.4% reduction.

- **Staged settings writes (prod-psql; DO NOT apply until the sglang deploy AND this branch are live — see the max_tokens note above):**

  ```sql
  -- llm.op.llm_summarize: rung 0 the local-serving node gpt-oss, rung 1 glm standby, rung 2 cloud
  UPDATE app_settings SET value = '{"chain":[{"transport":"local","model":"openai/gpt-oss-120b","placement":"local","max_tokens":1600},{"transport":"local","model":"glm-4.7-flash","placement":"local"},{"transport":"openai_compat","model":"z-ai/glm-4.7-flash","placement":"cloud"}]}' WHERE key='llm.op.llm_summarize';
  -- revert:
  UPDATE app_settings SET value = '{"chain":[{"transport":"local","model":"glm-4.7-flash","placement":"local"},{"transport":"openai_compat","model":"z-ai/glm-4.7-flash","placement":"cloud"}]}' WHERE key='llm.op.llm_summarize';

  -- llm.chain.small: rung 0 the local-serving node gpt-oss, rung 1 the hosted glm
  UPDATE app_settings SET value = '[{"transport":"local","model":"openai/gpt-oss-120b","placement":"local","max_tokens":1600},{"placement":"cloud","model":"z-ai/glm-4.7-flash","transport":"openai_compat"}]' WHERE key='llm.chain.small';
  -- revert:
  UPDATE app_settings SET value = '[{"placement":"cloud","model":"z-ai/glm-4.7-flash","transport":"openai_compat"}]' WHERE key='llm.chain.small';

  -- llm.chain.medium is unchanged: chase:verify now uses its per-operation
  -- local chain (Reto 2026-10-22), not a tier-wide local-serving-node override.
  ```

  Note the agent host's `glm-4.7-flash` rung stays as a local standby in the op chain: after the wait/spill fix it serves only when the local-serving node's 32 slots are saturated, keeping ~all traffic off the big Mac while preserving a local escape before cloud spend.

**Status:** ends when the local box continuously improves the graph
(summarise, insert, mesh, link, categorise) on local rungs, with frontier
review as the gate, and the local-vs-cloud share is a number. Today 0% of
LLM traffic is local: 406,527 calls in the 7 days to 2026-10-01 all went
cloud (~$298); the local-serving node, the second DGX node and the GPU node LLM servers have been stopped, GPUs
idle, DeepSeek-V4-Flash and Qwen3 weights staged on the local-serving node, last local call
2026-09-10. Order: make the share measurable, bring the summariser back,
then the three GB10 nodes back on duty (big model, embeddings, science lanes; Reto 2026-10-02), then the rungs that consume them.
**Last reviewed:** 2026-10-02
**Worktree:** `local-compute`
**Allocation decision (historical):** yes (2026-10-01, Reto: "Bring it back we will").
**Resume (2026-10-03, after round 3 deployed 929107f3):**
- Waiting on:
  - Reto, for the TOS clicks in `cluster-fileserver-move (me695259)` Phase 0
    step 1. He ruled local-compute-12 on 2026-10-22: two shares, real
    owners, root squashed.
  - knowledge-mesh, for its km-8 task set (model pick and the vllm Slice 1 branch).
- Next build: a summarise-only local chain.

## Do next

0. **Claude Code on local serving (me695114)** —
   filed 2026-10-12 from Reto's credits ask: proxy the local-serving node's gpt-oss 120B as
   an Anthropic endpoint for Sonnet-class fleet roles, measure against
   Sonnet on a gripe batch, then decide on a cheap cloud fallback plan.
   Successor: **serving-agent-lane (me695333)** (draft,
   2026-10-22) — answers the proxy question (`scripts/claude-local` +
   shim, no LiteLLM/CCR), splits agent lane vs batch lane, slice 0 is a
   10-gripe pilot with a measured pass rate; ranked here because it is
   the Claude-quota relief Reto asked for and reuses the lit local-serving-node route.

1. **Local share is measurable**: `get(kind='llm', id='/placement')`
   (routed vs landed, per tier and day). `placement_routed` (migration 0179)
   fills only from the round-1 deploy on. Read the number before and after
   each item below. **Baseline, read in prod 2026-10-02 after the round-1
   deploy (567f207f):** 7 days, 0/366,218 calls landed local (0.0%), $338
   billed — small 354,373 calls / $28, medium 11,301 / $96, big 537 /
   $210, frontier 7 / $3.
2. **me695246** — what model runs where, on what
   memory and slots, against what demand, with the competing GPU/container
   work and the planned external-HPC row (Reto 2026-10-02,
   `reto-llm-capacity-1`). Ranked above 3-5 because each of them picks a
   placement this table is the input for: the summariser slice (3), the
   big-model slot (4), embedder load (7), and the GB10 node role split (4). First rows already read
   (decisions log in the item).
   **Cluster re-layout (Reto 2026-10-03 ~21:50Z, via the orchestrator).** He asked
   whether the big Mac should become a 192 GB LLM box, whether another GB10 node
   should serve a medium model, and what a greenfield allocation of all
   machines would look like. Deliverables:
   - an options note in `reviews/local-compute.md`: the greenfield layout plus
     incremental layouts A/B/C, all from measured demand and supply;
   - a `local-compute-17` decide item.

   Estimate: 1 build cycle for the note. Carrying out the chosen layout is
   estimated per layout inside the note.
   **Ruled 2026-10-03 22:13Z (local-compute-17).** Reto: "A is good but we just
   write it down for now, as a plan for later."
   - The plan is recorded in `llm-capacity-plan (me695246)` § "Agreed layout plan, NOT
     scheduled".
   - Nothing in it is built until he reopens it. The local-serving node stays the big-model
     box, so (b) below is off.
   - (c)'s 27B drop is part of A's hardening, so it is off too.
   - Reto 22:18Z confirmed: "continue with the work … But don't reorganize the
     network based on the greenfield gedankenexperiment". There are no
     node-role changes from A/B/D/G. Two pieces continue:
     - (a) the summarise-only chain: lc-14 "promote if the compare passes",
       and it passed;
     - the Docker disk alert: gate hygiene after the 10-03 ENOSPC.

   Superseded by that ruling: the orchestrator note of 22:02Z, which had said
   pilot step 1 proceeds under the 10-02 rulings without waiting for the item:
   - (a) **Summarise-only local-first chain.** `llm.op.<source>` gains a
     `chain` key and `llm_summarize` is registered. Landed with this
     commit.
     - Rung 0 must be `transport: "local"`. A pinned OpenAI-style rung 0
       would send the bare served id to the hosted endpoint.
     - A saturated slot overflows to rung 1, after the breaker and
       admission gates re-check rung 1.
     - After the deploy, write `llm.op.llm_summarize` =
       `{"chain": [{"transport":"local","model":"glm-4.7-flash","placement":"local"},
       {"transport":"openai_compat","model":"z-ai/glm-4.7-flash","placement":"cloud"}]}`.
       Then read `/placement` before and after.
   - (b) **Medium on the local-serving node** once km-8 picks the model.
   - (c) **Big-Mac hardening**, a deploy-role branch to the orchestrator:
     - drop the idle 27B from llama-swap;
     - add a Docker VM disk alert at >85%. ship-gate-ci owns the refusal
       below 10 GB (`scripts/lib/docker-disk.sh`), the cache cap
       (`scripts/reap-test-dbs`) and the idle gate-pair reap
       (`scripts/reap-idle-gates`); the alert is ours. It is a textfile metric from inside the colima VM
       plus a Prometheus rule, because node_exporter on the host cannot see
       the VM's `/var/lib/docker`.
2b. **External HPC, three uses (Reto 2026-10-03 21:50Z: "bump that up in
   priority").** Moved up from Horizon. It is still blocked on access: the
   tunnel key is unregistered and the overlay has no coordinates. Reto ruled
   option 1 in local-compute-3 but has not done it yet. Re-asked in
   `local-compute-16`. The public key is in that item, and the private key
   stays out of the DB store. Reto plans the setup on 2026-10-04; blocked
   until then. **Batch path, 2026-10-05/07:** the Codex-owned branch
   `work/meluxina/bootstrap` (paused handoff td471801, never landed) holds
   `precis.remote` (SSH + Slurm stage/submit/recover/collect with a durable
   intent journal) and authenticated with a vault-held key, so (b) and (c)
   are not blocked on the tunnel key; they are blocked on the unbuilt
   Apptainer image (SIF-1..5 in td471801) and on storage: the project space
   read 97% full by bytes and inodes (about 26k inodes free), so a loose
   Python environment cannot be installed there. Minimal footprint is one
   image per workload, per-job writes on node-local scratch only, stage
   deleted after collect. **Specced 2026-10-21** in
   me695656 § Batch runner (B1 runner gaps, B2
   `hpc_batch` job type on `ssh_node`, B3 collect into records, B4 live
   pilot) and § Apptainer image (I1–I5 = SIF-1..5). B1 (runner gaps) landed
   73334fe8a. Next: B2 (`hpc_batch` job type), then I1 for
   the ML-potential image; the GPAW image waits on the second DGX node completion
   in (b).
   **Storage answer for Reto (2026-10-12, from td471801's 2026-10-05 quota
   read and the twins' image inventory):** the project space is 10,000
   GiB with 9,711 used (289 GiB free) and 1,000,000 inodes with 973,336
   used (26,664 free). Bytes are not the constraint; inodes are, and a
   SIF is one inode. Image estimate, Apptainer SIF (compressed, roughly
   half of the expanded tree): ML-potential (MACE + torch CUDA) ≈ 3 GiB
   (the pilot measured 2.96 GB of wheels, 5.5 GB expanded, cap 3 GiB);
   GPAW + MPI CPU ≈ 1 GiB (our `precis-dft:cpu` image is 1.14 GB);
   catpath/aizynth ≈ 1.2 GiB. Three images ≈ 5–6 GiB resident, stage
   worst case 2× that during upload, results 16 MiB per job: under 15 GiB
   and about 300 inodes total. What to ask the provider for: an inode
   raise (1 M → 2 M) or a cleanup of whatever holds the 973 k inodes
   (not ours to identify from here; the snapshot does not split by user);
   no byte increase is needed, a +100 GiB cushion is optional. Who
   consumed the 9.7 TB is also unknown from the snapshot. A fresh read
   needs the vault-held key on `work/meluxina/bootstrap`. Inodes free
   only on delete (overwrite reuses, nothing is retained-then-collected);
   `scripts/inode-census` is a dependency-free, read-only python3 script
   Reto runs on the login node to see which directories and which
   environments/caches hold the files, by age. The uses:
   - (a) LLM operations: the slullama rung, me695656
     leg 2.
   - (b) DFT relax for chemistry. This is batch Slurm (stage, sbatch, poll,
     fetch), not tunnel-and-serve. It is the fired "second backend" trigger
     (me695656 §From precis-dispatch): extract the
     runner seam from the second DGX node relax, shaped by both cases.
     - Precondition, chemistry's: one GPAW relax must complete in prod on
       the second DGX node first. None has, and the MPI image is still on branch
       `chemistry-dft-mpi-env`.
   - (c) ML-potential relaxes (MACE-MP; GFN-xTB rides the same jobs) for
     hexfold-toolkit's nanobud geometry vetting: many short jobs, so they
     batch per sbatch. Same runner as (b).
3. **Local summarise — shipped** (local-first `llm.op.llm_summarize` chain
   live since 2026-10-11, now rung 0 on the serving node, ~0% fall-through;
   item closed 2026-10-21). It deliberately reverses the 2026-08-15 "do not
   re-apply the local-only SMALL cutover" warning: do not revert it on the
   strength of that note. The drain stall is unexplained.
**Order for putting the big local model to work** (Reto 2026-10-03,
endorsed; sequence and ETA in review item local-compute-13):
(1) finish Slice 0: load above 64 streams, quality on knowledge-mesh's task
set, then pick model and server (4b); (2) Slice 1: a permanent managed
service on the local-serving node, exclusive to it, with its own `resource_slots`
capacity row (`vllm-per-node-serving (me695305)`); (3) local rungs in the tier
ladder with cloud overflow (5; after round 2 carries the placement guard);
(4) the feedback controller holding about 32 in flight, graph maintenance
as filler (6). **Reto confirmed 2026-10-03 (local-compute-15, option 1):**
the server is sized for 64 streams; the controller holds about 32 while
interactive tiers use it and fills to 64 with graph maintenance. First
local target: the medium tier plus graph maintenance; big stays on the
cloud until its own check. The model pick still waits on knowledge-mesh's
task set.

4. **Three GB10 nodes back on duty; Slice 0 picks model + server.** Reto
   2026-10-02 (review item local-compute-4, ruled 21:03Z) reversed the
   2026-08-29 paper-box rule: the local-serving node, the second DGX node and the GPU node (all GB10) split
   into one exclusive big model, one local embeddings and one GPU science
   lanes. Ruled 22:03Z (local-compute-5): **local-serving node big model, second DGX node
   science, GPU node embeddings**. In order:
   a. **me695270 §Host items** — the
      `/mnt/cluster` NFS hang (server: the database host) hits only the Linux GB10 nodes;
      the Macs read it fine. The database host's nfsd is healthy, so the approved
      restart (local-compute-6) stopped at its read-only gate. The leading
      suspect is asymmetric routing: the database host's replies to the GB10 nodes take the
      Tailscale tunnel (MTU 1280) while the GB10 nodes send to the database host directly on
      the LAN (design note §6). Any fix goes to Reto as its own review item.
      Then the GPU node host prep. These are duty prerequisites, not bench prep.
      **Then me695259** — Reto ruled
      (local-compute-7/8/9) that no Mac or GB10 node serves files and that the
      FS fix is a priority now ("it is when it is", no round window).
      - Plan approved with phase 1 revised: no retained DB backups on the
        DB node.
      - Both NAS shares exist and are verified (2026-10-22). Phase 0
        step 3's role changes are built on branch `worktree-nas-roles`;
        everything new is dark until the overlay sets its vars, and the
        cutover is the `cluster_share_on_nas` flag. Next: Reto's overlay
        edits (`deploy/README.md` lists the vars), then Phase 3.
      - The deploy-role changes (`host_local_root`, verified-only local
        dump prune, b2 postgres source, restore_test from the NAS archive)
        are on main, not deployed. Paths are unchanged at the overlay
        defaults. `pg_backup_local_keep_verified_only` is now on by
        default (gr750240, Reto 2026-11-22: "we just want them on the
        nas"). The three pre-ship review findings are closed. drill_pull
        gained `ls-archives` / `get-archive` for the NAS archives. A
        same-day re-run replaces the day's archive only by renaming a
        verified temp file, so a failure keeps both the old archive and
        the new local dump. B2 is left as is and stays off: what its
        default and NAS sources would do is written down in
        `docs/runbooks/prod-db-backup-and-timezone.md`. The database host
        still runs the 2026-10-22 script, so `11-backups.yml` must be
        applied there (Reto).
      - The database host nfsd restart (local-compute-6) stays held.
   b. **me695305 Slice 0** — gpt-oss 120B vs
      Nemotron 3 Super NVFP4, each on vLLM and SGLang, at 1/8/32 streams on
      one box (spec in its decisions log). **Runs on the local-serving node now, from local
      NVMe, independent of the NFS move** (Reto 2026-10-02,
      local-compute-9: "why is local llm gated on filesystem stuff?"). It
      never needed the share. The gate came from sequencing: the bench was
      on the GPU node, and the GPU node's host-prep list put "unhang the NFS mount"
      first for the eval-run-spine. The local-serving node is the box the model will
      serve on anyway. The local-serving node's docker has the GPU (local-compute-11),
      both weight sets and the vLLM image are on local disk.
      - **vLLM × Nemotron done 2026-10-03:** 14 / 56 / 108 / 142 out tok/s
        at 1 / 8 / 32 / 64 streams; 3.5 tok/s per stream at 32; KV 50% at
        64 (table in the item).
      - **vLLM × gpt-oss done 2026-10-03:** 32 / 144 / 290 / 400 out
        tok/s at 1 / 8 / 32 / 64; 9.6 tok/s per stream at 32; KV 20% at
        64. About 2.8× Nemotron throughout. Needs the harmony vocab staged
        offline (item has the recipe). Above 64: ceiling about 450 out
        tok/s (443 at 192, 450 at 256); the knee is at 64. SGLang arm
        running (Docker Hub reachable from the local-serving node 2026-10-03). Next: the quality
        check on knowledge-mesh's task set (km-8 taxonomy first; Reto
        2026-10-03, co-owned with knowledge-mesh). Spec:
        me693504 slice 0; its categorise task IS
        this check, run once for both threads. Open: the bench server is
        loopback-only, so the eval needs a serving window where
        `llm_eval` can reach the local-serving node (a LAN bind plus a `resource_slots`
        row for the window, or run the harness on the local-serving node). Ping
        knowledge-mesh when the local-serving node serves gpt-oss. When the server is
        picked, a review item answers Reto's "how many channels"
        (ceiling, setpoint, KV headroom).
      - **SGLang done 2026-10-03; server picked: vLLM.** gpt-oss on SGLang
        gives 198 tok/s at 32 streams against vLLM's 290, and fills its KV
        pool at 64. Nemotron on SGLang stalls at 11 running requests.
        Channels ruled (local-compute-15): server limit 64, controller
        about 32. The model pick waits on the quality check.
      - **Slice 1 role built, not deployed:** branch
        `worktree-agent-aad7be76ec69cd553` (role `vllm`, playbook
        `49-vllm.yml`, model as a variable) is with the orchestrator, held
        until the model pick. It is untested on a host.
      It picks the model 3 may run on, and unblocks 5 and 6. Also **gr695328** (moved here 2026-10-01).
   c. **me695270** — nvidia docker runtime in a role,
      plus scheduled OS/driver updates for all three GB10 nodes inside the round
      deploy window (Reto's ruling 4).
   d. **me695280** — Reto ruled the split
      2026-10-02 (local-compute-5, option 1): local-serving node big model, second DGX node
      science, GPU node embeddings. The GPU node's role is a fleet LAN embedder that
      replaces the per-node loopback copies, in a new `embedder` group, NOT
      `inference` (which would bring the worker/watch/dft plays with it).
      All machines, the file server included, are in
      `llm-capacity-plan (me695246)`. Ad-hoc heavy compute goes to the GPU node at half
      its cores, never the agent host (ruled, local-compute-7).
5. **me695247** — unblocked (Reto 2026-10-21):
   small chain goes local gpt-oss now, medium stays Claude pending a per-op
   trial; the remainder waits on the maintenance queue and sensitivity gate.
6. **me695298** — one allocator per box
   (absorbed `llm-dispatch-feedback-controller.md` 2026-10-23): class
   lanes — user first (up to 4), classify and the gardener floored at 2,
   the gardener soaking every idle slot as a pull generator (Reto
   2026-10-23) — over a live capacity the controller moves on the box's
   pressure (SGLang metrics + host swap; class-aware back-off, Reto
   2026-10-23). S0 (metrics scrape + `local-serving-pressure` alert) and
   S1 (lanes over the static 32) ship first and independently; S3 (the
   controller) after S0. This is the path that puts the local-serving node to work (Reto
   2026-10-03); without S1 the first background flood takes every local-serving-node
   slot from a live session.
6b. **cluster-scheduling (me695459) Pillar 3b + job-scheduling-fairness (me691338)
   matrix/deficit** — footprint rows first (gr595536), then cap
   (gr595537), stamps (gr595539), fit-then-deficit pull (gr595541,
   gr595542), memory-kill policy (gr595538). From the 2026-11-08 session.
7. **llm-keyword-route — shipped** (8861517f5): ordered (keyword|regex →
   model|tier|chain) rules at the `route()` seam (`utils/llm/keyword_route.py`
   + `llm_keyword_routes`, migration 0237), probe-gated fallback to normal
   routing, edit surface `/llm/rules` + `/api/llm/keyword-route` preview.
8. **Embedder capacity — decided** (Reto 2026-10-02, td461158; item closed
   2026-10-21): this thread holds aggregate embedder capacity, owned by the
   embedder service (`src/precis/embedder_service.py`); host-level admission
   and a shared vector cache declined. The N-client load test rides with 5
   (`local-rungs-small-medium (me695247)`); the capacity plan (2) carries the rows.

## Horizon

1. **me693885** slice 5 — the idle-filler workload
   (absorbed graph-maintenance-queue 2026-10-21); supersedes
   me695459's tear-down clause. Ranked in
   knowledge-mesh; waits on local capacity existing (1-4).
2. **gr695234** — precondition for anything
   proprietary going local at all.
3. **me695656** §From precis-dispatch — the
   compute-runner seam extraction (fired trigger) and its open GPAW risks;
   first consumer is the chemistry thread (DFT relax).
4. **me695186**
5. **me695316** — needed before a local judge is
   trusted.
6. **me695305 Slices 3–4** (the metrics scrape is
   shared with llm-lane-scheduler S0; the retraction health check),
   **gr695276** — Slices 0–2 shipped (SGLang on
   the local-serving node); per-node model choice against a measured ceiling.
7. **gr695342** — venv hygiene on the GB10 nodes
   (gb10-provisioning moved up into Do-next 4c).
8. *(moved up to Do-next 2b on 2026-10-03.)* On Reto's "done" for the tunnel
   key, verify the tunnel and the login-node daemon-reaping risk. Git
   history keeps the host:port from 04004d7aa (no rewrite, Reto).
   **Tuned open-weight models for precis operations** (Reto 2026-10-03, relayed
   by nanobuds-paper). The plan, in order:
   1. Eval each operation from `llm_call_log` with `precis llm eval`.
   2. Distill the extraction-type operations.
   3. Keep the judgment operations (claim fidelity, polarity) on Claude.
   4. Geometry and mesh operations: the model picks, a checker scores, and
      the model learns by RL against that score.

   Waiting on nanobuds-paper's Perplexity report on candidate models. It
   feeds the cluster re-layout (Do-next 2).
9. **me695348** — owned by serving-programme; consumed
   here (seam below).
10. **gr690614**
11. **gr695291**
12. **The capacity-idle monitor — residuals** — ("is the fleet working or
    idle"): roadmap pillar 3 says it is missing; measurement only, owned
    here (Ruled 2026-10-01, `INDEX.md`); the gardener idle filler and
    `llm-lane-scheduler (me695298)`'s capacity controller consume it.
    Half shipped: `get(kind='job', id='/throughput')` reports claims and
    outcomes per host/process plus queue depth by executor. Still open: GPU
    busy fraction and queue depth per tier in `host_heartbeat_log`, and the
    `precis stats --utilization` row.
13. **gr695308** — idea (Reto 2026-10-04); last
    because it needs the standing local-serving-node server and has no quality number.
14. **Context planner for batch jobs** (parked, 2026-11-08): a small agent
    plans the fisheye queries a task needs, freezes the bundle with a
    timestamp and handle set, submits it as a half-price off-peak batch
    job; accept only if no handle's `updated_at` is after the bundle
    timestamp; over-fetch and track missing-context vs extra shipped.
    Instance three of the generic loop in `cluster-scheduling (me695459)` Pillar
    3b. Lowest priority, cost saving only.

## Parked

- (none)

## No action needed

- (none yet)

## Seam

`serving-programme` keeps the MCP serve ceiling (py-spy, the multi-process
balancer), the load-test harness and the eval-run-spine; this thread owns
local model serving and what it does. The eval-run-spine's items 4 and 9
wait on the GPU node prerequisites ranked in Do-next 4.
