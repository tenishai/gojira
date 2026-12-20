"""GcloudClient command construction, via a fake runner (mirrors test_k8s.py)."""

import pytest
from fakes import RecordingRunner

from gojira import gcp as gcp_module
from gojira.gcp import GcloudClient, GCPError
from gojira.shell import CommandResult


class FakeRunner:
    def __init__(self, result: CommandResult):
        self.result = result
        self.calls: list[tuple[list[str], str | None]] = []

    def run(self, args, stdin=None):
        self.calls.append((args, stdin))
        return self.result


def test_get_gke_credentials_writes_dns_endpoint():
    runner = FakeRunner(CommandResult(0, "", ""))
    client = GcloudClient(runner=runner)

    context = client.get_gke_credentials("p", "us-east4", "c")

    args = runner.calls[0][0]
    assert args[:4] == ["gcloud", "container", "clusters", "get-credentials"]
    assert args[4:] == ["c", "--location=us-east4", "--project=p", "--dns-endpoint"]
    assert context == "gke_p_us-east4_c"


# --- teardown: remove_project_binding -----------------------------------------


def test_remove_project_binding_happy_path():
    runner = RecordingRunner()
    client = GcloudClient(runner=runner)

    removed = client.remove_project_binding("p", "user:x@example.com", "roles/viewer")

    assert removed is True
    assert runner.calls == [
        [
            "gcloud", "projects", "remove-iam-policy-binding", "p",
            "--member=user:x@example.com", "--role=roles/viewer", "--quiet",
        ]
    ]


def test_remove_project_binding_not_found_returns_false_without_raising():
    runner = RecordingRunner(
        results={
            "remove-iam-policy-binding": CommandResult(
                1,
                "",
                "ERROR: (gcloud.projects.remove-iam-policy-binding) Policy binding "
                "with the specified principal and role not found!",
            )
        }
    )
    client = GcloudClient(runner=runner)

    removed = client.remove_project_binding("p", "user:x@example.com", "roles/viewer")

    assert removed is False


def test_remove_project_binding_other_failure_raises():
    runner = RecordingRunner(
        results={
            "remove-iam-policy-binding": CommandResult(
                1, "", "ERROR: (gcloud.projects.remove-iam-policy-binding) PERMISSION_DENIED"
            )
        }
    )
    client = GcloudClient(runner=runner)

    with pytest.raises(GCPError, match="failed"):
        client.remove_project_binding("p", "user:x@example.com", "roles/viewer")


# --- teardown: delete_service_account -----------------------------------------


def test_delete_service_account_happy_path():
    runner = RecordingRunner(
        results={"list": CommandResult(0, "sa@p.iam.gserviceaccount.com\n", "")}
    )
    client = GcloudClient(runner=runner)

    deleted = client.delete_service_account("p", "sa@p.iam.gserviceaccount.com")

    assert deleted is True
    assert runner.calls == [
        [
            "gcloud", "iam", "service-accounts", "list", "--project=p",
            "--filter=email=sa@p.iam.gserviceaccount.com", "--format=value(email)",
        ],
        [
            "gcloud", "iam", "service-accounts", "delete", "sa@p.iam.gserviceaccount.com",
            "--project=p", "--quiet",
        ],
    ]


def test_delete_service_account_absent_issues_no_delete_call():
    runner = RecordingRunner(results={"list": CommandResult(0, "", "")})
    client = GcloudClient(runner=runner)

    deleted = client.delete_service_account("p", "sa@p.iam.gserviceaccount.com")

    assert deleted is False
    assert len(runner.calls) == 1  # list only, no delete issued


def test_a_recently_deleted_service_account_does_not_exist():
    """describe says PERMISSION_DENIED for one, to the owner too; the check
    must not ask describe. list leaves it out, and so answers the question."""
    runner = RecordingRunner(
        results={
            "describe": CommandResult(
                1, "", "ERROR: PERMISSION_DENIED: Permission 'iam.serviceAccounts.get' "
                "denied on resource (or it may not exist)."
            ),
            "list": CommandResult(0, "", ""),
        }
    )
    client = GcloudClient(runner=runner)

    assert client.service_account_exists("p", "sa@p.iam.gserviceaccount.com") is False
    assert "describe" not in runner.calls[0]


# --- teardown: delete_app_images ----------------------------------------------


