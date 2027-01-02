"""Reading clusters for the pages stays light: credentials are fetched once
per cluster, not per read, and only a few reads run at once. Seventeen
`gcloud get-credentials` at once OOM-killed prod Gojira (2026-12-16)."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fakes import FakeGCPClient, FakeKubectlClient
from test_app_from_contract import _cluster, _connect, clients, no_real_kustomize, session_factory  # noqa: F401

from gojira import service
from gojira.models import Cluster


def _c(access="dns"):
    return Cluster(name="dev", gcp_project="p", location="l", gke_cluster="g", ar_repo="x", access=access)


def test_credentials_are_fetched_once_per_cluster():
    gcp, now = FakeGCPClient(), [0.0]
    creds = service.ClusterCredentials(gcp, clock=lambda: now[0])
    assert {creds.context(_c()) for _ in range(5)} == {"gke_p_l_g"}
    assert gcp.calls.count("get_creds:g") == 1
    creds.context(_c("internal"))  # reached another way: fetched again, for that way
    assert gcp.calls.count("get_creds:g") == 2 and gcp.cred_access["g"] == "internal"
    now[0] += service.ClusterCredentials.TTL_SECONDS + 1  # and again after a while
    creds.context(_c("internal"))
    assert gcp.calls.count("get_creds:g") == 3


class _Slow(FakeKubectlClient):
    def __init__(self):
        super().__init__()
        self.now = self.most = 0
        self._lock = threading.Lock()

    def get_resource(self, namespace, kind, name):
        with self._lock:
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.05)
        with self._lock:
            self.now -= 1
        return None


def test_only_a_few_cluster_reads_run_at_once(session_factory, clients):  # noqa: F811
    app_id = _connect(session_factory, _cluster(session_factory))
    slow = _Slow()
    clients.kubectl_for.by_cluster["dev"] = slow

    def row(_):
        with session_factory() as s:
            return service.running_view(s, app_id, clients)

    with ThreadPoolExecutor(16) as ex:
        list(ex.map(row, range(16)))
    assert 1 < slow.most <= 4


def test_a_cluster_whose_credentials_fail_is_a_sentence_not_an_error(session_factory, clients):  # noqa: F811
    app_id = _connect(session_factory, _cluster(session_factory))

    def no_credentials(cluster):
        raise RuntimeError("gcloud container clusters get-credentials failed: PERMISSION_DENIED")

    clients.kubectl_for = no_credentials
    with session_factory() as s:
        [view] = service.running_view(s, app_id, clients)
    assert view.error.startswith("Couldn't reach the cluster: ") and "PERMISSION_DENIED" in view.error
