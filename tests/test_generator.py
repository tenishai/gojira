"""Generator tests: golden files + structural assertions.

The rendered output IS the product — snapshot it. To regenerate goldens
after an intentional template change:

    GOJIRA_UPDATE_GOLDEN=1 venv/bin/python -m pytest tests/test_generator.py

then review the golden diff like any other code change.
"""

import os
import re
from pathlib import Path

import pytest
import yaml

from gojira.generator import EnvSpec, GeneratorSpec, Identity, read_app_needs, render

GOLDEN_DIR = Path(__file__).parent / "golden"


def _env(app: str, name: str, project: str, copy_from=None, gated=False) -> EnvSpec:
    num = "123456789" if project == "example-project" else "987654321"
    return EnvSpec(
        name=name,
        namespace="clips",
        project=project,
        cluster_name=f"{name}-cluster",
        location="us-central1",
        gke_cluster=f"{name}-gke",
        ar_repo=f"us-central1-docker.pkg.dev/{project}/apps",
        wif_provider=(
            f"projects/{num}/locations/global/"
            "workloadIdentityPools/gojira/providers/github"
        ),
        gsa_email=f"{app}-deploy@{project}.iam.gserviceaccount.com",
        copy_from=copy_from,
        gated=gated,
    )


def _envs(app: str, multiproject: bool = False) -> list[EnvSpec]:
    prod_project = "prod-project" if multiproject else "example-project"
    return [
        _env(app, "dev", "example-project"),
        _env(app, "qa", "example-project"),
        _env(app, "prod", prod_project, copy_from="qa", gated=True),
    ]


def make_spec(app="clips-api", multiproject=False, environments=None, **kw) -> GeneratorSpec:
    return GeneratorSpec(
        app=app,
        repo_full_name=f"example/{app}",
        workload_class=kw.pop("workload_class", "web"),
        environments=environments if environments is not None else _envs(app, multiproject),
        **kw,
    )


GOLDEN_CASES = {
    "web": make_spec(),
    "worker": make_spec(app="clips-worker", workload_class="worker"),
    "cron": make_spec(app="clips-sweeper", workload_class="cron", schedule="0 3 * * *"),
    "multiproject": make_spec(multiproject=True),
    "identity": make_spec(app="clips-vertex", identity=Identity(gcp_roles=["roles/aiplatform.user"])),
    # issue #108: a published image is copied into the install's registry, not built
    "image": make_spec(app="clips-published", multiproject=True, published_image="ghcr.io/example/clips:1.4.0",
                       releases="ghcr.io/example/clips"),  # issue #182: where the app page looks for newer ones
    # An agent on Autopilot: its bundle is fetched by a container that runs first (2026-12-18)
    "bundle-autopilot": make_spec(
        app="clips-agent", workload_class="agent", bundle_image="us-central1-docker.pkg.dev/example-project/apps/bundles/clips-agent:current",
        environments=[e.model_copy(update={"autopilot": True}) for e in _envs("clips-agent")],
    ),
}


def test_internal_access_renders_the_private_endpoint():
    """A cluster registered with access internal: the workflows reach the
    control plane by its private IP (the runner is inside the network) and
    never ask for the DNS endpoint. Default clusters keep the golden text."""
    spec = GOLDEN_CASES["web"]
    internal = spec.model_copy(update={
        "environments": [e.model_copy(update={"access": "internal"}) for e in spec.environments],
    })
    files = render(internal)
    for name in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        assert "use_internal_ip: true" in files[name]
        assert "use_dns_based_endpoint" not in files[name]
    for name in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        assert "use_internal_ip" not in render(spec)[name]


@pytest.mark.parametrize("case", GOLDEN_CASES)
def test_golden(case):
    files = render(GOLDEN_CASES[case])
    golden_root = GOLDEN_DIR / case

    if os.environ.get("GOJIRA_UPDATE_GOLDEN"):
        for path, content in files.items():
            target = golden_root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        pytest.skip("goldens updated")

    expected = {
        str(p.relative_to(golden_root)): p.read_text()
        for p in golden_root.rglob("*")
        if p.is_file()
    }
    assert files.keys() == expected.keys(), "artifact set changed — review and update goldens"
    for path in files:
        assert files[path] == expected[path], f"{case}/{path} drifted from golden"


PINNED_ACTION = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def test_generated_workflows_pin_actions_to_a_commit_sha():
    """A tag can be moved after review; a commit SHA cannot. The generated
    workflow holds the deploy identity, and the repos it lands in are going public."""
    for case, spec in GOLDEN_CASES.items():
        for path, content in render(spec).items():
            if not path.startswith(".github/workflows/"):
                continue
            for job in yaml.safe_load(content)["jobs"].values():
                for step in job.get("steps", []):
                    uses = step.get("uses")
                    if uses and not uses.startswith("./"):
                        assert PINNED_ACTION.match(uses), f"{case}/{path}: pin {uses} to a full commit SHA"


