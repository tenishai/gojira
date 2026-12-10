"""KubectlCLI command construction and not-found handling, via a fake runner."""

import pytest

from gojira.k8s import K8sError, KubectlCLI
from gojira.shell import CommandResult


class FakeRunner:
    def __init__(self, result: CommandResult):
        self.result = result
        self.calls: list[tuple[list[str], str | None]] = []

    def run(self, args, stdin=None):
        self.calls.append((args, stdin))
        return self.result


def test_namespace_exists_true():
    runner = FakeRunner(CommandResult(0, "namespace/clips", ""))
    cli = KubectlCLI("gke_p_us-central1_c", runner=runner)
    assert cli.namespace_exists("clips") is True
    args = runner.calls[0][0]
    assert args[:2] == ["kubectl", "--context=gke_p_us-central1_c"]
    assert args[2:] == ["get", "namespace", "clips", "-o", "name"]


def test_namespace_exists_false_on_notfound():
    runner = FakeRunner(CommandResult(1, "", 'namespaces "clips" not found (NotFound)'))
    cli = KubectlCLI("ctx", runner=runner)
    assert cli.namespace_exists("clips") is False


def test_namespace_exists_raises_on_other_error():
    runner = FakeRunner(CommandResult(1, "", "Unable to connect to the server: timeout"))
    cli = KubectlCLI("ctx", runner=runner)
    with pytest.raises(K8sError, match="failed"):
        cli.namespace_exists("clips")


def test_ensure_namespace_applies_manifest_with_labels():
    runner = FakeRunner(CommandResult(0, "namespace/clips configured", ""))
    cli = KubectlCLI("ctx", runner=runner)
    cli.ensure_namespace("clips", {"gojira.dev/managed": "true"})

    args, stdin = runner.calls[0]
    assert args[2:] == ["apply", "-f", "-"]
    assert "kind: Namespace" in stdin
    assert "name: clips" in stdin
    assert "gojira.dev/managed: 'true'" in stdin


def test_label_namespace_overwrites_only_the_named_labels():
    runner = FakeRunner(CommandResult(0, "namespace/clips labeled", ""))
    cli = KubectlCLI("ctx", runner=runner)
    cli.label_namespace("clips", {"sero.dev/caller": "true"})
    args, stdin = runner.calls[0]
    assert args[2:] == ["label", "--overwrite", "namespace", "clips", "sero.dev/caller=true"]
    assert stdin is None


def test_label_namespace_raises_on_failure():
    runner = FakeRunner(CommandResult(1, "", "forbidden"))
    cli = KubectlCLI("ctx", runner=runner)
    with pytest.raises(K8sError, match="label namespace clips failed"):
        cli.label_namespace("clips", {"a": "b"})


def test_ensure_namespace_raises_on_failure():
    runner = FakeRunner(CommandResult(1, "", "forbidden"))
    cli = KubectlCLI("ctx", runner=runner)
    with pytest.raises(K8sError, match="failed"):
        cli.ensure_namespace("clips", {})


# --- the cluster this process runs in (issue #178: Gojira upgrades itself) ------


def _sa_dir(tmp_path):
    sa = tmp_path / "sa"
    sa.mkdir()
    (sa / "token").write_text("tok-123\n")
    (sa / "ca.crt").write_text("CA")
    (sa / "namespace").write_text("gojira-x\n")
    return sa


def test_in_cluster_addresses_the_api_explicitly_not_through_the_kubeconfig(tmp_path):
    """The pod's kubeconfig fills with the contexts get-credentials writes for
    other clusters; the pod's own cluster is named by server, token and CA."""
    runner = FakeRunner(CommandResult(0, "{}", ""))
    sa = _sa_dir(tmp_path)
    cli = KubectlCLI.in_cluster(runner=runner, service_account_dir=sa,
                                environ={"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"})
    cli.get_resource("gojira-x", "deployment", "gojira")
    args = runner.calls[0][0]
    assert args[:4] == ["kubectl", "--server=https://10.0.0.1:443", "--token=tok-123", f"--certificate-authority={sa / 'ca.crt'}"]
    assert "--context=" not in " ".join(args)
    assert KubectlCLI.own_namespace(sa) == "gojira-x"


def test_in_cluster_refuses_outside_a_pod(tmp_path):
    with pytest.raises(K8sError, match="not running in a cluster"):
        KubectlCLI.in_cluster(service_account_dir=tmp_path / "nowhere", environ={})
    with pytest.raises(K8sError, match="not running in a cluster"):
        KubectlCLI.in_cluster(service_account_dir=_sa_dir(tmp_path), environ={})  # no API address
    assert KubectlCLI.own_namespace(tmp_path / "nowhere") == "gojira"


def test_patch_is_a_strategic_merge_of_one_object():
    runner = FakeRunner(CommandResult(0, "deployment.apps/gojira patched", ""))
    KubectlCLI("ctx", runner=runner).patch("gojira", "deployment", "gojira", {"spec": {"replicas": 1}})
    args = runner.calls[0][0]
    assert args[2:] == ["patch", "deployment", "gojira", "-n", "gojira", "--type=strategic", "-p", '{"spec": {"replicas": 1}}']


def test_patch_raises_with_kubectls_words():
    runner = FakeRunner(CommandResult(1, "", 'deployments.apps "gojira" is forbidden'))
    with pytest.raises(K8sError, match="forbidden"):
        KubectlCLI("ctx", runner=runner).patch("gojira", "deployment", "gojira", {})
