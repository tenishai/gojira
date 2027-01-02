"""Service layer: the seam between the web handlers and the provisioner.

Web handlers call into here; nothing in this module imports FastAPI. It builds
the real clients, creates working trees, drives provision_app in a background
thread, and exposes read models over the ledger/events for the UI to poll.
"""

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from gojira import drift_scan
from gojira.config import Config
from gojira.generator import check_base_files, contract_fingerprint, read_app_class, read_app_needs
from gojira.gcp import GcloudClient, GCPClient, version_key
from gojira.github import CI_WORKFLOW, GhCLI, GitHubAppClient, GitHubClient, GitHubError, NoGitHub
from gojira.github import NO_GITHUB as NO_GITHUB  # the web layer says it
from gojira.installations import DbInstallationResolver
from gojira.k8s import K8sError, KubectlCLI, KubectlClient, kustomize_build
from gojira.models import (
    CLUSTER_ACCESS,
    App,
    AppStatus,
    Cluster,
    DriftFinding,
    Environment,
    Event,
    ProvisionStep,
    SizingRecommendation,
    UsageProfileRow,
)
from gojira.opinions import WORKLOAD_CLASSES
from gojira.provisioner import ProvisionContext, distinct_projects, provision_app
from gojira.steps import (
    DEPLOY_ROLES, PROMOTE_READER_ROLE, GenerateArtifacts, Names, pin_and_apply,
    promotion_plan, run_identity_for, split_image_ref,
)

log = logging.getLogger(__name__)

TERMINAL_STATUSES = {AppStatus.AWAITING_PR, AppStatus.ACTIVE, AppStatus.FAILED}


def default_ar_repo(gcp_project: str, location: str) -> str:
    """The per-project Artifact Registry repo Gojira uses by convention."""
    return f"{location}-docker.pkg.dev/{gcp_project}/apps"


def build_github_client(
    config: Config, session_factory: sessionmaker[Session] | None = None
) -> GitHubClient:
    """The App backend when a GitHub App is configured, else the gh-CLI backend.

    The App backend needs a durable resolver, so it requires a session factory;
    without one (or without App config) we fall back to GhCLI's operator session.
    Inside a cluster there is no operator session: an install made without an
    App (the try-it-out path, no GitHub org) gets NoGitHub, which refuses every
    repository operation with a sentence instead of a gh error.
    """
    gh = config.github
    if gh.app_id and gh.private_key_path and session_factory is not None:
        private_key = Path(gh.private_key_path).read_text()
        log.info("using GitHub App backend (app_id=%s)", gh.app_id)
        return GitHubAppClient(gh.app_id, private_key, DbInstallationResolver(session_factory))
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        log.info("no GitHub App: apps are deployed from their contracts; repositories are refused")
        return NoGitHub()
    log.info("using gh-CLI GitHub backend")
    return GhCLI()


class ClusterCredentials:
    """kubectl contexts, one `gcloud get-credentials` per cluster, kept for
    half an hour. The kubeconfig entry it writes mints a fresh token on every
    kubectl call (the GKE auth plugin), so fetching it again on every read
    only costs: each gcloud is a ~100 MB Python process taking seconds, and
    the apps list reads every app's cluster at once (seventeen at once
    OOM-killed prod Gojira's 1 GiB pod, 2026-12-16). Fetches run one at a
    time. A change of how the cluster is reached fetches again."""

    TTL_SECONDS = 1800

    def __init__(self, gcp: GCPClient, clock: Callable[[], float] = time.monotonic):
        self._gcp = gcp
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[tuple[str, str, str], tuple[str, str, float]] = {}  # -> (access, context, until)

    def context(self, cluster: Cluster) -> str:
        key = (cluster.gcp_project, cluster.location, cluster.gke_cluster)
        with self._lock:
            known = self._known.get(key)
            if known and known[0] == cluster.access and self._clock() < known[2]:
                return known[1]
            ctx = self._gcp.get_gke_credentials(*key, cluster.access)
            self._known[key] = (cluster.access, ctx, self._clock() + self.TTL_SECONDS)
            return ctx


# How many cluster reads the pages run at once (the apps list asks one per
# app, the Clusters page one per cluster); the rest wait their turn. Each is
# a kubectl process (~50 MB) beside the web server in one pod.
CLUSTER_READS = threading.BoundedSemaphore(4)

@dataclass
class ProvisionClients:
    """The three clients provision_app needs. Swap fakes in for tests."""

    gcp: GCPClient
    github: GitHubClient
    kubectl_for: Callable[[Cluster], KubectlClient]
    # The cluster Gojira itself runs in, as its own ServiceAccount, for the
    # one thing it does there: upgrade itself (issue #178). None when this
    # process is not a pod (a laptop, the tests), and the Clusters page then
    # offers no upgrade.
    own_cluster: Callable[[], KubectlClient] | None = None

    @classmethod
    def real(
        cls,
        config: Config | None = None,
        session_factory: sessionmaker[Session] | None = None,
    ) -> "ProvisionClients":
        gcp = GcloudClient()
        credentials = ClusterCredentials(gcp)

        def kubectl_for(cluster: Cluster) -> KubectlClient:
            return KubectlCLI(context=credentials.context(cluster))

        github = build_github_client(config or Config(), session_factory)
        own: Callable[[], KubectlClient] | None = None
        try:
            KubectlCLI.in_cluster()
            own = KubectlCLI.in_cluster
        except K8sError:
            log.info("not running in a cluster: the Clusters page offers no Gojira upgrade")
        return cls(gcp=gcp, github=github, kubectl_for=kubectl_for, own_cluster=own)


# --- writes ------------------------------------------------------------------


def register_cluster(
    session: Session,
    *,
    name: str,
    gcp_project: str,
    location: str,
    gke_cluster: str,
    ar_repo: str | None = None,
    gcp: GCPClient | None = None,
    access: str = "dns",
) -> Cluster:
    """Register a deploy target. If a GCP client is given, validate connectivity
    by fetching credentials first (raises if the cluster is unreachable).

    With access "dns" (the default) credentials are fetched over GKE's
    DNS-based endpoint — the path that works for private control planes
    off-VPC and from GitHub-hosted runners (finding #14) — so that endpoint is
    enabled here, at registration, not first at provision time: a fresh
    cluster with it off used to fail registration with a bare gcloud error
    and nothing saying why. With "internal" the private endpoint is used and
    the DNS endpoint is left alone: Gojira and its runners sit inside the
    cluster's network, and the control plane stays closed."""
    access = check_cluster_access(access)
    if gcp is not None:
        if access == "dns" and not gcp.dns_access_enabled(gcp_project, location, gke_cluster):
            log.info("enabling DNS-based control-plane access on %s", gke_cluster)
            gcp.enable_dns_access(gcp_project, location, gke_cluster)
        gcp.get_gke_credentials(gcp_project, location, gke_cluster, access)
    autopilot = gcp.cluster_is_autopilot(gcp_project, location, gke_cluster) if gcp is not None else None
    cluster = Cluster(
        name=name,
        gcp_project=gcp_project,
        location=location,
        gke_cluster=gke_cluster,
        ar_repo=ar_repo or default_ar_repo(gcp_project, location),
        access=access,
        autopilot=autopilot,
    )
    session.add(cluster)
    session.commit()
    log.info("registered cluster %s (%s/%s)", name, gcp_project, gke_cluster)
    return cluster


_AR = re.compile(r"^([a-z0-9-]+)-docker\.pkg\.dev/([^/]+)/([^/]+)$")


@dataclass
class ClusterCheck:
    """Whether Gojira can work with a cluster now: reach it, and find its
    image store. Each failure is what the tool said, for the page to explain."""

    error: str = ""         # couldn't reach or read the cluster
    images: str = ""        # "found", "missing", or "" when not checked
    images_error: str = ""  # couldn't check the image store


def check_cluster(cluster: Cluster, clients: ProvisionClients) -> ClusterCheck:
    """Reach the cluster the way a deploy does (its credentials, then one
    read), and look for its image store. Never raises: the Clusters page
    asks this per row after it has rendered."""
    check = ClusterCheck()
    try:
        with CLUSTER_READS:
            clients.kubectl_for(cluster).namespace_exists("default")
    except Exception as exc:
        log.info("cluster %s: not reachable: %s", cluster.name, exc)
        check.error = str(exc)[:600]
    m = _AR.match(cluster.ar_repo or "")
    if m:
        location, project, repo = m.groups()
        try:
            check.images = "found" if clients.gcp.artifact_repo_exists(project, location, repo) else "missing"
        except Exception as exc:
            log.info("cluster %s: image store %s not checked: %s", cluster.name, cluster.ar_repo, exc)
            check.images_error = str(exc)[:600]
    return check

