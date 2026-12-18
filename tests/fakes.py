"""Shared in-memory fakes for the GCP / kubectl / GitHub clients.

Imported by the step, service, and web tests so the full check/apply/skip/resume
flow is exercised without touching gcloud, kubectl, or git.
"""

import yaml

from gojira.gcp import GCPClient
from gojira.github import SETUP_BRANCH, GitHubClient, GitHubError
from gojira.installations import InstallationResolver
from gojira.k8s import KubectlClient
from gojira.shell import CommandResult


class FakeGCPClient(GCPClient):
    """In-memory GCP. Records every mutation; preset existing state via kwargs."""

    def __init__(self, *, project_num="773958892580", existing=None):
        self._num = project_num
        e = existing or {}
        self.enabled_apis = set(e.get("apis", []))
        self.service_accounts = set(e.get("service_accounts", []))
        self.wif_pools = set(e.get("wif_pools", []))
        self.wif_providers = set(e.get("wif_providers", []))
        self.provider_condition = e.get("provider_condition", "assertion.repository_owner == 'acme'")
        self.sa_bindings = set(e.get("sa_bindings", []))
        self.project_bindings = set(e.get("project_bindings", []))  # (project, member, role)
        self.artifact_repos = set(e.get("artifact_repos", []))
        self.dns_access = set(e.get("dns_access", []))  # (project, location, cluster)
        self.autopilot = set(e.get("autopilot", []))  # (project, location, cluster)
        self.repo_bindings = set(e.get("repo_bindings", []))  # (project, location, repo, member, role)
        self.cred_access: dict[str, str] = {}  # cluster -> access mode of the last get_gke_credentials
        self.app_images = {k: list(v) for k, v in e.get("app_images", {}).items()}  # "{ar_repo}/{name}" -> [digests]
        self.image_digests = dict(e.get("image_digests", {}))  # "image:tag" -> "sha256:..."
        self.calls: list[str] = []

    def project_number(self, project):
        return self._num

    def image_digest(self, image, tag):
        self.calls.append(f"image_digest:{image}:{tag}")
        return self.image_digests.get(f"{image}:{tag}")

    # list_tags: the tags of a repository, from image_digests ("repo:tag" ->
    # digest); list_error raises instead (a registry that cannot be read)
    list_error: Exception | None = None

    def list_tags(self, repository):
        self.calls.append(f"list_tags:{repository}")
        if self.list_error is not None:
            raise self.list_error
        prefix = repository + ":"
        return [(k[len(prefix):], v) for k, v in self.image_digests.items()
                if k.startswith(prefix) and "/" not in k[len(prefix):]]

    # copy_image: raises copy_error when set; else the target holds the
    # source's digest (copied_digest overrides it, to script a wrong copy)
    copy_error: Exception | None = None
    copied_digest: str | None = None

    def copy_image(self, source, target):
        self.calls.append(f"copy_image:{source}->{target}")
        if self.copy_error is not None:
            raise self.copy_error
        digest = self.copied_digest or (source.split("@", 1)[1] if "@" in source else "sha256:" + "0" * 64)
        self.image_digests[target] = digest

    def api_enabled(self, project, api):
        return api in self.enabled_apis

    def enable_api(self, project, api):
        self.calls.append(f"enable_api:{api}")
        self.enabled_apis.add(api)

    def service_account_exists(self, project, email):
        return email in self.service_accounts

    def create_service_account(self, project, account_id, display_name):
        email = f"{account_id}@{project}.iam.gserviceaccount.com"
        self.calls.append(f"create_sa:{email}")
        self.service_accounts.add(email)
        return email

    def wif_pool_exists(self, project, pool):
        return pool in self.wif_pools

    def create_wif_pool(self, project, pool, display_name):
        self.calls.append(f"create_pool:{pool}")
        self.wif_pools.add(pool)

    def wif_provider_exists(self, project, pool, provider):
        return (pool, provider) in self.wif_providers

    def wif_provider_condition(self, project, pool, provider):
        # A provider seeded through `existing` admits whatever owner the
        # fixture names (default: the fixture repo's), unless a test set
        # `provider_condition` to something else.
        return self.provider_condition

    def set_wif_provider_owners(self, project, pool, provider, owners):
        from gojira.gcp import owner_condition

        self.calls.append(f"update_provider:{pool}/{provider}:{','.join(sorted(set(owners)))}")
        self.provider_condition = owner_condition(owners)

    def create_wif_provider(self, project, pool, provider, allowed_owner):
        from gojira.gcp import owner_condition

        self.calls.append(f"create_provider:{pool}/{provider}:{allowed_owner}")
        self.wif_providers.add((pool, provider))
        self.provider_condition = owner_condition([allowed_owner])

    def sa_has_binding(self, project, sa_email, member, role):
        return (sa_email, member, role) in self.sa_bindings

    def add_sa_binding(self, project, sa_email, member, role):
        self.calls.append(f"sa_bind:{sa_email}:{role}")
        self.sa_bindings.add((sa_email, member, role))

    def project_has_binding(self, project, member, role):
        return (project, member, role) in self.project_bindings

    def add_project_binding(self, project, member, role):
        self.calls.append(f"proj_bind:{project}:{role}")
        self.project_bindings.add((project, member, role))

    def artifact_repo_exists(self, project, location, repo):
        return (project, location, repo) in self.artifact_repos

    def create_artifact_repo(self, project, location, repo):
        self.calls.append(f"create_ar:{project}/{location}/{repo}")
        self.artifact_repos.add((project, location, repo))

    def get_gke_credentials(self, project, location, cluster, access="dns"):
        self.calls.append(f"get_creds:{cluster}")
        self.cred_access[cluster] = access
        return f"gke_{project}_{location}_{cluster}"

    def cluster_is_autopilot(self, project, location, cluster):
        return (project, location, cluster) in self.autopilot

    def repo_has_binding(self, project, location, repo, member, role):
        return (project, location, repo, member, role) in self.repo_bindings

    def add_repo_binding(self, project, location, repo, member, role):
        self.calls.append(f"repo_bind:{project}/{repo}:{member}:{role}")
        self.repo_bindings.add((project, location, repo, member, role))

    def dns_access_enabled(self, project, location, cluster):
        return (project, location, cluster) in self.dns_access

    def enable_dns_access(self, project, location, cluster):
        self.calls.append(f"enable_dns:{cluster}")
        self.dns_access.add((project, location, cluster))

    def remove_sa_binding(self, project, sa_email, member, role):
        key = (sa_email, member, role)
        if key not in self.sa_bindings:
            return False
        self.calls.append(f"remove_sa_bind:{sa_email}:{role}")
        self.sa_bindings.discard(key)
        return True

    def remove_project_binding(self, project, member, role):
        key = (project, member, role)
        if key not in self.project_bindings:
            return False
        self.calls.append(f"remove_proj_bind:{project}:{role}")
        self.project_bindings.discard(key)
        return True

    def delete_service_account(self, project, email):
        if email not in self.service_accounts:
            return False
        self.calls.append(f"delete_sa:{email}")
        self.service_accounts.discard(email)
        return True

    def delete_app_images(self, ar_repo, name):
        key = f"{ar_repo}/{name}"
        digests = self.app_images.pop(key, [])
        if digests:
            self.calls.append(f"delete_images:{key}:{len(digests)}")
        return len(digests)


