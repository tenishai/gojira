"""An agent's files on Autopilot (2026-12-18).

Autopilot refuses an image volume, the way a bundle reaches /bundle on a
Standard cluster. There the bundle is fetched by a container that runs first,
as the pod's own identity, which Gojira lets read the bundle's repository.
The trial of 2026-12-17 also needed the Vertex API turned on by hand for an
agent that asked for roles/aiplatform.user, and a contract PUT a few seconds
after its POST ran two provisions into each other.
"""

import threading

import pytest
import yaml
from fakes import FakeGCPClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_steps import _identity_ctx

from gojira import service
from gojira.db import init_db
from gojira.gcp import GcloudClient, GCPError
from gojira.generator import BUNDLE_FETCHER, infer_app_needs, render
from gojira.models import Base, Cluster
from gojira.shell import CommandResult
from gojira.steps import GrantBundleRead, GrantRunRoles, IdentityRefused, apis_for_roles, build_spec
from test_generator import make_spec, _envs

BUNDLE = "us-central1-docker.pkg.dev/proj-a/apps/bundles/clips-agent:current"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        yield s


def _pod(spec):
    return yaml.safe_load(render(spec)["k8s/base/deployment.yaml"])["spec"]["template"]["spec"]


def _agent(autopilot):
    envs = [e.model_copy(update={"autopilot": a}) for e, a in zip(_envs("clips-agent"), autopilot)]
    return make_spec(app="clips-agent", workload_class="agent", bundle_image=BUNDLE, environments=envs)


# --- the render -----------------------------------------------------------------


def test_on_autopilot_the_bundle_is_fetched_into_an_empty_folder_before_the_app_starts():
    pod = _pod(_agent([True, True, True]))
    assert pod["volumes"] == [{"name": "bundle", "emptyDir": {}}]
    (init,) = pod["initContainers"]
    assert init["image"] == BUNDLE_FETCHER and "@sha256:" in init["image"]
    assert init["env"] == [{"name": "BUNDLE", "value": BUNDLE}]
    assert init["volumeMounts"] == [{"name": "bundle", "mountPath": "/bundle"}]
    assert "pipefail" in init["command"][-1]  # a failed fetch stops the pod, never an empty /bundle
    assert pod["containers"][0]["volumeMounts"] == [{"name": "bundle", "mountPath": "/bundle", "readOnly": True}]


def test_on_standard_clusters_the_node_still_mounts_the_bundle():
    pod = _pod(_agent([False, False, False]))
    assert pod["volumes"] == [{"name": "bundle", "image": {"reference": BUNDLE, "pullPolicy": "Always"}}]
    assert "initContainers" not in pod


def test_one_autopilot_environment_decides_for_the_shared_deployment():
    assert "initContainers" in _pod(_agent([False, False, True]))


def test_no_bundle_no_fetch_even_on_autopilot():
    spec = _agent([True, True, True]).model_copy(update={"bundle_image": ""})
    pod = _pod(spec)
    assert "initContainers" not in pod and "volumes" not in pod


def test_the_fetched_shape_reads_back_as_the_same_bundle():
    assert infer_app_needs(render(_agent([True, True, True]))["k8s/base/deployment.yaml"])["bundle_image"] == BUNDLE


# --- the cluster knows whether it is Autopilot -------------------------------------


def test_registration_asks_google_whether_the_cluster_is_autopilot(session):
    gcp = FakeGCPClient(existing={"autopilot": [("p", "us-central1", "auto")], "dns_access": [
        ("p", "us-central1", "auto"), ("p", "us-central1", "std")]})
    auto = service.register_cluster(session, name="auto", gcp_project="p", location="us-central1", gke_cluster="auto", gcp=gcp)
    std = service.register_cluster(session, name="std", gcp_project="p", location="us-central1", gke_cluster="std", gcp=gcp)
    assert (auto.autopilot, std.autopilot) == (True, False)


def test_a_cluster_registered_before_gojira_asked_is_asked_once_at_provision(session):
    ctx, _ = _identity_ctx(session)
    cluster = ctx.environments[0].cluster
    cluster.autopilot = None
    gcp = FakeGCPClient(existing={"autopilot": [(cluster.gcp_project, cluster.location, cluster.gke_cluster)]})
    assert build_spec(ctx, gcp).environments[0].autopilot is True
    assert cluster.autopilot is True
    gcp.autopilot.clear()  # known now: Google is not asked again
    assert build_spec(ctx, gcp).environments[0].autopilot is True


