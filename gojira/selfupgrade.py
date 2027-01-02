"""Gojira upgrades itself (issue #178, increment 2).

The Clusters page says which release of Gojira runs here and which is the
newest published one, and an Upgrade press rolls the pod to it with no laptop
involved: copy the release image into the registry the Deployment already
pulls from, record who pressed, then patch the one ConfigMap and the one
Deployment that make up the install's version. The pod this runs in is
replaced by the roll; the new one runs its migrations at boot as it always
has, and /healthz says the new version. The previous version is one press
back: the same button with that version.

What an upgrade touches is the image and the version line, nothing else. The
Secret, the PVC, the front door and the knobs in `gojira-install` are the
install's; a release whose CHANGELOG names a new knob or a changed manifest
still wants one `make install` afterwards.
"""

import json
import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from gojira.config import Config
from gojira.gcp import version_key
from gojira.k8s import KubectlCLI
from gojira.models import Event
from gojira.service import ProvisionClients, _notes_url, split_image_ref

log = logging.getLogger(__name__)

# The two objects an upgrade patches, by the names deploy/ gives them; the Role
# in deploy/rbac.yaml admits exactly these.
DEPLOYMENT = "gojira"
CONTAINER = "gojira"
CONFIGMAP = "gojira-install"
VERSION_KEY = "GOJIRA_VERSION"

EVENTS = ("gojira.upgrade_started", "gojira.upgrade", "gojira.upgrade_failed")
SILENT_MINUTES = 20
DONE_MINUTES = 60      # how long the card says an upgrade finished


@dataclass
class Release:
    tag: str
    digest: str
    notes_url: str = ""


@dataclass
class GojiraView:
    """The Clusters page's card: what runs here, what is newest, what a press
    would do. Every failure is a sentence, never an exception."""

    running: str = ""                 # the version this install runs, as GOJIRA_VERSION says
    releases: str = ""                # where releases are published
    newest: Release | None = None     # the newest published release
    offer: Release | None = None      # the newest, when it is above what runs
    previous: Release | None = None   # what the last upgrade replaced, when still published
    in_flight: dict | None = None     # a press this page is waiting on
    done: dict | None = None          # the upgrade onto what runs now, while it is recent news
    failed: dict | None = None        # the last press, when it stopped before the roll
    can_press: bool = False           # this process can patch its own Deployment
    reason: str = ""                  # why nothing is offered
    error: str = ""                   # the releases could not be listed, and why


@dataclass
class Plan:
    version: str       # the release to run
    digest: str        # its digest at `releases`
    current: str       # the version running now
    source: str        # the published image reference, by tag and digest
    image: str         # what the Deployment will run: the install's registry at this tag and digest
    namespace: str


def _events(session: Session) -> list[Event]:
    return list(session.scalars(
        select(Event).where(Event.app_id.is_(None), Event.type.in_(EVENTS)).order_by(Event.id.desc())
    ))


