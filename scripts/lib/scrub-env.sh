# shellcheck shell=bash
# scripts/lib/scrub-env.sh — run one host-side command under a scrubbed
# environment (gr8888659). Sourced by scripts/ship.
#
# Ship runs a few host-side helpers that execute the BRANCH's code: the
# checked lane's selector (scripts/impacted-tests imports the branch's
# src/ through `uv run`) and scripts/gen-devin-hooks (`uv run` builds the
# branch's project). A session's ship holds the session's whole
# environment — gh login, ssh agent, maybe a DSN or an LLM key — so those
# helpers get the same scrub the factory lander gives its children
# (land_slice.land_env): an allowlist of NAMES (rule ii, round 7a-2: no
# prefix family — a UV_* family let UV_CONFIG_FILE through), an empty HOME
# of their own, PGPASSFILE=/dev/null, UV_NO_CONFIG=1, an ssh transport with
# no keys or agent, uv's cache and interpreters passed by name from the
# real home, and THE ONE hardened git environment: git's system and global
# config off, system attributes off, and every pair of
# src/precis/data/land-git-config.txt forced through GIT_CONFIG_COUNT. The
# lander's own GIT_CONFIG_COUNT entries are PRESERVED (they come first),
# minus any that could carry a credential or run a program. Ship's own
# pushes and notes keep the session's credentials: they are ship's code,
# not the branch's (gr8888659 7b moves them to main's copy).
#
# WHICH list (round 7a-2 H4): in a land, the LANDER'S TRUSTED copy, named
# by PRECIS_LAND_GIT_CONFIG (an absolute path the lander sets from its own
# checkout / package — never the candidate tree's copy, which the branch
# could change). Only a ship nobody launched as a land (a human's own
# ship, no PRECIS_LAND_GIT_CONFIG) reads this checkout's copy.
#
# Usage: scrub_env_run <command> [args...]   (stdin/stdout/stderr pass through)

_scrub_git_config() {
    if [[ -n "${PRECIS_LAND_GIT_CONFIG:-}" ]]; then
        [[ "$PRECIS_LAND_GIT_CONFIG" == /* ]] || return 1
        printf '%s\n' "$PRECIS_LAND_GIT_CONFIG"
        return 0
    fi
    printf '%s\n' "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/src/precis/data/land-git-config.txt"
}

scrub_env_run() {
    local home rc=0 name i n key value line _SCRUB_GIT_CONFIG
    local -a keep=() gitcfg=()
    _SCRUB_GIT_CONFIG="$(_scrub_git_config)" || {
        printf 'scrub-env: PRECIS_LAND_GIT_CONFIG=%s is not an absolute path — refusing\n' \
            "${PRECIS_LAND_GIT_CONFIG:-}" >&2
        return 1
    }
    [[ -r "$_SCRUB_GIT_CONFIG" ]] || {
        printf 'scrub-env: %s is unreadable — refusing to run a host helper without the land git hardening\n' \
            "$_SCRUB_GIT_CONFIG" >&2
        return 1
    }
    home="$(mktemp -d "${TMPDIR:-/tmp}/precis-scrub-home.XXXXXX")" || return 1
    mkdir -m 700 "${home}/.docker" \
        && printf '{"cliPluginsExtraDirs": ["%s"]}\n' \
            "${DOCKER_CONFIG:-${HOME}/.docker}/cli-plugins" >"${home}/.docker/config.json"
    while IFS= read -r name; do
        case "$name" in
            PATH | USER | LOGNAME | SHELL | TERM | LANG | LC_ALL | LC_CTYPE | TMPDIR | TZ | DOCKER_HOST) ;;
            GIT_AUTHOR_NAME | GIT_AUTHOR_EMAIL | GIT_COMMITTER_NAME | GIT_COMMITTER_EMAIL) ;;
            GIT_NO_REPLACE_OBJECTS | GIT_CEILING_DIRECTORIES) ;;
            PRECIS_GATE_DOCKER_HOST | PRECIS_GATE_SLOTS | PRECIS_TEST_NPROC | PRECIS_SHIP_VERBOSE) ;;
            PRECIS_DOCKER_DISK_CHECK | PRECIS_ROUND_STATE_ROOT) ;;
            UV_CACHE_DIR | UV_OFFLINE | UV_PYTHON | UV_PYTHON_INSTALL_DIR | UV_PROJECT_ENVIRONMENT) ;;
            COLIMA_HOME | COLIMA_PROFILE | PYTHONDONTWRITEBYTECODE) ;;
            *) continue ;;
        esac
        case "$name" in
            *TOKEN* | *SECRET* | *PASSW* | *CREDENTIAL* | *_KEY* | *_DSN* | *DATABASE* \
                | *_URL* | *OAUTH* | *PRIVATE* | *BEARER* | *COOKIE* | *_PEM* | *_CERT*)
                continue ;;
        esac
        keep+=("${name}=${!name}")
    done < <(compgen -e)
    # the lander's GIT_CONFIG_COUNT pairs first (kept, renumbered), minus a
    # key that could carry a credential or name a program to run
    n=0
    local have="${GIT_CONFIG_COUNT:-0}"
    if [[ "$have" =~ ^[0-9]+$ ]]; then
        for ((i = 0; i < have; i++)); do
            key="GIT_CONFIG_KEY_${i}"
            value="GIT_CONFIG_VALUE_${i}"
            key="${!key:-}"
            value="${!value:-}"
            [[ -n "$key" ]] || continue
            case "$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]')" in
                credential* | *extraheader* | *askpass* | *sshcommand* | *helper* | *proxy* | include*)
                    continue ;;
            esac
            gitcfg+=("GIT_CONFIG_KEY_${n}=${key}" "GIT_CONFIG_VALUE_${n}=${value}")
            n=$((n + 1))
        done
    fi
    # then the ONE shared list, forced
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%%#*}"
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -n "$line" && "$line" == *=* ]] || continue
        gitcfg+=("GIT_CONFIG_KEY_${n}=${line%%=*}" "GIT_CONFIG_VALUE_${n}=${line#*=}")
        n=$((n + 1))
    done <"$_SCRUB_GIT_CONFIG"
    env -i "${keep[@]+"${keep[@]}"}" \
        "${gitcfg[@]+"${gitcfg[@]}"}" \
        GIT_CONFIG_COUNT="$n" \
        HOME="$home" \
        DOCKER_CONFIG="${home}/.docker" \
        PGPASSFILE=/dev/null \
        GIT_CONFIG_NOSYSTEM=1 \
        GIT_CONFIG_GLOBAL=/dev/null \
        GIT_ATTR_NOSYSTEM=1 \
        GIT_TERMINAL_PROMPT=0 \
        GCM_INTERACTIVE=never \
        UV_NO_CONFIG=1 \
        DOCKER_HOST="${PRECIS_GATE_DOCKER_HOST:-${DOCKER_HOST:-}}" \
        GIT_SSH_COMMAND='ssh -F /dev/null -o IdentityAgent=none -o IdentitiesOnly=yes -o IdentityFile=/dev/null -o BatchMode=yes' \
        UV_CACHE_DIR="${UV_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME}/.cache}/uv}" \
        UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-${XDG_DATA_HOME:-${HOME}/.local/share}/uv/python}" \
        "$@" || rc=$?
    # this call's own mktemp home, by the exact path it created (rule iv)
    rm -rf "$home"
    return "$rc"
}
