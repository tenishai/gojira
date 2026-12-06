"""scripts/release.sh: a release is a tag on a green main commit, in one run
(issue #169). The version lives in the tag; nothing on main names it, so
there is no bump and no pull request. Runs the real script against fake
git/gh in a scratch tree; the refusals are the point — a release cut from the
wrong place is the kind of mistake a tag makes permanent."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FAKE = r"""#!/usr/bin/env bash
tool="$(basename "$0")"
echo "$tool $*" >> "$CALLS"
case "$tool $*" in
  "git rev-parse --abbrev-ref HEAD") echo "${BRANCH:-main}" ;;
  "git status --porcelain --untracked-files=no") [ -n "${DIRTY:-}" ] && echo " M gojira/x.py" ;;
  "git rev-parse HEAD") echo aaaa0000aaaa0000 ;;
  "git rev-parse origin/main") echo "${ORIGIN:-aaaa0000aaaa0000}" ;;
  "git rev-parse -q --verify refs/tags/"*) [ -n "${TAG_EXISTS:-}" ] && exit 0; exit 1 ;;
  "git ls-remote --tags origin refs/tags/"*) [ -n "${REMOTE_TAG:-}" ] && echo "bbbb refs/tags/v1.2.0" ;;
  "gh run list --commit aaaa0000aaaa0000 --workflow ci.yaml "*)
    # gh applies the script's --jq itself; the fake answers what jq would:
    # the conclusion of the newest completed run, or nothing.
    echo "${CI_ANSWER-success}" ;;
esac
exit 0
"""


@pytest.fixture
def run(tmp_path):
    tree = tmp_path / "tree"
    (tree / "scripts").mkdir(parents=True)
    (tree / "scripts" / "release.sh").write_text((ROOT / "scripts" / "release.sh").read_text())
    (tree / "pyproject.toml").write_text('[project]\nname = "tenish-gojira"\ndynamic = ["version"]\n')
    (tree / "CHANGELOG.md").write_text("# Changelog\n\n## [v1.2.0] - 2026-12-06\n\n- a change\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("git", "gh"):
        (bindir / tool).write_text(FAKE)
        (bindir / tool).chmod(0o755)
    calls = tmp_path / "calls"

    def _run(version="v1.2.0", **env):
        calls.write_text("")
        done = subprocess.run(
            ["bash", str(tree / "scripts" / "release.sh"), version],
            capture_output=True, text=True,
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls), **env},
        )
        return done, calls.read_text().splitlines(), tree

    return _run


def test_one_run_tags_the_green_main_commit_and_publishes(run):
    done, calls, tree = run()
    assert done.returncode == 0, done.stderr
    assert "git tag -a v1.2.0 -m Gojira v1.2.0" in calls
    assert "git push --quiet origin v1.2.0" in calls
    assert "gh release create v1.2.0 --title Gojira v1.2.0 --generate-notes" in calls
    # every check before the tag: fetch, origin, the tag here and on origin, CI
    tag_at = calls.index("git tag -a v1.2.0 -m Gojira v1.2.0")
    for check in ("git fetch --quiet --tags origin", "git rev-parse origin/main",
                  "git ls-remote --tags origin refs/tags/v1.2.0"):
        assert calls.index(check) < tag_at, check
    assert any(c.startswith("gh run list --commit aaaa0000aaaa0000 --workflow ci.yaml") and calls.index(c) < tag_at for c in calls)
    # nothing is written to the tree and nothing but the tag is pushed
    assert not any(c.startswith(("git commit", "git checkout", "git add", "gh pr", "uv ")) for c in calls)
    assert 'dynamic = ["version"]' in (tree / "pyproject.toml").read_text()
    assert "released v1.2.0" in done.stdout and "warning" not in done.stderr


def test_main_is_never_pushed(run):
    done, calls, _ = run()
    assert done.returncode == 0, done.stderr
    assert not any(c.startswith("git push") and " main" in f" {c} " for c in calls)


@pytest.mark.parametrize("version", ["1.2.0", "v1.2", "v1.2.0-rc1", "latest"])
def test_only_a_plain_vx_y_z_is_a_version(run, version):
    done, calls, _ = run(version)
    assert done.returncode == 2 and "must look like v1.2.0" in done.stderr
    assert not any(c.startswith("git push") for c in calls)


@pytest.mark.parametrize("env,word", [
    ({"BRANCH": "feat/x"}, "release from main"),
    ({"DIRTY": "1"}, "tracked files have changes"),
    ({"ORIGIN": "bbbb"}, "not at origin/main"),
    ({"TAG_EXISTS": "1"}, "already exists"),
    ({"REMOTE_TAG": "1"}, "already exists on origin"),
    ({"CI_ANSWER": "failure"}, "CI has not passed"),
    ({"CI_ANSWER": "cancelled"}, "CI has not passed"),
    ({"CI_ANSWER": ""}, "no completed run"),   # in progress, or never ran
])
def test_refusals_happen_before_anything_is_tagged(run, env, word):
    done, calls, _ = run(**env)
    assert done.returncode == 2 and word in done.stderr, done.stderr
    assert not any(c.startswith(("git tag", "git push", "gh release")) for c in calls)


def test_a_changelog_still_unreleased_is_a_warning_not_a_refusal(run):
    """The CHANGELOG move is not what gates the tag (issue #169): say so on
    stderr and release; the move follows in a one-line pull request."""
    done, calls, tree = run()
    (tree / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n- a change\n")
    done, calls, _ = run()
    assert done.returncode == 0, done.stderr
    assert "warning: CHANGELOG.md has no '## [v1.2.0]' heading" in done.stderr
    assert "git tag -a v1.2.0 -m Gojira v1.2.0" in calls
