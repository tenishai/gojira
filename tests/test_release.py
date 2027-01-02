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
  "gh run list --commit aaaa0000aaaa0000 --workflow release.yml --limit 20 "*)
    echo "${SCAN_RECENT-1}" ;;   # passing dry runs on this commit in the last day
  "gh run list --commit aaaa0000aaaa0000 --workflow release.yml --event workflow_dispatch "*)
    echo "${SCAN_RUN-777}" ;;    # the dry run the script started
  "gh run watch "*) exit "${SCAN_EXIT:-0}" ;;
  "gh release create "*)
    # keep the notes the script handed over, so a test can read them
    prev=""; for a in "$@"; do [ "$prev" = "--notes-file" ] && cp "$a" "$CALLS.notes"; prev="$a"; done ;;
  "gh pr create "*) echo "https://github.com/acme/gojira/pull/9" ;;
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
        (tmp_path / "calls.notes").unlink(missing_ok=True)
        done = subprocess.run(
            ["bash", str(tree / "scripts" / "release.sh"), version],
            capture_output=True, text=True,
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "CALLS": str(calls), **env},
        )
        return done, calls.read_text().splitlines(), tree

    return _run


def _notes(tree):
    return (tree.parent / "calls.notes").read_text() if (tree.parent / "calls.notes").exists() else None


def test_one_run_tags_the_green_main_commit_and_publishes(run):
    done, calls, tree = run()
    assert done.returncode == 0, done.stderr
    assert "git tag -a v1.2.0 -m Gojira v1.2.0" in calls
    assert "git push --quiet origin v1.2.0" in calls
    # the notes are the CHANGELOG's entry for the version, GitHub's list under them
    release = next(c for c in calls if c.startswith("gh release create v1.2.0 "))
    assert "--title Gojira v1.2.0" in release and "--notes-file" in release and "--generate-notes" in release
    assert _notes(tree) == "\n- a change\n"
    # every check before the tag: fetch, origin, the tag here and on origin, CI
    tag_at = calls.index("git tag -a v1.2.0 -m Gojira v1.2.0")
    for check in ("git fetch --quiet --tags origin", "git rev-parse origin/main",
                  "git ls-remote --tags origin refs/tags/v1.2.0"):
        assert calls.index(check) < tag_at, check
    assert any(c.startswith("gh run list --commit aaaa0000aaaa0000 --workflow ci.yaml") and calls.index(c) < tag_at for c in calls)
    # the heading was already there: nothing is written to the tree and nothing but the tag is pushed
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


def test_an_unreleased_entry_is_the_notes_and_the_heading_move_is_opened_by_the_script(run):
    """Nobody moves the heading before the tag any more: [Unreleased] is the
    release notes as it stands, and after the tag the script moves it under the
    version on a branch and opens the pull request. main is never pushed."""
    done, calls, tree = run()
    (tree / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n### Added\n\n- a change\n\n## [v1.1.0] - 2026-11-01\n\n- older\n")
    done, calls, tree = run()
    assert done.returncode == 0, done.stderr
    assert "warning" not in done.stderr
    assert _notes(tree) == "\n### Added\n\n- a change\n"   # $(...) drops the trailing blank line
    tag_at = calls.index("git tag -a v1.2.0 -m Gojira v1.2.0")
    assert any(c.startswith("gh release create v1.2.0 ") and "--notes-file" in c for c in calls)
    # the move: branch, commit, push the branch, open the PR, back to main; all after the tag
    for check in ("git checkout --quiet -b chore/changelog-v1.2.0", "git add CHANGELOG.md",
                  "git push --quiet -u origin chore/changelog-v1.2.0", "git checkout --quiet main"):
        assert calls.index(check) > tag_at, check
    assert any(c.startswith("git commit --quiet -s -m CHANGELOG: v1.2.0") for c in calls)
    assert any(c.startswith("gh pr create --title CHANGELOG: v1.2.0 --base main --head chore/changelog-v1.2.0") for c in calls)
    assert not any(c.startswith("git push") and " main" in f" {c} " for c in calls)
    text = (tree / "CHANGELOG.md").read_text()
    assert text.startswith("# Changelog\n\n## [Unreleased]\n\n## [v1.2.0] - ")
    assert "\n\n### Added\n\n- a change\n\n## [v1.1.0] - 2026-11-01\n" in text
    assert "merge it whenever" in done.stdout and "pull/9" in done.stdout


def test_an_empty_changelog_entry_means_generated_notes_only_and_a_warning(run):
    done, calls, tree = run()
    (tree / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n## [v1.1.0] - 2026-11-01\n\n- older\n")
    done, calls, tree = run()
    assert done.returncode == 0, done.stderr
    assert "warning: CHANGELOG.md has nothing under" in done.stderr
    assert "gh release create v1.2.0 --title Gojira v1.2.0 --generate-notes" in calls
    assert _notes(tree) is None
    assert not any(c.startswith(("gh pr", "git checkout", "git commit")) for c in calls)


def test_a_scan_that_passed_today_on_this_commit_is_enough(run):
    done, calls, _ = run()
    assert done.returncode == 0, done.stderr
    assert not any(c.startswith(("gh workflow run", "gh run watch")) for c in calls)


def test_without_one_the_script_scans_the_image_before_the_tag(run):
    done, calls, _ = run(SCAN_RECENT="0")
    assert done.returncode == 0, done.stderr
    tag_at = calls.index("git tag -a v1.2.0 -m Gojira v1.2.0")
    assert calls.index("gh workflow run release.yml --ref main") < calls.index("gh run watch 777 --exit-status") < tag_at


def test_an_image_that_fails_its_scan_is_never_tagged(run):
    done, calls, _ = run(SCAN_RECENT="0", SCAN_EXIT="1")
    assert done.returncode == 2 and "failed its scan" in done.stderr and "gh run view 777" in done.stderr
    assert not any(c.startswith(("git tag", "git push", "gh release")) for c in calls)


def test_a_scan_that_never_starts_is_a_refusal(run):
    done, calls, _ = run(SCAN_RECENT="0", SCAN_RUN="", RELEASE_POLL_SECONDS="0")
    assert done.returncode == 2 and "did not start" in done.stderr
    assert not any(c.startswith(("git tag", "git push", "gh release")) for c in calls)