def check_cluster_access(access: str) -> str:
    """The access mode as the DB takes it, or ValueError naming the choices."""
    if access not in CLUSTER_ACCESS:
        raise ValueError(f"access must be one of {', '.join(CLUSTER_ACCESS)}, not {access!r}")
    return access


def set_cluster_access(session: Session, cluster: Cluster, access: str, gcp: GCPClient | None = None) -> Cluster:
    """Change how a registered cluster is reached. Probed first like a
    registration (an unreachable private endpoint is refused here, not found
    at the next deploy); generated workflows follow at each app's next
    provision, since the access mode is rendered into them."""
    access = check_cluster_access(access)
    if gcp is not None:
        gcp.get_gke_credentials(cluster.gcp_project, cluster.location, cluster.gke_cluster, access)
    cluster.access = access
    session.commit()
    log.info("cluster %s: access %s", cluster.name, access)
    return cluster


def connect_app(
    session: Session,
    *,
    name: str,
    repo_full_name: str,
    workload_class: str,
    env_map: dict[str, tuple[int, str]],
    installation_id: int = 0,
) -> App:
    """Create the App and its Environment rows.

    env_map maps an env name to (cluster_id, namespace), e.g.
    {"dev": (1, "clips"), "qa": (2, "clips"), "prod": (3, "clips")}.
    Insertion order is preserved as the promotion order's tiebreak.
    """
    if not env_map:
        raise ValueError("connect_app needs at least one environment")
    app = App(
        name=name,
        repo_full_name=repo_full_name,
        installation_id=installation_id,
        workload_class=workload_class,
    )
    session.add(app)
    session.commit()
    for env_name, (cluster_id, namespace) in env_map.items():
        session.add(
            Environment(app_id=app.id, name=env_name, cluster_id=cluster_id, namespace=namespace)
        )
    session.commit()
    log.info("connected app %s (%s) across %s", name, repo_full_name, list(env_map))
    return app


_COMMIT = re.compile(r"[0-9a-f]{7,40}")


def version_words(image: str) -> str:
    """An image reference as a person names it: its version (`v0.3.104`), the
    commit it was built from, or, with neither, the start of its digest."""
    _, tag, digest = split_image_ref(image or "")
    if tag and version_key(tag) is not None:
        return tag
    if tag and _COMMIT.fullmatch(tag):
        return f"built from commit {tag[:7]}"
    if tag:
        return tag
    if digest:
        return f"image {digest.removeprefix('sha256:')[:12]}"
    return image or ""


def _no_app(app_id: int) -> ValueError:
    return ValueError(f"There's no app {app_id} in Gojira.")


def _not_set_up(app: App, cannot: str) -> ValueError:
    """The refusal for an action that needs a finished setup, saying where
    the setup stands in the words the pages use."""
    where = {
        "failed": "its setup failed",
        "awaiting_pr": "it's waiting for you to merge its setup pull request",
    }.get(str(app.status), "it's still being set up")
    return ValueError(f"{app.name} isn't fully set up yet ({where}), so {cannot}. Finish its setup first.")


def validate_contract(text: str) -> dict:
    """The needs a contract declares, or a ValueError naming what is wrong.
    An app without a repository is deployed from a published image, so the
    contract must name one (issue #198)."""
    if not text.strip():
        raise ValueError("The settings are empty.")
    needs = read_app_needs(text)
    if not needs.get("published_image"):
        raise ValueError("The settings need an `image:` line naming the published image to run "
                         "(`image: <registry>/<path>:<tag>`).")
    klass = read_app_class(text)
    if klass and klass not in WORKLOAD_CLASSES:
        raise ValueError(f'"{klass}" isn\'t a kind of app Gojira knows. Use one of: {", ".join(WORKLOAD_CLASSES)}.')
    return needs


def connect_image_app(
    session: Session,
    *,
    name: str,
    contract: str,
    workload_class: str,
    env_map: dict[str, tuple[int, str]],
    base_files: dict[str, str] | None = None,
) -> App:
    """An app with no repository (issue #198): the contract is stored on the
    App and Gojira deploys it itself. The contract's own `class:` wins over
    the caller's word, as it does for a repository's gojira.yaml. `base_files`
    are what a repository would keep in k8s/base beside the render."""
    if not env_map:
        raise ValueError("connect_image_app needs at least one environment")
    validate_contract(contract)
    if base_files:
        check_base_files(base_files)
    klass = read_app_class(contract) or workload_class
    if klass not in WORKLOAD_CLASSES:
        raise ValueError(f'"{klass}" isn\'t a kind of app Gojira knows. Use one of: {", ".join(WORKLOAD_CLASSES)}.')
    app = App(name=name, repo_full_name=None, installation_id=0, workload_class=klass, contract=contract,
              base_files_json=json.dumps(base_files, sort_keys=True) if base_files else None)
    session.add(app)
    session.commit()
    for env_name, (cluster_id, namespace) in env_map.items():
        session.add(Environment(app_id=app.id, name=env_name, cluster_id=cluster_id, namespace=namespace))
    session.commit()
    log.info("connected app %s from a contract across %s", name, list(env_map))
    return app


def set_contract(session: Session, app_id: int, contract: str, base_files: dict[str, str] | None = None) -> App:
    """A new contract for an app deployed from one: stored, then the next
    provision renders and applies it. `base_files` given replaces the app's
    k8s/base files ({} removes them); None keeps them. Refused for an app
    with a repository, whose gojira.yaml is the contract."""
    app = session.get(App, app_id)
    if app is None:
        raise _no_app(app_id)
    if app.has_repo:
        raise ValueError(f"{app.name}'s settings live in {app.repo_full_name} (gojira.yaml); change them there.")
    validate_contract(contract)
    if base_files is not None:
        check_base_files(base_files)
        app.base_files_json = json.dumps(base_files, sort_keys=True) if base_files else None
    app.contract = contract
    klass = read_app_class(contract)
    if klass:
        app.workload_class = klass
    session.add(Event(app_id=app.id, type="app.contract_changed",
                      payload_json=json.dumps({"contract_fingerprint": contract_fingerprint(contract)})))
    session.commit()
    return app


def run_provision(
    session: Session, app: App, clients: ProvisionClients, config: Config | None = None
) -> None:
    """Synchronous provision: drive provision_app with a fresh working tree."""
    config = config or Config()
    workdir = Path(tempfile.mkdtemp(prefix=f"gojira-{app.name}-"))
    provision_app(
        session,
        app,
        gcp=clients.gcp,
        github=clients.github,
        kubectl_for=clients.kubectl_for,
        config=config,
        workdir=workdir,
    )


# One provision per app at a time. A press while one runs asks for one more
# run after it, so the newest settings are what lands: two at once applied the
# same objects together and one failed with AlreadyExists (a contract PUT a few
# seconds after its POST, the trial of 2026-12-17).
_PROVISIONS_LOCK = threading.Lock()
# Keyed by (database, app id): one per app in a running Gojira; tests open many.
_PROVISIONS: dict[tuple[object, int], threading.Thread] = {}  # -> the thread running it
_PROVISION_AGAIN: set[tuple[object, int]] = set()            # pressed again while running


def start_provision(
    session_factory: sessionmaker[Session],
    app_id: int,
    clients: ProvisionClients | None = None,
    config: Config | None = None,
) -> threading.Thread:
    """Kick provisioning in a daemon thread with its own session. Returns the
    thread (tests can join it); while one already runs for this app, that
    thread, which then runs once more when it is done. Failures are logged;
    status lands in the ledger."""
    clients = clients or ProvisionClients.real()
    key = (session_factory, app_id)

    def worker():
        while True:
            with session_factory() as s:
                app = s.get(App, app_id)
                try:
                    run_provision(s, app, clients, config)
                except Exception:
                    log.exception("provision thread failed for app %s", app_id)
            with _PROVISIONS_LOCK:
                if key not in _PROVISION_AGAIN:
                    _PROVISIONS.pop(key, None)
                    return
                _PROVISION_AGAIN.discard(key)
            log.info("provisioning app %s again: its settings changed while it ran", app_id)

    with _PROVISIONS_LOCK:
        running = _PROVISIONS.get(key)
        if running is not None:
            _PROVISION_AGAIN.add(key)
            log.info("app %s is provisioning; it runs once more when done", app_id)
            return running
        t = threading.Thread(target=worker, name=f"provision-{app_id}", daemon=True)
        _PROVISIONS[key] = t
        t.start()
    return t


