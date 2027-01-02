"""The app page is for the person who presses (issue #182): the first screen
says what each environment runs, read from the cluster, and offers the
releases above it from the contract's `releases:` repository. A press copies
the release into the repository `image:` names, then takes #178's path; an
app that keeps state is asked about a backup first. Nothing is typed and
nothing is mirrored by hand."""

import pytest
from fakes import FakeGCPClient, FakeKubectlClient, KubectlFactory
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from test_generator import make_spec
from test_upgrade_image import NEW, OLD, DeployRepoGitHub, _active_app, _render, no_real_kustomize  # noqa: F401

from gojira import service
from gojira import steps as steps_mod
from gojira.config import Config
from gojira.gcp import GcloudClient, GCPError, version_key
from gojira.generator import read_app_needs, render
from gojira.models import Base
from gojira.shell import CommandResult

NEWER = "sha256:" + "cc" * 32
OLDER = "sha256:" + "dd" * 32
MIRROR = "us-east4-docker.pkg.dev/proj-a/mirror/a"   # where image: points: the install's own copy
GHCR = "ghcr.io/acme/a"                               # where releases are published
CONTRACT = f"""app: a
class: web
image: {MIRROR}:1.0.0@{OLD}
releases: {GHCR}
environments:
  - name: dev
    cluster: dev
    namespace: ns
"""
STATEFUL = CONTRACT + "data_mount:\n  pvc: a-data\n  path: /data\n"


@pytest.fixture
def session():
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        yield s


def _gcp(**extra):
    """ghcr holds 0.9.0 .. 1.2.0 plus tags that are not versions; the mirror holds 1.0.0."""
    return FakeGCPClient(existing={"image_digests": {
        f"{GHCR}:0.9.0": OLDER, f"{GHCR}:1.0.0": OLD, f"{GHCR}:1.1.0": NEW, f"{GHCR}:1.2.0": NEWER,
        f"{GHCR}:latest": NEWER, f"{GHCR}:0b426c6": NEWER, f"{MIRROR}:1.0.0": OLD, **extra,
    }})


