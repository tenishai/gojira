"""scripts/image.sh: where an install's Gojira image comes from (issue #178).
A clean checkout at a release tag whose image is published copies it; anything
else builds, and says why. Runs the real script against a real git repository
and a fake crane on PATH."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_CRANE = r"""#!/usr/bin/env bash
echo "crane $*" >> "$CALLS"
case "$*" in
  "digest "*:v1.2.0) echo sha256:aaaa ;;
  *) echo "MANIFEST_UNKNOWN" >&2; exit 1 ;;
esac
"""
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env={**os.environ, **GIT_ENV})


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / "a").write_text("1")
    _git(r, "add", "a")
    _git(r, "commit", "-q", "-m", "one")
    _git(r, "tag", "-a", "v1.2.0", "-m", "v1.2.0")
    return r


@pytest.fixture
def ask(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "crane").write_text(FAKE_CRANE)
    (bindir / "crane").chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("")

    def _ask(repo, crane=True, **env):
        # without crane: a PATH that holds git and the shell's tools and nothing installed by hand
        path = f"{bindir}:{os.environ['PATH']}" if crane else "/usr/bin:/bin"
        done = subprocess.run(
            ["bash", "-c", f'. "{ROOT}/scripts/image.sh" && gojira_image_source "$1" ghcr.io/acme/gojira', "_", str(repo)],
            capture_output=True, text=True, env={**os.environ, **env, "PATH": path, "CALLS": str(calls)},
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip().split(" ", 2), calls.read_text()

    return _ask


def test_a_clean_checkout_at_a_published_tag_copies(repo, ask):
    (kind, tag, rest), calls = ask(repo)
    assert (kind, tag, rest) == ("copy", "v1.2.0", "sha256:aaaa")
    assert calls.strip() == "crane digest ghcr.io/acme/gojira:v1.2.0"


def test_a_tag_whose_image_is_not_published_builds_and_says_so(repo, ask):
    (repo / "b").write_text("2")
    _git(repo, "add", "b")
    _git(repo, "commit", "-q", "-m", "two")
    _git(repo, "tag", "-a", "v1.3.0", "-m", "v1.3.0")
    (kind, tag, why), _ = ask(repo)
    assert kind == "build" and tag == "v1.3.0" and "not published" in why


def test_a_checkout_between_releases_builds_named_after_the_nearest_tag(repo, ask):
    (repo / "b").write_text("2")
    _git(repo, "add", "b")
    _git(repo, "commit", "-q", "-m", "two")
    (kind, tag, why), calls = ask(repo)
    assert kind == "build" and tag.startswith("v1.2.0-1-g") and "not at a release tag" in why
    assert calls == ""   # nothing asked of the registry


def test_a_dirty_checkout_at_a_tag_builds(repo, ask):
    (repo / "a").write_text("changed")
    (kind, tag, why), _ = ask(repo)
    assert kind == "build" and tag.startswith("v1.2.0-dirty-") and "not at a release tag" in why


def test_the_build_can_be_forced(repo, ask):
    (kind, tag, why), calls = ask(repo, GOJIRA_IMAGE_SOURCE="build")
    assert (kind, tag, why) == ("build", "v1.2.0", "GOJIRA_IMAGE_SOURCE=build") and calls == ""


def test_without_crane_the_build_runs_and_names_the_tool(repo, ask):
    (kind, tag, why), _ = ask(repo, crane=False)
    assert kind == "build" and tag == "v1.2.0" and "crane is not installed" in why


def test_bootstrap_copies_or_builds_from_the_scripts_answer():
    """bootstrap.sh reads the one line and branches on it; the copy is checked
    against the published digest once the registry answers."""
    text = (ROOT / "scripts" / "bootstrap.sh").read_text()
    assert '. "$REPO_ROOT/scripts/image.sh"' in text
    assert 'read -r IMAGE_SOURCE IMAGE_TAG IMAGE_WHY <<<"$(gojira_image_source "$REPO_ROOT" "$RELEASES")"' in text
    assert "copy_release_image" in text and "cloud_build_image" in text
    image_sh = (ROOT / "scripts" / "image.sh").read_text()
    assert "gcloud builds submit" in image_sh and "crane copy" in image_sh
    assert '[ "$IMAGE_DIGEST" != "${PUBLISHED_DIGEST:-}" ]' in text