# --- drift detection ---------------------------------------------------------


def _scan_app(session: Session, app: App, clients: ProvisionClients) -> None:
    """Scan every environment of one app. Per-env failures are logged, not fatal
    — one unreachable repo or cluster can't halt the rest. Each env gets a fresh
    working tree, removed when done."""
    if not app.has_repo:
        # Gojira is the source of truth for an app deployed from a contract:
        # a Converge press is its drift answer (issue #198, increment 3).
        log.debug("drift scan skipped for %s: no repository", app.name)
        return
    for env in app.environments:
        workdir = Path(tempfile.mkdtemp(prefix=f"gojira-drift-{app.name}-{env.name}-"))
        try:
            kubectl = clients.kubectl_for(env.cluster)
            drift_scan.scan_env(session, app, env, clients.github, kubectl, workdir)
        except Exception:
            log.exception("drift scan failed for %s/%s", app.name, env.name)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def scan_all_apps(session: Session, clients: ProvisionClients, config: Config | None = None) -> None:
    """One drift sweep over every active app/env (the scheduler's unit of work)."""
    apps = session.scalars(select(App).where(App.status == AppStatus.ACTIVE)).all()
    for app in apps:
        _scan_app(session, app, clients)


def scan_app_drift(session: Session, app_id: int, clients: ProvisionClients) -> None:
    """Scan one app on demand (the UI's 'scan now' button). No-op unless active."""
    app = session.get(App, app_id)
    if app is None or app.status != AppStatus.ACTIVE:
        return
    _scan_app(session, app, clients)


def start_drift_scanner(
    session_factory: sessionmaker[Session],
    clients: ProvisionClients | None = None,
    config: Config | None = None,
) -> tuple[threading.Thread, threading.Event]:
    """Run drift sweeps on an interval in a daemon thread.

    Returns (thread, stop_event); set the event to end the loop cleanly. The
    first sweep runs immediately, then every `config.drift.interval_seconds`.
    """
    config = config or Config()
    clients = clients or ProvisionClients.real(config, session_factory)
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                with session_factory() as s:
                    scan_all_apps(s, clients, config)
            except Exception:
                log.exception("drift sweep crashed")
            stop.wait(config.drift.interval_seconds)

    t = threading.Thread(target=loop, name="drift-scanner", daemon=True)
    t.start()
    return t, stop


# --- read models for the UI --------------------------------------------------


@dataclass
class StepView:
    name: str
    scope: str  # the "@<scope>" suffix, or "" for unscoped per-app steps
    status: str
    resource_ref: str | None
    error: str | None


@dataclass
class DriftView:
    """One environment's drift state for the app page."""

    environment: str
    status: str
    pr_url: str | None
    fields: list[tuple[str, str, str]]  # (path, git/desired, cluster/live)


@dataclass
class AppStatusView:
    app: App
    environments: list[Environment]
    steps: list[StepView]
    events: list[Event]
    terminal: bool
    counts: dict[str, int] = field(default_factory=dict)
    drift: list[DriftView] = field(default_factory=list)
    sizing: list["SizingView"] = field(default_factory=list)
    # The live rollback, if one is in effect as far as Gojira can see: the
    # most recent app.rolled_back payload, unless a redeploy or revert PR
    # superseded it. Pushes are invisible without the webhook, so the banner
    # this feeds must say "a later push re-advances" rather than claim truth.
    rollback: dict | None = None
    # The image upgrades Gojira itself applied (issue #178), newest first: the
    # app page's history for an app deployed from `image:`, each one press
    # away from being the running image again.
    upgrades: list[dict] = field(default_factory=list)
    # The press the page still waits on (the thread `start_upgrade` runs),
    # or None once an upgrade event settled it; see `upgrade_in_flight`.
    upgrade_in_flight: dict | None = None
    # The newest settled upgrade event of any kind, for the Running card to
    # say what the last press came to once it stops polling.
    upgrade_settled: dict | None = None


def _drift_views(session: Session, app_id: int) -> list[DriftView]:
    rows = session.scalars(
        select(DriftFinding)
        .where(DriftFinding.app_id == app_id)
        .order_by(DriftFinding.environment)
    )
    views: list[DriftView] = []
    for r in rows:
        fields: list[tuple[str, str, str]] = []
        for d in json.loads(r.diff_json) if r.diff_json else []:
            for f in d["fields"]:
                label = f"{d['name']}.{f['path']}"
                fields.append((label, _fmt(f["desired"]), _fmt(f["live"])))
        views.append(DriftView(r.environment, str(r.status), r.pr_url, fields))
    return views


def _fmt(v) -> str:
    return "absent" if v is None else str(v)


@dataclass
class SizingView:
    """One environment's usage evidence + live recommendation for the app page."""

    environment: str
    reported_at: str                        # latest profile timestamp, iso-ish
    usage: list[tuple[str, str, str, str, str]]  # (resource, request, p95, p99, limit)
    rec_status: str | None                  # open | pr_opened | ... | None = no rec
    proposed: list[tuple[str, str, str]]    # (resource, request -> , limit ->)
    justification: str | None
    pr_url: str | None


def _sizing_views(session: Session, app_id: int) -> list[SizingView]:
    from gojira.models import RecommendationKind, SizingRecommendation, UsageProfileRow

    envs = session.scalars(
        select(UsageProfileRow.environment)
        .where(UsageProfileRow.app_id == app_id)
        .distinct()
    ).all()
    views: list[SizingView] = []
    for env in sorted(envs):
        latest = session.scalar(
            select(UsageProfileRow)
            .where(UsageProfileRow.app_id == app_id, UsageProfileRow.environment == env)
            .order_by(UsageProfileRow.reported_at.desc())
            .limit(1)
        )
        if latest is None:
            continue
        usage = []
        for resource, blob in (("cpu", latest.cpu_json), ("memory", latest.memory_json)):
            u = json.loads(blob)
            usage.append((resource, u["request"], u["p95"], u["p99"], u["limit"]))
        rec = session.scalar(
            select(SizingRecommendation).where(
                SizingRecommendation.app_id == app_id,
                SizingRecommendation.environment == env,
                SizingRecommendation.kind == RecommendationKind.OVERRIDE,
            )
        )
        proposed = []
        if rec is not None:
            cur = json.loads(rec.current_json)
            for resource, p in sorted(json.loads(rec.proposed_json).items()):
                c = cur.get(resource, {})
                proposed.append((
                    resource,
                    f"{c.get('request', '?')} → {p['request']}",
                    f"{c.get('limit', '?')} → {p['limit']}",
                ))
        views.append(SizingView(
            environment=env,
            reported_at=str(latest.reported_at),
            usage=usage,
            rec_status=str(rec.status) if rec else None,
            proposed=proposed,
            justification=rec.justification if rec else None,
            pr_url=rec.pr_url if rec else None,
        ))
    return views


def list_repos(github: GitHubClient, limit: int = 200) -> list[str]:
    """The operator's GitHub repos for the connect picker; [] if gh is unhappy."""
    try:
        return github.list_repos(limit)
    except Exception as exc:
        log.warning("failed to list repos: %s", exc)
        return []


def app_by_repo(session: Session, repo_full_name: str) -> App | None:
    return session.scalar(select(App).where(App.repo_full_name == repo_full_name))


