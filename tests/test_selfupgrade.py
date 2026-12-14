"""Gojira upgrades itself (issue #178, increment 2): the Clusters page says what
runs here and what is newest; one press copies the release into the install's
registry, records who pressed, and patches the one ConfigMap and the one
Deployment that make up the version. The previous version is one press back.
Every refusal is a sentence, and nothing is patched before the receipt."""

import json

import pytest
from fakes import FakeGCPClient, FakeGitHubClient, FakeKubectlClient, KubectlFactory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from gojira import selfupgrade, service
from gojira.config import Config
from gojira.models import Base, Event
from gojira.web import create_app

RELEASES = "ghcr.io/tenishai/gojira"
OWN = "us-east4-docker.pkg.dev/proj/gojira/gojira"   # where this install's Deployment pulls from
D161, D162, D170 = ("sha256:" + c * 64 for c in "abc")


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/g.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _gcp(**extra):
    return FakeGCPClient(existing={"image_digests": {
        f"{RELEASES}:v1.6.1": D161, f"{RELEASES}:v1.6.2": D162, f"{RELEASES}:v1.7.0": D170,
        f"{RELEASES}:latest": D170, f"{RELEASES}:0b426c6": D170, f"{OWN}:v1.6.2": D162, **extra,
    }})


def _own(image=f"{OWN}:v1.6.2@{D162}", configmap=True):
    resources = {("gojira", "deployment", "gojira"): {
        "spec": {"template": {"spec": {"containers": [{"name": "gojira", "image": image}]}}}}}
    if configmap:
        resources[("gojira", "configmap", "gojira-install")] = {"data": {"GOJIRA_VERSION": "v1.6.2"}}
    return FakeKubectlClient(resources=resources)


def _clients(gcp=None, own=None, in_cluster=True):
    own = own or _own()
    return service.ProvisionClients(
        gcp=gcp or _gcp(), github=FakeGitHubClient(), kubectl_for=KubectlFactory(),
        own_cluster=(lambda: own) if in_cluster else None,
    )


def _config(version="v1.6.2", **kw):
    return Config(version=version, **kw)


# --- the view ------------------------------------------------------------------


def test_the_card_offers_the_newest_release_above_what_runs(session_factory):
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config(), _clients())
    assert v.running == "v1.6.2" and v.newest.tag == "v1.7.0" and v.offer.tag == "v1.7.0"
    assert v.offer.digest == D170 and v.offer.notes_url == "https://github.com/tenishai/gojira/releases/tag/v1.7.0"
    assert v.can_press and v.reason == "" and v.error == "" and v.previous is None


def test_the_newest_release_running_offers_nothing_and_says_so(session_factory):
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config("v1.7.0"), _clients())
    assert v.offer is None and v.reason == "You're on the newest version."


def test_a_build_between_releases_is_offered_the_newest_release(session_factory):
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config("v1.6.2-3-gabc123def456"), _clients())
    assert v.offer.tag == "v1.7.0"


def test_a_hand_made_install_has_no_version_and_is_offered_nothing(session_factory):
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config(""), _clients())
    assert v.offer is None and not v.can_press and "can't tell which version" in v.reason and v.newest.tag == "v1.7.0"


def test_outside_a_cluster_nothing_is_offered(session_factory):
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config(), _clients(in_cluster=False))
    assert v.offer is None and not v.can_press and "make install" in v.reason


def test_a_registry_that_cannot_be_read_is_a_sentence(session_factory):
    gcp = _gcp()
    gcp.list_error = RuntimeError("crane ls: 503")
    with session_factory() as s:
        v = selfupgrade.gojira_view(s, _config(), _clients(gcp=gcp))
    assert v.error.startswith("Couldn't check for new versions at ghcr.io/tenishai/gojira") and v.offer is None


def test_the_previous_version_is_what_the_last_upgrade_replaced(session_factory):
    with session_factory() as s:
        s.add(Event(type="gojira.upgrade", payload_json=json.dumps({"from": "v1.6.1", "to": "v1.6.2", "actor": "a"})))
        s.commit()
        v = selfupgrade.gojira_view(s, _config(), _clients())
    assert v.previous.tag == "v1.6.1" and v.previous.digest == D161


# --- the plan: every refusal is a sentence --------------------------------------


