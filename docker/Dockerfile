# syntax=docker/dockerfile:1.7
# precis-mcp — multi-stage Dockerfile
#
# Stage layout (top → bottom):
#
#   premodels    — placeholder for the model-cache seed image. Defaults
#                  to an empty scratch FS; override at build time with
#                  `--build-context premodels=docker-image://precis-mcp:premodels`
#                  to seed Stage `models` from a prior image.
#
#   deps         — /opt/venv populated from pyproject.toml + uv.lock.
#                  Inputs: lockfile only. Source edits don't touch this.
#
#   models       — Marker (surya) + bge-m3 weights baked under
#                  /opt/precis/models/. With a premodels seed, the bake
#                  no-ops. Inputs: deps + bake-models.py + the seed.
#
#   builder      — precis-mcp itself installed into deps' venv (snapshot
#                  install for runtime). Inputs: models + full repo.
#
#   system-base  — minimal runtime apt stack + precis user + entrypoint
#                  script. Shared base for the runtime and dev images.
#                  Source-independent — cached unless the runtime apt
#                  list or UID/GID changes.
#
#   runtime      — production image. system-base + COPY venv from
#                  builder + COPY models from models. ENTRYPOINT
#                  `precis serve`.
#
#   dev-system   — dev apt stack (psql, graphviz, plantuml, jre) + node
#                  + claude-code + uv. Source-independent — cached
#                  unless the dev apt list / node / claude pin changes.
#
#   dev-venv     — runtime venv + dev Python tools (pytest, ruff, mypy,
#                  …). Source-independent — cached unless pyproject /
#                  uv.lock / the dev pip list changes.
#
#   dev          — final dev image. dev-system + COPY dev-venv +
#                  COPY models + COPY source + editable install of
#                  precis-mcp. The source COPY and editable install
#                  are the only steps that invalidate on every source
#                  edit; everything upstream stays cached.
#
# Build the prod image:
#   docker build --target runtime -t precis-mcp:latest -f docker/Dockerfile .
#
# Build the dev image:
#   docker build --target dev -t precis-mcp:dev -f docker/Dockerfile .
#
# Build context is the precis-mcp repo root. Builds native to the host
# (ARM64 on Apple Silicon, AMD64 on intel hosts); multi-arch via
# `docker buildx --platform` for release builds. See
# docs/runbooks/dev-image-rebuild.md (multi-stage layout, premodels
# seed mechanism, image lineages).

# PYTHON_IMAGE is overridable so a deploy can substitute a registry mirror
# (e.g. mirror.gcr.io/library/python) when Docker Hub is unreachable
# (gr307314); the digest pin makes the substitution byte-identical.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG PYTHON_DIGEST=sha256:d193c6f51a7dbd10395d6328de3a7edb0516fb0608ca138036576f574c3e07d2
# pg_dump source for the dev image (stage `pgclient`, gr8888249).
ARG PGCLIENT_IMAGE=pgvector/pgvector:pg17-bookworm
ARG PGCLIENT_DIGEST=sha256:0a878d7e36210c23fc5a08d526a399a0c27726ac33e739e3dbfc78f5dea106ba
ARG UV_VERSION=0.11.14
# Git source for the dev image (stage `git-build`): Debian bookworm ships
# git 2.39.5 (< 2.40, missing `git merge-tree --merge-base`, which skips ~38
# tests in tests/test_ship_release.py), bookworm-backports carries no `git`
# package, and Debian trixie's `git` requires libc6 >= 2.38 (bookworm has
# 2.36). Floor is 2.43.0 (oldest git on any production worker); build the
# pinned upstream kernel.org tarball (sha256-verified) against the bookworm
# base so libc and runtime libraries match on both amd64 and aarch64.
ARG GIT_VERSION=2.47.3
ARG GIT_SHA256=9c2eb1250781b3e5bfef098572d07fdf132d67e6c065e4307332ade9819a1501
# Ripgrep source for the dev image (stage `dev-system`): Debian bookworm ships
# ripgrep 13.0.0 (< 15.0.0), which does not apply the repo root `.rgignore`
# when passed a subdirectory path argument (`rg --files src/precis_web/static`,
# fixed in ripgrep 15.0.0 / BUG #829), failing tests/test_rgignore.py. Install
# the sha256-verified static musl release archive from BurntSushi/ripgrep
# (15.2.0 ships official musl archives for both x86_64 and aarch64, so glibc
# 2.36 in bookworm is never a constraint).
ARG RIPGREP_VERSION=15.2.0
ARG RIPGREP_SHA256_AMD64=33e15bcf1624b25cdd2a55813a47a2f95dbe126268203e76aa6a585d1e7b149c
ARG RIPGREP_SHA256_ARM64=800b1e7206afe799dfb5a6901f23147cfaabe0e52210538100f61e86e1740915

# Default empty stage for `premodels`. Override at build time with
# --build-context premodels=docker-image://precis-mcp:premodels
# (or similar) to seed the model cache from a prior image and skip
# the multi-GB HF / datalab download. See Stage `models` below.
FROM scratch AS premodels

# Default empty stage for `tblite-wheel` — same pattern as `premodels`.
# Override with `--build-context tblite-wheel=<dir>` holding the
# wheelhouse wheel (scripts/build-tblite-wheel;
# deploy/playbooks/33-precis-agent-image.yml stages it from the
# controller's `tblite_wheel` var) to give the linux-aarch64
# serve/agent image its GFN2 backend. Absent ⇒ the stage mounts empty
# and `deps-lite-xtb` no-ops on it — the credential-less GHCR build
# and a bare `docker build` stay green with the old no-tblite posture.
FROM scratch AS tblite-wheel

# =============================================================================
# Stage: deps — install dependencies from the lockfile into /opt/venv.
# Inputs are ONLY pyproject.toml + uv.lock — touching any `.py` under
# `src/precis/**` does NOT invalidate this layer, so the ~1.5 GB model
# bake in Stage `models` also stays cached across source edits.
# =============================================================================
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS deps

# UV_NO_GITHUB_FAST_PATH=1: uv's GitHub fast path resolves git deps through
# api.github.com / raw.githubusercontent.com UNAUTHENTICATED — those 404 on a
# private repo (catpath, gr514979) and burn the 60-req/h anonymous API quota
# on public ones, before uv falls back to git anyway. Forcing the plain git
# transport sends every fetch through the credential helper instead. A
# full-sha `rev` never consults the API; non-sha refs (e.g. AUTOCATPATH_REV's
# `main` fallback) do — the env covers both. Inherited by every FROM-deps
# stage below (models / builder / dev-venv — incl. the autocatpath install).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_COLOR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_GITHUB_FAST_PATH=1