def test_all_output_is_valid_yaml():
    for spec in GOLDEN_CASES.values():
        for path, content in render(spec).items():
            list(yaml.safe_load_all(content)), path


def test_web_gets_full_artifact_set():
    files = render(make_spec())
    assert set(files) == {
        ".github/workflows/gojira-ci.yaml",
        ".github/workflows/gojira-promote.yaml",
        "gojira.yaml",
        "k8s/base/kustomization.yaml",
        "k8s/base/deployment.yaml",
        "k8s/base/service.yaml",
        "k8s/base/hpa.yaml",
        "k8s/base/pdb.yaml",
        "k8s/base/podmonitoring.yaml",
        "k8s/base/rules.yaml",
        "k8s/overlays/dev/kustomization.yaml",
        "k8s/overlays/qa/kustomization.yaml",
        "k8s/overlays/prod/kustomization.yaml",
    }


def test_worker_has_no_service_or_hpa():
    files = render(make_spec(app="clips-worker", workload_class="worker"))
    assert "k8s/base/service.yaml" not in files
    assert "k8s/base/hpa.yaml" not in files
    assert "k8s/base/pdb.yaml" not in files
    assert "k8s/base/deployment.yaml" in files
    assert "k8s/base/podmonitoring.yaml" in files  # observability is non-optional


def test_cron_renders_cronjob_not_deployment():
    files = render(make_spec(app="clips-sweeper", workload_class="cron", schedule="0 3 * * *"))
    assert "k8s/base/cronjob.yaml" in files
    assert "k8s/base/deployment.yaml" not in files
    cronjob = yaml.safe_load(files["k8s/base/cronjob.yaml"])
    assert cronjob["spec"]["schedule"] == "0 3 * * *"


def test_cron_without_schedule_rejected():
    """At render, not at construction: the provisioner builds the spec from the
    database and reads the schedule from the contract afterwards (issue #182)."""
    spec = make_spec(app="clips-sweeper", workload_class="cron")
    with pytest.raises(ValueError, match="schedule"):
        render(spec)


def test_unknown_class_rejected():
    with pytest.raises(ValueError, match="workload class"):
        make_spec(workload_class="mega")


def test_empty_environments_rejected():
    with pytest.raises(ValueError, match="environment"):
        make_spec(environments=[])


def test_base_kustomization_lists_exactly_its_files():
    files = render(make_spec())
    kustomization = yaml.safe_load(files["k8s/base/kustomization.yaml"])
    base_files = {
        p.removeprefix("k8s/base/")
        for p in files
        if p.startswith("k8s/base/") and not p.endswith("kustomization.yaml")
    }
    assert set(kustomization["resources"]) == base_files


def test_deployment_encodes_sizing_opinion():
    files = render(make_spec())
    deployment = yaml.safe_load(files["k8s/base/deployment.yaml"])
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["requests"]["cpu"] == "250m"
    assert container["resources"]["limits"]["cpu"] == "500m"
    assert container["resources"]["requests"]["ephemeral-storage"] == "4Gi"
    assert "replicas" not in deployment["spec"]


def _build_script(spec=None) -> str:
    ci = render(spec or make_spec())[".github/workflows/gojira-ci.yaml"]
    job = yaml.safe_load(ci)["jobs"].popitem()[1]
    return next(s for s in job["steps"] if s.get("name") == "Build and push image")["run"]


def test_ci_reuses_a_build_only_for_a_dockerfile_that_reads_no_build_context():
    """tenishai/kobo#434, and Shaz's review on gojira#132: the image is a function of the
    Dockerfile alone only when it reads nothing from the context. A COPY, ADD or bind mount
    makes it a function of the commit, so it always builds; otherwise the registry is keyed
    by the Dockerfile's blob sha, an existing build is re-tagged (one exact row, since the
    tag filter is a prefix match), and a new build is tagged with the key after its push.
    The Redeploy button always builds."""
    build = _build_script()
    assert "grep -qiE '^[[:space:]]*(COPY|ADD)[[:space:]]|--mount=type=bind' Dockerfile" in build
    assert 'BUILD_KEY="build-$(git rev-parse "HEAD:Dockerfile" | cut -c1-12)"' in build
    assert 'if [ -n "$BUILD_KEY" ] && [ "${{ github.event_name }}" != "workflow_dispatch" ]' in build
    assert "--format='value(tag,version)'" in build and 'if (t[n] == k) { print $2; exit }' in build
    assert 'gcloud artifacts docker tags add "$IMAGE@$EXISTING" "$IMAGE:$TAG"' in build
    assert 'gcloud artifacts docker tags add "$IMAGE:$TAG" "$IMAGE:$BUILD_KEY"' in build


