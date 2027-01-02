#!/usr/bin/env bash
# Cut a Gojira release: a vX.Y.Z tag on main, and a GitHub release behind it.
#
#   make release VERSION=v1.5.0     # or: ./scripts/release.sh v1.5.0
#
# One run. The version lives in the tag and nowhere on main (pyproject.toml
# reads it from git at build time, issue #169), so there is no bump to merge:
#   1. refuses unless on main, with no tracked changes, at origin/main, the tag
#      absent here and on origin, and CI green on this very commit; then the
#      image must pass its scan: a release.yml dry run on this commit that
#      passed in the last day, or one this script starts and waits for
#   2. tags that commit, pushes the tag, publishes the GitHub release with
#      generated notes
# Nothing here pushes to main. The pushed tag runs .github/workflows/pypi.yml,
# which builds the package at the tag and publishes it. Installs that check out
# the tag build gojira:vX.Y.Z@sha256:<digest> (scripts/bootstrap.sh names the
# image after the nearest tag; the package inside reports the same version).
#
# The release notes are CHANGELOG.md's entry for the version: the `## [vX.Y.Z]`
# section when a pull request already moved it there, else the `## [Unreleased]`
# section as it stands, with GitHub's generated list of pull requests under it.
# When the notes came from [Unreleased], the script then moves that section
# under the version heading on a branch and opens the pull request for it, so
# the file catches up without anyone typing; merging it is not what the release
# waits for. Nothing here pushes to main.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

