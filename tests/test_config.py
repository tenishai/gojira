"""Config loading: defaults, file values, env interpolation."""

import pytest

from gojira.config import Config, load_config


def test_defaults_when_no_file(tmp_path):
    cfg = load_config(tmp_path / "missing.yaml")
    assert cfg.database.url == "sqlite:///gojira.db"
    assert cfg.defaults.environments == ["dev", "qa", "prod"]


def test_loads_file_values(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("database:\n  url: postgresql://localhost/gojira\n")
    cfg = load_config(path)
    assert cfg.database.url == "postgresql://localhost/gojira"
    assert cfg.defaults.environments == ["dev", "qa", "prod"]  # defaults still apply


def test_env_interpolation(tmp_path, monkeypatch):
    monkeypatch.setenv("GOJIRA_GITHUB_APP_ID", "98765")
    path = tmp_path / "config.yaml"
    path.write_text("github:\n  app_id: ${GOJIRA_GITHUB_APP_ID}\n")
    cfg = load_config(path)
    assert cfg.github.app_id == "98765"


def test_env_interpolation_default(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("github:\n  app_id: ${GOJIRA_UNSET_VAR:-fallback}\n")
    cfg = load_config(path)
    assert cfg.github.app_id == "fallback"


def test_env_interpolation_default_stands_in_for_an_empty_value(tmp_path, monkeypatch):
    """`${VAR:-default}` reads like the shell's: unset OR empty takes the default.
    The install ConfigMap writes every knob the operator left blank as "", and
    its template's default must win over that (v1.7.0 on dev: GOJIRA_RELEASES=""
    reached config.releases and the Clusters card listed a registry named "")."""
    monkeypatch.setenv("GOJIRA_EMPTY_VAR", "")
    path = tmp_path / "config.yaml"
    path.write_text(
        "releases: ${GOJIRA_EMPTY_VAR:-ghcr.io/example/gojira}\n"
        "version: ${GOJIRA_EMPTY_VAR:-}\n"
        "github:\n  app_id: ${GOJIRA_EMPTY_VAR}\n"
    )
    cfg = load_config(path)
    assert cfg.releases == "ghcr.io/example/gojira"
    assert cfg.version == ""
    assert cfg.github.app_id == ""


def test_unset_env_without_default_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("github:\n  app_id: ${GOJIRA_DEFINITELY_UNSET}\n")
    with pytest.raises(ValueError, match="GOJIRA_DEFINITELY_UNSET"):
        load_config(path)


def test_config_is_pure_defaults():
    cfg = Config()
    assert cfg.github.app_id == ""
    assert cfg.defaults.environments == ["dev", "qa", "prod"]


def test_namespace_labels_and_emails_accept_install_value_strings():
    """The in-cluster configmap hands both knobs over as single env strings
    (GOJIRA_NAMESPACE_LABELS is a YAML flow map, GOJIRA_ALLOWED_EMAILS a
    comma list); empty strings mean 'none'."""
    cfg = Config.model_validate({
        "defaults": {"namespace_labels": "{example.com/team: sre}"},
        "auth": {"allowed_emails": "a@x.com, b@x.com,"},
    })
    assert cfg.defaults.namespace_labels == {"example.com/team": "sre"}
    assert cfg.auth.allowed_emails == ["a@x.com", "b@x.com"]
    empty = Config.model_validate({"defaults": {"namespace_labels": ""}, "auth": {"allowed_emails": ""}})
    assert empty.defaults.namespace_labels == {} and empty.auth.allowed_emails == []


def test_default_arch_and_node_selector_accept_install_value_strings():
    cfg = Config.model_validate({"defaults": {
        "arch": "arm64", "node_selector": "{cloud.google.com/compute-class: Scale-Out}",
    }})
    assert cfg.defaults.arch == "arm64"
    assert cfg.defaults.node_selector == {"cloud.google.com/compute-class": "Scale-Out"}
    empty = Config.model_validate({"defaults": {"arch": "", "node_selector": ""}})
    assert empty.defaults.arch == "" and empty.defaults.node_selector == {}
    import pytest
    with pytest.raises(ValueError, match="amd64 or arm64"):
        Config.model_validate({"defaults": {"arch": "sparc"}})


def test_environment_clusters_accept_install_value_string():
    cfg = Config.model_validate({"defaults": {"environment_clusters": "{dev: gojira-sandbox, prod: gojira-prod}"}})
    assert cfg.defaults.environment_clusters == {"dev": "gojira-sandbox", "prod": "gojira-prod"}
    assert Config.model_validate({"defaults": {"environment_clusters": ""}}).defaults.environment_clusters == {}


def test_grantable_roles_accept_install_value_string():
    cfg = Config.model_validate({"iam": {"grantable_roles": "roles/aiplatform.user, roles/storage.objectViewer,"}})
    assert cfg.iam.grantable_roles == ["roles/aiplatform.user", "roles/storage.objectViewer"]
    assert Config.model_validate({"iam": {"grantable_roles": ""}}).iam.grantable_roles == []


def test_grantable_cluster_roles_accept_install_value_string():
    cfg = Config.model_validate({"iam": {"grantable_cluster_roles": "kobo-room, view"}})
    assert cfg.iam.grantable_cluster_roles == ["kobo-room", "view"]


def test_observe_clusters_accept_install_value_string():
    """GOJIRA_OBSERVE_CLUSTERS arrives as one comma list; a bare name gets the
    noto defaults, `name=namespace/service_account` says where noto lives on a
    cluster whose platform predates the rename. Empty means no cluster is
    observed. The mapping form an operator writes by hand still round-trips."""
    from gojira.config import ObserveClusterConfig

    cfg = Config.model_validate({"observe": {"clusters": "prod-east, sandbox,"}})
    assert cfg.observe.clusters == {
        "prod-east": ObserveClusterConfig(), "sandbox": ObserveClusterConfig(),
    }
    assert ObserveClusterConfig() == ObserveClusterConfig(namespace="noto", service_account="noto-observe")
    old = Config.model_validate(
        {"observe": {"clusters": "legacy=argus/argus-observe, ns-only=obs, prod-east"}}
    ).observe.clusters
    assert old["legacy"] == ObserveClusterConfig(namespace="argus", service_account="argus-observe")
    assert old["ns-only"] == ObserveClusterConfig(namespace="obs", service_account="noto-observe")
    assert old["prod-east"] == ObserveClusterConfig()
    assert Config.model_validate({"observe": {"clusters": ""}}).observe.clusters == {}
    hand = Config.model_validate(
        {"observe": {"clusters": {"dev": {"namespace": "obs", "service_account": "sa"}}}}
    )
    assert hand.observe.clusters["dev"].namespace == "obs"


def test_repo_variables_parse_from_a_flow_map_and_reject_bad_names():
    import pytest

    from gojira.config import CIConfig

    cfg = CIConfig(repo_variables="{GOJIRA_PYTHON_INDEX: https://idx/simple/}")
    assert cfg.repo_variables == {"GOJIRA_PYTHON_INDEX": "https://idx/simple/"}
    assert CIConfig(repo_variables="").repo_variables == {}
    with pytest.raises(ValueError):
        CIConfig(repo_variables={"python-index": "x"})
