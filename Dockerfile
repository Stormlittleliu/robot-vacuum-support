# Two independent deployment paths share the same dependency layers:
#
#   base      Python 3.11 + pip requirements + libgomp, non-root user.
#   platform  prebuilt v2 artifact only: generic launcher/healthcheck, no
#             checkout runtime, business pack, project.json or legacy data.
#   app       (default, last) the original source-build entrypoint.
#
# ``docker build .`` keeps building the source image; the prebuilt-artifact
# path must explicitly request ``--target platform`` (see
# deploy/compose.artifact.yml).

# Opt-in local BuildKit wheel context.  The default is an empty scratch stage,
# which keeps the official PyTorch CPU index download path below unchanged.
# Build override: --build-context torch_wheels=<path>
# <path> must contain exactly:
# torch-2.15.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl
# with sha256 cee15855a32ad89a9bb27b8a9d6e07a859dcd2e11ed1b5561f3d6206e31a103b.
FROM scratch AS torch_wheels

FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_RETRIES=2 \
    PIP_TIMEOUT=30

RUN groupadd --gid 10001 rvs \
    && useradd --uid 10001 --gid rvs --create-home --shell /usr/sbin/nologin rvs

WORKDIR /app

# Docker-only requirements: sentence-transformers pulls PyPI ``torch`` for
# Linux, whose default wheel depends on the multi-GB CUDA 13 toolkit.  The
# container only runs CPU embedding inference, so install the official CPU
# wheel in its own layer; local development keeps requirements.txt unchanged.
# This one layer bypasses the pip cache: a corrupted cached torch download
# previously failed the index hash check, and torch metadata is immutable, so
# a fresh verified download is cheaper than reusing that damaged entry.  The
# remaining layers still mount and reuse the BuildKit pip cache.
#
# The torch wheel context is mounted read-only only for this layer.  When the
# default empty context is used, the exact official pip command runs; when the
# one exact local wheel is mounted, it is digest-verified and passed to pip as
# an explicit input while the same index, version constraints and dependencies
# remain in effect.  There is no filename glob or unverified-wheel fallback.
COPY requirements-docker.txt /app/
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,from=torch_wheels,target=/wheels,ro \
    set -eu; \
    TORCH_WHEEL=/wheels/torch-2.15.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl; \
    if [ -e "$TORCH_WHEEL" ]; then \
      [ -f "$TORCH_WHEEL" ] || { \
        echo "torch wheel path is not a regular file: $TORCH_WHEEL" >&2; \
        exit 1; \
      }; \
      printf '%s  %s\n' \
        cee15855a32ad89a9bb27b8a9d6e07a859dcd2e11ed1b5561f3d6206e31a103b \
        "$TORCH_WHEEL" | sha256sum -c -; \
      python -m pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        --extra-index-url https://pypi.org/simple \
        -r /app/requirements-docker.txt \
        "$TORCH_WHEEL"; \
    else \
      python -m pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        --extra-index-url https://pypi.org/simple \
        -r /app/requirements-docker.txt; \
    fi
COPY requirements.txt /app/
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install -r /app/requirements.txt

# PyTorch/onnxruntime wheels load libgomp at import time; python:slim does not
# ship it.  Install the small runtime library explicitly instead of relying on
# a developer machine's toolchain.  Keep this layer after the slow pip layer so
# a native-library fix does not force a full dependency re-download.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Prebuilt-artifact platform: dependencies plus a stdlib launcher only.
# The artifact, instance config and assets arrive as explicit read-only
# mounts; /data is the only writable volume.  This stage deliberately copies
# no checkout source, no business pack and no project.json.
FROM base AS platform

COPY --chown=rvs:rvs docker/launch_artifact.py docker/healthcheck.py /usr/local/bin/

RUN chmod 0555 /usr/local/bin/launch_artifact.py /usr/local/bin/healthcheck.py \
    && mkdir -p /artifact /config /data \
    && chown -R rvs:rvs /artifact /config /data

USER 10001:10001

VOLUME ["/data"]
EXPOSE 8000

# Liveness only: a degraded (no model/key/index) container is still alive.
# Readiness is checked separately: healthcheck.py ready or GET /api/health/ready.
HEALTHCHECK --interval=30s --timeout=6s --start-period=90s --retries=3 \
    CMD ["python", "/usr/local/bin/healthcheck.py", "live"]

ENTRYPOINT ["python", "/usr/local/bin/launch_artifact.py"]

# Default source-build image (must stay the last stage so plain
# ``docker build .`` still builds the existing entrypoint path).
FROM base AS app

COPY --chown=rvs:rvs runtime /app/runtime
COPY --chown=rvs:rvs business /app/business
COPY --chown=rvs:rvs robot_vacuum /app/robot_vacuum
COPY --chown=rvs:rvs product_ui /app/product_ui
COPY --chown=rvs:rvs project.json README.md /app/
COPY --chown=rvs:rvs docker/entrypoint.py docker/healthcheck.py /usr/local/bin/

RUN chmod 0555 /usr/local/bin/entrypoint.py /usr/local/bin/healthcheck.py \
    && mkdir -p /data /assets \
    && chown -R rvs:rvs /data /app /assets

USER 10001:10001

VOLUME ["/data"]
EXPOSE 8000

# Liveness only: a degraded (no model/key/index) container is still alive.
# Readiness is checked separately: healthcheck.py ready or GET /api/health/ready.
HEALTHCHECK --interval=30s --timeout=6s --start-period=90s --retries=3 \
    CMD ["python", "/usr/local/bin/healthcheck.py", "live"]

ENTRYPOINT ["python", "/usr/local/bin/entrypoint.py"]
