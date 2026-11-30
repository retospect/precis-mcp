# shellcheck shell=bash
# bash 3.2 floor (stock macOS): no declare -A, mapfile, ${x,,}, &>, |&, coproc, globstar — tests/test_bash32_gotchas.py
# scripts/lib/gate-slot.sh — N-slot admission semaphore for heavyweight gate
# containers (gr202193). Sourced by scripts/test and scripts/ship.
#
# Why: every worktree's gate/test run is a heavyweight container on ONE shared
# Docker VM — OrbStack on this host, 93.2 GiB / 8 CPUs on a 128 GiB box
# (measured 2026-10-21). The cap was set at 2 for the ~8 GB Docker Desktop VM
# (gr202193): with 4+ sibling sessions gating at once the VM OOM-killed
# containers at random (exit 137, silent pytest death mid-run, mypy SIGKILL
# at container-creation) — never a real failure, pure capacity. Capping
# concurrent gates fleet-wide turns that churn into a short queue. A gate now
# peaks ~4.5 GiB and 180-470% CPU (baseline containers ~9 GiB), so the cap is
# derived from the VM's memory minus a baseline reserve, bounded by half its
# cores — gate_slot_default below; the flat 3 it replaces was the same sizing
# done once by hand (gr514466). The
# remaining OOM risk (one runaway run) is bounded per-container: the gate and
# dev-run services carry a 24 GiB mem_limit in docker/dev/compose.yaml, so a
# runaway OOMs alone (exit 137) and its siblings are untouched; callers name
# that kill via gate_oom_note below.
#
# Mechanics mirror the ship lock (scripts/ship §3): all worktrees share one
# .git, so mkdir-mutexes on the git common dir are host-global; macOS has no
# flock(1), so atomic mkdir is the lock. This is the counting variant — N
# slot dirs, take any one. Reclaim of an abandoned slot is the shared rule in
# lock-holder.sh: on this host the holder pid decides (dead → steal at once,
# alive → wait however long its gate runs), and the 45-minute timer applies
# only where the pid cannot decide — a foreign host's slot, or a holder file
# that was never written. The timer used to fire on live local holders too,
# which let a third gate into a 2-slot semaphore and caused the very OOM
# churn this guard exists to stop. gate_slot_release is ownership-
# checked (holder pid == $$) before it rm -rf's, same fix as the ship lock
# (gr202363) — otherwise a release firing after a sibling steals our slot
# (>45-min hold, or a late EXIT trap) deletes THEIR fresh slot instead.
#
# gr742453: the slot dirs, the queue and the stats file live in ONE
# subdirectory of the base dir — <base>/precis-gate/ — never loose in the
# git common dir itself. The common dir also holds precis-hub.git (attempt
# refs, the pre-receive hook) and the host checkout's own refs, and a
# sandboxed session (a Codex review lane's --add-dir grant) may write the
# gate dir alone; loose entries would hand it the hub. Rollout: a checkout
# still running the old script keeps its entries loose in the base dir, so
# the compat reads below keep counting them (queue rank, cap, ETA) until
# they drain — old and new on one host must not split one semaphore into
# two.
#
# PRECIS_GATE_SLOT_ROOT moves the base out of this tree's git common dir
# into the directory it names (which must exist). A factory attempt is a
# standalone clone whose common dir is its own .git, so without it the
# clone would count against a one-folder semaphore; the engine points every
# attempt at the host checkout's git common dir, the same place humans'
# worktrees use, and all of them share one semaphore. Unset or empty, the
# common dir is used exactly as before.
#
# PRECIS_GATE_SLOTS overrides the cap; unset, gate_slot_default derives it
# from the VM the containers run on (gr514466 — the flat 3 starved small runs
# behind ~25 sharing agents). Callers must arrange `gate_slot_release` on
# EXIT (idempotent) and around early returns.
#
# Fairness (gr294498): the slot grab used to be a plain unfair spin-race —
# every waiter re-scanned all slots and `mkdir`'d on each 3s wake-up with no
# arrival order, so a slot freed mid-run went to whichever sibling's `mkdir`
# happened to land first, not to the longest-waiting job. Under sustained
# sibling churn (~8+ worktrees gating) a small 2-file run could lose the race
# for ~45 min straight, only winning once the forced-steal timer fired. Each
# waiter now drops an arrival ticket in a shared queue dir and only enters the
# mkdir race while it is among the oldest PRECIS_GATE_SLOTS outstanding tickets
# — mkdir stays the atomic gate (correctness), the ticket order just decides
# who is allowed to try (fairness). Tickets self-clean: on this host a ticket
# whose pid is dead is pruned at once, and any ticket (foreign host, or a
# waiter -9'd before its trap ran) is reclaimed on the same 45-min age timer as
# the slots themselves, so a leaked ticket can never wedge the queue.

