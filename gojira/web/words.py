"""The words the pages use for Gojira's own names (AGENTS.md, "Words in the
UI"): a step, a status, a workload class or an image reference is named one
way in the code and another way to the person reading the page. The code's
names stay the code's; this module is the one place they turn into English.
"""

import re

from gojira.gcp import version_key
from gojira.steps import split_image_ref

# What each provisioning step does, as a sentence a stranger can read.
STEPS = {
    "ensure_apis_enabled": "Turn on the Google Cloud services it needs",
    "ensure_service_account": "Create its deploy account",
    "ensure_wif_pool": "Let GitHub sign in to Google Cloud",
    "ensure_wif_provider": "Trust GitHub's sign-in",
    "bind_wif_repo": "Let the repository's workflows deploy it",
    "grant_iam_roles": "Give the deploy account its permissions",
    "ensure_artifact_repo": "Make a place to store its images",
    "ensure_cluster_dns_access": "Make sure Gojira can reach the cluster",
    "ensure_namespace": "Create its space on the cluster",
    "grant_promote_source_reader": "Let each environment read the images built for the one before it",
    "prepare_workdir": "Get a copy of the repository",
    "generate_artifacts": "Write its Kubernetes files",
    "open_setup_pr": "Open the setup pull request",
    "merge_setup_pr": "Merge the setup pull request",
    "observe": "Set up monitoring and alerts",
    "ensure_run_identity": "Create the account it runs as",
    "grant_run_roles": "Give it the cloud permissions it asked for",
    "bind_run_workload_identity": "Let it use that account",
    "bind_cluster_roles": "Give it the cluster permissions it asked for",
    "label_namespaces": "Tag its space on the cluster",
    "set_repo_variables": "Save its deploy settings in the repository",
    "write_contract": "Save its settings",
    "deploy": "Start it",
}

STEP_STATUS = {
    "done": "Done",
    "skipped": "Already done",
    "failed": "Failed",
    "running": "Working…",
    "pending": "Waiting",
}

# An app's setup, while it is not finished. A finished app is described by
# its health instead (`gojira.service.health`), which the cluster answers.
APP_STATUS = {
    "pending": "Setting up",
    "provisioning": "Setting up",
    "awaiting_pr": "Waiting for you to merge the setup PR",
    "active": "Set up",
    "failed": "Setup failed",
}

CLASSES = {
    "web": "Website or API",
    "worker": "Background worker",
    "gateway": "Gateway",
    "agent": "Agent",
    "cron": "Scheduled job",
    "heavy": "Heavy workload",
    "gpu": "GPU workload",
}

# How Gojira reaches a cluster's control plane (models.CLUSTER_ACCESS).
ACCESS = {
    "dns": "Public address",
    "internal": "Private network only",
}
ACCESS_HELP = {
    "dns": "reachable from anywhere, and only with a Google sign-in. Gojira turns it on for the cluster "
           "if it's off. Choose this unless you have a reason not to.",
    "internal": "for a cluster that must have no public address. Gojira and your CI runners must then "
                "run inside the cluster's network.",
}

# What each kind of app is, for the person choosing one (gojira/opinions).
CLASS_HELP = {
    "web": "serves a website or an API; scales with traffic",
    "worker": "runs in the background and takes no web traffic",
    "gateway": "a single copy that routes requests to other services",
    "agent": "a single copy of an AI agent, such as one that lives in Slack",
    "cron": "runs on a schedule, then stops",
    "heavy": "a website or API that needs more memory and CPU",
    "gpu": "needs a GPU",
}

DRIFT_STATUS = {
    "open": "Changed",
    "pr_opened": "Pull request open",
    "resolved": "Matches",
}

SIZING_STATUS = {
    "open": "Change suggested",
    "pr_opened": "Pull request open",
    "merged": "Applied",
    "dismissed": "Dismissed",
    "stale": "Out of date",
}

_COMMIT = re.compile(r"[0-9a-f]{7,40}")


def version(image: str) -> str:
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


def ago(ts) -> str:
    """A moment as time since it: "just now", "4 days ago"."""
    from gojira.service import _ago

    said = _ago(str(ts or ""))
    if not said:
        return str(ts or "")
    return "just now" if said == "moments" else f"{said} ago"


def earlier(upgrades: list[dict]) -> list[dict]:
    """History's older rows: each version once, newest first, leaving out the
    one running now and the one the newest row already offers to go back to."""
    if not upgrades:
        return []
    seen = {version(upgrades[0].get("to", "")), version(upgrades[0].get("from", ""))}
    rows = []
    for u in upgrades[1:]:
        v = version(u.get("to", ""))
        if v and v not in seen:
            seen.add(v)
            rows.append(u)
    return rows


def step(name: str) -> str:
    return STEPS.get(name, name.replace("_", " ").capitalize())


def install(env) -> None:
    """Give a Jinja environment these words."""
    env.globals["words"] = {
        "step": STEPS, "step_status": STEP_STATUS, "app_status": APP_STATUS,
        "classes": CLASSES, "class_help": CLASS_HELP, "drift": DRIFT_STATUS, "sizing": SIZING_STATUS,
        "access": ACCESS, "access_help": ACCESS_HELP,
    }
    env.filters["version"] = version
    env.filters["step"] = step
    env.filters["ago"] = ago
    env.filters["earlier"] = earlier