def delete_app(
    session: Session,
    app_id: int,
    kubectl_for: Callable[[Cluster], KubectlClient],
    gcp: GCPClient,
    delete_namespaces: bool = True,
    teardown_identity: bool = True,
) -> dict | None:
    """Tear an app down: namespaces, per-project identity, images, then every
    ledger table, then the app row itself. None if the app is gone.

    Per-project identity (deploy GSA, its project IAM bindings, and its
    pushed images) is removed too by default — the same real-gate names
    provisioning used to create them (DEPLOY_ROLES, Names.for_project,
    distinct_projects), so teardown addresses exactly what provisioning
    built. It also mirrors GrantPromoteSourceReader's own pair-derivation
    (promotion_plan, PROMOTE_READER_ROLE) to remove the cross-project reader
    binding a copy-target env's GSA holds on its source env's project — a
    pair the per-project loop can't reach on its own, since it lives under a
    different project x member combination. Every GCP call is best-effort: a
    failure is appended to identity["failures"] and teardown continues, so a
    stuck binding or an already-gone resource never blocks the DB cleanup.

    Two flags temper that default:

    - teardown_identity=False skips the identity loop entirely (bindings,
      GSA, images, promote-reader removal) — the disconnect-only mode the
      delete+reconnect flow relies on to keep cloud identity alive across a
      UI-side delete. The identity sub-dict in the summary is still present,
      just zeroed/False, so callers get a stable shape either way.
    - teardown_identity=True with delete_namespaces=False still tears down
      bindings/GSA/promote-reader, but skips delete_app_images: kept
      namespaces mean the workloads are still running, and deleting every
      digest they run from just delays their death until the next
      reschedule ImagePullBackOffs. The skip (and why) is recorded in
      identity["images_skipped"].
    """
    app = session.get(App, app_id)
    if app is None:
        return None

    namespaces_deleted: list[str] = []
    namespace_failures: list[dict] = []
    if delete_namespaces:
        for env in app.environments:
            try:
                kubectl_for(env.cluster).delete_namespace(env.namespace)
                namespaces_deleted.append(env.namespace)
            except Exception as exc:  # cluster unreachable etc — don't block the delete
                log.warning(
                    "could not delete ns %s on %s: %s", env.namespace, env.cluster.name, exc
                )
                namespace_failures.append({"namespace": env.namespace, "reason": str(exc)})

    bindings_removed = 0
    gsa_deleted = False
    images_deleted = 0
    images_skipped: str | None = None
    failures: list[str] = []
    if teardown_identity:
        if not delete_namespaces:
            images_skipped = "namespaces kept, images left for running pods"
        for scope in distinct_projects(app.environments):
            names = Names.for_project(app, scope.project, scope.ar_repo)
            # An app without a repository never had a CI identity (issue #198):
            # only its copied images are in the registry to remove.
            for role in (DEPLOY_ROLES if app.has_repo else ()):
                try:
                    if gcp.remove_project_binding(scope.project, names.gsa_member, role):
                        bindings_removed += 1
                except Exception as exc:
                    log.warning(
                        "could not remove binding %s for app %s on %s: %s",
                        role, app.name, scope.project, exc,
                    )
                    failures.append(str(exc))
            try:
                if app.has_repo and gcp.delete_service_account(scope.project, names.gsa_email):
                    gsa_deleted = True
            except Exception as exc:
                log.warning(
                    "could not delete GSA %s for app %s on %s: %s",
                    names.gsa_email, app.name, scope.project, exc,
                )
                failures.append(str(exc))
            if delete_namespaces:
                try:
                    images_deleted += gcp.delete_app_images(scope.ar_repo, app.name)
                except Exception as exc:
                    images_deleted += int(getattr(exc, "deleted", 0))   # the ones that did go, before the refusal
                    log.warning(
                        "could not delete images for app %s on %s: %s",
                        app.name, scope.project, exc,
                    )
                    failures.append(str(exc))

        # The pod's identity (EnsureRunIdentity / GrantRunRoles /
        # BindRunWorkloadIdentity), from the record those steps left: roles
        # and WI bindings go; the GSA goes only if Gojira made it.
        ident = json.loads(app.run_identity_json or "{}")
        for project, gsa, member in ident.get("bindings", []):
            try:
                if gcp.remove_sa_binding(project, gsa, member, "roles/iam.workloadIdentityUser"):
                    bindings_removed += 1
            except Exception as exc:
                log.warning("could not remove WI binding %s on %s: %s", member, gsa, exc)
                failures.append(str(exc))
        for project, gsa in ident.get("gsa_by_project", {}).items():
            for role in ident.get("roles", []):
                try:
                    if gcp.remove_project_binding(project, f"serviceAccount:{gsa}", role):
                        bindings_removed += 1
                except Exception as exc:
                    log.warning("could not remove %s for %s on %s: %s", role, gsa, project, exc)
                    failures.append(str(exc))
            if not ident.get("adopted"):
                try:
                    gcp.delete_service_account(project, gsa)
                except Exception as exc:
                    log.warning("could not delete run GSA %s on %s: %s", gsa, project, exc)
                    failures.append(str(exc))

        # BindClusterRoles: Gojira's ClusterRoleBindings on each environment's
        # cluster, by name from the record. The ClusterRole stays: it is the
        # operator's.
        envs_by_name = {e.name: e for e in app.environments}
        for env_name, binding in ident.get("cluster_bindings", []):
            bound = envs_by_name.get(env_name)
            if bound is None:
                continue
            try:
                kubectl_for(bound.cluster).delete_cluster_role_binding(binding)
                bindings_removed += 1
            except Exception as exc:
                log.warning("could not delete ClusterRoleBinding %s on %s: %s", binding, bound.cluster.name, exc)
                failures.append(str(exc))

        # GrantPromoteSourceReader (steps.py) grants a cross-project reader binding
        # on the SOURCE env's project for the copy-TARGET env's GSA — a pair the
        # per-project loop above can't reach (different member x project than its
        # own DEPLOY_ROLES bindings). Mirror the grant's own pair-derivation so
        # teardown addresses exactly what provisioning built.
        plan = promotion_plan(app.environments)
        for env in app.environments:
            source = plan[env.id].copy_from
            if source is None or source.cluster.gcp_project == env.cluster.gcp_project:
                continue
            names = Names.for_project(app, env.cluster.gcp_project, env.cluster.ar_repo)
            try:
                if gcp.remove_project_binding(
                    source.cluster.gcp_project, names.gsa_member, PROMOTE_READER_ROLE
                ):
                    bindings_removed += 1
            except Exception as exc:
                log.warning(
                    "could not remove promote-reader binding for app %s on %s: %s",
                    app.name, source.cluster.gcp_project, exc,
                )
                failures.append(str(exc))

    name = app.name
    session.execute(delete(ProvisionStep).where(ProvisionStep.app_id == app_id))
    session.execute(delete(Event).where(Event.app_id == app_id))
    session.execute(delete(DriftFinding).where(DriftFinding.app_id == app_id))
    # Recommendations before the profiles they point at: Postgres enforces the
    # reference, and refuses a profile that a recommendation still names.
    session.execute(delete(SizingRecommendation).where(SizingRecommendation.app_id == app_id))
    session.execute(delete(UsageProfileRow).where(UsageProfileRow.app_id == app_id))
    session.delete(app)  # environments cascade via App.environments delete-orphan
    session.commit()
    log.info(
        "deleted app %s (namespaces removed=%s, identity torn down=%s)",
        name, delete_namespaces, teardown_identity,
    )
    return {
        "app": name,
        "namespaces_deleted": namespaces_deleted,
        "namespace_failures": namespace_failures,
        "identity": {
            "bindings_removed": bindings_removed,
            "gsa_deleted": gsa_deleted,
            "images_deleted": images_deleted,
            "images_skipped": images_skipped,
            "failures": failures,
        },
        "rows_deleted": True,
    }


def activate_app(session: Session, app: App) -> bool:
    """Flip an awaiting-PR app to active and log the event. Idempotent: returns
    False without changing anything if the app isn't awaiting its setup PR.

    Shared by the sync poll (sync_app) and the pull_request webhook, so both
    paths converge on one state transition.
    """
    if app.status != AppStatus.AWAITING_PR:
        return False
    app.status = AppStatus.ACTIVE
    # The URL is merged history now. The provisioner recomputes status from
    # setup_pr_url after every run, so retaining it would drag the app back
    # to awaiting_pr on the next provision even with nothing left to merge.
    app.setup_pr_url = None
    session.add(Event(app_id=app.id, type="app.activated"))
    session.commit()
    log.info("app %s activated (setup PR merged)", app.name)
    return True


def sync_app(session: Session, app_id: int, github: GitHubClient) -> bool:
    """Advance an awaiting-PR app to active if its setup PR has merged.

    A pull, not a push: the manual fallback for when the webhook isn't wired
    (local single-tenant runs). Returns True if the status changed.
    """
    app = session.get(App, app_id)
    if app is None or app.status != AppStatus.AWAITING_PR:
        return False
    if not github.setup_pr_merged(app.repo_full_name):
        return False
    return activate_app(session, app)