@pytest.mark.parametrize(
    "dockerfile, reuses",
    [
        ("FROM reg/runtime@sha256:abc\n", True),
        ("# image: the runtime\nFROM reg/runtime@sha256:abc\nENV X=1\n", True),
        ("FROM python:3.12\nCOPY app.py .\n", False),
        ("FROM reg/runtime@sha256:abc\nCOPY bundle/ /bundle\n", False),
        ("FROM x\n  add https://example/a.tgz /a\n", False),
        ("FROM x\nRUN --mount=type=bind,source=.,target=/src make\n", False),
    ],
)
def test_the_context_check_tells_a_runtime_only_dockerfile_from_one_that_reads_the_commit(tmp_path, dockerfile, reuses):
    """The exact grep the workflow runs, against real Dockerfiles."""
    import subprocess

    (tmp_path / "Dockerfile").write_text(dockerfile)
    reads = subprocess.run(
        ["grep", "-qiE", "^[[:space:]]*(COPY|ADD)[[:space:]]|--mount=type=bind", "Dockerfile"], cwd=tmp_path
    ).returncode == 0
    assert reads is (not reuses)


def test_workflows_use_wif_not_keys():
    files = render(make_spec())
    for wf in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        assert "workload_identity_provider" in files[wf]
        assert "credentials_json" not in files[wf]  # no long-lived keys, ever


def test_prod_deploy_behind_environment_gate():
    promote = yaml.safe_load(render(make_spec())[".github/workflows/gojira-promote.yaml"])
    assert promote["jobs"]["deploy-prod"]["environment"] == "production"
    assert promote["jobs"]["deploy-prod"]["needs"] == "deploy-qa"


def test_ci_targets_first_env():
    ci = yaml.safe_load(render(make_spec())[".github/workflows/gojira-ci.yaml"])
    assert "build-and-deploy-dev" in ci["jobs"]


def test_concurrency_scoped_by_workflow():
    """ci and promote never target the same cluster (envs are disjoint by
    construction), so they must not serialize against each other — but
    repeated runs of the *same* workflow (the actual field race) still queue.
    """
    files = render(make_spec())
    for wf in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        parsed = yaml.safe_load(files[wf])
        concurrency = parsed["concurrency"]
        assert concurrency["cancel-in-progress"] is False
        assert "github.repository" in concurrency["group"]
        assert "github.workflow" in concurrency["group"]


def test_promote_decides_copy_or_not_at_run_time():
    """Whether prod shares qa's registry is the install's fact, read from the
    repository variables at run time (issue #87) — the rendered workflow is
    the same either way: qa builds once; prod copies only when the two
    registries differ, and never builds."""
    promote = render(make_spec())[".github/workflows/gojira-promote.yaml"]
    assert promote.count("docker build") == 1
    assert 'if [ "$SOURCE_IMAGE" = "$IMAGE" ]' in promote
    assert "crane copy \"$SOURCE_IMAGE:$GITHUB_REF_NAME\" \"$IMAGE:$GITHUB_REF_NAME\"" in promote
    assert "SOURCE_IMAGE: ${{ vars.GOJIRA_QA_AR_REPO }}/" in promote


def test_multiproject_promote_crane_copies_into_prod():
    promote = render(make_spec(multiproject=True))[".github/workflows/gojira-promote.yaml"]
    assert "crane copy" in promote
    assert "imjasonh/setup-crane" in promote
    # qa still builds; prod copies instead of building
    assert promote.count("docker build") == 1


def test_single_env_has_no_promote_workflow():
    spec = make_spec(environments=[_env("clips-api", "dev", "example-project")])
    files = render(spec)
    assert ".github/workflows/gojira-promote.yaml" not in files
    assert ".github/workflows/gojira-ci.yaml" in files


def test_agent_class_renders_service():
    spec = make_spec(workload_class="agent")
    files = render(spec)
    assert "k8s/base/service.yaml" in files
    assert "readinessProbe" in files["k8s/base/deployment.yaml"]
    assert "/healthz" in files["k8s/base/deployment.yaml"]


def test_gateway_class_gives_its_probes_three_seconds():
    """A gateway is one pod: a liveness restart is an outage, so its probes
    wait 3 seconds. Other classes keep Kubernetes' default and render no
    timeout at all."""
    gateway = render(make_spec(workload_class="gateway"))["k8s/base/deployment.yaml"]
    assert gateway.count("timeoutSeconds: 3") == 2
    assert "timeoutSeconds" not in render(make_spec())["k8s/base/deployment.yaml"]


# --- finding #20: CI refuses a contract/manifest mismatch -------------------

