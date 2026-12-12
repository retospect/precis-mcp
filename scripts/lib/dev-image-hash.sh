#!/usr/bin/env bash
# shellcheck shell=bash
# bash 3.2 floor (stock macOS): no declare -A, mapfile, ${x,,}, &>, |&, coproc, globstar — tests/test_bash32_gotchas.py
# scripts/lib/dev-image-hash.sh — combined sha256 of uv.lock + docker/Dockerfile.
#
# Sourced by scripts/build-image to stamp the `precis.dev_inputs_sha256` label
# on `precis-dev` (and ready for Step B's scripts/test gate check so build and
# check always compute the exact same digest). Hashing both files catches a
# Dockerfile-only change (e.g. removing hardcoded tool pins while uv.lock stays
# identical) that the lock-only `precis.uv_lock_sha256` label cannot see.

# shellcheck disable=SC2034  # sourced constant for callers (build-image, Step B scripts/test)
DEV_IMAGE_INPUTS_LABEL="precis.dev_inputs_sha256"

_dev_image_sha256_cmd() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$@"
    elif command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$@"
    else
        echo "ERR: neither shasum nor sha256sum found on PATH" >&2
        return 1
    fi
}

dev_image_sha256_file() {
    local path="$1"
    if [[ ! -f "$path" ]]; then
        echo "ERR: dev_image_sha256_file: missing file: $path" >&2
        return 1
    fi
    _dev_image_sha256_cmd "$path" | awk '{print $1}'
}

dev_image_inputs_sha256() {
    local root="${1:-.}"
    local lock_sha df_sha
    lock_sha="$(dev_image_sha256_file "${root}/uv.lock")" || return 1
    df_sha="$(dev_image_sha256_file "${root}/docker/Dockerfile")" || return 1
    printf 'uv.lock:%s\ndocker/Dockerfile:%s\n' "$lock_sha" "$df_sha" \
        | _dev_image_sha256_cmd | awk '{print $1}'
}
