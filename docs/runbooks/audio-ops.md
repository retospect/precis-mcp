# Audio narration ops (draft → mp3, daily casts)

**When.** You're operating the narration pipeline itself — running a
one-off `precis draft audio` export, diagnosing why a daily cast didn't
publish, or touching the `cast_audio` service config. Agent-facing voice
score / pronunciation-lexicon usage lives in
`get {"path": "skill/get", "id": "precis-audio-help"}`; this is the host-operator
half.

## Narrate a draft on the CLI

    precis draft audio <slug|id> [--voice af_heart] [--lang en-us]
                                 [--speed 1.0] [--max-segments N] [--publish]

Runs on a host with the `[tts]` extra + Kokoro model files + ffmpeg — the
gateway, the agent host, which is the only host advertising `tts` in
`resource_slots` since the GPU node went off cluster duty (2026-08-29).
`--publish` drops the episode on the private
podcast feed (`precis podcast add` / `/podcast/feed.xml`). `--max-segments`
previews a long draft. `speakable()` strips handles/citations/markdown for
the ear; math speaks through the `math_speech` mode (default `brief`, a
pure-Python heuristic — `^2` → "squared", `\frac{a}{b}` → "a over b",
greek + operators + accents; `full` says the structure verbosely; `skip`
keeps the old "equation" cue / drops inline math). A per-equation author
override rides the pronunciation lexicon: key an entry by the raw TeX
(`"e^{-E/RT}": "the Arrhenius factor"` in the personal lexicon file or the
draft's `meta.pronunciation`) and it wins over the heuristic. The
accessibility grade (MathSpeak/ClearSpeak via the Speech Rule Engine over
MathML) is deferred until a math-heavy draft is actually cast.

Cast drafts are ephemeral: their paragraphs are stamped `meta.no_index`
(search excludes the paragraphs and the embedding worker skips them) and the `retention` worker pass
soft-retires a cast draft 14 days after creation — the published mp3 lives
on the podcast feed, not in the row.

## Automatic producers

Drafts aren't the only thing that narrates. The **news briefing** used to
publish its own daily episode via a `briefing_audio` worker pass — now
**retired** (`PRECIS_BRIEFING_AUDIO_ENABLED=0`, avoids double-publishing): the
news wire is instead folded into the morning `reading` cast at narration time
(see below), so one combined episode ships. Non-draft producers reuse
`export.audio.synthesize_text` (the shared stitch loop); copy the
`briefing_audio` pass to wire the next one.

## Daily casts — morning brief + evening nidra

Two standing **casts** publish daily, each a `draft` composed then narrated
through the same path — two voice profiles over one spine:

- **`reading`** — the morning situational-awareness brief (voice `bm_george`,
  ~20 min). Producer `reading.briefing_cast.build_reading_briefing` unions
  lanes: overnight system activity, cluster status (the health read's amber
  lines), recall (Anki leeches + new concepts), reading (where you left
  off), and the closing quest report. The word budget splits across the
  live lanes (∝ material, a floor per lane, ONE re-prompt under 80% of
  budget) — the nidra walk's segmented pattern — because a single compose
  ask drifted to ~13 min against this target. The news wire is no longer a
  compose lane — `cast_audio` prepends the full `briefing-<date>` wire
  (read in the brief's own voice) ahead of the personal brief at narration
  time (below), and logs the rendered news/brief minutes separately against
  the brief-only target so drift stays visible.
- **`nidra`** — the evening concept-graph meditation (voice `af_nicole`, ~45 min).
  Producer `reading.meditation.build_meditation`, a segmented long-form walk.

Both casts **link their draft back to the sources they drew on** (a cast names
its sources but reads no URL aloud, so the link is the durable pointer): the
`reading` brief links papers/findings `cites` and drafts/quests `related-to`;
the `nidra` walk links each walked concept `related-to`. So `links_for` on the
cast draft reopens what it mentioned.

Both compose with a **capable model** (`claude-sonnet-5`, pinned — prose
composition, quota-resilient vs the FRONTIER Opus default) and persist a standalone dated
`draft` marked `meta.cast` (+ `meta.voice`), **filed under a Drive folder** ("Morning
brief" / "Evening meditation") so the text shows up in `/drive` — the Drive row also
links the published mp3 + compiled PDF. **TTS is a separate downstream step:**
the `cast_audio` pass on the Darwin gateway (its `service_config` row —
`precis service prio <gpu-node> cast_audio <n>` / `/categorizers` — plus
`PRECIS_TTS_IMAGE`) narrates any un-narrated cast draft via
`render_narration` → `render_episode` →
the feed (`source="brief"` / `"meditation"`), idempotent on `meta.audio_episode_id`.
On the Linux worker and Darwin gateway, Docker owns the detached container
after launch. The TTS role grants the Linux worker account Docker access.
The container name identifies the episode and its label records the image
and narration payload. A retry waits for the existing container to exit
and reuses its audio only when the label and staged inputs match. If the
lead-in changes, the worker stages it after the earlier container exits.
The worker checks the container exit status before collecting audio and
allows one re-render for missing output within the 30-minute deadline.
That deadline binds the launch — an adopting retry enforces the original
container's clock (`StartedAt` + 30 min), and each render call first reaps
other episodes' containers that outlived their launch deadline with no
caller left to stop them, plus their scratch dirs under
`PRECIS_TTS_SCRATCH` (the abandoned case: the worker restarted and the
draft aged out of selection mid-render).

Other container runtimes on a systemd host can detach into a transient
scope (`precis-tts-<episode>`). The renderer probes scope launch and
reports an error if authorization fails. Set `PRECIS_TTS_DETACH=0` to
run synchronously for troubleshooting. The scope
runs the container through a small shell wrapper that records the exit code
in `<scratch>/<unit>/exit.rc`; completion means the scope *exited* (the
output file appearing alone never counts, the encoder may still be writing).
The next attempt adopts a still-running scope and waits for it — on the
*original* launch's deadline, read off `<scratch>/<unit>/launch.ts`, and
the wrapper's own `timeout` kill-switch (deadline + 5 min) dies even if no
caller ever returns — and **reuses** a render that finished while the worker was down
(scope gone, `exit.rc` = 0, non-empty product, identical staged payload) —
no wipe, no re-render. Only a failed, foreign or missing product is cleared
and re-rendered, once. Staging is per render identity
under `PRECIS_TTS_SCRATCH` (`<scratch>/<unit>/{in,out,render.log,exit.rc,launch.ts}`).
For `reading`, narration first **prepends today's full `briefing-<date>` news
wire** (`cast_audio._news_lead_in`, read in the brief's own voice `bm_george`)
ahead of the personal brief, so the two publish as **one combined**
`morning_brief_<date>` episode.
The published mp3 and the on-demand PDF share a human stem — `morning_brief_<date>`
/ `evening_meditation_<date>` — not the internal `cast-*` slug. Compose runs
as the `reading_brief` / `meditation` **`claude_inproc`** job_types on a daily
recurring (`meta.schedule` set) watch — on the agent host, where the litellm proxy
serving `claude-opus` lives (same host as the news briefing); the compose and
the narration never block each other. A quota-paused compose doesn't die: both
ops opt into `quota_fallback`, which drops the subscription rung for the chain's
next non-subscription rung (recorded as `features.quota_fallback` on the
route-log row), bounded per op per UTC day by
`PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD` ($5 default — at cap the pause stands).

    precis cast run reading            # compose today's morning-brief draft now
    precis cast run nidra --publish    # compose + narrate + publish (on the gateway)
    precis cast schedule --now         # install the daily watches + cast both now

## Consume over the tailnet

Subscribe **on-device** over Tailscale — Apple Podcasts *Add a Show by URL* or
Downcast → the feed URL. Server-mediated apps (Overcast / Pocket Casts) can't
reach a tailnet feed.
