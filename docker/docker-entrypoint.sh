#!/usr/bin/env bash
# The CLI decides which commands need a database, including offline preflight.
set -e

for var in PRECIS_DATABASE_URL PRECIS_ROOT PRECIS_EMBEDDER; do
    file_var="${var}_FILE"
    file="${!file_var:-/secrets/$var}"
    if [[ -f "$file" && -r "$file" ]]; then
        value="$(cat "$file")"
        export "$var=$value"
    fi
done

export PRECIS_AUTO_MIGRATE="${PRECIS_AUTO_MIGRATE:-0}"
exec "$@"
