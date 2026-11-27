# Kubernetes variant of the backend image.
#
# The compose deployment mounts knowledge/model/index from the host, which a
# Kubernetes pod cannot rely on (it may be scheduled on any node). They total
# under 100 MB, so this layer bakes them into the image instead.
#
# Build context must be the repository's ``assets/`` directory so the root
# .dockerignore (which excludes assets for the compose image) does not apply:
#
#   docker build -f deploy/k8s/Dockerfile -t rvs-backend:k8s-<git-sh> assets
#
# Secrets are never copied here; they are injected as a Kubernetes Secret.
ARG BASE=rvs-backend:smoke
FROM ${BASE}

COPY --chown=10001:10001 . /assets/
