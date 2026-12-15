"""The Clusters and Add an app pages ask in everyday words (AGENTS.md, "Words
in the UI"), and Add an app takes one source at a time."""

import re
from pathlib import Path

from fastapi.testclient import TestClient
from test_app_from_contract import CONTRACT, _cluster, clients, no_real_kustomize, session_factory  # noqa: F401

import gojira.web as web_pkg
from gojira.models import CLUSTER_ACCESS, App
from gojira.opinions import WORKLOAD_CLASSES
from gojira.web import create_app, words

TEMPLATES = Path(web_pkg.__file__).parent / "templates"


def test_every_kind_of_app_and_way_in_has_words():
    assert set(WORKLOAD_CLASSES) <= set(words.CLASSES) and set(WORKLOAD_CLASSES) <= set(words.CLASS_HELP)
    assert set(CLUSTER_ACCESS) == set(words.ACCESS) == set(words.ACCESS_HELP)


def _apps(session_factory):  # noqa: F811
    with session_factory() as s:
        return [(a.name, a.repo_full_name) for a in s.query(App).all()]


def test_the_image_choice_ignores_a_repository_typed_before_it(session_factory, clients):  # noqa: F811
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/connect", data={"name": "hello", "source": "image", "repo_manual": "acme/old-idea",
                                     "contract": CONTRACT, "workload_class": "web", "cluster_dev": str(cid)},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/apps/"), r.headers["location"]
    assert _apps(session_factory) == [("hello", None)]


def test_the_repository_choice_ignores_settings_pasted_before_it(session_factory, clients):  # noqa: F811
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/connect", data={"name": "hello", "source": "repo", "repo_manual": "acme/hello",
                                     "contract": CONTRACT, "workload_class": "web", "cluster_dev": str(cid)},
                    follow_redirects=False)
    assert "not%20both" not in r.headers["location"]
    assert _apps(session_factory) == [("hello", "acme/hello")]


def test_without_a_source_choice_both_are_still_refused(session_factory, clients):  # noqa: F811
    cid = _cluster(session_factory)
    client = TestClient(create_app(session_factory, clients=clients))
    r = client.post("/connect", data={"name": "hello", "repo_manual": "acme/hello", "contract": CONTRACT,
                                     "workload_class": "web", "cluster_dev": str(cid)}, follow_redirects=False)
    assert "not%20both" in r.headers["location"] and _apps(session_factory) == []


def test_the_forms_speak_plainly():
    for name in ("clusters.html", "connect.html"):
        html = re.sub(r"{#.*?#}|<style>.*?</style>", "", (TEMPLATES / name).read_text(), flags=re.S)
        html = re.sub(r'<span class="mono">.*?</span>|placeholder="[^"]*"', "", html, flags=re.S)
        text = re.sub(r"<[^>]+>|{[%{].*?[%}]}", " ", html, flags=re.S).lower()
        for jargon in ("contract", "provision", "register", "control plane", "dns", "internal ip", "token",
                       "workload", "agent", "repo", "connect", "validate"):
            assert not re.search(rf"\b{jargon}\b", text), (name, jargon)
