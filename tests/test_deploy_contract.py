"""The install path is a contract between deploy/ and scripts/bootstrap.sh.

deploy/deployment.yaml names the keys it reads from Gojira's secrets;
bootstrap.sh is what creates those secrets on a fresh install. When the
onboarding API added ``api_token`` to the deployment (2026-08-04) the key was
added to the live cluster by hand and never to the script, so every fresh
bootstrap produced a pod that could not start — for six weeks, unnoticed,
because the authors never installed fresh. These tests make that drift a
test failure.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = (ROOT / "scripts" / "bootstrap.sh").read_text()


def _manifest_docs(path: Path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _secret_refs(doc) -> set[tuple[str, str]]:
    """Every (secret name, key) a pod spec reads via secretKeyRef or envFrom."""
    refs: set[tuple[str, str]] = set()
    for c in doc["spec"]["template"]["spec"].get("containers", []):
        for env in c.get("env", []):
            ref = env.get("valueFrom", {}).get("secretKeyRef")
            if ref and not ref.get("optional"):
                refs.add((ref["name"], ref["key"]))
    return refs


def _keys_bootstrap_creates(secret: str) -> set[str]:
    """Keys given to `kubectl create secret generic <secret>` in bootstrap.sh."""
    lines = BOOTSTRAP.splitlines()
    starts = [i for i, line in enumerate(lines) if f"create secret generic {secret} " in line]
    assert starts, f"bootstrap.sh never creates secret {secret}"
    block, i = [], starts[0]
    while lines[i].rstrip().endswith("\\"):  # follow the line continuations
        i += 1
        block.append(lines[i])
    # The App's key rides an array set just above (an install without a
    # GitHub App leaves it out); it is still a key bootstrap creates.
    block += [line for line in lines[: starts[0]] if "KEY_ARG=(" in line]
    return set(re.findall(r"--from-(?:literal|file)=(\w+)=", "\n".join(block)))


def test_bootstrap_creates_every_secret_key_the_deployment_reads():
    (deployment,) = [
        d for d in _manifest_docs(ROOT / "deploy" / "deployment.yaml") if d["kind"] == "Deployment"
    ]
    by_secret: dict[str, set[str]] = {}
    for name, key in _secret_refs(deployment):
        by_secret.setdefault(name, set()).add(key)
    assert by_secret, "deployment reads no secrets? the test is looking at the wrong file"
    for secret, keys in by_secret.items():
        missing = keys - _keys_bootstrap_creates(secret)
        assert not missing, f"deployment.yaml reads {secret}/{sorted(missing)} but bootstrap.sh never creates them"


def test_secret_example_matches_bootstrap():
    example = yaml.safe_load((ROOT / "deploy" / "secret.example.yaml").read_text())
    assert set(example["stringData"]) == _keys_bootstrap_creates(example["metadata"]["name"])


def test_bootstrap_runs_preflight_first():
    assert "scripts/preflight.sh" in BOOTSTRAP or "preflight.sh" in BOOTSTRAP


# --- the committed configmap must load with exactly the env the pod gets ------

CONFIGMAP = ROOT / "deploy" / "configmap.yaml"
DEPLOYMENT = ROOT / "deploy" / "deployment.yaml"
ENV_REF = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _pod_env_names() -> set[str]:
    (dep,) = [d for d in _manifest_docs(DEPLOYMENT) if d["kind"] == "Deployment"]
    (container,) = dep["spec"]["template"]["spec"]["containers"]
    return {e["name"] for e in container.get("env", [])}


def _optional_secret_env_names() -> set[str]:
    (dep,) = [d for d in _manifest_docs(DEPLOYMENT) if d["kind"] == "Deployment"]
    (container,) = dep["spec"]["template"]["spec"]["containers"]
    return {
        e["name"] for e in container.get("env", [])
        if e.get("valueFrom", {}).get("secretKeyRef", {}).get("optional")
    }


def _install_configmap_keys() -> set[str]:
    lines = BOOTSTRAP.splitlines()
    (start,) = [i for i, line in enumerate(lines) if "create configmap gojira-install " in line]
    block, i = [], start
    while lines[i].rstrip().endswith("\\"):
        i += 1
        block.append(lines[i])
    return set(re.findall(r"--from-literal=(\w+)=", "\n".join(block)))


def test_configmap_env_refs_are_all_provided():
    """A ${VAR} without a default must be in the pod's env: (fail-closed
    knobs). A ${VAR:-default} must be a key bootstrap puts in the
    gojira-install ConfigMap, or nothing in gojira.env can ever reach it; the
    one exception is a value that is a secret (the database URL), which comes
    from an optional Secret on the pod instead."""
    config_yaml = yaml.safe_load(CONFIGMAP.read_text())["data"]["config.yaml"]
    refs = [(m.group(1), m.group(2)) for m in ENV_REF.finditer(config_yaml)]
    required = {var for var, default in refs if default is None and var.startswith("GOJIRA_")}
    optional = {var for var, default in refs if default is not None}
    assert required <= _pod_env_names(), required - _pod_env_names()
    from_secret = _optional_secret_env_names()
    assert from_secret == {"GOJIRA_DATABASE_URL"}
    provided = _install_configmap_keys() | from_secret
    assert optional == provided, optional ^ provided


def test_example_values_cover_every_install_knob():
    example = (ROOT / "gojira.env.example").read_text()
    # bootstrap computes these: auth from hostname + allowlist, version from the checkout
    derived = {"GOJIRA_AUTH_ENABLED", "GOJIRA_VERSION"}
    for key in _install_configmap_keys() - derived:
        assert re.search(rf"^{key}=", example, re.M), f"{key} missing from gojira.env.example"


def test_committed_configmap_loads_like_the_pod(monkeypatch, tmp_path):
    from gojira.config import load_config

    for var in ("GOJIRA_API_TOKEN", "GOJIRA_GITHUB_APP_ID", "GOJIRA_WEBHOOK_SECRET"):
        monkeypatch.setenv(var, "x")
    for var in _install_configmap_keys() | _optional_secret_env_names():
        monkeypatch.delenv(var, raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_load(CONFIGMAP.read_text())["data"]["config.yaml"])
    cfg = load_config(path)  # defaults: no front door, no labels, no agent
    assert cfg.auth.enabled is False and cfg.defaults.namespace_labels == {}
    assert cfg.sizing.agent_image == "" and cfg.drift.enabled is True
    assert cfg.observe.job_image == "" and cfg.observe.clusters == {}  # born-observed off
    assert cfg.database.url == "sqlite:////data/gojira.db"  # no gojira-database Secret

    monkeypatch.setenv("GOJIRA_AUTH_ENABLED", "true")
    monkeypatch.setenv("GOJIRA_ALLOWED_DOMAIN", "example.com")
    monkeypatch.setenv("GOJIRA_NAMESPACE_LABELS", "{example.com/team: sre}")
    monkeypatch.setenv("GOJIRA_SIZING_AGENT_IMAGE", "img:dev")
    monkeypatch.setenv("GOJIRA_OBSERVE_JOB_IMAGE", "noto@sha256:" + "a" * 64)
    monkeypatch.setenv("GOJIRA_OBSERVE_CLUSTERS", "dev=argus/argus-observe,qa")
    monkeypatch.setenv("GOJIRA_DATABASE_URL", "postgresql://gojira@db.example.com/gojira")
    cfg = load_config(path)
    assert cfg.database.url == "postgresql://gojira@db.example.com/gojira"
    assert cfg.auth.enabled is True and cfg.auth.allowed_domain == "example.com"
    assert cfg.defaults.namespace_labels == {"example.com/team": "sre"}
    assert cfg.sizing.agent_image == "img:dev"
    assert cfg.observe.job_image.startswith("noto@sha256:")
    assert set(cfg.observe.clusters) == {"dev", "qa"}
    assert (cfg.observe.clusters["dev"].namespace, cfg.observe.clusters["qa"].namespace) == ("argus", "noto")


# --- first install into a project that has never seen Gojira -------------------


def test_bootstrap_names_docs_that_exist():
    """The closing message sent operators to docs/dogfood.md for a while
    after the walkthrough could have moved; a printed path is a link too."""
    named = set(re.findall(r"docs/[\w-]+\.md", BOOTSTRAP))
    assert named and all((ROOT / doc).is_file() for doc in named), named


def test_bootstrap_registers_the_cluster_under_its_real_name():
    assert "name: ${CLUSTER} " in BOOTSTRAP and "name: sandbox" not in BOOTSTRAP


FAKE_GCLOUD = """#!/usr/bin/env bash
case "$1 $2 $3 $4" in
  "artifacts docker tags add") echo "tags add $5 $6" >> "$TAGS"; exit 0 ;;
  "artifacts docker tags list") printf 'abc123def456-other sha256:f00d\\nabc123def456 sha256:c0ffee\\n'; exit 0 ;;
