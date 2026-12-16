"""The repo's own CI: GitHub-hosted runners only, and one `ci` summary job that
is green only when every other job is (agora discussion 71, rule 4)."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yaml"


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def test_every_job_runs_on_a_github_hosted_runner():
    jobs = _jobs()
    assert jobs
    for name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-latest", f"job {name!r} could reach a self-hosted runner"


def test_the_ci_job_needs_every_other_job_and_fails_unless_all_passed():
    jobs = _jobs()
    ci = jobs["ci"]
    others = sorted(n for n in jobs if n != "ci")
    assert sorted(ci["needs"]) == others, "a job the summary doesn't need can fail without failing `ci`"
    assert ci["if"] == "always()", "a skipped `ci` would let a failed job pass the ruleset"
    expected = ",".join(["success"] * len(others))
    assert any(f'= "{expected}"' in step.get("run", "") for step in ci["steps"]), \
        "the summary must compare every needed result with success"


def test_every_action_is_pinned_to_a_commit_sha():
    """A tag can be moved after review; a commit SHA cannot."""
    pinned = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
    unpinned = [
        step["uses"]
        for job in _jobs().values()
        for step in job.get("steps", [])
        if "uses" in step and not step["uses"].startswith("./") and not pinned.match(step["uses"])
    ]
    assert not unpinned, f"pin these to a full commit SHA with a `# vX.Y.Z` comment: {unpinned}"


PYPI = WORKFLOW.parent / "pypi.yml"


def test_pypi_publishes_only_a_tag_by_trusted_publishing():
    """Each guard pypi.yml's header promises, pinned so deleting it fails here."""
    doc = yaml.safe_load(PYPI.read_text())
    default = doc.get("permissions")
    assert default == {"contents": "read"}, "the workflow default mints no OIDC token"
    jobs = doc["jobs"]
    oidc = [name for name, job in jobs.items() if job.get("permissions", {}).get("id-token")]
    assert oidc == ["pypi"], f"only the pypi job may mint an OIDC token, not {oidc}"
    build, pypi = jobs["build"], jobs["pypi"]
    assert build["permissions"] == {"contents": "read"}, "the build runs unpinned code: no token"
    assert pypi["needs"] == ["build"]
    assert pypi["permissions"] == {"id-token": "write"}, "the token, and nothing beside it"
    assert pypi.get("if") == "github.ref_type == 'tag'", "a dry run never asks for the token"
    # The publishing job runs no script of its own, so no build dependency runs where the
    # OIDC token can be minted (pypa/gh-action-pypi-publish's README).
    assert [s for s in pypi["steps"] if "run" in s] == []
    used = [s.get("uses", "").split("@")[0] for s in pypi["steps"]]
    assert used == ["actions/download-artifact", "pypa/gh-action-pypi-publish"], (
        f"the token job fetches the built files and publishes them, nothing else: {used}"
    )
    assert pypi["environment"]["name"] == "pypi", "the trusted publisher names this environment"
    action = "pypa/gh-action-pypi-publish@"
    publish = [s for s in pypi["steps"] if s.get("uses", "").startswith(action)]
    assert len(publish) == 1
    step = publish[0]
    assert step.get("if") == "github.ref_type == 'tag'", "a dry run never uploads"
    assert re.fullmatch(r"pypa/gh-action-pypi-publish@[0-9a-f]{40}", step["uses"]), "pinned by sha"
    assert not {"password", "user"} & set(step.get("with", {})), "Trusted Publishing takes no token"
    names = [s.get("name", s.get("uses", "")) for s in pypi["steps"]]
    assert names.index(step["name"]) == len(names) - 1, "publishing is the last step"


def _pypi_version_step() -> str:
    return _pypi_build_step("The tag names the version")


def _pypi_build_step(prefix: str) -> str:
    [step] = [s for s in yaml.safe_load(PYPI.read_text())["jobs"]["build"]["steps"]
              if s.get("name", "").startswith(prefix)]
    return step["run"]


@pytest.mark.parametrize(
    ("ref_name", "ok"),
    [
        ("v1.2.3", True),
        ("release-1.2.3", False),  # not a vX.Y.Z tag
        ("1.2.3", False),  # no v: only the format check stops it
    ],
)
def test_pypi_takes_the_version_from_the_tag(tmp_path, ref_name, ok):
    """Issue #169: pyproject.toml declares no version, so the tag is the version.
    The build step then checks the wheel is named exactly that."""
    env_file = tmp_path / "github_env"
    proc = subprocess.run(
        ["bash", "-e", "-c", _pypi_version_step()], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": ref_name,
             "GITHUB_ENV": str(env_file)},
    )
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    if ok:
        assert env_file.read_text() == "VERSION=1.2.3\n"