def test_init_db_adds_the_autopilot_column_unknown(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE clusters (
                id INTEGER PRIMARY KEY, name VARCHAR(63) NOT NULL UNIQUE,
                gcp_project VARCHAR(63) NOT NULL, location VARCHAR(63) NOT NULL,
                gke_cluster VARCHAR(63) NOT NULL, ar_repo VARCHAR(255) NOT NULL,
                access VARCHAR(16) NOT NULL DEFAULT 'dns',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)
        """))
        conn.execute(text("INSERT INTO clusters (name, gcp_project, location, gke_cluster, ar_repo) "
                          "VALUES ('dev', 'p', 'us-central1', 'g', 'us-central1-docker.pkg.dev/p/apps')"))
    init_db(engine)
    with sessionmaker(bind=engine)() as s:
        assert s.query(Cluster).one().autopilot is None


# --- the pod may read its bundle ------------------------------------------------


def _bundle_ctx(session, *, autopilot=True, identity=True, bundle=BUNDLE):
    ctx, gcp = _identity_ctx(session)
    envs = [e.model_copy(update={"autopilot": autopilot}) for e in ctx.spec.environments]
    ctx.spec = ctx.spec.model_copy(update={"environments": envs, "bundle_image": bundle})
    if not identity:
        ctx.spec = ctx.spec.model_copy(update={"identity": None})
    return ctx, gcp


def test_the_pods_service_account_may_read_the_bundle_repository(session):
    ctx, gcp = _bundle_ctx(session)
    assert GrantBundleRead().check(ctx) is None
    GrantBundleRead().apply(ctx)
    member = "serviceAccount:clips-api-run@proj-a.iam.gserviceaccount.com"
    assert gcp.repo_bindings == {("proj-a", "us-central1", "apps", member, "roles/artifactregistry.reader")}
    assert GrantBundleRead().check(ctx) == member


def test_without_an_identity_the_pods_own_kubernetes_account_may_read_it(session):
    ctx, gcp = _bundle_ctx(session, identity=False)
    GrantBundleRead().apply(ctx)
    ((*_, member, _),) = gcp.repo_bindings
    env = ctx.spec.environments[0]
    assert member == (
        "principal://iam.googleapis.com/projects/773958892580/locations/global/workloadIdentityPools/"
        f"proj-a.svc.id.goog/subject/ns/{env.namespace}/sa/default"
    )


@pytest.mark.parametrize("autopilot, bundle, why", [
    (False, BUNDLE, "the bundle is mounted by the node"),
    (True, "", "no bundle"),
    (True, "ghcr.io/example/bundle:1", "the bundle is not in Artifact Registry"),
])
def test_nothing_to_grant(session, autopilot, bundle, why):
    ctx, gcp = _bundle_ctx(session, autopilot=autopilot, bundle=bundle)
    assert GrantBundleRead().check(ctx) == why
    assert gcp.repo_bindings == set()


def test_a_repository_gojira_cannot_manage_says_who_needs_what(session):
    ctx, gcp = _bundle_ctx(session)

    def refuse(*a):
        raise GCPError("PERMISSION_DENIED: artifactregistry.repositories.setIamPolicy")

    gcp.add_repo_binding = refuse
    with pytest.raises(IdentityRefused) as e:
        GrantBundleRead().apply(ctx)
    assert "roles/artifactregistry.reader" in str(e.value)
    assert "clips-api-run@proj-a.iam.gserviceaccount.com" in str(e.value)


# --- the API behind a role --------------------------------------------------------


def test_a_role_brings_its_api():
    assert apis_for_roles(["roles/aiplatform.user", "roles/storage.objectViewer", "roles/storage.admin"]) == [
        "aiplatform.googleapis.com", "storage.googleapis.com"]
    assert apis_for_roles(["roles/someone.else"]) == []


def test_granting_aiplatform_turns_the_vertex_api_on(session):
    ctx, gcp = _identity_ctx(session)
    gcp.project_bindings.add(("proj-a", "serviceAccount:clips-api-run@proj-a.iam.gserviceaccount.com", "roles/aiplatform.user"))
    assert GrantRunRoles().check(ctx) is None  # bound, but the API is off: not done
    GrantRunRoles().apply(ctx)
    assert "enable_api:aiplatform.googleapis.com" in gcp.calls
    assert GrantRunRoles().check(ctx) == "roles/aiplatform.user"


# --- one provision per app at a time -------------------------------------------------


def test_a_press_while_provisioning_runs_once_more_after(monkeypatch):
    started, release, runs = threading.Event(), threading.Event(), []

    def fake_run(session, app, clients, config):
        runs.append(app)
        started.set()
        release.wait(5)

    monkeypatch.setattr(service, "run_provision", fake_run)

    class Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, app_id):
            return app_id

    factory = Factory()
    first = service.start_provision(factory, 7, clients=object())
    assert started.wait(5)
    second = service.start_provision(factory, 7, clients=object())
    third = service.start_provision(factory, 7, clients=object())
    assert first is second is third
    release.set()
    first.join(5)
    assert runs == [7, 7]  # the first, then one more for both presses
    again = service.start_provision(factory, 7, clients=object())
    assert again is not first  # done: a later press starts a fresh run
    again.join(5)


# --- the real client's commands --------------------------------------------------------


class _Runner:
    def __init__(self, out=""):
        self.out, self.calls = out, []

    def run(self, args, stdin=None):
        self.calls.append(args)
        return CommandResult(0, self.out, "")


def test_real_client_asks_gke_for_autopilot():
    r = _Runner("True\n")
    assert GcloudClient(runner=r).cluster_is_autopilot("p", "us-central1", "c") is True
    assert r.calls[0][:5] == ["gcloud", "container", "clusters", "describe", "c"]
    assert "--format=value(autopilot.enabled)" in r.calls[0]
    assert GcloudClient(runner=_Runner("\n")).cluster_is_autopilot("p", "us-central1", "c") is False


def test_real_client_binds_on_one_repository():
    r = _Runner('{"bindings": [{"role": "roles/artifactregistry.reader", "members": ["user:a@x"]}]}')
    client = GcloudClient(runner=r)
    assert client.repo_has_binding("p", "us-central1", "apps", "user:a@x", "roles/artifactregistry.reader")
    assert not client.repo_has_binding("p", "us-central1", "apps", "user:b@x", "roles/artifactregistry.reader")
    client.add_repo_binding("p", "us-central1", "apps", "user:b@x", "roles/artifactregistry.reader")
    assert r.calls[-1][1:5] == ["artifacts", "repositories", "add-iam-policy-binding", "apps"]
    assert "--member=user:b@x" in r.calls[-1] and "--location=us-central1" in r.calls[-1]