ARG UV_VERSION
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
        git \
    && pip install --no-cache-dir "uv==${UV_VERSION}"

WORKDIR /build/precis-mcp
# Copy ONLY the dep manifests — these are what invalidate the deps cache.
COPY pyproject.toml uv.lock /build/precis-mcp/

# Install every locked dep into /opt/venv, but NOT precis-mcp itself
# (--no-install-project). Stage `builder` does that on top.
#
# PRECIS_DEPS_EXTRAS selects which extras sync. The default is every extra
# MINUS `catalyst`/`catalyst-gpu`: their `autocatpath` resolves from the
# PRIVATE retospect/catpath repo ([tool.uv.sources]), so a credential-less
# build — publish.yml's public GHCR image — must not request it at all
# (publish.yml run 38545276118 died at this layer on "could not read
# Username for 'https://github.com'"). Same subtraction check.yml makes.
# The private dev image build (docker/dev/compose.yaml args, driven by
# scripts/build-image) overrides the arg back to `--all-extras`; it keeps
# the gh_token secret below — same credential-helper exposure, never
# embedded in a layer — because that sync does fetch catpath.
ARG PRECIS_DEPS_EXTRAS="--all-extras --no-extra catalyst --no-extra catalyst-gpu"
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    --mount=type=secret,id=gh_token,required=false \
    if [ -s /run/secrets/gh_token ]; then \
        export GIT_CONFIG_COUNT=1 \
            GIT_CONFIG_KEY_0="credential.https://github.com.helper" \
            GIT_CONFIG_VALUE_0='!f() { echo username=x-access-token; echo "password=$(cat /run/secrets/gh_token)"; }; f'; \
    fi; \
    uv venv /opt/venv && \
    uv sync --frozen --no-install-project ${PRECIS_DEPS_EXTRAS}

# Marker writes GoNotoCurrent into site-packages/static/fonts/ on first
# converter construction (see marker/util.py:download_font). Pre-populate
# it here so the venv COPYed into runtime already has the font and the
# unprivileged ``precis`` user never tries to write into the read-only
# venv at runtime.
RUN /opt/venv/bin/python -c "from marker.util import download_font; download_font()"

# =============================================================================
# Stage: models — pre-populate the HuggingFace cache with the model
# weights precis loads at runtime (Marker surya stack + BAAI/bge-m3).
#
# Inputs: the `deps` venv only. Source edits under src/precis/** do NOT
# invalidate this layer — only marker-pdf / sentence-transformers
# version bumps or model ID changes force a re-download. See
# docs/runbooks/dev-image-rebuild.md (the model seed mechanism).
# =============================================================================
FROM deps AS models

# Two caches to populate:
#   * HF_HOME — sentence-transformers / huggingface_hub. Holds bge-m3.
#   * MODEL_CACHE_DIR — surya / datalab. Holds the Marker layout, OCR
#     detection / recognition, table-rec, and ocr-error-detection
#     models (~1.5 GB; downloaded from s3://models.datalab.to, not HF).
# surya reads MODEL_CACHE_DIR directly off the env via pydantic-settings
# (see surya/settings.py: `MODEL_CACHE_DIR: str = ...`).
ENV HF_HOME=/opt/precis/models/hf \
    MODEL_CACHE_DIR=/opt/precis/models/datalab/models

# Seed marker + HF caches from a prior image via the `premodels` build
# context BEFORE running bake-models.py. snapshot_download / create_model_dict
# are both idempotent — they no-op when the cache is already populated.
# This dodges the multi-hour silent hang on bge-m3 shard fetch through HF.
# Pass `--build-context premodels=docker-image://precis-mcp:premodels`
# (or any image with /opt/precis/models populated) to skip the download.
# The bind mount keeps the seed root out of the resulting image layers.
# With no premodels context the scratch stage supplies an empty filesystem.
RUN --mount=type=bind,from=premodels,target=/tmp/premodels-root \
    mkdir -p "${HF_HOME}" "${MODEL_CACHE_DIR}" && \
    if [ -d /tmp/premodels-root/opt/precis/models ]; then \
        cp -r /tmp/premodels-root/opt/precis/models/. /opt/precis/models/; \
    fi
LABEL precis.model_cache_only=1
COPY docker/bake-models.py /tmp/bake-models.py
RUN /opt/venv/bin/python /tmp/bake-models.py && \
    rm /tmp/bake-models.py

# =============================================================================
# Stage: builder — install precis-mcp itself on top of cached deps + models.
# This stage's inputs are the full repo, so it reruns on every source edit
# — but the install is cheap (`--no-deps` because all deps already in the
# venv) and the heavy marker/bge-m3 download from Stage `models` is preserved.
# Output is consumed by the `runtime` stage (snapshot install). The `dev`
# stage uses `dev-venv` + an editable install instead, so it doesn't depend
# on builder.
# =============================================================================
FROM models AS builder
LABEL precis.model_cache_only=0

COPY . /build/precis-mcp/
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv pip install --python /opt/venv --no-deps "/build/precis-mcp[all]"

# =============================================================================
# Stage: system-base — shared minimal apt stack + precis user.
# Source-independent: cached unless the runtime apt list or UID/GID changes.
# Consumed by both `runtime` and `dev-system` so the apt layer is computed
# once for both image variants.
# =============================================================================
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS system-base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_COLOR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/opt/venv/bin:${PATH}" \
    HF_HOME="/opt/precis/models/hf" \
    MODEL_CACHE_DIR="/opt/precis/models/datalab/models"

# Runtime libs only (no build-essential).
# ``procps`` ships /usr/bin/pgrep + /usr/bin/ps which the compose
# healthchecks use to verify the long-running CLI loop is still
# resident. python:3.12-slim-bookworm omits procps by default, so
# without this line ``HEALTHCHECK ["CMD","pgrep","-f","..."]`` fails
# with ``executable file not found in $PATH`` on every probe.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        libpq5 \
        ca-certificates \
        tini \
        procps \
        libimage-exiftool-perl

