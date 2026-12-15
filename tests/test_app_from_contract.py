"""An app without a repository (issue #198): the contract is stored on the
App, and Gojira renders it, copies the image it names into the install's
registry by digest, applies the result and waits for the roll. No clone, no
setup PR, no Actions run, no CI identity. The image picker lands its pin in
the stored contract; the git-side levers are refused with a sentence."""

import time

import pytest
import yaml
from fakes import FakeGCPClient, FakeGitHubClient, FakeKubectlClient, KubectlFactory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from gojira import service
from gojira import steps as steps_mod
from gojira.config import Config
from gojira.db import init_db
from gojira.models import App, AppStatus, Base, Event, ProvisionStep
from gojira.web import create_app

D1 = "sha256:" + "aa" * 32
D2 = "sha256:" + "bb" * 32
CONTRACT = """app: hello
class: web
image: ghcr.io/acme/hello:1.0.0
releases: ghcr.io/acme/hello
health: /health
"""
AR = "us-central1-docker.pkg.dev/proj-a/apps"


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/gojira.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def clients():
    gcp = FakeGCPClient()
    gcp.image_digests["ghcr.io/acme/hello:1.0.0"] = D1
    gcp.image_digests["ghcr.io/acme/hello:1.1.0"] = D2
    return service.ProvisionClients(gcp=gcp, github=FakeGitHubClient(), kubectl_for=KubectlFactory())


@pytest.fixture(autouse=True)
def no_real_kustomize(monkeypatch):
    monkeypatch.setattr(steps_mod, "kustomize_build", lambda overlay: [{"kind": "Deployment"}])


def _cluster(session_factory):
    with session_factory() as s:
        return service.register_cluster(
            s, name="dev", gcp_project="proj-a", location="us-central1", gke_cluster="dev-gke", ar_repo=AR
        ).id


def _connect(session_factory, cluster_id, contract=CONTRACT, name="hello"):
    with session_factory() as s:
        return service.connect_image_app(
            s, name=name, contract=contract, workload_class="worker", env_map={"dev": (cluster_id, "hello")}
        ).id


def test_a_contract_connects_without_a_repository_and_gojira_deploys_it(session_factory, clients):
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        app = s.get(App, app_id)
        assert not app.has_repo and app.repo_full_name is None
        assert app.workload_class == "web", "the contract's class wins over the caller's word"
        service.run_provision(s, app, clients, Config())
        s.refresh(app)
        assert app.status == AppStatus.ACTIVE
        assert app.setup_pr_url is None
        names = {r.step_name for r in s.query(ProvisionStep).filter_by(app_id=app_id)}
    assert "deploy" in names and "write_contract" in names
    for repo_only in ("prepare_workdir", "open_setup_pr", "merge_setup_pr", "set_repo_variables",
                      "ensure_wif_pool@proj-a", "bind_wif_repo@proj-a", "grant_promote_source_reader@dev"):
        assert repo_only not in names, repo_only
    assert clients.github.cloned is None and "commit" not in clients.github.calls
    assert f"copy_image:ghcr.io/acme/hello@{D1}->{AR}/hello:1.0.0" in clients.gcp.calls
    kubectl = clients.kubectl_for.by_cluster["dev"]
    assert kubectl.applied and "rollout:hello/hello" in kubectl.calls
    with session_factory() as s:
        deployed = [e for e in s.query(Event).filter_by(app_id=app_id) if e.type == "app.deployed"]
    assert len(deployed) == 1
    payload = yaml.safe_load(deployed[0].payload_json)
    assert payload["image"] == f"{AR}/hello:1.0.0@{D1}" and payload["environment"] == "dev"
    assert payload["contract_fingerprint"]


def test_the_overlay_is_pinned_to_the_copied_digest(session_factory, clients, monkeypatch):
    seen = {}

    def render(overlay):
        seen["images"] = yaml.safe_load((overlay / "kustomization.yaml").read_text())["images"]
        return [{"kind": "Deployment"}]

    monkeypatch.setattr(steps_mod, "kustomize_build", render)
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        service.run_provision(s, s.get(App, app_id), clients, Config())
    assert seen["images"] == [{"name": "gojira-app", "newName": f"{AR}/hello", "newTag": "1.0.0", "digest": D1}]