def test_delete_app_images_happy_path_deletes_each_digest():
    runner = RecordingRunner(
        results={
            "images list": CommandResult(
                0, "sha256:aaa\t\nsha256:bbb\t1a2b3c\nsha256:ccc\t", ""
            )
        }
    )
    client = GcloudClient(runner=runner)

    count = client.delete_app_images("us-east4-docker.pkg.dev/p/repo", "app")

    assert count == 3
    assert runner.calls[0] == [
        "gcloud", "artifacts", "docker", "images", "list",
        "us-east4-docker.pkg.dev/p/repo/app", "--include-tags", "--format=value(DIGEST,TAGS)",
    ]
    # the tagged digest (the index a deploy pinned) goes before the manifests it lists
    assert [c[5].rsplit("@", 1)[1] for c in runner.calls[1:]] == ["sha256:bbb", "sha256:aaa", "sha256:ccc"]
    assert all(c[:5] == ["gcloud", "artifacts", "docker", "images", "delete"]
               and c[6:] == ["--delete-tags", "--quiet"] for c in runner.calls[1:])


def test_delete_app_images_retries_a_manifest_whose_parent_went_later(monkeypatch):
    """An index whose tag moved is untagged too; its children are refused
    until it is gone, so they get one more pass (2026-10-22, multi-arch)."""
    monkeypatch.setattr(gcp_module, "_sleep", lambda s: None)
    class ParentFirst(RecordingRunner):
        def __init__(self):
            super().__init__()
            self.gone = set()

        def run(self, args, stdin=None):
            self.calls.append(args)
            joined = " ".join(args)
            if "images list" in joined:
                return CommandResult(0, "sha256:child\t\nsha256:oldindex\t", "")
            digest = args[5].rsplit("@", 1)[1]
            if digest == "sha256:child" and "sha256:oldindex" not in self.gone:
                return CommandResult(1, "", "ERROR: manifest is referenced by parent manifests: x")
            self.gone.add(digest)
            return CommandResult(0, "", "")

    runner = ParentFirst()
    count = GcloudClient(runner=runner).delete_app_images("us-east4-docker.pkg.dev/p/repo", "app")
    assert count == 2
    assert [c[5].rsplit("@", 1)[1] for c in runner.calls[1:]] == ["sha256:child", "sha256:oldindex", "sha256:child"]


def test_delete_app_images_empty_list_issues_no_delete_calls():
    runner = RecordingRunner(results={"images list": CommandResult(0, "", "")})
    client = GcloudClient(runner=runner)

    count = client.delete_app_images("us-east4-docker.pkg.dev/p/repo", "app")

    assert count == 0
    assert len(runner.calls) == 1  # list only, no delete issued


def test_delete_app_images_repo_not_found_returns_zero():
    runner = RecordingRunner(
        results={
            "images list": CommandResult(
                1, "", "ERROR: (gcloud.artifacts.docker.images.list) NOT_FOUND: "
                "Repository \"repo\" not found."
            )
        }
    )
    client = GcloudClient(runner=runner)

    count = client.delete_app_images("us-east4-docker.pkg.dev/p/repo", "app")

    assert count == 0
    assert len(runner.calls) == 1


# --- image_digest: tags list, never images describe ---------------------------


def test_image_digest_uses_tags_list_not_describe():
    """images describe smuggles a Container Analysis call
    (containeranalysis.occurrences.list) into a digest lookup — a permission
    no AR role carries. First rollback dogfood finding, 2026-09-17."""
    runner = FakeRunner(CommandResult(0, "cafe12\tsha256:abc123\n", ""))
    client = GcloudClient(runner=runner)

    digest = client.image_digest("us-east4-docker.pkg.dev/p/apps/web", "cafe12")

    args = runner.calls[0][0]
    assert args[:5] == ["gcloud", "artifacts", "docker", "tags", "list"]
    assert "describe" not in args
    assert "--filter=tag:cafe12" in args and "--format=value(tag,version)" in args
    assert digest == "sha256:abc123"


def test_image_digest_picks_the_exact_tag_among_prefix_matches():
    """gcloud's tag: filter is a prefix match. Live, 2026-09-29: tag:dev
    returned three rows, and value(version) alone would have produced a
    three-line 'digest'. The exact tag wins; a prefix-only match is None."""
    rows = "cafe12ab\tsha256:wrong1\ncafe12\tsha256:right\ncafe1200\tsha256:wrong2\n"
    assert GcloudClient(runner=FakeRunner(CommandResult(0, rows, ""))).image_digest("r/x", "cafe12") == "sha256:right"
    assert GcloudClient(runner=FakeRunner(CommandResult(0, "cafe12ab\tsha256:wrong1\n", ""))).image_digest("r/x", "cafe12") is None


def test_image_digest_not_found_returns_none():
    runner = FakeRunner(CommandResult(1, "", "NOT_FOUND: no such repo"))
    assert GcloudClient(runner=runner).image_digest("r/x", "t") is None


def test_image_digest_other_failure_raises():
    runner = FakeRunner(CommandResult(1, "", "PERMISSION_DENIED"))
    with pytest.raises(GCPError, match="tags list"):
        GcloudClient(runner=runner).image_digest("r/x", "t")


# --- identity pools: deleted is not gone ----------------------------------------