def test_fingerprint_ignores_formatting_but_not_meaning():
    from gojira.generator import contract_fingerprint

    a = "app: x\nsecrets_from: [one, two]\nenv:\n  A: \"1\"\n"
    b = "# reformatted by a machine\nenv:\n  A: '1'\napp: x\nsecrets_from:\n- one\n- two\n"
    c = "app: x\nsecrets_from: [one, two, three]\nenv:\n  A: \"1\"\n"
    assert contract_fingerprint(a) == contract_fingerprint(b)
    assert contract_fingerprint(a) != contract_fingerprint(c)


def test_workflows_stamped_with_their_contracts_fingerprint():
    from gojira.generator import contract_fingerprint

    files = render(make_spec())
    sha = contract_fingerprint(files["gojira.yaml"])
    for wf in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        assert f"GOJIRA_CONTRACT: {sha}" in files[wf]
        assert "Verify manifests match gojira.yaml" in files[wf]


def test_ci_check_computes_the_same_hash_as_the_generator(tmp_path):
    """Run the generated step's shell for real: a stale contract fails it,
    the rendered one passes. Guards the 'same algorithm on both sides' claim."""
    import subprocess

    from gojira.generator import contract_fingerprint

    files = render(make_spec())
    wf = yaml.safe_load(files[".github/workflows/gojira-ci.yaml"])
    step = next(s for s in wf["jobs"]["build-and-deploy-dev"]["steps"]
                if s.get("name") == "Verify manifests match gojira.yaml")
    sha = wf["env"]["GOJIRA_CONTRACT"]
    assert sha == contract_fingerprint(files["gojira.yaml"])

    # `python3` on the snippet's PATH is this interpreter (it has PyYAML, a
    # gojira dependency) — the shape of a GitHub-hosted runner, where python3
    # ships with yaml. On a self-hosted runner setup-python's pristine build
    # came first and the fallback pip install decided the test, not the hash.
    import sys
    path = f"{os.path.dirname(sys.executable)}:{os.environ['PATH']}"

    def run(contract: str) -> int:
        (tmp_path / "gojira.yaml").write_text(contract)
        return subprocess.run(
            ["bash", "-e", "-c", step["run"]], cwd=tmp_path,
            env={"PATH": path, "HOME": os.environ.get("HOME", str(tmp_path)), "GOJIRA_CONTRACT": sha},
            capture_output=True,
        ).returncode

    assert run(files["gojira.yaml"]) == 0
    assert run("# comment only, keys reordered\n" + files["gojira.yaml"].replace(
        "class: web\napp: clips-api", "app: clips-api\nclass: web")) == 0
    assert run(files["gojira.yaml"] + "secrets_from: [added-later]\n") == 1


def _bare_runner(tmp_path, uname="x86_64"):
    """A PATH shaped like GitHub's bare actions-runner image: a python3 with
    no PyYAML (a venv of this interpreter, stdlib only), uname answering as
    the runner's machine, and a curl stub that serves FAKE_WHEEL or fails."""
    import subprocess
    import sys

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "uname").write_text(f"#!/bin/sh\necho {uname}\n")
    (stubs / "curl").write_text(
        '#!/bin/sh\n[ -n "$FAKE_CURL_FAIL" ] && exit 28\n'
        'while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done\n'
        'cp "$FAKE_WHEEL" "$out"\n')
    for stub in ("uname", "curl"):
        (stubs / stub).chmod(0o755)
    return f"{stubs}:{venv / 'bin'}:{os.environ['PATH']}"


def test_contract_check_fetches_pinned_pyyaml_on_a_bare_runner(tmp_path, monkeypatch):
    """Run the check where python3 has no PyYAML. It fetches the pinned
    wheel, checks its sha256, unpacks it and hashes the contract, without
    apt (Canonical's mirrors held every prod build for 15 minutes on
    2026-12-01). Every way it cannot fetch one stops in seconds and says
    what the runner's image needs."""
    import hashlib
    import subprocess
    import sys
    import time
    import zipfile

    import gojira.generator as gen

    # A wheel of the PyYAML this interpreter runs, served by the curl stub.
    wheel = tmp_path / "pyyaml.whl"
    pkg = Path(yaml.__file__).parent
    with zipfile.ZipFile(wheel, "w") as z:
        for f in pkg.rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts:
                z.write(f, f"yaml/{f.relative_to(pkg)}")
    key = "cp%d%d-x86_64" % sys.version_info[:2]
    sum = hashlib.sha256(wheel.read_bytes()).hexdigest()
    monkeypatch.setattr(gen, "PYYAML", {"version": "test", "wheels": {key: ("https://pypi.invalid/w.whl", sum)}})

    files = render(make_spec())
    wf = yaml.safe_load(files[".github/workflows/gojira-ci.yaml"])
    step = next(s for s in wf["jobs"]["build-and-deploy-dev"]["steps"]
                if s.get("name") == "Verify manifests match gojira.yaml")
    (tmp_path / "gojira.yaml").write_text(files["gojira.yaml"])

    def run(uname="x86_64", **env):
        work = tmp_path / f"run-{len(list(tmp_path.glob('run-*')))}"
        work.mkdir()
        (work / "gojira.yaml").write_text(files["gojira.yaml"])
        start = time.monotonic()
        r = subprocess.run(
            ["bash", "-e", "-c", step["run"]], cwd=work, capture_output=True, text=True,
            env={"PATH": _bare_runner(work, uname), "HOME": str(work), "RUNNER_TEMP": str(work),
                 "GOJIRA_CONTRACT": wf["env"]["GOJIRA_CONTRACT"], "FAKE_WHEEL": str(wheel), **env},
        )
        assert time.monotonic() - start < 30
        return r.returncode, r.stdout + r.stderr

    assert run() == (0, "")
    code, out = run(uname="s390x")
    assert code == 1 and "pins no wheel" in out and "python3-yaml" in out
    code, out = run(FAKE_CURL_FAIL="1")
    assert code == 1 and "within 60 seconds" in out
    junk = tmp_path / "junk.whl"
    junk.write_bytes(b"not the wheel")
    code, out = run(FAKE_WHEEL=str(junk))
    assert code == 1 and "does not match its pinned sha256" in out


