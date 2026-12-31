#!/usr/bin/env bash
# Bootstrap Gojira into a cluster — everything after `terraform apply` (or
# prepare-project.sh). Inputs come from gojira.env (see gojira.env.example);
# `make install` is the front door, this script is what it runs.
#
#   cp gojira.env.example gojira.env && $EDITOR gojira.env && make install
#   # or, values in the environment instead of the file:
#   PROJECT=my-sandbox GOJIRA_GITHUB_APP_ID=1234567 \
#   GOJIRA_GITHUB_APP_PEM=./github-app.pem ./scripts/bootstrap.sh
#
# Optional front door (IAP + HTTPS LB; see deploy/ingress/):
#   GOJIRA_HOSTNAME=gojira.example.com     enables the ingress step
#   GOJIRA_IAP_MEMBERS=domain:example.com  comma-separated IAP accessor grants
#   GOJIRA_ALLOWED_DOMAIN / GOJIRA_ALLOWED_EMAILS  Gojira's own allowlist —
#                                          auth: turns on only with a hostname
# After it provisions, point DNS (A record) at the printed static IP.
#
# What it does, in order (each step idempotent — rerun freely):
#   0. preflight                  (scripts/preflight.sh --fix: tools, project,
#                                  cluster DNS access, App id + pem)
#   1. cluster credentials        (gcloud get-credentials)
#   2. the image                  (a checkout at a release tag copies the
#                                  published image, scripts/image.sh; anything
#                                  else builds on Cloud Build, named after the
#                                  nearest release tag; pinned by digest either way)
#   3. namespace + Gojira secret  (App id + pem you supply; webhook secret and
#                                  API token minted here, preserved on rerun)
#      + gojira-install ConfigMap (the optional knobs, as pod env — the
#                                  committed configmap.yaml interpolates them)
#   4. render + apply deploy/     (placeholders filled in a temp copy; your
#                                  working tree stays clean)
#   5. wait for the pod, print the image it runs, how to reach the UI + the
#      minted secrets
#   6. (only with GOJIRA_HOSTNAME) static IP, ingress with IAP on (Google's
#      managed sign-in client), IAP accessor grants
#
# It deliberately does NOT read terraform state: every value is derived from
# PROJECT/REGION and the conventions in terraform/ (GSA `gojira@<project>`,
# AR repo `gojira`, cluster `gojira-sandbox`), so it runs from any machine —
# terraform can live on a different one.

set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$REPO_ROOT/scripts/env.sh"

# --- inputs -------------------------------------------------------------------
PROJECT="${PROJECT:?set PROJECT in gojira.env (or the environment)}"
REGION="${REGION:-us-central1}"
CLUSTER="${CLUSTER:-gojira-sandbox}"
# NB: no apostrophes in :? messages — inside ${VAR:?...} a quote character
# starts a quote context even within double quotes and eats the script.
# The GitHub App: both or neither. Neither is an install with no GitHub org,
# where every app is deployed from its contract (issue #198) and a repository
# is refused with a sentence; set both on a later run to connect repositories.
APP_ID="${GOJIRA_GITHUB_APP_ID:-}"
PEM="${GOJIRA_GITHUB_APP_PEM:-}"
if [ -n "$APP_ID$PEM" ]; then
  [ -n "$APP_ID" ] && [ -n "$PEM" ] || { echo "error: set GOJIRA_GITHUB_APP_ID and GOJIRA_GITHUB_APP_PEM together, or neither (no GitHub App)" >&2; exit 1; }
  [ -f "$PEM" ] || { echo "error: pem not found at $PEM" >&2; exit 1; }
fi

AR_PATH="${REGION}-docker.pkg.dev/${PROJECT}/gojira"
GSA="gojira@${PROJECT}.iam.gserviceaccount.com"

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

for tool in gcloud kubectl openssl; do
  command -v "$tool" >/dev/null || { echo "error: $tool not installed" >&2; exit 1; }
done