def _deployment(image, ready=1, desired=1):
    return {
        "metadata": {"creationTimestamp": "2026-12-01T00:00:00Z"},
        "spec": {"replicas": desired, "template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
        "status": {"readyReplicas": ready,
                   "conditions": [{"type": "Progressing", "lastUpdateTime": "2026-12-05T10:00:00Z"}]},
    }


def _clients(github, gcp, running=None):
    factory = KubectlFactory()
    if running is not None:
        factory.by_cluster["dev"] = FakeKubectlClient(resources={("ns", "deployment", "a"): running})
    return service.ProvisionClients(gcp=gcp, github=github, kubectl_for=factory)


# --- the contract key ---------------------------------------------------------

def test_releases_is_a_contract_key_beside_image():
    spec = make_spec(app="a", published_image=f"{GHCR}:1.0.0@{OLD}", releases=GHCR)
    files = render(spec)
    assert f"\nreleases: {GHCR}" in files["gojira.yaml"]
    needs = read_app_needs(files["gojira.yaml"])
    assert needs["releases"] == GHCR and needs["published_image"] == f"{GHCR}:1.0.0@{OLD}"
    assert "releases" not in read_app_needs("app: a\nclass: web\n")


def test_releases_without_image_is_refused_in_a_sentence():
    spec = make_spec(app="a", releases=GHCR)
    with pytest.raises(ValueError, match="releases: without image:"):
        steps_mod._refuse_image_with_build_args(spec)


# --- listing a registry -------------------------------------------------------

@pytest.mark.parametrize("tag,key", [
    ("v0.4.33", (0, 4, 33)), ("1.2", (1, 2)), ("v3", (3,)), ("v1.2.0-rc1", None),
    ("latest", None), ("0b426c6", None), ("4ca3bdc54830", None), ("", None),
    ("3361944", None),   # a commit sha with no letters in it is not a version 3,361,944
    ("3", None),
])
def test_only_a_plain_version_is_a_release(tag, key):
    assert version_key(tag) == key


class _ByVerb:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def run(self, args, stdin=None):
        self.calls.append(args)
        verb = next((a for a in args if a in self.answers or a == "digest"), None)
        if verb == "digest":
            return CommandResult(0, f"sha256:{args[-1].rsplit(':', 1)[1]:0>64}\n", "")
        return self.answers.get(verb, CommandResult(1, "", "no answer"))


def test_artifact_registry_lists_every_tag_with_its_digest_in_one_call():
    runner = _ByVerb({"tags": CommandResult(0, "v0.4.32\tsha256:aa\nv0.4.33\tsha256:bb\nlatest\tsha256:bb\n", "")})
    got = GcloudClient(runner=runner).list_tags("us-east4-docker.pkg.dev/p/ai-agents/bab")
    assert got == [("v0.4.32", "sha256:aa"), ("v0.4.33", "sha256:bb"), ("latest", "sha256:bb")]
    assert len(runner.calls) == 1 and runner.calls[0][:5] == ["gcloud", "artifacts", "docker", "tags", "list"]
    assert "describe" not in runner.calls[0]


def test_another_registry_is_listed_by_crane_newest_versions_first_and_capped():
    tags = " ".join(f"v0.4.{i}" for i in range(30)) + " latest 0b426c6 v1.0.0-rc1"
    runner = _ByVerb({"ls": CommandResult(0, tags, "")})
    got = GcloudClient(runner=runner).list_tags("ghcr.io/tenishai/bab")
    assert [t for t, _ in got][:3] == ["v0.4.29", "v0.4.28", "v0.4.27"] and len(got) == 20
    assert all(t.startswith("v0.4.") for t, _ in got)      # latest, a sha, an rc: never asked about
    assert runner.calls[0] == ["crane", "ls", "ghcr.io/tenishai/bab"]
    assert sum(1 for c in runner.calls if c[1] == "digest") == 20


def test_a_sha_made_of_digits_is_never_offered_above_the_real_releases():
    # ghcr.io/tenishai/bab carried 3361944 beside v0.4.33: the first page on prod
    # offered "Upgrade to 3361944" with a notes link to nowhere.
    runner = _ByVerb({"ls": CommandResult(0, "v0.4.32 v0.4.33 3361944 fb7ac4d", "")})
    got = GcloudClient(runner=runner).list_tags("ghcr.io/tenishai/bab")
    assert [t for t, _ in got] == ["v0.4.33", "v0.4.32"]
    assert not any("3361944" in c[-1] for c in runner.calls if c[1] == "digest")


def test_a_registry_that_cannot_be_read_is_an_error_not_a_guess():
    with pytest.raises(GCPError, match="crane ls"):
        GcloudClient(runner=_ByVerb({"ls": CommandResult(1, "", "UNAUTHORIZED")})).list_tags("ghcr.io/x/y")


# --- the view -----------------------------------------------------------------

def test_the_view_says_what_runs_and_offers_only_what_is_newer(session):
    app, cluster = _active_app(session)
    clients = _clients(DeployRepoGitHub(CONTRACT), _gcp(), running=_deployment(f"{cluster.ar_repo}/a:1.0.0@{OLD}"))
    r = service.releases_view(session, app.id, clients)
    run = r.running[0]
    assert (run.environment, run.tag, run.digest, run.ready, run.desired) == ("dev", "1.0.0", OLD, 1, 1)
    assert run.since == "2026-12-05T10:00:00Z" and run.ago.endswith(("days", "day")) and run.error == ""
    assert r.running_version == "1.0.0" and r.latest == "1.2.0" and r.data_mount == ""
    assert [(x.tag, x.digest) for x in r.newer] == [("1.2.0", NEWER), ("1.1.0", NEW)]
    assert r.newer[0].image == f"{MIRROR}:1.2.0@{NEWER}"          # the press names the contract's repository
    assert r.newer[0].notes_url == "https://github.com/acme/a/releases/tag/1.2.0"


def test_a_contract_pinned_by_digest_alone_finds_its_version_in_the_releases(session):
    """The installer wrote `image: repo@sha256:…   # v0.4.32` — no tag. The
    release whose digest the contract (and the cluster) names is the running one."""
    app, cluster = _active_app(session)
    contract = CONTRACT.replace(f"{MIRROR}:1.0.0@{OLD}", f"{MIRROR}@{OLD}   # 1.0.0, pinned by hand")
    clients = _clients(DeployRepoGitHub(contract), _gcp(), running=_deployment(f"{cluster.ar_repo}/a:4ca3bdc@{OLD}"))
    r = service.releases_view(session, app.id, clients)
    assert r.running_version == "1.0.0" and [x.tag for x in r.newer] == ["1.2.0", "1.1.0"]


def test_an_unknown_running_version_offers_every_release_and_says_so(session):
    app, cluster = _active_app(session)
    unknown = "sha256:" + "ee" * 32
    contract = CONTRACT.replace(f"{MIRROR}:1.0.0@{OLD}", f"{MIRROR}@{unknown}")
    clients = _clients(DeployRepoGitHub(contract), _gcp(), running=_deployment(f"{cluster.ar_repo}/a@{unknown}"))
    r = service.releases_view(session, app.id, clients)
    assert r.running_version == "" and [x.tag for x in r.newer] == ["1.2.0", "1.1.0", "1.0.0", "0.9.0"]


def test_every_failure_is_a_sentence_on_the_view(session):
    app, cluster = _active_app(session)
    gcp = _gcp()
    gcp.list_error = GCPError("UNAUTHORIZED")
    clients = _clients(DeployRepoGitHub(CONTRACT), gcp)   # no deployment on the cluster either
    r = service.releases_view(session, app.id, clients)
    assert r.running[0].error.startswith("Not on the cluster: nothing named a in namespace ns")
    assert r.error.startswith(f"Couldn't check for new versions at {GHCR}") and r.newer == []
    # a source-built app has no image and no releases, and no error
    r = service.releases_view(session, app.id, _clients(DeployRepoGitHub("app: a\nclass: web\n"), _gcp()))
    assert r.contract_image == "" and r.releases == "" and r.error == ""


# --- the press ------------------------------------------------------------------

def test_a_press_copies_the_release_into_the_contracts_repository_first(session):
    app, cluster = _active_app(session)
    github, gcp = DeployRepoGitHub(CONTRACT), _gcp()
    clients = _clients(github, gcp)
    msg = service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="rich@example.com",
                                clients=clients, config=Config(), render=_render({}))
    copies = [c for c in gcp.calls if c.startswith("copy_image:")]
    assert copies == [f"copy_image:{GHCR}@{NEW}->{MIRROR}:1.1.0",                    # releases -> image: repo
                      f"copy_image:{MIRROR}:1.1.0@{NEW}->{cluster.ar_repo}/a:1.1.0"]  # image: repo -> install
    assert "now runs a 1.1.0" in msg
    line = next(ln for ln in github.tree_at_commit["gojira.yaml"].splitlines() if ln.startswith("image:"))
    assert line.startswith(f"image: {MIRROR}:1.1.0@{NEW}   # 1.1.0, set on Gojira by rich@example.com")
    assert "pinned by" not in line   # the previous writer's note about the previous image is gone


