# syntax=docker/dockerfile:1.7
# Memory + Factory host. Build the dev target via docker/dev/compose.yaml
# with the gate's Python version. The default target serves the MCP.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG PYTHON_DIGEST=sha256:d193c6f51a7dbd10395d6328de3a7edb0516fb0608ca138036576f574c3e07d2
ARG PGCLIENT_IMAGE=pgvector/pgvector:pg17-bookworm
ARG PGCLIENT_DIGEST=sha256:0a878d7e36210c23fc5a08d526a399a0c27726ac33e739e3dbfc78f5dea106ba
ARG UV_VERSION=0.11.14
ARG GIT_VERSION=2.47.3
ARG GIT_SHA256=9c2eb1250781b3e5bfef098572d07fdf132d67e6c065e4307332ade9819a1501
ARG RIPGREP_VERSION=15.2.0
ARG RIPGREP_SHA256_AMD64=33e15bcf1624b25cdd2a55813a47a2f95dbe126268203e76aa6a585d1e7b149c
ARG RIPGREP_SHA256_ARM64=800b1e7206afe799dfb5a6901f23147cfaabe0e52210538100f61e86e1740915

FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1

# No model download or private package step is needed to test the host.
FROM base AS build
ARG UV_VERSION
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /build
COPY pyproject.toml uv.lock ./
COPY vendor/ vendor/

FROM build AS dev-venv
ARG PRECIS_DEPS_EXTRAS="--group dev"
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv sync --frozen --no-install-project ${PRECIS_DEPS_EXTRAS}

FROM build AS runtime-venv
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src/ src/
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable && uv pip check --python /opt/venv

FROM runtime-venv AS embed-venv
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --extra embed

FROM base AS system-base
ENV PATH="/opt/venv/bin:${PATH}"
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    libpq5 ca-certificates tini procps
ARG UID=501
ARG GID=20
RUN groupadd -g "${GID}" -o precis && \
    useradd -m -u "${UID}" -g "${GID}" -o -s /bin/bash precis && \
    mkdir -p /data /home/precis/.cache/uv && \
    chown -R precis:precis /data /home/precis/.cache
COPY --chmod=0755 docker/docker-entrypoint.sh /usr/local/bin/

# Gate tools use the same Debian suite as the runtime and PostgreSQL 17.
FROM ${PGCLIENT_IMAGE}@${PGCLIENT_DIGEST} AS pgclient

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

FROM system-base AS dev-system
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        curl \
        jq \
        libexpat1 \
        libpcre2-8-0 \
        postgresql-client \
    tmux openssh-client lsof
COPY --from=git-build /out/usr/local/ /usr/local/
RUN git --version && test -x "$(git --exec-path)/git-remote-https"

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

COPY --from=pgclient /usr/lib/postgresql/17/bin/pg_dump /usr/local/bin/pg_dump
COPY --from=pgclient /usr/lib/*-linux-gnu/libpq.so.5* /usr/local/lib/
# Build-time guard: a pg_dump that cannot run fails the image build.
RUN ldconfig && pg_dump --version | grep -q "pg_dump (PostgreSQL) 17"

ARG UV_VERSION
RUN --mount=type=cache,id=uv,target=/root/.cache/uv \
    pip install --no-cache-dir "uv==${UV_VERSION}"

FROM dev-system AS dev
COPY --from=dev-venv --chown=precis:precis /opt/venv /opt/venv
WORKDIR /app
RUN chown precis:precis /app
COPY --chown=precis:precis . /app
USER precis
RUN uv pip install --python /opt/venv --no-deps -e /app && uv pip check --python /opt/venv
RUN /opt/venv/bin/python -B /app/scripts/lib/check-dev-tool-versions.py \
    --git-version="$(git --version)" --rg-version="$(rg --version)" /app/uv.lock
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

ARG PRECIS_UV_LOCK_SHA256=unknown
ARG PRECIS_DEV_INPUTS_SHA256=unknown
LABEL precis.git_sha=$PRECIS_GIT_SHA \
      precis.uv_lock_sha256=$PRECIS_UV_LOCK_SHA256 \
      precis.dev_inputs_sha256=$PRECIS_DEV_INPUTS_SHA256
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]

FROM system-base AS service
WORKDIR /data
ENV PRECIS_AUTO_MIGRATE=0
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]

# Only this image installs the local embedding stack. Keep its cache external.
FROM service AS embedder
COPY --from=embed-venv /opt/venv /opt/venv
USER precis
CMD ["precis", "serve-embeddings"]

FROM service AS host
COPY --from=runtime-venv /opt/venv /opt/venv
ENV PRECIS_CORE_KINDS=memory,todo,alert,seal PRECIS_JOB_RUN=1

# Set the worker's machine identity and job/service list at deployment.
# Machines with external job providers use scripts/stage-worker.
FROM host AS worker
ENV PRECIS_WORKER_SERVICES=""
USER precis
CMD ["precis", "worker"]

FROM host AS serve
USER precis
CMD ["precis", "serve"]