VERSION="${1:?usage: scripts/release.sh vX.Y.Z   (make release VERSION=vX.Y.Z)}"
[[ "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "error: version must look like v1.2.0 (got $VERSION)" >&2; exit 2; }

for tool in git gh; do
  command -v "$tool" >/dev/null || { echo "error: $tool not installed" >&2; exit 1; }
done

branch="$(git rev-parse --abbrev-ref HEAD)"
[ "$branch" = "main" ] || { echo "error: release from main (this is $branch)" >&2; exit 2; }
[ -z "$(git status --porcelain --untracked-files=no)" ] \
  || { echo "error: tracked files have changes; commit or stash them first" >&2; exit 2; }
git fetch --quiet --tags origin
head="$(git rev-parse HEAD)"
[ "$head" = "$(git rev-parse origin/main)" ] \
  || { echo "error: main is not at origin/main; pull first" >&2; exit 2; }
if git rev-parse -q --verify "refs/tags/$VERSION" >/dev/null; then
  echo "error: $VERSION already exists" >&2; exit 2
fi
if [ -n "$(git ls-remote --tags origin "refs/tags/$VERSION")" ]; then
  echo "error: $VERSION already exists on origin" >&2; exit 2
fi

# The tag is permanent; the commit under it must be one CI passed. The ci
# workflow's summary job fails unless every job passed, so its conclusion is
# the whole answer.
ci="$(gh run list --commit "$head" --workflow ci.yaml --json status,conclusion \
  --jq '[.[] | select(.status == "completed")] | .[0].conclusion // empty' 2>/dev/null || true)"
[ "$ci" = "success" ] || {
  echo "error: CI has not passed on ${head:0:12} (${ci:-no completed run}); wait for it, or fix it, before tagging" >&2
  exit 2
}

# The image must pass its scan before the tag, not on it: advisories land every
# week against an image that has not changed, and a tag whose scan fails
# publishes no image (v1.7.0, v1.10.0). release.yml's dry run on main builds,
# checks and scans exactly what the tag would; a pass on this commit from the
# last day is enough, else one is started here and waited for (~10 minutes).
recent_scan="$(gh run list --commit "$head" --workflow release.yml --limit 20 --json conclusion,createdAt \
  --jq '[.[] | select(.conclusion == "success" and (now - (.createdAt | fromdateiso8601)) < 86400)] | length' \
  2>/dev/null || true)"
if [ "${recent_scan:-0}" = "0" ]; then
  echo "scanning the image at ${head:0:12} before tagging (release.yml dry run, about 10 minutes)…"
  gh workflow run release.yml --ref main
  scan_run=""
  for _ in $(seq 1 30); do
    scan_run="$(gh run list --commit "$head" --workflow release.yml --event workflow_dispatch --limit 1 \
      --json databaseId,status --jq '.[] | select(.status != "completed") | .databaseId' 2>/dev/null || true)"
    [ -n "$scan_run" ] && break
    sleep "${RELEASE_POLL_SECONDS:-5}"
  done
  [ -n "$scan_run" ] || { echo "error: the scan run did not start; see gh run list --workflow release.yml" >&2; exit 2; }
  gh run watch "$scan_run" --exit-status >/dev/null || {
    echo "error: the image failed its scan (or its build) on ${head:0:12}; nothing is tagged." >&2
    echo "       see: gh run view $scan_run --log-failed" >&2
    exit 2
  }
fi

# The notes: one CHANGELOG section, by heading. Blank means "nothing written".
changelog_section() {  # $1 = the heading text, e.g. "## [v1.6.0]" or "## [Unreleased]"
  [ -f CHANGELOG.md ] || return 0
  awk -v h="$1" 'index($0, h) == 1 { p = 1; next } /^## \[/ { if (p) exit } p' CHANGELOG.md
}
notes_from="$VERSION"
notes="$(changelog_section "## [$VERSION]")"
if [ -z "$(printf '%s' "$notes" | tr -d '[:space:]')" ]; then
  notes_from="Unreleased"
  notes="$(changelog_section "## [Unreleased]")"
fi
notes_file="$(mktemp)"
trap 'rm -f "$notes_file"' EXIT
if [ -n "$(printf '%s' "$notes" | tr -d '[:space:]')" ]; then
  printf '%s\n' "$notes" > "$notes_file"
else
  echo "warning: CHANGELOG.md has nothing under '## [$VERSION]' or '## [Unreleased]'; the release notes are GitHub's generated list only" >&2
  notes_from=""
fi

git tag -a "$VERSION" -m "Gojira $VERSION"
git push --quiet origin "$VERSION"
if [ -n "$notes_from" ]; then
  # The CHANGELOG entry first, GitHub's generated list of pull requests after it.
  gh release create "$VERSION" --title "Gojira $VERSION" --notes-file "$notes_file" --generate-notes
else
  gh release create "$VERSION" --title "Gojira $VERSION" --generate-notes
fi
echo "released $VERSION — the tag runs pypi.yml and release.yml: ghcr.io/tenishai/gojira:$VERSION is the image installs copy, and the Clusters page offers it"

if [ "$notes_from" = "Unreleased" ]; then
  # The file catches up with the tag: [Unreleased] becomes this version, on a
  # branch, as a pull request. main takes pull requests only (the ruleset), so
  # this is as far as a script goes; the release is done whether or not it
  # merges today.
  changelog_branch="chore/changelog-$VERSION"
  today="$(date -u +%Y-%m-%d)"
  awk -v v="$VERSION" -v d="$today" '{ print } $0 == "## [Unreleased]" { print ""; print "## [" v "] - " d }' \
    CHANGELOG.md > "$notes_file.changelog" && mv "$notes_file.changelog" CHANGELOG.md
  git checkout --quiet -b "$changelog_branch"
  git add CHANGELOG.md
  git commit --quiet -s -m "CHANGELOG: $VERSION" -m "The [Unreleased] entry becomes $VERSION; opened by scripts/release.sh after the tag. The release notes already carry it."
  git push --quiet -u origin "$changelog_branch"
  pr_url="$(gh pr create --title "CHANGELOG: $VERSION" --base main --head "$changelog_branch" \
    --body "Opened by scripts/release.sh after tagging $VERSION: the [Unreleased] entry moves under its version heading. The release notes already carry the text; merge whenever." 2>/dev/null || true)"
  git checkout --quiet main
  echo "CHANGELOG: [Unreleased] moved under $VERSION on $changelog_branch${pr_url:+ — $pr_url}; merge it whenever"
fi
