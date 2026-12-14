"""The page's press returns before the upgrade finishes (#190).

The first live press ran copy, commit, apply and the roll inside one request
and the front door's load balancer answered the browser with its own error
page thirty seconds in, while the upgrade went on to succeed behind it. Now
the refusals come back at once, the rest runs in a thread with its own
session, and the Running card follows the Events until one settles it.
"""

import threading

from fakes import FakeGCPClient
from sqlalchemy import select
from test_upgrade_image import NEW, OLD, DeployRepoGitHub, _clients, _web

from gojira.models import Event


class SlowGCP(FakeGCPClient):
    """copy_image waits until the test lets it go: the press must not."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.go = threading.Event()
        self.copying = threading.Event()

    def copy_image(self, source, target):
        self.copying.set()
        assert self.go.wait(5), "the test never released the copy"
        return super().copy_image(source, target)


def _events(web, app_id):
    with web.app.state.session_factory() as s:
        return [(e.type, e.payload_json) for e in s.scalars(
            select(Event).where(Event.app_id == app_id).order_by(Event.id.desc()))]


def test_the_press_returns_while_the_upgrade_runs_and_the_card_follows_it(tmp_path, monkeypatch):
    import gojira.service as svc
    monkeypatch.setattr(svc, "kustomize_build", lambda overlay: [{"kind": "Deployment", "metadata": {"name": "a"}}])
    gcp = SlowGCP()
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(), gcp))

    r = web.post(f"/apps/{app_id}/image", data={"image": f"ghcr.io/acme/a:1.1.0@{NEW}"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/apps/{app_id}", "the Running card says it; no second line above it"
    assert gcp.copying.wait(5)  # the thread is at the copy; the request has long returned
    r = web.get(f"/apps/{app_id}/running?poll=1")
    partial = r.text
    assert "Upgrading to" in partial and f"ghcr.io/acme/a:1.1.0@{NEW}" in partial
    assert 'hx-trigger="every 5s"' in partial, "the card polls while a press is in flight"
    assert "HX-Redirect" not in r.headers, "no reload while the press runs"
    assert _events(web, app_id)[0][0] == "app.upgrade_started"

    gcp.go.set()
    web.app.state.upgrade_threads[app_id].join(10)
    assert _events(web, app_id)[0][0] == "app.upgraded"
    r = web.get(f"/apps/{app_id}/running?poll=1")
    assert r.headers.get("HX-Redirect") == f"/apps/{app_id}", "the settled press lands on the plain page: no stale notice"
    partial = r.text
    assert "Upgrading to" not in partial and 'hx-trigger="every 5s"' not in partial
    assert "HX-Redirect" not in web.get(f"/apps/{app_id}/running").headers, "the page's own first load never reloads"
    page = web.get(f"/apps/{app_id}").text
    assert f"ghcr.io/acme/a:1.1.0@{NEW}" in page and "Roll back to the previous image" in page
    assert f'value="ghcr.io/acme/a:1.0.0@{OLD}"' in page


def test_a_refusal_still_comes_back_at_once_with_no_thread(tmp_path):
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(), FakeGCPClient()))
    r = web.post(f"/apps/{app_id}/image", data={"image": "nope"}, follow_redirects=False)
    assert r.status_code == 303 and "names%20no%20digest" in r.headers["location"]
    assert app_id not in web.app.state.upgrade_threads
    assert not any(t == "app.upgrade_started" for t, _ in _events(web, app_id))


def test_a_press_that_stops_in_the_thread_is_recorded_and_the_card_says_why(tmp_path):
    gcp = FakeGCPClient()
    gcp.copy_error = RuntimeError("crane copy ghcr.io/acme/a:1.1.0 -> x failed: MANIFEST_UNKNOWN")
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(), gcp))
    r = web.post(f"/apps/{app_id}/image", data={"image": f"ghcr.io/acme/a:1.1.0@{NEW}"}, follow_redirects=False)
    assert r.status_code == 303
    web.app.state.upgrade_threads[app_id].join(10)
    kind, payload = _events(web, app_id)[0]
    assert kind == "app.upgrade_failed" and "MANIFEST_UNKNOWN" in payload
    partial = web.get(f"/apps/{app_id}/running").text
    assert "stopped: crane copy" in partial and 'hx-trigger="every 5s"' not in partial


def test_a_silent_press_is_said_to_be_silent(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import gojira.service as svc
    web, app_id = _web(tmp_path, _clients(DeployRepoGitHub(), FakeGCPClient()))
    with web.app.state.session_factory() as s:
        e = Event(app_id=app_id, type="app.upgrade_started", payload_json='{"to": "ghcr.io/acme/a:1.1.0", "actor": "x"}')
        s.add(e)
        s.commit()
        e.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=svc.UPGRADE_SILENT_MINUTES + 1)
        s.commit()
    partial = web.get(f"/apps/{app_id}/running").text
    assert "has given no answer in" in partial and "may have restarted" in partial
