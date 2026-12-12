"""The Dockerfile names exactly what the image carries.

A release is the same bytes on every install (CHANGELOG, feedback of 2026-10-22:
images are built on release only, deps pinned exactly, installs copy). That
holds only if the build itself is pinned: every base image by digest, every
downloaded binary by checksum, every apt package from Google's repo by version.
Debian's own packages are the one exception on purpose (`apt-get upgrade`
takes the day's security releases; the comment above it says why).
"""

import re
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _lines() -> list[str]:
    return DOCKERFILE.read_text().splitlines()


def test_every_image_the_build_pulls_is_pinned_by_digest():
    pulls = [
        line
        for line in _lines()
        if re.match(r"\s*FROM\s", line) or "COPY --from=" in line
    ]
    external = [p for p in pulls if not re.search(r"--from=\w+\s|FROM\s+(base|build)\b", p)]
    assert external, "no external image found"
    for line in external:
        assert "@sha256:" in line, f"not pinned by digest: {line.strip()}"


def test_the_google_packages_are_pinned_to_one_sdk_release():
    text = DOCKERFILE.read_text()
    version = re.search(r"^ARG GCLOUD_VERSION=(\d+\.\d+\.\d+)$", text, re.M)
    assert version, "ARG GCLOUD_VERSION=<x.y.z> missing"
    for package in (
        "google-cloud-cli=${GCLOUD_VERSION}-0",
        "kubectl=1:${GCLOUD_VERSION}-0",
        "google-cloud-cli-gke-gcloud-auth-plugin=${GCLOUD_VERSION}-0",
    ):
        assert package in text, f"{package} not pinned"
    # Any line that names one of them installs it with a version.
    names = ("google-cloud-cli", "kubectl", "google-cloud-cli-gke-gcloud-auth-plugin")
    for line in _lines():
        word = line.strip().strip('"\\ ').split("=")[0]
        if word in names:
            assert "=" in line, f"{word} installed without a version: {line.strip()}"

def test_crane_is_pinned_by_release_and_checksum():
    text = DOCKERFILE.read_text()
    assert re.search(r"go-containerregistry/releases/download/v\d+\.\d+\.\d+/", text)
    sums = re.findall(r"sum=([0-9a-f]{64})", text)
    assert len(sums) == 2, "one sha256 per architecture"
    assert "sha256sum -c" in text


def test_every_scan_waiver_names_one_finding_in_one_binary_by_any_of_its_ids():
    """A waiver in .grype.yaml is one CVE in one binary's path, and follows the
    finding's aliases: grype's database names a finding by whichever provider's
    record is primary that day (the v1.7.0 release scan reported GO-2026-6865 as
    GHSA-fpmh-frq8-7rj8), the CVE is the id every record lists as an alias, and
    a rule without include-aliases matches only the id it names."""
    import yaml

    rules = yaml.safe_load((DOCKERFILE.parent / ".grype.yaml").read_text())["ignore"]
    assert rules, "the file is the record of what the image knowingly carries"
    for rule in rules:
        assert re.fullmatch(r"CVE-\d{4}-\d+", rule["vulnerability"]), rule
        assert rule["include-aliases"] is True, rule
        assert rule["package"]["location"].startswith("/"), rule
