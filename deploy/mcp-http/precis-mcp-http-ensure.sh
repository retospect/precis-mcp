#!/bin/bash
# precis-mcp-http-ensure.sh — idempotently ensure ONE long-lived streamable-http
# precis MCP server is running on this machine behind an always-up proxy, and
# print its client config.
#
# Replaces precis-mcp-dev-stdio.sh. Under stdio the MCP client owned the server
# process, so a `scripts/ship` that reset the bind-mounted checkout wedged the
# session with no way back (the install watchdog's os._exit recovery is
# disabled for source checkouts). Under streamable-http the client holds only
# an Mcp-Session-Id: a restarted server 404s that id, the client re-runs
# `initialize`, and the session carries on with a refreshed tool list.
# Spec + rationale: me691707 in the precis repo;
# this layout: deploy/mcp-http/README.md.
#
# Called from Claude Code's SessionStart hook. The FIRST session on the machine
# creates the containers; every later session sees them healthy and no-ops.
#
#   precis-mcp-http-ensure.sh                   # ensure up; quiet unless it acts
#   precis-mcp-http-ensure.sh --config          # print the ~/.claude.json entry
#                                               # (bearer = ${PRECIS_MCP_TOKEN}
#                                               # env ref, never the value)
#   precis-mcp-http-ensure.sh --recreate        # force a blue-green backend swap
#                                                 (refuses while another run
#                                                 holds the ensure lock)
#   precis-mcp-http-ensure.sh --restart         # respawn the server child in place
#   precis-mcp-http-ensure.sh --status          # report without changing anything
#   precis-mcp-http-ensure.sh --migrate         # one-time cutover from the single-container layout
#   precis-mcp-http-ensure.sh --recreate-proxy  # replace the proxy container (a port gap: name a window)
#   precis-mcp-http-ensure.sh --check-path PATH # is PATH referenced by a marker or container mount? (cleanup guard)
#
# WORKTREE MODE (dev-loop-scratch D1; driven by scripts/wt-mcp, never by hand):
# PRECIS_MCP_HTTP_NAME=precis-wt-<tree> PRECIS_MCP_HTTP_PORT=880N
# PRECIS_MCP_HTTP_STATE=<own state dir> PRECIS_MCP_SRC=<worktree path>
# PRECIS_MCP_REPO=<main checkout> PRECIS_MCP_WORKTREE=<tree>. The same layout
# (proxy + blue-green backends) on its own name, port and state dir, serving a
# git worktree instead of the prod clone: the worktree's `.git` is a file, the
# served tree is never moved to origin/prod, the schema gate refuses instead
# of warning, and the container learns its tree name. With PRECIS_MCP_WORKTREE
# unset nothing below this line behaves differently from before.
#
# LAYOUT (organizer-mcp-1). A Caddy container ${NAME}-proxy owns 127.0.0.1:${PORT}
# and is never recreated by an ordinary run. It reverse-proxies over a private
# docker network (${NAME}-net) to the live backend, ${NAME}-a or ${NAME}-b, which
# publish no host port. The live colour is in ${STATE_DIR}/backend, mirrored by
# the upstream line of ${STATE_DIR}/caddy/Caddyfile (the Caddyfile wins if they
# disagree: it is what the proxy actually routes to). The name ${NAME} itself
# is no container any more, only the family prefix: `docker logs ${NAME}` would
# have shown Caddy's log, not the server's, to anyone with the old habit, so
# it now fails loudly instead; --status prints the live backend's name.
#
# A backend recreate is blue-green: start the other colour, wait until an
# unauthenticated POST /mcp to it answers 401 (the server is serving), validate
# and swap the Caddyfile, `caddy reload` (graceful), then `docker stop -t` the
# old colour so it drains. The port never closes. If any step before the swap
# fails the old backend stays live and this script exits non-zero.
#
# The backends are NOT --rm and ARE --restart unless-stopped: that restart
# policy is what replaces launchd's KeepAlive for the checkout watchdog, whose
# whole design is "exit cleanly and let something restart me".
#
# Recreates strand long-lived interactive sessions (they get 404 for their
# session id and re-initialise); child respawns do not (gr460711). So this
# script recreates a backend only when the container spec itself changed, and
# everything else — a secret rotation, `--restart` — respawns the child:
#   - The recreate label hashes the container spec (docker run args, image id,
#     the token the supervisor's liveness probe reads once), not this file:
#     an edit that leaves the spec alone does not recreate.
#   - Secrets are hashed separately. A change rewrites the mounted files and
#     SIGHUPs the serve child, which drains and exits; the next child reads
#     them at start.

set -euo pipefail

# Host-side state: mounted secrets copy, md vector cache, Caddyfile, the live
# colour, the log. Overridable so a test rig (another NAME/PORT) does not share
# prod's files.
STATE_DIR="${PRECIS_MCP_HTTP_STATE:-${HOME}/.cache/precis-mcp-http}"
# The main checkout: the image build context, mounted at /main (python/md
# kinds, worktree discovery — the agents' git worktrees live under it), and
# the parent of the prod clone below. Per-host: PRECIS_MCP_REPO, else the
# single path in ${STATE_DIR}/main-checkout, else the default layout. One
# path for all three, so a host never builds from one clone while its
# agents work in another. A resolved REPO with no .git dir refuses in
# require_canonical_checkout — no silent fallback (gr515239 follow-up:
# a marker pointing at a moved checkout crash-looped a standby backend).
REPO="${PRECIS_MCP_REPO:-}"
REPO_FROM="PRECIS_MCP_REPO"
if [ -z "$REPO" ] && [ -f "${STATE_DIR}/main-checkout" ]; then
    REPO="$(tr -d '[:space:]' < "${STATE_DIR}/main-checkout")"
    # A marker naming a moved/deleted checkout must NOT fall back to the
    # default: that is how a run resolved to a nonexistent path and
    # crash-looped a standby backend (2026-10-25). Keep the marker's value
    # as REPO so require_canonical_checkout can refuse it with a next=.
    [ -n "$REPO" ] && REPO_FROM="the recorded marker ${STATE_DIR}/main-checkout"
fi
if [ -z "$REPO" ]; then
    REPO="${HOME}/work/project/code/precis-mcp"
    REPO_FROM="the built-in default"
fi
# What the server SERVES: a plain clone kept on origin/prod (the sha the
# cluster runs) — by scripts/deploy on the deploying machine, and by
# follow_prod below everywhere. REPO stays the build context for the image.
# No clone -> serve the main checkout, as before.
# A function so require_canonical_checkout can re-derive it when it adopts a
# different REPO on a host's first run.
resolve_src_repo() {
    if [ -n "${PRECIS_MCP_SRC:-}" ]; then
        # An explicit PRECIS_MCP_SRC is kept verbatim even when missing:
        # substituting the resolved repo would silently serve the wrong
        # tree (gr516960). The serving path refuses it; --status reports it.
        SRC_REPO="$PRECIS_MCP_SRC"
        SRC_REPO_FROM="PRECIS_MCP_SRC"
        return 0
    fi
    SRC_REPO="${REPO}-prod"
    SRC_REPO_FROM="the default clone ${REPO}-prod"
    # A linked worktree's `.git` is a `gitdir:` pointer file, not a directory.
    if [ ! -f "${SRC_REPO}/.git/HEAD" ] && [ ! -f "${SRC_REPO}/.git" ]; then
        SRC_REPO="$REPO"
        SRC_REPO_FROM="the resolved repo (no ${REPO}-prod clone)"
    fi
}
resolve_src_repo
SECRETS="${HOME}/.secrets/pw"
IMAGE="${PRECIS_MCP_IMAGE:-precis-mcp:dev}"
NAME="${PRECIS_MCP_HTTP_NAME:-precis-mcp-http}"
PORT="${PRECIS_MCP_HTTP_PORT:-8765}"
# How long `docker stop` lets the serve child drain before SIGKILL. A slow
# cross-kind search measured 24 s on prod (gr457887); the child's own drain
# bound is 120 s, but this one blocks a SessionStart hook.
STOP_TIMEOUT="${PRECIS_MCP_HTTP_STOP_TIMEOUT:-45}"
# How long a new backend gets to answer its first 401. The supervisor binds the
# port at once but the child only serves after the prepare step (source copy,
# maybe a dependency sync), so this is the slow path's budget.
READY_TIMEOUT="${PRECIS_MCP_HTTP_READY_TIMEOUT:-300}"

# The proxy, pinned by tag AND digest so both dev machines run the same bytes
# and a moved upstream tag cannot be the next incident. v2.8.4, multi-arch
# index digest, pulled 2026-10-03. A new proxy image is a proxy recreate:
# `--recreate-proxy`, in a named window.
CADDY_IMAGE_PINNED='caddy:2.8.4-alpine@sha256:af32e97399febea808609119bb21544d0265c58a02836576e32a2d082c262c17'
CADDY_IMAGE="${PRECIS_MCP_CADDY_IMAGE:-$CADDY_IMAGE_PINNED}"

NET="${NAME}-net"
NET_FALLBACK_SUBNET=10.213.77.0/24   # private range; used only when docker's default pools are exhausted
PROXY="${NAME}-proxy"
BACKEND_PORT=8765   # inside the network; only the proxy publishes ${PORT}
CADDY_DIR="${STATE_DIR}/caddy"
CADDYFILE="${CADDY_DIR}/Caddyfile"
CADDY_MOUNT=/etc/precis-caddy   # the DIRECTORY is mounted, so `mv` replaces are seen
LOG="${STATE_DIR}/ensure.log"
STATE_BACKEND="${STATE_DIR}/backend"

MODE=ensure
case "${1:-}" in
    --check-jobs)     MODE=check_jobs ;;
    --config)         MODE=config ;;
    --recreate)       MODE=recreate ;;
    --restart)        MODE=restart ;;
    --status)         MODE=status ;;
    --migrate)        MODE=migrate ;;
    --recreate-proxy) MODE=recreate_proxy ;;
    --check-path)     MODE=check_path ;;
    "")               ;;
    *)  echo "usage: $(basename "$0") [--config|--check-jobs|--recreate|--restart|--status|--migrate|--recreate-proxy|--check-path PATH]" >&2
        exit 2 ;;
esac

# The live server takes no test overrides (gr462596). On 2026-10-02 a test
# harness ran this script with a test port; the env hash changed, so it
# removed the live container and recreated it on that port, and every session
# gave up on the MCP. Overrides are for rigs, which use another NAME by
# construction; PRECIS_MCP_LIVE=1 is the deliberate exception.
if [ "$NAME" = precis-mcp-http ] && [ "${PRECIS_MCP_LIVE:-0}" != 1 ] \
    && [ "$MODE" != status ] && [ "$MODE" != check_path ]; then
    for var in PRECIS_MCP_HTTP_PORT PRECIS_MCP_HTTP_STATE PRECIS_MCP_IMAGE PRECIS_MCP_SRC \
               PRECIS_MCP_RUN_CMD PRECIS_MCP_ENTRYPOINT PRECIS_MCP_CADDY_IMAGE \
               PRECIS_MCP_CADDY_EXTRA PRECIS_MCP_DB_IP PRECIS_MCP_WORKTREE; do
        if [ -n "${!var:-}" ]; then
            echo "precis-mcp: refusing to touch the live ${NAME} with ${var} set;" \
                "a rig needs its own PRECIS_MCP_HTTP_NAME (PRECIS_MCP_LIVE=1 overrides)" >&2
            exit 3
        fi
    done
fi