# Non-root user.
#
# UID/GID are build args so the in-container ``precis`` user can match
# the host user that owns bind-mounted directories (~/work, ~/.secrets,
# ~/.claude). On macOS the host is typically 501:20; on Linux dev hosts
# it's often 1000:1000. ``-o`` (--non-unique) on both groupadd and
# useradd is load-bearing: a stock python:3.12-slim-bookworm has GID 20
# already taken (`dialout`), so without ``-o`` the build fails on macOS.
ARG UID=501
ARG GID=20
# ``/home/precis/.cache/uv`` must exist and be precis-owned even though the
# image itself never writes it: deploy/mcp-http mounts a named volume over
# that path, and Docker seeds a *new* named volume's contents and ownership
# from this directory. Absent, the volume root comes up root-owned and the
# session server's runtime dep sync (precis-prepare) dies on permission
# denied — gr529877.
RUN groupadd -g "${GID}" -o precis && \
    useradd -m -u "${UID}" -g "${GID}" -o -s /bin/bash precis && \
    mkdir -p /data /inbox /home/precis/.cache/uv && \
    chown -R precis:precis /data /inbox /home/precis/.cache

# Secrets reader (lives next to this Dockerfile).
COPY docker/docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# =============================================================================
# Stage: runtime — production image. system-base + venv (from builder)
# + models (from models). Lean, no dev tooling.
# =============================================================================
FROM system-base AS runtime

COPY --from=builder /opt/venv /opt/venv

# Baked-in HuggingFace cache (marker surya + bge-m3). ~3.8 GB on disk;
# mmap'd lazily on first embed / first PDF, so RAM behaviour is unchanged
# from the previous lazy-download model. See
# docs/runbooks/dev-image-rebuild.md (the model seed mechanism).
COPY --from=models --chown=precis:precis /opt/precis/models /opt/precis/models

USER precis
WORKDIR /data

# Build metadata. Surfaced by `get {"path": "skill/get", "id": "precis-status"}`.
# `scripts/build-image` fills these from `git rev-parse` / `hostname` etc.
# Defaults to `unknown` so a bare `docker build .` (no --build-arg flags)
# still produces a well-formed status response. Kept here near the end of
# the stage so changed values only invalidate this single ENV layer.
ARG PRECIS_GIT_LAST_TAG=unknown
ARG PRECIS_GIT_SHA=unknown
ARG PRECIS_GIT_SHA_SHORT=unknown
ARG PRECIS_GIT_DIRTY=unknown
ARG PRECIS_GIT_DESCRIBE=unknown
ARG PRECIS_GIT_BRANCH=unknown
ARG PRECIS_BUILD_TIME=unknown
ARG PRECIS_BUILD_HOST=unknown
ARG PRECIS_BUILD_USER=unknown
ENV PRECIS_GIT_LAST_TAG=$PRECIS_GIT_LAST_TAG \
    PRECIS_GIT_SHA=$PRECIS_GIT_SHA \
    PRECIS_GIT_SHA_SHORT=$PRECIS_GIT_SHA_SHORT \
    PRECIS_GIT_DIRTY=$PRECIS_GIT_DIRTY \
    PRECIS_GIT_DESCRIBE=$PRECIS_GIT_DESCRIBE \
    PRECIS_GIT_BRANCH=$PRECIS_GIT_BRANCH \
    PRECIS_BUILD_TIME=$PRECIS_BUILD_TIME \
    PRECIS_BUILD_HOST=$PRECIS_BUILD_HOST \
    PRECIS_BUILD_USER=$PRECIS_BUILD_USER

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["precis", "serve"]

# pg_dump source (gr8888249): pinned by digest like the python base, so every
# host builds byte-identical client bytes; no floating tag can drift a build.
# The suite (bookworm) must equal the base's, test_dockerfile_pg_client.py.
FROM ${PGCLIENT_IMAGE}@${PGCLIENT_DIGEST} AS pgclient

# Git build stage: compile pinned upstream git (>= 2.43.0) against the same
# bookworm base image as dev-system so glibc and shared libraries match while
# keeping gcc/make/dev headers out of dev-system.
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS git-build
ARG GIT_VERSION
ARG GIT_SHA256
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        libcurl4-openssl-dev \
        libexpat1-dev \
        libpcre2-dev \
        libssl-dev \
        perl \
        xz-utils \
        zlib1g-dev
RUN set -eu; \
    url="https://mirrors.edge.kernel.org/pub/software/scm/git/git-${GIT_VERSION}.tar.xz"; \
    curl -fsSL "$url" -o /tmp/git.tar.xz; \
    echo "${GIT_SHA256}  /tmp/git.tar.xz" | sha256sum -c -; \
    tar -xJf /tmp/git.tar.xz -C /tmp; \
    make -C "/tmp/git-${GIT_VERSION}" -j"$(nproc)" \
        prefix=/usr/local \
        NO_TCLTK=1 \
        NO_GETTEXT=1 \
        USE_LIBPCRE2=YesPlease \
        all; \
    make -C "/tmp/git-${GIT_VERSION}" \
        prefix=/usr/local \
        NO_TCLTK=1 \
        NO_GETTEXT=1 \
        USE_LIBPCRE2=YesPlease \
        DESTDIR=/out \
        install; \
    rm -rf /tmp/git.tar.xz "/tmp/git-${GIT_VERSION}"

# =============================================================================
# Stage: dev-system — system-base + dev apt + node + claude-code + uv.
# Source-independent: cached unless the dev apt list, NODE_MAJOR, or
# CLAUDE_CODE_VERSION changes. Sibling of `runtime`, not a child of it,
# so source edits don't invalidate this layer through builder's venv.
# =============================================================================
FROM system-base AS dev-system

ENV UV_PROJECT_ENVIRONMENT=/opt/venv