def deploy_history(
    session: Session, app_id: int, github: GitHubClient, limit: int = 10
) -> list[dict]:
    """The app's successful CI deploys, newest first — the rollback picker.

    CI deploys the first environment; promote runs (later envs) are a
    follow-up surface."""
    app = session.get(App, app_id)
    if app is None:
        raise _no_app(app_id)
    if not app.has_repo:
        return []  # its history is the receipts on the page (app.deployed, app.upgraded)
    branch = github.default_branch(app.repo_full_name)
    return github.deploy_history(app.repo_full_name, CI_WORKFLOW, branch, limit=limit)


_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def rollback_app(
    session: Session,
    app_id: int,
    sha: str,
    actor: str,
    clients: ProvisionClients,
    render=None,
) -> str:
    """Re-apply the manifests of a previously deployed commit — no rebuild.

    Digest-pinned deploys make every past green run a receipt: check the
    commit out, point its overlay at the digest the registry holds for its
    tag (the git copy deliberately says `newTag: latest` — CI pins in its
    own workspace, so we pin in ours), build, apply to the env's cluster.

    Git does NOT move: main still points at the newer commit, so the next
    drift scan will honestly show the cluster behind git, and the next push
    or Redeploy re-advances it. Rollback is the fast lever for a bad deploy;
    the durable fix is a revert PR — the returned message says so.

    First environment only (the one CI deploys); rolling back promote envs
    is a follow-up.
    """
    render = render or kustomize_build
    app = session.get(App, app_id)
    if app is None:
        raise _no_app(app_id)
    _needs_repo(app, "there's no commit to go back to", "To go back, use History on its page.")
    if app.status != AppStatus.ACTIVE:
        raise _not_set_up(app, "there's no earlier deploy to go back to")
    if not _FULL_SHA.fullmatch(sha):
        raise ValueError(f"{sha!r} isn't a full commit id (40 characters).")
    env = app.environments[0]
    image = f"{env.cluster.ar_repo}/{app.name}"
    tag = sha[:12]
    digest = clients.gcp.image_digest(image, tag)
    if digest is None:
        raise ValueError(
            f"Commit {tag[:7]} was never built here, so there's nothing to go back to."
        )

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp) / "repo"
        clients.github.clone(app.repo_full_name, workdir)
        clients.github.checkout_sha(workdir, sha)
        overlay = workdir / "k8s" / "overlays" / env.name
        kust_path = overlay / "kustomization.yaml"
        if not kust_path.is_file():
            raise ValueError(f"Commit {tag[:7]} has no settings for {env.name} (k8s/overlays/{env.name}), "
                             "so it can't be deployed there.")
        # The same override CI applies at deploy time. Comments in the
        # workspace copy don't survive the round-trip; the file in git does.
        kust = yaml.safe_load(kust_path.read_text()) or {}
        kust["images"] = [{"name": "gojira-app", "newName": image, "newTag": tag, "digest": digest}]
        kust_path.write_text(yaml.safe_dump(kust, sort_keys=False))
        docs = render(overlay)
        if not docs:
            raise ValueError(f"Commit {tag[:7]} describes nothing to run, so Gojira didn't deploy it.")
        clients.kubectl_for(env.cluster).apply(yaml.safe_dump_all(docs, sort_keys=False))

    session.add(Event(app_id=app.id, type="app.rolled_back", payload_json=json.dumps({
        "environment": env.name, "sha": sha,
        "image": f"{image}:{tag}@{digest}", "actor": actor,
    })))
    session.commit()
    log.info("rollback applied for %s (%s -> %s) by %s", app.name, env.name, tag, actor or "?")
    return (
        f"{env.name} is back on commit {tag[:7]}. The repository still has the newer commits, so the next "
        "push brings them back; to keep this version, open the pull request offered on the page."
    )


# --- image upgrades (issue #178) ---------------------------------------------

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_LINE = re.compile(r"^(image:[ \t]*)(\S+)(.*)$", re.M)
# What GitHub says when a branch's rules turn a push away (protected branch,
# rulesets); anything else is a failure, not a refusal.
_PUSH_REFUSED = re.compile(r"protected branch|GH006|GH013|rule violations|not allowed to push", re.I)
ROLLOUT_TIMEOUT_SECONDS = 600


def parse_image_ref(ref: str) -> tuple[str, str, str]:
    """`(repository, tag, digest)` of a full image reference. The digest is
    required: an upgrade names exactly the bytes it deploys."""
    ref = ref.strip()
    left, sep, digest = ref.partition("@")
    if not sep or not _DIGEST.fullmatch(digest):
        raise ValueError(
            f"{ref or '(nothing)'} isn't a full image reference. Use the form "
            "registry/path:tag@sha256:… so Gojira deploys exactly that image."
        )
    repo, _, tag = left.rpartition(":")
    if not repo or "/" in tag:
        repo, tag = left, ""
    if not repo or " " in repo:
        raise ValueError(f"{ref} isn't an image reference.")
    return repo, tag, digest


def image_repository(ref: str) -> str:
    """The repository part of any image reference, with tag and digest off."""
    left = ref.strip().split("@", 1)[0]
    repo, _, tag = left.rpartition(":")
    return left if not repo or "/" in tag else repo


def _rewrite_image_line(contract: str, image: str, note: str = "") -> str:
    """The `image:` line with the new reference. A trailing comment is the
    previous writer's note about the previous image (the installer wrote
    `# v0.4.32, pinned by stack upgrade`), so it goes, and Gojira's own
    note stands in its place."""
    m = _IMAGE_LINE.search(contract)
    if m is None:
        raise ValueError("The settings have no `image:` line to change.")
    rest = m.group(3)
    rest = rest[: rest.index("#")].rstrip() if "#" in rest else rest.rstrip()
    rest = f"{rest}   # {note}" if note else rest
    return contract[: m.start()] + f"{m.group(1)}{image}{rest}" + contract[m.end():]


def _contract_text(app: App, github: GitHubClient) -> str:
    """The app's contract: its stored text for an app without a repository,
    else gojira.yaml at the repository's default branch."""
    if not app.has_repo:
        return app.contract or ""
    return github.read_file(app.repo_full_name, "gojira.yaml") or ""


@dataclass
class UpgradePlan:
    """What a press was checked to mean, before anything is copied: the app,
    the reference as Gojira will write it, and what the contract names now.
    `upgrade_plan` raises every refusal a press can get in under a second;
    `upgrade_image` runs the rest, which takes as long as the roll."""

    app: App
    image: str
    repo: str
    tag: str
    digest: str
    current: str
    releases: str
    target_repo: str


def upgrade_plan(
    session: Session,
    app_id: int,
    image: str,
    clients: ProvisionClients,
    backup: str | None = None,
) -> UpgradePlan:
    app = session.get(App, app_id)
    if app is None:
        raise _no_app(app_id)
    if app.status != AppStatus.ACTIVE:
        raise _not_set_up(app, "it can't be upgraded")
    repo, tag, digest = parse_image_ref(image)
    image = f"{repo}:{tag}@{digest}" if tag else f"{repo}@{digest}"
    contract = _contract_text(app, clients.github)
    needs = read_app_needs(contract) if contract.strip() else {}
    current = needs.get("published_image", "")
    if not current:
        raise ValueError(
            f"{app.name} is built from {app.repo_full_name}, so there's nothing to pick here: "
            "every push to its default branch deploys a new version."
        )
    if image_repository(current) != repo:
        raise ValueError(
            f"That's a different image. {app.name} runs {image_repository(current)}; an upgrade must be "
            f"a new version of that same image, not {repo}."
        )
    mount = needs.get("data_mount")
    if mount is not None and backup == "":
        raise ValueError(
            f"{app.name} keeps its data on a disk ({mount.pvc}). Say whether you took a backup before "
            "upgrading (the API takes backup: taken or none)."
        )
    env = app.environments[0]
    target_repo = f"{env.cluster.ar_repo}/{app.name}"
    tag = tag or digest[7:19]
    releases = needs.get("releases", "")
    return UpgradePlan(app=app, image=image, repo=repo, tag=tag, digest=digest, current=current,
                       releases=releases, target_repo=target_repo)