GATE_SLOT_DIR=""
GATE_SLOT_TICKET=""
# gr742453: GATE_SLOT_COMMON is the gate STATE dir (<base>/precis-gate) and
# every entry lives under it. <base> is the git common dir or
# PRECIS_GATE_SLOT_ROOT; gate_slot_acquire keeps it local, for the legacy
# compat reads.
GATE_SLOT_COMMON=""

# shellcheck source=scripts/lib/lock-holder.sh
source "${BASH_SOURCE[0]%/*}/lock-holder.sh"

# mtime probe for the age display and the hold-time stats. GNU must come
# first: on Linux `stat -f %m <dir>` prints the whole FILESYSTEM dump for
# <dir> to stdout and only then fails on the '%m' arg (rc 1), so a
# BSD-first `a || b` captures dump+answer together and nothing numeric
# survives. BSD stat errors on `-c` with clean stdout, so this order is
# portable both ways.
_gate_mtime() { # <dir> -> epoch seconds, or nothing
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null
}

# Age of a lock dir from its mtime, for the waiting message (gr513773).
_gate_dir_age() { # <dir> -> "45s" | "12m" | "3h" | "?"
    local mt now s
    mt="$(_gate_mtime "$1")"
    [[ "$mt" =~ ^[0-9]+$ ]] || { printf '?'; return; }
    now="$(date +%s)"
    s=$((now - mt))
    if ((s < 120)); then
        printf '%ss' "$s"
    elif ((s < 7200)); then
        printf '%sm' "$((s / 60))"
    else
        printf '%sh' "$((s / 3600))"
    fi
}

# One line per slot for the waiting message (gr513773): free, or who holds it
# — the holder file's leading path (the worktree root scripts/test|ship ran
# from, so its basename is the tree/agent name), the holder pid and host, how
# long it has been held, and whether that pid is still alive on this host.
# A waiter can then tell a genuinely running gate from a leaked slot before
# the pid-dead steal notices it. gr742453: the new rack lives under
# <base>/precis-gate; pre-move (legacy) dirs loose in <base> are listed too,
# tagged "(legacy)", while an old-script holder still runs.
_gate_slot_holders() { # <base> <slots>
    local base="$1" slots="$2" i d
    for ((i = 0; i < slots; i++)); do
        d="${base}/precis-gate/precis-gate-slot-${i}.lock.d"
        if [[ ! -d "$d" ]]; then
            printf '  gate slot %s: free\n' "$i" >&2
            continue
        fi
        _gate_slot_holder_line "$i" "" "$d"
    done
    for ((i = 0; i < slots; i++)); do
        d="${base}/precis-gate-slot-${i}.lock.d"
        [[ -d "$d" ]] || continue
        _gate_slot_holder_line "$i" " (legacy)" "$d"
    done
}