def _merge(live: dict, patch: dict) -> dict:
    """What `kubectl patch --type=strategic` does to the two shapes Gojira
    patches: maps merge key by key, a `containers` list merges by name."""
    out = dict(live)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif k == "containers" and isinstance(v, list) and isinstance(out.get(k), list):
            by_name = {c.get("name"): dict(c) for c in out[k]}
            for c in v:
                by_name[c.get("name")] = {**by_name.get(c.get("name"), {}), **c}
            out[k] = list(by_name.values())
        else:
            out[k] = v
    return out


class FakeKubectlClient(KubectlClient):
    """In-memory cluster namespaces (one instance per cluster)."""

    def __init__(self, existing=None, resources=None):
        self.namespaces = dict(existing or {})
        # live objects keyed by (namespace, kind.lower(), name)
        self.resources = dict(resources or {})
        self.calls: list[str] = []
        self.applied: list[str] = []  # raw manifests handed to apply()
        self.cluster_roles = set()
        self.cluster_role_bindings = set()

    def namespace_exists(self, namespace):
        return namespace in self.namespaces

    def ensure_namespace(self, namespace, labels):
        self.calls.append(f"ensure_ns:{namespace}")
        self.namespaces[namespace] = labels

    def label_namespace(self, namespace, labels):
        self.calls.append(f"label_ns:{namespace}")
        self.namespaces[namespace] = {**self.namespaces.get(namespace, {}), **labels}

    def delete_namespace(self, namespace):
        self.calls.append(f"delete_ns:{namespace}")
        self.namespaces.pop(namespace, None)

    def get_resource(self, namespace, kind, name):
        self.calls.append(f"get:{kind}/{name}")
        if kind.lower() == "namespace" and name in self.namespaces:
            return {"metadata": {"labels": dict(self.namespaces[name])}}
        return self.resources.get((namespace, kind.lower(), name))

    def apply(self, manifest):
        self.calls.append("apply")
        self.applied.append(manifest)
        for doc in yaml.safe_load_all(manifest):
            if doc and doc.get("kind") == "ClusterRoleBinding":
                self.cluster_role_bindings.add(doc["metadata"]["name"])

    # cluster-scoped RBAC: the operator's ClusterRoles, Gojira's bindings
    cluster_roles: set = None
    cluster_role_bindings: set = None

    def cluster_role_exists(self, name):
        return name in (self.cluster_roles or set())

    def cluster_role_binding_exists(self, name):
        return name in (self.cluster_role_bindings or set())

    def delete_cluster_role_binding(self, name):
        self.calls.append(f"delete_crb:{name}")
        (self.cluster_role_bindings or set()).discard(name)

    def create_job_from_cronjob(self, namespace, name, cronjob):
        self.calls.append(f"job:{namespace}/{name}<-{cronjob}")

    # patch: strategic merge into the live object, containers matched by name
    def patch(self, namespace, kind, name, patch):
        self.calls.append(f"patch:{namespace}/{kind}/{name}")
        key = (namespace, kind.lower(), name)
        self.resources[key] = _merge(self.resources.get(key) or {}, patch)

    # rollout_status: preset rollout_failure to script a roll that never finishes
    rollout_failure: str | None = None

    def rollout_status(self, namespace, deployment, timeout_seconds):
        self.calls.append(f"rollout:{namespace}/{deployment}")
        return self.rollout_failure

    # observe: preset job_failure (None = Complete) / job_log_text to script the Job outcome
    job_failure: str | None = None
    job_log_text = "ARGUS_SUMMARY observed app/dev: 3 steps applied, 1 skipped, contract abc123def456"

    def wait_job(self, namespace, name, timeout_seconds):
        self.calls.append(f"wait_job:{namespace}/{name}")
        return self.job_failure

    def job_logs(self, namespace, name, tail=20):
        self.calls.append(f"job_logs:{namespace}/{name}")
        return self.job_log_text