def test_stamp_contract_rewrites_only_the_fingerprint():
    from gojira.generator import contract_fingerprint, stamp_contract

    files = render(make_spec())
    edited = files["gojira.yaml"] + "secrets_from: [clio-slack]\n"
    stamped = stamp_contract(files[".github/workflows/gojira-ci.yaml"], edited)
    assert f"GOJIRA_CONTRACT: {contract_fingerprint(edited)}" in stamped
    assert stamped.replace(contract_fingerprint(edited), "X") == \
        files[".github/workflows/gojira-ci.yaml"].replace(contract_fingerprint(files["gojira.yaml"]), "X")
    with pytest.raises(ValueError):
        stamp_contract("name: hand-written\n", edited)


def test_the_rendered_repo_carries_none_of_the_installs_facts():
    """Issue #87: registry, project, WIF provider, deploy GSA and cluster
    reach CI as repository variables Gojira sets. Nothing generated into the
    repo names them, so the repo is the same under any install."""
    from gojira.generator import Identity

    spec = make_spec(multiproject=True, identity=Identity(gcp_roles=["roles/aiplatform.user"]))
    files = render(spec)
    generated = "\n".join(
        text for path, text in files.items()
        if path.startswith(".github/") or path.startswith("k8s/")
    )
    for env in spec.environments:
        for fact in (env.ar_repo, env.project, env.wif_provider, env.gsa_email, env.gke_cluster, spec.run_gsa(env)):
            assert fact not in generated, f"{fact} leaked into the generated files"
    for env in spec.environments:
        for name in env.platform_variables(spec.run_gsa(env)):
            assert f"vars.{name}" in files[".github/workflows/gojira-ci.yaml"] + files[".github/workflows/gojira-promote.yaml"]


def test_the_variables_guard_fails_an_unconnected_repo(tmp_path):
    """The first workflow step refuses to run without the install's variables,
    naming the missing one — run for real, in bash, like the contract check."""
    import re
    import subprocess

    ci = render(make_spec())[".github/workflows/gojira-ci.yaml"]
    step = yaml.safe_load(ci)["jobs"]["build-and-deploy-dev"]["steps"][1]
    assert step["name"] == "Platform variables for dev"
    env = {k: "x" for k in step["env"]}
    ok = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    env["GOJIRA_DEV_WIF_PROVIDER"] = ""
    bad = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert bad.returncode == 1
    assert re.search(r"::error::GOJIRA_DEV_WIF_PROVIDER is not set", bad.stdout)


def test_every_golden_overlay_builds_with_kustomize(tmp_path):
    """The generated overlays must build as rendered (finding #83): the
    provisioner now builds them before opening a PR, and the generated CI
    builds once before its apply retries. kubectl's bundled kustomize is the
    builder in both places."""
    import shutil
    import subprocess

    if not shutil.which("kubectl"):
        pytest.skip("kubectl not on PATH")
    for case, spec in GOLDEN_CASES.items():
        root = tmp_path / case
        for relpath, content in render(spec).items():
            target = root / relpath
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        for env in spec.environments:
            overlay = root / "k8s" / "overlays" / env.name
            proc = subprocess.run(
                ["kubectl", "kustomize", str(overlay)], capture_output=True, text=True
            )
            assert proc.returncode == 0, f"{case}/{env.name}: {proc.stderr}"


def test_generated_ci_builds_once_before_the_apply_retries():
    """A build error is deterministic; it fails on the first attempt with
    kustomize's message, not after twenty 'waiting for cluster to settle'."""
    for spec in GOLDEN_CASES.values():
        ci = render(spec)[".github/workflows/gojira-ci.yaml"]
        build = ci.index("kubectl kustomize . > /dev/null")
        loop = ci.index("for attempt in $(seq 1 20)")
        assert build < loop


