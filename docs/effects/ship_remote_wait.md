# When a remote land can proceed

`scripts/ship::remote_gate_wait` polls the check.yml run for the pushed SHA.
`scripts/ship-wait::_run_verdict` accepts a completed, successful run. It
can also accept GREEN while the soak is queued, running or red, using the
release worker's rule in `src/precis/plans/ci_gate.py::gate_legs_green`.
A non-skipped `soak (PY, K)` shard proves GitHub passed the full gate-fast
matrix. The listing must show one successful `plan`, one successful `lint`
and successful `gate-fast (PY, K)` shards numbered 1 through N without
gaps or duplicates for each Python version. Every listed job outside
the soak shards and `verdict-soak` must be completed with a conclusion of
success, skipped or neutral, subject to the stricter checks above.
FULL, docs-only and other soakless runs need a successful run conclusion.

`scripts/ship` clears the worktree's previous `.ship-sha` before gating.
After a successful land (including a tree already identical to main),
it writes the gated main commit, `GATED_SHA`, to `.ship-sha` only when
the SHA is set, the land is neither quick nor docs-only, the gate was full
or remote (remote qualifies even with `--impacted`), and the land was
neither an ungated forward merge nor red-carried. It then advances
`origin/gated` to that SHA only if the pointer helper is present, pointers
are enabled, main acquires publication under the round lock and the
fast-forward push succeeds. Both can happen while the soak runs or after
a soak-only failure.

A failed plan, lint, failed-first, test-linux, test-docs or gate-fast job
reports RED immediately. The red-carried check requires all listed jobs
to have concluded and proof that the base already fails the same tests.
A cancellation without a proven green gate gets up to two in-place reruns.
