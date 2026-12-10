#!/usr/bin/env bash
# ==============================================================================
# deploy.sh
# Pure shell deployment script for the ApexHome & Electro (FeedbackLoop) demo.
# Zero-Terraform equivalent of deploy_terraform.sh + terraform/main.tf.
# Supports both brand-new empty GCP projects and idempotent re-runs.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Execution flags
AUTO_APPROVE=false
BUILD_IMAGE=false
DEPLOY_AGENTS=true
DRY_RUN=false

# Core deployment parameters
PROJECT_ID=""
REGION=""
BQ_LOCATION=""
ARTIFACT_REPO=""
SERVICE_NAME=""
FRONTEND_IMAGE=""
OKF_REPO_ARG=""
GITHUB_DEPLOY_KEY_SECRET_ARG=""

# Service Account parameters (parity with terraform/variables.tf)
CREATE_SA=false
EXISTING_SA_EMAIL=""
SERVICE_ACCOUNT_ID="feedbackloop-app-sa"

# Cloud Run access parameters (parity with terraform/variables.tf)
INVOKER_IAM_DISABLED=true
ALLOW_PUBLIC_ALLUSERS=false
ENABLE_IAP=false
IAP_MEMBERS=()

print_usage() {
    cat <<'EOF'
Usage: ./deploy.sh --okf-repo <owner/repo|url> [OPTIONS]

Pure shell deployment script for FeedbackLoop (no Terraform required).
Requires only: gcloud, bq, python3.

Required:
      --okf-repo REPO                   GitHub repository for OKF context sync ('owner/repo' or full GitHub SSH/HTTPS URL;
                                        defaults to OKF_GITHUB_REPO env var; must have 'main' & 'new_version' branches)

Options:
  -p, --project ID                      Google Cloud Project ID (defaults to GOOGLE_CLOUD_PROJECT, GCP_PROJECT, or gcloud config)
      --region REGION                   GCP region for Cloud Run, Artifact Registry, and Vertex AI (default: us-central1)
      --bq-location LOCATION            BigQuery dataset & connection location (default: US)
      --artifact-repo REPO              Artifact Registry Docker repository ID (default: cloud-run-source-deploy)
      --service-name NAME               Cloud Run frontend service name (default: feedbackloop-frontend)
      --frontend-image URI              Pre-built container image URI for Cloud Run (skips Cloud Build when set)
      --github-deploy-key-secret NAME   Pre-existing Secret Manager secret name for GitHub SSH deploy key
                                        (defaults to GITHUB_DEPLOY_KEY_SECRET_NAME env var or 'github-deploy-key')

Service Account Options:
      --service-account EMAIL           Existing service account email for Cloud Run (defaults to Compute Engine default SA)
      --create-service-account          Create and use a dedicated service account instead of the default Compute Engine SA
      --service-account-id ID           Service account ID when --create-service-account is set (default: feedbackloop-app-sa)

Cloud Run Access Options:
      --allow-public-allusers           Bind roles/run.invoker to allUsers (default: false)
      --require-invoker-iam             Enforce Cloud Run IAM invoker checks (disables --no-invoker-iam-check)
      --enable-iap                      Enable Identity-Aware Proxy (IAP) on Cloud Run (implies --require-invoker-iam)
      --iap-member MEMBER               IAM member granted roles/iap.httpsResourceAccessor when --enable-iap is set
                                        (repeatable, e.g. --iap-member user:alice@example.com)

Execution Control:
  -y, --auto-approve                    Skip interactive confirmation prompt
      --build-image                     Force Cloud Build rebuild of the frontend container image
      --deploy-agents                   Run Vertex AI Agent Engine deploy scripts (enabled by default)
      --skip-agents                     Skip Vertex AI Agent Engine deploy scripts
      --dry-run, --plan-only            Print resolved configuration and planned steps without modifying GCP
  -h, --help                            Show this help message
EOF
}

require_arg() {
    local flag="$1"
    local val="${2:-}"
    if [[ -z "${val}" ]]; then
        echo "Error: Option '${flag}' requires a non-empty value." >&2
        print_usage >&2
        exit 1
    fi
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -p|--project)
            require_arg "$1" "${2:-}"
            PROJECT_ID="$2"
            shift 2
            ;;
        --project=*)
            PROJECT_ID="${1#*=}"
            require_arg "--project" "${PROJECT_ID}"
            shift
            ;;
        --region)
            require_arg "$1" "${2:-}"
            REGION="$2"
            shift 2
            ;;
        --region=*)
            REGION="${1#*=}"
            require_arg "--region" "${REGION}"
            shift
            ;;
        --bq-location)
            require_arg "$1" "${2:-}"
            BQ_LOCATION="$2"
            shift 2
            ;;
        --bq-location=*)
            BQ_LOCATION="${1#*=}"
            require_arg "--bq-location" "${BQ_LOCATION}"
            shift
            ;;
        --artifact-repo)
            require_arg "$1" "${2:-}"
            ARTIFACT_REPO="$2"
            shift 2
            ;;
        --artifact-repo=*)
            ARTIFACT_REPO="${1#*=}"
            require_arg "--artifact-repo" "${ARTIFACT_REPO}"
            shift
            ;;
        --service-name)
            require_arg "$1" "${2:-}"
            SERVICE_NAME="$2"
            shift 2
            ;;
        --service-name=*)
            SERVICE_NAME="${1#*=}"
            require_arg "--service-name" "${SERVICE_NAME}"
            shift
            ;;
        --frontend-image)
            require_arg "$1" "${2:-}"
            FRONTEND_IMAGE="$2"
            shift 2
            ;;
        --frontend-image=*)
            FRONTEND_IMAGE="${1#*=}"
            require_arg "--frontend-image" "${FRONTEND_IMAGE}"
            shift
            ;;
        --okf-repo)
            require_arg "$1" "${2:-}"
            OKF_REPO_ARG="$2"
            shift 2
            ;;
        --okf-repo=*)
            OKF_REPO_ARG="${1#*=}"
            require_arg "--okf-repo" "${OKF_REPO_ARG}"
            shift
            ;;
        --github-deploy-key-secret)
            require_arg "$1" "${2:-}"
            GITHUB_DEPLOY_KEY_SECRET_ARG="$2"
            shift 2
            ;;
        --github-deploy-key-secret=*)
            GITHUB_DEPLOY_KEY_SECRET_ARG="${1#*=}"
            require_arg "--github-deploy-key-secret" "${GITHUB_DEPLOY_KEY_SECRET_ARG}"
            shift
            ;;
        --service-account)
            require_arg "$1" "${2:-}"
            EXISTING_SA_EMAIL="$2"
            shift 2
            ;;
        --service-account=*)
            EXISTING_SA_EMAIL="${1#*=}"
            require_arg "--service-account" "${EXISTING_SA_EMAIL}"
            shift
            ;;
        --create-service-account)
            CREATE_SA=true
            shift
            ;;
        --service-account-id)
            require_arg "$1" "${2:-}"
            SERVICE_ACCOUNT_ID="$2"
            shift 2
            ;;
        --service-account-id=*)
            SERVICE_ACCOUNT_ID="${1#*=}"
            require_arg "--service-account-id" "${SERVICE_ACCOUNT_ID}"
            shift
            ;;
        --allow-public-allusers)
            ALLOW_PUBLIC_ALLUSERS=true
            shift
            ;;
        --require-invoker-iam|--no-invoker-iam-disabled)
            INVOKER_IAM_DISABLED=false
            shift
            ;;
        --enable-iap)
            ENABLE_IAP=true
            INVOKER_IAM_DISABLED=false
            shift
            ;;
        --iap-member)
            require_arg "$1" "${2:-}"
            IAP_MEMBERS+=("$2")
            shift 2
            ;;
        --iap-member=*)
            val="${1#*=}"
            require_arg "--iap-member" "${val}"
            IAP_MEMBERS+=("${val}")
            shift
            ;;
        -y|--auto-approve)
            AUTO_APPROVE=true
            shift
            ;;
        --build-image)
            BUILD_IMAGE=true
            shift
            ;;
        --deploy-agents)
            DEPLOY_AGENTS=true
            shift
            ;;
        --skip-agents|--no-deploy-agents)
            DEPLOY_AGENTS=false
            shift
            ;;
        --dry-run|--plan-only)
            DRY_RUN=true
            shift
            ;;
        -h|--help)
            print_usage
            exit 0
            ;;
        *)
            echo "Error: Unknown option: $1" >&2
            print_usage >&2
            exit 1
            ;;
    esac