def test_a_copy_that_reads_back_as_other_bytes_fails_the_deploy(session_factory, clients):
    clients.gcp.copied_digest = "sha256:" + "cc" * 32
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        app = s.get(App, app_id)
        service.run_provision(s, app, clients, Config())
        s.refresh(app)
        assert app.status == AppStatus.FAILED
        row = s.query(ProvisionStep).filter_by(app_id=app_id, step_name="deploy").one()
    assert "resolves to" in (row.error or "")
    assert not clients.kubectl_for.by_cluster["dev"].applied


def test_a_roll_that_does_not_finish_is_a_failed_deploy_with_a_receipt(session_factory, clients):
    app_id = _connect(session_factory, _cluster(session_factory))
    clients.kubectl_for.by_cluster["dev"] = FakeKubectlClient()
    clients.kubectl_for.by_cluster["dev"].rollout_failure = "0 of 1 ready"
    with session_factory() as s:
        app = s.get(App, app_id)
        service.run_provision(s, app, clients, Config())
        s.refresh(app)
        assert app.status == AppStatus.FAILED
        types = [e.type for e in s.query(Event).filter_by(app_id=app_id)]
    assert "app.deploy_failed" in types and "app.deployed" not in types


@pytest.mark.parametrize("contract, word", [
    ("app: x\nclass: web\n", "names no image"),
    ("", "empty"),
    ("app: x\nclass: spaceship\nimage: ghcr.io/a/x:1\n", "unknown workload class"),
])
def test_a_contract_that_cannot_be_deployed_is_refused_before_anything_is_stored(session_factory, contract, word):
    cid = _cluster(session_factory)
    with session_factory() as s, pytest.raises(ValueError, match=word):
        service.connect_image_app(s, name="x", contract=contract, workload_class="web", env_map={"dev": (cid, "x")})
    with session_factory() as s:
        assert s.query(App).count() == 0


def test_the_upgrade_press_lands_the_pin_in_the_stored_contract(session_factory, clients):
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        service.run_provision(s, s.get(App, app_id), clients, Config())
    with session_factory() as s:
        msg = service.upgrade_image(s, app_id, f"ghcr.io/acme/hello:1.1.0@{D2}", "shaz", clients, Config(),
                                    render=lambda overlay: [{"kind": "Deployment"}])
        app = s.get(App, app_id)
        assert f"image: ghcr.io/acme/hello:1.1.0@{D2}" in app.contract
        assert "the contract on Gojira carries the pin" in msg
        upgraded = [e for e in s.query(Event).filter_by(app_id=app_id) if e.type == "app.upgraded"]
    assert len(upgraded) == 1 and yaml.safe_load(upgraded[0].payload_json)["committed"] is False
    assert clients.github.cloned is None and "commit" not in clients.github.calls
    assert f"copy_image:ghcr.io/acme/hello:1.1.0@{D2}->{AR}/hello:1.1.0" in clients.gcp.calls


def test_a_new_contract_is_stored_and_the_git_levers_are_refused(session_factory, clients):
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        service.set_contract(s, app_id, CONTRACT.replace("1.0.0", "1.1.0"))
        app = s.get(App, app_id)
        assert "1.1.0" in app.contract
        assert any(e.type == "app.contract_changed" for e in app.events)
        with pytest.raises(ValueError, match="names no image"):
            service.set_contract(s, app_id, "app: hello\nclass: web\n")
        for call in (
            lambda: service.redeploy_app(s, app_id, clients.github),
            lambda: service.rollback_app(s, app_id, sha="a" * 40, actor="", clients=clients),
            lambda: service.open_revert_pr(s, app_id, "a" * 40, clients.github),
        ):
            with pytest.raises(ValueError, match="deployed from a contract"):
                call()
    # drift scans clone nothing for it
    with session_factory() as s:
        service.scan_all_apps(s, clients, Config())
    assert not [c for c in clients.github.calls if c.startswith("clone")]


def test_set_contract_is_refused_for_an_app_with_a_repository(session_factory, clients):
    cid = _cluster(session_factory)
    with session_factory() as s:
        app = service.connect_app(s, name="r", repo_full_name="acme/r", workload_class="web", env_map={"dev": (cid, "r")})
        with pytest.raises(ValueError, match="gojira.yaml there is the contract"):
            service.set_contract(s, app.id, CONTRACT)