step "0/5 preflight"
PROJECT="$PROJECT" REGION="$REGION" CLUSTER="$CLUSTER" "$REPO_ROOT/scripts/preflight.sh" --fix

step "1/5 cluster credentials ($CLUSTER @ $PROJECT/$REGION)"
# GOJIRA_DNS_ENDPOINT=1: reach a private-endpoint cluster over GKE's
# IAM-authenticated DNS endpoint (brownfield clusters often have no public
# endpoint and a VPN-only private one; the operator machine may be on
# neither). Requires allowExternalTraffic on the cluster's dnsEndpointConfig.
# GOJIRA_CLUSTER_ACCESS=internal: this machine is inside the cluster's network
# (VPN); use the private endpoint and leave the DNS endpoint closed.
case "${GOJIRA_CLUSTER_ACCESS:-}" in
  internal) ENDPOINT_FLAG=--internal-ip ;;
  *) ENDPOINT_FLAG="${GOJIRA_DNS_ENDPOINT:+--dns-endpoint}" ;;
esac
gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT" \
  ${ENDPOINT_FLAG:-}

step "2/5 the image: a published release copied in, or a build"
# The pod runs the image by digest (step 4): a tag says which build a person
# meant, the digest is the receipt — the rule Gojira applies to every app it
# deploys (#37), applied to Gojira itself (prod ran a bare ":dev" for two
# months, 2026-11-13). ":dev" stays as a floating alias of the latest for
# anything that reads it. Releases are cut with `make release VERSION=vX.Y.Z`
# (scripts/release.sh); the tag publishes ghcr.io/tenishai/gojira:vX.Y.Z
# (release.yml), and a checkout at that tag copies it (scripts/image.sh) rather
# than building: minutes, and the same bytes every install of the release runs.
# A checkout between releases, with changes, or at a tag not yet published
# builds on Cloud Build, named after the checkout — the nearest release tag
# plus the distance and commit (v1.2.0-3-gc21f2ce21f21), or the bare commit
# before any tag exists; the package inside reads its version from the same
# tags at build time (issue #169), so the two agree. Tags are fetched first so
# a clone that predates them still names its build after one. Untracked files
# do not make a tree dirty: gojira.env and the operator's notes live beside the
# checkout. GOJIRA_IMAGE_SOURCE=build forces the build.
. "$REPO_ROOT/scripts/image.sh"
RELEASES="${GOJIRA_RELEASES:-ghcr.io/tenishai/gojira}"
read -r IMAGE_SOURCE IMAGE_TAG IMAGE_WHY <<<"$(gojira_image_source "$REPO_ROOT" "$RELEASES")"
if [ "$IMAGE_SOURCE" = copy ]; then
  PUBLISHED_DIGEST="$IMAGE_WHY"
  echo "image: copying ${RELEASES}:${IMAGE_TAG}@${PUBLISHED_DIGEST} (the published release; no build)"
  # crane, as the pod's own copy_image does: the registry host logged into
  # with this account's token, the public source needs none.
  gcloud auth print-access-token --project "$PROJECT" 2>/dev/null \
    | crane auth login "${REGION}-docker.pkg.dev" -u oauth2accesstoken --password-stdin >/dev/null
  copy_release_image "${RELEASES}:${IMAGE_TAG}@${PUBLISHED_DIGEST}" "${AR_PATH}/gojira:${IMAGE_TAG}"
else
  echo "image: building on Cloud Build — ${IMAGE_WHY}"
  gcloud services enable cloudbuild.googleapis.com --project "$PROJECT" --quiet
  cloud_build_image
fi
gcloud artifacts docker tags add "${AR_PATH}/gojira:${IMAGE_TAG}" "${AR_PATH}/gojira:dev" \
  --project "$PROJECT" --quiet
# `tags list` is pure Artifact Registry (describe pays Container Analysis's
# toll, #47); its tag: filter is a prefix match, so select the exact tag here.
IMAGE_DIGEST="$(gcloud artifacts docker tags list "${AR_PATH}/gojira" --filter="tag:${IMAGE_TAG}" \
  --format='value(tag,version)' --project "$PROJECT" 2>/dev/null | awk -v t="$IMAGE_TAG" '$1==t{print $2; exit}')"
