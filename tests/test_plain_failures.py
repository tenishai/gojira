"""A failed setup step and an unreachable cluster are said in plain words:
the likely cause first, what the tool printed folded under it."""

from fastapi.testclient import TestClient
from fakes import FakeKubectlClient
from test_app_from_contract import _cluster, _connect, clients, no_real_kustomize, session_factory  # noqa: F401

from gojira.k8s import K8sError
from gojira.models import Cluster, ProvisionStep, StepStatus
from gojira.web import create_app, words

GCLOUD_DENIED = ("gcloud projects add-iam-policy-binding proj-a --member=serviceAccount:x --role=roles/x failed: "
                 "ERROR: (gcloud.projects.add-iam-policy-binding) [gojira@proj-a.iam.gserviceaccount.com] does "
                 "not have permission to access projects instance [proj-a] (or it may not exist): Policy update "
                 "access denied.")
KUBECTL_FORBIDDEN = ('kubectl get namespace default failed: Error from server (Forbidden): namespaces "default" is '
                     'forbidden: User "gojira@proj-a.iam.gserviceaccount.com" cannot get resource "namespaces"')
UNREACHABLE = "kubectl get namespace default failed: Unable to connect to the server: dial tcp 10.0.0.2:443: i/o timeout"


def test_a_tool_failure_gets_its_likely_cause_and_keeps_the_raw_text():
    f = words.failure(GCLOUD_DENIED)
    assert f.cause.startswith("Gojira's Google Cloud account isn't allowed") and f.raw == GCLOUD_DENIED and not f.said
    assert words.failure(KUBECTL_FORBIDDEN).cause.startswith("Gojira isn't allowed to do this on the cluster")
    assert words.failure(UNREACHABLE).cause.startswith("Gojira couldn't reach it in time")
    assert words.failure("create pull request failed: 403 {\"message\": \"Resource not accessible by "
                         "integration\"}").cause.startswith("Gojira's GitHub App can't")
    assert words.failure("gcloud services enable x failed: ERROR: Quota exceeded for quota metric "
                         "'Mutate requests'").cause.startswith("Google Cloud's limit (quota)")


def test_a_warning_about_a_quota_project_is_not_a_quota_problem():
    f = words.failure("gcloud iam service-accounts create x failed: WARNING: Your active project does not match "
                      "the quota project in your local Application Default Credentials file. ERROR: boom")
    assert f.cause == "" and f.raw


def test_a_sentence_gojira_wrote_is_shown_as_it_is():
    f = words.failure("hello declares an identity but none is recorded for proj-a: run setup again.")
    assert f.said.startswith("hello declares") and not f.raw


def test_a_failed_step_leads_with_its_likely_cause_and_folds_the_tool_output(session_factory, clients):  # noqa: F811
    app_id = _connect(session_factory, _cluster(session_factory))
    with session_factory() as s:
        s.add(ProvisionStep(app_id=app_id, step_name="grant_run_roles", status=StepStatus.FAILED,
                            error=GCLOUD_DENIED))
        s.commit()
    html = TestClient(create_app(session_factory, clients=clients)).get(f"/apps/{app_id}/status").text
    step = html.index("Give it the cloud permissions it asked for")
    cause = html.index("Gojira&#39;s Google Cloud account isn&#39;t allowed to do this.")
    raw = html.index("<summary>What the tool said</summary>")
    assert step < cause < raw and "does not have permission" in html[raw:]
    assert "does not have permission" not in html[:raw]  # the tool's words only behind the fold


class _Unreachable(FakeKubectlClient):
    def namespace_exists(self, namespace):
        raise K8sError(UNREACHABLE)


def test_each_cluster_says_whether_gojira_can_reach_it(session_factory, clients):  # noqa: F811
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    assert f'hx-get="/clusters/{cid}/check"' in client.get("/clusters").text
    cell = client.get(f"/clusters/{cid}/check").text
    assert "Reachable" in cell and "Check again" in cell
    assert "image store doesn't exist yet" in cell  # nothing has made it yet

    with session_factory() as s:
        c = s.get(Cluster, cid)
        clients.gcp.artifact_repos.add((c.gcp_project, c.location, c.ar_repo.rsplit("/", 1)[1]))
    clients.kubectl_for.by_cluster["dev"] = _Unreachable()
    cell = client.get(f"/clusters/{cid}/check").text
    assert "Can't use it" in cell and "Gojira couldn&#39;t reach it in time" in cell
    assert "i/o timeout" in cell.split("What the tool said")[1] and "image store" not in cell


def test_the_delete_confirmation_says_what_goes(session_factory, clients):  # noqa: F811
    app_id = _connect(session_factory, _cluster(session_factory))
    html = TestClient(create_app(session_factory, clients=clients)).get(f"/apps/{app_id}").text
    assert "including any data it keeps there" in html and "It keeps running on its clusters" in html