def test_delete_removes_images_but_touches_no_ci_identity(session_factory, clients):
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        service.run_provision(s, s.get(App, app_id), clients, Config())
        clients.gcp.app_images[f"{AR}/hello"] = [D1]  # what the deploy copied there
        clients.gcp.calls.clear()
        summary = service.delete_app(s, app_id, clients.kubectl_for, clients.gcp)
    assert summary is not None
    assert not [c for c in clients.gcp.calls if c.startswith("delete_sa") or c.startswith("remove_binding")]
    assert f"delete_images:{AR}/hello:1" in clients.gcp.calls
    assert summary["identity"]["gsa_deleted"] is False and summary["identity"]["images_deleted"] == 1


def _wait_active(client, app_id, seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        status = client.get(f"/api/v1/apps/{app_id}").json()["status"]
        if status in ("active", "failed"):
            return status
        time.sleep(0.1)
    return status


def test_the_api_takes_a_contract_in_place_of_a_repository(session_factory, clients):
    _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/api/v1/apps", json={"name": "hello", "contract": CONTRACT,
                                         "environments": [{"name": "dev", "cluster": "dev"}]})
    assert r.status_code == 201, r.text
    app_id = r.json()["id"]
    assert _wait_active(client, app_id) == "active"
    body = client.get(f"/api/v1/apps/{app_id}").json()
    assert body["repo_full_name"] is None and body["contract"] == CONTRACT
    assert clients.github.cloned is None
    # the picker's twin for a stored contract: PUT a new one
    r = client.put(f"/api/v1/apps/{app_id}/contract", json={"contract": CONTRACT.replace("1.0.0", "1.1.0")})
    assert r.status_code == 202, r.text
    assert _wait_active(client, app_id) == "active"
    assert "1.1.0" in client.get(f"/api/v1/apps/{app_id}").json()["contract"]


@pytest.mark.parametrize("body, word", [
    ({"name": "x", "environments": [{"name": "dev", "cluster": "dev"}]}, "not both and not neither"),
    ({"name": "x", "repo_full_name": "acme/x", "contract": CONTRACT, "workload_class": "web",
      "environments": [{"name": "dev", "cluster": "dev"}]}, "not both and not neither"),
    ({"name": "x", "contract": CONTRACT, "auto_merge_setup_pr": True,
      "environments": [{"name": "dev", "cluster": "dev"}]}, "no setup PR"),
    ({"name": "x", "contract": "app: x\nclass: web\n", "environments": [{"name": "dev", "cluster": "dev"}]},
     "names no image"),
])
def test_the_api_refuses_a_contract_it_cannot_deploy(session_factory, clients, body, word):
    _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/api/v1/apps", json=body)
    assert r.status_code == 422, r.text
    assert word in r.text