def test_pypi_dry_run_names_the_version_the_checkout_would_build(tmp_path):
    """A branch run publishes nothing and reads the version from git, the way
    the build itself will: at a v* tag, that tag's number."""
    if not (shutil.which("git") and shutil.which("uv")):
        pytest.skip("needs git and uv")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "tenish-gojira"\ndynamic = ["version"]\n[tool.setuptools_scm]\n'
    )
    git("add", "pyproject.toml")
    git("commit", "-q", "-m", "on main")
    git("tag", "v0.9.1")
    env_file = tmp_path / "github_env"
    proc = subprocess.run(
        ["bash", "-e", "-c", _pypi_version_step()], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", ""), "GITHUB_REF_TYPE": "branch",
             "GITHUB_REF_NAME": "main", "GITHUB_ENV": str(env_file)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert env_file.read_text() == "VERSION=0.9.1\n"
    assert "dry run" in proc.stdout


@pytest.mark.parametrize(("tag_main", "ok"), [(True, True), (False, False)])
def test_pypi_refuses_a_tag_that_is_not_on_main(tmp_path, tag_main, ok):
    """A tag on a commit main doesn't contain would publish code CI never ran."""
    if not shutil.which("git"):
        pytest.skip("needs git")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "on main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    if not tag_main:
        git("checkout", "-q", "-b", "side")
        git("commit", "-q", "--allow-empty", "-m", "never merged")
    [step] = [s for s in yaml.safe_load(PYPI.read_text())["jobs"]["build"]["steps"]
              if s.get("name", "").startswith("A tag points at a commit on main")]
    assert step.get("if") == "github.ref_type == 'tag'", "a dry run from a branch isn't on main"
    proc = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "GITHUB_REF_NAME": "v1.2.3"},
    )
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr


RELEASE = WORKFLOW.parent / "release.yml"


def _release():
    return yaml.safe_load(RELEASE.read_text())


def test_release_actions_are_pinned_to_a_commit_sha():
    pinned = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
    unpinned = [
        step["uses"]
        for job in _release()["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step and not pinned.match(step["uses"])
    ]
    assert not unpinned, f"pin these: {unpinned}"


def test_release_publishes_the_image_only_from_a_tag():
    """release.yml's header promises, pinned (issue #178): a branch run builds,
    checks and scans both architectures and pushes nothing; a tag publishes
    ghcr.io/<repo>:<tag> for amd64 and arm64 with the digest on the release."""
    doc = _release()
    triggers = doc.get("on", doc.get(True))  # PyYAML reads a bare `on` as True
    assert triggers["push"] == {"tags": ["v*"]} and "workflow_dispatch" in triggers
    assert "Dockerfile" in triggers["pull_request"]["paths"], "a Dockerfile change gets its dry run before merge"
    assert doc["permissions"] == {"contents": "read"}
    jobs = doc["jobs"]
    writers = [n for n, j in jobs.items() if j.get("permissions", {}).get("packages") == "write"]
    assert writers == ["release"], "only the release job may push to ghcr"
    assert jobs["arm64"]["runs-on"] == "ubuntu-24.04-arm", "arm64 is proved natively, not under qemu"
    assert jobs["release"]["needs"] == ["arm64"]
    pushes = [s for s in jobs["release"]["steps"] if str(s.get("with", {}).get("push", "")).lower() == "true"]
    assert len(pushes) == 1
    push = pushes[0]
    assert "steps.version.outputs.publish == 'true'" in push["if"]
    assert push["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert "${{ env.IMAGE }}:${{ steps.version.outputs.tag }}" in push["with"]["tags"]
    assert doc["env"]["IMAGE"] == "ghcr.io/${{ github.repository }}"
    checks = [s for s in jobs["release"]["steps"] if "reports the tagged version" in s.get("name", "")]
    assert checks and 'version("tenish-gojira")' in checks[0]["run"]


def test_the_image_is_scanned_on_main_every_day():
    """A new advisory against an unchanged image shows on a daily dry run, not on a tag."""
    on = yaml.safe_load(RELEASE.read_text())[True]
    assert on["schedule"] and on["schedule"][0]["cron"]
