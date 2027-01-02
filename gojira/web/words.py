"""The words the pages use for Gojira's own names (AGENTS.md, "Words in the
UI"): a step, a status, a workload class or an image reference is named one
way in the code and another way to the person reading the page. The code's
names stay the code's; this module is the one place they turn into English.
"""

import re
from dataclasses import dataclass

from markupsafe import Markup, escape

from gojira.service import _ago, version_words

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
    "grant_bundle_read": "Let it read its own files from the image store",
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

version = version_words  # the service names versions in its own sentences too


def ago(ts) -> str:
    """A moment as time since it: "just now", "4 days ago"."""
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


# What a failure most likely means, read from what the tool said: the first
# pattern that matches wins, so the narrow ones come first. Who refused (the
# cluster, GitHub or Google Cloud) is read from the tool that ran.
_CAUSES: list[tuple[str, str, str]] = [  # (who, pattern, sentence); who "" = any
    ("", r"not found or (?:the caller|you) do(?:es)? not have permission|does not exist or (?:you|the caller)",
     "Either it doesn't exist or Gojira isn't allowed to see it. Check the names, and that Gojira's Google Cloud "
     "account has access to the project."),
    ("", r"SERVICE_DISABLED|has not been used in project|API has not been enabled|is disabled",
     "A Google Cloud service this needs is turned off in the project."),
    ("", r"BILLING_DISABLED|billing (?:is )?(?:not enabled|disabled)|billing account",
     "Billing isn't turned on for the Google Cloud project."),
    ("", r"quota exceeded|exceeded .*quota|insufficient .*quota|RESOURCE_EXHAUSTED",
     "Google Cloud's limit (quota) for this is used up. Raise the limit or free some up, then try again."),
    ("cluster", r"forbidden",
     "Gojira isn't allowed to do this on the cluster. Someone who manages the cluster has to give Gojira's "
     "account access."),
    ("github", r"not accessible by integration|permission to .* denied|\b403\b|\b404\b",
     "Gojira's GitHub App can't do this in the repository. Check that the app is installed on it."),
    ("", r"permission_denied|does not have permission|permission .* denied|\b403\b|forbidden",
     "Gojira's Google Cloud account isn't allowed to do this. Someone who manages the project has to grant it."),
    ("", r"unauthorized|must be logged in|invalid_grant|reauthentication|bad credentials",
     "Gojira's sign-in was refused."),
    ("", r"unable to connect to the server|i/o timeout|connection refused|no such host|deadline exceeded"
         r"|tls handshake timeout|timed out",
     "Gojira couldn't reach it in time. It may be down, or its network may be closed to Gojira. "
     "Try again in a few minutes."),
    ("", r"already exists",
     "Something with the same name already exists."),
]
# What a tool prints (raw, for whoever needs it) versus a sentence Gojira wrote.
_TOOL = re.compile(r"^(?:gcloud|kubectl|crane|git|gh|clone|tags list)\b|\bfailed: ")


def _who(error: str) -> str:
    if error.startswith("kubectl") or "unable to connect to the server" in error.lower():
        return "cluster"
    if re.match(r"(?:git|gh|clone)\b", error) or "github" in error.lower() or "by integration" in error:
        return "github"
    return "cloud"


@dataclass
class Failure:
    cause: str  # the likely cause in plain words, or ""
    said: str   # Gojira's own sentence, shown as it is, or ""
    raw: str    # a tool's output, folded under the plain words, or ""


def failure(error: str) -> Failure:
    """A failure as a person reads it: the likely cause first, and a tool's
    raw output kept for whoever needs it, behind a fold."""
    error = (error or "").strip()
    who = _who(error)
    cause = next((sentence for w, pattern, sentence in _CAUSES
                  if w in ("", who) and re.search(pattern, error, re.IGNORECASE)), "")
    if _TOOL.search(error):
        return Failure(cause, "", error)
    return Failure(cause, error, "")



def breakable(path: str) -> Markup:
    """A long path that wraps at its slashes, not mid-word."""
    return Markup("/<wbr>").join(escape(part) for part in str(path or "").split("/"))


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
    env.filters["failure"] = failure
    env.filters["breakable"] = breakable
