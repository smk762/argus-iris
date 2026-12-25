# syntax=docker/dockerfile:1

# Base images and uv are pinned by digest, and every Python dependency by version and hash (requirements-image.txt,
# `make lock`), so two builds of one commit install the same things. Bump them on purpose:
# `docker buildx imagetools inspect python:3.13-slim` (and ghcr.io/astral-sh/uv:<version>) prints the new digest.
# The one exception is CORTEX_VERSION: the release workflow's rebuild for a new argus-cortex installs that one over
# the lock.
ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d
FROM ${UV_IMAGE} AS uv

# Builds the wheel. It needs git and .git (hatch-vcs reads the version from history); the final image has neither, nor
# anything else from the build context.
FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN uv build --wheel --out-dir /dist

# One image for both roles: the broker (`vramstoker serve`, :8120) and the per-host agent (`vramstoker agent`, :9110).
FROM ${PYTHON_IMAGE}
WORKDIR /app
ARG CORTEX_VERSION=""
# uv is mounted for this step only: the running image has no package installer of ours.
RUN --mount=from=uv,source=/uv,target=/bin/uv --mount=from=builder,source=/dist,target=/tmp/dist \
    --mount=type=bind,source=requirements-image.txt,target=/tmp/requirements-image.txt \
    uv pip install --system --no-cache --require-hashes -r /tmp/requirements-image.txt \
    && uv pip install --system --no-cache --no-deps "$(ls /tmp/dist/*.whl)" \
    && if [ -n "$CORTEX_VERSION" ]; then uv pip install --system --no-cache --no-deps "argus-cortex==$CORTEX_VERSION"; fi \
    && uv pip check --system
# Inside the container only: compose decides where the port is published (HOST_IP, 127.0.0.1 by default).
ENV VRAMSTOKER_HOST=0.0.0.0 VRAMSTOKER_AGENT_HOST=0.0.0.0
# Runs unprivileged: uid 8120 in group argus (gid 8120, the suite file's group), owning the broker's state directory so
# a new vramstoker-state volume starts out writable by it. The agent needs the Docker socket and sets `user: root` in
# deploy/agent.compose.yaml (it is root-equivalent through the socket anyway).
RUN groupadd --system --gid 8120 argus \
    && useradd --uid 8120 --gid argus --no-create-home --shell /usr/sbin/nologin vramstoker \
    && mkdir -p /var/lib/vramstoker /var/lib/argus-iris \
    && chown vramstoker:argus /var/lib/vramstoker /var/lib/argus-iris
USER vramstoker
EXPOSE 8120 9110
CMD ["vramstoker", "serve"]