# Dev system tools. (Debian bookworm's postgresql-client is major 15 —
# kept here for the client lib ecosystem: psql, libreadline, etc.)
# espeak-ng renders the speech fixture the cast-length test measures —
# tests/test_briefing_cast.py::test_segmented_compose_hits_the_minute_target
# asserts the composed brief within ±15% of its minute target (gr690199 A1).
# Gate test CLI tools (added in gate-tool-pins Step A so release gates run
# these suites instead of skipping or falling back):
#   tmux           — private tmux server tests (test_fleet_verbs, test_fleet_watch)
#   openssh-client — ssh-keygen/ssh-agent/ssh-add (test_remote_ssh_credentials)
#   openssh-server — /usr/sbin/sshd binary only for test_remote_ssh_credentials's
#                    loopback fixture (test_loopback_pins_and_auth); package-generated
#                    host keys and service autostart links are removed in the same
#                    RUN layer so no host key is baked and no daemon is enabled or
#                    started (each test generates ephemeral host keys in tmp_path)
#   sudo           — /usr/sbin/visudo -cf syntax check (test_deploy_claude_run_user;
#                    runs unprivileged as precis, which holds no sudoers grant)
#   lsof           — real Linux lsof lock proof (test_index_lock_reap)
#   libexpat1 / libpcre2-8-0 — runtime libs for git built in stage `git-build`
#                    (apt's bookworm `git` 2.39.5 is omitted in favour of
#                    /usr/local/bin/git >= 2.43.0 copied from `git-build`, and
#                    bookworm `ripgrep` 13.0.0 is omitted in favour of pinned
#                    /usr/local/bin/rg installed below).
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        curl \
        jq \
        libexpat1 \
        libpcre2-8-0 \
        postgresql-client \
        graphviz \
        plantuml \
        default-jre-headless \
        espeak-ng \
        tmux \
        openssh-client \
        openssh-server \
        sudo \
        lsof && \
    rm -f /etc/ssh/ssh_host_* /etc/rc*.d/*ssh \
        /etc/systemd/system/ssh.service \
        /etc/systemd/system/sshd.service \
        /etc/systemd/system/multi-user.target.wants/ssh.service \
        /etc/systemd/system/sockets.target.wants/ssh.socket && \
    if command -v update-rc.d >/dev/null 2>&1; then update-rc.d -f ssh remove; fi && \
    install -d -m 0755 -o root -g root /run/sshd && \
    test -x /usr/sbin/sshd && \
    for k in /etc/ssh/ssh_host_*; do [ ! -e "$k" ] || { echo "ERR: baked SSH host key: $k" >&2; exit 1; }; done

# Install git >= 2.43.0 built from pinned upstream source in `git-build`
# (Debian bookworm ships git 2.39.5, which lacks `git merge-tree --merge-base`
# and skips ~38 tests in tests/test_ship_release.py). Build-time guard verifies
# git runs against dev-system's shared libs and includes git-remote-https.
COPY --from=git-build /out/usr/local/ /usr/local/
RUN git --version && test -x "$(git --exec-path)/git-remote-https"

# Install pinned ripgrep (>= 15.0.0) from BurntSushi/ripgrep's sha256-verified
# static musl release archive (Debian bookworm ships ripgrep 13.0.0, which does
# not apply the repo root `.rgignore` when passed a path argument).
ARG RIPGREP_VERSION
ARG RIPGREP_SHA256_AMD64
ARG RIPGREP_SHA256_ARM64
RUN set -eu; \
    arch="$(uname -m)"; \
    case "$arch" in \
        x86_64)  target="x86_64-unknown-linux-musl";  sha="${RIPGREP_SHA256_AMD64}" ;; \
        aarch64) target="aarch64-unknown-linux-musl"; sha="${RIPGREP_SHA256_ARM64}" ;; \
        *) echo "ERR: unsupported arch for ripgrep: $arch" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/BurntSushi/ripgrep/releases/download/${RIPGREP_VERSION}/ripgrep-${RIPGREP_VERSION}-${target}.tar.gz"; \
    curl -fsSL "$url" -o /tmp/ripgrep.tar.gz; \
    echo "${sha}  /tmp/ripgrep.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/ripgrep.tar.gz -C /tmp "ripgrep-${RIPGREP_VERSION}-${target}/rg"; \
    install -m 0755 -o root -g root "/tmp/ripgrep-${RIPGREP_VERSION}-${target}/rg" /usr/local/bin/rg; \
    rm -rf /tmp/ripgrep.tar.gz "/tmp/ripgrep-${RIPGREP_VERSION}-${target}"; \
    rg --version | grep -qE "^ripgrep ${RIPGREP_VERSION}([[:space:]]|$)"

# TeX toolchain (gr53208): the ship gate must compile the shipped draft
# preamble — two prod PDF-export breaks were preamble-only errors invisible
# to a TeX-free gate. Minimal Debian TeX Live subset covering what
# templates/draft/preamble.tex loads: lualatex engine (texlive-luatex),
# fontspec/microtype/listings (latex-recommended), glossaries-extra +
# pdfcomment + cleveref + authblk + csquotes and the makeglossaries perl
# script (latex-extra), biblatex (bibtex-extra) + biber, Latin Modern
# (lmodern) + base fonts (fonts-recommended), and latexmk to drive it all
# (same entrypoint as export/compile.py). --no-install-recommends keeps
# the -doc packages out. No CJK fonts: preamble's \IfFontExistsTF degrades
# cleanly, and haranoaji lives in the huge texlive-fonts-extra.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        latexmk \
        texlive-luatex \
        texlive-latex-recommended \
        texlive-latex-extra \
        texlive-bibtex-extra \
        biber \
        lmodern \
        texlive-fonts-recommended \
        texlive-plain-generic

# Overlay pg_dump 17 to match the pgvector server (17.x). pg_dump aborts
# with "server version mismatch" when its major < the server's, which
# broke the schema-baseline / migration tests (test_schema_convergence,
# test_migrate_*). Debian only packages client 15 and this build network
# can't reach apt.postgresql.org for the PGDG client — so we lift pg_dump
# and its libpq straight out of the *same* image the server runs, pulled
# from Docker Hub (which the build can reach). The multi-arch reference
# resolves to the build platform, so the binaries match the build arch.
# Bump the tag in lockstep with the server image.
# The floating `pg17` tag moved to Debian trixie (glibc 2.41); the base
# here is bookworm (glibc 2.36), so the lifted pg_dump died with
# "GLIBC_2.38 not found" (gr8888249). Pin the suite to the base's:
# tests/test_dockerfile_pg_client.py keeps the two in step.
COPY --from=pgclient /usr/lib/postgresql/17/bin/pg_dump /usr/local/bin/pg_dump
COPY --from=pgclient /usr/lib/*-linux-gnu/libpq.so.5* /usr/local/lib/
# Build-time guard: a pg_dump that cannot run fails the image build.
RUN ldconfig && pg_dump --version | grep -q "pg_dump (PostgreSQL) 17"

# Node + Claude Code CLI. Pins match ~/work/docker/coding-base/Dockerfile
# so the agent binary is identical between coding-base-derived projects
# and precis-mcp's dev shell. OAuth state arrives via bind-mounted
# ~/.claude and ~/.claude.json from the host (no API key in the image
# or env).
ARG NODE_MAJOR=20
ARG CLAUDE_CODE_VERSION=2.1.143
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"

# uv — used by `dev` to install dev Python tools into /opt/venv and to
# do the editable precis-mcp install at the tail.
ARG UV_VERSION
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    pip install --no-cache-dir "uv==${UV_VERSION}"

# =============================================================================
# Stage: dev-venv — deps' runtime venv with dev Python tools added on top.
# Source-independent: cached unless pyproject.toml / uv.lock or the dev pip
# list changes. Output (/opt/venv) is COPYed into `dev`. Kept off the
# `models` chain because dev's editable install of precis-mcp replaces the
# snapshot install — no need to drag the snapshot through.
# =============================================================================
FROM deps AS dev-venv

# Dev Python tools: install extra interactive/audit packages not declared in
# pyproject.toml, then sync the locked `dev` group from uv.lock
# (`--frozen --inexact --only-group dev`) so pytest, ruff, mypy, shellcheck-py,
# pytest-cov, pytest-xdist, etc. always come from uv.lock — one source of truth,
# with no tool version spelled in this Dockerfile (tests/test_dockerfile_tool_pins.py).
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv pip install --python /opt/venv \
        hypothesis \
        pylint \
        bandit \
        pip-audit \
        ipython \
        ipdb && \
    uv sync --frozen --no-install-project --inexact --only-group dev

# autocatpath — the pure reaction-pathway ENGINE the in-tree `precis_pathway`
# plugin imports (the `pathway` kind, catalyst-discovery quest; ADR 0069). Its
# third-party deps (ase/networkx/rdkit/numpy/scipy/matplotlib/pyyaml) already
# arrive in the `deps` stage — the private dev build restores `--all-extras`
# there via PRECIS_DEPS_EXTRAS (compose.yaml args) — and precis-mcp (which now owns
# `precis_pathway`) is editable-installed in the `dev` stage below, so we install
# **--no-deps** here: the layer is source-independent (cached) and never
# re-resolves precis. At runtime precis discovers the bundled plugin via its own
# entry points and `precis_pathway`'s `import autocatpath` resolves against this
# install. This is the dev mirror of cluster `roles/autocatpath` (which installs
# `precis-mcp[catalyst-gpu]` → autocatpath[mace] on the GPU node).
# Tracks the commit uv.lock pins (the cluster wheelhouse builds from the same
# stanza, so dev and prod run one engine token). Docker keys this RUN's cache on
# command TEXT, not the remote's HEAD, so a bare `@main` silently baked a stale
# autocatpath and never re-fetched on `--rebuild` (this is how the emit-side
# `_summarize` went missing from the dev image). `scripts/build-image` reads the
# lock's sha on the host and threads it in as AUTOCATPATH_REV, so this layer
# busts (and re-fetches) exactly when the pin moves — no hash committed here, no
# manual bump. A bare `docker build` with no arg falls back to `main`. Mirror of
# cluster `roles/autocatpath` (installs `autocatpath[precis,mace]` on the GPU node).
ARG AUTOCATPATH_REV=main
# The catpath repo is private (2026-08-15): the fetch needs a GitHub token,
# threaded in as a BuildKit secret (scripts/build-image exports GH_TOKEN
# from `gh auth token`; docker/dev/compose.yaml wires the secret). Exposed
# as a git credential helper — never embedded in the URL — so the token
# reaches neither an image layer nor the venv's direct_url.json.
# UV_NO_GITHUB_FAST_PATH=1 is inherited from the deps stage's ENV (this
# stage is FROM deps): without it uv resolves the non-sha `@main` fallback
# through api.github.com unauthenticated → 404 on the private repo
# (gr514979).
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    --mount=type=secret,id=gh_token,required=false \
    if [ -s /run/secrets/gh_token ]; then \
        export GIT_CONFIG_COUNT=1 \
            GIT_CONFIG_KEY_0="credential.https://github.com.helper" \
            GIT_CONFIG_VALUE_0='!f() { echo username=x-access-token; echo "password=$(cat /run/secrets/gh_token)"; }; f'; \
    fi; \
    uv pip install --python /opt/venv --no-deps --refresh-package autocatpath \
        "autocatpath @ git+https://github.com/retospect/catpath@${AUTOCATPATH_REV}"

# =============================================================================
# Stage: dev — final developer image. dev-system + venv (from dev-venv)
# + models (from models) + editable source install. Only the source
# COPY and editable install invalidate per source edit; everything
# upstream stays cached.
# =============================================================================
FROM dev-system AS dev

# Bring in the runtime venv (deps + dev pip tools) and the baked model
# cache. Both COPYs are cached unless their source stages changed.
COPY --from=dev-venv /opt/venv /opt/venv
COPY --from=models --chown=precis:precis /opt/precis/models /opt/precis/models

# Bring the source tree in for live editing convenience; bind-mounts in
# compose will override this so it's just a sane fallback.
COPY --chown=precis:precis . /app
WORKDIR /app

# Editable install of precis-mcp itself. The resulting .pth file in
# /opt/venv references /app/src/precis — at runtime the bind mount
# makes /app live, so `import precis` resolves to the host source.
# Edit and re-run; no container rebuild.
RUN uv pip install --python /opt/venv --no-deps -e /app

# Hand /opt/venv to the precis user. uv run's sync pass needs write
# access at runtime to refresh metadata; in the runtime stage the venv
# stays root-owned for safety.
RUN chown -R precis:precis /opt/venv

# Build metadata. See the matching block in the `runtime` stage for
# the rationale. Mirrored here so dev shells (scripts/dev) surface the
# same precis-status response as production containers.
ARG PRECIS_GIT_LAST_TAG=unknown
ARG PRECIS_GIT_SHA=unknown
ARG PRECIS_GIT_SHA_SHORT=unknown
ARG PRECIS_GIT_DIRTY=unknown
ARG PRECIS_GIT_DESCRIBE=unknown
ARG PRECIS_GIT_BRANCH=unknown
ARG PRECIS_BUILD_TIME=unknown
ARG PRECIS_BUILD_HOST=unknown
ARG PRECIS_BUILD_USER=unknown
ENV PRECIS_GIT_LAST_TAG=$PRECIS_GIT_LAST_TAG \
    PRECIS_GIT_SHA=$PRECIS_GIT_SHA \
    PRECIS_GIT_SHA_SHORT=$PRECIS_GIT_SHA_SHORT \
    PRECIS_GIT_DIRTY=$PRECIS_GIT_DIRTY \
    PRECIS_GIT_DESCRIBE=$PRECIS_GIT_DESCRIBE \
    PRECIS_GIT_BRANCH=$PRECIS_GIT_BRANCH \
    PRECIS_BUILD_TIME=$PRECIS_BUILD_TIME \
    PRECIS_BUILD_HOST=$PRECIS_BUILD_HOST \
    PRECIS_BUILD_USER=$PRECIS_BUILD_USER

# Labels (not env) so scripts/mcp-image-refresh, scripts/image-dist-check,
# deploy/roles/precis_builder_host/tasks/gate_images.yml and
# src/precis/workers/capability_probe.py can read `precis.uv_lock_sha256`
# with `docker image inspect --format` without touching the env.
# `precis.dev_inputs_sha256` hashes uv.lock + docker/Dockerfile together
# (scripts/lib/dev-image-hash.sh) so Dockerfile-only changes move the label
# even when uv.lock did not change.
ARG AUTOCATPATH_REV=unknown
ARG PRECIS_UV_LOCK_SHA256=unknown
ARG PRECIS_DEV_INPUTS_SHA256=unknown
LABEL precis.autocatpath_rev=$AUTOCATPATH_REV \
      precis.git_sha=$PRECIS_GIT_SHA \
      precis.uv_lock_sha256=$PRECIS_UV_LOCK_SHA256 \
      precis.dev_inputs_sha256=$PRECIS_DEV_INPUTS_SHA256

USER precis

# Build-time guard (last step of the dev image build): fail the build if
# installed pytest, ruff, mypy, or shellcheck-py differs from uv.lock, if
# git < 2.43.0 (the oldest git across production workers), if rg differs from
# the pinned ripgrep version, if sshd is missing or unreadable, or if any SSH
# host key was baked into /etc/ssh. The shell passes `git --version`,
# `rg --version`, and `sshd -V` in so the Python checker needs no subprocess
# launch.
RUN set -eu; \
    for k in /etc/ssh/ssh_host_*; do \
        [ ! -e "$k" ] || { echo "ERR: baked SSH host key: $k" >&2; exit 1; }; \
    done; \
    git_ver="$(git --version)"; \
    rg_ver="$(rg --version)"; \
    sshd_bin="$(command -v sshd 2>/dev/null || echo /usr/sbin/sshd)"; \
    sshd_ver="$("$sshd_bin" -V 2>&1)"; \
    /opt/venv/bin/python -B /app/scripts/lib/check-dev-tool-versions.py \
        --git-version="$git_ver" \
        --rg-version="$rg_ver" \
        --sshd-version="$sshd_ver" \
        /app/uv.lock

# Drop into a shell by default. Override with `--command pytest` etc.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]

# =============================================================================
# IMAGE SPLIT (ADR 0021) — lean, role-scoped images on top of the shared
# stages above. The embedder moved to its own service (ADR 0020), so
# `serve` and `worker` no longer need `torch`/`sentence-transformers` or
# the baked models at all; they reach the model over HTTP via
# `PRECIS_EMBEDDER=remote` + `PRECIS_EMBEDDER_URL`.
#
#   serve     — MCP server.   torch-free, no models.   `precis serve`
#   worker    — queue driver.  torch-free, no models.   `precis worker`
#   ingest    — PDF watcher.   marker/torch + models.   `precis watch`
#   embedder  — model service. sentence-transformers + bge-m3 cache.
#               `precis serve-embeddings`
#
# Build e.g.:
#   docker build --target serve    -t precis-serve:latest    -f docker/Dockerfile .
#   docker build --target worker   -t precis-worker:latest   -f docker/Dockerfile .
#   docker build --target ingest   -t precis-ingest:latest   -f docker/Dockerfile .
#   docker build --target embedder -t precis-embedder:latest -f docker/Dockerfile .
# (scripts/build-all wraps all four with git/build metadata + the
#  premodels model-cache seed.)
# =============================================================================

# -----------------------------------------------------------------------------
# Stage: deps-lite — torch-free venv for serve + worker. Installs the base
# package (which now carries the deterministic no-API tool deps — docx/tex/
# calc/plot/mermaid/cad-export/dft — as core, per pyproject's policy note)
# plus only the lightweight external/patent extras. Crucially OMITS `paper`
# (marker→torch) and `embed` (sentence-transformers→torch), so this venv
# carries no torch at all.
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS deps-lite

# UV_NO_GITHUB_FAST_PATH=1: same rationale as the deps stage — uv's
# unauthenticated GitHub API fast path 404s on private git deps and wastes
# anonymous quota on public ones (gr514979); the git transport carries the
# host's credential helper.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_COLOR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_GITHUB_FAST_PATH=1

ARG UV_VERSION
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
        git \
    && pip install --no-cache-dir "uv==${UV_VERSION}"

WORKDIR /build/precis-mcp
COPY pyproject.toml uv.lock /build/precis-mcp/
# docx / tex / calc / plot are core deps now (deterministic, no-API,
# torch-free — see pyproject's policy note), and external + patent were
# promoted into core too (2026-08-16, 15f2d6e0) — the base sync covers
# everything this venv needs, no extras remain.
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv venv /opt/venv && \
    uv sync --frozen --no-install-project

# -----------------------------------------------------------------------------
# Stage: deps-lite-xtb — deps-lite + tblite (pocket spec me629036 Q13,
# gr519389): the serve/agent MCP image's `precis serve` must run the se
# pocket surface read and small GFN2 joins inline — everything bigger
# goes to the se_pocket_realize job lane. PyPI ships no linux-aarch64
# tblite wheel, so that arch takes the wheelhouse build via the
# `tblite-wheel` build context; x86_64 (and any arch PyPI covers)
# installs the lock-pinned version hash-checked off uv.lock's exported
# requirements. An aarch64 build with an empty context keeps the old
# no-tblite posture — the ops then refuse up front or enqueue per Q13,
# which beats a failed image build — but a context carrying wheels
# with no cp312 tag fails loudly instead of installing a wheel this
# image's python3.12 cannot load.
# -----------------------------------------------------------------------------
FROM deps-lite AS deps-lite-xtb

RUN --mount=type=bind,from=tblite-wheel,target=/tmp/wheels \
    arch="$(uname -m)"; \
    if [ "$arch" = "aarch64" ]; then \
        whl="$(ls /tmp/wheels/tblite-*cp312*aarch64*.whl 2>/dev/null | head -1)"; \
        if [ -n "$whl" ]; then \
            uv pip install --python /opt/venv "$whl"; \
        elif ls /tmp/wheels/tblite-*.whl >/dev/null 2>&1; then \
            echo "deps-lite-xtb: tblite wheels in the context but none tagged cp312 (this image is python3.12): $(ls /tmp/wheels/tblite-*.whl | xargs -n1 basename | tr '\n' ' ')" >&2; \
            exit 1; \
        else \
            echo "deps-lite-xtb: empty tblite-wheel context — image keeps the no-tblite posture"; \
        fi; \
    else \
        # The lock-pinned PyPI wheel, hash-checked: `uv export` emits \
        # every locked artifact hash; the awk keeps only the tblite \
        # stanza, and --no-deps reuses the base venv's locked \
        # cffi/numpy/pycparser. \
        uv export --frozen --extra estimate --no-emit-project -o /tmp/req-locked.txt && \
        awk '/^tblite==/{f=1} f{print; if ($0 !~ /\\$/) exit}' /tmp/req-locked.txt > /tmp/req-tblite.txt && \
        uv pip install --python /opt/venv --no-deps --require-hashes -r /tmp/req-tblite.txt; \
    fi

# -----------------------------------------------------------------------------
# Stage: builder-lite — install precis-mcp (base only, --no-deps) into the
# torch-free venv. Source edits invalidate from here; deps stay cached.
# -----------------------------------------------------------------------------
FROM deps-lite-xtb AS builder-lite

COPY . /build/precis-mcp/
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv pip install --python /opt/venv --no-deps "/build/precis-mcp"

# -----------------------------------------------------------------------------
# Stage: serve — MCP server. system-base + torch-free venv, no models.
# Set PRECIS_EMBEDDER=remote + PRECIS_EMBEDDER_URL at run time to reach the
# embedder service; the default ("mock") keeps a bare `docker run` working.
# -----------------------------------------------------------------------------
FROM system-base AS serve

COPY --from=builder-lite /opt/venv /opt/venv
USER precis
WORKDIR /data
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["precis", "serve"]

# -----------------------------------------------------------------------------
# Stage: worker — derived-queue driver. system-base + torch-free venv, no
# models. Embeds via the remote service like `serve`.
# -----------------------------------------------------------------------------
FROM system-base AS worker

COPY --from=builder-lite /opt/venv /opt/venv
USER precis
WORKDIR /data
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["precis", "worker"]

# -----------------------------------------------------------------------------
# Stage: ingest — PDF watcher. Needs marker/surya (→torch) and the marker
# model cache, so it reuses the full `builder` venv. Embeddings are NOT
# computed here (the embed worker does that lazily), so it carries marker
# weights but reaches bge-m3 — when needed — via the remote embedder.
# -----------------------------------------------------------------------------
FROM system-base AS ingest

COPY --from=builder /opt/venv /opt/venv
COPY --from=models --chown=precis:precis /opt/precis/models /opt/precis/models
USER precis
WORKDIR /inbox
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["precis", "watch"]

# -----------------------------------------------------------------------------
# Stage: deps-embed — venv for the embedder service: base + `embed`
# (sentence-transformers → torch). No marker.
#
# NOTE (CUDA): this builds CPU torch on the slim base — functional
# everywhere, GPU-accelerated nowhere. The Linux/GB10 deployment (ADR
# 0020) overrides the base image with an nvidia/cuda runtime and installs
# CUDA torch wheels; that needs a lockfile/extra-index pass and is tracked
# as a follow-up. macOS runs the embedder NATIVELY (launchd + MPS), not in
# this container, because a Mac container cannot reach Metal.
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS deps-embed

# UV_NO_GITHUB_FAST_PATH=1: same rationale as the deps stage — uv's
# unauthenticated GitHub API fast path 404s on private git deps and wastes
# anonymous quota on public ones (gr514979); the git transport carries the
# host's credential helper.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_COLOR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_GITHUB_FAST_PATH=1

ARG UV_VERSION
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
        git \
    && pip install --no-cache-dir "uv==${UV_VERSION}"

WORKDIR /build/precis-mcp
COPY pyproject.toml uv.lock /build/precis-mcp/
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv venv /opt/venv && \
    uv sync --frozen --no-install-project --extra embed

# -----------------------------------------------------------------------------
# Stage: models-embed — bake ONLY the bge-m3 cache (PRECIS_BAKE_ONLY=embed).
# Seeded from the `premodels` build context like the full `models` stage.
# -----------------------------------------------------------------------------
FROM deps-embed AS models-embed

ENV HF_HOME=/opt/precis/models/hf \
    PRECIS_BAKE_ONLY=embed

RUN --mount=type=bind,from=premodels,target=/tmp/premodels-root \
    mkdir -p "${HF_HOME}" && \
    if [ -d /tmp/premodels-root/opt/precis/models ]; then \
        cp -r /tmp/premodels-root/opt/precis/models/. /opt/precis/models/; \
    fi
COPY docker/bake-models.py /tmp/bake-models.py
RUN /opt/venv/bin/python /tmp/bake-models.py && rm /tmp/bake-models.py

# -----------------------------------------------------------------------------
# Stage: builder-embed — install precis-mcp (base only) into the embed venv.
# -----------------------------------------------------------------------------
FROM models-embed AS builder-embed

COPY . /build/precis-mcp/
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv pip install --python /opt/venv --no-deps "/build/precis-mcp"

# -----------------------------------------------------------------------------
# Stage: embedder — the HTTP embedding service. system-base + embed venv +
# bge-m3 cache. Binds 8181 (PRECIS_EMBEDDER_PORT). `precis serve-embeddings`.
# -----------------------------------------------------------------------------
FROM system-base AS embedder

COPY --from=builder-embed /opt/venv /opt/venv
COPY --from=models-embed --chown=precis:precis /opt/precis/models /opt/precis/models
USER precis
WORKDIR /data
EXPOSE 8181
# Bind all interfaces inside the container so the port can be published;
# in the all-local topology operators publish it on loopback only.
ENV PRECIS_EMBEDDER_HOST=0.0.0.0
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["precis", "serve-embeddings"]

# =============================================================================
# Stage: code-task — the sandbox_run coding-agent image (ADR 0048 / sandbox_run).
# "Rent the toolchain, own nothing": uv + Node/Claude Code + git + tests +
# psql client on a lean python base. Deliberately does NOT install precis (the
# agent writes arbitrary scripts; harvesting runs OUTSIDE the container, in the
# executor). Self-contained — FROMs the python base directly and COPYs nothing
# from the repo, so it builds with a trivial context and can be built in place
# on a sandbox host by ~/work/cluster roles/code_task_image with just this
# Dockerfile. NO [paper] ML extras (marker/torch), NO baked models.
# Auth is a long-lived CLAUDE_CODE_OAUTH_TOKEN passed as --env at run time
# (NOT --bare / ANTHROPIC_API_KEY) — nothing baked here. The harvest run-wrapper
# (code-task-run.sh) ships with the harvest slice; slice 1 has the executor pass
# the command.
# =============================================================================
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS code-task

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy

# Toolchain: git + build tools (arbitrary uv/pip builds) + psql client + tini.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
        build-essential \
        libpq-dev \
        postgresql-client \
        tini \
    && rm -rf /var/lib/apt/lists/*

# Node + Claude Code CLI — pins match dev-system so the agent binary is
# identical across images.
ARG NODE_MAJOR=20
ARG CLAUDE_CODE_VERSION=2.1.143
RUN curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

# uv (project + tool runner) + the test/lint trio the harvest contract runs
# (versions read from uv.lock at build time via a bind mount so nothing from
# the repo is baked into the image and no tool version is spelled here;
# tests/test_dockerfile_tool_pins.py keeps this invariant).
ARG UV_VERSION
RUN --mount=type=bind,source=uv.lock,target=/tmp/uv.lock \
    set -eu; \
    DEV_TOOLS="$(python3 -c 'import tomllib; f = open("/tmp/uv.lock", "rb"); p = {x["name"]: x["version"] for x in tomllib.load(f).get("package", []) if "version" in x}; f.close(); print(" ".join(f"{n}=={p[n]}" for n in ("ruff", "mypy", "pytest")))')"; \
    pip install --no-cache-dir "uv==${UV_VERSION}" ${DEV_TOOLS}

# Non-root task user + the mode:build run wrapper (the slice-1 exit
# criterion's missing half — the executor passes NO command, so the old
# `CMD ["bash"]` made every detached build exit 0 in seconds with an
# empty out/). The wrapper turns the staged /work/PROMPT.md into the
# actual `claude -p` run; `--permission-mode bypassPermissions` matches
# the agent image's headless convention (the throwaway container IS the
# permission boundary), and a non-root user keeps the CLI's root guard
# quiet. The executor chmods /work world-writable at staging so the
# uid-mapped task user can write out/.
RUN useradd --create-home --uid 1000 sandbox \
    && printf '%s\n' \
       '#!/bin/sh' \
       'set -eu' \
       'cd /work' \
       'PROMPT="$(cat /work/PROMPT.md)"' \
       'if [ -n "${PRECIS_SANDBOX_MODEL:-}" ]; then' \
       '  exec claude -p "$PROMPT" --model "$PRECIS_SANDBOX_MODEL" --permission-mode bypassPermissions' \
       'fi' \
       'exec claude -p "$PROMPT" --permission-mode bypassPermissions' \
       > /usr/local/bin/code-task-run \
    && chmod 0755 /usr/local/bin/code-task-run

WORKDIR /work
USER sandbox

# Build-time guard (last step of the code-task image build): fail the build
# if installed pytest, ruff, or mypy differs from bind-mounted uv.lock.
RUN --mount=type=bind,source=uv.lock,target=/tmp/uv.lock \
    python3 -B -c 'import importlib.metadata as m, pathlib, sys, tomllib; p = {}; [p.setdefault(x["name"].lower(), set()).add(x["version"]) for x in tomllib.loads(pathlib.Path("/tmp/uv.lock").read_text(encoding="utf-8")).get("package", []) if "version" in x]; bad = [f"{n}: installed {m.version(n)} != uv.lock {sorted(p.get(n, set()))}" for n in ("pytest", "ruff", "mypy") if m.version(n) not in p.get(n, set())]; sys.exit("dev-tool version mismatch: " + "; ".join(bad)) if bad else print("dev-tool versions match uv.lock:", ", ".join(f"{n} {m.version(n)}" for n in ("pytest", "ruff", "mypy")))'

ENTRYPOINT ["tini", "--"]
CMD ["code-task-run"]

# =============================================================================
# Stage: agent — the `precis-agent` image (§13, 13-code). serve (torch-free) +
# node + the `claude` CLI. ONE host-resident, digest-pinned image holding the
# SAME wheel the worker installs, plus the CLI + the skill set (skills ship in
# the wheel as package data → `get {"path": "skill/get", ...}`, so no extra copy). `docker
# run --rm` against a resident image is milliseconds; the pull cost amortizes to
# ~0 because it's the wheel you already ship, frozen into a layer.
#
# Base is `serve`, NOT `runtime`: the agent reaches precis over MCP (`claude -p
# --mcp-config` spawns `precis serve` over stdio) against the real DB + the
# REMOTE embedder, and never ingests/embeds locally — so it needs neither
# marker/torch nor the ~3.8 GB baked model cache. `serve` is exactly "the wheel
# the worker installs" (the torch-free `builder-lite` venv, ADR 0021), which
# keeps the image ~1 GB and the build model-bake-free.
#
# The vaulted OAuth token (slice 0) makes `claude -p` stateless — env-only auth,
# NO `~/.claude` state and NO key baked in. Two modes, one image (§13): OAuth
# (`claude -p` on the Max token, the default) and API (metered
# `ANTHROPIC_API_KEY`, the escape hatch); the executor injects `PRECIS_AGENT_MODE`
# + the right secret by env (workers/executors/agent_container.py). The default
# CMD just proves the CLI is present — real runs pass `claude -p "<prompt>"` (or
# the api entrypoint) as `docker run` args, and the entrypoint execs them after
# loading the injected secrets.
#
# Build:  docker build --target agent -t precis-agent:latest -f docker/Dockerfile .
# =============================================================================
FROM serve AS agent

USER root
ARG NODE_MAJOR=20
ARG CLAUDE_CODE_VERSION=2.1.143
# system-base carries neither curl nor the apt lists, and the nodesource
# setup script pipes through curl — so install curl (+ apt lists) BEFORE the
# `curl | bash`, exactly as dev-system / code-task do. Without this the agent
# stage never built (curl: not found → E: Unable to locate package nodejs).
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

# The agent's MCP wiring: ``claude -p --mcp-config`` spawns ``precis serve`` over
# stdio per call (no daemon). Path matches agent_container.default_agent_mcp_config().
COPY docker/agent-mcp.json /etc/precis/agent-mcp.json

# §H cycle a: fix_gripe's agent (workers/job_types/fix_gripe.py) clones a repo,
# edits, and runs its tests INSIDE this container — so it needs git + a minimal
# repo dev toolchain on top of the review-pass base above. Deliberately does NOT
# bake any repo code (matches `code-task`'s "rent the toolchain, own nothing" —
# the repo arrives as a bind-mounted clone, workers/executors/agent_container.py
# ``mounts``). ``build-essential``/``libpq-dev`` cover a target repo's own
# ``uv sync`` compiling a C extension (e.g. psycopg); ``uv`` itself resolves
# and runs that repo's own lockfile-pinned tools (ruff/mypy/pytest), so none
# are pinned here — keeps this image lean and in sync with whatever the
# cloned repo actually declares.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        git \
        build-essential \
        libpq-dev
ARG UV_VERSION
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    pip install --no-cache-dir "uv==${UV_VERSION}"

USER precis
WORKDIR /data
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["claude", "--version"]