def upgrade_image(
    session: Session,
    app_id: int,
    image: str,
    actor: str,
    clients: ProvisionClients,
    config: Config,
    render=None,
    backup: str | None = None,
) -> str:
    """One call upgrades an app deployed from `image:` (issue #178): copy the
    published image into the install's registry, write the new pin into the
    deploy repo as Gojira, apply the rendered overlay with the digest pinned,
    wait for the roll, and record who asked. The repo stays the git record of
    what runs; no pull request, no Actions run, no pin for a person to commit
    afterwards.

    Only a new tag or digest of the image the contract already names: images
    are built on release and an install copies, so the API never takes a
    different image for an app. A repository whose rules refuse Gojira's
    push gets a pull request instead and the app waits in awaiting_pr; the
    cluster is left as it was, and that pull request's merge deploys as
    today. Rollback is this same call with the previous reference.

    With `releases:` in the contract (issue #182) the reference may name a
    tag the contract's repository does not hold yet: it is copied there from
    the releases repository first, by digest, so the page's picker needs
    nothing mirrored by hand. `backup` is the answer to the page's question
    for an app that keeps state ("taken" or "none", recorded in the receipt);
    None means nobody was asked, and an app with a data mount refuses that
    from the page while the API, whose caller has its own gate, passes.
    """
    render = render or kustomize_build
    plan = upgrade_plan(session, app_id, image, clients, backup)
    app, image, repo, tag, digest = plan.app, plan.image, plan.repo, plan.tag, plan.digest
    current, releases, target_repo = plan.current, plan.releases, plan.target_repo
    env = app.environments[0]
    if releases and clients.gcp.image_digest(repo, tag) != digest:
        # The picker names a release the contract's repository has not seen:
        # bring it there first, by digest, from where releases are published.
        clients.gcp.copy_image(f"{releases}@{digest}", f"{repo}:{tag}")
        got = clients.gcp.image_digest(repo, tag)
        if got != digest:
            raise ValueError(
                f"Gojira copied {tag} from {releases}, but the copy isn't the image the release published "
                f"({got or 'nothing'}, not {digest}), so it stopped before deploying anything."
            )
    clients.gcp.copy_image(image, f"{target_repo}:{tag}")
    got = clients.gcp.image_digest(target_repo, tag)
    if got != digest:
        raise ValueError(
            f"Gojira copied {tag}, but the copy isn't the image the release published "
            f"({got or 'nothing'}, not {digest}), so it stopped before deploying anything."
        )

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp) / "repo"
        gh = clients.github
        note = f"{tag}, set on Gojira by {actor or 'the API'} ({datetime.now(UTC).date()})"
        if not app.has_repo:
            # The stored contract is the record (issue #198): the new line
            # lands there, and the render below reads it back from the
            # working tree exactly as it reads a repository's.
            app.contract = _rewrite_image_line(app.contract or "", image, note=note)
            session.commit()
            workdir.mkdir(parents=True)
            (workdir / "gojira.yaml").write_text(app.contract)
        else:
            gh.clone(app.repo_full_name, workdir)
        contract_path = workdir / "gojira.yaml"
        if app.has_repo:
            contract_path.write_text(_rewrite_image_line(contract_path.read_text(), image, note=note))
        # The provisioner's own render, so the overlays and the workflow's
        # contract stamp follow the new line exactly as a setup PR would
        # carry them; nothing here is a second generator.
        ctx = ProvisionContext(
            app=app, config=config,
            clients={"gcp": clients.gcp, "github": gh, "kubectl": clients.kubectl_for(env.cluster)},
            workdir=workdir, environments=list(app.environments),
        )
        GenerateArtifacts().apply(ctx)
        committed = False
        branch = gh.default_branch(app.repo_full_name) if app.has_repo else ""
        # The skip marker: GitHub honours it anywhere in a commit message and
        # runs no workflow for the push, so the repo's own CI never deploys
        # this pin a second time. (It is also why a commit message that merely
        # quotes the marker gets no CI run, as this change's own first commit
        # found out.)
        committed = app.has_repo and gh.commit_all(
            workdir,
            f"Upgrade {app.name} to {tag} [skip ci]\n\nPressed by {actor or 'the API'} on Gojira, which "
            "copied the image into the install's registry and applied it: nothing to build, and "
            "no run to wait for (tenishai/gojira#178).",
        )
        if committed:
            try:
                gh.push(workdir, branch)
            except GitHubError as exc:
                if not _PUSH_REFUSED.search(str(exc)):
                    raise
                head = f"gojira/upgrade-{tag}"
                gh.checkout_branch(workdir, head)
                gh.push(workdir, head)
                url = gh.existing_pr(app.repo_full_name, head) or gh.open_pr(
                    app.repo_full_name, head=head, base=branch,
                    title=f"Upgrade {app.name} to {tag}",
                    body=(f"{app.repo_full_name}'s rules refused Gojira's push to `{branch}`, so the pin "
                          f"comes as a pull request. Merging it deploys `{image}` through the "
                          f"repository's own workflow.\n\nPressed by {actor or 'the API'} on Gojira."),
                )
                app.setup_pr_url = url
                app.status = AppStatus.AWAITING_PR
                session.add(Event(app_id=app.id, type="app.upgrade_pr_opened", payload_json=json.dumps({
                    "environment": env.name, "from": current, "to": image, "actor": actor, "pr": url,
                })))
                session.commit()
                log.info("upgrade of %s to %s needs a review: %s", app.name, tag, url)
                return (f"The upgrade to {tag} is waiting in a pull request, because {app.repo_full_name} doesn't "
                        f"let Gojira push to it directly: {url}. Merge it to deploy; nothing changes until then.")
        # A contract app has no CI to put its identity on its ServiceAccount;
        # the apply carries it (an app with a repo keeps CI's annotation, which
        # the server-side apply below leaves alone).
        failure = pin_and_apply(workdir, env, target_repo, tag, digest, clients.kubectl_for(env.cluster),
                                app, render=render, timeout_seconds=ROLLOUT_TIMEOUT_SECONDS,
                                run_identity=(None if app.has_repo or ctx.spec is None
                                              else run_identity_for(app, ctx.spec, env)))
        if failure:
            if True:
                session.add(Event(app_id=app.id, type="app.upgrade_failed", payload_json=json.dumps({
                    "environment": env.name, "from": current, "to": image, "actor": actor, "error": failure,
                })))
                session.commit()
                before = version_words(current) or "the previous version"
                raise RuntimeError(
                    f"{app.name} {tag} was deployed but didn't start properly: {failure}. "
                    f"To go back, use \"Go back to {before}\" in History."
                )

    session.add(Event(app_id=app.id, type="app.upgraded", payload_json=json.dumps({
        "environment": env.name, "from": current, "to": image,
        "image": f"{target_repo}:{tag}@{digest}", "actor": actor, "committed": committed,
        **({"backup": backup} if backup else {}),
    })))
    session.commit()
    log.info("upgrade applied for %s (%s -> %s) by %s", app.name, env.name, tag, actor or "?")
    return f"{env.name} now runs {app.name} {tag}."


def open_revert_pr(
    session: Session, app_id: int, sha: str, github: GitHubClient, actor: str = ""
) -> str:
    """The durable half of rollback: a PR that moves git back to the tree the
    cluster now runs. rollback_env is the fast lever (cluster only, honest
    message); this makes it stick through review. Merging rebuilds the old
    tree through the normal pipeline — a fresh image of the old code.

    Idempotent per target: the branch name is derived from the sha, so a
    second click finds the open PR instead of stacking a twin. If git already
    matches the target tree (rolled back to the current tip), says so instead
    of opening an empty PR.
    """
    app = session.get(App, app_id)
    if app is None:
        raise _no_app(app_id)
    _needs_repo(app, "there's no pull request to open", "Gojira keeps its settings itself.")
    if app.status != AppStatus.ACTIVE:
        raise _not_set_up(app, "there's nothing to undo")
    if not _FULL_SHA.fullmatch(sha):
        raise ValueError(f"{sha!r} isn't a full commit id (40 characters).")
    tag = sha[:12]
    branch = f"gojira/revert-{tag}"
    existing = github.existing_pr(app.repo_full_name, branch)
    if existing:
        return f"A pull request to keep this version is already open: {existing}"

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp) / "repo"
        github.clone(app.repo_full_name, workdir)
        base = github.default_branch(app.repo_full_name)
        github.checkout_branch(workdir, branch)
        github.restore_tree(workdir, sha)
        committed = github.commit_all(
            workdir,
            f"revert: back to {tag} — making a rollback durable\n\n"
            f"An operator rolled the running environment back to {tag} via "
            "Gojira; this PR moves git to the same tree so the next push "
            "starts from what is actually running. Merging rebuilds this "
            "tree through the normal pipeline.",
        )
        if not committed:
            return f"The repository already matches commit {tag[:7]}; nothing to undo."
        github.push(workdir, branch)
        url = github.open_pr(
            app.repo_full_name,
            branch,
            base,
            f"revert: back to {tag} (Gojira rollback made durable)",
            f"The running environment was rolled back to `{tag}`"
            + (f" by {actor}" if actor else "")
            + " via Gojira's rollback button. Git still pointed at a newer "
            "commit — merging this aligns git with the cluster, so the next "
            "push builds forward from what is actually running.\n\n"
            "🤖 Generated by Gojira",
        )
    session.add(Event(app_id=app.id, type="app.revert_pr_opened", payload_json=json.dumps({
        "sha": sha, "pr_url": url, "actor": actor,
    })))
    session.commit()
    log.info("revert PR for %s back to %s: %s (by %s)", app.name, tag, url, actor or "?")
    return f"Opened a pull request to keep this version: {url}"