[ -n "$IMAGE_DIGEST" ] || { echo "error: the registry holds no digest for ${AR_PATH}/gojira:${IMAGE_TAG}" >&2; exit 1; }
if [ "${IMAGE_SOURCE:-build}" = copy ] && [ "$IMAGE_DIGEST" != "${PUBLISHED_DIGEST:-}" ]; then
  echo "error: the copy of ${IMAGE_TAG} reads back as ${IMAGE_DIGEST}, not the published ${PUBLISHED_DIGEST}" >&2; exit 1
fi
IMAGE_REF="${AR_PATH}/gojira:${IMAGE_TAG}@${IMAGE_DIGEST}"
IMAGE_WORD=built; [ "${IMAGE_SOURCE:-build}" = copy ] && IMAGE_WORD=copied
echo "${IMAGE_WORD} ${IMAGE_REF}"

step "3/5 namespace + Gojira secret"
kubectl create namespace gojira --dry-run=client -o yaml | kubectl apply -f -
# Two secrets Gojira mints for you, preserved across reruns: the webhook
# secret (you paste it into the GitHub App) and the API token that gates the
# /api/v1 onboarding API (the pod refuses to boot without one — configmap.yaml).
# tests/test_deploy_contract.py keeps this list in step with deployment.yaml.
existing_key() { kubectl -n gojira get secret gojira-github-app -o jsonpath="{.data.$1}" 2>/dev/null | base64 -d || true; }
WEBHOOK_SECRET="$(existing_key webhook_secret)"; WEBHOOK_SECRET="${WEBHOOK_SECRET:-$(openssl rand -hex 32)}"
API_TOKEN="$(existing_key api_token)";           API_TOKEN="${API_TOKEN:-$(openssl rand -hex 32)}"
if [ -z "$PEM" ] && [ -n "$(existing_key private_key)" ]; then
  # A rerun from a gojira.env that lost its App lines would take the App away.
  echo "error: this install has a GitHub App (its key is in the gojira-github-app Secret); set GOJIRA_GITHUB_APP_ID and GOJIRA_GITHUB_APP_PEM in gojira.env" >&2
  exit 1
fi
# (the +-guard: macOS bash 3.2 calls an empty array unbound under set -u)
KEY_ARG=(); [ -n "$PEM" ] && KEY_ARG=(--from-file=private_key="$PEM")
kubectl -n gojira create secret generic gojira-github-app \
  --from-literal=app_id="$APP_ID" \
  --from-literal=webhook_secret="$WEBHOOK_SECRET" \
  --from-literal=api_token="$API_TOKEN" \
  ${KEY_ARG[@]+"${KEY_ARG[@]}"} \
  --dry-run=client -o yaml | kubectl apply -f -
[ -n "$APP_ID" ] || echo "no GitHub App: apps are deployed from their contracts; repositories are refused"

# The optional knobs, handed to the pod as env; configmap.yaml's ${VAR:-default}
# lines read them. Gojira's own allowlist only arms behind a front door — the
# identity header it trusts is forgeable on a bare endpoint.
AUTH_ENABLED=false
if [ -n "${GOJIRA_HOSTNAME:-}" ] && [ -n "${GOJIRA_ALLOWED_DOMAIN:-}${GOJIRA_ALLOWED_EMAILS:-}" ]; then
  AUTH_ENABLED=true
fi
# Knobs that are often set on the cluster after the install (a new release of the
# observe job's image, the runner set): a gojira.env that never had them keeps what
# the running install has instead of blanking them (scripts/keep.sh).
. "$REPO_ROOT/scripts/keep.sh"
keep_running GOJIRA_OBSERVE_JOB_IMAGE GOJIRA_OBSERVE_CLUSTERS GOJIRA_SIZING_AGENT_IMAGE \
  GOJIRA_CI_RUNNER GOJIRA_REPO_VARIABLES
