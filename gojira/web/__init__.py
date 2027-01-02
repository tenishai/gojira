"""Gojira web front door: FastAPI + Jinja2 + htmx over the service layer.

`create_app(session_factory, clients)` is a factory so tests can inject an
in-memory DB and fake clients. Provisioning runs in a background thread (see
service.start_provision); the app-detail page htmx-polls /apps/{id}/status until
the run reaches a terminal state.
"""

import json
import logging
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from gojira import __version__, models, selfupgrade, service, webhooks
from gojira.web import metrics, tracing
from gojira.config import Config, load_config
from gojira.generator import check_base_files, check_seed_files, read_app_class, seed_needs
from gojira.opinions import WORKLOAD_CLASSES
from gojira.service import ProvisionClients
from gojira.web.auth import identity_from
from gojira.sizing import agent_deploy
from gojira.sizing import profile as sizing_profile
from gojira.sizing import service as sizing_service
from gojira.web import auth, words

log = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
words.install(TEMPLATES.env)
NO_SUCH_CLUSTER = "That cluster isn't added to Gojira (it may have been removed)."

# k8s object-name charset (RFC 1123 label): these values flow unsanitized into
# Jinja2-rendered YAML and a GSA id (finding #3) — auto-merge removes the
# human-review backstop that used to catch a stray char before it got that
# far, so the API boundary has to enforce it instead.
DNS1123_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def create_app(
    session_factory: sessionmaker[Session],
    clients: ProvisionClients | None = None,
    config: Config | None = None,
) -> FastAPI:
    app = FastAPI(title="Gojira")
    metrics.install(app)
    tracing.install(app)
    app.state.session_factory = session_factory
    app.state.upgrade_threads = {}  # app id -> the thread a page press started (tests join it)
    app.state.config = config or Config()
    app.state.clients = clients or ProvisionClients.real(
        config=app.state.config, session_factory=session_factory
    )
    auth.install(app, app.state.config.auth)
    # The build this install runs — bootstrap's image tag, or the package
    # version when run by hand. One place, read by the footer and /healthz.
    app.state.version = app.state.config.version or __version__
    TEMPLATES.env.globals["gojira_version"] = app.state.version

    if app.state.config.drift.enabled:
        @app.on_event("startup")
        def _start_drift_scanner():
            _, stop = service.start_drift_scanner(
                session_factory, app.state.clients, app.state.config
            )
            app.state.drift_stop = stop
            log.info("drift scanner started (every %ss)", app.state.config.drift.interval_seconds)

        @app.on_event("shutdown")
        def _stop_drift_scanner():
            stop = getattr(app.state, "drift_stop", None)
            if stop is not None:
                stop.set()

    def get_session():
        with session_factory() as s:
            yield s

    @app.get("/healthz")
    def healthz():
        """Probe target — identity-exempt (finding #17: kubelet has no IAP).
        Carries the running version so a reader with curl learns what this
        is without kubectl."""
        return {"ok": True, "version": app.state.version}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, session: Session = Depends(get_session)):
        return TEMPLATES.TemplateResponse(
            request, "index.html", {"apps": service.list_apps(session)}
        )

    @app.get("/apps/{app_id}/row", response_class=HTMLResponse)
    def app_row(app_id: int, request: Request, session: Session = Depends(get_session)):
        # One row of the apps list with what the cluster says (its version and
        # health), loaded after the list so one slow cluster holds one row.
        a = session.get(models.App, app_id)
        if a is None:
            raise HTTPException(404)
        running = service.running_view(session, app_id, request.app.state.clients)
        return TEMPLATES.TemplateResponse(request, "_app_row.html", {
            "a": a, "running": running, "loaded": True,
            "health": service.health(a.workload_class, running)})

    @app.get("/clusters", response_class=HTMLResponse)
    def clusters(request: Request, session: Session = Depends(get_session), error: str = "", notice: str = ""):
        return TEMPLATES.TemplateResponse(
            request,
            "clusters.html",
            {
                "clusters": service.list_clusters(session),
                "agents": sizing_service.agent_tokens_by_cluster(session),
                "error": error,
                "notice": notice,
            },
        )

    @app.get("/clusters/{cluster_id}/check", response_class=HTMLResponse)
    def cluster_check(cluster_id: int, request: Request, session: Session = Depends(get_session)):
        # One cluster's Status cell: can Gojira reach it, and find its image
        # store. Loaded after the page, so one slow cluster holds one cell.
        c = session.get(models.Cluster, cluster_id)
        if c is None:
            raise HTTPException(404)
        return TEMPLATES.TemplateResponse(request, "_cluster_check.html", {
            "c": c, "check": service.check_cluster(c, request.app.state.clients)})

    @app.get("/gojira/card", response_class=HTMLResponse)
    def gojira_card(request: Request, poll: int = 0, session: Session = Depends(get_session)):
        # Gojira's own version card (issue #178): what runs here and what is
        # newest, loaded after the Clusters page so a slow registry never holds
        # it. `poll=1` is the card asking again while a press runs; once nothing
        # is in flight the browser goes to a plain /clusters (not a reload of
        # the press's URL, whose ?notice= still said "Upgrading") and the
        # footer says the new version.
        view = selfupgrade.gojira_view(session, request.app.state.config, request.app.state.clients)
        headers = {"HX-Redirect": "/clusters"} if poll and view.in_flight is None else {}
        return TEMPLATES.TemplateResponse(request, "_gojira.html", {"g": view}, headers=headers)

    @app.post("/gojira/upgrade")
    def gojira_upgrade(request: Request, version: str = Form(""), session: Session = Depends(get_session)):
        # One press moves this install to a published release; the same press
        # with the previous version is its rollback. The refusals come back at
        # once; the copy and the roll run in a thread, and the roll replaces
        # the pod that answers this request.
        try:
            plan = selfupgrade.plan(session, request.app.state.config, request.app.state.clients, version)
        except Exception as exc:
            log.warning("gojira upgrade refused: %s", exc)
            return RedirectResponse(f"/clusters?error={quote(str(exc)[:300])}", status_code=303)
        request.app.state.upgrade_threads["gojira"] = selfupgrade.start(
            request.app.state.session_factory, request.app.state.config, request.app.state.clients,
            plan, identity_from(request),
        )
        # The card says what is happening (and what to do through a port-forward).
        return RedirectResponse("/clusters", status_code=303)

    @app.post("/clusters/{cluster_id}/deploy-agent")
    def deploy_agent(cluster_id: int, request: Request, session: Session = Depends(get_session)):
        cluster = session.get(models.Cluster, cluster_id)
        if cluster is None:
            return RedirectResponse(f"/clusters?error={quote(NO_SUCH_CLUSTER)}", status_code=303)
        clients = request.app.state.clients
        try:
            msg = agent_deploy.deploy_agent(
                session,
                cluster,
                gcp=clients.gcp,
                kubectl=clients.kubectl_for(cluster),
                sizing=request.app.state.config.sizing,
            )
            log.info("%s", msg)
        except Exception as exc:
            log.warning("agent deploy to %s failed: %s", cluster.name, exc)
            msg = f"Couldn't turn on resource tracking: {exc}"
            return RedirectResponse(f"/clusters?error={quote(msg)}", status_code=303)
        return RedirectResponse("/clusters", status_code=303)

    @app.post("/clusters")
    def add_cluster(
        request: Request,
        session: Session = Depends(get_session),
        name: str = Form(...),
        gcp_project: str = Form(...),
        location: str = Form(...),
        gke_cluster: str = Form(...),
        ar_repo: str = Form(""),
        access: str = Form("dns"),
    ):
        try:
            service.register_cluster(
                session,
                name=name,
                gcp_project=gcp_project,
                location=location,
                gke_cluster=gke_cluster,
                ar_repo=ar_repo or None,
                gcp=request.app.state.clients.gcp,
                access=access,
            )
        except Exception as exc:  # connectivity check or DB error → show it
            log.warning("cluster registration failed: %s", exc)
            msg = f"Couldn't add the cluster: {exc}"
            return RedirectResponse(f"/clusters?error={quote(msg)}", status_code=303)
        return RedirectResponse("/clusters", status_code=303)

    @app.post("/clusters/{cluster_id}/access")
    def set_cluster_access(
        cluster_id: int,
        request: Request,
        session: Session = Depends(get_session),
        access: str = Form(...),
    ):
        cluster = session.get(models.Cluster, cluster_id)
        if cluster is None:
            return RedirectResponse(f"/clusters?error={quote(NO_SUCH_CLUSTER)}", status_code=303)
        try:
            service.set_cluster_access(session, cluster, access, gcp=request.app.state.clients.gcp)
        except Exception as exc:
            log.warning("cluster %s access change failed: %s", cluster.name, exc)
            msg = f"Couldn't change how Gojira reaches the cluster: {exc}"
            return RedirectResponse(f"/clusters?error={quote(msg)}", status_code=303)
        return RedirectResponse("/clusters", status_code=303)

    @app.get("/connect", response_class=HTMLResponse)
    def connect_form(request: Request, session: Session = Depends(get_session), error: str = ""):
        return TEMPLATES.TemplateResponse(
            request,
            "connect.html",
            {
                "clusters": service.list_clusters(session),
                "repos": service.list_repos(request.app.state.clients.github),
                "github": request.app.state.clients.github.available,
                "no_github": service.NO_GITHUB,
                "classes": list(WORKLOAD_CLASSES),  # canonical order: web first
                "env_names": request.app.state.config.defaults.environments,
                "error": error,
            },
        )

    @app.post("/connect")
    async def connect(request: Request, session: Session = Depends(get_session)):
        form = await request.form()

        def field(key: str) -> str:
            value = form.get(key)
            return value.strip() if isinstance(value, str) else ""

        # repo: dropdown choice, overridden by a manual entry if the operator
        # typed one; or a pasted contract, and Gojira deploys it itself (#198)
        # The page asks which source first (`source`) and hides the other's
        # fields, which may still hold what was typed before a change of mind.
        repo = field("repo_manual") or field("repo_select")
        contract = field("contract")
        source = field("source")
        if source == "repo":
            contract = ""
        elif source == "image":
            repo = ""

        def refuse(sentence: str) -> RedirectResponse:
            return RedirectResponse(f"/connect?error={quote(sentence)}", status_code=303)

        if not repo and not contract:
            return refuse("Choose a repository, or paste the settings of a published image.")
        if repo and contract:
            return refuse("Choose a repository or a published image, not both.")
        if repo and not request.app.state.clients.github.available:
            return refuse("This Gojira isn't connected to GitHub, so it can't add apps from a repository. "
                          "Paste the settings of a published image instead.")
        if repo:
            existing = service.app_by_repo(session, repo)
            if existing:  # already connected — take them to it rather than 500 on the unique constraint
                return RedirectResponse(f"/apps/{existing.id}", status_code=303)
            if not service.repo_can_be_deployed(request.app.state.clients.github, repo):
                msg = f"{repo} {service.NOT_DEPLOYABLE}"
                return RedirectResponse(f"/connect?error={msg}", status_code=303)
        name = field("name")
        if not name:
            return refuse("Give the app a name.")
        env_names = request.app.state.config.defaults.environments
        env_map: dict[str, tuple[int, str]] = {}
        for env in env_names:
            cluster_id = field(f"cluster_{env}")
            if not cluster_id:
                continue  # no cluster picked → skip this environment
            # blank namespace defaults to the app name, so a picked cluster is
            # never silently dropped just because the namespace was left empty
            namespace = field(f"namespace_{env}") or name
            env_map[env] = (int(cluster_id), namespace)
        if not env_map:
            return refuse("Choose a cluster for at least one environment.")
        if contract:
            try:
                app_obj = service.connect_image_app(
                    session, name=name, contract=contract,
                    workload_class=field("workload_class"), env_map=env_map,
                )
            except ValueError as exc:
                return RedirectResponse(f"/connect?error={quote(str(exc)[:300])}", status_code=303)
        else:
            # Resolve the App installation now so it's recorded on the app; harmless
            # 0 under the gh-CLI backend. A transient lookup failure shouldn't block.
            try:
                installation_id = request.app.state.clients.github.installation_id_for(repo)
            except Exception as exc:
                log.warning("could not resolve installation for %s: %s", repo, exc)
                installation_id = 0
            app_obj = service.connect_app(
                session,
                name=name,
                repo_full_name=repo,
                workload_class=field("workload_class"),
                env_map=env_map,
                installation_id=installation_id,
            )
        service.start_provision(
            request.app.state.session_factory,
            app_obj.id,
            clients=request.app.state.clients,
            config=request.app.state.config,
        )
        return RedirectResponse(f"/apps/{app_obj.id}", status_code=303)

    @app.get("/apps/{app_id}", response_class=HTMLResponse)
    def app_detail(
        app_id: int,
        request: Request,
        session: Session = Depends(get_session),
        error: str = "",
        notice: str = "",
        history: int = 0,
    ):
        view = service.app_status(session, app_id)
        deploys, history_error = [], ""
        if history:  # fetched only on request — a GitHub call per page view is rude
            try:
                deploys = service.deploy_history(
                    session, app_id, request.app.state.clients.github
                )
            except Exception as exc:
                log.warning("deploy history failed for app %s: %s", app_id, exc)
                history_error = "couldn't read the deploy history from GitHub"
        return TEMPLATES.TemplateResponse(
            request, "app_detail.html",
            {"v": view, "error": error, "notice": notice, "show_history": bool(history),
             "deploys": deploys, "history_error": history_error},
        )

    @app.post("/apps/{app_id}/rollback")
    def rollback(
        app_id: int,
        request: Request,
        sha: str = Form(""),
        session: Session = Depends(get_session),
    ):
        try:
            msg = service.rollback_app(
                session, app_id, sha=sha,
                actor=identity_from(request),
                clients=request.app.state.clients,
            )
        except Exception as exc:
            log.warning("rollback failed for app %s: %s", app_id, exc)
            return RedirectResponse(
                f"/apps/{app_id}?history=1&error={quote(str(exc)[:300])}", status_code=303
            )
        return RedirectResponse(
            f"/apps/{app_id}?history=1&notice={quote(msg)}", status_code=303
        )

    @app.get("/apps/{app_id}/running", response_class=HTMLResponse)
    def app_running_partial(app_id: int, request: Request, poll: int = 0, session: Session = Depends(get_session)):
        # What runs and what is newer (issue #182), loaded after the page so a
        # slow cluster or registry never holds it; every failure is a sentence.
        # `poll=1` is the card asking again while a press runs (#190): once
        # nothing is in flight the browser goes to the plain app page, so the
        # history catches up and the press's ?notice= ("Upgrading to …") is gone.
        view = service.app_status(session, app_id)
        rel = service.releases_view(session, app_id, request.app.state.clients)
        headers = {"HX-Redirect": f"/apps/{app_id}"} if poll and view.upgrade_in_flight is None else {}
        health = service.health(view.app.workload_class, rel.running)
        return TEMPLATES.TemplateResponse(request, "_running.html", {"v": view, "r": rel, "health": health},
                                          headers=headers)

    @app.post("/apps/{app_id}/image")
    def upgrade_image(
        app_id: int,
        request: Request,
        image: str = Form(""),
        backup: str = Form(""),
        session: Session = Depends(get_session),
    ):
        # The person's twin of POST /api/v1/apps/{id}/image (issue #178): one
        # press upgrades an app deployed from `image:`, and the same press
        # with the previous reference is its rollback. `backup` is the page's
        # answer for an app that keeps state; "" means it was not answered,
        # which such an app refuses (issue #182). The refusals come back at
        # once; the upgrade itself outlives a front door's request timeout
        # (#190: the first live press finished behind a load balancer's error
        # page), so it runs in a thread and the Running card follows it.
        answer = backup if backup in ("taken", "none") else ""
        try:
            plan = service.upgrade_plan(session, app_id, image, request.app.state.clients, backup=answer)
        except Exception as exc:
            log.warning("upgrade refused for app %s: %s", app_id, exc)
            return RedirectResponse(f"/apps/{app_id}?error={quote(str(exc)[:300])}", status_code=303)
        request.app.state.upgrade_threads[app_id] = service.start_upgrade(
            request.app.state.session_factory, app_id, image=plan.image, actor=identity_from(request),
            clients=request.app.state.clients, config=request.app.state.config, backup=answer,
        )
        # The Running card says what is happening.
        return RedirectResponse(f"/apps/{app_id}", status_code=303)

    @app.post("/apps/{app_id}/revert-pr")
    def revert_pr(
        app_id: int,
        request: Request,
        sha: str = Form(""),
        session: Session = Depends(get_session),
    ):
        # The durable half of rollback: git catches up to the cluster through
        # review. The rollback banner is the only caller today.
        try:
            msg = service.open_revert_pr(
                session, app_id, sha=sha,
                github=request.app.state.clients.github,
                actor=identity_from(request),
            )
        except Exception as exc:
            log.warning("revert PR failed for app %s: %s", app_id, exc)
            return RedirectResponse(
                f"/apps/{app_id}?error={quote(str(exc)[:300])}", status_code=303
            )
        return RedirectResponse(f"/apps/{app_id}?notice={quote(msg)}", status_code=303)

    @app.get("/apps/{app_id}/status", response_class=HTMLResponse)
    def app_status_partial(
        app_id: int, request: Request, session: Session = Depends(get_session)
    ):
        view = service.app_status(session, app_id)
        return TEMPLATES.TemplateResponse(request, "_status.html", {"v": view})

    @app.post("/apps/{app_id}/delete")
    def delete_app_route(
        app_id: int,
        request: Request,
        session: Session = Depends(get_session),
        delete_namespaces: str | None = Form(None),
        teardown_identity: str | None = Form(None),
    ):
        clients = request.app.state.clients
        service.delete_app(
            session,
            app_id,
            clients.kubectl_for,
            clients.gcp,
            delete_namespaces=bool(delete_namespaces),
            teardown_identity=bool(teardown_identity),
        )
        return RedirectResponse("/", status_code=303)

    @app.post("/apps/{app_id}/contract")
    async def set_contract_route(app_id: int, request: Request, session: Session = Depends(get_session)):
        form = await request.form()
        text = form.get("contract")
        try:
            service.set_contract(session, app_id, text.strip() if isinstance(text, str) else "")
        except ValueError as exc:
            return RedirectResponse(f"/apps/{app_id}?error={quote(str(exc)[:300])}", status_code=303)
        service.start_provision(
            request.app.state.session_factory, app_id,
            clients=request.app.state.clients, config=request.app.state.config,
        )
        return RedirectResponse(f"/apps/{app_id}?notice={quote('Settings saved. Gojira is applying them now.')}",
                                status_code=303)

    @app.post("/apps/{app_id}/redeploy")
    def redeploy(app_id: int, request: Request, session: Session = Depends(get_session)):
        view = service.app_status(session, app_id)
        if not view.app.has_repo:
            # No CI to dispatch: a provision renders and applies the contract (#198).
            service.start_provision(
                request.app.state.session_factory, app_id,
                clients=request.app.state.clients, config=request.app.state.config,
            )
            return RedirectResponse(f"/apps/{app_id}", status_code=303)
        try:
            service.redeploy_app(session, app_id, request.app.state.clients.github)
        except Exception as exc:
            log.warning("redeploy failed for app %s: %s", app_id, exc)
            msg = quote(f"Couldn't deploy again: {str(exc)[:300]}")
            return RedirectResponse(f"/apps/{app_id}?error={msg}", status_code=303)
        # send them to the Actions run the dispatch just triggered
        return RedirectResponse(
            f"https://github.com/{view.app.repo_full_name}/actions", status_code=303
        )

    @app.post("/apps/{app_id}/sync")
    def sync(app_id: int, request: Request, session: Session = Depends(get_session)):
        service.sync_app(session, app_id, request.app.state.clients.github)
        return RedirectResponse(f"/apps/{app_id}", status_code=303)

    @app.post("/apps/{app_id}/scan-drift")
    def scan_drift(app_id: int, request: Request, session: Session = Depends(get_session)):
        service.scan_app_drift(session, app_id, request.app.state.clients)
        return RedirectResponse(f"/apps/{app_id}", status_code=303)

    @app.post("/apps/{app_id}/promote")
    def promote(
        app_id: int,
        request: Request,
        session: Session = Depends(get_session),
        version: str = Form(...),
    ):
        view = service.app_status(session, app_id)
        repo = view.app.repo_full_name
        try:
            service.cut_release(request.app.state.clients.github, repo, version)
        except Exception as exc:
            log.warning("promote failed for %s: %s", repo, exc)
            return RedirectResponse(f"/apps/{app_id}", status_code=303)
        # send them to the Actions run that the tag just triggered
        return RedirectResponse(f"https://github.com/{repo}/actions", status_code=303)

    @app.post("/apps/{app_id}/provision")
    def reprovision(app_id: int, request: Request):
        service.start_provision(
            request.app.state.session_factory,
            app_id,
            clients=request.app.state.clients,
            config=request.app.state.config,
        )
        return RedirectResponse(f"/apps/{app_id}", status_code=303)

    @app.post("/apps/{app_id}/sizing/{env}/open-pr")
    def open_sizing_pr(
        app_id: int, env: str, request: Request, session: Session = Depends(get_session)
    ):
        try:
            url = sizing_service.open_pr_for(
                session, app_id, env, request.app.state.clients.github
            )
            log.info("sizing PR for app %s/%s: %s", app_id, env, url or "nothing to do")
        except Exception as exc:
            log.warning("sizing PR failed for app %s/%s: %s", app_id, env, exc)
        return RedirectResponse(f"/apps/{app_id}", status_code=303)

    class EnvIn(BaseModel):
        name: str
        cluster: str = ""  # blank: the install's cluster for this environment name
        namespace: str = ""

        @field_validator("namespace")
        @classmethod
        def _namespace_charset(cls, v: str) -> str:
            # Blank is a legitimate sentinel, not a raw value that ever
            # reaches k8s: api_connect derives the real namespace with
            # `env.namespace or body.name`, and body.name is itself
            # DNS-1123-validated below. So only a non-empty value needs to
            # satisfy the charset here — requiring non-blank would break the
            # "derive it from the app name" convenience the UI relies on.
            if v and not DNS1123_LABEL.fullmatch(v):
                raise ValueError(f"namespace {v!r} is not a valid DNS-1123 label")
            return v

    class SeedIn(BaseModel):
        """What the caller wants the first setup PR to carry beside the
        render, for a repo with no contract and no manifests of its own:
        contract keys, files for k8s/base, and a note for the reviewer."""

        needs: dict = Field(default_factory=dict)
        base_files: dict[str, str] = Field(default_factory=dict)
        note: str = Field(default="", max_length=4000)

        @field_validator("needs")
        @classmethod
        def _contract_keys(cls, v: dict) -> dict:
            seed_needs(v)
            return v

        @field_validator("base_files")
        @classmethod
        def _base_objects(cls, v: dict[str, str]) -> dict[str, str]:
            check_seed_files(v)
            return v

    class ConnectIn(BaseModel):
        name: str = Field(min_length=1, max_length=63, pattern=DNS1123_LABEL.pattern)
        # One of the two: a repository Gojira connects (the setup-PR-and-CI
        # path), or a contract Gojira deploys itself (issue #198).
        repo_full_name: str = Field(default="", pattern=r"^$|^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
        contract: str = Field(default="", max_length=65536)
        # With a contract: what a repository would keep in k8s/base beside the
        # render (a PVC, a ServiceAccount, an ExternalSecret), {name: text}.
        base_files: dict[str, str] = Field(default_factory=dict)
        workload_class: str = ""
        environments: list[EnvIn] = Field(min_length=1)
        auto_merge_setup_pr: bool = False
        # The caller's statement that the repo's owner handed its deploy files
        # to the platform (App.handed_over). Never inferred: auto-merge alone
        # is what a caller sets for a repo it wrote, and finding #22 was that
        # flag arriving for a repo somebody else had.
        handed_over: bool = False
        seed: SeedIn | None = None

        @model_validator(mode="after")
        def _a_repo_or_a_contract(self):
            if bool(self.repo_full_name) == bool(self.contract.strip()):
                raise ValueError("name a repo_full_name or give a contract, not both and not neither")
            if self.contract.strip() and (self.auto_merge_setup_pr or self.handed_over or self.seed is not None):
                raise ValueError("a contract has no setup PR: auto_merge_setup_pr, handed_over and seed do not apply")
            if self.base_files and not self.contract.strip():
                raise ValueError("base_files go with a contract; a repository keeps them in its k8s/base")
            if self.repo_full_name and not self.workload_class:
                raise ValueError("workload_class is required with a repository")
            return self

        @model_validator(mode="after")
        def _a_seed_is_reviewed(self):
            # A seed is the caller's content in a repo it did not write; the
            # setup PR is where a person agrees to it, unless the owner has
            # already handed the repo over.
            if self.seed is not None and self.auto_merge_setup_pr and not self.handed_over:
                raise ValueError("seed cannot be combined with auto_merge_setup_pr")
            if self.handed_over and not self.auto_merge_setup_pr:
                raise ValueError("handed_over needs auto_merge_setup_pr")
            return self

        @field_validator("environments")
        @classmethod
        def _unique_env_names(cls, envs: list[EnvIn]) -> list[EnvIn]:
            names = [e.name for e in envs]
            if len(names) != len(set(names)):
                raise ValueError(f"duplicate environment names: {names}")
            return envs

        @field_validator("repo_full_name")
        @classmethod
        def _repo_full_name_no_traversal(cls, v: str) -> str:
            # The charset pattern above allows '.' and '-', which are legal
            # GitHub owner/repo characters but also let a segment spell '.',
            # '..', or a leading '-' (which some tools parse as a flag) —
            # reject those specifically rather than narrowing the charset
            # itself.
            if not v:
                return v
            owner, repo = v.split("/", 1)
            for segment in (owner, repo):
                if segment in (".", "..") or segment.startswith("-"):
                    raise ValueError(f"repo_full_name segment {segment!r} is not allowed")
            return v

    @app.post("/api/v1/apps")
    def api_connect(body: ConnectIn, request: Request, session: Session = Depends(get_session)):
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        from_contract = bool(body.contract.strip())
        if body.workload_class and body.workload_class not in WORKLOAD_CLASSES:
            return JSONResponse(
                {"error": f"unknown workload class {body.workload_class!r}"}, status_code=422
            )
        if from_contract:
            try:
                service.validate_contract(body.contract)
                if body.base_files:
                    check_base_files(body.base_files)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
            if not body.workload_class and not read_app_class(body.contract):
                return JSONResponse({"error": "the contract names no class: and none was given"}, status_code=422)
        else:
            if not request.app.state.clients.github.available:
                return JSONResponse({"error": service.NO_GITHUB}, status_code=422)
            if service.app_by_repo(session, body.repo_full_name):
                return JSONResponse({"error": "repo already connected"}, status_code=409)
            if not service.repo_can_be_deployed(request.app.state.clients.github, body.repo_full_name):
                return JSONResponse({"error": f"repo {service.NOT_DEPLOYABLE}"}, status_code=422)
        env_map: dict[str, tuple[int, str]] = {}
        defaults = request.app.state.config.defaults.environment_clusters
        for env in body.environments:
            cluster_name = env.cluster or defaults.get(env.name, "")
            if not cluster_name:
                return JSONResponse(
                    {"error": f"no cluster for environment {env.name!r}: name one, or set "
                              f"defaults.environment_clusters on this install"},
                    status_code=422,
                )
            cluster = session.query(models.Cluster).filter_by(name=cluster_name).one_or_none()
            if cluster is None:
                return JSONResponse(
                    {"error": f"unknown cluster {cluster_name!r}"}, status_code=404
                )
            env_map[env.name] = (cluster.id, env.namespace or body.name)
        try:
            if from_contract:
                app_obj = service.connect_image_app(
                    session, name=body.name, contract=body.contract,
                    workload_class=body.workload_class, env_map=env_map,
                    base_files=body.base_files or None,
                )
            else:
                try:
                    installation_id = request.app.state.clients.github.installation_id_for(
                        body.repo_full_name
                    )
                except Exception as exc:
                    log.warning("could not resolve installation for %s: %s", body.repo_full_name, exc)
                    installation_id = 0
                app_obj = service.connect_app(
                    session,
                    name=body.name,
                    repo_full_name=body.repo_full_name,
                    workload_class=body.workload_class,
                    env_map=env_map,
                    installation_id=installation_id,
                )
                app_obj.auto_merge_setup_pr = body.auto_merge_setup_pr
                app_obj.handed_over = body.handed_over
                if body.seed is not None:
                    app_obj.setup_seed_json = json.dumps(body.seed.model_dump(), sort_keys=True)
                session.commit()
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except IntegrityError:
            session.rollback()
            return JSONResponse({"error": "repo already connected"}, status_code=409)
        # Captured before start_provision: the background thread mutates this
        # same row in its own session, so reading app_obj.status afterward can
        # race it and report a status the caller never actually got back from
        # THIS request (e.g. already "active" instead of the just-connected
        # "pending").
        status = app_obj.status
        service.start_provision(
            request.app.state.session_factory,
            app_obj.id,
            clients=request.app.state.clients,
            config=request.app.state.config,
        )
        return JSONResponse({"id": app_obj.id, "status": status}, status_code=201)

    @app.get("/api/v1/apps")
    def api_list_apps(request: Request, session: Session = Depends(get_session)):
        # What is connected, and where it runs. scripts/uninstall.sh walks
        # this to remove every app while Gojira still knows what it created.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        return JSONResponse(
            {
                "apps": [
                    {
                        "id": a.id,
                        "name": a.name,
                        "repo_full_name": a.repo_full_name,
                        "workload_class": a.workload_class,
                        "status": a.status,
                        "environments": [
                            {"name": e.name, "cluster": e.cluster.name, "namespace": e.namespace}
                            for e in a.environments
                        ],
                    }
                    for a in sorted(service.list_apps(session), key=lambda a: a.id)
                ]
            }
        )

    @app.get("/api/v1/clusters")
    def api_list_clusters(request: Request, session: Session = Depends(get_session)):
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        return JSONResponse(
            {
                "clusters": [
                    {
                        "name": c.name,
                        "gcp_project": c.gcp_project,
                        "location": c.location,
                        "gke_cluster": c.gke_cluster,
                        "ar_repo": c.ar_repo,
                        "access": c.access,
                    }
                    for c in service.list_clusters(session)
                ]
            }
        )

    @app.get("/api/v1/gojira")
    def api_gojira(request: Request, session: Session = Depends(get_session)):
        """This install's version, the newest published release and the one a
        press would move to: the Clusters page's card for a machine (the stack
        UI's Gojira row), under the same bearer gate as the rest of /api/v1."""
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        view = selfupgrade.gojira_view(session, request.app.state.config, request.app.state.clients)
        return JSONResponse(selfupgrade.as_dict(view))

    class GojiraUpgradeIn(BaseModel):
        version: str

    @app.post("/api/v1/gojira/upgrade")
    def api_gojira_upgrade(body: GojiraUpgradeIn, request: Request, session: Session = Depends(get_session)):
        """The page's press for a machine: 202 with what will roll, or 422 with
        the sentence that refused it. The roll replaces this pod, so nothing
        here waits for it; GET /api/v1/gojira (or /healthz) says when it is done."""
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        try:
            plan = selfupgrade.plan(session, request.app.state.config, request.app.state.clients, body.version)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        request.app.state.upgrade_threads["gojira"] = selfupgrade.start(
            request.app.state.session_factory, request.app.state.config, request.app.state.clients,
            plan, identity_from(request) or "api",
        )
        return JSONResponse({"from": plan.current, "to": plan.version, "image": plan.image, "status": "rolling"},
                            status_code=202)

    class ClusterAccessIn(BaseModel):
        access: str

    @app.patch("/api/v1/clusters/{name}")
    def api_set_cluster_access(
        name: str,
        body: ClusterAccessIn,
        request: Request,
        session: Session = Depends(get_session),
    ):
        """Change how a registered cluster is reached ("dns" or "internal").
        Probed like a registration; the generated workflows follow at each
        app's next provision. The automation twin of the clusters page's
        form, under the same bearer gate as the rest of /api/v1."""
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        cluster = session.query(models.Cluster).filter_by(name=name).one_or_none()
        if cluster is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            service.set_cluster_access(session, cluster, body.access, gcp=request.app.state.clients.gcp)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except Exception as exc:
            return JSONResponse({"error": f"cluster unreachable with access {body.access!r}: {exc}"}, status_code=409)
        return JSONResponse({"name": cluster.name, "access": cluster.access})

    class ContractIn(BaseModel):
        contract: str = Field(min_length=1, max_length=65536)
        # None keeps the app's k8s/base files; {} removes them.
        base_files: dict[str, str] | None = None

    @app.put("/api/v1/apps/{app_id}/contract")
    def api_set_contract(app_id: int, body: ContractIn, request: Request, session: Session = Depends(get_session)):
        """A new contract for an app deployed from one (issue #198): stored,
        then provisioned, which renders and applies it."""
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        if session.get(models.App, app_id) is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            service.set_contract(session, app_id, body.contract, base_files=body.base_files)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        service.start_provision(
            request.app.state.session_factory, app_id,
            clients=request.app.state.clients, config=request.app.state.config,
        )
        return JSONResponse({"id": app_id, "status": "provisioning"}, status_code=202)

    @app.get("/api/v1/apps/{app_id}")
    def api_app_status(app_id: int, request: Request, session: Session = Depends(get_session)):
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        app_obj = session.get(models.App, app_id)
        if app_obj is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(
            {
                "id": app_obj.id,
                "name": app_obj.name,
                "repo_full_name": app_obj.repo_full_name,
                # The stored contract of an app deployed without a repository
                # (issue #198); None for an app whose gojira.yaml is in git.
                "contract": None if app_obj.has_repo else app_obj.contract,
                "base_files": None if app_obj.has_repo else app_obj.base_files,
                "status": app_obj.status,
                "setup_pr_url": app_obj.setup_pr_url,
                "auto_merge_setup_pr": app_obj.auto_merge_setup_pr,
                "handed_over": app_obj.handed_over,
                # The last image upgrade Gojira applied (issue #178): the
                # running image of an app deployed from `image:`, who and when.
                "upgrade": service.last_upgrade(session, app_id),
                "steps": [
                    {"name": s.step_name, "status": s.status, "error": s.error}
                    for s in app_obj.steps
                ],
            }
        )

    @app.get("/api/v1/apps/{app_id}/usage")
    def api_app_usage(
        app_id: int,
        request: Request,
        session: Session = Depends(get_session),
        env: str | None = None,
        since_days: int | None = None,
    ):
        # The read twin of POST /api/v1/usage, for the noto parity window:
        # a second evidence producer diffs its summaries against the ledger
        # and against the recommender's call. Platform bearer gate (same as
        # the other onboarding routes) — the cluster tokens are write
        # credentials scoped to one cluster, and this reads across them.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        if since_days is None:
            since_days = request.app.state.config.sizing.history_days
        if not 0 < since_days <= sizing_profile.MAX_WINDOW_DAYS:
            return JSONResponse(
                {"error": f"since_days must be 1..{sizing_profile.MAX_WINDOW_DAYS}"},
                status_code=422,
            )
        body = sizing_service.usage_history(session, app_id, env=env, since_days=since_days)
        if body is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(body)

    class ProvisionIn(BaseModel):
        handed_over: bool = False

    @app.post("/api/v1/apps/{app_id}/provision")
    def api_provision(
        app_id: int,
        request: Request,
        body: ProvisionIn | None = None,
        session: Session = Depends(get_session),
    ):
        # The automation-tier twin of the UI's Provision-again button: that
        # form route sits behind the IAP-identity gate, which a
        # server-to-server caller can never satisfy — so programmatic
        # clients re-kick runs here, under the same bearer gate as the rest
        # of /api/v1.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        app_obj = session.get(models.App, app_id)
        if app_obj is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if body is not None and body.handed_over and not app_obj.handed_over:
            # An app connected before its owner handed the repo over: the
            # caller says so now, and this run and every later one merge
            # their own pull request. One way only; nothing here hands a
            # repo back.
            app_obj.auto_merge_setup_pr = True
            app_obj.handed_over = True
            session.commit()
        service.start_provision(
            request.app.state.session_factory,
            app_id,
            clients=request.app.state.clients,
            config=request.app.state.config,
        )
        return JSONResponse({"id": app_id, "status": "provisioning"}, status_code=202)

    class ImageIn(BaseModel):
        image: str
        backup: str = ""  # "taken" or "none" for an app that keeps state; recorded in the receipt

    @app.get("/api/v1/apps/{app_id}/releases")
    def api_releases(app_id: int, request: Request, session: Session = Depends(get_session)):
        # What runs and what the contract's `releases:` repository holds above
        # it (issue #182): the picker's data, for an installer or a script.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        if session.get(models.App, app_id) is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        r = service.releases_view(session, app_id, request.app.state.clients)
        return JSONResponse({
            "image": r.contract_image, "releases": r.releases, "running_version": r.running_version,
            "latest": r.latest, "data_mount": r.data_mount, "error": r.error,
            "running": [vars(x) for x in r.running],
            "newer": [vars(x) for x in r.newer],
        })

    @app.post("/api/v1/apps/{app_id}/image")
    def api_upgrade_image(
        app_id: int,
        request: Request,
        body: ImageIn,
        session: Session = Depends(get_session),
    ):
        # An upgrade is one call (issue #178): Gojira copies the published
        # image into the install's registry, writes the pin into the deploy
        # repo as itself, applies, waits for the roll and records the caller.
        # Plain def: the copy and the rollout take real time and belong on
        # Starlette's threadpool, not the event loop. The caller is the token
        # (the installer pressing for a person), named as such.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        app_obj = session.get(models.App, app_id)
        if app_obj is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if body.backup not in ("", "taken", "none"):
            return JSONResponse({"error": f"backup must be 'taken' or 'none' (got {body.backup!r}); "
                                 "leave it out when the caller has its own backup gate"}, status_code=422)
        try:
            msg = service.upgrade_image(
                session, app_id, image=body.image, actor="api token",
                clients=request.app.state.clients, config=request.app.state.config,
                backup=body.backup or None,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except Exception as exc:
            log.warning("upgrade failed for app %s: %s", app_id, exc)
            return JSONResponse({"error": str(exc)[:500]}, status_code=502)
        session.refresh(app_obj)
        return JSONResponse({"id": app_id, "status": app_obj.status, "message": msg,
                             "upgrade": service.last_upgrade(session, app_id)})

    @app.post("/api/v1/apps/{app_id}/sync")
    def api_sync(app_id: int, request: Request, session: Session = Depends(get_session)):
        # The automation-tier twin of the UI's "check PR merge" button. A
        # caller that parked an app on a person (kobo's connected-repo
        # pipeline, 2026-09-29) needs a way to ask "has the setup PR merged?"
        # that does not depend on the webhook being wired — on installs
        # without it, GET /api/v1/apps/{id} reads the DB and would say
        # awaiting_pr forever. Cheap: one GitHub read, no provisioning.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        app_obj = session.get(models.App, app_id)
        if app_obj is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        changed = service.sync_app(session, app_id, request.app.state.clients.github)
        session.refresh(app_obj)
        return JSONResponse({"id": app_id, "status": app_obj.status, "changed": bool(changed)})

    class DeleteAppIn(BaseModel):
        delete_namespaces: bool = True
        teardown_identity: bool = True

    @app.delete("/api/v1/apps/{app_id}")
    def api_delete_app(
        app_id: int,
        request: Request,
        session: Session = Depends(get_session),
        body: DeleteAppIn | None = None,
    ):
        # The automation-tier twin of the UI's delete form: same bearer gate
        # as the rest of /api/v1, same teardown underneath (identity removal
        # opt-out via teardown_identity, image deletion coupled to
        # delete_namespaces — see delete_app's own docstring). Plain def (not
        # async) — the teardown below runs real gcloud/kubectl subprocesses
        # (15-60s realistic), and an async-def handler would run that inline
        # on the event loop, stalling every other request for the duration.
        # A plain-def handler gets Starlette's threadpool for free, same as
        # /apps/{app_id}/delete's identical teardown and api_connect's own
        # plain-def + Pydantic-body handler above.
        if err := auth.api_token_error(request, request.app.state.config.auth):
            return err
        delete_namespaces = body.delete_namespaces if body is not None else True
        teardown_identity = body.teardown_identity if body is not None else True
        clients = request.app.state.clients
        summary = service.delete_app(
            session, app_id, clients.kubectl_for, clients.gcp,
            delete_namespaces=delete_namespaces,
            teardown_identity=teardown_identity,
        )
        if summary is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(summary, status_code=202)

    @app.post("/api/v1/usage")
    async def ingest_usage(request: Request, session: Session = Depends(get_session)):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return JSONResponse({"error": "bearer token required"}, status_code=401)
        try:
            profile = sizing_profile.UsageProfile.model_validate(await request.json())
        except Exception as exc:
            return JSONResponse({"error": f"invalid profile: {exc}"}, status_code=422)
        try:
            row = sizing_service.ingest_usage(
                session, profile, auth.removeprefix("Bearer "),
                config=request.app.state.config.sizing,
            )
        except sizing_service.IngestError as exc:
            return JSONResponse({"error": exc.detail}, status_code=exc.status)
        return JSONResponse({"ok": True, "profile_id": row.id}, status_code=201)

    @app.post("/webhook/github")
    async def github_webhook(request: Request, session: Session = Depends(get_session)):
        body = await request.body()
        secret = request.app.state.config.github.webhook_secret
        if not webhooks.verify_signature(secret, body, request.headers.get("X-Hub-Signature-256")):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return JSONResponse({"error": "invalid payload"}, status_code=400)
        event_type = request.headers.get("X-GitHub-Event", "")
        result = webhooks.handle_event(session, event_type, payload)
        log.info("webhook %s: %s", event_type, result or "ignored")
        return JSONResponse({"ok": True, "result": result}, status_code=202)

    return app


def build_default_app() -> FastAPI:
    """Wire a real app from config: file/Postgres DB + real clients."""
    from gojira.db import init_db, make_engine, make_session_factory

    config = load_config()
    engine = make_engine(config)
    init_db(engine)
    return create_app(make_session_factory(engine), config=config)
