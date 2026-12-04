#!/usr/bin/env bash
# SessionStart hook: print a one-line memory summary from the graph
# (`precis memory index --for-hook`): "N live threads (+M older)" plus the
# command that shows the list. The thread list itself moved behind that
# on-demand command — hook output is injected once and then carried on every
# later turn, so it pays for a pointer, not a roster (gr499042; the list
# returned via `precis memory index`, recall via search {"t": "memory", ...}).
# me690866.
#
# Wired as a SessionStart hook in .claude/settings.json. It prints only once
# the harness MEMORY.md carries the graph marker (the cutover: MEMORY.md becomes
# a pointer); before that MEMORY.md is the index and printing would double it.
# PRECIS_HARNESS_MEMORY_MD overrides the MEMORY.md path (tests); a missing
# file counts as cut over.
#
# DSN: with PRECIS_DATABASE_URL set the CLI uses it; otherwise the index comes
# through scripts/prod-precis (a shell hook cannot reach the session MCP).
# PRECIS_MEMORY_CLI overrides the CLI invocation (default `uv run precis`) —
# the seam the gate test uses to run it inside the test container.
#
# Last-good copy: every successful render is saved to $cache. When the graph
# is unreachable the hook prints that copy plus one line naming the failure and
# the copy's age, so a session started during a prod outage still gets the
# summary. PRECIS_MEMORY_CACHE overrides the path (tests).
#
# No node export here (Reto 2026-11-28): `--export-dir` read every node body
# one round trip at a time — ~37 s of a ~38 s hook over the prod tunnel. The
# node cache scripts/memory-lint, docs-index and gripe-closed-citations read is
# refreshed on demand:
#   scripts/prod-precis memory index --export-dir ~/.cache/precis/memory-nodes
#
# Gripe line: after a good render the hook appends one `gripes: N open · M
# older than 3d · oldest grX (D days)` line (`precis gripes --summary`, the
# same numbers as get {"path": "gripe/get", "id": "/open"}). It is part of the saved
# copy, which is where scripts/inflight reads it from. A failed gripe call
# drops the line and nothing else.
#
# Outage file: when the graph is reachable and <memory dir>/outage-memory.md
# (beside MEMORY.md) holds entries (`## <UTC date-time> <session name>`
# headings, e.g. `## 2026-11-14T19:35Z s1`, written during an outage), each
# entry belongs to the session that wrote it (gr676999). The full notice
# "outage-memory.md has N entries to ingest here (written as "<this session's
# name>", older than 24 h, or undated) — integrate them into the graph
# (remember skill), then remove those entries from the file" prints for this
# session's own entries plus orphans: entries older than 24 h, or whose heading has no
# parseable leading stamp (then one more line, "outage-memory.md: M entries
# have no date and time"). Entries of another session younger than 24 h get
# one line, "outage-memory.md: K entries from other sessions, theirs to
# ingest". This session's name is PRECIS_SESSION_NAME (test seam), else the
# basename of $CLAUDE_PROJECT_DIR (the launch dir, the seat/worktree name),
# else of the repo root. Stamps are read in pure bash (no `date` per entry,
# same on BSD and GNU, bash 3.2); a heading that does not parse counts as
# undated, never as an error. Print only; not part of the cached copy. Flow:
# docs/runbooks/memory-restore.md.
#
# Never blocks a session: any failure exits 0, printing the cached copy and
# one line, or just the one line when no copy exists.
set -uo pipefail

repo="$(cd "$(dirname "$0")/../.." && pwd)"
cache="${PRECIS_MEMORY_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/precis/memory-index.md}"

# Same memory-dir derivation as scripts/memory-lint (main checkout root, path
# separators escaped). Same marker string too.
memory_md="${PRECIS_HARNESS_MEMORY_MD:-}"
if [ -z "$memory_md" ]; then
    common="$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
    main_root="$(dirname "${common:-/nonexistent/.git}")"
    memory_md="$HOME/.claude/projects/${main_root//\//-}/memory/MEMORY.md"
fi
if [ -f "$memory_md" ] && ! grep -qF '<!-- memory-index: graph -->' "$memory_md"; then
    exit 0
fi

# gr499042: the hook's output is injected once and carried every later
# turn — the live-threads list cost ~185M tok/day of carry at 20 lines,
# ~7 after the first cut. --for-hook prints counts + the command instead.

fail() {
    if [ -s "$cache" ]; then
        cat "$cache"
        echo "(memory index: $1; showing the cached copy from $(date -u -r "$cache" +%Y-%m-%dT%H:%MZ))"
    else
        echo "memory index unavailable: $1"
    fi
    exit 0
}

if [ -n "${PRECIS_DATABASE_URL:-}" ]; then
    read -r -a cli <<<"${PRECIS_MEMORY_CLI:-uv run precis}"