_gate_slot_holder_line() { # <index> <tag> <dir>
    local i="$1" tag="$2" d="$3" holder tree pid host age state
    pid="$(lock_holder_pid "$d")"
    host="$(lock_holder_host "$d")"
    age="$(_gate_dir_age "$d")"
    if [[ -z "$pid" ]]; then
        printf '  gate slot %s%s: held %s — no usable holder file\n' "$i" "$tag" "$age" >&2
        return
    fi
    holder="$(cat "$d/holder" 2>/dev/null || true)"
    tree="${holder%% pid=*}"
    tree="${tree##*/}"
    state="dead"
    lock_pid_alive "$pid" && state="alive"
    printf '  gate slot %s%s: held %s by %s (pid %s on %s, %s)\n' \
        "$i" "$tag" "$age" "${tree:-?}" "$pid" "${host:-?}" "$state" >&2
}

# Drop waiter tickets whose owner is gone: a dead pid on THIS host (authoritative
# — steal at once), or any ticket past the age timer (a foreign host we can't
# probe, or a local waiter killed before its EXIT trap removed its ticket).
# Ticket name is <epoch>-<pid>-<host>; host may contain dashes, so parse left to
# right rather than trimming from the right.
# The default cap (gr514466), sized on the Docker VM's own totals — that's
# the pool the gate containers share, and on this host it is much smaller
# than the host's (OrbStack: 47 GiB / 12 CPUs against 192 GiB). `docker info`
# reports VM totals on every runtime; the host probes (sysctl on macOS,
# /proc/meminfo + nproc on Linux) are only the no-daemon fallback. Sizing:
# a run peaks ~4.5 GiB against a 16 GiB reserve for the baseline containers,
# CPU-capped at half the VM's cores; never below 1. Every probe is a command
# call so tests can stub them as shell functions.
_gate_slot_capacity() { # prints "<mem_bytes> <ncpu>"
    local out kb
    if out="$(docker info --format '{{.MemTotal}} {{.NCPU}}' 2>/dev/null)" \
        && [[ "$out" =~ ^[0-9]+\ [0-9]+$ ]]; then
        printf '%s\n' "$out"
        return 0
    fi
    if [[ "$(uname -s)" == "Darwin" ]]; then
        printf '%s %s\n' \
            "$(sysctl -n hw.memsize 2>/dev/null || echo 0)" \
            "$(sysctl -n hw.ncpu 2>/dev/null || echo 0)"
    else
        kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
        printf '%s %s\n' "$((kb * 1024))" "$(nproc 2>/dev/null || echo 0)"
    fi
}

gate_slot_default() { # the derived default cap
    local mem=0 ncpu=0 mem_slots cpu_slots slots
    read -r mem ncpu <<<"$(_gate_slot_capacity)"
    [[ "$mem" =~ ^[0-9]+$ ]] || mem=0
    [[ "$ncpu" =~ ^[0-9]+$ ]] || ncpu=0
    mem_slots=$(( (mem - 17179869184) / 4831838208 )) # (mem - 16 GiB) / 4.5 GiB
    cpu_slots=$((ncpu / 2))
    slots=$((mem_slots < cpu_slots ? mem_slots : cpu_slots))
    ((slots < 1)) && slots=1
    printf '%s\n' "$slots"
}

# Hold-time history for the wait banner's rough ETA (gr515328): each release
# appends its hold seconds to <base>/precis-gate/precis-gate-stats, one
# integer per line, trimmed to the last 50 — enough for a median that tracks
# the fleet's current gate cost instead of last quarter's. gr742453: the
# pre-move file (<base>/precis-gate-stats) feeds the median too until the new
# file accumulates history.
GATE_STATS_FILE() { printf '%s\n' "${GATE_SLOT_COMMON}/precis-gate-stats"; }