# --- issue #102: a build arg may reference a repository variable -----------


def test_build_arg_reference_reads_a_repository_variable():
    """`${NAME}` renders as the Actions variable and is required up front;
    a literal next to it is still shell-quoted into the command."""
    spec = GOLDEN_CASES["web"].model_copy(update={"build_args": {
        "EXTRA_INDEX_URL": "${GOJIRA_PYTHON_INDEX}",
        "BASE_IMAGE": "python:3.12-slim",
    }})
    assert spec.build_arg_refs() == ["GOJIRA_PYTHON_INDEX"]
    ci = render(spec)[".github/workflows/gojira-ci.yaml"]
    assert '--build-arg EXTRA_INDEX_URL="${{ vars.GOJIRA_PYTHON_INDEX }}"' in ci
    assert "--build-arg BASE_IMAGE=python:3.12-slim" in ci
    assert "GOJIRA_PYTHON_INDEX: ${{ vars.GOJIRA_PYTHON_INDEX }}" in ci    # the guard step
    assert "GOJIRA_PYTHON_INDEX" in ci.split("for name in ")[1].split("; do")[0]
    assert "pkg.dev" not in ci                                             # nothing of an install


def test_only_the_exact_reference_form_is_a_reference():
    from gojira.generator import variable_ref

    assert variable_ref("${GOJIRA_PYTHON_INDEX}") == "GOJIRA_PYTHON_INDEX"
    for literal in ("https://x/${GOJIRA_PYTHON_INDEX}", "${lower}", "$GOJIRA_X", "${GOJIRA-X}", ""):
        assert variable_ref(literal) is None


# --- issue #108: image: deploys a published image ---------------------------


def test_image_contract_round_trips_and_renders_in_place():
    from gojira.generator import read_app_needs

    spec = GOLDEN_CASES["image"]
    files = render(spec)
    assert read_app_needs(files["gojira.yaml"])["published_image"] == "ghcr.io/example/clips:1.4.0"
    assert "published_image" not in read_app_needs("app: x\nimage: ''\n")     # empty is absent
    assert "published_image" not in read_app_needs("app: x\nimage: [a]\n")    # not a string: ignored


def test_image_ci_copies_instead_of_building(tmp_path):
    """The copy step runs for real with a fake crane and gcloud on PATH: the
    published image lands in the install's registry under the commit's tag,
    the source registry is only logged into when it is a Google one, and no
    docker build happens anywhere in the workflow."""
    import subprocess

    ci = render(GOLDEN_CASES["image"])[".github/workflows/gojira-ci.yaml"]
    assert "docker build" not in ci and "--platform" not in ci and "setup-crane" in ci
    step = next(s for s in yaml.safe_load(ci)["jobs"]["build-and-deploy-dev"]["steps"]
                if s.get("name", "").startswith("Copy the published image"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    for tool in ("crane", "gcloud"):
        (bindir / tool).write_text(f"#!/usr/bin/env bash\necho \"{tool} $*\" >> {calls}\n")
        (bindir / tool).chmod(0o755)
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "IMAGE": "us-central1-docker.pkg.dev/proj/apps/clips-published",
           "GITHUB_SHA": "0123456789abcdef0123"}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    recorded = calls.read_text().splitlines()
    assert recorded == ["crane copy ghcr.io/example/clips:1.4.0 us-central1-docker.pkg.dev/proj/apps/clips-published:0123456789ab"]
    # a Google source registry gets a docker login first
    env["IMAGE"] = "europe-docker.pkg.dev/proj/apps/x"
    src = render(make_spec(app="x", published_image="us-central1-docker.pkg.dev/other/tenish-images/x:9"))
    step = next(s for s in yaml.safe_load(src[".github/workflows/gojira-ci.yaml"])["jobs"]["build-and-deploy-dev"]["steps"]
                if s.get("name", "").startswith("Copy the published image"))
    calls.write_text("")
    subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, check=True)
    assert calls.read_text().splitlines()[0] == "gcloud auth configure-docker us-central1-docker.pkg.dev --quiet"


def test_image_promote_copies_the_contracts_image_where_it_would_have_built():
    """A build-from-scratch environment in the promote flow copies the
    contract's image; the final environment still crane-copies from its
    predecessor, as before."""
    promote = render(GOLDEN_CASES["image"])[".github/workflows/gojira-promote.yaml"]
    assert "docker build" not in promote
    assert promote.count("crane copy") == 2
    assert 'crane copy "$SOURCE" "$IMAGE:$GITHUB_REF_NAME"' in promote
    assert 'crane copy "$SOURCE_IMAGE:$GITHUB_REF_NAME"' in promote