else
    cli=("$repo/scripts/prod-precis")
fi

errf="$(mktemp)" || fail "no temp file"
trap 'rm -f "$errf"' EXIT

cd "$repo" || fail "cannot enter repo root"
# Both CLI calls below are reads whose stderr is discarded, so prod-precis's
# `git fetch origin prod` + stale-tree check (which only WARNS for a read) is
# pure latency here — ~5 s a call, and a ref-lock contender across dozens of
# sessions starting together (gr541365). Skip it; writes keep their guard.
export PRECIS_ALLOW_STALE_PROD_TREE=1
out="$("${cli[@]}" memory index --for-hook 2>"$errf")"
rc=$?
if [ "$rc" -ne 0 ]; then
    # Last stderr line, connection URLs redacted, capped — one line only.
    reason="$(tail -n 1 "$errf" | sed -E 's#[a-z]+://[^ ]+#<url>#g' | cut -c1-160)"
    fail "precis memory index exited $rc${reason:+ ($reason)}"
fi
if [ -z "$out" ]; then
    fail "precis memory index printed nothing"
fi
gripes="$("${cli[@]}" gripes --summary 2>/dev/null | tail -n 1)" || gripes=""
case "$gripes" in
"gripes: "*) out="$out"$'\n'"$gripes" ;;
esac
printf '%s\n' "$out"
outage_md="$(dirname "$memory_md")/outage-memory.md"
if [ -s "$outage_md" ]; then
    session_name="${PRECIS_SESSION_NAME:-$(basename "${CLAUDE_PROJECT_DIR:-$repo}")}"
    now="$(date -u +%s 2>/dev/null)" || now=""
    # `## <YYYY-MM-DDTHH:MMZ[:SS]> <session name>`; groups: 1-5 date and
    # time, 8 session name. A heading that does not match is undated.
    stamp_re='^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(:[0-9]{2})?Z([[:space:]]+(.*))?$'
    mine=0 undated=0 foreign=0
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
        '## '*) ;;
        *) continue ;;
        esac
        line="${line%$'\r'}"
        rest="${line#'## '}"
        age="" who=""
        if [ -n "$now" ] && [[ $rest =~ $stamp_re ]]; then
            y=$((10#${BASH_REMATCH[1]})) mo=$((10#${BASH_REMATCH[2]}))
            d=$((10#${BASH_REMATCH[3]})) h=$((10#${BASH_REMATCH[4]}))
            mi=$((10#${BASH_REMATCH[5]}))
            who="${BASH_REMATCH[8]}"
            who="${who%"${who##*[![:space:]]}"}"
            if [ "$y" -ge 1970 ] && [ "$mo" -ge 1 ] && [ "$mo" -le 12 ] &&
                [ "$d" -ge 1 ] && [ "$d" -le 31 ] && [ "$h" -le 23 ] && [ "$mi" -le 59 ]; then
                # Days since 1970-01-01 (civil-from-days, March-based year).
                [ "$mo" -le 2 ] && y=$((y - 1))
                era=$((y / 400))
                yoe=$((y - era * 400))
                if [ "$mo" -gt 2 ]; then mp=$((mo - 3)); else mp=$((mo + 9)); fi
                doy=$(((153 * mp + 2) / 5 + d - 1))
                doe=$((yoe * 365 + yoe / 4 - yoe / 100 + doy))
                days=$((era * 146097 + doe - 719468))
                age=$((now - (days * 86400 + h * 3600 + mi * 60)))
            fi
        fi
        if [ -z "$age" ]; then
            undated=$((undated + 1))
            mine=$((mine + 1))
        elif [ "$age" -gt 86400 ] || [ "$who" = "$session_name" ]; then
            mine=$((mine + 1))
        else
            foreign=$((foreign + 1))
        fi
    done <"$outage_md" 2>/dev/null
    if [ "$mine" -gt 0 ]; then
        echo "outage-memory.md has $mine entries to ingest here (written as \"$session_name\", older than 24 h, or undated) — integrate them into the graph (remember skill), then remove those entries from the file"
    fi
    if [ "$undated" -gt 0 ]; then
        echo "outage-memory.md: $undated entries have no date and time"
    fi
    if [ "$foreign" -gt 0 ]; then
        echo "outage-memory.md: $foreign entries from other sessions, theirs to ingest"
    fi
fi
# Save the last-good copy; per-process temp + rename, so sessions starting
# together never read a half-written file. A failed save is not an error.
if mkdir -p "$(dirname "$cache")" 2>/dev/null &&
    printf '%s\n' "$out" >"$cache.tmp.$$" 2>/dev/null; then
    mv -f "$cache.tmp.$$" "$cache" 2>/dev/null || rm -f "$cache.tmp.$$"
fi
exit 0