_gate_stats_record() { # <hold seconds> — best effort, never fails the run
    local f
    [[ -n "${GATE_SLOT_COMMON:-}" && "${1:-}" =~ ^[0-9]+$ ]] || return 0
    f="$(GATE_STATS_FILE)"
    { printf '%s\n' "$1" >>"$f"; } 2>/dev/null || return 0
    # Bound the file: past 100 lines keep the freshest 50.
    if [[ "$(wc -l <"$f" 2>/dev/null || echo 0)" -gt 100 ]]; then
        tail -n 50 "$f" >"${f}.tmp" 2>/dev/null && mv "${f}.tmp" "$f" 2>/dev/null || true
    fi
    return 0
}

_gate_stats_median() { # <file>... -> median hold seconds, or nothing
    cat "$@" 2>/dev/null | sort -n | awk '{a[NR]=$1} END { if (NR >= 3) print a[int((NR+1)/2)] }'
}

_gate_fmt_secs() { # <s> -> "45s" | "12m" | "3h" — same buckets as _gate_dir_age
    local s="$1"
    if ((s < 120)); then
        printf '%ss' "$s"
    elif ((s < 7200)); then
        printf '%sm' "$((s / 60))"
    else
        printf '%sh' "$((s / 3600))"
    fi
}

# One "median recent hold ~Ym, a slot frees ~every Zm" suffix for the wait
# banner, or "" when there is no history yet. Zm is median/slots: with S
# slots each running a median-length gate, a slot frees about that often —
# coarse, and labelled rough rather than a promise. gr742453: reads the
# pre-move stats file too while the rollout drains it.
_gate_eta_hint() { # <base> <slots>
    local med
    med="$(_gate_stats_median "${1}/precis-gate/precis-gate-stats" "${1}/precis-gate-stats")"
    [[ -n "${med:-}" ]] || return 0
    printf 'median recent hold ~%s, a slot frees ~every %s' \
        "$(_gate_fmt_secs "$med")" "$(_gate_fmt_secs $((med / $2)))"
}

# gr567623: the queue ticket and every slot lock live in the shared git
# common dir (or PRECIS_GATE_SLOT_ROOT). A sandbox that denies writes there
# used to degrade silently —
# `mkdir -p`/`touch`/`mkdir` all failed under `|| true`, the waiter fell back
# to "always eligible", every slot mkdir failed identically, and the run
# spun at "position 1 of 0, all slots free" until someone killed it. Access
# failures now refuse immediately (rc 2) naming the path, the operation and
# the permission needed; only genuine contention reaches the wait loop.
_gate_access_fail() { # <operation> <path> <detail>
    echo "gate slot: cannot $1 — $2${3:+: $3}" >&2
    echo "gate slot: needs write access to ${GATE_SLOT_COMMON:-<git-common or PRECIS_GATE_SLOT_ROOT>/precis-gate} — the queue ticket and slot locks live there; allow writes under it and re-run" >&2
}

_gate_queue_prune() { # <qdir> <max_age_min>
    local qdir="$1" max="$2" t base rest pid host me
    me="$(lock_holder_hostname)"
    for t in "$qdir"/*; do
        [[ -e "$t" ]] || continue
        base="${t##*/}"
        rest="${base#*-}"   # <pid>-<host>
        pid="${rest%%-*}"   # <pid>
        host="${rest#*-}"   # <host> (may contain dashes)
        if [[ "$host" == "$me" && "$pid" =~ ^[0-9]+$ ]]; then
            kill -0 "$pid" 2>/dev/null && continue
            rm -f "$t" 2>/dev/null || true
        elif _lock_older_than "$t" "$max"; then
            rm -f "$t" 2>/dev/null || true
        fi
    done
}