# An opt-in session deployment is pinned independently of origin/prod.
# The file is data, never shell. Remember activation separately so losing
# the pins cannot silently switch a job-enabled session to default policy.
JOBS_FILE="${STATE_DIR}/cluster-jobs"
JOBS_REQUIRED="${STATE_DIR}/cluster-jobs.required"
JOBS_SHA=""
JOBS_ARGS=()
jobs_refuse() { echo "precis-mcp: refusing cluster-jobs deployment: $*" >&2; exit 3; }
load_jobs_profile() {
    local src sha image extra common var
    [ -f "$JOBS_FILE" ] && [ -r "$JOBS_FILE" ] || jobs_refuse "restore $JOBS_FILE"
    {
        IFS= read -r src && IFS= read -r sha && IFS= read -r image || jobs_refuse "expected three lines"
        if IFS= read -r extra || [ -n "$extra" ]; then jobs_refuse "extra data in $JOBS_FILE"; fi
    } < "$JOBS_FILE"
    for var in PRECIS_MCP_SRC PRECIS_MCP_IMAGE PRECIS_MCP_WORKTREE PRECIS_MCP_RUN_CMD PRECIS_MCP_ENTRYPOINT; do
        [ -z "${!var:-}" ] || jobs_refuse "conflicting override $var"
    done
    [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || jobs_refuse "expected immutable Docker image ID"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || jobs_refuse "expected full Git commit"
    [[ "$src" = /* && "$src" != *:* && -f "$src/.git" ]] || jobs_refuse "expected absolute linked worktree path"
    common="$(git -C "$src" rev-parse --path-format=absolute --git-common-dir)" || jobs_refuse "cannot resolve source"
    [ "$common" -ef "$REPO/.git" ] || jobs_refuse "source belongs to another checkout"
    if git -C "$src" symbolic-ref -q HEAD >/dev/null || [ "$(git -C "$src" rev-parse HEAD)" != "$sha" ]; then
        jobs_refuse "source must be detached at $sha"
    fi
    local changes
    changes="$(git -C "$src" status --porcelain --untracked-files=normal)" || jobs_refuse "cannot check source"
    [ -z "$changes" ] || jobs_refuse "source has local changes"
    for var in PRECIS_MCP_TOKEN PRECIS_DATABASE_URL; do
        [ -s "$STATE_DIR/secrets/$var" ] || jobs_refuse "missing provisioned $var"
    done
    SRC_REPO="$src"
    SRC_REPO_FROM="$JOBS_FILE"
    IMAGE="$image"
    JOBS_SHA="$sha"
    JOBS_ARGS=(
        --label "precis.cluster_jobs=$sha"
        -e PRECIS_CORE_KINDS=memory,gripe,todo
        -e PRECIS_JOB_RUN=1 -e PRECIS_JOB_LLM_ONLY=1 -e PRECIS_AUTO_MIGRATE=0
        -e "PRECIS_GIT_SHA=$sha" -e "PRECIS_GIT_SHA_SHORT=${sha:0:12}"
        -e PRECIS_GIT_BRANCH=detached -e "PRECIS_GIT_DESCRIBE=${sha:0:12}" -e PRECIS_GIT_DIRTY=0
    )
}
if [ "$MODE" = check_jobs ]; then
    load_jobs_profile
    docker image inspect "$IMAGE" >/dev/null 2>&1 || jobs_refuse "pinned image unavailable"
    printf 'cluster-jobs %s at %s on %s\n' "$SRC_REPO" "$JOBS_SHA" "$IMAGE"
    exit 0
fi

TOKEN_FILE="${SECRETS}/PRECIS_MCP_TOKEN"

mint_token() {
    [ -s "$TOKEN_FILE" ] && return 0
    mkdir -p "$SECRETS"
    ( umask 077; openssl rand -hex 32 > "$TOKEN_FILE" )
    chmod 600 "$TOKEN_FILE"
}

client_config() {
    # No token value in the entry (gr515184): Claude Code expands
    # ${PRECIS_MCP_TOKEN} when it connects, so `claude mcp get precis`
    # prints only the placeholder. The value lives in the mode-600
    # client token file scripts/mcp-token-env reads into a session's
    # environment at launch.
    printf '%s\n' "{\"type\":\"http\",\"url\":\"http://127.0.0.1:${PORT}/mcp\",\"headers\":{\"Authorization\":\"Bearer \${PRECIS_MCP_TOKEN}\"}}"
}

if [ "$MODE" = config ]; then
    if [ -e "$JOBS_FILE" ] || [ -e "$JOBS_REQUIRED" ]; then
        load_jobs_profile
    else
        mint_token
    fi
    client_config
    exit 0
fi

# --- helpers ----------------------------------------------------------------
# log: one line to ${LOG} (so a client's "session expired" can be matched to
# its recreate). note: the same, and to stderr for the operator.
now() { date -u +%FT%TZ; }
log() { mkdir -p "$STATE_DIR"; printf '%s\n' "$*" >> "$LOG"; }
note() { log "$*"; printf 'precis-mcp: %s\n' "$*" >&2; }

bname() { echo "${NAME}-$1"; }
other_colour() { if [ "$1" = a ]; then echo b; else echo a; fi; }
exists() { docker inspect "$1" >/dev/null 2>&1; }
running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false)" = true ]; }
label_of() { docker inspect -f "{{index .Config.Labels \"$2\"}}" "$1" 2>/dev/null || true; }

# --- canonical-checkout guard (gr515239) ------------------------------------
# 2026-10-24: a run whose REPO resolved to a stale SECOND copy of this repo
# recreated the live backend, which then mounted and served that copy's tree.
# The marker ${STATE_DIR}/main-checkout names the canonical main checkout:
# the first run that finds none writes it (env, then the invoker's own
# checkout, then the resolved default); every later run whose REPO resolves
# to a different physical path is a stale copy and refuses before touching
# docker (exit 3). Called before follow_prod and again inside create_backend.

# The physical main checkout of the precis-mcp tree the INVOKER sits in, or
# nothing — a SessionStart hook run from a worktree names the shared main
# checkout through --git-common-dir, never the worktree. Trusted only when
# the tree's origin names precis-mcp (any git cwd would qualify otherwise).
invoker_main_checkout() {
    local common top
    common="$(git -C "$PWD" rev-parse --git-common-dir 2>/dev/null)" || return 0
    [ -n "$common" ] || return 0
    case "$common" in
        /*) ;;                        # a worktree's common dir is already absolute
        *)  common="${PWD}/${common}" ;;
    esac
    top="$(cd "${common}/.." 2>/dev/null && pwd -P)" || return 0
    # The -prod sibling clone shares the origin URL but is the served clone,
    # not the canonical checkout.
    case "$(basename "$top")" in *-prod) return 0 ;; esac
    git -C "$top" remote get-url origin 2>/dev/null | grep -qi precis-mcp || return 0
    printf '%s\n' "$top"
}

require_canonical_checkout() {
    local marker="${STATE_DIR}/main-checkout" canon="" resolved extra=""
    resolved="$(cd "$REPO" 2>/dev/null && pwd -P || printf '%s' "$REPO")"
    if [ -f "$marker" ]; then
        canon="$(tr -d '[:space:]' < "$marker")"
        if [ -n "$canon" ] && [ -d "${canon}/.git" ]; then
            canon="$(cd "$canon" && pwd -P)"
        else
            canon=""   # empty marker, or its checkout moved: re-record below
        fi
    fi
    if [ -z "$canon" ]; then
        if [ -n "${PRECIS_MCP_REPO:-}" ]; then
            canon="$resolved"
        else
            canon="$(invoker_main_checkout)"
            [ -n "$canon" ] || canon="$resolved"
        fi
        # Record only a real checkout: a marker naming a missing path would
        # make every later run refuse until someone deletes it.
        if [ -d "${canon}/.git" ]; then
            mkdir -p "$STATE_DIR"
            printf '%s\n' "$canon" > "$marker"
            note "canonical main checkout recorded as ${canon} (${marker})"
        fi
        # First run on a host with no marker: REPO is still the built-in
        # default, which need not exist here. Adopt the checkout just
        # recorded instead of refusing on a path nobody chose (2026-10-26:
        # the default's project/ vs this host's projects/ refused a
        # --recreate that a plain re-run then passed).
        if [ "$REPO_FROM" = "the built-in default" ] && [ -d "${canon}/.git" ]; then
            REPO="$canon"
            REPO_FROM="the marker just recorded from the invoking checkout"
            resolved="$canon"
            resolve_src_repo
        fi
    fi
    # Whatever the resolution source left in REPO must BE a checkout: a
    # marker whose path moved, or a host whose layout differs from the
    # default, used to slip past here and crash-loop the backend.
    if [ ! -d "${REPO}/.git" ]; then
        cat >&2 <<EOF
precis-mcp: REFUSING: the resolved main checkout is not a git checkout:
  ${REPO} (resolved from ${REPO_FROM})
  the recorded canonical checkout is ${canon}
next= re-run with PRECIS_MCP_REPO=<the real main checkout>; if ${REPO}
came from ${marker}, correct or delete that file (one line) first.
EOF
        exit 3
    fi
    [ "$resolved" = "$canon" ] && return 0
    if [ "$resolved" = "${HOME}/work/project/code/precis-mcp" ]; then
        extra="
  (${resolved} is the built-in default — this machine's layout differs; set PRECIS_MCP_REPO)"
    fi
    cat >&2 <<EOF
precis-mcp: REFUSING to run from a non-canonical checkout (gr515239):
  this run resolved the main checkout to ${resolved}${extra}
  but ${marker} records ${canon}
A stale second copy of this repo recreated the live backend on 2026-10-24.
next= re-run with PRECIS_MCP_REPO=${canon}; if ${canon} is wrong, correct or
delete ${marker} (one line) and re-run from the canonical checkout.
EOF
    exit 3
}

# The colour the proxy actually routes to: the Caddyfile's upstream line, else
# the state file, else a.
live_colour() {
    local c=""
    if [ -f "$CADDYFILE" ]; then
        c="$(grep -o "${NAME}-[ab]:${BACKEND_PORT}" "$CADDYFILE" 2>/dev/null | head -1 \
            | sed "s/^${NAME}-//; s/:.*//" || true)"
    fi
    if [ -z "$c" ] && [ -s "$STATE_BACKEND" ]; then
        c="$(head -c1 "$STATE_BACKEND")"
    fi
    case "$c" in a|b) echo "$c" ;; *) echo a ;; esac
}

# The single-container layout this replaces: a container named ${NAME} that
# publishes the host port itself.
is_legacy() {
    exists "$NAME" && [ -n "$(docker inspect -f '{{if .HostConfig.PortBindings}}yes{{end}}' "$NAME" 2>/dev/null)" ]
}

# HTTP status of an unauthenticated POST /mcp to a backend over the private
# network, from inside the proxy container (or a throwaway one on the same
# network when the proxy is not up yet). Prints the status or nothing. 401 is
# the server's own answer: it proves the backend is serving HTTP. The Host
# header is what clients send, so the server's Host validation sees no change.
probe_backend() {
    local out
    local -a cmd=(wget -S -q -T 3 -O /dev/null
        --header "Host: 127.0.0.1:${PORT}"
        --header 'Content-Type: application/json'
        --header 'Accept: application/json, text/event-stream'
        --post-data '{}' "http://$1:${BACKEND_PORT}/mcp")
    if running "$PROXY"; then
        out="$(docker exec "$PROXY" "${cmd[@]}" 2>&1 || true)"
    else
        out="$(docker run --rm --network "$NET" "$CADDY_IMAGE" "${cmd[@]}" 2>&1 || true)"
    fi
    printf '%s\n' "$out" | sed -n 's|^ *HTTP/1\.[01] \([0-9][0-9][0-9]\).*|\1|p' | head -1
}

http_code() {  # host-side status of a request, 000 when nothing answered
    curl -s -m "$1" -o /dev/null -w '%{http_code}' "${@:2}" 2>/dev/null || true
}

status_report() {
    local live lname health direct via
    echo "layout:   $(if is_legacy; then echo "LEGACY single container ${NAME} (run --migrate)"; else echo "proxy + blue-green backends"; fi)"
    echo "proxy:    $(docker ps -a --filter "name=^/${PROXY}$" --format '{{.Names}}  {{.Status}}')"
    health="$(http_code 3 "http://127.0.0.1:${PORT}/proxy-health")"
    echo "proxy:    GET  127.0.0.1:${PORT}/proxy-health -> ${health}  (200 = Caddy is up and listening)"
    live="$(live_colour)"
    lname="$(bname "$live")"
    echo "backend:  live colour ${live} = ${lname}  ($(docker ps -a --filter "name=^/${lname}$" --format '{{.Status}}  env={{.Label "precis.env_hash"}}'))"
    if running "$PROXY"; then
        direct="$(probe_backend "$lname")"
        echo "backend:  POST ${lname}:${BACKEND_PORT}/mcp (no token, from the proxy) -> ${direct:-no answer}  (401 = serving)"
    fi
    # The proxy retries dials for 60 s, so a down backend shows as a hang here.
    via="$(http_code 5 -X POST -H 'Content-Type: application/json' --data '{}' "http://127.0.0.1:${PORT}/mcp")"
    echo "backend:  POST 127.0.0.1:${PORT}/mcp (no token, via proxy) -> ${via}  (401 = serving, 502 = backend down, 000 = no answer in 5 s)"
    # The checkout-in-use list a strays/second-copy cleanup MUST check before
    # deleting any checkout on this host (gr516960 ask 4): the canonical
    # marker, this run's resolution, and every backend's /src + /main mounts.
    if [ -e "$JOBS_FILE" ] || [ -e "$JOBS_REQUIRED" ]; then
        echo "cluster-jobs: $JOBS_FILE (validate with --check-jobs)"
        SRC_REPO="$(head -1 "$JOBS_FILE" 2>/dev/null || echo missing)"
        SRC_REPO_FROM="$JOBS_FILE"
    fi
    echo "checkouts: marker ${STATE_DIR}/main-checkout -> $(cat "${STATE_DIR}/main-checkout" 2>/dev/null || echo '(none recorded)')"
    echo "checkouts: resolved ${REPO} (from ${REPO_FROM}); served src ${SRC_REPO} (from ${SRC_REPO_FROM})"
    local c
    for c in "$(bname a)" "$(bname b)"; do
        if exists "$c"; then
            docker inspect -f '{{range .Mounts}}{{if or (eq .Destination "/src") (eq .Destination "/main")}}{{.Source}} -> {{.Destination}}  {{end}}{{end}}' "$c" 2>/dev/null \
                | sed "s/^/checkouts: ${c} mounts: /;s/  *$//"
        fi
    done
    echo "checkouts: do NOT delete any path above without correcting the marker first"
}

if [ "$MODE" = status ]; then
    status_report
    exit 0
fi

# --- checkout-in-use probe (gr516960) --------------------------------------
# Before ANY cleanup deletes a checkout on this host — a strays/second-copy
# sweep, an ad-hoc `rm -rf` of an old clone — it must check the recorded
# canonical-checkout markers and every container's mounts. On 2026-10-25 a
# strays cleanup deleted the marker's checkout while the live backends still
# mounted it as /src and /main; docker recreated the path empty and
# crash-looped a backend. Read-only: no lock, no guard, no writes.
#
#   --check-path PATH → exit 0 "IN USE" (each reference printed), 10 "free",
#   2 usage, anything else "unknown". Fail closed: "free" needs a code
#   nothing else produces — under `set -euo pipefail` a generic 1 is also
#   how any internal failure exits, so callers (scripts/fleet-cleanup,
#   /workspace-cleanup) must delete ONLY on 10 and treat every other code
#   as "leave it alone". A docker daemon that cannot be queried — or no
#   docker binary at all — means the mounts are unverifiable → "unknown",
#   never "free".
_check_path_matches() {
    # Is $1 the target or underneath it? Both sides are compared in raw AND
    # symlink-resolved form ((cd X && pwd -P) when X exists) so a marker or
    # mount recorded through a symlink still hits (gr516960 follow-up).
    local cand="$1" cand_res t
    cand_res="$(cd "$cand" 2>/dev/null && pwd -P || printf '%s' "$cand")"
    for t in "$_CP_TARGET" "$_CP_RESOLVED"; do
        case "$cand" in "$t"|"$t"/*) return 0 ;; esac
        [ "$cand_res" = "$cand" ] && continue
        case "$cand_res" in "$t"|"$t"/*) return 0 ;; esac
    done
    return 1
}

check_path_in_use() {
    local target="$1" marker canon cid cname src reasons=0 docker_proven=1
    local containers mounts
    # Visible to _check_path_matches via bash's dynamic scoping.
    local _CP_TARGET="$target"
    local _CP_RESOLVED
    _CP_RESOLVED="$(cd "$target" 2>/dev/null && pwd -P || printf '%s' "$target")"

    # / is always in use — nothing may ever get a "free" for it.
    if [ "$_CP_RESOLVED" = "/" ]; then
        printf '/: IN USE (root)\n'
        return 0
    fi

    # The pinned source must survive cleanup even when Docker is stopped.
    if [ -f "$JOBS_FILE" ]; then
        src="$(head -1 "$JOBS_FILE")"
        if [ -n "$src" ] && _check_path_matches "$src"; then
            printf 'in use: %s is the session worktree recorded in %s\n' "$src" "$JOBS_FILE"
            reasons=$((reasons + 1))
        fi
    fi

    # 1. Canonical-checkout markers: this server's own state dir plus any
    #    sibling precis-mcp state dirs (per-worktree servers record theirs
    #    under ~/.cache/precis-mcp-wt/<tree>). The marker kills <path> when
    #    it IS <path> or sits underneath it.
    local -a markers=()
    for marker in "${STATE_DIR}/main-checkout" \
                  "${HOME}/.cache/precis-mcp-http/main-checkout" \
                  "${HOME}/.cache/precis-mcp-"*/main-checkout \
                  "${HOME}/.cache/precis-mcp-wt"/*/main-checkout; do
        [ -f "$marker" ] || continue
        markers+=("$marker")
    done
    for marker in $(printf '%s\n' "${markers[@]+"${markers[@]}"}" | sort -u); do
        canon="$(tr -d '[:space:]' < "$marker")"
        [ -n "$canon" ] || continue
        if _check_path_matches "$canon"; then
            printf 'in use: %s is the canonical main checkout recorded in %s\n' \
                "$canon" "$marker"
            reasons=$((reasons + 1))
        fi
    done

    # 2. Container mounts: deleting a mounted host path breaks the same way
    #    the 2026-10-25 backends did — flag a mount source equal to, or
    #    underneath, <path> on ANY container, not only this family's. An
    #    empty `docker ps` only counts when the call SUCCEEDED; a failed ps
    #    or inspect leaves mounts unverifiable and the verdict drops to
    #    "unknown" below.
    if command -v docker >/dev/null 2>&1; then
        if ! containers="$(docker ps -aq 2>/dev/null)"; then
            printf 'precis-mcp: warning: docker ps failed — container mounts unverifiable\n' >&2
            docker_proven=0
        else
            while IFS= read -r cid; do
                [ -n "$cid" ] || continue
                cname="$(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null || true)"
                if ! mounts="$(docker inspect -f '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' "$cid" 2>/dev/null)"; then
                    printf 'precis-mcp: warning: docker inspect %s failed — its mounts unverifiable\n' "${cname:-$cid}" >&2
                    docker_proven=0
                    continue
                fi
                while IFS= read -r src; do
                    [ -n "$src" ] || continue
                    if _check_path_matches "$src"; then
                        printf 'in use: container %s mounts %s\n' "$cname" "$src"
                        reasons=$((reasons + 1))
                    fi
                done <<< "$mounts"
            done <<< "$containers"
        fi
    else
        # No docker binary → the mounts are unverifiable the same as a
        # failed ps: a marker may still prove the path in use, but
        # nothing can prove it free.
        printf 'precis-mcp: warning: docker not on PATH — container mounts unchecked\n' >&2
        docker_proven=0
    fi

    if [ "$reasons" -gt 0 ]; then
        printf '%s: IN USE (%d reference(s))\n' "$_CP_RESOLVED" "$reasons"
        return 0
    fi
    if [ "$docker_proven" -ne 1 ]; then
        printf '%s: unknown — container mounts unverifiable\n' "$_CP_RESOLVED"
        return 1
    fi
    printf '%s: free — no marker or mount references it\n' "$_CP_RESOLVED"
    return 10
}

if [ "$MODE" = check_path ]; then
    CHECK_PATH="${2:-}"
    if [ -z "$CHECK_PATH" ]; then
        echo "precis-mcp: --check-path needs a path argument" >&2
        exit 2
    fi
    check_path_in_use "$CHECK_PATH"
    exit $?
fi

# --- serialise concurrent runs ---------------------------------------------
# Twelve sessions can start within the same second; without a lock they race
# to `docker run` the same name and eleven fail noisily. mkdir is the atomic
# primitive available everywhere (macOS ships no flock(1)). The holder file
# records pid+host: a DEAD holder's lock is reclaimed at once, a LIVE one is
# never touched no matter how long it holds — a recreate keeps the lock for
# minutes (READY_TIMEOUT + the drain), which is exactly the window the old
# 2-minute mtime break fired inside, and the two concurrent --recreate runs
# it let through tore down each other's new colour (gr529876). The rules and
# holder format mirror scripts/lib/lock-holder.sh; inlined because the
# installed copy of this script is standalone.
LOCK="${TMPDIR:-/tmp}/${NAME}-ensure.lock"
# The age bound covers only what the pid check cannot judge: a holder written
# from another host, or a run killed between mkdir and the holder write.
LOCK_MAX_AGE_MIN=10

_lock_pid() {
    sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' "$1/holder" 2>/dev/null || true
}
# `kill -0` alone reads a live pid owned by another user as dead (EPERM);
# EPERM means the process exists, only ESRCH means it is gone.
_lock_pid_alive() {
    local err
    if err="$(LC_ALL=C kill -0 "$1" 2>&1)"; then return 0; fi
    case "$err" in *"not permitted"*) return 0 ;; *) return 1 ;; esac
}
# 0 = the lock may be reclaimed, 1 = a live holder: wait it out.
_lock_reclaimable() {
    local pid host
    pid="$(_lock_pid "$1")"
    host="$(sed -n 's/.*host=\([^[:space:]][^[:space:]]*\).*/\1/p' "$1/holder" \
        2>/dev/null || true)"
    if [ -n "$host" ] && [ "$host" != "$(hostname -s 2>/dev/null || echo unknown)" ]; then
        # A foreign pid means nothing here; age is the only signal.
        [ -n "$(find "$1" -maxdepth 0 -mmin "+$LOCK_MAX_AGE_MIN" 2>/dev/null)" ]
        return
    fi
    if [ -n "$pid" ]; then
        ! _lock_pid_alive "$pid"
        return
    fi
    [ -n "$(find "$1" -maxdepth 0 -mmin "+$LOCK_MAX_AGE_MIN" 2>/dev/null)" ]
}
# Restore <aside> at <dir> only while the path is free. `mv` onto an existing
# dir NESTS rather than fails, so a mkdir that lands between the free check
# and the move is answered by pulling the nested dir back out.
_lock_put_back() {
    local aside="$1" dir="$2" inner="$2/${1##*/}"
    [ -e "$dir" ] && return 1
    mv "$aside" "$dir" 2>/dev/null || true
    [ -d "$inner" ] && mv "$inner" "$aside" 2>/dev/null || true
    [ ! -d "$aside" ]
}
# Remove a held lock dir — only the exact instance inspected, and only when
# it is still reclaimable. `rm -rf "$LOCK"` between the staleness read and the
# next mkdir deletes the lock a racing run just took; `mv` pins the instance,
# the re-judge decides under the same rule, a live one goes back.
_lock_steal() {
    local aside="${1%/}.stale.$$" stray
    # A stealer killed between its mv and re-judge leaves the dir it pinned
    # under <dir>.stale.<pid>: restore a live one, reap a reclaimable one.
    for stray in "${1%/}.stale."*; do
        [ -d "$stray" ] || continue
        if _lock_reclaimable "$stray"; then
            rm -rf "$stray" 2>/dev/null || true
        else
            _lock_put_back "$stray" "$1" || true
        fi
    done
    mv "$1" "$aside" 2>/dev/null || return 1
    if _lock_reclaimable "$aside"; then
        rm -rf "$aside" 2>/dev/null || true
        return 0
    fi
    _lock_put_back "$aside" "$1" \
        || note "lock: $1 held a LIVE run after all; it survives displaced at $aside"
    return 1
}

tries=200   # a SessionStart hook waits out an in-flight swap, then yields
case "$MODE" in
    # A destructive mode gets seconds — long enough for a finishing hook —
    # then a named refusal: proceeding is how the two --recreate collided.
    recreate|recreate_proxy|migrate) tries=30 ;;
