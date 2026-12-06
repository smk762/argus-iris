# syntax=docker/dockerfile:1

# Base images and uv are pinned by digest, so two builds of one commit install the same things. Bump them on purpose:
# `docker buildx imagetools inspect python:3.11-slim` (and ghcr.io/astral-sh/uv:<version>) prints the new digest.
ARG PYTHON_IMAGE=python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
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

# One image for both roles: the broker (`argus-iris serve`, :8120) and the per-host agent (`argus-iris agent`, :9110).
FROM ${PYTHON_IMAGE}
WORKDIR /app
COPY --from=uv /uv /bin/
COPY --from=builder /dist /tmp/dist
RUN wheel=$(ls /tmp/dist/*.whl) \
    && uv pip install --system --no-cache "${wheel}[server,agent,cli]" \
    && rm -rf /tmp/dist
# Inside the container only: compose decides where the port is published (HOST_IP, 127.0.0.1 by default).
ENV IRIS_HOST=0.0.0.0 IRIS_AGENT_HOST=0.0.0.0
# Runs unprivileged: uid 8120 in group argus (gid 8120, the suite file's group), owning the broker's state directory so
# a new iris-state volume starts out writable by it. The agent needs the Docker socket and sets `user: root` in
# deploy/agent.compose.yaml (it is root-equivalent through the socket anyway).
RUN groupadd --system --gid 8120 argus \
    && useradd --uid 8120 --gid argus --no-create-home --shell /usr/sbin/nologin iris \
    && mkdir -p /var/lib/argus-iris \
    && chown iris:argus /var/lib/argus-iris
USER iris
EXPOSE 8120 9110
CMD ["argus-iris", "serve"]
