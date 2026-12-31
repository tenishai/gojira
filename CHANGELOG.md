# Changelog

All notable changes to Gojira are documented here. The format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions are `vX.Y.Z` tags on
`main` (see RELEASING.md). Entries before v1.0.0 are in the git log.

## [Unreleased]

### Fixed

- **A rerun of the install keeps the monitoring settings the running install has.** The install writes every knob in `gojira-install` from `gojira.env`, blank when the file leaves one out. A knob set on the cluster afterwards, such as the observe job's image after a new release of it, was blanked by the next rerun from a `gojira.env` that never had it, and with a blank image the observe step is skipped without an error. Now five knobs keep the running install's value when the file leaves them empty, and the run says which it kept: `GOJIRA_OBSERVE_JOB_IMAGE`, `GOJIRA_OBSERVE_CLUSTERS`, `GOJIRA_SIZING_AGENT_IMAGE`, `GOJIRA_CI_RUNNER` and `GOJIRA_REPO_VARIABLES`. A value the file sets still wins, and a first install is unchanged.

## [v1.10.6] - 2026-12-20

### Added

- **An app can ask for its pod's own identity token as a file.** An app that signs in
  to another service with its pod's own identity needs a service-account token made
  out to that service, and until now had to add the volume with a hand-written patch.
  `token_mounts:` in `gojira.yaml` takes a list of `{ audience, path }`: Gojira mounts
  the token for that audience read-only as the file `token` in `path`. It lives an
  hour and the kubelet replaces it, so the app reads the file on each use. Adopt mode
  learns the same shape from a deployment the app already runs, and a seed may set
  it. `GeneratorSpec` gains `token_mounts`; an app that does not use the key renders
  as before.

### Fixed

- **An image teardown believes the registry, not gcloud.** The trial's Remove press on
  v1.10.5 (2026-12-20, the first to end green) lost one digest per app to "Permission
  denied on operation ... (or it may not exist)": gcloud had issued the delete and was
  refused when it polled the operation. The delete had gone through; Gojira stopped at
  the error, never tried the app's other digests, and the uninstall's purge took them.
  After any error but the registry's refusal, Gojira now asks the registry whether the
  digest is still there (gone counts as deleted), goes on to the rest, and names what
  stays by its error line rather than gcloud's opening "Digests:".
- **Gojira's pod asks the autoscaler to leave its node alone.** Autopilot compacted nodes
  as the apps left and drained Gojira's in the middle of the same uninstall; the
  operator's port-forward died with the pod. The pod template now carries
  `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` (an extended-duration pod on
  Autopilot, a kept node on Standard). Reaches an install with `make install`.
- **`uninstall.sh` says what happened.** When Gojira stops answering mid-step the script
  brings the forward back and asks once more, then says "Gojira stopped answering while
  removing <app>" instead of printing a traceback; a FAILED line shows the error line;
  an empty sweep says "nothing of Gojira's in <project>" instead of a bare heading; the
  purge's "deleted N images of <app>" now says they were left behind by the app's own
  teardown.

## [v1.10.5] - 2026-12-20

### Fixed

- **An app's image teardown waits for the registry.** Deleting a multi-arch image is
  the index, then the manifests it listed; the registry keeps answering "referenced by
  parent" for some seconds after the index is gone, and the one immediate second pass
  gave up. The trial's first Remove press (2026-12-20) left one or two manifests of four
  apps that the uninstall's purge then deleted minutes later. Refused manifests are now
  tried again after growing pauses (up to about 40 s), and the images that did go are
  counted in the app's summary even when the last one never does.
- **`uninstall.sh`'s verdict is its sweep.** A step that reported a failure which a later
  step finished (the image case above) made the script exit 1 over an empty project, so
  the stack's page said the install was not removed. An empty sweep now says "Gojira is
  removed", names the FAILED lines as finished on the way, and exits 0; a sweep that finds
  something still exits 1. The FAILED lines carry 400 characters of the reason, not 200.