esac
tries="${PRECIS_MCP_ENSURE_LOCK_TRIES:-$tries}"   # rig hook
got_lock=false
for _ in $(seq 1 "$tries"); do
    if mkdir "$LOCK" 2>/dev/null; then
        printf '%s pid=%s host=%s mode=%s\n' "$PWD" "$$" \
            "$(hostname -s 2>/dev/null || echo unknown)" "$MODE" \
            > "$LOCK/holder" 2>/dev/null || true
        # Release only our own lock: a displaced-then-retaken dir is not ours.
        trap '[ "$(_lock_pid "$LOCK")" = "$$" ] && rm -rf "$LOCK" 2>/dev/null || true' EXIT
        got_lock=true
        break
    fi
    _lock_reclaimable "$LOCK" && _lock_steal "$LOCK" || true
    sleep 0.3
done
if ! $got_lock; then
    held_by="$(cat "$LOCK/holder" 2>/dev/null || true)"
    case "$MODE" in
        recreate|recreate_proxy|migrate)
            cat >&2 <<EOF
precis-mcp: --$(printf '%s' "$MODE" | tr '_' '-') refused: ${LOCK} is held by a live run
  (${held_by:-holder unknown}); a second swap would tear down its new colour.
  Re-run once it exits — the lock releases on its own.