def _needs_repo(app: App, verb: str, instead: str) -> None:
    """The git-side levers (CI dispatch, a revert PR, a release tag, a rollback
    to a commit) belong to an app with a repository; an app deployed from a
    contract has its image picker and Provision again (issue #198)."""
    if not app.has_repo:
        raise ValueError(f"{app.name} has no repository, so {verb}. {instead}")


def redeploy_app(session: Session, app_id: int, github: GitHubClient) -> str:
    """Re-run the app's CI deploy from the current default branch — no commit
    required. The resurrection path for a namespace whose workloads are gone
    while the contract is fine (delete-then-reconnect, a wiped namespace): CI
    is the only deploy path, so redeploy = dispatch the generated workflow.
    """
    app = session.get(App, app_id)
    if app is None:
        raise ValueError("There's no such app in Gojira.")
    _needs_repo(app, "there's nothing to deploy again from", "Run setup again to re-apply its settings.")
    branch = github.default_branch(app.repo_full_name)
    github.dispatch_workflow(app.repo_full_name, CI_WORKFLOW, branch)
    session.add(Event(app_id=app.id, type="app.redeployed"))
    session.commit()
    log.info("redeploy dispatched for %s (%s@%s)", app.name, app.repo_full_name, branch)
    return f"CI dispatched on {branch}"


def cut_release(github: GitHubClient, repo: str, version: str) -> str:
    """Tag the default branch's HEAD as version, triggering the promote workflow.

    Normalizes to a 'v*' tag (what the promote workflow listens for). Returns the
    tag actually created.
    """
    tag = version.strip()
    if not tag:
        raise ValueError("Give the release a version, like v1.2.0.")
    if not tag.startswith("v"):
        tag = f"v{tag}"
    github.create_tag(repo, tag, github.head_sha(repo))
    log.info("cut release %s for %s", tag, repo)
    return tag


NOT_DEPLOYABLE = (
    "has no Dockerfile and its gojira.yaml names no image: — Gojira needs a "
    "containerizable app at the repo root, or a contract with `image:` naming a "
    "published image to deploy"
)


def repo_can_be_deployed(github: GitHubClient, repo: str) -> bool:
    """Pre-flight: Gojira builds a repo that ships a Dockerfile, or deploys the
    published image its gojira.yaml names (`image:`, issue #108). On a transient
    gh error, don't block — let provisioning proceed."""
    from gojira.generator import read_app_needs

    try:
        if github.file_exists(repo, "Dockerfile"):
            return True
        contract = github.read_file(repo, "gojira.yaml")
        return bool(contract and read_app_needs(contract).get("published_image"))
    except Exception as exc:
        log.warning("deployability pre-flight failed for %s: %s", repo, exc)
        return True


def list_apps(session: Session) -> list[App]:
    return list(session.scalars(select(App).order_by(App.id.desc())))


def list_clusters(session: Session) -> list[Cluster]:
    return list(session.scalars(select(Cluster).order_by(Cluster.name)))


def app_status(session: Session, app_id: int) -> AppStatusView:
    """Everything the app-detail page renders: status, ledger steps, events."""
    app = session.get(App, app_id)
    if app is None:
        raise KeyError(f"app {app_id} not found")
    steps: list[StepView] = []
    counts = {"done": 0, "skipped": 0, "running": 0, "failed": 0, "pending": 0}
    rows = session.scalars(
        select(ProvisionStep).where(ProvisionStep.app_id == app_id).order_by(ProvisionStep.id)
    )
    for r in rows:
        base, _, scope = r.step_name.partition("@")
        status = str(r.status)
        steps.append(StepView(base, scope, status, r.resource_ref, r.error))
        counts[status] = counts.get(status, 0) + 1
    events = list(
        session.scalars(
            select(Event).where(Event.app_id == app_id).order_by(Event.id.desc())
        )
    )[:20]
    # app.deployed is the deploy step's receipt for an app without a
    # repository (issue #198): the same shape as an upgrade, `to` = the image.
    upgrades = [
        {**json.loads(e.payload_json or "{}"), "at": str(e.created_at)}
        if e.type == "app.upgraded" else
        {**(d := json.loads(e.payload_json or "{}")), "to": d.get("image", ""), "at": str(e.created_at)}
        for e in events if e.type in ("app.upgraded", "app.deployed")
    ]
    in_flight = upgrade_in_flight(events)
    settled = next(
        ({**json.loads(e.payload_json or "{}"), "at": str(e.created_at), "type": e.type}
         for e in events if e.type in UPGRADE_EVENTS and e.type != "app.upgrade_started"),
        None,
    )
    rollback = None
    for e in events:  # newest first — first hit decides
        if e.type in ("app.redeployed", "app.revert_pr_opened"):
            break
        if e.type == "app.rolled_back":
            rollback = json.loads(e.payload_json or "{}")
            rollback["at"] = str(e.created_at)
            break
    return AppStatusView(
        app=app,
        environments=list(app.environments),
        steps=steps,
        events=events,
        terminal=app.status in TERMINAL_STATUSES,
        counts=counts,
        drift=_drift_views(session, app_id),
        sizing=_sizing_views(session, app_id),
        rollback=rollback,
        upgrades=upgrades,
        upgrade_in_flight=in_flight,
        upgrade_settled=settled,
    )


@dataclass
class RunningView:
    """What one environment runs, read from the cluster, not the repo (issue
    #182): the first line of the app page."""

    environment: str
    image: str = ""    # the reference the workload runs, as the cluster spells it
    tag: str = ""
    digest: str = ""
    ready: int = 0
    desired: int = 0
    since: str = ""    # when this image started rolling, as the cluster says it
    ago: str = ""      # the same, in words ("3 days")
    actor: str = ""    # who pressed, when Gojira's receipt names this image
    error: str = ""    # why nothing could be read, in a sentence
    found: bool = True  # False: the cluster answered and the app is not on it


@dataclass
class ReleaseView:
    tag: str
    digest: str
    image: str         # the reference a press posts: the contract's repository at this tag
    notes_url: str = ""


@dataclass
class ReleasesView:
    """The app page's Running and Releases sections."""

    running: list[RunningView] = field(default_factory=list)
    contract_image: str = ""      # `image:` as the repo says it
    releases: str = ""            # `releases:` as the repo says it
    running_version: str = ""     # the version the running image spells, when it can be told
    newer: list[ReleaseView] = field(default_factory=list)
    latest: str = ""              # the newest release tag, running or not
    data_mount: str = ""          # the claim an app with state keeps it on: the page asks before a roll
    error: str = ""               # the releases could not be listed, and why


# split_image_ref lives in gojira.steps (the deploy step needs it too) and is
# re-exported here for selfupgrade and the web.


def _ago(ts: str, now: datetime | None = None) -> str:
    try:
        then = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ""
    now = now or datetime.now(UTC)
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = max(0, int((now - then).total_seconds()))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "moments"