done

# Support comma-separated IAP_MEMBERS environment variable if no --iap-member flags were passed
if [[ ${#IAP_MEMBERS[@]} -eq 0 && -n "${IAP_MEMBERS_CSV:-}" ]]; then
    IFS=',' read -r -a IAP_MEMBERS <<< "${IAP_MEMBERS_CSV}"
fi

echo "========================================================================"
echo " ApexHome & Electro Demo: Shell Automated Deployment (No Terraform)"
echo "========================================================================"

# ==============================================================================
# 1. Verify required CLI tools and GCP authentication (including ADC)
# ==============================================================================
check_command() {
    local cmd="$1"
    local hint="$2"
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        echo "Error: '${cmd}' CLI is not found in PATH." >&2
        echo "Remediation: ${hint}" >&2
        exit 1
    fi
}

check_command "gcloud"  "Install Google Cloud SDK: https://cloud.google.com/sdk/docs/install"
check_command "bq"      "Install the BigQuery CLI component via Google Cloud SDK ('gcloud components install bq')."
check_command "python3" "Install Python 3.10+: https://www.python.org/downloads/"

echo "[OK] Found gcloud:  $(gcloud version 2>/dev/null | head -n 1)"
echo "[OK] Found bq:      $(command -v bq)"
echo "[OK] Found python3: $(python3 --version)"

if [[ "${DRY_RUN}" == "false" ]]; then
    if ! gcloud auth print-access-token >/dev/null 2>&1; then
        echo "Error: gcloud CLI is not authenticated." >&2
        echo "Remediation: Run 'gcloud auth login' and try again." >&2
        exit 1
    fi
    echo "[OK] gcloud CLI authentication verified"

    if ! gcloud auth application-default print-access-token >/dev/null 2>&1; then
        echo "Error: Application Default Credentials (ADC) are not configured or have expired." >&2
        echo "Remediation: Run 'gcloud auth application-default login' (required by Python ADK deploy scripts)." >&2
        exit 1
    fi
    echo "[OK] Application Default Credentials (ADC) verified"
fi

# ==============================================================================
# 2. Resolve and validate deployment parameters
# ==============================================================================
ACTIVE_PROJECT="${PROJECT_ID}"
if [[ -z "${ACTIVE_PROJECT}" ]]; then
    ACTIVE_PROJECT="${GOOGLE_CLOUD_PROJECT:-${GCP_PROJECT:-}}"
fi
if [[ -z "${ACTIVE_PROJECT}" ]]; then
    ACTIVE_PROJECT="$(gcloud config get-value project 2>/dev/null || echo "")"
    if [[ "${ACTIVE_PROJECT}" == "(unset)" ]]; then
        ACTIVE_PROJECT=""
    fi
fi
if [[ -z "${ACTIVE_PROJECT}" ]]; then
    echo "Error: No Google Cloud Project ID detected." >&2
    echo "Specify '--project <PROJECT_ID>', export GOOGLE_CLOUD_PROJECT, or run 'gcloud config set project <PROJECT_ID>'." >&2
    exit 1
fi

REGION="${REGION:-${GCP_REGION:-us-central1}}"
BQ_LOCATION="${BQ_LOCATION:-${BQ_LOCATION_ENV:-US}}"
ARTIFACT_REPO="${ARTIFACT_REPO:-cloud-run-source-deploy}"
SERVICE_NAME="${SERVICE_NAME:-feedbackloop-frontend}"

OKF_GITHUB_REPO_RESOLVED="${OKF_REPO_ARG:-${OKF_GITHUB_REPO:-}}"
if [[ -z "${OKF_GITHUB_REPO_RESOLVED}" ]]; then
    echo "Error: Missing required OKF GitHub repository." >&2
    echo "Specify '--okf-repo <owner/repo|url>' or export OKF_GITHUB_REPO." >&2
    echo "Note: The repository must already exist with 'main' and 'new_version' branches." >&2
    echo "" >&2
    print_usage >&2
    exit 1
fi

if ! [[ "${OKF_GITHUB_REPO_RESOLVED}" =~ ^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|(git@github\.com:|https://github\.com/)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?)$ ]]; then
    echo "Error: Invalid --okf-repo value '${OKF_GITHUB_REPO_RESOLVED}'." >&2
    echo "Expected 'owner/repo' or a full GitHub SSH/HTTPS URL (e.g. 'git@github.com:owner/repo.git' or 'https://github.com/owner/repo.git')." >&2
    exit 1
fi

GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED="${GITHUB_DEPLOY_KEY_SECRET_ARG:-${GITHUB_DEPLOY_KEY_SECRET_NAME:-github-deploy-key}}"

if [[ "${CREATE_SA}" == "true" && -n "${EXISTING_SA_EMAIL}" ]]; then
    echo "Error: Cannot combine --create-service-account with --service-account." >&2
    exit 1
fi

TARGET_IMAGE_URI="${REGION}-docker.pkg.dev/${ACTIVE_PROJECT}/${ARTIFACT_REPO}/${SERVICE_NAME}:latest"
FRONTEND_IMAGE_URL="${FRONTEND_IMAGE:-${TARGET_IMAGE_URI}}"

PROJECT_NUMBER="<project-number>"
if [[ "${DRY_RUN}" == "false" ]]; then
    PROJECT_NUMBER="$(gcloud projects describe "${ACTIVE_PROJECT}" --format="value(projectNumber)" --quiet 2>/dev/null || echo "")"
    if [[ -z "${PROJECT_NUMBER}" ]]; then
        echo "Error: Unable to describe project '${ACTIVE_PROJECT}'. Ensure it exists and you have access." >&2
        exit 1
    fi
fi

compute_build_revision_hash() {
    python3 - "${SCRIPT_DIR}" <<'PYEOF'
import hashlib, json, os, sys
root = sys.argv[1]
files = {
    "dockerfile_sha": "Dockerfile",
    "app_sha": "frontend/app.py",
    "frontend_reqs_sha": "frontend/requirements.txt",
    "template_sha": "frontend/templates/index.html",
    "auditor_sha": "auditor_agent/agent.py",
    "customer_service_sha": "customer_service_agent/agent.py",
    "customer_sha": "customer_agent/agent.py",
    "frontend_agent_md_sha": "frontend/AGENT.md",
    "cs_agent_md_sha": "customer_service_agent/AGENT.md",
    "customer_agent_md_sha": "customer_agent/AGENT.md",
    "auditor_agent_md_sha": "auditor_agent/AGENT.md",
}
hashes = {}
for key, rel in files.items():
    path = os.path.join(root, rel)
    if os.path.isfile(path):
        with open(path, "rb") as f:
            hashes[key] = hashlib.sha256(f.read()).hexdigest()
    else:
        hashes[key] = ""
# Match Terraform's sha256(jsonencode(...)) compact JSON formatting (no whitespace)
print(hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest())
PYEOF
}

DEFAULT_COMPUTE_SA_EMAIL="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
if [[ "${CREATE_SA}" == "true" ]]; then
    APP_SA_EMAIL="${SERVICE_ACCOUNT_ID}@${ACTIVE_PROJECT}.iam.gserviceaccount.com"
elif [[ -n "${EXISTING_SA_EMAIL}" ]]; then
    APP_SA_EMAIL="${EXISTING_SA_EMAIL}"
else
    APP_SA_EMAIL="${DEFAULT_COMPUTE_SA_EMAIL}"
fi

AIPLATFORM_SA_EMAIL="service-${PROJECT_NUMBER}@gcp-sa-aiplatform.iam.gserviceaccount.com"
REASONING_ENGINE_SA_EMAIL="service-${PROJECT_NUMBER}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
IAP_SA_EMAIL="service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com"

BUILD_REVISION_HASH="$(compute_build_revision_hash)"

# Auto-detect whether frontend image needs to be built (missing in Artifact Registry OR source hash changed)
if [[ "${DRY_RUN}" == "false" && -z "${FRONTEND_IMAGE}" && "${BUILD_IMAGE}" == "false" ]]; then
    if ! gcloud artifacts docker images describe "${TARGET_IMAGE_URI}" --project="${ACTIVE_PROJECT}" --quiet </dev/null >/dev/null 2>&1; then
        echo "[INFO] Container image '${TARGET_IMAGE_URI}' not found in Artifact Registry. Enabling Cloud Build (--build-image)."
        BUILD_IMAGE=true
    else
        EXISTING_SERVICE_JSON="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${ACTIVE_PROJECT}" --format=json --quiet </dev/null 2>/dev/null || echo "")"
        if [[ -n "${EXISTING_SERVICE_JSON}" ]]; then
            DEPLOYED_BUILD_HASH="$(python3 -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
    envs = d.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [{}])[0].get("env", [])
    print(next((e.get("value", "") for e in envs if e.get("name") == "BUILD_REVISION_HASH"), ""))
except Exception:
    print("")
' <<< "${EXISTING_SERVICE_JSON}")"
            if [[ -n "${DEPLOYED_BUILD_HASH}" && "${DEPLOYED_BUILD_HASH}" != "${BUILD_REVISION_HASH}" ]]; then
                echo "[INFO] Frontend/agent source files changed since deployed revision (${DEPLOYED_BUILD_HASH:0:12} -> ${BUILD_REVISION_HASH:0:12}). Enabling Cloud Build (--build-image)."
                BUILD_IMAGE=true
            fi
        fi
    fi
fi

echo ""
echo "Deployment Plan Summary:"
echo "  GCP Project:        ${ACTIVE_PROJECT} (number: ${PROJECT_NUMBER})"
echo "  Region:             ${REGION}"
echo "  BigQuery Location:  ${BQ_LOCATION}"
echo "  Artifact Repo:      ${ARTIFACT_REPO}"
echo "  Cloud Run Service:  ${SERVICE_NAME}"
echo "  Frontend Image:     ${FRONTEND_IMAGE_URL} (build via Cloud Build: ${BUILD_IMAGE})"
echo "  App Service Acct:   ${APP_SA_EMAIL} (create new: ${CREATE_SA})"
echo "  OKF GitHub Repo:    ${OKF_GITHUB_REPO_RESOLVED}"
echo "  Deploy Key Secret:  ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"
echo "  Deploy Agents:      ${DEPLOY_AGENTS}"
echo "  Cloud Run Access:   iap=${ENABLE_IAP}, invoker_iam_disabled=${INVOKER_IAM_DISABLED}, allow_public_allusers=${ALLOW_PUBLIC_ALLUSERS}"
if [[ "${ENABLE_IAP}" == "true" && ${#IAP_MEMBERS[@]} -gt 0 ]]; then
    echo "  IAP Members:        ${IAP_MEMBERS[*]}"
fi

if [[ "${DRY_RUN}" == "true" ]]; then
    echo ""
    echo "Planned Steps (--dry-run):"
    echo "  1. Enable required GCP APIs (17 base APIs$( [[ "${ENABLE_IAP}" == "true" ]] && echo " + iap.googleapis.com" ))."
    echo "  2. Configure App Service Account (${APP_SA_EMAIL}), project IAM roles, Secret Manager access, and Vertex AI service identity."
    echo "  3. Provision BigQuery datasets ('agent_telemetry', 'demo'), table 'demo.customer_ratings', and '${BQ_LOCATION}.gemini' Cloud Resource connection."
    echo "  4. Ensure Artifact Registry Docker repo '${ARTIFACT_REPO}' and build frontend image if needed (build=${BUILD_IMAGE})."
    echo "  5. Deploy Vertex AI Agent Engine agents (deploy_agents=${DEPLOY_AGENTS}), bind Reasoning Engine SA IAM roles, and resolve Agent IDs."
    echo "  6. Deploy Cloud Run frontend service '${SERVICE_NAME}' with all environment variables, BUILD_REVISION_HASH, and access policy."
    echo ""
    echo "[OK] Dry-run completed. No GCP resources were modified."
    exit 0
fi

# Preflight check: verify pre-existing Secret Manager secret & enabled version
if ! gcloud secrets describe "${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
    echo "" >&2
    echo "Error: Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' was not found in project '${ACTIVE_PROJECT}'." >&2
    echo "This script does not create secrets or upload key material. Pre-create the secret and add an enabled version first:" >&2
    echo "" >&2
    echo "  gcloud services enable secretmanager.googleapis.com --project=${ACTIVE_PROJECT}" >&2
    echo "  gcloud secrets create ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED} \\" >&2
    echo "    --replication-policy=\"automatic\" \\" >&2
    echo "    --project=${ACTIVE_PROJECT}" >&2
    echo "  gcloud secrets versions add ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED} \\" >&2
    echo "    --data-file=/path/to/id_ed25519 \\" >&2
    echo "    --project=${ACTIVE_PROJECT}" >&2
    exit 1
fi

ENABLED_SECRET_VERSION="$(gcloud secrets versions list "${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" \
    --project="${ACTIVE_PROJECT}" \
    --filter="state=ENABLED" \
    --limit=1 \
    --format="value(name)" \
    --quiet </dev/null 2>/dev/null || echo "")"
if [[ -z "${ENABLED_SECRET_VERSION}" ]]; then
    echo "" >&2
    echo "Error: Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' in project '${ACTIVE_PROJECT}' has no enabled version." >&2
    echo "Add an enabled version with your GitHub SSH deploy key before deploying:" >&2
    echo "" >&2
    echo "  gcloud secrets versions add ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED} \\" >&2
    echo "    --data-file=/path/to/id_ed25519 \\" >&2
    echo "    --project=${ACTIVE_PROJECT}" >&2
    exit 1
fi
echo "[OK] Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' verified (enabled version present)"

if [[ "${AUTO_APPROVE}" == "false" ]]; then
    echo ""
    read -r -p "Do you want to proceed with this deployment? [y/N] " REPLY
    case "${REPLY}" in
        [yY]|[yY][eE][sS])
            ;;
        *)
            echo "Deployment cancelled by user."
            exit 0
            ;;
    esac
fi

export GOOGLE_CLOUD_PROJECT="${ACTIVE_PROJECT}"
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
gcloud config set project "${ACTIVE_PROJECT}" --quiet </dev/null >/dev/null 2>&1 || true

# ==============================================================================
# Helper functions
# ==============================================================================
# Runs a resource-creation command and treats "already exists" (ALREADY_EXISTS / 409)
# as non-fatal so re-runs, stale pre-checks, or race conditions do not fail the
# deployment, while still failing fast on all other errors.
run_create_idempotent() {
    local resource_label="$1"
    shift
    local output=""
    local status=0
    output="$("$@" </dev/null 2>&1)" || status=$?
    if [[ ${status} -eq 0 ]]; then
        return 0
    fi
    if printf '%s' "${output}" | grep -Eiq 'already[[:space:]_-]*exists|alreadyExists|HTTP(Error)?[[:space:]]+409|(status|code)[[:space:]]*[:=]?[[:space:]]*409'; then
        echo "    ${resource_label} already exists (continuing)."
        return 0
    fi
    echo "Error: Failed to create ${resource_label} (exit code ${status}):" >&2
    if [[ -n "${output}" ]]; then
        printf '%s\n' "${output}" >&2
    fi
    return "${status}"
}

bind_project_role() {
    local member="$1"
    local role="$2"
    gcloud projects add-iam-policy-binding "${ACTIVE_PROJECT}" \
        --member="${member}" \
        --role="${role}" \
        --condition=None \
        --quiet </dev/null >/dev/null
}

bind_secret_accessor() {
    local member="$1"
    gcloud secrets add-iam-policy-binding "${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" \
        --project="${ACTIVE_PROJECT}" \
        --member="${member}" \
        --role="roles/secretmanager.secretAccessor" \
        --condition=None \
        --quiet </dev/null >/dev/null
}

# Materializes a Google-managed service agent (e.g. aiplatform.googleapis.com, iap.googleapis.com)
# directly via the Service Usage REST API so 'gcloud beta' component installation is never required.
ensure_service_identity() {
    local service_name="$1"
    python3 - "${ACTIVE_PROJECT}" "${service_name}" <<'PYEOF' || true
import json, subprocess, sys, time, urllib.request
proj, svc = sys.argv[1], sys.argv[2]
try:
    tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True).strip()
    if not tok or tok == "fake-token":
        sys.exit(0)
    url = f"https://serviceusage.googleapis.com/v1beta1/projects/{proj}/services/{svc}:generateServiceIdentity"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        op = json.loads(resp.read().decode("utf-8"))
    op_name = op.get("name", "")
    for _ in range(15):
        if op.get("done") or not op_name or "DONE_OPERATION" in op_name:
            break
        time.sleep(2)
        poll_req = urllib.request.Request(
            f"https://serviceusage.googleapis.com/v1/{op_name}",
            headers={"Authorization": f"Bearer {tok}"},
        )
        with urllib.request.urlopen(poll_req, timeout=15) as poll_resp:
            op = json.loads(poll_resp.read().decode("utf-8"))
except Exception:
    pass
PYEOF
}

bind_reasoning_engine_iam() {
    echo "--> Binding IAM roles to Reasoning Engine Service Agent (${REASONING_ENGINE_SA_EMAIL})..."
    local re_roles=(
        "roles/aiplatform.user"
        "roles/bigquery.dataEditor"
        "roles/bigquery.jobUser"
        "roles/bigquery.connectionUser"
        "roles/secretmanager.secretAccessor"
        "roles/storage.objectAdmin"
        "roles/serviceusage.serviceUsageConsumer"
        "roles/cloudtrace.agent"
        "roles/logging.logWriter"
    )
    local role
    for role in "${re_roles[@]}"; do
        bind_project_role "serviceAccount:${REASONING_ENGINE_SA_EMAIL}" "${role}"
    done
    bind_secret_accessor "serviceAccount:${REASONING_ENGINE_SA_EMAIL}"
    echo "[OK] Reasoning Engine Service Agent IAM bindings applied"
}

CS_AGENT_ID=""
CUST_AGENT_ID=""
AUD_AGENT_ID=""
HAS_REASONING_ENGINES="false"

resolve_agent_ids() {
    local parsed
    parsed="$(python3 - "${ACTIVE_PROJECT}" "${REGION}" <<'PYEOF'
import json, subprocess, sys, urllib.parse, urllib.request
proj = sys.argv[1]
region = sys.argv[2]
try:
    tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], stderr=subprocess.DEVNULL, text=True).strip()
    base_url = f"https://{region}-aiplatform.googleapis.com/v1beta1/projects/{proj}/locations/{region}/reasoningEngines"
    engines = []
    page_token = ""
    saw_field = False
    while True:
        url = f"{base_url}?{urllib.parse.urlencode({'pageToken': page_token})}" if page_token else base_url
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        if "reasoningEngines" in d:
            saw_field = True
            engines.extend(d.get("reasoningEngines", []))
        page_token = d.get("nextPageToken", "")
        if not page_token:
            break
    has_re = "true" if saw_field and len(engines) > 0 else "false"
    by_name = {r.get("displayName"): r.get("name", "").split("/")[-1] for r in engines if r.get("displayName")}
    print(f"{has_re}|{by_name.get('customer_service_agent','')}|{by_name.get('customer_agent','')}|{by_name.get('auditor_agent','')}")
except Exception:
    print("false|||")
PYEOF
)"
    IFS='|' read -r HAS_REASONING_ENGINES CS_AGENT_ID CUST_AGENT_ID AUD_AGENT_ID <<< "${parsed}"
}

compute_agent_reqs_hash() {
    python3 - "${SCRIPT_DIR}" <<'PYEOF'
import hashlib, json, os, sys
root = sys.argv[1]
rels = [
    "customer_service_agent/requirements.txt",
    "customer_agent/requirements.txt",
    "auditor_agent/requirements.txt",
]
hashes = {}
for rel in rels:
    p = os.path.join(root, rel)
    hashes[rel] = hashlib.sha256(open(p, "rb").read()).hexdigest() if os.path.isfile(p) else ""
print(hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest())
PYEOF
}

AGENT_PYTHON=""
prepare_agent_python() {
    local reqs_hash
    reqs_hash="$(compute_agent_reqs_hash)"
    local stamp_file="${SCRIPT_DIR}/.venv/.feedbackloop_reqs_sha"
    local import_check="import vertexai, google.adk.cli.cli_tools_click, google.cloud.bigquery, google.cloud.secretmanager, google.genai"

    # 1. Reuse existing .venv if healthy, all required packages import, and requirements.txt hashes match
    if [[ -x "${SCRIPT_DIR}/.venv/bin/python3" && -x "${SCRIPT_DIR}/.venv/bin/pip" && -x "${SCRIPT_DIR}/.venv/bin/adk" ]]; then
        if "${SCRIPT_DIR}/.venv/bin/python3" -c "${import_check}" >/dev/null 2>&1; then
            local recorded_hash=""
            if [[ -f "${stamp_file}" ]]; then
                recorded_hash="$(cat "${stamp_file}" 2>/dev/null || echo "")"
            else
                printf '%s\n' "${reqs_hash}" > "${stamp_file}"
                recorded_hash="${reqs_hash}"
            fi
            if [[ "${recorded_hash}" == "${reqs_hash}" ]]; then
                echo "[OK] Reusing existing .venv Python & ADK CLI"
                AGENT_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
                return 0
            fi
            echo "--> Agent requirements.txt changed; updating .venv packages..."
        fi
    fi

    # 2. Reuse system/active environment if .venv is absent and both ADK CLI + all Python deps are installed
    if [[ ! -d "${SCRIPT_DIR}/.venv" ]] && command -v adk >/dev/null 2>&1 && python3 -c "${import_check}" >/dev/null 2>&1; then
        echo "[OK] Reusing pre-installed Python & ADK CLI from PATH (no .venv needed)"
        AGENT_PYTHON="$(command -v python3)"
        return 0
    fi

    # 3. Create (or self-heal partial) .venv and install with --no-cache-dir
    echo "--> Preparing lightweight .venv for Vertex AI Agent Engine deployment (--no-cache-dir)..."
    if [[ ! -x "${SCRIPT_DIR}/.venv/bin/python3" || ! -x "${SCRIPT_DIR}/.venv/bin/pip" ]]; then
        rm -rf "${SCRIPT_DIR}/.venv"
        python3 -m venv "${SCRIPT_DIR}/.venv"
    fi
    PIP_NO_CACHE_DIR=1 "${SCRIPT_DIR}/.venv/bin/pip" install --no-cache-dir -q --upgrade pip
    PIP_NO_CACHE_DIR=1 "${SCRIPT_DIR}/.venv/bin/pip" install --no-cache-dir -q \
        -r "${SCRIPT_DIR}/customer_service_agent/requirements.txt" \
        -r "${SCRIPT_DIR}/customer_agent/requirements.txt" \
        -r "${SCRIPT_DIR}/auditor_agent/requirements.txt"
    printf '%s\n' "${reqs_hash}" > "${stamp_file}"
    AGENT_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
    echo "[OK] Agent deployment environment ready"
}

# ==============================================================================
# 3. Step 1: Enable Required GCP APIs
# ==============================================================================
echo ""
echo "--> Step 1/6: Enabling required Google Cloud APIs..."
REQUIRED_APIS=(
    "aiplatform.googleapis.com"
    "run.googleapis.com"
    "secretmanager.googleapis.com"
    "bigquery.googleapis.com"
    "bigqueryconnection.googleapis.com"
    "bigquerystorage.googleapis.com"
    "cloudbuild.googleapis.com"
    "artifactregistry.googleapis.com"
    "cloudresourcemanager.googleapis.com"
    "compute.googleapis.com"
    "iam.googleapis.com"
    "serviceusage.googleapis.com"
    "storage.googleapis.com"
    "logging.googleapis.com"
    "monitoring.googleapis.com"
    "cloudtrace.googleapis.com"
    "telemetry.googleapis.com"
)
if [[ "${ENABLE_IAP}" == "true" ]]; then
    REQUIRED_APIS+=("iap.googleapis.com")
fi

gcloud services enable "${REQUIRED_APIS[@]}" --project="${ACTIVE_PROJECT}" --quiet
echo "[OK] Required APIs enabled"

# ==============================================================================
# 4. Step 2: Service Account & IAM Roles
# ==============================================================================
echo ""
echo "--> Step 2/6: Configuring Service Account and IAM roles..."
if [[ "${CREATE_SA}" == "true" ]]; then
    if ! gcloud iam service-accounts describe "${APP_SA_EMAIL}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
        echo "    Creating dedicated service account '${SERVICE_ACCOUNT_ID}'..."
        run_create_idempotent "Service account '${APP_SA_EMAIL}'" \
            gcloud iam service-accounts create "${SERVICE_ACCOUNT_ID}" \
                --display-name="FeedbackLoop Application Service Account" \
                --description="Dedicated service account for FeedbackLoop Cloud Run and Vertex AI agents" \
                --project="${ACTIVE_PROJECT}" \
                --quiet
    else
        echo "    Service account '${APP_SA_EMAIL}' already exists."
    fi
fi

APP_SA_ROLES=(
    "roles/secretmanager.secretAccessor"
    "roles/aiplatform.user"
    "roles/serviceusage.serviceUsageConsumer"
    "roles/run.invoker"
    "roles/storage.admin"
    "roles/artifactregistry.writer"
    "roles/logging.logWriter"
    "roles/cloudbuild.builds.builder"
)
for role in "${APP_SA_ROLES[@]}"; do
    bind_project_role "serviceAccount:${APP_SA_EMAIL}" "${role}"
done
bind_secret_accessor "serviceAccount:${APP_SA_EMAIL}"
echo "[OK] Application Service Account (${APP_SA_EMAIL}) IAM roles configured"

# If using a custom App SA while Cloud Build is enabled, ensure the default Compute Engine SA
# (used by 'gcloud builds submit') also has Cloud Build & Artifact Registry permissions.
if [[ "${BUILD_IMAGE}" == "true" && -z "${FRONTEND_IMAGE}" && "${APP_SA_EMAIL}" != "${DEFAULT_COMPUTE_SA_EMAIL}" ]]; then
    if gcloud iam service-accounts describe "${DEFAULT_COMPUTE_SA_EMAIL}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
        CLOUD_BUILD_SA_ROLES=(
            "roles/serviceusage.serviceUsageConsumer"
            "roles/storage.admin"
            "roles/artifactregistry.writer"
            "roles/logging.logWriter"
            "roles/cloudbuild.builds.builder"
        )
        for cb_role in "${CLOUD_BUILD_SA_ROLES[@]}"; do
            bind_project_role "serviceAccount:${DEFAULT_COMPUTE_SA_EMAIL}" "${cb_role}"
        done
        echo "[OK] Cloud Build default service account (${DEFAULT_COMPUTE_SA_EMAIL}) IAM configured"
    fi
fi

# Ensure Vertex AI Service Identity exists and grant Service Usage Consumer
ensure_service_identity "aiplatform.googleapis.com"
bind_project_role "serviceAccount:${AIPLATFORM_SA_EMAIL}" "roles/serviceusage.serviceUsageConsumer"
echo "[OK] Vertex AI Service Agent (${AIPLATFORM_SA_EMAIL}) IAM configured"

# ==============================================================================
# 5. Step 3: BigQuery Datasets, Table & Vertex AI Connection
# ==============================================================================
echo ""
echo "--> Step 3/6: Provisioning BigQuery datasets, tables, and Gemini connection..."

if ! bq --project_id="${ACTIVE_PROJECT}" show --dataset "${ACTIVE_PROJECT}:agent_telemetry" </dev/null >/dev/null 2>&1; then
    echo "    Creating BigQuery dataset 'agent_telemetry' in ${BQ_LOCATION}..."
    run_create_idempotent "BigQuery dataset 'agent_telemetry'" \
        bq --project_id="${ACTIVE_PROJECT}" --location="${BQ_LOCATION}" mk \
            --dataset \
            --description="Telemetry dataset populated by ADK 2.0 Agent Analytics Plugin" \
            --label="app:feedbackloop" \
            --label="component:telemetry" \
            "${ACTIVE_PROJECT}:agent_telemetry"
else
    echo "    BigQuery dataset 'agent_telemetry' already exists."
fi

if ! bq --project_id="${ACTIVE_PROJECT}" show --dataset "${ACTIVE_PROJECT}:demo" </dev/null >/dev/null 2>&1; then
    echo "    Creating BigQuery dataset 'demo' in ${BQ_LOCATION}..."
    run_create_idempotent "BigQuery dataset 'demo'" \
        bq --project_id="${ACTIVE_PROJECT}" --location="${BQ_LOCATION}" mk \
            --dataset \
            --description="Customer ratings and feedback dataset for ApexHome & Electro demo" \
            --label="app:feedbackloop" \
            --label="component:ratings" \
            "${ACTIVE_PROJECT}:demo"
else
    echo "    BigQuery dataset 'demo' already exists."
fi

if ! bq --project_id="${ACTIVE_PROJECT}" show "${ACTIVE_PROJECT}:demo.customer_ratings" </dev/null >/dev/null 2>&1; then
    echo "    Creating BigQuery table 'demo.customer_ratings'..."
    run_create_idempotent "BigQuery table 'demo.customer_ratings'" \
        bq --project_id="${ACTIVE_PROJECT}" mk \
            --table \
            --description="Customer post-conversation evaluation ratings (1-5) and feedback" \
            --label="app:feedbackloop" \
            "${ACTIVE_PROJECT}:demo.customer_ratings" \
            "customer_id:INTEGER,customer_name:STRING,rating:INTEGER,description:STRING,timestamp:DATETIME"
else
    echo "    BigQuery table 'demo.customer_ratings' already exists."
fi

if ! bq --project_id="${ACTIVE_PROJECT}" show --connection --location="${BQ_LOCATION}" "${ACTIVE_PROJECT}.${BQ_LOCATION}.gemini" </dev/null >/dev/null 2>&1; then
    echo "    Creating BigQuery Cloud Resource connection '${BQ_LOCATION}.gemini'..."
    run_create_idempotent "BigQuery connection '${BQ_LOCATION}.gemini'" \
        bq mk --connection \
            --location="${BQ_LOCATION}" \
            --project_id="${ACTIVE_PROJECT}" \
            --connection_type=CLOUD_RESOURCE \
            --display_name="Vertex AI Gemini Connection" \
            --description="Cloud Resource connection for BigQuery AI.IF / AI.GENERATE / AI.CLASSIFY / AI.SCORE queries" \
            gemini
else
    echo "    BigQuery connection '${BQ_LOCATION}.gemini' already exists."
fi

BQ_CONN_JSON="$(bq --project_id="${ACTIVE_PROJECT}" show --format=prettyjson --connection --location="${BQ_LOCATION}" "${ACTIVE_PROJECT}.${BQ_LOCATION}.gemini" </dev/null)"
BQ_CONN_SA="$(python3 -c 'import json, sys; d = json.loads(sys.stdin.read()); print(d.get("cloudResource", {}).get("serviceAccountId", ""))' <<< "${BQ_CONN_JSON}")"
if [[ -z "${BQ_CONN_SA}" ]]; then
    echo "Error: Failed to retrieve serviceAccountId for BigQuery connection '${BQ_LOCATION}.gemini'." >&2
    exit 1
fi
bind_project_role "serviceAccount:${BQ_CONN_SA}" "roles/aiplatform.user"
echo "[OK] BigQuery datasets, table, and Gemini connection (${BQ_CONN_SA}) ready"

# ==============================================================================
# 6. Step 4: Artifact Registry & Frontend Container Build
# ==============================================================================
echo ""
echo "--> Step 4/6: Provisioning Artifact Registry and frontend container image..."

if ! gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location="${REGION}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
    echo "    Creating Artifact Registry Docker repository '${ARTIFACT_REPO}' in ${REGION}..."
    run_create_idempotent "Artifact Registry repository '${ARTIFACT_REPO}'" \
        gcloud artifacts repositories create "${ARTIFACT_REPO}" \
            --repository-format=docker \
            --location="${REGION}" \
            --project="${ACTIVE_PROJECT}" \
            --description="Docker repository for FeedbackLoop Cloud Run frontend" \
            --labels="app=feedbackloop" \
            --quiet
else
    echo "    Artifact Registry repository '${ARTIFACT_REPO}' already exists."
fi

if [[ "${BUILD_IMAGE}" == "true" && -z "${FRONTEND_IMAGE}" ]]; then
    echo "    Building and pushing frontend container image via Cloud Build..."
    CB_ATTEMPTS=3
    for (( cb_try=1; cb_try<=CB_ATTEMPTS; cb_try++ )); do
        if gcloud builds submit \
            --project="${ACTIVE_PROJECT}" \
            --tag="${TARGET_IMAGE_URI}" \
            "${SCRIPT_DIR}"; then
            break
        fi
        if [[ ${cb_try} -lt ${CB_ATTEMPTS} ]]; then
            echo "    [WARN] Cloud Build attempt ${cb_try}/${CB_ATTEMPTS} failed (IAM propagation may still be in progress on a new project). Retrying in 20s..." >&2
            sleep 20
        else
            echo "Error: Cloud Build failed after ${CB_ATTEMPTS} attempts." >&2
            exit 1
        fi
    done
    echo "[OK] Built and pushed ${TARGET_IMAGE_URI}"
else
    echo "[OK] Using frontend container image: ${FRONTEND_IMAGE_URL}"
fi

# ==============================================================================
# 7. Step 5: Vertex AI Agent Engine Deployment
# ==============================================================================
echo ""
echo "--> Step 5/6: Vertex AI Agent Engine deployment & ID resolution..."

if [[ "${DEPLOY_AGENTS}" == "true" ]]; then
    prepare_agent_python

    echo "    Deploying customer_service_agent..."
    (
        cd "${SCRIPT_DIR}"
        OKF_GITHUB_REPO="${OKF_GITHUB_REPO_RESOLVED}" \
        GITHUB_DEPLOY_KEY_SECRET_NAME="${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" \
        "${AGENT_PYTHON}" customer_service_agent/deploy.py \
            --project="${ACTIVE_PROJECT}" \
            --region="${REGION}" \
            --otel_to_cloud
    )

    # First agent deployment materializes the Reasoning Engine Service Agent in new projects
    bind_reasoning_engine_iam

    echo "    Deploying customer_agent..."
    (
        cd "${SCRIPT_DIR}"
        "${AGENT_PYTHON}" customer_agent/deploy.py \
            --project="${ACTIVE_PROJECT}" \
            --region="${REGION}" \
            --otel_to_cloud
    )

    echo "    Deploying auditor_agent..."
    (
        cd "${SCRIPT_DIR}"
        OKF_GITHUB_REPO="${OKF_GITHUB_REPO_RESOLVED}" \
        GITHUB_DEPLOY_KEY_SECRET_NAME="${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" \
        "${AGENT_PYTHON}" auditor_agent/deploy.py \
            --project="${ACTIVE_PROJECT}" \
            --region="${REGION}" \
            --otel_to_cloud
    )
else
    echo "    Skipping Vertex AI Agent Engine deployment (--skip-agents)."
fi

resolve_agent_ids
if [[ "${DEPLOY_AGENTS}" == "true" ]]; then
    for (( id_try=1; id_try<=3; id_try++ )); do
        if [[ -n "${CS_AGENT_ID}" && -n "${CUST_AGENT_ID}" && -n "${AUD_AGENT_ID}" ]]; then
            break
        fi
        sleep 3
        resolve_agent_ids
    done
    if [[ -z "${CS_AGENT_ID}" || -z "${CUST_AGENT_ID}" || -z "${AUD_AGENT_ID}" ]]; then
        echo "Error: Failed to resolve all three Vertex AI Agent Engine IDs after deployment:" >&2
        echo "  customer_service_agent: ${CS_AGENT_ID:-<missing>}" >&2
        echo "  customer_agent:         ${CUST_AGENT_ID:-<missing>}" >&2
        echo "  auditor_agent:          ${AUD_AGENT_ID:-<missing>}" >&2
        exit 1
    fi
elif [[ "${HAS_REASONING_ENGINES}" == "true" ]]; then
    bind_reasoning_engine_iam
fi

echo "[OK] Resolved Agent Engine IDs:"
echo "    customer_service_agent: ${CS_AGENT_ID:-<not found>}"
echo "    customer_agent:         ${CUST_AGENT_ID:-<not found>}"
echo "    auditor_agent:          ${AUD_AGENT_ID:-<not found>}"

# ==============================================================================
# 8. Step 6: Deploy Cloud Run Frontend Service
# ==============================================================================
echo ""
echo "--> Step 6/6: Deploying Cloud Run frontend service '${SERVICE_NAME}'..."

ENV_VARS_LIST=(
    "GOOGLE_CLOUD_PROJECT=${ACTIVE_PROJECT}"
    "GCP_REGION=${REGION}"
    "GOOGLE_GENAI_USE_VERTEXAI=true"
    "GOOGLE_CLOUD_LOCATION=global"
    "VERTEX_AI_LOCATION=global"
    "OKF_GITHUB_REPO=${OKF_GITHUB_REPO_RESOLVED}"
    "GITHUB_DEPLOY_KEY_SECRET_NAME=${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"
    "CUSTOMER_SERVICE_AGENT_ID=${CS_AGENT_ID}"
    "CUSTOMER_AGENT_ID=${CUST_AGENT_ID}"
    "AUDITOR_AGENT_ID=${AUD_AGENT_ID}"
    "BUILD_REVISION_HASH=${BUILD_REVISION_HASH}"
)
ENV_VARS_SPEC="^|^$(IFS='|'; echo "${ENV_VARS_LIST[*]}")"

RUN_DEPLOY_ARGS=(
    "${SERVICE_NAME}"
    --project="${ACTIVE_PROJECT}"
    --region="${REGION}"
    --image="${FRONTEND_IMAGE_URL}"
    --service-account="${APP_SA_EMAIL}"
    --port=8080
    --cpu=1000m
    --memory=512Mi
    --no-cpu-throttling
    --timeout=300
    --max-instances=100
    --ingress=all
    --startup-probe="periodSeconds=240,timeoutSeconds=240,failureThreshold=1,tcpSocket.port=8080"
    --labels="app=feedbackloop,component=frontend"
    --set-env-vars="${ENV_VARS_SPEC}"
    --quiet
)

if [[ "${ENABLE_IAP}" == "true" ]]; then
    RUN_DEPLOY_ARGS+=(--iap --invoker-iam-check --no-allow-unauthenticated)
    gcloud run deploy "${RUN_DEPLOY_ARGS[@]}"

    echo "    Configuring IAP service identity and access bindings..."
    ensure_service_identity "iap.googleapis.com"

    gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
        --project="${ACTIVE_PROJECT}" \
        --region="${REGION}" \
        --member="serviceAccount:${IAP_SA_EMAIL}" \
        --role="roles/run.invoker" \
        --quiet </dev/null >/dev/null

    for member in "${IAP_MEMBERS[@]}"; do
        gcloud iap web add-iam-policy-binding \
            --resource-type=cloud-run \
            --region="${REGION}" \
            --service="${SERVICE_NAME}" \
            --member="${member}" \
            --role="roles/iap.httpsResourceAccessor" \
            --project="${ACTIVE_PROJECT}" \
            --quiet >/dev/null
    done
else
    if [[ "${INVOKER_IAM_DISABLED}" == "true" ]]; then
        RUN_DEPLOY_ARGS+=(--no-invoker-iam-check)
    else
        RUN_DEPLOY_ARGS+=(--invoker-iam-check)
    fi
    if [[ "${ALLOW_PUBLIC_ALLUSERS}" == "true" ]]; then
        RUN_DEPLOY_ARGS+=(--allow-unauthenticated)
    else
        RUN_DEPLOY_ARGS+=(--no-allow-unauthenticated)
    fi
    gcloud run deploy "${RUN_DEPLOY_ARGS[@]}"
fi

FRONTEND_URL="$(gcloud run services describe "${SERVICE_NAME}" \
    --region="${REGION}" \
    --project="${ACTIVE_PROJECT}" \
    --format="value(status.url)" \
    --quiet 2>/dev/null || echo "N/A")"

# ==============================================================================
# 9. Post-deploy summary
# ==============================================================================
echo ""
echo "========================================================================"
echo " Deployment Successfully Completed!"
echo "========================================================================"
echo "Public Cloud Run Frontend URL: ${FRONTEND_URL}"
echo "Cloud Run Service Name:        ${SERVICE_NAME}"
echo "Service Account:               ${APP_SA_EMAIL}"
echo "OKF GitHub Repo:               ${OKF_GITHUB_REPO_RESOLVED}"
echo "Secret Manager Deploy Key:     projects/${PROJECT_NUMBER}/secrets/${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"
echo "BigQuery Datasets:             ${ACTIVE_PROJECT}:agent_telemetry, ${ACTIVE_PROJECT}:demo"
echo "Customer Ratings Table:        ${ACTIVE_PROJECT}:demo.customer_ratings"
echo "BigQuery Gemini Connection:    projects/${ACTIVE_PROJECT}/locations/${BQ_LOCATION}/connections/gemini"
echo "Artifact Registry Repo:        ${REGION}-docker.pkg.dev/${ACTIVE_PROJECT}/${ARTIFACT_REPO}"
echo "Vertex AI Agent IDs:"
echo "  customer_service_agent:      ${CS_AGENT_ID:-N/A}"
echo "  customer_agent:              ${CUST_AGENT_ID:-N/A}"
echo "  auditor_agent:               ${AUD_AGENT_ID:-N/A}"
echo ""
echo "Verify application health:"
echo "  curl -s ${FRONTEND_URL}/health"
echo "========================================================================"