kubectl -n gojira create configmap gojira-install \
  --from-literal=GOJIRA_AUTH_ENABLED="$AUTH_ENABLED" \
  --from-literal=GOJIRA_VERSION="$IMAGE_TAG" \
  --from-literal=GOJIRA_RELEASES="$RELEASES" \
  --from-literal=GOJIRA_ALLOWED_DOMAIN="${GOJIRA_ALLOWED_DOMAIN:-}" \
  --from-literal=GOJIRA_ALLOWED_EMAILS="${GOJIRA_ALLOWED_EMAILS:-}" \
  --from-literal=GOJIRA_NAMESPACE_LABELS="${GOJIRA_NAMESPACE_LABELS:-}" \
  --from-literal=GOJIRA_DEFAULT_ARCH="${GOJIRA_DEFAULT_ARCH:-}" \
  --from-literal=GOJIRA_DEFAULT_NODE_SELECTOR="${GOJIRA_DEFAULT_NODE_SELECTOR:-}" \
  --from-literal=GOJIRA_ENVIRONMENT_CLUSTERS="${GOJIRA_ENVIRONMENT_CLUSTERS:-}" \
  --from-literal=GOJIRA_GRANTABLE_ROLES="${GOJIRA_GRANTABLE_ROLES:-}" \
  --from-literal=GOJIRA_GRANTABLE_CLUSTER_ROLES="${GOJIRA_GRANTABLE_CLUSTER_ROLES:-}" \
  --from-literal=GOJIRA_SIZING_AGENT_IMAGE="${GOJIRA_SIZING_AGENT_IMAGE:-}" \
  --from-literal=GOJIRA_OBSERVE_JOB_IMAGE="${GOJIRA_OBSERVE_JOB_IMAGE:-}" \
  --from-literal=GOJIRA_OBSERVE_CLUSTERS="${GOJIRA_OBSERVE_CLUSTERS:-}" \
  --from-literal=GOJIRA_DRIFT_ENABLED="${GOJIRA_DRIFT_ENABLED:-true}" \
  --from-literal=GOJIRA_CI_RUNNER="${GOJIRA_CI_RUNNER:-}" \
  --from-literal=GOJIRA_REPO_VARIABLES="${GOJIRA_REPO_VARIABLES:-}" \
  --dry-run=client -o yaml | kubectl apply -f -

