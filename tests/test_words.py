"""The app page names things the way a person would (AGENTS.md, "Words in the
UI"): steps as sentences, versions instead of digests, health instead of a
setup status."""

import inspect
import re
from pathlib import Path

import pytest

import gojira.steps as steps
import gojira.web as web
from gojira.service import RunningView, health
from gojira.web import words

TEMPLATES = Path(web.__file__).parent / "templates"
DIGEST = "sha256:" + "a" * 64


def test_every_step_has_a_sentence():
    names = {c.name for _, c in inspect.getmembers(steps, inspect.isclass)
             if isinstance(getattr(c, "name", None), str) and hasattr(c, "apply")}
    assert names, "no steps found"
    assert names <= set(words.STEPS), sorted(names - set(words.STEPS))


@pytest.mark.parametrize("image, said", [
    (f"ghcr.io/acme/kobo:v0.3.104@{DIGEST}", "v0.3.104"),
    ("ghcr.io/acme/kobo:1.2.0", "1.2.0"),
    (f"r/app:dfad4a7c84ae@{DIGEST}", "built from commit dfad4a7"),
    (f"r/app@{DIGEST}", "image aaaaaaaaaaaa"),
    ("r/app:latest", "latest"),
])
def test_a_version_is_said_the_way_a_person_names_it(image, said):
    assert words.version(image) == said


def _run(env="dev", ready=2, desired=2, error="", found=True):
    return RunningView(environment=env, ready=ready, desired=desired, error=error, found=found)


@pytest.mark.parametrize("klass, running, said", [
    ("web", [_run()], ("Running", "ok")),
    ("web", [_run(ready=1)], ("1 of 2 running", "partial")),
    ("web", [_run(ready=0)], ("Not running", "down")),
    ("web", [_run(error="Not on the cluster: …", found=False)], ("Not running", "down")),
    ("web", [_run(error="Couldn't reach the cluster: …")], ("Couldn't check", "partial")),
    ("web", [_run(), _run("prod", ready=0)], ("Trouble in prod", "partial")),
    ("cron", [_run(ready=0, desired=0)], ("Scheduled", "ok")),
    ("web", [], ("No environments", "unknown")),
])
def test_health_is_what_the_cluster_says(klass, running, said):
    assert health(klass, running) == said


@pytest.mark.parametrize("name", ["app_detail.html", "_running.html", "_status.html", "_upgrade_buttons.html"])
def test_the_app_page_speaks_plainly(name):
    """No workshop words and no code names on the app page."""
    html = (TEMPLATES / name).read_text()
    html = re.sub(r"{#.*?#}", "", html, flags=re.S)
    html = re.sub(r'<span class="mono">.*?</span>', "", html, flags=re.S)  # names to type stay as they are
    text = re.sub(r"<[^>]+>|{[%{].*?[%}]}", " ", html, flags=re.S).lower()
    for jargon in ("pod", "roll", "press", "pin", "contract", "provision", "drift", "redeploy",
                   "digest", "receipt", "class", "ensure_"):
        assert not re.search(rf"\b{jargon}", text), jargon


def test_history_names_each_older_version_once():
    def up(to, frm=""):
        return {"to": f"r/a:{to}@{DIGEST}", "from": f"r/a:{frm}@{DIGEST}" if frm else ""}
    rows = words.earlier([up("v3", "v2"), up("v2", "v1"), up("v1"), up("v2", "v1"), up("v0")])
    assert [words.version(u["to"]) for u in rows] == ["v1", "v0"]
    assert words.earlier([]) == []


def test_a_moment_is_said_as_time_since_it():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    assert words.ago(now.isoformat()) == "just now"
    assert words.ago((now - timedelta(days=4, hours=1)).isoformat()) == "4 days ago"
    assert words.ago("not a time") == "not a time"


def test_the_service_refuses_in_everyday_words():
    """Every sentence service.py raises or returns to a person (the pages show
    them, and the API returns the same text) is free of workshop words."""
    import ast

    import gojira.service as service_mod

    tree = ast.parse(Path(service_mod.__file__).read_text())
    said = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
            said.append(node.exc.args[0])
        elif isinstance(node, ast.Return) and isinstance(node.value, (ast.JoinedStr, ast.Call)):
            said.append(node.value)
    text = " ".join(
        c.value for s in said for c in ast.walk(s) if isinstance(c, ast.Constant) and isinstance(c.value, str)
    ).lower()
    assert "set up" in text, "no sentences found"
    for jargon in ("contract", "carries the pin", "press", "not active", "revert pr", "redeploy",
                   "provision again", "rollout", "resolves to", "workload class"):
        assert jargon not in text, jargon