esac
n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo $n > "$STATE"
case "$MODE" in
  lag) [ $n -lt 2 ] && { echo "ERROR: (gcloud.builds.submit) PERMISSION_DENIED: The caller does not have permission." >&2; exit 1; }
       echo built ;;
  broken) echo "ERROR: build step 0 failed" >&2; exit 1 ;;
  denied) echo "ERROR: PERMISSION_DENIED" >&2; exit 1 ;;
esac
"""


IMAGE_SH = (ROOT / "scripts" / "image.sh").read_text()


def _run_build_step(tmp_path, mode: str, through: str | None = None) -> tuple[int, int]:
    """Run the Cloud Build function (scripts/image.sh, called by bootstrap's
    step 2) against a fake gcloud; (exit, calls). With `through`, bootstrap's
    lines after the build up to and including that line run too: the tag
    alias and the digest pin."""
    import os
    import subprocess

    script = IMAGE_SH.replace("sleep 45", "sleep 0") + "\ncloud_build_image\n"
    if through is not None:
        lines = BOOTSTRAP.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("gcloud artifacts docker tags add"))
        end = next(i for i in range(start, len(lines)) if lines[i] == through)
        script += "\n".join(lines[start : end + 1])
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    (bindir / "gcloud").write_text(FAKE_GCLOUD)
    (bindir / "gcloud").chmod(0o755)
    state = tmp_path / "calls"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}", "MODE": mode, "STATE": str(state),
        "TAGS": str(tmp_path / "tags"),
        "AR_PATH": "r", "PROJECT": "p", "REPO_ROOT": ".", "IMAGE_TAG": "abc123def456",
    }
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True
    )
    _run_build_step.last = done  # type: ignore[attr-defined]
    return done.returncode, int(state.read_text())


def test_cloud_build_waits_out_a_fresh_projects_permission_lag(tmp_path):
    """A project's first build is refused for about a minute after the API is
    enabled — to the project's own owner (first fresh-project install,
    2026-09-29). That error is retried; a build that fails on its own merits
    is not rebuilt three times."""
    assert _run_build_step(tmp_path / "lag", "lag") == (0, 2)


def test_cloud_build_does_not_retry_a_broken_build(tmp_path):
    assert _run_build_step(tmp_path / "broken", "broken") == (1, 1)


def test_cloud_build_gives_up_on_a_real_permission_problem(tmp_path):
    assert _run_build_step(tmp_path / "denied", "denied") == (1, 3)


def test_the_build_is_tagged_with_the_commit_and_the_pod_pinned_to_its_digest(tmp_path):
    """Gojira held its apps to tag@digest (#37) while its own pod ran a
    mutable ":dev" — prod did for two months, found 2026-11-13 when a reader
    asked why. The build is tagged with the commit, ":dev" becomes a floating
    alias of it, and the digest the registry reports for exactly that tag (the
    tag: filter is a prefix match, #47) is what the manifest pins."""
    code, calls = _run_build_step(tmp_path / "pin", "lag", through='echo "${IMAGE_WORD} ${IMAGE_REF}"')
    assert (code, calls) == (0, 2)
    out = _run_build_step.last.stdout  # type: ignore[attr-defined]
    assert "built r/gojira:abc123def456@sha256:c0ffee" in out, out
    assert (tmp_path / "pin" / "tags").read_text() == "tags add r/gojira:abc123def456 r/gojira:dev\n"
    assert '--tag "${AR_PATH}/gojira:${IMAGE_TAG}"' in IMAGE_SH
    # the tag is the nearest release (git describe), fetched first so an old clone sees it
    assert "git -C \"$root\" describe --tags --always" in IMAGE_SH
    assert 'fetch --quiet --tags origin' in IMAGE_SH
    assert '--from-literal=GOJIRA_VERSION="$IMAGE_TAG"' in BOOTSTRAP


def test_every_placeholder_in_deploy_is_filled_by_bootstrap():
    """deploy/ is applied from a temp copy with its REPLACE_ placeholders
    substituted; one left behind is a pod that cannot pull or a service
    account that does not exist."""
    placeholders = set()
    for path in (ROOT / "deploy").glob("*.yaml"):
        placeholders |= set(re.findall(r"REPLACE_[A-Z_]+", path.read_text()))
    assert placeholders >= {"REPLACE_AR_PATH", "REPLACE_IMAGE_TAG", "REPLACE_GSA_EMAIL"}
    filled = set(re.findall(r's#(REPLACE_[A-Z_]+)#', BOOTSTRAP))
    assert placeholders <= filled, placeholders - filled


# --- the Role Gojira upgrades itself through names exactly what the code patches ---


def test_the_self_upgrade_role_admits_only_the_two_objects_the_code_patches():
    """deploy/rbac.yaml and gojira/selfupgrade.py agree on the Deployment and
    the ConfigMap, and the Role grants get and patch on them and nothing else
    (issue #178)."""
    from gojira import selfupgrade

    docs = _manifest_docs(ROOT / "deploy" / "rbac.yaml")
    (role,) = [d for d in docs if d["kind"] == "Role"]
    (binding,) = [d for d in docs if d["kind"] == "RoleBinding"]
    granted = {(r["apiGroups"][0], r["resources"][0], tuple(r["resourceNames"]), tuple(sorted(r["verbs"])))
               for r in role["rules"]}
    assert granted == {
        ("apps", "deployments", (selfupgrade.DEPLOYMENT,), ("get", "patch")),
        ("", "configmaps", (selfupgrade.CONFIGMAP,), ("get", "patch")),
    }
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    (sa,) = [d for d in _manifest_docs(ROOT / "deploy" / "serviceaccount.yaml") if d["kind"] == "ServiceAccount"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": sa["metadata"]["name"], "namespace": "gojira"}]
    kustomization = yaml.safe_load((ROOT / "deploy" / "kustomization.yaml").read_text())
    assert "rbac.yaml" in kustomization["resources"]
    (deployment,) = [d for d in _manifest_docs(ROOT / "deploy" / "deployment.yaml") if d["kind"] == "Deployment"]
    assert deployment["metadata"]["name"] == selfupgrade.DEPLOYMENT
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert container["name"] == selfupgrade.CONTAINER
    assert any(e.get("configMapRef", {}).get("name") == selfupgrade.CONFIGMAP for e in container["envFrom"])
    assert f"{selfupgrade.VERSION_KEY}=" in BOOTSTRAP, "bootstrap writes the version line the upgrade patches"


FAKE_CRANE_COPY = r"""#!/usr/bin/env bash
n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE"
case "$MODE" in
  drop) [ $n -lt 2 ] && { echo 'Error: Patch "https://us-east4-docker.pkg.dev/...": stream error: stream ID 21; PROTOCOL_ERROR; received from peer' >&2; exit 1; }
        echo copied ;;
  down) echo "Error: GET https://ghcr.io/v2/: 503" >&2; exit 1 ;;
esac
"""


def _run_copy(tmp_path, mode: str) -> tuple[int, int]:
    """Run bootstrap's copy function (scripts/image.sh) against a fake crane."""
    import os
    import subprocess

    script = IMAGE_SH.replace("sleep 10", "sleep 0") + '\ncopy_release_image "ghcr.io/a/gojira:v1@sha256:aa" "r/gojira:v1"\n'
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    (bindir / "crane").write_text(FAKE_CRANE_COPY)
    (bindir / "crane").chmod(0o755)
    state = tmp_path / "calls"
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "MODE": mode, "STATE": str(state)}
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True)
    return done.returncode, int(state.read_text())


def test_a_dropped_upload_stream_does_not_fail_the_install(tmp_path):
    """The first v1.8.0 install on dev died when Artifact Registry dropped an
    HTTP/2 upload stream mid-copy; nothing was applied and a rerun finished.
    The copy is idempotent, so the install tries it again itself."""
    assert _run_copy(tmp_path / "drop", "drop") == (0, 2)
    assert "copy_release_image" in BOOTSTRAP and "\n  crane copy " not in BOOTSTRAP


def test_a_copy_that_keeps_failing_stops_after_three_attempts(tmp_path):
    assert _run_copy(tmp_path / "down", "down") == (1, 3)



def test_an_install_without_a_github_app_starts():
    """No GitHub org (the try-it-out path): bootstrap takes the App's id and
    key together or not at all, never wipes a key an install already has,
    and the pod mounts the Secret's key only when it is there."""
    assert 'APP_ID="${GOJIRA_GITHUB_APP_ID:-}"' in BOOTSTRAP and 'PEM="${GOJIRA_GITHUB_APP_PEM:-}"' in BOOTSTRAP
    assert "together, or neither" in BOOTSTRAP
    assert '[ -z "$PEM" ] && [ -n "$(existing_key private_key)" ]' in BOOTSTRAP
    deployment = next(d for d in _manifest_docs(ROOT / "deploy" / "deployment.yaml") if d["kind"] == "Deployment")
    volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"] if v["name"] == "github-app")
    assert volume["secret"]["optional"] is True


def _keep_running(tmp_path, live: dict[str, str], env: dict[str, str], keys: list[str]) -> dict[str, str]:
    """Run scripts/keep.sh's `keep_running` with a stand-in kubectl that answers
    from `live`, and return what the keys hold afterwards."""
    import os
    import subprocess

    stub = tmp_path / "kubectl"
    lines = ["#!/usr/bin/env bash", 'for a in "$@"; do case "$a" in jsonpath=*) key="${a#jsonpath=\\{.data.}"; key="${key%\\}}";; esac; done']
    for k, v in live.items():
        lines.append(f'[ "$key" = "{k}" ] && printf %s "{v}"')
    lines.append("exit 0")
    stub.write_text("\n".join(lines) + "\n")
    stub.chmod(0o755)
    script = f'. "{ROOT}/scripts/keep.sh"; keep_running {" ".join(keys)} >/dev/null; ' + "; ".join(
        f'echo "{k}=${{{k}:-}}"' for k in keys
    )
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


def test_a_rerun_keeps_a_knob_the_running_install_has_and_the_file_does_not(tmp_path):
    """A knob set on the cluster after the install (the observe job's image) is kept
    by a rerun from a gojira.env that leaves it out; one the file sets wins; one
    neither has stays empty, as on a first install."""
    held = _keep_running(
        tmp_path,
        live={"GOJIRA_OBSERVE_JOB_IMAGE": "registry.example/noto:v2@sha256:new", "GOJIRA_CI_RUNNER": "live-runners"},
        env={"GOJIRA_CI_RUNNER": "file-runners"},
        keys=["GOJIRA_OBSERVE_JOB_IMAGE", "GOJIRA_CI_RUNNER", "GOJIRA_SIZING_AGENT_IMAGE"],
    )
    assert held == {
        "GOJIRA_OBSERVE_JOB_IMAGE": "registry.example/noto:v2@sha256:new",
        "GOJIRA_CI_RUNNER": "file-runners",
        "GOJIRA_SIZING_AGENT_IMAGE": "",
    }


def test_the_install_keeps_the_observe_knobs_before_it_writes_them():
    """bootstrap.sh calls keep_running for the observe knobs, and before the
    ConfigMap is written: after it, there would be nothing left to keep."""
    keep = BOOTSTRAP.index("keep_running GOJIRA_OBSERVE_JOB_IMAGE")
    write = BOOTSTRAP.index("kubectl -n gojira create configmap gojira-install")
    assert keep < write