class ScriptedRunner:
    """Answers by verb: the first of describe/create/undelete found in the args."""

    def __init__(self, answers: dict[str, CommandResult]):
        self.answers = answers
        self.calls: list[list[str]] = []

    def run(self, args, stdin=None):
        self.calls.append(args)
        verb = next(a for a in args if a in self.answers)
        return self.answers[verb]

    def verbs(self) -> list[str]:
        return [next(a for a in c if a in self.answers) for c in self.calls]


OK = CommandResult(0, "", "")
NOT_FOUND = CommandResult(1, "", "ERROR: NOT_FOUND: Requested entity was not found.")


def test_a_deleted_pool_does_not_count_as_existing():
    """describe answers for a soft-deleted pool; the provisioner used to read
    that as "exists", skip the create, and then fail on the provider."""
    gone = ScriptedRunner({"describe": CommandResult(0, "DELETED\n", "")})
    assert GcloudClient(runner=gone).wif_pool_exists("p", "gojira") is False
    live = ScriptedRunner({"describe": CommandResult(0, "ACTIVE\n", "")})
    assert GcloudClient(runner=live).wif_pool_exists("p", "gojira") is True
    never = ScriptedRunner({"describe": NOT_FOUND})
    assert GcloudClient(runner=never).wif_pool_exists("p", "gojira") is False


def test_creating_a_deleted_pool_restores_it():
    runner = ScriptedRunner(
        {"describe": CommandResult(0, "DELETED\n", ""), "undelete": OK, "create": OK}
    )
    GcloudClient(runner=runner).create_wif_pool("p", "gojira", "Gojira")
    assert runner.verbs() == ["describe", "undelete"]  # create would say ALREADY_EXISTS
    assert runner.calls[1][:4] == ["gcloud", "iam", "workload-identity-pools", "undelete"]


def test_creating_a_pool_that_never_existed_creates_it():
    runner = ScriptedRunner({"describe": NOT_FOUND, "undelete": OK, "create": OK})
    GcloudClient(runner=runner).create_wif_pool("p", "gojira", "Gojira")
    assert runner.verbs() == ["describe", "create"]
    assert "--display-name=Gojira" in runner.calls[1]


def test_a_deleted_provider_is_restored_and_a_new_one_created():
    runner = ScriptedRunner(
        {"describe": CommandResult(0, "DELETED\n", ""), "undelete": OK, "create-oidc": OK}
    )
    GcloudClient(runner=runner).create_wif_provider("p", "gojira", "github", "acme")
    assert runner.verbs() == ["describe", "undelete"]

    runner = ScriptedRunner({"describe": NOT_FOUND, "undelete": OK, "create-oidc": OK})
    GcloudClient(runner=runner).create_wif_provider("p", "gojira", "github", "acme")
    assert runner.verbs() == ["describe", "create-oidc"]
    assert "--attribute-condition=assertion.repository_owner == 'acme'" in runner.calls[1]


# --- copy_image: the real client, driven through a fake runner ------------------
#
# v1.6.1 crashed on the first live press of "Upgrade to": copy_image read
# `self._runner`, an attribute the constructor never set, and every other test
# reaches copy_image through FakeGCP. These drive GcloudClient itself.


class StdinRecorder:
    """Records (args, stdin) per call; answers by substring of the joined argv."""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls: list[tuple[list[str], str | None]] = []

    def run(self, args, stdin=None):
        self.calls.append((args, stdin))
        joined = " ".join(args)
        for needle, result in self.results.items():
            if needle in joined:
                return result
        return CommandResult(0, "", "")


def test_copy_image_logs_into_each_google_host_with_the_token_then_copies():
    runner = StdinRecorder({"print-access-token": CommandResult(0, "tok\n", "")})
    client = GcloudClient(runner=runner)

    client.copy_image("ghcr.io/acme/a@sha256:abc", "us-east4-docker.pkg.dev/p/r/a:1.0")

    assert runner.calls == [
        (["gcloud", "auth", "print-access-token"], None),
        (["crane", "auth", "login", "us-east4-docker.pkg.dev",
          "-u", "oauth2accesstoken", "--password-stdin"], "tok\n"),
        (["crane", "copy", "ghcr.io/acme/a@sha256:abc", "us-east4-docker.pkg.dev/p/r/a:1.0"], None),
    ]


def test_copy_image_between_two_google_hosts_logs_into_both_once():
    runner = StdinRecorder()
    client = GcloudClient(runner=runner)

    client.copy_image("gcr.io/p/a:1.0", "us-east4-docker.pkg.dev/p/r/a:1.0")

    logins = [args[3] for args, _ in runner.calls if args[:3] == ["crane", "auth", "login"]]
    assert logins == ["gcr.io", "us-east4-docker.pkg.dev"]
    assert runner.calls[-1][0][:2] == ["crane", "copy"]