def test_a_release_the_repository_already_holds_is_not_copied_again(session):
    app, cluster = _active_app(session)
    gcp = _gcp(**{f"{MIRROR}:1.1.0": NEW})
    service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="x",
                          clients=_clients(DeployRepoGitHub(CONTRACT), gcp), config=Config(), render=_render({}))
    assert not any(c.startswith(f"copy_image:{GHCR}") for c in gcp.calls)


def test_a_release_copy_that_resolves_to_other_bytes_is_refused_before_any_write(session):
    app, cluster = _active_app(session)
    github, gcp = DeployRepoGitHub(CONTRACT), _gcp()
    gcp.copied_digest = "sha256:" + "ff" * 32
    with pytest.raises(ValueError, match=f"Gojira copied 1.1.0 from {GHCR}, but the copy isn't the image"):
        service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="x",
                              clients=_clients(github, gcp), config=Config())
    assert github.cloned is None


def test_an_app_that_keeps_state_is_asked_about_a_backup_first(session):
    app, cluster = _active_app(session)
    github, gcp = DeployRepoGitHub(STATEFUL), _gcp()
    clients = _clients(github, gcp)
    with pytest.raises(ValueError, match=r"keeps its data on a disk \(a-data\)"):
        service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="x",
                              clients=clients, config=Config(), backup="")
    assert not gcp.calls and github.cloned is None
    service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="x",
                          clients=clients, config=Config(), render=_render({}), backup="none")
    assert service.last_upgrade(session, app.id)["backup"] == "none"


