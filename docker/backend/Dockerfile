# syntax=docker/dockerfile:1
#
# claudio-agent — the Python backend (FastAPI/uvicorn + a pluggable agent engine).
#
# ENGINE selects which agent engine's CLI is baked into this image (issue #57):
#   ENGINE=adk          (default) — in-process Google ADK, no extra CLI
#   ENGINE=opencode     — installs the pinned OpenCode CLI
#   ENGINE=claude_code  — installs the pinned Claude Code CLI
#   ENGINE=qwen_code    — installs the pinned Qwen Code CLI (Node.js 22+ runtime)
# Only ONE alternative CLI is installed per image; the default build installs
# neither alternative, so the standard stack needs no OpenCode/Claude Code/Qwen
# Code. The runtime CLAUDIO_ENGINE env must match the ENGINE the image was
# built with; the backend fails startup on a mismatch (see engine/factory.py).
ARG ENGINE=adk
# Base is python:3.11-slim deliberately: the host venv everything was developed
# and tested against is 3.11.16, and `requires-python >= 3.11` forbids anything
# older. Matching the interpreter exactly means a surprise is attributable to one
# layer, not two.
#
# The repo is copied to /srv/claudio and installed in EDITABLE mode. This is not
# laziness — it is the fix for a real constraint. Both `app.py` and `paths.py`
# derive the runtime base directory from `Path(__file__).resolve().parents[2]`,
# which for a src-layout package is the `claudio-backend` directory. A regular
# (non-editable) install relocates the module into site-packages, which moves
# that base to /usr/local/lib/python3.11 and silently breaks the config volume,
# the skills directory and the data directory. Verified on the host:
#   BASE_DIR -> <repo>/claudio-backend   (editable)
#   BASE_DIR -> /usr/local/lib/python3.11 (non-editable)
# So the source tree must stay where it is mounted, and the volumes are mounted
# at <repo>/claudio-backend/{config,data,skills}.

FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# git/curl: the agent's run_command and web_fetch tools assume a normal shell
# environment. ca-certificates is required for the https MCP server and any
# https LLM endpoint. tzdata for TZ handling.
# sudo: the backend runs as the unprivileged claudio user, but the
# on-demand workspace bind mounts (agent.workspace_auto_mount) need root.
# The sudoers rule below allows exactly `mount --bind` from the host mirror
# and nothing else; the container also needs CAP_SYS_ADMIN (see clams
# docker-compose.yml) for the mount to succeed.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
        tzdata \
        procps \
        sudo \
    && rm -rf /var/lib/apt/lists/* \
    && echo 'claudio ALL=(root) NOPASSWD: /usr/bin/mount --bind /host/* *, /usr/bin/mount --mkdir --bind /host/* *' \
         > /etc/sudoers.d/claudio-mount \
    && chmod 0440 /etc/sudoers.d/claudio-mount \
    && visudo -cf /etc/sudoers.d/claudio-mount

# Unprivileged runtime user. Defaults match the host user (uid/gid 1000) so
# bind-mounted repos stay writable without group gymnastics; override at build
# time with --build-arg if the host user differs.
ARG CLAUDIO_UID=1000
ARG CLAUDIO_GID=1000
RUN groupadd --gid "${CLAUDIO_GID}" claudio \
    && useradd --uid "${CLAUDIO_UID}" --gid "${CLAUDIO_GID}" --create-home \
         --shell /bin/bash claudio

WORKDIR /srv/claudio

# Full repo. The agent edits real repositories and resolves paths relative to
# this tree, so it needs the checkout, not just the installed package.
COPY . /srv/claudio/

# Install both packages editable (see header note). Core first: the backend
# depends on it.
RUN pip install --no-cache-dir -e ./claudio-core \
    && pip install --no-cache-dir -e ./claudio-backend

# Engine CLI install (issue #57). Only the selected alternative CLI is added;
# the default `adk` image installs nothing extra and needs no Node runtime.
# Versions are pinned. Verify checksums/signatures in a hardened build; the
# `latest` tag is deliberately avoided.
ARG ENGINE=adk
ARG OPENCODE_VERSION=2.7.0
ARG CLAUDE_CODE_VERSION=0.0.0-pin-me
ARG QWEN_CODE_VERSION=0.0.0-pin-me
# Node.js runtime for the qwen_code variant only: the upstream CLI requires
# Node >= 22, newer than the distro package the other engine images use. The
# official tarball is pinned by version AND sha256 (no floating distro
# package, no remote setup script piped into a shell). The pin is linux-x64;
# other host architectures need a matching tarball + checksum override.
ARG NODE_VERSION=22.24.0
ARG NODE_SHA256=d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2
RUN if [ "$ENGINE" = "opencode" ] || [ "$ENGINE" = "claude_code" ]; then \
        apt-get update && apt-get install -y --no-install-recommends nodejs npm \
        && rm -rf /var/lib/apt/lists/* ; \
    fi \
    && if [ "$ENGINE" = "qwen_code" ]; then \
         apt-get update && apt-get install -y --no-install-recommends xz-utils \
         && rm -rf /var/lib/apt/lists/* \
         && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" -o /tmp/node.tar.xz \
         && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
         && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
         && rm /tmp/node.tar.xz \
         && node --version && npm --version ; \
       fi \
    && case "$ENGINE" in \
         opencode) \
            case "$OPENCODE_VERSION" in \
              0.*|1.*) \
                 npm install -g "opencode-ai@${OPENCODE_VERSION}" ;; \
              *) \
                 npm install -g "@opencode/cli@${OPENCODE_VERSION}" ;; \
            esac ;; \
         claude_code) \
            npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" ;; \
         qwen_code) \
            npm install -g "@qwen-code/qwen-code@${QWEN_CODE_VERSION}" ;; \
         adk) : ;; \
         *) echo "unknown ENGINE=$ENGINE" && exit 1 ;; \
       esac

# Writable state the container owns. Each of these is overridden by a named
# volume at runtime; creating them here sets the correct ownership for the
# volume's first-use initialisation.
RUN mkdir -p \
        /srv/claudio/claudio-backend/config \
        /srv/claudio/claudio-backend/data \
        /srv/claudio/claudio-backend/data/logs \
        /srv/claudio/claudio-backend/skills \
        /workspace \
    && chown -R claudio:claudio /srv/claudio /workspace

# Pristine seed copy kept OUTSIDE the mounted config directory. Docker copies
# image content into an empty *named* volume, but never into a *bind* mount, so
# the entrypoint cannot rely on the example surviving the mount. This copy always
# exists regardless of how the config volume is provided.
RUN mkdir -p /opt/claudio/seed \
    && cp claudio-backend/config/config.example.yaml /opt/claudio/seed/config.example.yaml \
    && chown -R claudio:claudio /opt/claudio

COPY docker/backend/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

USER claudio:claudio

EXPOSE 8100

# Liveness only. /healthz is unauthenticated on purpose: a readiness probe would
# need the bearer token, and a secret in a healthcheck buys nothing while adding
# a leak path. Deep health (auth'd endpoints) is checked by claudio-ctl.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
  CMD curl -fsS http://127.0.0.1:8100/healthz || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
