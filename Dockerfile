# Gojira runs anywhere the operator has gcloud creds — laptop, VM, or in-cluster
# with Workload Identity. The v0.1 backend shells out to git, gcloud, and
# kubectl (with the GKE auth plugin), so the image carries all three. REST to
# GitHub is httpx; no `gh` needed when running the GitHub App backend.
#
# The base comes from mirror.gcr.io, Google's copy of Docker Hub: the same digest,
# without Docker Hub's sign-in and rate limits on shared CI runners (v1.10.2's
# release could not pull from Docker Hub three times in a row).

FROM mirror.gcr.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
COPY --from=ghcr.io/astral-sh/uv:0.12.0@sha256:606e70c71c852d03f611b1e56a195d08648507018a7057fab82c4974c4eae105 /uv /bin/uv

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    USE_GKE_GCLOUD_AUTH_PLUGIN=True \
    GOJIRA_HOST=0.0.0.0 \
    GOJIRA_PORT=8080

# git (clone/push), plus the Google Cloud CLI repo for gcloud + kubectl +
# the GKE auth plugin that `get-credentials` needs to build a working kubeconfig.
# upgrade first: the base image lags Debian security releases by days —
# long enough for a scanner to be right about it (Wiz 2026-09-12, libc6).
# The three Google packages are pinned to one Cloud SDK release, so two builds
# of one commit carry the same gcloud, the same kubectl binaries and the same
# auth plugin, and .grype.yaml can name what it waives. Bump GCLOUD_VERSION
# on purpose (the apt repo keeps about fifty releases).
ARG GCLOUD_VERSION=595.0.0
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
        git curl gnupg ca-certificates apt-transport-https \
    && curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \
        | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \
        > /etc/apt/sources.list.d/google-cloud-sdk.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        "google-cloud-cli=${GCLOUD_VERSION}-0" \
        "kubectl=1:${GCLOUD_VERSION}-0" \
        "google-cloud-cli-gke-gcloud-auth-plugin=${GCLOUD_VERSION}-0" \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && gcloud --version | head -1 && kubectl version --client

# crane: an upgrade of an app deployed from `image:` is Gojira's own copy of
# the published image into the install's registry (issue #178), and gcloud
# copies nothing between registries. One release, pinned by its sha256 for
# each architecture; `crane version` is the build's proof it runs. A bare ARG:
# under buildx's docker-container driver a default would stick, and the
# classic builder (Cloud Build) leaves it empty, so amd64 is the fallback.
ARG TARGETARCH
RUN set -eu; case "${TARGETARCH:-amd64}" in \
      amd64) f=go-containerregistry_Linux_x86_64.tar.gz; sum=0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0 ;; \
      arm64) f=go-containerregistry_Linux_arm64.tar.gz; sum=898c0cff975f898a33e8c4580bdafb0e7c02c7faa33374e946762f97c4ab7110 ;; \
      *) echo "no crane build for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSLo /tmp/crane.tgz "https://github.com/google/go-containerregistry/releases/download/v0.22.1/$f" \
    && echo "$sum  /tmp/crane.tgz" | sha256sum -c - >/dev/null \
    && tar -xzf /tmp/crane.tgz -C /usr/local/bin crane && rm /tmp/crane.tgz \
    && crane version

# The package is built in its own stage so the repository's .git, which the
# version comes from, never reaches the image: setuptools-scm reads the nearest
# v* tag at build time (issue #169), the same tag scripts/bootstrap.sh names the
# image after. A build context without .git (or without the tags fetched) builds
# a version that is wrong, not a build that fails: .dockerignore and
# .gcloudignore keep .git in, bootstrap fetches the tags first, and the
# check after the sync refuses a version no tag reached. Build from a clone:
# a git worktree's .git is a one-line file pointing outside the context.
# A dirty checkout builds a version with a dirty marker, as bootstrap names it.
FROM base AS build
WORKDIR /app
# The whole tracked tree, not a hand-picked part of it: a tracked file missing
# from the context is a deleted file to git, the tree reads as dirty, and the
# version gains a dirty marker (at a tag, 1.5.0 would become 1.5.1.dev0).
# .dockerignore lists only untracked things. Nothing of this reaches the image
# but /app/.venv.
COPY . .
# Exactly the locked set, into /app/.venv, on the image's own interpreter. The
# postgres extra rides along so one image serves both databases: which one is
# a Secret on the deployed Gojira, not a build.
ENV UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1
RUN uv sync --locked --no-dev --no-editable --extra postgres \
    && /app/.venv/bin/python -c 'from importlib.metadata import version; v = version("tenish-gojira"); print("tenish-gojira", v); assert not v.startswith("0.0"), "no v* tag reached the build"'

FROM base
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

# Non-root. /home/gojira holds the kubeconfig gcloud writes at runtime.
RUN useradd --create-home --uid 10001 gojira && chown -R gojira:gojira /app
USER gojira

EXPOSE 8080
CMD ["python", "-m", "gojira.web"]
