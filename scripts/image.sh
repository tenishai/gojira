#!/usr/bin/env bash
# Where an install's Gojira image comes from (issue #178). Sourced by
# scripts/bootstrap.sh; tests run it with fake tools on PATH.
#
#   gojira_image_source <repo root> <releases repository>
#
# prints one line:
#   copy <tag> <digest>     the checkout sits exactly on a release tag and
#                           <releases>:<tag> is published: copy that image
#   build <tag> <reason>    build on Cloud Build, named <tag>, because <reason>
#
# A clean checkout at a release tag copies the published image instead of
# building it: minutes instead of a Cloud Build, and the same bytes every
# install of that release runs. Anything else builds: a checkout between
# releases or with changes (the describe tag carries -N-g<sha> or -dirty), a
# tag whose image is not published yet (the release workflow is still running,
# or the tag predates it), a machine without crane, or GOJIRA_IMAGE_SOURCE=build
# for a developer who wants the build.
gojira_image_source() {
  local root="$1" releases="$2" tag exact digest
  git -C "$root" fetch --quiet --tags origin 2>/dev/null || true
  tag="$(git -C "$root" describe --tags --always --abbrev=12 --dirty="-dirty-$(date -u +%H%M%S)" 2>/dev/null \
    || date -u +%Y%m%d%H%M%S)"
  if [ "${GOJIRA_IMAGE_SOURCE:-}" = build ]; then
    echo "build $tag GOJIRA_IMAGE_SOURCE=build"; return
  fi
  exact="$(git -C "$root" describe --tags --exact-match 2>/dev/null || true)"
  if [ -z "$exact" ] || [ "$exact" != "$tag" ]; then
    echo "build $tag the checkout is not at a release tag ($tag)"; return
  fi
  if ! command -v crane >/dev/null; then
    echo "build $tag crane is not installed (brew install crane / go-containerregistry)"; return
  fi
  if ! digest="$(crane digest "${releases}:${exact}" 2>/dev/null)" || [ -z "$digest" ]; then
    echo "build $tag ${releases}:${exact} is not published (the release workflow runs on the tag push; wait for it, or build)"; return
  fi
  echo "copy $exact $digest"
}

# Build the image on Cloud Build as <AR_PATH>/gojira:<IMAGE_TAG> from REPO_ROOT
# (the caller has enabled the API).
# Cloud Build, not a local docker: it works from ARM machines too. A project
# that has never built before answers PERMISSION_DENIED — to its own owner —
# for about a minute after the API is enabled, while Google grants the build
# service its identity (first install into a fresh project, 2026-09-29). Wait
# and retry that one error; any other failure is the build's own.
cloud_build_image() {
  BUILD_LOG="$(mktemp)"
  for attempt in 1 2 3; do
    if gcloud builds submit --tag "${AR_PATH}/gojira:${IMAGE_TAG}" --project "$PROJECT" "$REPO_ROOT" \
        2>&1 | tee "$BUILD_LOG"; then
      break
    fi
    if [ "$attempt" = 3 ] || ! grep -q PERMISSION_DENIED "$BUILD_LOG"; then
      rm -f "$BUILD_LOG"
      echo "error: Cloud Build failed" >&2; exit 1
    fi
    echo "Cloud Build is not ready in this project yet — waiting 45s (attempt $attempt of 3)"
    sleep 45
  done
  rm -f "$BUILD_LOG"
}

# Copy the published release <source> (tag@digest) to <target> (repo:tag), every
# platform of it. Artifact Registry sometimes drops an HTTP/2 upload stream
# mid-copy ("stream error … PROTOCOL_ERROR", the first v1.8.0 install on
# 2026-12-13); the copy is idempotent (crane skips the blobs already there), so
# a failed attempt is tried again, three in all. The digest read back after
# this is what decides whether the copy is the release.
copy_release_image() {
  local source="$1" target="$2" attempt
  for attempt in 1 2 3; do
    if crane copy "$source" "$target"; then
      return 0
    fi
    [ "$attempt" = 3 ] && break
    echo "the copy into ${target%%:*} did not finish — trying again in 10s (attempt $attempt of 3)"
    sleep 10
  done
  echo "error: could not copy $source to $target in three attempts" >&2
  exit 1
}