def test_a_build_contract_renders_exactly_as_before():
    """No image: means the build path, byte for byte (the goldens pin it)."""
    ci = render(GOLDEN_CASES["web"])[".github/workflows/gojira-ci.yaml"]
    assert "docker build" in ci and "crane" not in ci


def test_a_public_repo_reads_no_runner_variable():
    """Issue #155: a fork's pull request must never reach a self-hosted runner.
    A public repo's workflows name GitHub's runner outright; a private repo's
    read the variable Gojira owns, never the plain CI_RUNNER a repo's own CI
    might also read."""
    for name in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        public = render(make_spec(multiproject=True, public_repo=True))[name]
        assert "runs-on: ubuntu-latest" in public and "vars." not in public.split("runs-on")[1].split("\n")[0]
        assert "GOJIRA_CI_RUNNER" not in public
        private = render(make_spec(multiproject=True))[name]
        assert "runs-on: ${{ vars.GOJIRA_CI_RUNNER || 'ubuntu-latest' }}" in private
        assert "vars.CI_RUNNER" not in private


def test_workflows_fetch_the_tools_a_bare_runner_lacks():
    """A self-hosted runner needs only docker. GitHub's bare actions-runner
    image has python3 without pip and no kubectl or kustomize: the first
    deploy through actions-runner-controller died in the contract check's
    `pip install pyyaml`. The workflows now fetch what is missing, pinned,
    right after gcloud is set up and before anything uses it."""
    from gojira.generator import KUSTOMIZE, PYYAML

    files = render(GOLDEN_CASES["web"])
    for name in (".github/workflows/gojira-ci.yaml", ".github/workflows/gojira-promote.yaml"):
        text = files[name]
        assert "apt-get" not in text, f"{name}: a build must never wait on Canonical's mirrors"
        for url, sum in PYYAML["wheels"].values():
            assert re.fullmatch(r"[0-9a-f]{64}", sum)
            assert f"{url}; sum={sum}" in text, f"{name}: PyYAML wheel not pinned by sha"
        assert "curl -fsSL --connect-timeout 10 --max-time 60" in text
        assert "skip_install: ${{ steps.gcloud.outputs.skip_install }}" in text
        assert text.index("Does the runner carry gcloud") < text.index("setup-gcloud@")
        tools = text.index("Tools the runner may lack")
        assert text.index("setup-gcloud@") < tools < text.index("get-gke-credentials@")
        assert "gcloud components install kubectl" in text
        for arch in ("amd64", "arm64"):
            sha = KUSTOMIZE["sha256"][arch]
            assert re.fullmatch(r"[0-9a-f]{64}", sha)
            assert sha in text, f"{name}: kustomize {arch} tarball not pinned by sha"
        assert f"kustomize_{KUSTOMIZE['version']}_linux_" in text
        assert "sha256sum -c" in text


# ---- #165 follow-ups: the agent class gets the same deadline; a contract may
# name its own, so an app keeps it when it changes class.


def test_agent_class_gives_its_probes_three_seconds_too():
    """An agent is the other one-pod Recreate class, with the same failure: a
    busy agent missed the 1 s default while alive (2026-12-02)."""
    agent = render(make_spec(workload_class="agent"))["k8s/base/deployment.yaml"]
    assert agent.count("timeoutSeconds: 3") == 2


def test_the_contract_names_its_own_probe_deadline_and_it_beats_the_class():
    """`health_timeout_seconds:` renders on both probes, on a class that sets
    none (web) and over one that does (gateway's 3)."""
    web = render(make_spec(health_timeout_seconds=5))["k8s/base/deployment.yaml"]
    assert web.count("timeoutSeconds: 5") == 2
    gateway = render(make_spec(workload_class="gateway", health_timeout_seconds=10))
    assert gateway["k8s/base/deployment.yaml"].count("timeoutSeconds: 10") == 2
    assert "timeoutSeconds: 3" not in gateway["k8s/base/deployment.yaml"]


def test_health_timeout_round_trips_through_the_regenerated_contract():
    """Regeneration must not lose it (the #10 invariant): the rendered
    gojira.yaml names the deadline and read_app_needs reads it back."""
    rendered = render(make_spec(health_timeout_seconds=5))["gojira.yaml"]
    assert "health_timeout_seconds: 5" in rendered
    assert read_app_needs(rendered)["health_timeout_seconds"] == 5
    assert "health_timeout_seconds" not in render(make_spec())["gojira.yaml"]


def test_health_timeout_outside_one_to_sixty_or_not_a_number_is_not_a_deadline():
    for bad in ("0", "61", "true", '"3"', "-1", "null", "3.5"):
        needs = read_app_needs(f"app: a\nhealth_timeout_seconds: {bad}\n")
        assert "health_timeout_seconds" not in needs, bad
    assert read_app_needs("app: a\nhealth_timeout_seconds: 60\n")["health_timeout_seconds"] == 60
    for bad in (0, 61):
        with pytest.raises(ValueError, match="health_timeout_seconds"):
            make_spec(health_timeout_seconds=bad)