# --- the page -------------------------------------------------------------------

def _web(tmp_path, clients, token=""):
    from fastapi.testclient import TestClient

    from gojira.web import create_app
    engine = create_engine(f"sqlite:///{tmp_path}/gojira.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False)
    with sf() as s:
        app, cluster = _active_app(s)
        app_id, ar_repo = app.id, cluster.ar_repo
    cfg = Config()
    cfg.auth.api_token = token
    clients.kubectl_for.by_cluster["dev"] = FakeKubectlClient(
        resources={("ns", "deployment", "a"): _deployment(f"{ar_repo}/a:1.0.0@{OLD}")})
    return TestClient(create_app(sf, clients=clients, config=cfg)), app_id


def test_the_page_offers_the_newer_releases_and_nothing_is_typed(tmp_path, monkeypatch):
    import gojira.service as svc
    monkeypatch.setattr(svc, "kustomize_build", lambda overlay: [{"kind": "Deployment", "metadata": {"name": "a"}}])
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()))
    partial = web.get(f"/apps/{app_id}/running").text
    assert "<td>1 of 1</td>" in partial and "<strong>a 1.0.0.</strong>" in partial and "Running</span>" in partial
    assert f'<option value="{MIRROR}:1.2.0@{NEWER}">1.2.0' in partial
    assert f'<option value="{MIRROR}:1.1.0@{NEW}">1.1.0' in partial
    assert "1.0.0@" not in partial.split("<select")[1].split("</select>")[0] and "0.9.0" not in partial
    assert 'type="text" name="image"' not in partial        # a picker, not a text box
    assert "https://github.com/acme/a/releases/tag/1.2.0" in partial
    r = web.post(f"/apps/{app_id}/image", data={"image": f"{MIRROR}:1.2.0@{NEWER}"}, follow_redirects=True)
    assert r.status_code == 200 and r.url.path == f"/apps/{app_id}" and app_id in web.app.state.upgrade_threads  # started; the Running card says so
    web.app.state.upgrade_threads[app_id].join(10)  # the press runs in a thread (#190)
    assert f"{MIRROR}:1.2.0@{NEWER}" in web.get(f"/apps/{app_id}").text


def test_the_page_asks_an_app_with_state_and_records_the_answer(tmp_path, monkeypatch):
    import gojira.service as svc
    monkeypatch.setattr(svc, "kustomize_build", lambda overlay: [{"kind": "Deployment", "metadata": {"name": "a"}}])
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(STATEFUL), _gcp()), token="t")
    partial = web.get(f"/apps/{app_id}/running").text
    assert "keeps its data on a disk (<span class=\"mono\">a-data</span>)" in partial
    assert 'name="backup" value="taken"' in partial and 'name="backup" value="none"' in partial
    r = web.post(f"/apps/{app_id}/image", data={"image": f"{MIRROR}:1.1.0@{NEW}"}, follow_redirects=True)
    assert "keeps its data on a disk (a-data)" in r.text and app_id not in web.app.state.upgrade_threads
    r = web.post(f"/apps/{app_id}/image", data={"image": f"{MIRROR}:1.1.0@{NEW}", "backup": "taken"},
                 follow_redirects=True)
    assert r.url.path == f"/apps/{app_id}" and app_id in web.app.state.upgrade_threads  # started; the Running card says so
    web.app.state.upgrade_threads[app_id].join(10)
    got = web.get(f"/api/v1/apps/{app_id}", headers={"Authorization": "Bearer t"}).json()
    assert got["upgrade"]["backup"] == "taken"


