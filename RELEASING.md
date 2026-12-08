# Releasing

A release is a `vX.Y.Z` tag on `main` with a GitHub release behind it. The
version lives in the tag and nowhere on `main`: `pyproject.toml` declares it
dynamic and setuptools-scm reads the nearest `v*` tag at build time, so there
is no bump to merge and no release pull request (issue #169). One command; the
script does the steps, this file is the checklist around it.

1. **Audit `[Unreleased]` in CHANGELOG.md against the log.** `git log --oneline
   v<previous>..HEAD`; every change a user would notice has an entry, and an
   `### Upgrading` paragraph says what an install must do (a new `gojira.env`
   knob, a migration that needs a backup). That section is the release notes;
   nothing moves by hand.
2. **Wait for CI on the commit you will tag.** `make release` refuses a commit
   whose `ci` run has not passed: the tag is permanent, so the commit under it
   is one CI judged.
3. **Release:** from a clean checkout of `main` at `origin/main`,
   `make release VERSION=vX.Y.Z`. It refuses off `main`, with tracked changes,
   behind `origin/main`, for a tag that exists here or on origin, or without a
   green CI run on the commit; then it tags the commit, pushes the tag and
   publishes the GitHub release: CHANGELOG.md's entry for the version (the
   `## [vX.Y.Z]` section if one exists, else `## [Unreleased]`) with GitHub's
   generated list of pull requests under it. When the notes came from
   `[Unreleased]`, the script then moves that section under the version
   heading on `chore/changelog-vX.Y.Z` and opens the pull request for it;
   `main` takes pull requests only, so that merge is a click, and the release
   does not wait for it. `git tag` and `gh release create` are separate acts;
   the script does both so neither is forgotten. Nothing pushes to `main`.
4. **Check the release page** lists the tag and the notes read right, and merge
   the CHANGELOG pull request when it suits.
5. **PyPI gets the package.** The pushed tag runs `.github/workflows/pypi.yml`,
   which refuses a tag that isn't `vX.Y.Z`-shaped or isn't on main, builds the
   sdist and wheel at the tag in a job with no upload token (the wheel must be
   named exactly the tag's version, which is how a build off the tag fails),
   and publishes them as `tenish-gojira` by Trusted Publishing from a job that
   only downloads those files. Check the run passed
   (`gh run list --workflow pypi.yml --limit 1`) and that
   https://pypi.org/project/tenish-gojira/ shows the version. A failed run is
   re-run from the tag: `gh workflow run pypi.yml --ref vX.Y.Z`. The upload
   needs a trusted publisher on pypi.org, set up once by a PyPI owner of
   `tenish-gojira`: owner `tenishai`, repository `gojira`, workflow `pypi.yml`,
   environment `pypi`. No token is stored in the repository.
6. **Installs pick it up** with `make install` from a clone at the tag: the
   image is built as `gojira:vX.Y.Z@sha256:<digest>` and both `/healthz` and
   the package inside report the version. Between releases an install names its
   build `vX.Y.Z-<n>-g<commit>` and the package inside is `X.Y.(Z+1).dev<n>+g<commit>`.

Tags are for maintainers (the `v*` ruleset); the release workflow of record is
`scripts/release.sh`, not CI.