def _minutes(e: Event) -> int:
    at = e.created_at
    return int((datetime.now(UTC) - at.replace(tzinfo=UTC)).total_seconds() // 60) if at else 0


def in_flight(events: list[Event]) -> dict | None:
    """The press nothing has settled yet, newest first, or None."""
    for e in events:
        if e.type != "gojira.upgrade_started":
            return None
        minutes = _minutes(e)
        return {**json.loads(e.payload_json or "{}"), "at": str(e.created_at), "minutes": minutes,
                "silent": minutes >= SILENT_MINUTES}
    return None


def outcome(events: list[Event], running: str) -> tuple[dict | None, dict | None]:
    """How the last press ended, for the person who pressed: (done, failed).
    done = it landed on what runs now, within DONE_MINUTES; failed = it stopped."""
    last = events[0] if events else None
    if last is None or last.type == "gojira.upgrade_started":
        return None, None
    payload = {**json.loads(last.payload_json or "{}"), "minutes": _minutes(last)}
    if last.type == "gojira.upgrade_failed":
        return None, payload
    if payload.get("to") == running and payload["minutes"] < DONE_MINUTES:
        return payload, None
    return None, None


def _published(config: Config, clients: ProvisionClients) -> list[Release]:
    """Every release at `releases`, newest first."""
    tags = [(t, d) for t, d in clients.gcp.list_tags(config.releases) if version_key(t) is not None]
    tags.sort(key=lambda td: version_key(td[0]) or (), reverse=True)
    return [Release(tag=t, digest=d, notes_url=_notes_url(config.releases, t)) for t, d in tags]


def gojira_view(session: Session, config: Config, clients: ProvisionClients) -> GojiraView:
    view = GojiraView(running=config.version, releases=config.releases)
    events = _events(session)
    view.in_flight = in_flight(events)
    view.done, view.failed = outcome(events, config.version)
    view.can_press = clients.own_cluster is not None and bool(view.running)
    try:
        published = _published(config, clients)
    except Exception as exc:
        view.error = f"Couldn't check for new versions at {config.releases}: {str(exc)[:200]}"
        return view
    by_tag = {r.tag: r for r in published}
    view.newest = published[0] if published else None
    if not view.running:
        view.reason = ("Gojira can't tell which version it is running (it was installed by hand, "
                       "without make install), so it can't offer an upgrade.")
    elif clients.own_cluster is None:
        view.reason = ("Upgrading from this page works when Gojira runs in a cluster. "
                       "Here, upgrade with `make install` from a checkout of the new version.")
    elif view.newest is None:
        view.reason = f"No versions of Gojira are published at {config.releases} yet."
    else:
        floor = version_key(view.running)
        if view.newest.tag != view.running and (floor is None or (version_key(view.newest.tag) or ()) > floor):
            view.offer = view.newest
        elif view.newest.tag == view.running:
            view.reason = "You're on the newest version."
        else:
            view.reason = f"This version is newer than the newest published one ({view.newest.tag})."
    # The version the last upgrade onto what runs now replaced: the way back.
    for e in events:
        if e.type != "gojira.upgrade":
            continue
        payload = json.loads(e.payload_json or "{}")
        if payload.get("to") == view.running and payload.get("from") in by_tag:
            view.previous = by_tag[payload["from"]]
        break
    return view


def plan(session: Session, config: Config, clients: ProvisionClients, version: str) -> Plan:
    """What a press would do, or a ValueError saying why it will not."""
    version = version.strip()
    if version_key(version) is None or not version.startswith("v"):
        raise ValueError(f"{version!r} is not a release version (vX.Y.Z)")
    if version == config.version:
        raise ValueError(f"Gojira already runs {version}")
    if clients.own_cluster is None:
        raise ValueError("Gojira is not running in a cluster it can patch; run `make install` from a checkout at the release")
    if in_flight(_events(session)) is not None:
        raise ValueError("an upgrade is already running; wait for it to finish")
    try:
        published = {r.tag: r for r in _published(config, clients)}
    except Exception as exc:
        raise ValueError(f"could not list {config.releases}: {str(exc)[:200]}") from exc
    release = published.get(version)
    if release is None:
        raise ValueError(f"{version} is not published at {config.releases}")
    own = clients.own_cluster()
    namespace = KubectlCLI.own_namespace()
    deployment = own.get_resource(namespace, "deployment", DEPLOYMENT)
    if deployment is None:
        raise ValueError(f"no Deployment named {DEPLOYMENT} in {namespace}: nothing here to upgrade")
    if own.get_resource(namespace, "configmap", CONFIGMAP) is None:
        raise ValueError(
            f"no {CONFIGMAP} ConfigMap in {namespace}: this install was made by hand, and `make install` is its upgrade"
        )
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []
    running = next((c.get("image", "") for c in containers if c.get("name") == CONTAINER), "")
    repo, _, _ = split_image_ref(running)
    if not repo:
        raise ValueError(f"the {DEPLOYMENT} Deployment names no image for its {CONTAINER} container")
    return Plan(
        version=version, digest=release.digest, current=config.version,
        source=f"{config.releases}:{version}@{release.digest}",
        image=f"{repo}:{version}@{release.digest}", namespace=namespace,
    )


def start(
    session_factory: sessionmaker[Session],
    config: Config,
    clients: ProvisionClients,
    the_plan: Plan,
    actor: str,
) -> threading.Thread:
    """The press, after `plan` said yes: record it, then in a thread copy the
    release into the install's registry, record the receipt, and patch the
    ConfigMap and the Deployment. The request that pressed returns at once;
    the copy alone outlives a front door's timeout, and the roll replaces the
    pod this runs in. Whatever fails before the patches is `gojira.upgrade_failed`."""
    with session_factory() as s:
        s.add(Event(type="gojira.upgrade_started", payload_json=json.dumps({
            "from": the_plan.current, "to": the_plan.version, "actor": actor,
        })))
        s.commit()

    def worker():
        with session_factory() as s:
            try:
                repo, _, _ = split_image_ref(the_plan.image)
                clients.gcp.copy_image(the_plan.source, f"{repo}:{the_plan.version}")
                got = clients.gcp.image_digest(repo, the_plan.version)
                if got != the_plan.digest:
                    raise RuntimeError(
                        f"the copy of {the_plan.version} into {repo} reads back as {got or 'nothing'}, "
                        f"not {the_plan.digest}"
                    )
                # The receipt first: the pod that writes it is about to be replaced.
                s.add(Event(type="gojira.upgrade", payload_json=json.dumps({
                    "from": the_plan.current, "to": the_plan.version, "image": the_plan.image, "actor": actor,
                })))
                s.commit()
                own = clients.own_cluster() if clients.own_cluster else None
                assert own is not None  # plan refused without it
                own.patch(the_plan.namespace, "configmap", CONFIGMAP, {"data": {VERSION_KEY: the_plan.version}})
                own.patch(the_plan.namespace, "deployment", DEPLOYMENT, {"spec": {"template": {"spec": {
                    "containers": [{"name": CONTAINER, "image": the_plan.image}],
                }}}})
                log.info("gojira upgrade %s -> %s by %s: rolling", the_plan.current, the_plan.version, actor)
            except Exception as exc:
                log.warning("gojira upgrade to %s stopped: %s", the_plan.version, exc)
                s.add(Event(type="gojira.upgrade_failed", payload_json=json.dumps({
                    "to": the_plan.version, "actor": actor, "error": str(exc)[:500],
                })))
                s.commit()

    t = threading.Thread(target=worker, name="gojira-upgrade", daemon=True)
    t.start()
    return t


def as_dict(view: GojiraView) -> dict:
    """The card for a machine: GET /api/v1/gojira (the stack UI's row)."""
    rel = lambda r: None if r is None else {"version": r.tag, "digest": r.digest, "notes_url": r.notes_url}  # noqa: E731
    return {
        "version": view.running, "releases": view.releases, "newest": rel(view.newest),
        "offer": rel(view.offer), "previous": rel(view.previous), "in_flight": view.in_flight,
        "can_press": view.can_press, "reason": view.reason, "error": view.error,
    }