# --- issue #172: a class without an autoscaler removes the one an earlier class left


def _delete_line(app, namespace="clips"):
    return (
        f"kubectl -n {namespace} delete horizontalpodautoscaler/{app} "
        f"poddisruptionbudget/{app} --ignore-not-found"
    )


def test_a_class_without_an_autoscaler_deletes_the_one_an_earlier_class_left():
    """`kubectl apply -k` removes nothing, so an app that leaves `web` would keep
    its autoscaler, scaling a Deployment the new class holds at one pod. The
    deploy step deletes the two objects by name; nothing there is a no-op."""
    files = render(make_spec(app="clips-worker", workload_class="worker", multiproject=True))
    for wf in ("gojira-ci.yaml", "gojira-promote.yaml"):
        assert _delete_line("clips-worker") in files[f".github/workflows/{wf}"], wf


def test_an_autoscaled_class_and_a_cron_delete_nothing():
    web = render(make_spec())
    assert "poddisruptionbudget/" not in web[".github/workflows/gojira-ci.yaml"]
    cron = render(make_spec(app="clips-sweeper", workload_class="cron", schedule="0 3 * * *"))
    assert "poddisruptionbudget/" not in cron[".github/workflows/gojira-ci.yaml"]


def test_the_delete_comes_before_the_rollout_is_awaited():
    """The old autoscaler must be gone before the new Deployment's replicas are
    judged, or it scales them back up while the deploy waits."""
    ci = render(make_spec(app="clips-worker", workload_class="worker"))[".github/workflows/gojira-ci.yaml"]
    assert ci.index(_delete_line("clips-worker")) < ci.index("rollout status deployment/clips-worker")
# --- issue #173: a web pod pauses before it stops ------------------------------


def _stop_shape(deployment: str) -> tuple[int | None, int | None]:
    doc = yaml.safe_load(deployment)
    pod = doc["spec"]["template"]["spec"]
    container = pod["containers"][0]
    pause = container.get("lifecycle", {}).get("preStop", {}).get("sleep", {}).get("seconds")
    return pause, pod.get("terminationGracePeriodSeconds")


def test_web_pauses_ten_seconds_before_its_stop_signal_and_keeps_its_grace():
    """A load balancer that sends to pods directly keeps sending for a moment
    after a pod is told to stop; without a pause a roll fails those requests,
    and `web` promises a roll with the app up. The grace grows by the pause so
    the app still has its 30 s to finish after the signal."""
    assert _stop_shape(render(make_spec())["k8s/base/deployment.yaml"]) == (10, 40)
    assert _stop_shape(render(make_spec(workload_class="heavy"))["k8s/base/deployment.yaml"]) == (10, 40)


def test_classes_that_do_not_roll_behind_a_balancer_render_no_pause():
    for cls in ("worker", "gateway", "agent", "gpu"):
        deployment = render(make_spec(workload_class=cls))["k8s/base/deployment.yaml"]
        assert _stop_shape(deployment) == (None, None), cls
        assert "lifecycle" not in deployment and "terminationGracePeriodSeconds" not in deployment


def test_the_contract_names_its_own_pause_and_zero_switches_it_off():
    assert _stop_shape(render(make_spec(stop_pause_seconds=25))["k8s/base/deployment.yaml"]) == (25, 55)
    assert _stop_shape(render(make_spec(stop_pause_seconds=0))["k8s/base/deployment.yaml"]) == (None, None)
    # a class with no pause gains one when the contract asks
    worker = render(make_spec(workload_class="worker", stop_pause_seconds=5))["k8s/base/deployment.yaml"]
    assert _stop_shape(worker) == (5, 35)


def test_stop_pause_round_trips_through_the_regenerated_contract():
    """Regeneration must not lose it, and 0 is a say, not an absence."""
    for value in (25, 0):
        rendered = render(make_spec(stop_pause_seconds=value))["gojira.yaml"]
        assert f"stop_pause_seconds: {value}" in rendered
        assert read_app_needs(rendered)["stop_pause_seconds"] == value
    assert "stop_pause_seconds" not in render(make_spec())["gojira.yaml"]


def test_stop_pause_outside_zero_to_three_hundred_or_not_a_number_is_not_a_pause():
    for bad in ("-1", "301", "true", "false", '"10"', "null", "2.5"):
        assert "stop_pause_seconds" not in read_app_needs(f"app: a\nstop_pause_seconds: {bad}\n"), bad
    assert read_app_needs("app: a\nstop_pause_seconds: 300\n")["stop_pause_seconds"] == 300
    for bad in (-1, 301):
        with pytest.raises(ValueError, match="stop_pause_seconds"):
            make_spec(stop_pause_seconds=bad)