# gr742453 rollout: a checkout still running the pre-move script keeps its
# slot dirs loose in the base dir, and they occupy the SAME cap — counting
# only the new rack would run a gate beside every old-script gate and
# re-create the OOM churn (gr202193). A reclaimable legacy dir (dead pid
# here, or aged out) no longer counts: the old script's own reaper clears
# it, and a stale dir must not shrink our cap forever. Legacy slots are
# READ ONLY here — this script never creates, steals or removes one; the
# old-script waiter scanning the base dir keeps owning its lifecycle.
_gate_legacy_held() { # <base> <slots> -> count of live legacy slots
    local base="$1" slots="$2" i d n=0
    for ((i = 0; i < slots; i++)); do
        d="${base}/precis-gate-slot-${i}.lock.d"
        [[ -d "$d" ]] || continue
        [[ -z "$(lock_holder_reclaim_reason "$d" 45)" ]] && n=$((n + 1))
    done
    printf '%s\n' "$n"
}

# Prints the host checkout root and returns 0 when this tree is a factory
# attempt clone: a standalone clone (its .git is a directory) at
# <host>/.claude/worktrees/slice-td<N>[-land]-j<M>. Returns 1 for any other
# tree (primary checkout, linked worktree, clone elsewhere). Prints an empty
# root when the path has nothing before /.claude/worktrees.
_gate_slot_attempt_host() { # -> host root on stdout
    local top base parent
    top="$(git rev-parse --show-toplevel 2>/dev/null)" || return 1
    [[ -d "$top/.git" ]] || return 1
    base="${top##*/}"
    [[ "$base" =~ ^slice-td[0-9]+(-land)?-j[0-9]+$ ]] || return 1
    parent="${top%/*}"
    [[ "$parent" == */.claude/worktrees ]] || return 1
    printf '%s\n' "${parent%/.claude/worktrees}"
}

# Where the semaphore's BASE lives: PRECIS_GATE_SLOT_ROOT when set, else this
# tree's git common dir. Every entry lives under <base>/precis-gate/
# (gr742453, see the header). A set-but-missing root is a refusal (rc 1,
# message on stderr), never a quiet fallback: a clone that fell back to its
# own .git would run outside the shared semaphore and defeat the cap. The
# same goes for an attempt clone run without the override: it derives its
# host checkout's common dir from its own path, or refuses when it cannot.
_gate_slot_root() { # -> path on stdout
    local host common
    if [[ -n "${PRECIS_GATE_SLOT_ROOT:-}" ]]; then
        if [[ ! -d "$PRECIS_GATE_SLOT_ROOT" ]]; then
            echo "gate slot: PRECIS_GATE_SLOT_ROOT=${PRECIS_GATE_SLOT_ROOT} is not an existing directory — create it or unset the variable" >&2
            return 1
        fi
        printf '%s\n' "$PRECIS_GATE_SLOT_ROOT"
        return 0
    fi
    if host="$(_gate_slot_attempt_host)"; then
        if [[ -n "$host" && -e "$host/.git" ]] \
            && common="$(git -C "$host" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
            && [[ -d "$common" ]]; then
            printf '%s\n' "$common"
            return 0
        fi
        echo "gate slot: this is an attempt clone and its host checkout's git dir cannot be derived from its path (host root '${host}') — set PRECIS_GATE_SLOT_ROOT to the host's git common dir" >&2
        return 1
    fi
    git rev-parse --git-common-dir
}