def test_the_api_lists_releases_for_an_installer(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()), token="t")
    assert web.get(f"/api/v1/apps/{app_id}/releases").status_code == 401
    got = web.get(f"/api/v1/apps/{app_id}/releases", headers={"Authorization": "Bearer t"}).json()
    assert got["running_version"] == "1.0.0" and got["releases"] == GHCR
    assert [n["tag"] for n in got["newer"]] == ["1.2.0", "1.1.0"]
    assert got["running"][0]["ready"] == 1 and got["running"][0]["digest"] == OLD


def test_a_source_built_app_says_a_push_is_its_release(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub("app: a\nclass: web\n"), _gcp()))
    partial = web.get(f"/apps/{app_id}/running").text
    assert "is built from" in partial and "push to its default" in partial and "<select" not in partial


# --- what the black-box tester found on the first build (Inkling, 2026-12-08) -----

def test_a_deploy_repo_that_cannot_be_read_is_a_sentence_not_a_claim(tmp_path):
    """The page said "is built from" about an app whose gojira.yaml it could not
    read: the error comes before any claim about the app."""
    github = DeployRepoGitHub(CONTRACT)

    def boom(repo, path):
        raise RuntimeError("gh api 404")
    github.read_file = boom
    web, app_id = _web(tmp_path, _clients(github, _gcp()))
    r = web.get(f"/apps/{app_id}/running")
    assert r.status_code == 200 and "Couldn&#39;t read the settings (gojira.yaml)" in r.text and "is built from" not in r.text


def test_the_api_refuses_a_backup_answer_that_is_neither_taken_nor_none(tmp_path, monkeypatch):
    """"bogus" used to become "nobody was asked" and the app rolled with no
    answer in its receipt. Absent is the caller's own gate; anything else is a 422."""
    import gojira.service as svc
    monkeypatch.setattr(svc, "kustomize_build", lambda overlay: [{"kind": "Deployment", "metadata": {"name": "a"}}])
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(STATEFUL), _gcp()), token="t")
    r = web.post(f"/api/v1/apps/{app_id}/image", json={"image": f"{MIRROR}:1.1.0@{NEW}", "backup": "bogus"},
                 headers={"Authorization": "Bearer t"})
    assert r.status_code == 422 and "backup must be 'taken' or 'none'" in r.json()["error"]
    assert service.last_upgrade  # nothing rolled:
    assert web.get(f"/api/v1/apps/{app_id}", headers={"Authorization": "Bearer t"}).json()["upgrade"] is None
    r = web.post(f"/api/v1/apps/{app_id}/image", json={"image": f"{MIRROR}:1.1.0@{NEW}"},
                 headers={"Authorization": "Bearer t"})
    assert r.status_code == 200 and "backup" not in r.json()["upgrade"]


def test_a_cron_app_keeps_its_schedule_through_a_press(session):
    """The schedule lives in the contract; the re-render used to build the spec
    from the database alone and die before reading it, so every press on a
    cron app failed. It is read back like every other need."""
    app, cluster = _active_app(session, workload_class="cron")
    contract = CONTRACT.replace("class: web", 'class: cron\nschedule: "0 3 * * *"')
    github, gcp = DeployRepoGitHub(contract), _gcp()
    clients = _clients(github, gcp)
    msg = service.upgrade_image(session, app.id, image=f"{MIRROR}:1.1.0@{NEW}", actor="x",
                                clients=clients, config=Config(), render=_render({}))
    assert "now runs a 1.1.0" in msg
    assert 'schedule: "0 3 * * *"' in github.tree_at_commit["gojira.yaml"]
    assert "rollout:ns/a" not in clients.kubectl_for(cluster).calls   # a CronJob has no rollout to await
    assert read_app_needs(contract)["schedule"] == "0 3 * * *"
    with pytest.raises(ValueError, match="requires a schedule"):
        render(make_spec(app="a", workload_class="cron"))