@pytest.mark.parametrize("version, words", [
    ("1.7.0", "not a release version"),
    ("latest", "not a release version"),
    ("v1.6.2", "already runs v1.6.2"),
    ("v9.9.9", "not published at ghcr.io/tenishai/gojira"),
])
def test_refused_versions(session_factory, version, words):
    with session_factory() as s, pytest.raises(ValueError, match=words):
        selfupgrade.plan(s, _config(), _clients(), version)


def test_refused_outside_a_cluster(session_factory):
    with session_factory() as s, pytest.raises(ValueError, match="not running in a cluster"):
        selfupgrade.plan(s, _config(), _clients(in_cluster=False), "v1.7.0")


def test_refused_without_the_install_configmap(session_factory):
    with session_factory() as s, pytest.raises(ValueError, match="no gojira-install ConfigMap"):
        selfupgrade.plan(s, _config(), _clients(own=_own(configmap=False)), "v1.7.0")


def test_refused_while_a_press_is_in_flight(session_factory):
    with session_factory() as s:
        s.add(Event(type="gojira.upgrade_started", payload_json=json.dumps({"from": "v1.6.2", "to": "v1.7.0"})))
        s.commit()
        with pytest.raises(ValueError, match="already running"):
            selfupgrade.plan(s, _config(), _clients(), "v1.7.0")


def test_the_plan_names_the_registry_the_deployment_already_pulls_from(session_factory):
    with session_factory() as s:
        p = selfupgrade.plan(s, _config(), _clients(), "v1.7.0")
    assert p.source == f"{RELEASES}:v1.7.0@{D170}" and p.image == f"{OWN}:v1.7.0@{D170}"
    assert p.current == "v1.6.2" and p.namespace == "gojira"


# --- the press ---------------------------------------------------------------------


def _events(session_factory):
    with session_factory() as s:
        return [(e.type, json.loads(e.payload_json)) for e in s.scalars(select(Event).order_by(Event.id))]


def test_the_press_copies_records_then_patches_the_configmap_and_the_deployment(session_factory):
    own, gcp = _own(), _gcp()
    clients = _clients(gcp=gcp, own=own)
    with session_factory() as s:
        p = selfupgrade.plan(s, _config(), clients, "v1.7.0")
    selfupgrade.start(session_factory, _config(), clients, p, actor="shaz@example.com").join(timeout=10)

    assert f"copy_image:{RELEASES}:v1.7.0@{D170}->{OWN}:v1.7.0" in gcp.calls
    assert f"image_digest:{OWN}:v1.7.0" in gcp.calls
    types = [t for t, _ in _events(session_factory)]
    assert types == ["gojira.upgrade_started", "gojira.upgrade"]
    receipt = _events(session_factory)[1][1]
    assert receipt == {"from": "v1.6.2", "to": "v1.7.0", "image": f"{OWN}:v1.7.0@{D170}", "actor": "shaz@example.com"}
    assert own.resources[("gojira", "configmap", "gojira-install")]["data"]["GOJIRA_VERSION"] == "v1.7.0"
    containers = own.resources[("gojira", "deployment", "gojira")]["spec"]["template"]["spec"]["containers"]
    assert containers == [{"name": "gojira", "image": f"{OWN}:v1.7.0@{D170}"}]
    # the configmap first, the deployment after: the roll reads the version line it starts with
    patches = [c for c in own.calls if c.startswith("patch:")]
    assert patches == ["patch:gojira/configmap/gojira-install", "patch:gojira/deployment/gojira"]


def test_a_failed_copy_patches_nothing_and_is_recorded(session_factory):
    own, gcp = _own(), _gcp()
    gcp.copy_error = RuntimeError("crane copy: denied")
    clients = _clients(gcp=gcp, own=own)
    with session_factory() as s:
        p = selfupgrade.plan(s, _config(), clients, "v1.7.0")
    selfupgrade.start(session_factory, _config(), clients, p, actor="a").join(timeout=10)
    types = [t for t, _ in _events(session_factory)]
    assert types == ["gojira.upgrade_started", "gojira.upgrade_failed"]
    assert "crane copy: denied" in _events(session_factory)[1][1]["error"]
    assert not any(c.startswith("patch:") for c in own.calls)