step "4/5 render + apply manifests (temp copy — your tree stays clean)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -r "$REPO_ROOT/deploy/." "$TMP/"
sed -i.bak "s#REPLACE_GSA_EMAIL#${GSA}#" "$TMP/serviceaccount.yaml"
sed -i.bak "s#REPLACE_AR_PATH#${AR_PATH}#" "$TMP/kustomization.yaml"
sed -i.bak "s#REPLACE_IMAGE_TAG#${IMAGE_TAG}@${IMAGE_DIGEST}#" "$TMP/kustomization.yaml"
rm -f "$TMP"/*.bak
kubectl apply -k "$TMP"

step "5/5 wait for Gojira to come up on ${IMAGE_TAG}"
# The pod template names the image by digest, so a new build is a manifest
# change and the apply above rolls it; the same build is a no-op and the pod
# already running it stays. (Until 2026-11-13 the tag was mutable and this
# step compared registry and pod digests by hand to restart — #37's shape on
# our own install, found 2026-09-25.)
kubectl -n gojira rollout status deploy/gojira --timeout=300s

if [ -n "${GOJIRA_HOSTNAME:-}" ]; then
  step "6 (optional) front door: IAP + HTTPS LB for $GOJIRA_HOSTNAME"
  IP_NAME="gojira-ingress-ip"
  gcloud compute addresses describe "$IP_NAME" --global --project "$PROJECT" >/dev/null 2>&1 \
    || gcloud compute addresses create "$IP_NAME" --global --project "$PROJECT"
  STATIC_IP="$(gcloud compute addresses describe "$IP_NAME" --global --project "$PROJECT" --format='value(address)')"

  TMP_ING="$(mktemp -d)"
  cp -r "$REPO_ROOT/deploy/ingress/." "$TMP_ING/"
  sed -i.bak "s#REPLACE_HOSTNAME#${GOJIRA_HOSTNAME}#" "$TMP_ING"/*.yaml
  sed -i.bak "s#REPLACE_STATIC_IP_NAME#${IP_NAME}#" "$TMP_ING"/*.yaml
  rm -f "$TMP_ING"/*.bak

  # IAP's sign-in client. New installs use Google's managed OAuth client: the
  # BackendConfig says `iap: enabled: true` and nothing more (GKE >= 1.29.4).
  # This script used to mint a client per install through the IAP OAuth Admin
  # API, which Google shut down on 2026-03-19 (issue #72). An install that
  # still holds that client's secret keeps using it: switching a live backend
  # to the managed client means recreating the backend (downtime), so that is
  # a change to make on purpose, not something a rerun does by itself.
  if kubectl -n gojira get secret gojira-iap-oauth >/dev/null 2>&1; then
    echo "iap: keeping this install's own OAuth client (secret gojira-iap-oauth)"
    cat >> "$TMP_ING/kustomization.yaml" <<'EOP'
patches:
  - target: { kind: BackendConfig, name: gojira-ui }
    patch: |-
      - op: add
        path: /spec/iap/oauthclientCredentials
        value: { secretName: gojira-iap-oauth }
EOP
  fi
  kubectl apply -k "$TMP_ING"
  rm -rf "$TMP_ING"

  # Who may pass IAP. App-level allowlisting still applies (auth: config).
  for member in $(echo "${GOJIRA_IAP_MEMBERS:-}" | tr ',' ' '); do
    gcloud iap web add-iam-policy-binding --project "$PROJECT" \
      --member="$member" --role=roles/iap.httpsResourceAccessor >/dev/null \
      && echo "iap access: $member"
  done

  cat <<EOI

front door provisioning (cert takes ~15-60 min after DNS resolves):
  1. Create an A record: ${GOJIRA_HOSTNAME} -> ${STATIC_IP}
  2. Watch: kubectl -n gojira get managedcertificate gojira-cert
  3. Gojira's allowlist: auth.enabled=${AUTH_ENABLED} (set GOJIRA_ALLOWED_DOMAIN or
     GOJIRA_ALLOWED_EMAILS in gojira.env and rerun to change it)
  4. Point your GitHub App webhook at https://${GOJIRA_HOSTNAME}/webhook/github
     and set its secret to the minted webhook secret (printed below).
EOI
fi

cat <<EOF

Gojira is running ${IMAGE_REF}. Reach the UI:

  kubectl -n gojira port-forward svc/gojira 8080:80
  open http://localhost:8080

Then register your cluster (Clusters page):
  name: ${CLUSTER}   gcp_project: ${PROJECT}   location: ${REGION}   gke_cluster: ${CLUSTER}

and connect a repo (Connect page). Full walkthrough: docs/install.md

Secrets minted for you (stable across reruns):
  webhook secret — set it on the GitHub App's webhook (Settings → Webhook):
    kubectl -n gojira get secret gojira-github-app -o jsonpath='{.data.webhook_secret}' | base64 -d; echo
  API token — Authorization: Bearer <token> for the /api/v1 onboarding API:
    kubectl -n gojira get secret gojira-github-app -o jsonpath='{.data.api_token}' | base64 -d; echo
EOF
if [ "${GOJIRA_TERRAFORM:-}" = "1" ]; then
  # The state is local to this clone; an uninstall run elsewhere cannot take
  # the cluster down and says so. Name the place while the operator is here.
  cat <<EOF

Terraform state for this install: ${TF_DIR:-$REPO_ROOT/terraform}/terraform.tfstate
  Run 'make uninstall' with that same state (this clone, or the same TF_DIR): it is what takes the cluster down.
EOF
fi