def test_the_connect_page_takes_a_pasted_contract(session_factory, clients):
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    assert "A published image" in client.get("/connect").text
    r = client.post("/connect", data={"name": "hello", "contract": CONTRACT, "workload_class": "web",
                                     "cluster_dev": str(cid)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/apps/")
    page = client.get(r.headers["location"]).text
    assert "From a published image" in page and "Save settings" in page and "Deploy again" not in page


def test_init_db_lets_repo_full_name_be_null_and_keeps_the_rows(tmp_path):
    """A database from before #198 has repo_full_name NOT NULL: init_db relaxes
    it (SQLite rebuilds the table) and every app and its steps survive."""
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE apps (
                id INTEGER PRIMARY KEY, name VARCHAR(63) NOT NULL,
                repo_full_name VARCHAR(255) NOT NULL, installation_id INTEGER NOT NULL,
                workload_class VARCHAR(16) NOT NULL, status VARCHAR(16) NOT NULL,
                setup_pr_url VARCHAR(512), created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_apps_repo UNIQUE (repo_full_name)
            )"""))
        conn.execute(text("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY, app_id INTEGER REFERENCES apps(id), type VARCHAR(64) NOT NULL,
                payload_json TEXT, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        conn.execute(text("INSERT INTO apps (name, repo_full_name, installation_id, workload_class, status) "
                          "VALUES ('a', 'acme/a', 1, 'web', 'active')"))
        conn.execute(text("INSERT INTO events (app_id, type) VALUES (1, 'provision.run_started')"))
    init_db(engine)
    init_db(engine)  # idempotent
    insp = inspect(engine)
    assert next(c["nullable"] for c in insp.get_columns("apps") if c["name"] == "repo_full_name")
    assert "contract" in {c["name"] for c in insp.get_columns("apps")}
    sf = sessionmaker(bind=engine, expire_on_commit=False)
    with sf() as s:
        a = s.query(App).one()
        assert a.repo_full_name == "acme/a" and a.events[0].type == "provision.run_started"
        # the rename did not drag the foreign key along: events still point at apps
        assert "REFERENCES apps" in s.execute(text("SELECT sql FROM sqlite_master WHERE name='events'")).scalar()
        s.add(App(name="b", repo_full_name=None, installation_id=0, workload_class="web", contract="x"))
        s.add(App(name="c", repo_full_name=None, installation_id=0, workload_class="web", contract="y"))
        s.commit()  # two NULLs under the unique constraint


PVC = """apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: hello-data}
spec: {accessModes: [ReadWriteOnce], resources: {requests: {storage: 1Gi}}}
"""
WORKER = """apiVersion: apps/v1
kind: Deployment
metadata: {name: hello-worker}
spec:
  selector: {matchLabels: {app.kubernetes.io/name: hello-worker}}
  template:
    metadata: {labels: {app.kubernetes.io/name: hello-worker}}
    spec: {containers: [{name: app, image: gojira-app}]}
"""


def test_base_files_travel_with_the_contract_and_reach_the_apply(session_factory, clients, monkeypatch):
    """What a repository keeps in k8s/base beside the render (cabal's PVC,
    kobo's ServiceAccount and worker) travels with a contract app and is in
    the kustomization the overlay builds, as a repository's would be."""
    seen = {}

    def render(overlay):
        base = overlay.parent.parent / "base"
        seen["resources"] = yaml.safe_load((base / "kustomization.yaml").read_text())["resources"]
        seen["pvc"] = (base / "pvc.yaml").read_text()
        return [{"kind": "Deployment"}]

    monkeypatch.setattr(steps_mod, "kustomize_build", render)
    cid = _cluster(session_factory)
    with session_factory() as s:
        app = service.connect_image_app(s, name="hello", contract=CONTRACT, workload_class="web",
                                        env_map={"dev": (cid, "hello")},
                                        base_files={"pvc.yaml": PVC, "worker.yaml": WORKER})
        service.run_provision(s, app, clients, Config())
        s.refresh(app)
        assert app.status == AppStatus.ACTIVE
    assert {"pvc.yaml", "worker.yaml", "deployment.yaml", "service.yaml"} <= set(seen["resources"])
    assert seen["pvc"] == PVC


@pytest.mark.parametrize("files, word", [
    ({"role.yaml": "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: x}\n"}, "cluster-scoped"),
    ({"../x.yaml": PVC}, "not a plain"),
    ({"kustomization.yaml": PVC}, "not a plain"),
    ({"a.yaml": PVC, "b.yaml": PVC}, "both hold"),
    ({"a.yaml": "kind: ConfigMap\n"}, "metadata.name"),
])
def test_base_files_that_cannot_deploy_are_refused(session_factory, files, word):
    cid = _cluster(session_factory)
    with session_factory() as s, pytest.raises(ValueError, match=word):
        service.connect_image_app(s, name="x", contract=CONTRACT, workload_class="web",
                                  env_map={"dev": (cid, "x")}, base_files=files)


def test_a_new_contract_keeps_or_replaces_the_base_files(session_factory):
    cid = _cluster(session_factory)
    with session_factory() as s:
        app = service.connect_image_app(s, name="hello", contract=CONTRACT, workload_class="web",
                                        env_map={"dev": (cid, "hello")}, base_files={"pvc.yaml": PVC})
        service.set_contract(s, app.id, CONTRACT)
        assert set(s.get(App, app.id).base_files) == {"pvc.yaml"}
        service.set_contract(s, app.id, CONTRACT, base_files={"worker.yaml": WORKER})
        assert set(s.get(App, app.id).base_files) == {"worker.yaml"}
        service.set_contract(s, app.id, CONTRACT, base_files={})
        assert s.get(App, app.id).base_files == {}


def test_the_api_carries_base_files_with_a_contract(session_factory, clients):
    _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/api/v1/apps", json={"name": "hello", "contract": CONTRACT, "base_files": {"pvc.yaml": PVC},
                                         "environments": [{"name": "dev", "cluster": "dev"}]})
    assert r.status_code == 201, r.text
    app_id = r.json()["id"]
    assert _wait_active(client, app_id) == "active"
    assert client.get(f"/api/v1/apps/{app_id}").json()["base_files"] == {"pvc.yaml": PVC}
    r = client.post("/api/v1/apps", json={"name": "x", "repo_full_name": "acme/x", "workload_class": "web",
                                         "base_files": {"pvc.yaml": PVC},
                                         "environments": [{"name": "dev", "cluster": "dev"}]})
    assert r.status_code == 422 and "go with a contract" in r.text