class KubectlFactory:
    """A kubectl_for(cluster) factory yielding one fake per cluster name."""

    def __init__(self):
        self.by_cluster: dict[str, FakeKubectlClient] = {}

    def __call__(self, cluster) -> FakeKubectlClient:
        return self.by_cluster.setdefault(cluster.name, FakeKubectlClient())


class FakeGitHubClient(GitHubClient):
    """In-memory git/GitHub. Tracks the repo flow; preset an existing PR."""

    def __init__(self, *, default_branch="main", existing_pr=None, repos=None,
                 dockerfile=True, pr_merged=False, merged_urls=None, installation_id=0,
                 deploy_history=None, contract=None):
        self._default_branch = default_branch
        self.dockerfile = dockerfile
        self.contract = contract  # gojira.yaml text at the default branch, if any
        # Repo-history default for setup_pr_merged() (see that method's
        # docstring for why this can't just live on self.pr_merged).
        self._repo_ever_merged = pr_merged
        self.merged_urls = set(merged_urls or [])  # PR-specific merged state, by URL
        self.installation_id = installation_id
        self.repos = repos or ["acme/clips-api", "acme/hello-app", "acme/web"]
        self.prs = {}
        if existing_pr:
            self.prs[SETUP_BRANCH] = existing_pr
        self.cloned = None
        self.branch = None
        self.variables: dict[tuple[str, str], str] = {}  # (repo, name) -> value
        self.public_repos: set[str] = set()  # repo_is_public(); everything else is private
        self.merge_error: Exception | None = None  # merge_pr raises this when set
        # merge_pr raises these one per call, before falling back to merge_error
        # (a GitHub that says "try again" once, then merges).
        self.merge_errors: list[Exception] = []
        # pr_mergeable answers these one per call, then True (GitHub's
        # background check: None until it has run, #164).
        self.mergeable_answers: list = []
        self.committed = False
        self.pushed = None
        self.tags: list[tuple[str, str, str]] = []  # (repo, tag, sha)
        self.dispatched: list[tuple[str, str, str]] = []  # (repo, workflow, ref)
        self._deploy_history = list(deploy_history or [])
        self.checked_out_sha: str | None = None
        self.dispatch_error: str | None = None
        self.merged: list[str] = []
        self.calls: list[str] = []

    def list_repos(self, limit=200):
        return self.repos[:limit]

    def installation_id_for(self, repo):
        return self.installation_id

    def file_exists(self, repo, path):
        return self.dockerfile if path == "Dockerfile" else True

    def read_file(self, repo, path):
        return self.contract if path == "gojira.yaml" else None

    def setup_pr_merged(self, repo):
        """Repo-history check ("was ANY closed setup PR ever merged").

        Backed by `_repo_ever_merged` rather than an attribute named
        `pr_merged` — that name is also the per-URL `pr_merged(repo, pr_url)`
        method below, and a same-named instance attribute would shadow it
        (a test or `merge_pr` assigning `self.pr_merged = True` would make
        `fake.pr_merged(repo, url)` raise "'bool' object is not callable").
        """
        return self._repo_ever_merged

    def pr_merged(self, repo, pr_url):
        """Whether this specific PR has been merged (tracked by URL)."""
        return pr_url in self.merged_urls

    def pr_mergeable(self, repo, pr_url):
        self.calls.append(f"pr_mergeable:{pr_url}")
        if self.mergeable_answers:
            return self.mergeable_answers.pop(0)
        return True

    def head_sha(self, repo):
        return "abc123def456"

    def create_tag(self, repo, tag, sha):
        self.calls.append(f"tag:{tag}")
        self.tags.append((repo, tag, sha))

    def repo_variable(self, repo, name):
        return self.variables.get((repo, name))

    def set_repo_variable(self, repo, name, value):
        self.variables[(repo, name)] = value

    def delete_repo_variable(self, repo, name):
        self.variables.pop((repo, name), None)

    def repo_is_public(self, repo):
        return repo in self.public_repos

    def dispatch_workflow(self, repo, workflow, ref):
        if self.dispatch_error:
            raise GitHubError(self.dispatch_error)
        self.calls.append(f"dispatch:{workflow}@{ref}")
        self.dispatched.append((repo, workflow, ref))

    def default_branch(self, repo):
        return self._default_branch

    def clone(self, repo, workdir):
        self.calls.append(f"clone:{repo}")
        (workdir / ".git").mkdir(parents=True, exist_ok=True)
        self.cloned = repo

    def checkout_branch(self, workdir, branch):
        self.calls.append(f"checkout:{branch}")
        self.branch = branch

    def checkout_sha(self, workdir, sha):
        self.calls.append(f"checkout_sha:{sha[:12]}")
        self.checked_out_sha = sha

    def deploy_history(self, repo, workflow, branch, limit=10):
        self.calls.append(f"history:{workflow}@{branch}")
        return list(self._deploy_history)[:limit]

    def restore_tree(self, workdir, sha):
        self.calls.append(f"restore_tree:{sha}")

    def commit_all(self, workdir, message):
        self.calls.append("commit")
        if getattr(self, "nothing_to_commit", False):
            return False
        self.committed = True
        self.commit_messages = getattr(self, "commit_messages", []) + [message]
        return True

    # push raises push_error once when set (a branch's rules turning the push away)
    push_error: Exception | None = None

    def push(self, workdir, branch):
        self.calls.append(f"push:{branch}")
        if self.push_error is not None:
            exc, self.push_error = self.push_error, None
            raise exc
        self.pushed = branch

    def existing_pr(self, repo, head):
        return self.prs.get(head)

    def open_pr(self, repo, head, base, title, body):
        self.calls.append(f"open_pr:{head}->{base}")
        url = f"https://github.com/{repo}/pull/1"
        self.prs[head] = url
        return url

    def merge_pr(self, repo, pr_url):
        self.calls.append(f"merge_pr:{pr_url}")
        if self.merge_errors:
            raise self.merge_errors.pop(0)
        if self.merge_error is not None:   # tests: GitHub declines or the call fails
            raise self.merge_error
        self.merged.append(pr_url)
        self.merged_urls.add(pr_url)
        self._repo_ever_merged = True


class MemoryInstallationResolver(InstallationResolver):
    """Dict-backed resolver for tests — records what gets cached."""

    def __init__(self, seed=None):
        self.map: dict[str, int] = dict(seed or {})

    def resolve(self, repo):
        return self.map.get(repo)

    def remember(self, repo, installation_id):
        self.map[repo] = installation_id

    def forget(self, repo):
        self.map.pop(repo, None)


class RecordingRunner:
    """A CommandRunner that records argv lists and returns canned results.

    Match a result by a substring of the joined command; the first match wins,
    else a 0/empty result. Lets the App-backend git tests assert what `git` was
    invoked with (including the token-authed clone URL) without running it.
    """

    def __init__(self, results=None):
        self.results = results or {}  # substring → CommandResult
        self.calls: list[list[str]] = []

    def run(self, args, stdin=None):
        self.calls.append(args)
        joined = " ".join(args)
        for needle, result in self.results.items():
            if needle in joined:
                return result
        return CommandResult(0, "", "")