EOF
            exit 3 ;;
        *)  # Another hook is mid-recreate (a drain can take STOP_TIMEOUT).
            # Proceeding unlocked would race it; it will finish.
            echo "precis-mcp: another ensure holds ${LOCK}" \
                "(${held_by:-holder unknown}); leaving it to that run" >&2
            exit 0 ;;
    esac
fi

# A non-canonical run must not even move the served clone: the guard goes
# before follow_prod, under the lock, before any docker call.
require_canonical_checkout
if [ -e "$JOBS_FILE" ] || [ -L "$JOBS_FILE" ] || [ -e "$JOBS_REQUIRED" ]; then
    load_jobs_profile
    touch "$JOBS_REQUIRED"
fi

# An explicit checkout override that is missing (or not a checkout) is a
# misconfig, never a fallback: substituting REPO would silently serve the
# wrong tree, and mounting the missing path lets docker create it as an
# EMPTY dir — the 2026-10-25 crash-loop (gr516960). Refuse with the source
# named. Only the DEFAULT ${REPO}-prod clone keeps its "no clone -> serve
# the main checkout" fallback; --status runs before this and still reports.
if [ -n "${PRECIS_MCP_MAIN:-}" ] && [ ! -d "${PRECIS_MCP_MAIN}/.git" ]; then
    cat >&2 <<EOF
precis-mcp: REFUSING: PRECIS_MCP_MAIN is not a git checkout:
  ${PRECIS_MCP_MAIN}
next= point PRECIS_MCP_MAIN at a real checkout, or unset it to serve ${REPO}.
EOF
    exit 3
fi
if [ -n "${PRECIS_MCP_SRC:-}" ] && [ ! -f "${PRECIS_MCP_SRC}/.git/HEAD" ] && [ ! -f "${PRECIS_MCP_SRC}/.git" ]; then
    cat >&2 <<EOF
precis-mcp: REFUSING: PRECIS_MCP_SRC is not a git checkout:
  ${PRECIS_MCP_SRC}
  the served tree must be a checkout or a linked worktree (whose .git is a file).
next= point PRECIS_MCP_SRC at the served clone/worktree, or unset it to serve ${REPO}-prod.
EOF
    exit 3
fi

# Keep the served clone on origin/prod. scripts/deploy moves it only on the
# machine that runs the deploy, so a second machine hosting this server
# served a stale sha while deploys ran elsewhere (06e3f3d7 under a 0dc5e6a0
# prod, 2026-10-02). Following the ref works wherever the deploy ran;
# the server's checkout watchdog then drains and restarts onto it. At most one
# fetch a minute: twelve sessions starting together must not fetch twelve times.
follow_prod() {
    [ -z "$JOBS_SHA" ] || return 0
    [ "$SRC_REPO" != "$REPO" ] || return 0
    # A worktree server serves the tree as it is; moving it would detach the
    # developer's branch (worktree mode, header).
    [ -z "${PRECIS_MCP_WORKTREE:-}" ] || return 0
    local stamp="${STATE_DIR}/.prod-fetched" want have
    mkdir -p "$STATE_DIR"
    if [ -n "$(find "$stamp" -mmin -1 2>/dev/null)" ]; then
        return 0
    fi
    touch "$stamp"
    git -C "$SRC_REPO" fetch -q origin prod 2>/dev/null || return 0
    want="$(git -C "$SRC_REPO" rev-parse FETCH_HEAD)"
    have="$(git -C "$SRC_REPO" rev-parse HEAD)"
    [ "$want" != "$have" ] || return 0
    if git -C "$SRC_REPO" checkout -q --detach "$want" 2>/dev/null; then
        echo "precis-mcp: prod clone ${have:0:8} → ${want:0:8} (origin/prod)" >&2
    else
        echo "precis-mcp: prod clone NOT moved to ${want:0:8} — local edits in ${SRC_REPO}?" >&2
    fi
}
follow_prod

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    [ -z "$JOBS_SHA" ] || jobs_refuse "pinned image unavailable"
    cat >&2 <<EOF
precis-mcp: image '$IMAGE' not found. Build it (also needed after any
dependency change in pyproject.toml — the image carries the venv, /app
carries only the source):

  cd $REPO && scripts/build-image precis-dev && docker tag precis-dev ${IMAGE}