@pytest.mark.parametrize("ready, outcome", [(2, AppStatus.ACTIVE), (1, AppStatus.FAILED)])
def test_an_old_deadline_with_every_replica_serving_is_not_a_failed_deploy(session_factory, clients, ready, outcome):
    """cabal on the stranger run: its first roll ran out of time while its pod
    waited on a Secret; the pod then started, and the next provision's
    `rollout status` repeated the old deadline. With every replica updated and
    ready the deploy stands; with one short it is still a failure."""
    app_id = _connect(session_factory, _cluster(session_factory))
    k = FakeKubectlClient()
    k.rollout_failure = 'error: deployment "hello" exceeded its progress deadline'
    k.resources[("hello", "deployment", "hello")] = {
        "metadata": {"generation": 3}, "spec": {"replicas": 2},
        "status": {"observedGeneration": 3, "updatedReplicas": 2, "readyReplicas": ready, "availableReplicas": ready}}
    clients.kubectl_for.by_cluster["dev"] = k
    with session_factory() as s:
        app = s.get(App, app_id)
        service.run_provision(s, app, clients, Config())
        s.refresh(app)
        assert app.status == outcome


def test_a_contract_app_with_an_identity_runs_as_it(session_factory, clients, monkeypatch):
    """A repository's CI annotates the pod's ServiceAccount with its Google
    account at deploy time; a contract app has no CI. Without the annotation in
    what Gojira applies, kobo's pod ran as the bare pool identity and every
    bucket call was a 403 (the stranger run of 2026-12-13)."""
    def render(overlay):
        return [{"kind": "ServiceAccount", "apiVersion": "v1", "metadata": {"name": "hello"}},
                {"kind": "Deployment", "metadata": {"name": "hello"}}]

    monkeypatch.setattr(steps_mod, "kustomize_build", render)
    contract = CONTRACT + "identity: {gcp_roles: [roles/storage.admin]}\n"
    app_id = _connect(session_factory, _cluster(session_factory), contract=contract)
    config = Config.model_validate({"iam": {"grantable_roles": "roles/storage.admin"}})
    with session_factory() as s:
        app = s.get(App, app_id)
        service.run_provision(s, app, clients, config)
        s.refresh(app)
        assert app.status == AppStatus.ACTIVE, [(r.step_name, r.error) for r in app.steps if r.error]
    applied = [d for m in clients.kubectl_for.by_cluster["dev"].applied for d in yaml.safe_load_all(m) if d]
    sa = next(d for d in applied if d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "hello")
    gsa = sa["metadata"]["annotations"]["iam.gke.io/gcp-service-account"]
    assert gsa.endswith("@proj-a.iam.gserviceaccount.com")


def test_an_install_without_a_github_app_takes_contracts_and_refuses_repositories(session_factory, clients):
    """The try-it-out path (no GitHub org): the Connect page offers the
    contract alone and says why; a repository is refused with that sentence
    on the page and on the API; a contract deploys as it does anywhere."""
    from gojira.github import NO_GITHUB, NoGitHub

    clients.github = NoGitHub()
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    page = client.get("/connect").text
    assert 'name="repo_select"' not in page and 'name="repo_manual"' not in page
    assert "isn't connected to GitHub" in page and 'value="image" id="from-image" checked' in page
    assert 'value="repo" id="from-repo" disabled' in page
    r = client.post("/connect", data={"name": "x", "repo_manual": "acme/x", "workload_class": "web",
                                     "cluster_dev": str(cid)}, follow_redirects=False)
    assert r.status_code == 303 and "connected%20to%20GitHub" in r.headers["location"]
    r = client.post("/api/v1/apps", json={"name": "x", "repo_full_name": "acme/x", "workload_class": "web",
                                         "environments": [{"name": "dev", "cluster": "dev"}]})
    assert r.status_code == 422 and r.json()["error"] == NO_GITHUB
    r = client.post("/api/v1/apps", json={"name": "hello", "contract": CONTRACT,
                                         "environments": [{"name": "dev", "cluster": "dev"}]})
    assert r.status_code == 201, r.text
    assert _wait_active(client, r.json()["id"]) == "active"
