#!/usr/bin/env bash
# Cut a Gojira release: a vX.Y.Z tag on main, and a GitHub release behind it.
#
#   make release VERSION=v1.5.0     # or: ./scripts/release.sh v1.5.0
#
# One run. The version lives in the tag and nowhere on main (pyproject.toml
# reads it from git at build time, issue #169), so there is no bump to merge:
#   1. refuses unless on main, with no tracked changes, at origin/main, the tag
#      absent here and on origin, and CI green on this very commit
#   2. tags that commit, pushes the tag, publishes the GitHub release with
#      generated notes
# Nothing here pushes to main. The pushed tag runs .github/workflows/pypi.yml,
# which builds the package at the tag and publishes it. Installs that check out
# the tag build gojira:vX.Y.Z@sha256:<digest> (scripts/bootstrap.sh names the
# image after the nearest tag; the package inside reports the same version).
#
# CHANGELOG.md's [Unreleased] section is moved under the version in the last
# pull request before the release (RELEASING.md). It is not what gates the tag:
# a release whose CHANGELOG still says [Unreleased] is warned about, and the
# move follows in a one-line pull request.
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

if [ -f CHANGELOG.md ] && ! grep -q "^## \[$VERSION\]" CHANGELOG.md; then
  echo "warning: CHANGELOG.md has no '## [$VERSION]' heading; the release notes come from GitHub. Move [Unreleased] under it in a follow-up pull request." >&2
fi

git tag -a "$VERSION" -m "Gojira $VERSION"
git push --quiet origin "$VERSION"
gh release create "$VERSION" --title "Gojira $VERSION" --generate-notes
echo "released $VERSION — the tag runs pypi.yml; installs that check out $VERSION build gojira:$VERSION@sha256:<digest>"