gate_slot_acquire() {
    local slots="${PRECIS_GATE_SLOTS:-$(gate_slot_default)}"
    local base i d holder reason host name my_rank depth other seen_self
    local waited=0 last_rank=-1 last_announce=0
    # Bounded wait (gr515704): the queue is fair but unbounded in time — a
    # builder once sat 40+ min at position 1 of 5 behind three sibling gates.
    # PRECIS_GATE_WAIT_MAX_S caps the wait (default 1800 s, 0 = the old
    # unbounded wait); on expiry the acquire refuses with the holder dump
    # instead of quietly queueing forever.
    local wait_cap="${PRECIS_GATE_WAIT_MAX_S:-1800}"
    local wait_start=$SECONDS
    base="$(_gate_slot_root)" || return 2
    # gr742453: every entry lives under <base>/precis-gate/ (header), so a
    # sandbox granted that one directory can take slots and touch nothing
    # else in the git common dir.
    GATE_SLOT_COMMON="${base}/precis-gate"
    host="$(lock_holder_hostname)"
    local qdir="${GATE_SLOT_COMMON}/precis-gate-queue.d"
    local legacy_qdir="${base}/precis-gate-queue.d"
    local _gerr _access_misses=0 _slot_present _legacy_held=0 _new_held=0
    # Registration is the first write the semaphore needs; when the gate dir
    # refuses it the wait below can never succeed, so refuse now instead of
    # spinning (gr567623). mkdir -p also creates the gr742453 subdirectory.
    if ! _gerr="$(mkdir -p "$qdir" 2>&1)"; then
        _gate_access_fail "create the gate-queue dir" "$qdir" "$_gerr"
        return 2
    fi
    # Arrival ticket: epoch-seconds first so a lexical sort is chronological,
    # pid to break within-second ties. Written once, on first entry; removed on
    # a successful acquire and by gate_slot_release on an abandoned wait.
    # Second granularity is ample here — the starvation this fixes was a fresh
    # sibling beating a 40-min waiter, a ~2400s gap.
    GATE_SLOT_TICKET="${qdir}/$(date +%s)-$$-${host}"
    name="${GATE_SLOT_TICKET##*/}"
    if ! _gerr="$(touch "$GATE_SLOT_TICKET" 2>&1)"; then
        _gate_access_fail "register a queue ticket" "$GATE_SLOT_TICKET" "$_gerr"
        GATE_SLOT_TICKET=""
        return 2
    fi
    while :; do
        _gate_queue_prune "$qdir" 45
        # gr742453 rollout: legacy tickets prune under the same dead-pid/age
        # rule as ours (a dead old-script waiter must not hold its queue
        # place forever); a live legacy ticket is left strictly alone.
        _gate_queue_prune "$legacy_qdir" 45
        # Legacy (pre-move) holders occupy the same cap.
        _legacy_held="$(_gate_legacy_held "$base" "$slots")"
        # Rank = how many live tickets sit ahead of ours (oldest first); depth =
        # total waiting. Only the oldest `slots` waiters enter the mkdir race,
        # so a freed slot goes to the longest-queued job. Rank spans BOTH
        # queue dirs — same <epoch>-<pid>-<host> name shape — so a legacy
        # waiter keeps its place ahead of us. If our own ticket is
        # missing (pruned underneath us), fall back to always-eligible rather
        # than starve ourselves — registration failure itself already refused
        # above, so a missing ticket here is not an access problem.
        my_rank=0
        depth=0
        seen_self=0
        while IFS= read -r other; do
            depth=$((depth + 1))
            if [[ "$other" == "$name" ]]; then
                seen_self=1
                continue
            fi
            [[ "$seen_self" == 0 ]] && my_rank=$((my_rank + 1))
        done < <({ find "$legacy_qdir" -mindepth 1 -maxdepth 1 -exec basename {} \; 2>/dev/null
            find "$qdir" -mindepth 1 -maxdepth 1 -exec basename {} \; 2>/dev/null; } | sort)
        [[ "$seen_self" == 0 ]] && my_rank=0
        if ((my_rank < slots - _legacy_held)); then
            # gr742453 rollout: with legacy holders about, count the LIVE
            # new-rack slot dirs over ALL indices up front — a dir that exists
            # and is not reclaimable (the test _gate_legacy_held uses). A free
            # low index must not be taken while higher ones are live (legacy +
            # new would pass the cap), and a stale dir is no load, so it is not
            # counted and is stolen below. With no legacy held the count stays
            # 0 and the scan behaves exactly as before.
            _new_held=0
            if ((_legacy_held > 0)); then
                for ((i = 0; i < slots; i++)); do
                    d="${GATE_SLOT_COMMON}/precis-gate-slot-${i}.lock.d"
                    [[ -d "$d" ]] || continue
                    [[ -z "$(lock_holder_reclaim_reason "$d" 45)" ]] \
                        && _new_held=$((_new_held + 1))
                done
            fi
            for ((i = 0; i < slots; i++)); do
                d="${GATE_SLOT_COMMON}/precis-gate-slot-${i}.lock.d"
                if mkdir "$d" 2>/dev/null; then
                    # A free new dir is taken only while legacy + every live
                    # new dir (counted above; this one was free, so it is not
                    # in the count) stay under the cap; otherwise put it back
                    # and stop scanning (the rest are live, or stale and
                    # reclaimable only by a waiter the cap lets in).
                    if ((_new_held + _legacy_held < slots)); then
                        GATE_SLOT_DIR="$d"
                        lock_holder_write "$d"
                        rm -f "$GATE_SLOT_TICKET" 2>/dev/null || true
                        GATE_SLOT_TICKET=""
                        return 0
                    fi
                    rmdir "$d" 2>/dev/null || true
                    break
                fi
                holder="$(cat "$d/holder" 2>/dev/null || true)"
                # lock_steal re-judges the exact dir it removes, so a slot
                # re-acquired between our read and the steal is never rm'd
                # on stale information. Removing a dead holder's dir is always
                # fine (it was no load, so it is not in the count above); the
                # claim below is what can grow the total, so it is held to the
                # same cap check as a fresh mkdir.
                if reason="$(lock_holder_reclaim_reason "$d" 45)" \
                    && lock_steal "$d" 45; then
                    echo "stole gate slot ${i} — ${reason}: ${holder:-<no holder file>}" >&2
                else
                    continue
                fi
                # Stolen: try to claim it right away (a sibling may win the
                # mkdir race — that's fine, keep scanning).
                if mkdir "$d" 2>/dev/null; then
                    if ((_new_held + _legacy_held < slots)); then
                        GATE_SLOT_DIR="$d"
                        lock_holder_write "$d"
                        rm -f "$GATE_SLOT_TICKET" 2>/dev/null || true
                        GATE_SLOT_TICKET=""
                        return 0
                    fi
                    rmdir "$d" 2>/dev/null || true
                    break
                fi
            done
            # gr567623: we were eligible and EVERY slot mkdir failed while no
            # slot dir exists — the fs is refusing creation (sandbox or
            # permissions), not contention; waiting cannot succeed. Two
            # consecutive all-clear scans rule out a slot released between our
            # mkdir and this check. (Scans the new rack only: that is where we
            # mkdir.)
            _slot_present=0
            for ((i = 0; i < slots; i++)); do
                if [[ -d "${GATE_SLOT_COMMON}/precis-gate-slot-${i}.lock.d" ]]; then
                    _slot_present=1
                    break
                fi
            done
            if [[ "$_slot_present" == 0 ]]; then
                _access_misses=$((_access_misses + 1))
            else
                _access_misses=0
            fi
            if ((_access_misses >= 2)); then
                _gate_access_fail "create a gate-slot lock" \
                    "${GATE_SLOT_COMMON}/precis-gate-slot-*.lock.d" \
                    "every mkdir failed while all ${slots} slots showed free"
                rm -f "$GATE_SLOT_TICKET" 2>/dev/null || true
                GATE_SLOT_TICKET=""
                return 2
            fi
        fi
        if [[ "$waited" == 0 ]]; then
            echo "waiting for a gate slot (${slots} concurrent gate containers max — shared-VM OOM guard, gr202193)" >&2
            echo "(steals a slot immediately if its holder dies; a live holder on this host is waited out however long its gate takes)" >&2
        fi
        # Surface queue position so a waiter can tell "next up" from "deep in a
        # churny queue" (gr294498), plus one line per slot naming the holding
        # tree/agent, the holder pid, the hold's age and its liveness
        # (gr513773). Re-announced when our rank changes and every ~60 s — the
        # ages advance and a constant-rank wait otherwise prints nothing while
        # the status stream buries the first "waiting" reason.
        if ((my_rank != last_rank || SECONDS - last_announce >= 60)); then
            local _eta=""
            _eta="$(_gate_eta_hint "$base" "$slots")"
            [[ -n "$_eta" ]] && _eta=" (${_eta})"
            if ((my_rank < slots - _legacy_held)); then
                echo "gate slot: next up (position $((my_rank + 1)) of ${depth} waiting, ${slots} slots)${_eta} — trying each freed slot" >&2
            else
                echo "gate slot: waiting at position $((my_rank + 1)) of ${depth} (${slots} slots ahead are busy${_eta})" >&2
            fi
            _gate_slot_holders "$base" "$slots"
            last_rank="$my_rank"
            last_announce=$SECONDS
        fi
        if ((wait_cap > 0 && SECONDS - wait_start >= wait_cap)); then
            echo "gate slot: gave up after ${wait_cap}s at position $((my_rank + 1)) of ${depth} — the queue is draining but too slowly for this wait" >&2
            _gate_slot_holders "$base" "$slots"
            echo "gate slot: PRECIS_GATE_WAIT_MAX_S=<s> raises the bound (0 = unbounded); the run re-queues at the back on retry" >&2
            rm -f "$GATE_SLOT_TICKET" 2>/dev/null || true
            GATE_SLOT_TICKET=""
            return 4
        fi
        waited=1
        sleep 3
    done
}