- **`bootstrap.sh` names the terraform state where it is**: `TF_DIR` when set (the stack
  keeps each install's state beside its env file), else the clone's `terraform/`.

## [v1.10.4] - 2026-12-18

### Added

- **Agents run on Autopilot clusters.** An agent's own files (`bundle_image:`)
  reach `/bundle` as an image the node attaches, which Autopilot refuses, so an
  agent there never started. On Autopilot a small container now fetches the
  files into `/bundle` before the agent starts, signing in as the agent itself,
  and Gojira lets that identity read the files' repository. Gojira asks Google
  whether a cluster is Autopilot when it is added, and at the next provision
  for a cluster added earlier. Standard clusters keep the image as before.

### Fixed

- **A role turns on the API it needs.** An app asking for
  `roles/aiplatform.user` got "Vertex AI API has not been used in project …"
  until someone turned the API on by hand. Granting a role now turns on its
  API in that project (Vertex AI, Cloud Storage, Secret Manager, Pub/Sub,
  BigQuery, Cloud SQL and a few more).
- **Settings sent twice in quick succession no longer collide.** A contract
  sent again while the first was still deploying started a second deploy
  beside it, and one failed with "already exists". Gojira now runs one deploy
  per app at a time and runs once more afterwards with the newest settings.

### Upgrading

- Gojira adds a column to its clusters table at startup, as before; nothing to
  do by hand.

## [v1.10.3] - 2026-12-16

### Fixed

- **A release builds without Docker Hub.** v1.10.2's image was never
  published: Docker Hub refused GitHub's runners three times while the build
  fetched its tools. The base image and the build tools' images now come from
  `mirror.gcr.io`, Google's copy of Docker Hub, pinned to the same digests, so
  the image is byte for byte what it was. v1.10.2 is on PyPI but has no image;
  install or upgrade to this release instead.

## [v1.10.2] - 2026-12-16

### Fixed

- **Opening the apps list no longer runs Gojira out of memory.** Each row of
  the apps list (v1.10.0) read its cluster through a fresh `gcloud
  get-credentials`, a ~100 MB process taking seconds; seventeen rows at once
  passed a 1 GiB pod's limit and the pod was killed. Credentials are now
  fetched once per cluster and kept for half an hour (kubectl mints a fresh
  token on each call through the GKE auth plugin), the pages run at most four
  cluster reads at once, and a cluster whose credentials can't be fetched is
  a "Couldn't reach the cluster" sentence on its row, not a row that never
  loads.

## [v1.10.1] - 2026-12-16

### Fixed

- **The image is scanned before a release is tagged, not on the tag.** New
  Go advisories land against an image that hasn't changed, and twice a tag
  failed its scan and published no image (v1.7.0, v1.10.0). release.yml's dry
  run (build, check, scan, publish nothing) now also runs on main every day,
  and `make release` tags only a commit whose dry run passed in the last day,
  starting one and waiting for it (about 10 minutes) when there is none.
- **v1.10.0's image was never published**: its scan failed on four Go
  advisories from 2026-12-08 (GO-2026-7037, 7038, 7051, 7052) in kubectl, the
  GKE auth plugin and crane. Each is a denial of service against a program
  that serves HTTP; in the image these are clients only, and no upstream
  build carries the fixed Go yet (Cloud SDK 596.0.0 still doesn't), so
  .grype.yaml waives each by name and binary, with the bump that removes it.
  Install or upgrade to this release instead of v1.10.0; it carries the same
  changes.

## [v1.10.0] - 2026-12-16

### Added

- **The Clusters page says whether Gojira can use each cluster.** Each row
  checks itself when the page opens, the way a deploy reaches the cluster:
  Reachable, or Can't use it with the likely cause ("Gojira couldn't reach it
  in time…", "Gojira isn't allowed to do this on the cluster…") and the
  tool's own words folded under it. It also says when the cluster's image
  store doesn't exist yet. "Check again" re-runs the check for that row.

### Changed

- **A failed setup step says the likely cause in plain words.** Under the step
  that failed, the page leads with what most likely went wrong (Gojira's
  Google Cloud account isn't allowed to do this; a Google Cloud service is
  turned off; a quota is used up; the cluster didn't answer; GitHub refused)
  and keeps what gcloud, kubectl or git printed behind "What the tool said".
  A sentence Gojira wrote itself is shown as it is.
- **Deleting an app says what goes.** With "Also delete its space on each
  cluster" ticked, the confirmation says it deletes everything in it,
  including any data the app keeps there; unticked, it says the app keeps
  running and Gojira stops managing it. Both boxes still start ticked.
- **Gojira's refusals and results are sentences a person can act on.** What
  the server says when it turns something down or finishes it (shown on the
  pages, and returned by the API) is in everyday words: "kobo isn't fully set
  up yet (its setup failed), so it can't be upgraded. Finish its setup first."
  where it said "app is failed, not active — nothing to upgrade"; "That's a
  different image. kobo runs …" for "not the image kobo deploys"; "prod now
  runs kobo v1.2.0." for "… the contract on Gojira carries the pin"; a failed
  upgrade says which "Go back to …" button undoes it. Callers that act on
  status codes (the stack installer, kobo) are unaffected; a test keeps
  workshop words out of these sentences.
- **An app's page leads with what a person comes to do.** It opens with the
  app's health beside its name (Running, 1 of 2 running, Not running, Couldn't
  check: what the cluster says, where it said "active" for any app whose setup
  had finished), then its version with the upgrade (named by version, not by
  image digest), where it runs, and its history with "Go back to v…". Setup,
  settings, changes made outside Gojira and resource use follow, with their
  detail folded. Setup steps read as sentences ("Create its space on the
  cluster", not `ensure_namespace`), and every label on the page is in
  everyday words: "Run setup again" for "Provision again", "Settings" for
  "Contract", "Changes made outside Gojira" for "Drift". Nothing a button does
  has changed. The words live in `gojira/web/words.py`.
- **The apps list says how each app is.** Its columns are App, Version and
  Health: each finished app's row asks its cluster after the list is up (so a
  slow cluster holds one row, not the page) and says Running, 1 of 2 running,
  Not running or Couldn't check, with the version it runs. An app still being
  set up says where its setup stands, with a link to the setup pull request
  when it waits on one. The Repo and Setup PR columns, empty for every app
  deployed from an image, are gone; the repository and the kind of app sit
  under its name.
- **The Clusters and Add an app pages ask in everyday words.** Clusters: a
  cluster's row says how Gojira reaches it ("Public address" or "Private
  network only", with Change) and whether resource tracking is on (Turn on,
  Reinstall), where a cut-off dropdown and "Deploy agent · rotate token" were;
  the form is "Add a cluster", its examples look like examples, and each way
  in says what it means. Connect repo is now **Add an app**: it asks where the
  app comes from (a GitHub repository, or a published image and its settings)
  and shows only that one's fields, asks what kind of app it is with a line
  for each, and says what happens next. Its refusals are sentences ("Choose a
  cluster for at least one environment."). The docs name the new buttons.

### Fixed

- **Gojira's upgrade card speaks plainly.** The card said "rolls the pod",
  "the front door", "the knobs" and "the press before this one"; a newcomer
  could not read it (Shaz, on the dev Clusters page, 2026-12-14). It now says
  what upgrading does and how long it takes, that apps keep running and
  settings stay, and offers "Go back" by saying where you came from. It also
  says how the last upgrade ended: "Upgraded to v1.9.0 by …" for an hour after,
  or "The upgrade to v1.9.0 didn't finish: … Nothing was changed." when it
  stopped (a failure was recorded but never shown). The line above the card
  that repeated it in workshop words is gone, here and on an app's page.
  AGENTS.md gains "Words in the UI"; a test keeps those words off the card.

## [v1.9.0] - 2026-12-14

### Added

- **An install without a GitHub App.** Leave `GOJIRA_GITHUB_APP_ID` and
  `GOJIRA_GITHUB_APP_PEM` out of `gojira.env` and `make install` sets Gojira
  up with no GitHub organization: every app is deployed from its contract
  (#198), and a repository is refused on the Connect page and the API with a
  sentence that says how to add an App later. The Connect page offers the
  contract alone. Inside the cluster an install with no App gets a GitHub
  client that refuses every operation with that sentence, never a `gh` error.
  A rerun that drops the two lines from an install that has an App stops
  before touching its Secret. This is Gojira's half of trying the stack
  without GitHub.

### Fixed

- **The upgrade card says when Gojira is away, and lands on a clean page.**
  The roll replaces the pod that answers the card's polls. Through a
  `kubectl port-forward` the forward ends with the old pod, so the page that
  said it would reload waited in silence (the first press by a person, on the
  stranger cluster, 2026-12-13). A failed poll now shows a sentence: replacing
  the pod takes about a minute, and a port-forward has to be started again.
  Once a press settles, Gojira's card and an app's Running card send the
  browser to the plain page instead of reloading the press's address, whose
  notice still said "Upgrading to …".

## [v1.8.2] - 2026-12-13

### Fixed

- **An old rollout deadline is not a failed deploy.** When an earlier roll ran
  out of time (cabal's pod waiting on a Secret, on the stranger run of
  2026-12-13) and the pod then came up, the next deploy's `rollout status`
  still repeated the old deadline, since an apply that changes nothing starts
  no new roll. With every replica of the current spec updated and ready, the
  deploy now stands; one short is still a failure.

- **An app deployed from a contract runs as its identity.** For an app with
  `identity:`, the pod's ServiceAccount gets its Google account annotation from
  a step in the generated CI workflow. An app with no repository has no CI, so
  the annotation never landed: kobo's pod ran as the bare Workload Identity
  pool, with none of its roles, and every bucket call was a 403 (the stranger
  run of 2026-12-13). The deploy step and the upgrade press now put the
  annotation on the ServiceAccount in what they apply, so the pod starts as
  its account.

## [v1.8.1] - 2026-12-13

### Added

- **An app without a repository carries its own k8s/base files** (issue
  #198). What a repository keeps in `k8s/base` beside the render (a
  PersistentVolumeClaim, a ServiceAccount with its annotation, an
  ExternalSecret, a second Deployment) now travels with the contract:
  `base_files: {name: text}` on `POST /api/v1/apps` and
  `PUT /api/v1/apps/{id}/contract` (omitted keeps them, `{}` removes them).
  They are listed in the rendered kustomization and kept like a repository's.
  Namespaced objects only, as in a repository. The stack's apps keep their
  PVCs there, so they can move off deploy repos.

### Fixed

- **An install survives a dropped upload stream.** The first v1.8.0 install
  on dev stopped when Artifact Registry dropped an HTTP/2 stream in the middle
  of copying the release image (`stream error … PROTOCOL_ERROR`); nothing had
  been applied and a rerun finished. The copy is idempotent, so `make install`
  now tries it three times, ten seconds apart, before it stops. The digest it
  reads back still decides whether what landed is the release.

## [v1.8.0] - 2026-12-13

### Added

- **An app without a repository: Gojira deploys it itself** (issue #198,
  the second half of #178). `POST /api/v1/apps` takes `contract` (the
  gojira.yaml text) in place of `repo_full_name`, and the Connect page takes
  it pasted. The contract is stored on the app; a provision writes it into
  the working tree, renders it with the same generator every repository goes
  through, copies the image it names into each environment's registry by
  digest, applies the overlay pinned to that digest and waits for the roll.
  One `deploy` step replaces prepare-workdir, open-PR and merge-PR; the
  WIF, IAM-role, repo-variable and promote-reader steps do not run, since
  they served the CI run's identity. The pod's own identity, cluster roles,
  namespace labels and observe are unchanged. The image picker lands its
  pin in the stored contract; **Apply a new contract** (and
  `PUT /api/v1/apps/{id}/contract`) stores new words and provisions again.
  Receipts are `app.deployed` events; the page shows the contract. Redeploy,
  rollback-to-a-commit, revert PR and release tag are refused with a sentence
  for such an app; drift scans skip it. `apps.repo_full_name` becomes
  nullable (SQLite rebuilds the table on first start; Postgres alters it).

## [v1.7.1] - 2026-12-12

### Fixed

- **A blank knob in the install ConfigMap takes the template's default.**
  `${VAR:-default}` in `config.yaml` now reads like the shell's: the default
  stands in when the variable is unset or empty. Bootstrap writes every knob
  the operator left blank as an empty value, so on v1.7.0 an empty
  `GOJIRA_RELEASES` reached the Clusters card as the registry name and the
  card could list nothing (found on the first live install). Bootstrap also
  writes the registry it resolved, so the ConfigMap says where this install
  copies from.

- **The release scan's waivers follow a finding's aliases.** v1.7.0's release
  run failed its vulnerability scan and published no image: grype's database
  that day named the klauspost/compress finding in crane by its GHSA id where
  the dry run two days earlier had named it GO-2026-6865, and a waiver matches
  only the id it names. Every rule in `.grype.yaml` now names the finding's
  CVE, the one id every provider's record lists as an alias, with
  `include-aliases: true`; a test holds that shape. v1.7.0 installs built the
  image on Cloud Build (the documented fallback when a tag's image is not
  published); the first published image is this release's.

## [v1.7.0] - 2026-12-12

### Added

- **A release publishes Gojira's image, and installs copy it.** A pushed
  `vX.Y.Z` tag now runs `.github/workflows/release.yml`: the Dockerfile is
  built for amd64 and arm64 (arm64 natively), checked to report the tag's
  version and to carry crane, scanned, and pushed to
  `ghcr.io/tenishai/gojira:vX.Y.Z` with the digest written on the GitHub
  release. `make install` from a checkout at a published tag copies that image
  into the install's registry (`scripts/image.sh`) instead of building it on
  Cloud Build: minutes, and the same bytes every install of a release runs. A
  checkout between releases, with changes, or at a tag whose image is not out
  yet still builds, and the output says which path ran and why;
  `GOJIRA_IMAGE_SOURCE=build` forces the build (issue #178).
- **Gojira upgrades itself from the Clusters page.** A card above the cluster
  table says which release runs here and which is newest at
  `ghcr.io/tenishai/gojira` (`GOJIRA_RELEASES` for a fork), with an **Upgrade
  to vY** button; the previous version is one press back. The press copies the
  release into the registry Gojira's own Deployment pulls from, records
  `gojira.upgrade` (from, to, who pressed), then patches the `gojira-install`
  ConfigMap's `GOJIRA_VERSION` and the Deployment's image, as its own
  ServiceAccount through the Role in `deploy/rbac.yaml` (those two objects,
  get and patch, nothing else); the pod rolls, runs its migrations at boot as
  always, and `/healthz` says the new version. Nothing else of the install is
  touched: the Secret, the data volume, the front door and the knobs stay. A
  version that is not published, the version already running, a press while
  one is in flight, an install made by hand (no `gojira-install` ConfigMap) and
  a Gojira not running in a cluster are each refused with a sentence.
  `GET /api/v1/gojira` carries the card for a machine (the stack UI's row) and
  `POST /api/v1/gojira/upgrade {version}` is the press, both bearer-gated.

### Changed

- **The image pins everything it carries.** The Dockerfile already named the
  Python base and uv by digest and crane by release and checksum; the Google
  Cloud CLI, kubectl and the GKE auth plugin came from apt at whatever version
  the day had. They are now pinned to one Cloud SDK release (`GCLOUD_VERSION`,
  595.0.0), so two builds of one commit carry the same binaries, and
  `.grype.yaml` can name what the release scan waives and why: today the Go
  library findings in Google's kubectl builds and in crane v0.22.1, each
  removed by bumping that one pin when upstream rebuilds. The Python base moved
  to 3.12.16 for CVE-2026-115557.

### Upgrading

- The Role that lets Gojira patch its own Deployment is new in `deploy/`: the
  first upgrade *through the card* needs one `make install` from this release
  first (it applies `deploy/rbac.yaml`). After that, the card is how Gojira is
  upgraded; `make install` remains the way to change a knob in `gojira.env`,
  and a release whose notes name a new knob says so.
- The release workflow needs nothing set up: it pushes to ghcr.io with the
  repository's own token (`packages: write`). The first release after this
  publishes the first image; installs at older tags keep building.

## [v1.6.2] - 2026-12-10

### Fixed

- **The first live "Upgrade to" press crashed before copying anything.**
  `GcloudClient.copy_image` read a runner attribute the constructor never set
  (`'GcloudClient' object has no attribute '_runner'`), and every test reached
  it through the fake client, so the real one first ran on an operator's press.
  The method now uses the client's runner, and tests drive the real client
  through a fake runner: one `crane auth login` per Google registry host with
  this process's token on stdin, then the copy, and a failed copy raises with
  crane's words. Nothing had happened on the cluster or in the deploy repo when
  it crashed: the copy is the first step of an upgrade. Found and fixed the
  same way, independently and first, in #189.
- **The page's press no longer runs inside the request.** The first live
  press on dev succeeded behind the front door's own error page: the load
  balancer gives a request thirty seconds and a press takes as long as the
  roll. `POST /apps/{id}/image` now answers at once (the refusals still come
  back on the spot, from `service.upgrade_plan`) and the upgrade runs in a
  thread with its own session, recorded as `app.upgrade_started`; the app
  page's Running card polls until `app.upgraded`, `app.upgrade_failed` or
  `app.upgrade_pr_opened` settles it (then the page reloads, so the history
  below the card catches up), and says so when a press has been silent for
  twenty minutes. The API route is unchanged: a machine waits on it.

### Changed

- **`make check` and CI run mypy over the package.** mypy named the two lines
  above in seconds; nothing in the suite could. The thirty-one findings it had
  on main are cleared (one untyped `ProvisionContext.spec`, a handful of
  Optionals read without a check, form fields typed as files) and a new test
  walks every CLI-backed client to refuse a method that reads an attribute its
  class never sets.

## [v1.6.1] - 2026-12-08

### Changed

- **The release notes are the CHANGELOG entry, and nobody moves a heading by
  hand.** `make release` publishes the GitHub release with CHANGELOG.md's entry
  for the version (the `## [vX.Y.Z]` section when one exists, else
  `## [Unreleased]` as it stands) above GitHub's generated list of pull
  requests. When the notes came from `[Unreleased]`, the script then moves that
  section under the version heading on `chore/changelog-vX.Y.Z` and opens the
  pull request for it; the release does not wait for that merge. Before this,
  RELEASING step 1 was a pull request a person made before every tag.

### Fixed

- A commit-sha tag with no letters in it (`3361944` beside `v0.4.33` on ghcr)
  read as a version and sat above every real release: the first Releases card
  on a production app offered "Upgrade to 3361944" with a notes link to
  nowhere. A version now carries a `v` or a dot; a bare run of digits is a sha.
- The Releases card asked a non-Google registry for its digests one tag at a
  time and took fourteen seconds to say what runs; the lookups run in parallel.

## [v1.6.0] - 2026-12-08

### Upgrading

- Nothing to do. An app deployed from `image:` gets the release picker on its
  page once its `gojira.yaml` says `releases: <registry>/<path>`; the stack
  installer writes that line into the deploy repos it makes from its #48.
- A cron-class app can be re-rendered again (its `schedule:` is read back from
  the contract); an existing cron app changes nothing until its next render.

### Added

- **The app page says what runs and offers what is newer** (#182, first
  slice). It opens with one line per environment read from the cluster: the
  image and tag, pods ready of desired, how long, and who pressed when Gojira's
  receipt names it. A new contract key, `releases: <registry>/<path>`, says
  where an `image:` app's new versions are published; the page lists the
  releases above the running one (plain version tags, newest first, with the
  GitHub release notes for a ghcr.io repository) and "Upgrade to" is a picker
  and a button. A press copies the chosen release from `releases:` into the
  repository `image:` names, checks the digest, and takes the one-call path
  from v1.5.0. An app with `data_mount:` is asked whether a backup was taken
  before it rolls, and the answer is in the receipt (`backup` on the
  `app.upgraded` event and on `POST /api/v1/apps/{id}/image`).
  `GET /api/v1/apps/{id}/releases` answers the same for an installer. Without
  `releases:` the page says what line to add and keeps the reference by hand.
  The `image:` line Gojira writes now carries its own note (`# <tag>, set on
  Gojira by <who> (<date>)`) in place of the previous writer's.

### Fixed

- The app page said "is built from" about an app whose `gojira.yaml` it could
  not read; the error comes first now. `POST /api/v1/apps/{id}/image` refuses a
  `backup` value that is neither `taken` nor `none` (it used to roll a stateful
  app with no answer in its receipt). A cron-class app died on every re-render
  because the spec refused to exist without a schedule before the contract
  holding it was read; the schedule is a need read back like the others and
  the check happens at render. All three found by the black-box tester on #183.

## [v1.5.0] - 2026-12-08

### Upgrading

- Nothing changes for an install on SQLite: with no `gojira-database` Secret the
  pod reads the same file on `/data` as before.
- The image now carries `crane`: the one-call upgrade of an app deployed from
  `image:` (#178) needs this version installed, on every Gojira a stack installer
  presses; an older Gojira still takes the installer's pin pull request.

### Added

- **An upgrade is one call to Gojira** (#178, first increment). For an app
  deployed from `image:`, `POST /api/v1/apps/{id}/image` with
  `<repository>:<tag>@sha256:<digest>`, or the app page's "Upgrade to" form,
  copies the published image into the install's registry (the image now
  carries `crane`), writes the new `image:` line into the deploy repo as
  Gojira, one commit on the default branch with `[skip ci]`, re-renders the
  overlays and the workflow's contract stamp with the provisioner's own
  render, applies the overlay with the digest pinned, waits for the roll, and
  records `app.upgraded` with who pressed, from what and to what. No pull
  request, no Actions run, no pin to commit by hand. The page shows the
  running image with the previous one a press away, and
  `GET /api/v1/apps/{id}` reports the last upgrade. Only a new tag or digest
  of the image the contract already names is accepted; a copy whose digest is
  not the one asked for is refused before anything is written; a repo whose
  rules refuse the push gets a pull request and the app waits in
  `awaiting_pr` with the cluster untouched; a roll that does not finish says
  so and names the way back.
- **A `web` pod pauses before it stops.** The `web` and `heavy` classes render
  a 10-second `preStop` sleep and a grace period of 40 seconds: behind a load
  balancer that sends to pods directly, a pod is told to stop before it leaves
  the balancer's list, and a roll failed the requests that landed in that gap.
  `stop_pause_seconds:` in `gojira.yaml` (0-300) sets an app's own pause on any
  class; 0 switches it off. Existing `web` apps pick it up at their next render
  (#173).
- **A release tag publishes the package to PyPI.** A new `.github/workflows/pypi.yml` runs on a pushed `vX.Y.Z` tag: it checks the tag against `pyproject.toml` and that it is on main, builds the sdist and wheel with `SOURCE_DATE_EPOCH` at the commit time and runs `twine check --strict` in a `build` job with no upload token, and a `pypi` job that only downloads those files publishes them to `tenish-gojira` by Trusted Publishing. Before this, a version reached PyPI only when someone uploaded it by hand.
- **Postgres without a rebuild.** The image now carries the Postgres driver, and
  the deployed config reads its database from an optional Secret
  (`gojira-database`, key `url`). No Secret, SQLite, as before.
- **`python -m gojira.copy_db`** moves an install that already has data from its
  SQLite file to Postgres: it reads the file, writes the target in one
  transaction, reads it back and compares row for row, and keeps nothing if the
  two differ. `--check` reads the file alone and counts what Postgres would
  refuse that SQLite never did (a NUL byte in text, a value longer than its
  column, a row pointing at a row that is gone). `deploy/move-to-postgres/` holds
  the one-off Job; [docs/install.md](docs/install.md), "Running on Postgres".

### Changed

- **`render()` and `GeneratorSpec` are a declared stable surface.** A deploy
  target outside this repo (tenishai/agora#74: a `kubernetes` target that
  applies what `render` returns) builds on `gojira.generator.render(GeneratorSpec)
  -> dict[str, str]` and on `GeneratorSpec`; the module and ARCHITECTURE.md now
  say so, and a change to either gets a CHANGELOG line, a removal a deprecation
  first. The observe contract's helpers in `gojira.steps` are public names:
  `observe_job`, `observe_job_name` (were `_observe_job`, `_observe_job_name`)
  beside `OBSERVE_SUMMARY_PREFIX`.
- **A release is a tag, not a pull request.** The version comes from the nearest
  `v*` tag at build time (`pyproject.toml` declares it dynamic; setuptools-scm
  reads git), so nothing on `main` names a number and `make release
  VERSION=vX.Y.Z` is one run: it refuses a commit without a green CI run, then
  tags, pushes the tag and publishes the GitHub release. `pypi.yml` takes the
  version from the tag and checks the built wheel is named exactly that. The
  image is built in its own stage from a context that keeps `.git`, so the
  package inside reports the same version the image is named after;
  `__version__` is read from the installed metadata. CHANGELOG's `[Unreleased]`
  move no longer gates a release: the script warns when the heading is missing
  (#169).

### Fixed

- **Removing an app that has a sizing recommendation failed on Postgres.** The
  usage profiles went before the recommendations that point at them, which
  Postgres refuses and SQLite let through. Recommendations go first now.
- **Times shifted on a Postgres server whose zone is not UTC.** Every timestamp
  is stored as UTC with no zone, and a session in another zone moved each one on
  the way in (14:00 read back as 09:00 on a server five hours behind). Gojira
  pins its own sessions to UTC.
- **A class change away from `web` left its autoscaler behind.** `hpa.yaml` and
  `pdb.yaml` from an earlier render were carried into the regenerated
  kustomization as if the app's author had written them, so the overlay kept
  building a HorizontalPodAutoscaler with the old floor against a Deployment
  the new class holds at one pod (on a single-writer volume: a second pod that
  cannot mount it). A file under `k8s/base` with Gojira's header that the
  render no longer produces is now removed and listed in the setup PR, and the
  generated deploy step of a class without an autoscaler deletes
  `horizontalpodautoscaler/<app>` and `poddisruptionbudget/<app>` from the
  cluster (`--ignore-not-found`), since `kubectl apply -k` removes nothing on
  its own (#172).

## [v1.4.0] - 2026-12-02

### Upgrading

- The runner knob is `GOJIRA_CI_RUNNER` in `gojira.env` (was `CI_RUNNER`). An
  install that names a runner should provision each managed repo once on this
  version before ever emptying the knob: that provision writes the repo's
  `GOJIRA_CI_RUNNER` variable and removes the old `CI_RUNNER` only while the two
  agree (#155, #156).
- `gateway` and `agent` apps pick up the 3-second probe deadline at their next
  render (Provision again, or the next contract change); nothing restarts on the
  install itself (#165, #167).
- `make uninstall` now runs `terraform init` itself; a Mac install no longer
  dirties the provider lock (#161).

### Added

- **`health_timeout_seconds:` in the contract.** Seconds a probe waits for the app
  (1-60), beside `health:`'s path. It beats the class's deadline, so an app keeps
  its own when it changes class (a room moving from `gateway` to `web` would
  otherwise fall back to Kubernetes' 1 second), and an app whose health check is
  slow by nature can say so without a class change. Regeneration keeps it.

### Changed

- **An `agent` app's health probes wait 3 seconds too.** The same one-pod Recreate
  shape as `gateway` below, the same failure: an agent busy with a tool call missed
  the 1 s default while perfectly alive, and until daedalus 0.11.1 a liveness
  restart also cost it every Slack thread it held. Picked up at the next render.
- **A `gateway` app's health probes wait 3 seconds for an answer.** The template
  set no `timeoutSeconds`, so every probe ran on Kubernetes' default of 1 second.
  A gateway is one pod with no second replica: a single-process app that was
  busy for a few seconds missed three liveness probes and was restarted in the
  middle of its work, an outage for everyone using it. A class can now set
  `timeout_seconds` on a probe in `sizing.yaml`, and `gateway` sets 3 on both.
  Other classes render as before. An existing gateway app picks it up at its
  next render; drift detection does not compare this field.

### Fixed

- **A setup PR is merged once GitHub has judged it, and asked for again when
  GitHub says to.** GitHub computes a pull request's mergeability in a background
  job after every push to its head or base; until it has run, a merge is refused
  with 405 "Pull Request is not mergeable" for a PR that is clean a second later.
  Gojira force-pushes the setup branch and merged in the next call, so a repo on
  the refresh path lost that race on every provision (tenishai/gojira#164: four
  in a row, a person merged by hand). `merge_setup_pr` now reads the PR until
  `mergeable` is known (bounded, 30 s) before each merge; retries once when GitHub
  answers "Base branch was modified. Review and try the merge again." (a commit
  landed on main between the check and the merge), and once more when "not
  mergeable" comes back while the check is still unrun. A "not mergeable" with a
  known state, a rule violation, a required review or check are still a person's
  merge, left open with the app in `awaiting_pr`. `GitHubClient` gained
  `pr_mergeable`.

- **A build never waits on apt.** The contract check read `gojira.yaml` with
  PyYAML, and on GitHub's bare `actions-runner` image (python3, no pip) it fell
  back to `sudo apt-get update`. On 2026-12-01 Canonical's mirrors went down and
  every prod build sat in that step for 4 to 15 minutes; a kobo agent was marked
  failed while its build was still waiting. The check now fetches one PyYAML
  6.0.3 wheel from PyPI, pinned by sha256 per python3 and machine (3.12 and 3.13,
  x86_64 and aarch64), with a 60-second limit, and unpacks it beside the job. A
  runner it has no wheel for, or a fetch that fails, stops in seconds and says
  to put `python3-yaml` in the runner's image. Measured on the runner image prod
  uses: 3.5 seconds, under emulation.
- **A runner that carries gcloud uses it.** `setup-gcloud` downloaded a fresh SDK
  on every build (about a minute on a self-hosted runner). A step now checks for
  `gcloud` and `kubectl` on the runner and passes `skip_install` when both are
  there, so a runner image built with them, and GitHub's hosted runners, skip
  the download.
- **`make uninstall` initialises terraform before it destroys.** The destroy path
  skipped `terraform init`; on a machine whose cached provider was not in the lock
  file (a Mac, after the lock was reset to the committed one) it refused with
  "Required plugins are not installed" and left the cluster standing after the
  apps and namespace were already gone. Both paths run the same init now, and the
  lock file carries checksums for linux_amd64, darwin_arm64 and darwin_amd64, so an
  install from a Mac no longer rewrites it (and no longer marks the version dirty).
- **A merge GitHub refuses waits for a person; a failed call fails the step**
  (#144). A branch ruleset that wants a review or a check answers the setup
  PR's merge with 405. `merge_setup_pr` used to fail on that, leaving the app
  in `failed` beside a green, mergeable PR nobody was pointed at (a deploy
  repo in a public org, 2026-11-27). Now the PR stays open and the app waits
  in `awaiting_pr`, where every caller and the sync already know what to do;
  only a 5xx or a dead network fails the step, on a handed-over repo too.
  `GitHubError.status` carries the HTTP status from the App client.

### Changed

- **The runner variable is Gojira's, and it leaves when unwanted** (#155).
  Generated workflows read `vars.GOJIRA_CI_RUNNER` instead of the plain
  `CI_RUNNER` a repo's own CI might also read. `set_repo_variables` writes it
  only for a private repo while the install names a runner, removes it when
  either stops being true, and removes an old `CI_RUNNER` that still holds
  the value this install wrote. A public repo's workflows say `ubuntu-latest`
  outright. Installs that named a runner before: provision each repo once on
  this version *before* emptying `GOJIRA_CI_RUNNER`; that Provision
  regenerates the workflows and moves the variable over, and removes the old
  `CI_RUNNER` only while it still equals the runner the install names. When
  the repo's visibility cannot be read, the step treats it as private, on
  purpose.

- **Licence: MIT.** Relicensed from AGPL-3.0-or-later with every contributor's
  agreement (tenishai/agora discussion 69). Releases already published keep the
  licence they shipped under. (#148)
- **CI runs on GitHub-hosted runners only**, with a `ci` summary job a branch
  ruleset can require; it fails unless every job succeeded. (#151)
- **Releases arrive by pull request.** `make release` runs twice: the first run
  opens a release PR from `release/vX.Y.Z`, the second tags the merged commit.
  Nothing pushes to `main`. (#150)
- Community files for a public repo: CODE_OF_CONDUCT, SUPPORT, RELEASING,
  issue and pull request templates, this changelog, CODEOWNERS.

### Fixed

- The last client name on `main`, a shell comment in `scripts/prepare-project.sh`. (#147)
- `docs/install.md` linked the secrets store under its old name. (#153)
- Two stale sentences: the licence in `docs/design.md`, "no releases" in `SECURITY.md`. (#149)

## [v1.3.1] - 2026-11-22

### Fixed

- A self-hosted runner needs only docker: the generated workflow fetches kubectl
  and kustomize itself, and the contract check falls back from pip to apt. (#146)

## [v1.3.0] - 2026-11-18

### Added

- A cluster says how its control plane is reached: `access: dns | internal`.
  Generated CI uses `use_internal_ip` for an internal cluster, and the install
  skips the DNS-endpoint step for it. (#145)

## [v1.2.0] - 2026-11-18

### Added

- `namespace_labels:` in the contract: a label the app needs on its namespace,
  applied on every provision. (#143)
- A repo its owner handed over (`handed_over` with auto-merge) is merged without
  a person. (#142)

## [v1.1.0] - 2026-11-15

### Added

- A caller can seed the first setup PR, so a connected repo is asked once. (#140)

### Fixed

- `make release` re-anchors the repo card with the version bump, so the card
  check stays green on a release commit. (#139)

## [v1.0.0] - 2026-11-13

The first tagged release. Since the previous untagged state:

### Added

- `image:` in the contract deploys a published image; the generated CI copies
  it into the install's registry instead of building. (#122)
- A build arg may reference a repository variable the install sets. (#114)
- Settings and bundles land without a rebuild: optional Secret references, and
  CI builds only when the Dockerfile changed. (#132) `secret_mounts` may be
  optional. (#135) A contract that gains `identity:` on a live app takes
  effect. (#134)
- `observe:` speaks noto; clusters may name where noto lives. (#128)
- Gojira's own image is tagged with the commit and pinned by digest. (#137)
  Releases: a `vX.Y.Z` tag names every build and `/healthz` reports it. (#138)
- The front door signs in through Google's managed IAP client. (#136)

### Changed

- Every dependency is pinned in `uv.lock`; CI, `make dev` and the image install
  exactly that set. (#129)
- The generated CI passes `AR_TOKEN` as a BuildKit secret, not a build arg. (#109)

### Fixed

- Every overlay is built before the setup PR opens. (#111) A semantically
  equal `gojira.yaml` stays byte-for-byte on regeneration. (#112) Overlays and
  workflows for environments an app no longer has are removed. (#113)
- Uninstall finishes a failed app teardown under `--purge`, keeps a transcript,
  passes over a pool it already deleted, and deletes an image index before the
  manifests it lists. (#116, #120, #125)
- The env loader refuses a value with a trailing comment, naming the key. (#126)
  `prepare-project` waits for a just-created account before granting it roles. (#127)