def _running(app: App, env: Environment, clients: ProvisionClients, upgrades: list[dict]) -> RunningView:
    view = RunningView(environment=env.name)
    kind = "cronjob" if app.workload_class == "cron" else "deployment"
    try:
        with CLUSTER_READS:
            live = clients.kubectl_for(env.cluster).get_resource(env.namespace, kind, app.name)
    except Exception as exc:  # a cluster that does not answer is a sentence, not a 500
        view.error = f"Couldn't reach the cluster: {str(exc)[:200]}"
        return view
    if not live:
        view.error = f"Not on the cluster: nothing named {app.name} in namespace {env.namespace} on {env.cluster.name}"
        view.found = False
        return view
    spec = live.get("spec", {})
    pod = (spec.get("jobTemplate", {}).get("spec", {}).get("template", {}) if kind == "cronjob"
           else spec.get("template", {}))
    containers = pod.get("spec", {}).get("containers") or [{}]
    view.image = containers[0].get("image", "")
    _, view.tag, view.digest = split_image_ref(view.image)
    status = live.get("status", {})
    view.ready = int(status.get("readyReplicas") or 0)
    view.desired = int(spec.get("replicas", 1 if kind == "deployment" else 0) or 0)
    since = next((c.get("lastUpdateTime", "") for c in status.get("conditions", [])
                  if c.get("type") == "Progressing"), "") or live.get("metadata", {}).get("creationTimestamp", "")
    view.since, view.ago = since, _ago(since)
    for u in upgrades:  # newest first; the receipt that names these bytes
        if view.digest and (u.get("image", "").endswith(view.digest) or u.get("to", "").endswith(view.digest)):
            view.actor = u.get("actor") or ""
            break
    return view


def health(workload_class: str, running: list[RunningView]) -> tuple[str, str]:
    """How an app is doing, in a word or two, from what each environment's
    cluster said: `(words, kind)`, kind one of ok, partial, down, unknown
    (the page colours by it). A scheduled job has no pods between runs, so
    being on the cluster is all it can show."""
    if not running:
        return "No environments", "unknown"
    if any(r.error and r.found for r in running):
        return "Couldn't check", "partial"  # a problem to look at, not a quiet state
    if workload_class == "cron":
        return ("Scheduled", "ok") if all(r.found for r in running) else ("Not on the cluster", "down")
    states = []
    for r in running:
        if not r.found or (r.desired and not r.ready):
            states.append("down")
        elif r.ready >= r.desired:
            states.append("ok")
        else:
            states.append("partial")
    if all(s == "ok" for s in states):
        return "Running", "ok"
    if all(s == "down" for s in states):
        return "Not running", "down"
    if len(running) == 1:
        return f"{running[0].ready} of {running[0].desired} running", "partial"
    trouble = ", ".join(r.environment for r, s in zip(running, states, strict=True) if s != "ok")
    return f"Trouble in {trouble}", "partial"


def _notes_url(releases: str, tag: str) -> str:
    """A GitHub release page for a ghcr.io repository; nothing elsewhere."""
    if releases.startswith("ghcr.io/"):
        parts = releases.split("/")
        if len(parts) >= 3:
            return f"https://github.com/{parts[1]}/{parts[2]}/releases/tag/{tag}"
    return ""


def running_view(session: Session, app_id: int, clients: ProvisionClients) -> list[RunningView]:
    """What each environment runs, read from its cluster, with no registry
    call: the apps list asks this once per row."""
    app = session.get(App, app_id)
    if app is None:
        raise KeyError(f"app {app_id} not found")
    upgrades = app_status(session, app_id).upgrades
    return [_running(app, env, clients, upgrades) for env in app.environments]


def releases_view(session: Session, app_id: int, clients: ProvisionClients) -> ReleasesView:
    """What runs where, and what is newer (issue #182). Reads the cluster per
    environment and the `releases:` repository once; every failure is a
    sentence on the view, never an exception, since the page loads this
    after the rest has rendered."""
    app = session.get(App, app_id)
    if app is None:
        raise KeyError(f"app {app_id} not found")
    view = ReleasesView(running=running_view(session, app_id, clients))
    try:
        contract = _contract_text(app, clients.github)
        needs = read_app_needs(contract) if contract.strip() else {}
    except Exception as exc:
        view.error = f"Couldn't read the settings (gojira.yaml) from {app.repo_full_name}: {str(exc)[:200]}"
        return view
    view.contract_image = needs.get("published_image", "")
    view.releases = needs.get("releases", "")
    mount = needs.get("data_mount")
    view.data_mount = mount.pvc if mount is not None else ""
    if not view.contract_image or not view.releases:
        return view
    repo, contract_tag, _ = split_image_ref(view.contract_image)
    try:
        tags = [(t, d) for t, d in clients.gcp.list_tags(view.releases) if version_key(t) is not None]
    except Exception as exc:
        view.error = f"Couldn't check for new versions at {view.releases}: {str(exc)[:200]}"
        return view
    tags.sort(key=lambda td: version_key(td[0]) or (), reverse=True)
    if tags:
        view.latest = tags[0][0]
    # The version that runs: the contract's own tag when it is one, else the
    # release whose digest the cluster runs (an installer pinned by digest
    # alone and left the version in a comment).
    running_digests = {r.digest for r in view.running if r.digest} | {split_image_ref(view.contract_image)[2]}
    if version_key(contract_tag) is not None:
        view.running_version = contract_tag
    else:
        view.running_version = next((t for t, d in tags if d in running_digests), "")
    floor = version_key(view.running_version) if view.running_version else None
    view.newer = [
        ReleaseView(tag=t, digest=d, image=f"{repo}:{t}@{d}", notes_url=_notes_url(view.releases, t))
        for t, d in tags if floor is None or (version_key(t) or ()) > floor
    ][:10]
    return view



UPGRADE_EVENTS = ("app.upgrade_started", "app.upgraded", "app.upgrade_failed", "app.upgrade_pr_opened")
UPGRADE_SILENT_MINUTES = 20


def start_upgrade(
    session_factory: sessionmaker[Session],
    app_id: int,
    *,
    image: str,
    actor: str,
    clients: ProvisionClients,
    config: Config,
    backup: str | None = None,
) -> threading.Thread:
    """The page's press: `upgrade_plan` has already said yes, so record that
    the press happened and run `upgrade_image` in a daemon thread with its own
    session. A press outlives a front door's request timeout (the roll alone
    can take minutes), so the request returns at once and the app page's
    Running card follows the Events until one of `UPGRADE_EVENTS` settles it.
    Whatever the thread raises lands as `app.upgrade_failed` unless
    `upgrade_image` already recorded that press's failure itself."""
    with session_factory() as s:
        plan = upgrade_plan(s, app_id, image, clients, backup)
        env = plan.app.environments[0]
        s.add(Event(app_id=app_id, type="app.upgrade_started", payload_json=json.dumps({
            "environment": env.name, "from": plan.current, "to": plan.image, "actor": actor,
        })))
        s.commit()
        to = plan.image

    def worker():
        with session_factory() as s:
            try:
                upgrade_image(s, app_id, image=image, actor=actor, clients=clients, config=config, backup=backup)
            except Exception as exc:
                log.warning("upgrade thread for app %s stopped: %s", app_id, exc)
                newest = s.scalars(
                    select(Event).where(Event.app_id == app_id, Event.type.in_(UPGRADE_EVENTS))
                    .order_by(Event.id.desc())
                ).first()
                if newest is None or newest.type == "app.upgrade_started":
                    s.add(Event(app_id=app_id, type="app.upgrade_failed", payload_json=json.dumps({
                        "to": to, "actor": actor, "error": str(exc)[:500],
                    })))
                    s.commit()

    t = threading.Thread(target=worker, name=f"upgrade-{app_id}", daemon=True)
    t.start()
    return t


def upgrade_in_flight(events: list[Event]) -> dict | None:
    """The press the app page is still waiting on, from the newest upgrade
    event: the `app.upgrade_started` payload with `at` and `minutes` when
    nothing has settled it yet, else None. Events arrive newest first."""
    for e in events:
        if e.type not in UPGRADE_EVENTS:
            continue
        if e.type != "app.upgrade_started":
            return None
        started = e.created_at
        minutes = int((datetime.now(UTC) - started.replace(tzinfo=UTC)).total_seconds() // 60) if started else 0
        return {**json.loads(e.payload_json or "{}"), "at": str(started), "minutes": minutes,
                "silent": minutes >= UPGRADE_SILENT_MINUTES}
    return None

def last_upgrade(session: Session, app_id: int) -> dict | None:
    """The newest `app.upgraded` payload with its time, or None: what
    `GET /api/v1/apps/{id}` reports as the running image for an app
    deployed from `image:`."""
    e = session.scalars(
        select(Event).where(Event.app_id == app_id, Event.type == "app.upgraded")
        .order_by(Event.id.desc())
    ).first()
    if e is None:
        return None
    return {**json.loads(e.payload_json or "{}"), "at": str(e.created_at)}