def test_a_copy_that_reads_back_wrong_patches_nothing(session_factory):
    own, gcp = _own(), _gcp()
    gcp.copied_digest = "sha256:" + "f" * 64
    clients = _clients(gcp=gcp, own=own)
    with session_factory() as s:
        p = selfupgrade.plan(s, _config(), clients, "v1.7.0")
    selfupgrade.start(session_factory, _config(), clients, p, actor="a").join(timeout=10)
    assert [t for t, _ in _events(session_factory)] == ["gojira.upgrade_started", "gojira.upgrade_failed"]
    assert not any(c.startswith("patch:") for c in own.calls)


def test_the_previous_version_is_a_valid_press(session_factory):
    """Rollback is the same button with the version the last press replaced."""
    with session_factory() as s:
        p = selfupgrade.plan(s, _config("v1.7.0"), _clients(), "v1.6.2")
    assert p.image == f"{OWN}:v1.6.2@{D162}"


# --- the page and the API ------------------------------------------------------------


def _web(session_factory, clients, version="v1.6.2", token=""):
    cfg = _config(version)
    cfg.auth.api_token = token
    return TestClient(create_app(session_factory, clients=clients, config=cfg))


def test_the_clusters_page_loads_the_card_after_the_page(session_factory):
    page = _web(session_factory, _clients()).get("/clusters")
    assert page.status_code == 200 and 'hx-get="/gojira/card"' in page.text


def test_the_card_says_what_runs_and_offers_the_newest(session_factory):
    card = _web(session_factory, _clients()).get("/gojira/card")
    assert card.status_code == 200
    assert "Gojira v1.6.2.</strong>" in card.text and "A newer version is out: <strong>v1.7.0</strong>" in card.text
    assert 'name="version" value="v1.7.0"' in card.text and "Upgrade to v1.7.0" in card.text
    assert "HX-Redirect" not in card.headers


def test_the_card_offers_nothing_outside_a_cluster(session_factory):
    card = _web(session_factory, _clients(in_cluster=False)).get("/gojira/card")
    assert "Upgrade to" not in card.text and "make install" in card.text