(scripts/build-image bakes the autocatpath commit uv.lock pins as
AUTOCATPATH_REV; a bare \`docker build\` falls back to catpath main, which
runs ahead of the pin and bakes the wrong engine. After a rebuild, run
scripts/mcp-image-refresh.)
EOF
    exit 2
fi
if ! docker image inspect "$CADDY_IMAGE" >/dev/null 2>&1; then
    echo "precis-mcp: proxy image '${CADDY_IMAGE}' not present; pulling the pinned image" >&2
    docker pull "$CADDY_IMAGE" >&2
fi

if [ -z "$JOBS_SHA" ]; then
    mint_token
    TOKEN="$(cat "$TOKEN_FILE")"
fi

# The database node is cluster topology and this file is public: its name comes
# from the environment or ${SECRETS}/PRECIS_MCP_DB_HOST, never from the repo.
# The container reaches it by name, mapped to its Tailscale IP via --add-host.
DB_HOST="${PRECIS_MCP_DB_HOST:-}"
if [ -z "$DB_HOST" ] && [ -s "${SECRETS}/PRECIS_MCP_DB_HOST" ]; then
    DB_HOST="$(head -1 "${SECRETS}/PRECIS_MCP_DB_HOST")"
fi
if [ -z "$DB_HOST" ]; then
    echo "precis-mcp: database node not named. Put its Tailscale hostname in" \
        "${SECRETS}/PRECIS_MCP_DB_HOST (or PRECIS_MCP_DB_HOST)." >&2
    exit 3
fi
DB_IP="${PRECIS_MCP_DB_IP:-}"
if [ -z "$DB_IP" ]; then
    TS="$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)"
    DB_IP="$("$TS" ip -4 "$DB_HOST" 2>/dev/null | head -1 || true)"
fi
if [ -z "$DB_IP" ]; then
    echo "precis-mcp: cannot resolve ${DB_HOST}'s Tailscale IP — is Tailscale up?" >&2
    exit 3
fi

# gr458350: secrets reach the container as files under /run/precis-secrets
# (not /secrets: docker-entrypoint.sh exports every file there as env), never as -e
# values (those print in docker-inspect output, ps and /proc/<pid>/environ).
# precis reads PRECIS_DATABASE_URL and PRECIS_MCP_TOKEN from
# PRECIS_SECRETS_FILE_DIR, and the API keys through get_secret's file layer.
# The DSN is rewritten for the container, so this is a copy, not a mount of
# ${SECRETS}. Built in a staging dir and synced into the mounted one only when
# it differs, so an unchanged run never touches the live files. Both colours
# mount the same directory.
SECRETS_OUT="${STATE_DIR}/secrets"
SECRETS_NEW="${STATE_DIR}/secrets.new"
# The md vector cache (~19k vectors) used to live in the container's writable
# layer, so every recreate threw it away and re-warmed for tens of minutes
# with the embedder saturated. Both colours mount it; during a swap the two
# overlap for the new one's start-up.
CACHE_DIR="${STATE_DIR}/cache"
# Per-slice bearer-token registry (gr543694): run_slice on this host mints
# one grant file per slice session here (the bearer's SHA-256 digest, mode
# 644 — not a credential) and deletes it at poll; the backend mounts the dir
# read-only and validates td<id>.<hex> bearers against those digests. Its
# mere existence is the handshake run_slice checks before minting.
SLICE_TOKEN_DIR="${STATE_DIR}/slice-tokens"
mkdir -p "$CACHE_DIR" "$CADDY_DIR" "$SLICE_TOKEN_DIR"
# The minting worker may be a different user from the one running this
# server (a Mac slice host: the launchd `deploy` service account; same
# `staff` group). Group-writable + setgid, so its grants land here and
# stay group-owned; the backend reads the dir, never the worker's home.
chmod g+ws "$SLICE_TOKEN_DIR"
# uv's cache, so a fresh container's prepare step is not a cold download.
# A named volume, not a host bind: tens of thousands of cache files on the
# virtiofs share are the file-handle load that panicked a dev machine on
# 2026-10-02. Docker seeds an empty named volume from the image's copy.
UV_CACHE_VOLUME="${NAME}-uv-cache"
dir_hash() {
    # Names and contents, so an added or removed key counts as a change.
    (cd "$1" && for f in *; do if [ -f "$f" ]; then printf '%s\0' "$f"; cat "$f"; fi; done) \
        | shasum -a 256 | cut -c1-16
}
if [ -n "$JOBS_SHA" ]; then
    # Keep both colours on the explicitly provisioned session database.
    SECRETS_HASH="$(dir_hash "$SECRETS_OUT")"
    TOKEN="$SECRETS_HASH"
else
    DB_URL="$(sed "s#@host.docker.internal:#@${DB_HOST}:#" "${SECRETS}/PRECIS_DATABASE_URL")"
    (
        umask 077
        rm -rf "$SECRETS_NEW"
        mkdir -p "$SECRETS_OUT" "$SECRETS_NEW"
        printf '%s\n' "$DB_URL" > "${SECRETS_NEW}/PRECIS_DATABASE_URL"
        printf '%s\n' "$TOKEN" > "${SECRETS_NEW}/PRECIS_MCP_TOKEN"
        for name in PERPLEXITY_API_KEY SEMANTIC_SCHOLAR_API_KEY WOLFRAM_APP_ID \
                    EPO_OPS_CLIENT_KEY EPO_OPS_CLIENT_SECRET; do
            if [ -s "${SECRETS}/${name}" ]; then
                cp "${SECRETS}/${name}" "${SECRETS_NEW}/${name}"
            fi
        done
    )
    SECRETS_HASH="$(dir_hash "$SECRETS_NEW")"
fi

sync_secrets() {
    [ -z "$JOBS_SHA" ] || return 0
    # Rewrite the mounted directory in place (it is a directory bind mount, so
    # new files and renames show up inside the running container).
    local f
    for f in "$SECRETS_OUT"/*; do
        [ -e "$f" ] || continue
        [ -e "${SECRETS_NEW}/$(basename "$f")" ] || rm -f "$f"
    done
    for f in "$SECRETS_NEW"/*; do
        mv -f "$f" "${SECRETS_OUT}/$(basename "$f")"
    done
    rm -rf "$SECRETS_NEW"
}

# Sizing for ~12 concurrent sessions (spec §Sizing). One tool permit per
# session so no session's search queues behind another's; the DB pool must stay
# above that, with headroom for the background embedder/md-index warmups.
TOOL_CONCURRENCY="${PRECIS_MCP_TOOL_CONCURRENCY:-12}"
POOL_MIN="${PRECIS_DB_POOL_MIN_SIZE:-4}"
POOL_MAX="${PRECIS_DB_POOL_MAX_SIZE:-16}"

# Extra python-kind roots for this host: one `alias:/absolute/host/path` per
# line in ${STATE_DIR}/python-roots (# comments allowed). Per-host so the
# public repo names no machine's layout. Each is mounted read-only at
# /roots/<alias>; a change alters the container spec, so the next run
# recreates (blue-green) on its own.
# What /main mounts: REPO (resolved at the top, ${STATE_DIR}/main-checkout
# included); PRECIS_MCP_MAIN overrides it for a test rig. A missing one is
# already refused above; this recheck only catches a checkout deleted
# mid-run — refuse rather than let docker mount an empty dir (gr516960).
MAIN_CHECKOUT="${PRECIS_MCP_MAIN:-$REPO}"
if [ ! -d "${MAIN_CHECKOUT}/.git" ]; then
    cat >&2 <<EOF
precis-mcp: REFUSING: the /main checkout is not a git checkout:
  ${MAIN_CHECKOUT}
next= re-run once the checkout exists again; it was valid when this run started.
EOF
    exit 3
fi

PY_ROOTS="precis:/app,main:/main"
EXTRA_MOUNTS=()
# Container paths that must show .py files once the backend serves —
# check_python_root_mounts inspects them after a start so a bind mount of
# a host dir the docker VM does not share (empty inside, gr520147) is
# named loudly instead of surfacing as a bare 0-file corpus.
PY_ROOT_CHECKS=(/src /main)
if [ -f "${STATE_DIR}/python-roots" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%%#*}"
        line="$(printf '%s' "$line" | tr -d '[:space:]')"
        [ -n "$line" ] || continue
        root_name="${line%%:*}"
        root_path="${line#*:}"
        if ! [[ "$root_name" =~ ^[a-z][a-z0-9_-]*$ ]] || [ "$root_name" = precis ] \
            || [ "$root_name" = main ] || [ "${root_path:0:1}" != / ] || [ ! -d "$root_path" ]; then
            note "python-roots: skipping '${line}' (want name:/existing/dir, name not precis/main)"
            continue
        fi
        PY_ROOTS="${PY_ROOTS},${root_name}:/roots/${root_name}"
        EXTRA_MOUNTS+=(-v "${root_path}:/roots/${root_name}:ro")
        PY_ROOT_CHECKS+=("/roots/${root_name}")
    done < "${STATE_DIR}/python-roots"
fi

# The installed `precis` CLI is a third copy of the code (gr520147): `precis`
# serves the image and `main` the checkout, but neither is the venv this
# host's console script runs. Resolve its package dir by asking the console
# script's own shebang interpreter (never PATH alone — `command -v precis`
# can hit a shim or a stale symlink), then COPY it into the ensure state
# dir and mount the copy read-only at /roots/cli/precis: the discovered
# path can live outside the dirs the docker VM shares with the host (colima
# shares $HOME; a venv outside it is not), and such a bind mount comes up
# EMPTY inside the container — the first cli root mounted exactly that and
# indexed zero files while reporting a healthy-looking alias. The copy
# refreshes when the source's content hash moves (a `precis` upgrade) or
# the source path changes; a failed copy falls back to the direct mount
# with a note. The signature also reaches the backend as the
# precis.cli_sig label: the refresh REPLACES cli-python-root's inode, so
# without a spec change the running backend keeps a bind mount on the
# deleted directory — empty on virtiofs, gr520147 all over again. The
# extra path level keeps qualnames `precis.*` —
# _qualname_for_file names the top package after its directory, so
# `cli::precis.<mod>.<sym>` lines up with `main::precis.<mod>.<sym>`.
# A `cli` line in python-roots wins; PRECIS_MCP_CLI_PYTHON=<interpreter>
# overrides discovery, =off disables. Every outcome logs — a silent
# fallthrough is how the empty mount shipped unnoticed.
cli_sig=""
case ",${PY_ROOTS}," in
    *,cli:*) : ;; # operator-defined cli root wins
    *)
        cli_setting="${PRECIS_MCP_CLI_PYTHON:-auto}"
        if [ "${cli_setting}" = off ]; then
            log "python-roots: no cli root (PRECIS_MCP_CLI_PYTHON=off)"
        else
            cli_py="" cli_why=""
            if [ "${cli_setting}" = auto ]; then
                cli_bin="$(command -v precis 2>/dev/null || true)"
                if [ -n "${cli_bin}" ]; then
                    cli_py="$(head -n 1 "${cli_bin}" 2>/dev/null | sed -n 's|^#!\([^[:space:]]*\).*|\1|p')"
                    [ -n "${cli_py}" ] || cli_why="${cli_bin} has no interpreter shebang"
                else
                    cli_why="no 'precis' console script on PATH"
                fi
            else
                cli_py="${cli_setting}"
            fi
            cli_pkg=""
            if [ -n "${cli_py}" ]; then
                if [ -x "${cli_py}" ]; then
                    cli_pkg="$("${cli_py}" -c 'import os, precis; print(os.path.dirname(precis.__file__))' 2>/dev/null || true)"
                    if [ -z "${cli_pkg}" ]; then
                        cli_why="no importable precis package for ${cli_py}"
                    elif [ ! -d "${cli_pkg}" ]; then
                        cli_why="imported precis is not a directory: ${cli_pkg}"
                        cli_pkg=""
                    fi
                else
                    cli_why="interpreter ${cli_py} is not executable"
                fi
            fi
            if [ -z "${cli_pkg}" ]; then
                if [ "${cli_setting}" = auto ]; then
                    log "python-roots: no cli root (${cli_why})"
                else
                    note "PRECIS_MCP_CLI_PYTHON: no cli root (${cli_why})"
                fi
            else
                cli_state="${STATE_DIR}/cli-python-root"
                cli_stamp="${cli_state}/.source"
                # Staging dirs a run killed mid-copy leaves behind.
                rm -rf "${cli_state}".new.* 2>/dev/null || true
                # __pycache__/.pyc are excluded from the signature: our own
                # `import precis` probe can (re)write them, which would force
                # a recopy on every run without ever changing served content.
                # find -L signs the same tree cp -RL copies — a symlink's
                # target content — so a re-pointed symlink moves the sig.
                # An empty signature (no hasher on the host, or a failed
                # pipeline under pipefail) is the direct mount below, never
                # an abort of the ensure.
                if command -v shasum >/dev/null 2>&1; then
                    cli_sig="$(cd "${cli_pkg}" && find -L . -type f \
                        ! -name '*.pyc' ! -path '*/__pycache__/*' -print0 \
                        | sort -z | xargs -0 shasum -a 256 2>/dev/null \
                        | shasum -a 256 | cut -d' ' -f1)" || cli_sig=""
                elif command -v sha256sum >/dev/null 2>&1; then
                    cli_sig="$(cd "${cli_pkg}" && find -L . -type f \
                        ! -name '*.pyc' ! -path '*/__pycache__/*' -print0 \
                        | sort -z | xargs -0 sha256sum 2>/dev/null \
                        | sha256sum | cut -d' ' -f1)" || cli_sig=""
                fi
                if [ -z "${cli_sig}" ]; then
                    note "python-roots: cannot sign ${cli_pkg} (no shasum/sha256sum, or the hash pipeline failed)"
                elif [ "$(cat "${cli_stamp}" 2>/dev/null)" != "${cli_pkg} ${cli_sig}" ]; then
                    cli_new="${cli_state}.new.$$"
                    rm -rf "${cli_new}"
                    if mkdir -p "${cli_new}" \
                        && cp -RL "${cli_pkg}" "${cli_new}/precis" 2>/dev/null; then
                        rm -rf "${cli_state}"
                        mv "${cli_new}" "${cli_state}"
                        printf '%s %s\n' "${cli_pkg}" "${cli_sig}" > "${cli_stamp}"
                        log "python-roots: refreshed cli copy from ${cli_pkg}"
                    else
                        rm -rf "${cli_new}"
                        if [ -d "${cli_state}/precis" ]; then
                            note "python-roots: refresh from ${cli_pkg} FAILED; keeping the previous copy (stale)"
                        fi
                    fi
                fi
                if [ -n "${cli_sig}" ] && [ -d "${cli_state}/precis" ]; then
                    # The state dir is under $HOME — inside every docker
                    # VM's host share on the dev machines.
                    cli_mount="${cli_state}:/roots/cli"
                else
                    cli_mount="${cli_pkg}:/roots/cli/precis"
                    note "python-roots: no state copy of ${cli_pkg};" \
                        "mounting the host path directly (mounts EMPTY if the docker VM does not share it)"
                fi
                PY_ROOTS="${PY_ROOTS},cli:/roots/cli"
                EXTRA_MOUNTS+=(-v "${cli_mount}:ro")
                PY_ROOT_CHECKS+=("/roots/cli")
                log "python-roots: cli -> ${cli_mount%%:*} (installed precis CLI)"
            fi
        fi
        ;;
esac

# Kind-surface env from cluster topology (gr489468): this container is the
# same `route`/`protein`/`pathway` mint surface as the gateway's precis-web,
# but its env was hand-listed — so create {"path": "route/put", "engine": "aizynth"} was
# refused here while the gateway worked. scripts/lib/cluster-topology.sh
# renders the same PRECIS_{CHEM,BIO,FOLD,AUTOCATPATH,DFT}* vars the plist
# template emits, from `precis_capabilities` in the gitignored overlay
# (deploy/inventory/group_vars/all/) — never a committed node literal.
# Sourced from the REPO checkout, not the script's own directory: the
# installed copy lives outside the repo. A missing overlay or an older REPO
# without the lib leaves the kinds dark — a SessionStart-path failure here
# must degrade, never abort the ensure.
TOPO_ENVS=()
if [ -f "${REPO}/scripts/lib/cluster-topology.sh" ]; then
    # shellcheck disable=SC1091
    . "${REPO}/scripts/lib/cluster-topology.sh"
    while IFS= read -r kv; do
        [ -n "$kv" ] && TOPO_ENVS+=(-e "$kv")
    done < <(topology_surface_env 2>/dev/null || true)
fi

# Worktree mode (header): the container learns its tree name, and the schema
# gate refuses rather than warns. Both arrays stay empty/unchanged otherwise,
# so the shared server's container spec (and its recreate hash) is untouched.
SCHEMA_GATE=warn
WT_ENVS=()
if [ -n "${PRECIS_MCP_WORKTREE:-}" ]; then
    SCHEMA_GATE=refuse
    # Pinned off: settings.auto_migrate beats a `refuse` gate, and a tree's
    # own migrate.py must never be able to migrate prod from a laptop.
    WT_ENVS+=(-e "PRECIS_MCP_WORKTREE=${PRECIS_MCP_WORKTREE}" -e PRECIS_AUTO_MIGRATE=0)
fi

ENVS=(
    -e PRECIS_SECRETS_FILE_DIR=/run/precis-secrets
    -e PRECIS_ROOT=/data/notes
    -e PRECIS_PYTHON_ROOTS="${PY_ROOTS}"
    -e PRECIS_PYTHON_WORKTREES=wt:/main
    -e PRECIS_PYTHON_GITDIR_MAP="${MAIN_CHECKOUT}:/main"
    -e PRECIS_MD_ROOTS=repo:/app,main:/main
    -e PRECIS_EMBEDDER=remote
    # Inbound citer chase (td489406): PaperHandler marks read papers
    # INBOUND:pending only when this is on. A constant, so the spec hash is
    # stable across runs (one recreate when first added). Kill: set to 0.
    -e PRECIS_INBOUND_CHASE_ENABLED=1
    -e PRECIS_EMBEDDER_URL=http://host.docker.internal:8181
    -e PRECIS_MCP_TOOL_CONCURRENCY="${TOOL_CONCURRENCY}"
    -e PRECIS_DB_POOL_MIN_SIZE="${POOL_MIN}"
    -e PRECIS_DB_POOL_MAX_SIZE="${POOL_MAX}"
    # This serve launches via `bash -c`, so the docker entrypoint's
    # PRECIS_AUTO_MIGRATE=1 default never reaches it — correct: the laptop
    # must never migrate prod. But a deploy publishes origin/prod before the
    # cluster rollout runs `precis migrate`, so a backend restart in that
    # window (or after a failed rollout) would refuse to boot and leave every
    # session without the MCP. warn keeps it serving read-mostly anyway;
    # precis-status reports the pending count as schema_state. A worktree
    # server refuses instead: a tree carrying a migration prod has not
    # applied must not serve (scripts/dev is the lane for that).
    -e PRECIS_SCHEMA_GATE="${SCHEMA_GATE}"
    # Bounce the server when the source checkout's HEAD moves (ship/sync/qland).
    # Keyed on the resolved sha, NOT mtimes — a git checkout touches every
    # mtime, which is exactly why the install-watchdog arm refuses source trees.
    -e PRECIS_CHECKOUT_WATCHDOG=/src
    # The host paths mounted at /src and /main (gr515239): precis-status shows
    # them as src_host/main_host, so a backend serving a stale second copy
    # names that copy instead of hiding it.
    -e "PRECIS_MCP_SRC_HOST=${SRC_REPO}"
    -e "PRECIS_MCP_MAIN_HOST=${MAIN_CHECKOUT}"
    # The slice-token grant dir run_slice mints into (gr543694); a constant
    # mount path, so the spec hash changes exactly once, at this upgrade.
    -e PRECIS_MCP_SLICE_TOKEN_DIR=/run/precis-slice-tokens
    # Grants expire at the run_slice wall-clock cap (mtime); exporting the
    # same knob keeps the server's TTL identical to the worker's
    # (precis.slice_tokens.grant_ttl_s / run_slice.wall_seconds).
    -e "PRECIS_RUN_SLICE_WALL_S=${PRECIS_RUN_SLICE_WALL_S:-14400}"
    ${WT_ENVS[@]+"${WT_ENVS[@]}"}
    ${TOPO_ENVS[@]+"${TOPO_ENVS[@]}"}
)

# Snapshot the checkout instead of bind-mounting it live. With one long-lived
# process a live mount is actively harmful: a half-applied `git checkout` is a
# half-consistent import tree. /src is the read-only mount, /app the private
# copy the baked editable install already points at. Cost is amortised per
# SERVER lifetime now, not per session. Excludes .git (97 MB) and .claude
# (6.9 GB of sibling worktrees) — neither is importable source.
#
# The image carries the venv, /app only the source, so a deploy can outrun the
# image two ways, and the prepare step closes both, each behind a stamp in the
# venv so an unchanged tree costs two sha256s:
#   - A new or bumped dependency (numba, 2026-10-02: the child crash-looped on
#     ModuleNotFoundError until a manual image rebuild). When uv.lock changes,
#     dry-run the image's own locked sync; run it only if the plan adds a
#     package or changes a version (same-version reinstalls — one cu13 wheel
#     shows up in every plan — are not worth a download on the restart path).
#     --inexact removes nothing; autocatpath is skipped because it comes from
#     the private catpath repo, which needs a token the container lacks.
#   - New entry points: the venv is a path-editable install, so new modules
#     import from /app but entry points stay at the image build's. When
#     pyproject.toml changes, reinstall the project metadata (--no-deps, ~4 s).
# A dependency failure stops prepare before the child starts and says to
# rebuild the image (a dep with no wheel needs the builder's compiler).
# Every run also overwrites a prepare-status-<colour>.json marker in the
# mounted cache so `precis-status` can show a degraded dep sync — the
# docker log line was previously the only place that failure surfaced
# (gr529877). Keyed on PRECIS_MCP_COLOUR: both colours share the mounted
# cache, so one shared name let the standby's in-progress marker read as
# the live backend's state (gr550038).
#
# PID 1 is precis.mcp_supervisor (gr459481): it binds the port once and runs
# `precis serve --fd` as a child, re-running the prepare step before each one,
# so a watchdog restart replaces the child while connections wait in the listen
# backlog instead of being refused. It runs from its own directory (never
# from /app, which every child start wipes) and changes only on a container
# recreate. A checkout without the supervisor falls back to the old launch.
RUN_CMD='set -e
cat > /tmp/precis-prepare.sh <<"PREP"
set -e
t0=$SECONDS
# A status marker precis-status in the serve child surfaces
# (install_watchdog.read_prepare_status): same server-state dir as the
# last-exit breadcrumb, inside the mounted ~/.cache/precis. Overwritten
# every run — "degraded" with the reason when a step below could not
# reconcile the venv with the checkout, "ok" otherwise (gr529877: a
# failed dep sync used to live only in docker logs). Best-effort — a
# status note must never break the prepare. The name is keyed on
# PRECIS_MCP_COLOUR because both colours mount this dir: an unkeyed file
# reported the standby prepare as the live backend state (gr550038).
# No single quotes anywhere in this body — it lives inside the
# single-quoted RUN_CMD, where each one silently ends the literal
# (bash -n caught the comment apostrophe; code quotes would have been
# eaten at container start just the same).
prep_status_file="${XDG_CACHE_HOME:-${HOME}/.cache}/precis/server-state/prepare-status${PRECIS_MCP_COLOUR:+-${PRECIS_MCP_COLOUR}}.json"
prep_issues=""
note_issue() { prep_issues="${prep_issues:+${prep_issues}; }$1"; }
write_prepare_status() {
  local esc
  mkdir -p "${prep_status_file%/*}" 2>/dev/null || return 0
  [ -w "${prep_status_file%/*}" ] || return 0
  rm -f "$prep_status_file" 2>/dev/null || true
  esc="$(printf %s "$prep_issues" | tr "\n" " " | sed -e "s/\\\\/\\\\\\\\/g" -e "s/\"/\\\\\"/g")"
  if [ -n "$prep_issues" ]; then
    printf "{\"written_at\":\"%s\",\"state\":\"degraded\",\"detail\":\"%s\"}\n" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$esc" >"$prep_status_file" 2>/dev/null || true
  else
    printf "{\"written_at\":\"%s\",\"state\":\"ok\"}\n" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$prep_status_file" 2>/dev/null || true
  fi
}
# A crash under set -e (the tar copy most of all) must not leave a stale
# "ok" standing: plant the unfinished marker up front, overwrite below.
prep_issues="prepare did not finish"
write_prepare_status
prep_issues=""
rm -rf /app/* /app/.[!.]* 2>/dev/null || true
tar -C /src --exclude=./.git --exclude=./.claude --exclude=./.venv \
    --exclude=./node_modules -cf - . | tar -C /app -xf -
t1=$SECONDS
lstamp=/opt/venv/.precis-uvlock.sha256
lwant="$(sha256sum /app/uv.lock | cut -d" " -f1)"
if [ "$(cat "$lstamp" 2>/dev/null)" != "$lwant" ]; then
  sync=(uv sync --frozen --no-install-project --all-extras --no-dev --inexact
        --no-install-package autocatpath)
  # A failed dry-run must not read as "nothing new": that would stamp the
  # lock and skip the sync until uv.lock next changes.
  if ! plan="$(cd /app && "${sync[@]}" --dry-run 2>&1)"; then
    note_issue "dependency dry-run FAILED: $(printf "%s" "$plan" | tail -1)"
    write_prepare_status
    echo "precis-prepare: dependency dry-run FAILED: $(printf "%s" "$plan" | tail -1) — rebuild the image with scripts/mcp-image-refresh" >&2
    exit 1
  else
    adds="$(printf "%s\n" "$plan" | sed -n "s/^ + //p" | sort)"
    drops="$(printf "%s\n" "$plan" | sed -n "s/^ - //p" | sort)"
    new="$(comm -23 <(printf "%s\n" "$adds") <(printf "%s\n" "$drops") | sed "/^$/d")"
  fi
  if [ -z "$new" ]; then
    printf "%s\n" "$lwant" > "$lstamp"
  elif (cd /app && "${sync[@]}" --quiet); then
    printf "%s\n" "$lwant" > "$lstamp"
    echo "precis-prepare: synced dependencies from uv.lock:" $new >&2
  else
    note_issue "dependency sync FAILED (wanted: $new)"
    write_prepare_status
    echo "precis-prepare: dependency sync FAILED (wanted:" $new ") — rebuild the image with scripts/mcp-image-refresh" >&2
    exit 1
  fi
fi
# The sync above skips autocatpath (the image bakes it), so a lock bump never
# reaches the venv by itself: warn when the baked commit is not the pinned one.
lockrev="$(sed -n "/^name = \"autocatpath\"\$/,/^source = /s/^source = .*#\([0-9a-f]\{7,40\}\)\".*/\1/p" /app/uv.lock | head -1)"
haverev="$(cat /opt/venv/lib/python*/site-packages/autocatpath-*.dist-info/direct_url.json 2>/dev/null | sed -n "s/.*\"commit_id\": *\"\([0-9a-f]*\)\".*/\1/p" | head -1)"
if [ -n "$lockrev" ] && [ "$haverev" != "$lockrev" ]; then
  note_issue "autocatpath SKEW: image has ${haverev:-unknown}, uv.lock pins $lockrev"
  echo "precis-prepare: autocatpath SKEW: image has ${haverev:-unknown}, uv.lock pins $lockrev — run scripts/mcp-image-refresh" >&2
fi
t2=$SECONDS
stamp=/opt/venv/.precis-pyproject.sha256
want="$(sha256sum /app/pyproject.toml | cut -d" " -f1)"
if [ "$(cat "$stamp" 2>/dev/null)" != "$want" ]; then
  if uv pip install --quiet --python /opt/venv/bin/python --no-deps -e /app; then
    printf "%s\n" "$want" > "$stamp"
    echo "precis-prepare: reinstalled project metadata (pyproject $want)" >&2
  else
    note_issue "metadata reinstall FAILED; entry points may be stale"
    echo "precis-prepare: metadata reinstall FAILED; entry points may be stale" >&2
  fi
fi
write_prepare_status
# One line per child start: where a slow start spent its time.
echo "precis-prepare: copy $((t1-t0))s, deps $((t2-t1))s, metadata $((SECONDS-t2))s" >&2
PREP
if [ -f /src/src/precis/mcp_supervisor.py ] && [ -f /src/src/precis/mcp_liveness.py ]; then
  rm -rf /tmp/precis-supervisor && mkdir -p /tmp/precis-supervisor
  cp /src/src/precis/mcp_supervisor.py /src/src/precis/mcp_liveness.py /tmp/precis-supervisor/
  exec /opt/venv/bin/python /tmp/precis-supervisor/mcp_supervisor.py --host 0.0.0.0 --port '"${BACKEND_PORT}"' \
      --prepare "bash /tmp/precis-prepare.sh" \
      -- precis serve --transport streamable-http --fd "{fd}"
fi
bash /tmp/precis-prepare.sh
exec precis serve --transport streamable-http --host 0.0.0.0 --port '"${BACKEND_PORT}"

# Rig hooks (refused on the live name above): a fake backend replaces the
# server so the proxy and the swap can be tested without the image or the DB.
RUN_CMD="${PRECIS_MCP_RUN_CMD:-$RUN_CMD}"
ENTRYPOINT="${PRECIS_MCP_ENTRYPOINT:-/usr/local/bin/docker-entrypoint.sh}"

# No -p: only the proxy publishes a host port. The backends are reachable by
# container name on ${NET}.
RUN_ARGS=(
    --restart unless-stopped
    --network "$NET"
    # The cli copy's content signature: a `precis` upgrade refreshes the
    # copy by replacing the directory, and the sig in the spec is what
    # makes that a recreate instead of a stale (or empty) mount.
    --label "precis.cli_sig=${cli_sig}"
    --add-host "${DB_HOST}:${DB_IP}"
    --add-host host.docker.internal:host-gateway
    -v "${HOME}/work/corpus:/data/corpus:ro"
    -v "${HOME}/work:/data/notes:ro"
    -v "${SRC_REPO}:/src:ro"
    # Live main checkout (read-only) so a qland is visible via the python/md
    # kinds before a deploy; roots main:/main in ENVS above.
    -v "${MAIN_CHECKOUT}:/main:ro"
    -v "${SECRETS_OUT}:/run/precis-secrets:ro"
    -v "${SLICE_TOKEN_DIR}:/run/precis-slice-tokens:ro"
    -v "${CACHE_DIR}:/home/precis/.cache/precis"
    -v "${UV_CACHE_VOLUME}:/home/precis/.cache/uv"
    ${EXTRA_MOUNTS[@]+"${EXTRA_MOUNTS[@]}"}
    "${ENVS[@]}"
    ${JOBS_ARGS[@]+"${JOBS_ARGS[@]}"}
    --entrypoint "$ENTRYPOINT"
)

# A named, non-ephemeral container pins its spec at CREATION: `docker restart`
# will not pick up a changed sizing knob. Stamp a hash of everything that goes
# into creation and recreate on mismatch. The token is in it because the
# supervisor's liveness probe reads it once, at container start.
ENV_HASH="$(
    { printf '%s\0' "${RUN_ARGS[@]}" "$IMAGE" "$RUN_CMD" "$TOKEN"
      docker image inspect -f '{{.Id}}' "$IMAGE"
    } | shasum -a 256 | cut -c1-16
)"

# The proxy's creation spec; a mismatch is reported, never acted on (see
# --recreate-proxy).
PROXY_SPEC="$(printf '%s\0' "$CADDY_IMAGE" "$PORT" "$NET" "$BACKEND_PORT" "$CADDY_MOUNT" | shasum -a 256 | cut -c1-16)"

# --- the proxy ----------------------------------------------------------------

# Rig hook PRECIS_MCP_CADDY_EXTRA: extra lines inside the site block.
caddyfile_for() {
    cat <<EOF
{
	auto_https off
	admin localhost:2019
}

:${BACKEND_PORT} {
	handle /proxy-health {
		respond "ok" 200
	}
	handle {
		# lb_try_duration retries DIAL failures only (refused, name not yet
		# resolvable) for 60 s, so a request arriving while a backend is coming
		# up waits instead of failing; a request a backend accepted is never
		# replayed. request_buffers: a retry re-sends the request body, and
		# Caddy 2.8 cannot unless it buffered it (without it the retry that
		# finally dials fails 502 "invalid Read on closed Body", measured).
		# MCP calls are small; a body over the limit streams and cannot be
		# retried. flush_interval -1 passes the SSE stream unbuffered. Host,
		# Authorization and Mcp-Session-Id reach the backend unchanged.
		reverse_proxy ${1}:${BACKEND_PORT} {
			lb_try_duration 60s
			lb_try_interval 500ms
			request_buffers 8MB
			flush_interval -1
			transport http {
				dial_timeout 2s
			}
		}
	}
${PRECIS_MCP_CADDY_EXTRA:-}
}
EOF
}

# caddy validate on a file in ${CADDY_DIR}: inside the running proxy, else in a
# throwaway container with the same mount.
caddy_validate() {
    local f="$1"
    if running "$PROXY"; then
        docker exec "$PROXY" caddy validate --config "${CADDY_MOUNT}/${f}" --adapter caddyfile 2>&1
    else
        docker run --rm -v "${CADDY_DIR}:${CADDY_MOUNT}:ro" "$CADDY_IMAGE" \
            caddy validate --config "${CADDY_MOUNT}/${f}" --adapter caddyfile 2>&1
    fi
}

# Point the proxy at ${1} (a container name), keeping the old config live on any
# failure. The new file is validated BEFORE it replaces anything; the swap is an
# atomic `mv` in the same directory (the directory, not the file, is mounted, so
# the proxy sees the replacement); `caddy reload` is graceful; if it fails the
# old file is restored (a failed reload leaves the old config running).
switch_proxy() {
    local upstream="$1" from="$2" to="$3" tmp out
    tmp="Caddyfile.new.$$"
    caddyfile_for "$upstream" > "${CADDY_DIR}/${tmp}"
    if ! out="$(caddy_validate "$tmp")"; then
        rm -f "${CADDY_DIR:?}/${tmp:?}"
        printf '%s\n' "$out" >&2
        note "proxy: caddy validate REJECTED the new config; NOT switching, the old config and backend ${from} stay live"
        return 1
    fi
    if [ -f "$CADDYFILE" ]; then
        cp -p "$CADDYFILE" "${CADDYFILE}.prev"
    fi
    mv -f "${CADDY_DIR}/${tmp}" "$CADDYFILE"
    if ! out="$(docker exec "$PROXY" caddy reload --config "${CADDY_MOUNT}/Caddyfile" --adapter caddyfile 2>&1)"; then
        printf '%s\n' "$out" >&2
        if [ -f "${CADDYFILE}.prev" ]; then
            mv -f "${CADDYFILE}.prev" "$CADDYFILE"
        fi
        note "proxy: caddy reload FAILED; restored the old Caddyfile, the old config and backend ${from} stay live"
        return 1
    fi
    printf '%s\n' "$to" > "$STATE_BACKEND"
    log "proxy: ${from}→${to} $(now)"
    echo "precis-mcp: proxy switched ${from}→${to}" >&2
}

create_proxy() {  # $1 = container name; created, not started
    docker create \
        --name "$1" \
        --label "precis.proxy_spec=${PROXY_SPEC}" \
        --label "precis.invoker=$0 pid=$$ ppid=$PPID cwd=$PWD" \
        --restart unless-stopped \
        --network "$NET" \
        -p "127.0.0.1:${PORT}:${BACKEND_PORT}" \
        -v "${CADDY_DIR}:${CADDY_MOUNT}:ro" \
        --tmpfs /data --tmpfs /config \
        "$CADDY_IMAGE" \
        caddy run --config "${CADDY_MOUNT}/Caddyfile" --adapter caddyfile >/dev/null
}

start_proxy() {  # start $PROXY and wait for Caddy's own health answer
    local i
    # Colima's port forwarder can take a moment to release the port after the
    # previous holder stopped, and a start that races it fails: retry.
    for i in $(seq 1 15); do
        if docker start "$PROXY" >/dev/null 2>&1; then break; fi
        if [ "$i" -ge 15 ]; then
            echo "precis-mcp: proxy ${PROXY} will not start:" >&2
            docker start "$PROXY" >&2 || true
            return 1
        fi
        sleep 1
    done
    for _ in $(seq 1 60); do
        [ "$(http_code 2 "http://127.0.0.1:${PORT}/proxy-health")" = 200 ] && return 0
        sleep 0.5
    done
    echo "precis-mcp: proxy ${PROXY} started but /proxy-health does not answer on 127.0.0.1:${PORT}:" >&2
    docker logs --tail 30 "$PROXY" >&2 || true
    return 1
}

ensure_network() {
    local out
    docker network inspect "$NET" >/dev/null 2>&1 && return 0
    if [ -n "${PRECIS_MCP_NET_SUBNET:-}" ]; then
        docker network create --subnet "$PRECIS_MCP_NET_SUBNET" "$NET" >/dev/null
        return
    fi
    if out="$(docker network create "$NET" 2>&1)"; then
        return 0
    fi
    # Every compose test stack on a busy dev machine holds a network, and the
    # daemon's default address pools hold about thirty ("all predefined address
    # pools have been fully subnetted", seen 2026-10-03 with 30 present). An
    # explicit subnet does not draw on those pools.
    case "$out" in
        *"fully subnetted"*)
            echo "precis-mcp: docker has no free default network pool; using ${NET_FALLBACK_SUBNET}" \
                "(override with PRECIS_MCP_NET_SUBNET)" >&2
            docker network create --subnet "$NET_FALLBACK_SUBNET" "$NET" >/dev/null ;;
        *)  printf '%s\n' "$out" >&2; return 1 ;;
    esac
}

# Create the proxy if missing; start it if stopped; otherwise leave it alone.
# A spec difference (new pinned image, new port) is reported, never applied.
ensure_proxy() {
    ensure_network
    if [ ! -f "$CADDYFILE" ]; then
        caddyfile_for "$(bname "$(live_colour)")" > "${CADDYFILE}.init"
        mv -f "${CADDYFILE}.init" "$CADDYFILE"
    fi
    if ! exists "$PROXY"; then
        create_proxy "$PROXY"
        start_proxy
        note "proxy: created ${PROXY} on 127.0.0.1:${PORT} (${CADDY_IMAGE})"
    elif ! running "$PROXY"; then
        start_proxy
        note "proxy: ${PROXY} was stopped; started it"
    elif [ "$(label_of "$PROXY" precis.proxy_spec)" != "$PROXY_SPEC" ]; then
        echo "precis-mcp: ${PROXY} was created with a different spec than this script pins;" \
            "leaving it running. Replace it in a named window with --recreate-proxy." >&2
    fi
}

# The one remaining port gap: stop-to-bind of the proxy container. Named
# window only. Everything but the container itself is state on disk.
do_recreate_proxy() {
    trap '' HUP INT TERM
    ensure_network
    local next="${PROXY}-next"
    docker rm -f "$next" >/dev/null 2>&1 || true
    create_proxy "$next"
    if exists "$PROXY"; then
        docker stop -t 10 "$PROXY" >/dev/null 2>&1 || true
        docker rm -f "$PROXY" >/dev/null 2>&1 || true
    fi
    docker rename "$next" "$PROXY"
    start_proxy
    note "proxy: recreated ${PROXY} (${CADDY_IMAGE}) $(now)"
}

# --- the backends -------------------------------------------------------------

create_backend() {  # $1 = colour; created and started, not yet verified
    # Defense in depth: the container being created must not outlive a
    # canonical check (gr515239); cheap, the marker exists by now.
    require_canonical_checkout
    local name
    name="$(bname "$1")"
    docker rm -f "$name" >/dev/null 2>&1 || true
    # Docker seeds a new named volume from the image's ~/.cache/uv only at
    # creation. Volumes made before the image carried that dir (gr529877) —
    # or filled while something ran as root — keep root-owned files a bare
    # chown of the volume root cannot reach (the dep sync died on
    # sdists-v9/.git, one level down). -R walks the cache: metadata only,
    # seconds even when warm, and only at backend create, never per respawn.
    if [ -z "${PRECIS_MCP_RUN_CMD:-}" ]; then
        docker run --rm --user 0 --entrypoint chown -v "${UV_CACHE_VOLUME}:/c" "$IMAGE" -R precis: /c
    fi
    docker create \
        --name "$name" \
        --label "precis.env_hash=${ENV_HASH}" \
        --label "precis.colour=$1" \
        --label "precis.invoker=$0 pid=$$ ppid=$PPID cwd=$PWD" \
        -e "PRECIS_MCP_COLOUR=$1" \
        "${RUN_ARGS[@]}" \
        "$IMAGE" \
        bash -c "$RUN_CMD" >/dev/null
    docker start "$name" >/dev/null
    log "backend: started ${name} env=${ENV_HASH} $(now)"
}

# A bind mount of a host dir the docker VM does not share comes up EMPTY
# inside the container — the python kind then serves a healthy-looking
# alias with a 0-file corpus (gr520147's cli root). Once a backend
# answers ready, find one .py under each mounted source path; a root with
# none is named loudly. Detection only — the fix is mounting a state-dir
# copy (cli) or a path the VM shares (operator roots).
PY_ROOT_CHECK_TIMEOUT=10
# The check runs inside wait_backend_ready; a `docker exec` against a
# wedged daemon or container would hang the whole ensure there. Bound it:
# `timeout` where the host ships it (macOS does not), else a background
# exec killed after the same limit.
bounded_docker_exec() {
    local name="$1" pid killer rc
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "${PY_ROOT_CHECK_TIMEOUT}" docker exec "$name" "$@"
        return
    fi
    docker exec "$name" "$@" &
    pid=$!
    ( sleep "${PY_ROOT_CHECK_TIMEOUT}"; kill -9 "$pid" 2>/dev/null ) &
    killer=$!
    wait "$pid" 2>/dev/null
    rc=$?
    kill "$killer" 2>/dev/null || true
    wait "$killer" 2>/dev/null || true
    if [ "$rc" -eq 124 ] || [ "$rc" -gt 128 ]; then
        note "python-roots: docker exec ${name} timed out after ${PY_ROOT_CHECK_TIMEOUT}s"
    fi
    return "$rc"
}
check_python_root_mounts() {
    local name="$1" r
    for r in "${PY_ROOT_CHECKS[@]+"${PY_ROOT_CHECKS[@]}"}"; do
        if ! bounded_docker_exec "$name" sh -c \
            "find '$r' -name '*.py' -print -quit 2>/dev/null | grep -q ."; then
            note "python-roots: ${r} has NO .py files inside ${name} — its host dir is probably not shared into the docker VM"
        fi
    done
}

# Wait (bounded) for backend ${1} to answer 401. On failure print its logs.
prepare_logs() {
    # Container stderr is otherwise hidden on a successful detached start.
    docker logs "$1" 2>&1 | sed -n '/^precis-prepare:/p' >&2 || true
}

# A 401 alone cannot prove the candidate recognises prompt jobs or can
# read the worker registry. Keep the current colour if either check fails.
check_jobs_runtime() {
    [ -n "$JOBS_SHA" ] || return 0
    local PY_ROOT_CHECK_TIMEOUT=45
    bounded_docker_exec "$1" /opt/venv/bin/python -c '
from precis.runtime import build_runtime
from precis.workers.job_types import get_job_type
if get_job_type("llm_task") is None:
    raise SystemExit(1)
runtime = build_runtime(boot_writes=False)
try:
    body, error = runtime.dispatch_with_status("get", {"kind": "job", "id": "/workers"})
    if error or not body:
        raise SystemExit(1)
finally:
    if runtime.store:
        runtime.store.close()
' >/dev/null 2>&1 || {
        note "cluster-jobs: $1 failed llm_task registration or worker registry read"
        return 1
    }
}
wait_backend_ready() {
    local name="$1" deadline code
    deadline=$(( $(date +%s) + READY_TIMEOUT ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if ! running "$name"; then
            prepare_logs "$name"
            echo "precis-mcp: ${name} exited before it answered:" >&2
            docker logs --tail 40 "$name" >&2 || true
            return 1
        fi
        code="$(probe_backend "$name")"
        if [ "$code" = 401 ]; then
            prepare_logs "$name"
            check_python_root_mounts "$name"
            check_jobs_runtime "$name" || return 1
            return 0
        fi
        sleep 1
    done
    prepare_logs "$name"
    echo "precis-mcp: ${name} did not answer 401 within ${READY_TIMEOUT}s; its log:" >&2
    docker logs --tail 40 "$name" >&2 || true
    return 1
}

drain_backend() {  # stop (drain) then remove backend ${1}
    local name="$1"
    exists "$name" || return 0
    log "drain: stopping ${name} (stop -t ${STOP_TIMEOUT}) $(now)"
    # SIGTERM reaches the supervisor, which forwards it to the serve child
    # as SIGHUP (drain, then exit); `-t` bounds the drain.
    docker stop -t "$STOP_TIMEOUT" "$name" >/dev/null 2>&1 || true
    docker rm -f "$name" >/dev/null 2>&1 || true
    log "drain: ${name} stopped and removed $(now)"
}

respawn_child() {
    # SIGHUP the supervisor's serve child: it drains its in-flight calls and
    # exits 0, and the supervisor starts the next generation on the port it
    # still holds. (A child predating the drain handler just dies of SIGHUP,
    # which the supervisor also treats as a restart.)
    local name pid
    name="$(bname "$(live_colour)")"
    pid="$(docker exec "$name" bash -c '
        for d in /proc/[0-9]*; do
            read -r _ _ _ ppid _ < "$d/stat" 2>/dev/null || continue
            [ "$ppid" = 1 ] || continue
            grep -qaz -x serve "$d/cmdline" 2>/dev/null && echo "${d#/proc/}"
        done' 2>/dev/null | head -1)"
    if [ -z "$pid" ]; then
        echo "precis-mcp: no serve child found in ${name} (mid-respawn?); not signalled" >&2
        return 1
    fi
    docker exec "$name" bash -c "kill -HUP $pid"
    echo "precis-mcp: respawning ${name}'s server child (pid ${pid})" >&2
}

# Blue-green: start the other colour, prove it serves, swap the proxy, drain the
# old. Any failure before the swap leaves the old backend live and exits 1.
recreate_backend() {
    local live next lname nname
    live="$(live_colour)"; next="$(other_colour "$live")"
    lname="$(bname "$live")"; nname="$(bname "$next")"
    sync_secrets
    # A hook killed mid-swap must not leave a half-done state: ignore the
    # signals a hook timeout or a closed terminal sends (SIG_IGN survives exec,
    # so the docker CLI calls ignore them too).
    trap '' HUP INT TERM
    create_backend "$next"
    if ! wait_backend_ready "$nname"; then
        docker rm -f "$nname" >/dev/null 2>&1 || true
        note "backend: ${nname} never became ready; NOT switching, ${lname} stays live"
        exit 1
    fi
    if ! switch_proxy "$nname" "$live" "$next"; then
        docker logs --tail 20 "$nname" >&2 || true
        docker rm -f "$nname" >/dev/null 2>&1 || true
        exit 1
    fi
    drain_backend "$lname"
    echo "precis-mcp: started ${nname} behind 127.0.0.1:${PORT} (env ${ENV_HASH})" >&2
}

# One-time cutover from the single-container layout (a container named ${NAME}
# publishing the port). The one gap in this design: the old container holds the
# port until it has drained, so the dark window is drain-end to proxy start —
# the same kind as the old recreate, once. The proxy is created before the old
# container stops so its start is as short as it can be.
do_migrate() {
    trap '' HUP INT TERM
    note "migrate: ${NAME} (single container) -> ${PROXY} + ${NAME}-a $(now)"
    ensure_network
    printf 'a\n' > "$STATE_BACKEND"
    caddyfile_for "$(bname a)" > "${CADDYFILE}.init"
    mv -f "${CADDYFILE}.init" "$CADDYFILE"
    sync_secrets
    docker rm -f "${NAME}-next" >/dev/null 2>&1 || true
    create_backend a
    if ! wait_backend_ready "$(bname a)"; then
        docker rm -f "$(bname a)" >/dev/null 2>&1 || true
        note "migrate: ${NAME}-a never became ready; the old ${NAME} is untouched and still serving"
        exit 1
    fi
    docker rm -f "$PROXY" >/dev/null 2>&1 || true
    create_proxy "$PROXY"
    log "migrate: stopping legacy ${NAME} $(now)"
    docker stop -t "$STOP_TIMEOUT" "$NAME" >/dev/null 2>&1 || true
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    start_proxy
    log "proxy: legacy→a $(now)"
    echo "precis-mcp: migrated; ${PROXY} on 127.0.0.1:${PORT}, ${NAME}-a live (env ${ENV_HASH})" >&2
}

# --- main ---------------------------------------------------------------------

if is_legacy; then
    if [ "$MODE" = migrate ] || [ "$MODE" = recreate ]; then
        do_migrate
        exit 0
    fi
    echo "precis-mcp: ${NAME} is still the single-container layout; leaving it serving." \
        "Run '$(basename "$0") --migrate' in a named window to install the proxy." >&2
    exit 0
fi
if [ "$MODE" = migrate ]; then
    echo "precis-mcp: nothing to migrate (no single-container ${NAME})" >&2
    MODE=ensure
fi

ensure_proxy
if [ "$MODE" = recreate_proxy ]; then
    do_recreate_proxy
    exit 0
fi

LIVE="$(live_colour)"
LNAME="$(bname "$LIVE")"
if [ "$MODE" != recreate ] && running "$LNAME" && [ "$(label_of "$LNAME" precis.env_hash)" = "$ENV_HASH" ]; then
    # The secrets label is stamped at creation and not updatable, so the
    # mounted copy is the live record of what the server was given.
    if [ "$(dir_hash "$SECRETS_OUT")" != "$SECRETS_HASH" ]; then
        sync_secrets
        respawn_child || true
    elif [ "$MODE" = restart ]; then
        [ -n "$JOBS_SHA" ] || rm -rf "$SECRETS_NEW"
        respawn_child
    elif [ -z "$JOBS_SHA" ]; then
        rm -rf "$SECRETS_NEW"
    fi
    # A previous swap killed after the reload may have left the old colour up.
    drain_backend "$(bname "$(other_colour "$LIVE")")"
    exit 0
fi

if ! exists "$LNAME"; then
    # Nothing is serving yet (first install): no old backend to protect.
    sync_secrets
    trap '' HUP INT TERM
    create_backend "$LIVE"
    wait_backend_ready "$LNAME" || exit 1
    printf '%s\n' "$LIVE" > "$STATE_BACKEND"
    log "proxy: none→${LIVE} $(now)"
    echo "precis-mcp: started ${LNAME} behind 127.0.0.1:${PORT} (env ${ENV_HASH})" >&2
    exit 0
fi

recreate_backend