gate_slot_release() {
    # Drop our arrival ticket if we exit still waiting (never acquired). The
    # ticket name carries our own pid, so removing it is unambiguously safe;
    # an acquire already cleared it. A -9 skips this — the queue prune reaps
    # the leaked ticket by dead-pid/age (gr294498).
    if [[ -n "${GATE_SLOT_TICKET:-}" ]]; then
        rm -f "$GATE_SLOT_TICKET" 2>/dev/null || true
        GATE_SLOT_TICKET=""
    fi
    if [[ -n "${GATE_SLOT_DIR:-}" ]]; then
        # Feed the wait banner's rough ETA: the slot dir's mtime is our
        # acquire time, so now-mtime is the hold this release ends.
        local _mt
        _mt="$(_gate_mtime "$GATE_SLOT_DIR")"
        [[ "$_mt" =~ ^[0-9]+$ ]] && _gate_stats_record "$(($(date +%s) - _mt))"
        # lock_release removes ONLY on a positive ownership match (holder
        # pid == $$): a missing/unparseable holder is ambiguous — ours with
        # a failed best-effort write, or a sibling mid-acquire that hasn't
        # written its holder yet — and deleting a sibling's live slot has
        # no recovery, while leaking ours self-heals via the pid-dead/45-min
        # steals (gr202363).
        lock_release "$GATE_SLOT_DIR"
        GATE_SLOT_DIR=""
    fi
}

# The other half of the OOM guard (2026-10-21): the semaphore bounds how many
# gates run at once; the 24 GiB mem_limit on the precis-dev/precis-gate
# services (docker/dev/compose.yaml) bounds ONE runaway, so it dies inside
# its own cgroup instead of the VM killing a random sibling's gate. A cgroup
# OOM surfaces as exit 137 (128+SIGKILL) — historically a silent pytest death
# or a mystery red gate. Callers pass the container's exit code through here
# so every 137 is named as the kill it almost always is.
gate_oom_note() { # <exit code> <what died>
    [[ "${1:-0}" == 137 ]] || return 0
    # ✖ + indented continuation: the shape ship's quiet epilogue surfaces.
    printf '\033[31m✖ %s exited 137 (SIGKILL) — almost always the OOM killer on its mem_limit (24 GiB, docker/dev/compose.yaml), not a verdict on the diff.\n  The kill is per-container now: siblings keep running. Re-run to rule out a flake; if it repeats, bisect the memory hog.\033[0m\n' "${2:-the gate container}" >&2
    return 0
}