def test_the_press_answers_at_once_and_the_card_follows_then_the_page_reloads(session_factory):
    own = _own()
    web = _web(session_factory, _clients(own=own))
    done = web.post("/gojira/upgrade", data={"version": "v1.7.0"}, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/clusters", "the card says it; no second line above it"
    web.app.state.upgrade_threads["gojira"].join(timeout=10)
    assert own.resources[("gojira", "configmap", "gojira-install")]["data"]["GOJIRA_VERSION"] == "v1.7.0"
    # settled: the polling card asks the page to reload
    card = web.get("/gojira/card?poll=1")
    assert card.headers.get("HX-Redirect") == "/clusters", "a plain page: the press's ?notice= said Upgrading"
    assert "HX-Refresh" not in card.headers


def test_a_refused_press_comes_back_on_the_clusters_page(session_factory):
    done = _web(session_factory, _clients()).post("/gojira/upgrade", data={"version": "v1.6.2"}, follow_redirects=False)
    assert done.status_code == 303 and "already%20runs" in done.headers["location"]


def test_the_card_polls_while_a_press_is_in_flight(session_factory):
    with session_factory() as s:
        s.add(Event(type="gojira.upgrade_started", payload_json=json.dumps({"from": "v1.6.2", "to": "v1.7.0", "actor": "a"})))
        s.commit()
    card = _web(session_factory, _clients()).get("/gojira/card?poll=1")
    assert 'hx-get="/gojira/card?poll=1"' in card.text and "Upgrading Gojira to v1.7.0" in card.text
    assert "HX-Redirect" not in card.headers


def test_the_polling_card_says_when_no_gojira_answers(session_factory):
    """The roll replaces the pod answering the polls; through a port-forward
    the forward ends with it and the page waited in silence (stranger1,
    2026-12-13). A failed poll shows a sentence that names the fix."""
    settled = _web(session_factory, _clients()).get("/gojira/card").text
    assert "away" not in settled and "hx-on" not in settled
    with session_factory() as s:
        s.add(Event(type="gojira.upgrade_started", payload_json=json.dumps({"from": "v1.6.2", "to": "v1.7.0", "actor": "a"})))
        s.commit()
    card = _web(session_factory, _clients()).get("/gojira/card?poll=1").text
    for event in ("send-error", "response-error"):
        assert f"hx-on::{event}=\"this.querySelector('.away').hidden = false\"" in card
    assert '<div class="away err" hidden>' in card and "port-forward" in card


def test_the_api_carries_the_card_for_the_stack_ui(session_factory):
    web = _web(session_factory, _clients(), token="t")
    assert web.get("/api/v1/gojira").status_code == 401
    got = web.get("/api/v1/gojira", headers={"Authorization": "Bearer t"}).json()
    assert got["version"] == "v1.6.2" and got["newest"]["version"] == "v1.7.0" and got["offer"]["digest"] == D170
    assert got["can_press"] is True and got["previous"] is None


def test_the_api_press_is_a_202_and_a_refusal_a_422(session_factory):
    own = _own()
    web = _web(session_factory, _clients(own=own), token="t")
    bad = web.post("/api/v1/gojira/upgrade", json={"version": "v9.9.9"}, headers={"Authorization": "Bearer t"})
    assert bad.status_code == 422 and "not published" in bad.json()["error"]
    ok = web.post("/api/v1/gojira/upgrade", json={"version": "v1.7.0"}, headers={"Authorization": "Bearer t"})
    assert ok.status_code == 202 and ok.json() == {
        "from": "v1.6.2", "to": "v1.7.0", "image": f"{OWN}:v1.7.0@{D170}", "status": "rolling"}
    web.app.state.upgrade_threads["gojira"].join(timeout=10)
    assert any(c.startswith("patch:gojira/deployment") for c in own.calls)


def test_the_receipt_is_written_before_anything_is_patched(session_factory):
    """The pod that records the press is the pod the Deployment patch replaces:
    the Event lands first, or a roll that kills the pod mid-write loses who
    pressed and from what (the design's one ordering rule)."""
    seen = []

    class Watching(FakeKubectlClient):
        def patch(self, namespace, kind, name, patch):
            seen.append([t for t, _ in _events(session_factory)])
            super().patch(namespace, kind, name, patch)

    own = Watching(resources=_own().resources)
    clients = _clients(own=own)
    with session_factory() as s:
        p = selfupgrade.plan(s, _config(), clients, "v1.7.0")
    selfupgrade.start(session_factory, _config(), clients, p, actor="a").join(timeout=10)
    assert len(seen) == 2 and all("gojira.upgrade" in types for types in seen), seen


def _event(session_factory, type_, **payload):
    with session_factory() as s:
        s.add(Event(type=type_, payload_json=json.dumps(payload)))
        s.commit()


def test_the_card_says_an_upgrade_finished_on_what_runs_now(session_factory):
    """The person who pressed sees how it ended, not only a new version number."""
    _event(session_factory, "gojira.upgrade_started", **{"from": "v1.6.1", "to": "v1.6.2", "actor": "kim"})
    _event(session_factory, "gojira.upgrade", **{"from": "v1.6.1", "to": "v1.6.2", "actor": "kim"})
    card = " ".join(_web(session_factory, _clients()).get("/gojira/card").text.split())
    assert "Upgraded to v1.6.2 by kim, just now." in card
    # an upgrade onto some other version than what runs is not this one's news
    with session_factory() as s:
        done, failed = selfupgrade.outcome(selfupgrade._events(s), "v1.7.0")
    assert done is None and failed is None


def test_the_card_says_an_upgrade_stopped_and_what_still_runs(session_factory):
    _event(session_factory, "gojira.upgrade_started", **{"from": "v1.6.2", "to": "v1.7.0", "actor": "kim"})
    _event(session_factory, "gojira.upgrade_failed", to="v1.7.0", actor="kim", error="the copy was refused")
    card = " ".join(_web(session_factory, _clients()).get("/gojira/card").text.split())
    assert "The upgrade to v1.7.0 didn't finish: the copy was refused." in card
    assert "Nothing was changed." in card and "Upgrade to v1.7.0" in card


def test_the_card_speaks_plainly():
    """No workshop words on the card (AGENTS.md, "Words in the UI")."""
    import re
    from pathlib import Path

    import gojira.web as web

    html = (Path(web.__file__).parent / "templates" / "_gojira.html").read_text().split("#}", 1)[1]
    html = re.sub(r'<span class="mono">.*?</span>', "", html, flags=re.S)  # commands to type stay as they are
    words = re.sub(r"<[^>]+>|{[%{].*?[%}]}", " ", html, flags=re.S).lower()
    for jargon in ("pod", "roll", "press", "knob", "front door", "secret", "make install"):
        assert jargon not in words, jargon