def test_copy_image_failure_names_the_copy():
    runner = StdinRecorder({"crane copy": CommandResult(1, "", "MANIFEST_UNKNOWN")})
    client = GcloudClient(runner=runner)

    with pytest.raises(GCPError, match=r"crane copy ghcr.io/acme/a:1 -> .*MANIFEST_UNKNOWN"):
        client.copy_image("ghcr.io/acme/a:1", "us-east4-docker.pkg.dev/p/r/a:1")


def test_delete_app_images_waits_for_the_registry_to_forget_a_deleted_index(monkeypatch):
    """The trial's teardown (2026-12-20): the index went, and one platform
    manifest stayed "referenced by parent" for some seconds after; an immediate
    second pass gave up, the uninstall's purge deleted it minutes later. The
    refused manifest is tried again after growing pauses, and what did go is
    counted even when the last one never does."""
    pauses = []
    monkeypatch.setattr(gcp_module, "_sleep", pauses.append)

    class SlowRegistry(RecordingRunner):
        def __init__(self, forgets_after: int):
            super().__init__()
            self.attempts = 0
            self.forgets_after = forgets_after

        def run(self, args, stdin=None):
            self.calls.append(args)
            if "images list" in " ".join(args):
                return CommandResult(0, "sha256:index\tv1\nsha256:child\t", "")
            digest = args[5].rsplit("@", 1)[1]
            if digest == "sha256:child":
                self.attempts += 1
                if self.attempts <= self.forgets_after:
                    return CommandResult(1, "", "ERROR: manifest is referenced by parent manifests: index")
            return CommandResult(0, "", "")

    runner = SlowRegistry(forgets_after=2)                 # refused twice, accepted on the third try
    assert GcloudClient(runner=runner).delete_app_images("us-east4-docker.pkg.dev/p/repo", "app") == 2
    assert pauses == [2.0, 5.0]                            # waited between the passes, not before the first

    pauses.clear()
    forever = SlowRegistry(forgets_after=99)
    with pytest.raises(gcp_module.ImagesLeft) as caught:
        GcloudClient(runner=forever).delete_app_images("us-east4-docker.pkg.dev/p/repo", "app")
    assert caught.value.deleted == 1 and "still referenced by a parent after 37s" in str(caught.value)
    assert pauses == [2.0, 5.0, 10.0, 20.0]


LOST_OPERATION = (
    "Digests:\n- r/app@sha256:index\nDelete request issued.\n"
    "Waiting for operation [op] to complete...\n.....failed.\n"
    "ERROR: (gcloud.artifacts.docker.images.delete) PERMISSION_DENIED: "
    "Permission denied on operation op (or it may not exist)."
)


def test_delete_app_images_believes_the_registry_over_gcloud(monkeypatch):
    """The trial's Remove press (2026-12-20): every app lost one digest to
    "Permission denied on operation ... (or it may not exist)" while gcloud
    polled the delete's own operation; Gojira stopped at it, never tried the
    rest, and the purge found the repo already empty. After any error but the
    registry's refusal the registry is asked: gone counts, the rest are still
    tried, and what stays is named by its error line, not "Digests:"."""
    monkeypatch.setattr(gcp_module, "_sleep", lambda s: None)

    class LosesTheOperation(RecordingRunner):
        def __init__(self, still_there: bool):
            super().__init__()
            self.still_there = still_there

        def run(self, args, stdin=None):
            self.calls.append(args)
            joined = " ".join(args)
            if "images list" in joined:
                return CommandResult(0, "sha256:index\tv1\nsha256:a\t\nsha256:b\t", "")
            if "images describe" in joined:
                if self.still_there:
                    return CommandResult(0, "", "")
                return CommandResult(1, "", "ERROR: (gcloud.artifacts.docker.images.describe) Image not found.")
            if args[5].endswith("sha256:index"):
                return CommandResult(1, "", LOST_OPERATION)
            return CommandResult(0, "", "")

    gone = LosesTheOperation(still_there=False)
    assert GcloudClient(runner=gone).delete_app_images("r", "app") == 3
    assert [(c[4], c[5].rsplit("@", 1)[1]) for c in gone.calls[1:]] == [
        ("delete", "sha256:index"), ("describe", "sha256:index"),
        ("delete", "sha256:a"), ("delete", "sha256:b"),
    ]

    stays = LosesTheOperation(still_there=True)
    with pytest.raises(gcp_module.ImagesLeft) as caught:
        GcloudClient(runner=stays).delete_app_images("r", "app")
    assert caught.value.deleted == 2                      # the other two were still tried
    assert str(caught.value) == (
        "r/app@sha256:index: ERROR: (gcloud.artifacts.docker.images.delete) PERMISSION_DENIED: "
        "Permission denied on operation op (or it may not exist)."
    )
