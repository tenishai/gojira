"""The apps list says how each app is (AGENTS.md, "Words in the UI"): its
version and health from the cluster, or where its setup stands. The list
renders at once; each finished app's row fetches what its cluster says."""

import re
from pathlib import Path

from test_releases import CONTRACT, _clients, _gcp, _web
from test_upgrade_image import DeployRepoGitHub

import gojira.web as web_pkg
from gojira.models import App, AppStatus

TEMPLATES = Path(web_pkg.__file__).parent / "templates"


def test_a_finished_app_row_asks_its_cluster_after_the_list(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()))
    page = web.get("/").text
    assert f'hx-get="/apps/{app_id}/row"' in page and "Checking…" in page
    assert "<th>Version</th><th>Health</th>" in page and "Setup PR" not in page
    row = web.get(f"/apps/{app_id}/row").text
    assert "hx-get" not in row, "a loaded row does not ask again"
    assert "1.0.0" in row and 'h-ok">Running' in row and "<small>" not in row.split("<td>")[-1]


def test_a_row_whose_cluster_has_no_app_says_not_running(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()))
    web.app.state.clients.kubectl_for.by_cluster["dev"].resources.clear()
    row = web.get(f"/apps/{app_id}/row").text
    assert 'h-down">Not running' in row and "<small>Not on the cluster: nothing named a" in row


def test_an_app_being_set_up_says_where_setup_stands_without_asking_the_cluster(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()))
    with web.app.state.session_factory() as s:
        a = s.get(App, app_id)
        a.status, a.setup_pr_url = AppStatus.AWAITING_PR, "https://github.com/acme/a/pull/1"
        s.commit()
    page = web.get("/").text
    assert f'hx-get="/apps/{app_id}/row"' not in page
    assert "Waiting for you to merge the setup PR" in page and 'href="https://github.com/acme/a/pull/1"' in page


def test_an_unknown_app_row_is_not_found(tmp_path):
    web, _ = _web(tmp_path, _clients(DeployRepoGitHub(CONTRACT), _gcp()))
    assert web.get("/apps/999/row").status_code == 404


def test_the_apps_list_speaks_plainly():
    for name in ("index.html", "_app_row.html"):
        html = re.sub(r"{#.*?#}", "", (TEMPLATES / name).read_text(), flags=re.S)
        text = re.sub(r"<[^>]+>|{[%{].*?[%}]}", " ", html, flags=re.S).lower()
        for jargon in ("active", "repo", "class", "connect", "provision", "pod"):
            assert not re.search(rf"\b{jargon}", text), (name, jargon)
