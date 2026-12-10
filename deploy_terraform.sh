#!/usr/bin/env bash
# ==============================================================================
# deploy_terraform.sh
# Automates execution of the Terraform script deploying the FeedbackLoop demo.
# Supports both brand-new empty GCP projects and re-runs on existing projects.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TF_DIR="${SCRIPT_DIR}/terraform"
TFVARS_FILE="${TF_DIR}/terraform.tfvars"

AUTO_APPROVE=false
BUILD_IMAGE=false
DEPLOY_AGENTS=true
PLAN_ONLY=false

PROJECT_ID=""
REGION=""
BQ_LOCATION=""
ARTIFACT_REPO=""
SERVICE_NAME=""
OKF_REPO_ARG=""
GITHUB_DEPLOY_KEY_SECRET_ARG=""

print_usage() {
    cat <<'EOF'
Usage: ./deploy_terraform.sh --okf-repo <owner/repo|url> [OPTIONS]

Required:
      --okf-repo REPO                   GitHub repository for OKF context sync ('owner/repo' or full GitHub SSH/HTTPS URL;
                                        defaults to OKF_GITHUB_REPO env var or terraform.tfvars; must have 'main' & 'new_version' branches)

Options:
  -p, --project ID                      Google Cloud Project ID (defaults to GOOGLE_CLOUD_PROJECT, terraform.tfvars, or gcloud config)
      --region REGION                   GCP region for Cloud Run, Artifact Registry, and Vertex AI (default: us-central1)
      --bq-location LOCATION            BigQuery dataset & connection location (default: US)
      --artifact-repo REPO              Artifact Registry Docker repository ID (default: cloud-run-source-deploy)
      --service-name NAME               Cloud Run frontend service name (default: feedbackloop-frontend)
      --github-deploy-key-secret NAME   Pre-existing Secret Manager secret name for GitHub SSH deploy key
                                        (defaults to GITHUB_DEPLOY_KEY_SECRET_NAME env var or 'github-deploy-key')
  -y, --auto-approve                    Automatically approve and apply Terraform changes
      --build-image                     Build frontend container using Cloud Build before deploying
      --deploy-agents                   Run Vertex AI Agent Engine deploy scripts (enabled by default)
      --skip-agents                     Skip Vertex AI Agent Engine deploy scripts
      --plan-only                       Run 'terraform plan' and exit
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
        --plan-only)
            PLAN_ONLY=true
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

echo "========================================================================"
echo " ApexHome & Electro Demo: Terraform Automated Deployment"
echo "========================================================================"

# 1. Verify required CLI tools and GCP authentication (including ADC)
check_command() {
    local cmd="$1"
    local hint="$2"
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        echo "Error: '${cmd}' CLI is not found in PATH." >&2
        echo "Remediation: ${hint}" >&2
        exit 1
    fi
}

check_command "terraform" "Install Terraform >= 1.5.0: https://developer.hashicorp.com/terraform/downloads"
check_command "gcloud"    "Install Google Cloud SDK: https://cloud.google.com/sdk/docs/install"
check_command "bq"        "Install the BigQuery CLI component via Google Cloud SDK ('gcloud components install bq')."
check_command "python3"   "Install Python 3.10+: https://www.python.org/downloads/"

echo "[OK] Found Terraform: $(terraform version | head -n 1)"
echo "[OK] Found gcloud:    $(gcloud version 2>/dev/null | head -n 1)"
echo "[OK] Found bq:        $(command -v bq)"
echo "[OK] Found python3:   $(python3 --version)"

if ! gcloud auth print-access-token >/dev/null 2>&1; then
    echo "Error: gcloud CLI is not authenticated." >&2
    echo "Remediation: Run 'gcloud auth login' and try again." >&2
    exit 1
fi
echo "[OK] gcloud CLI authentication verified"

if ! gcloud auth application-default print-access-token >/dev/null 2>&1; then
    echo "Error: Application Default Credentials (ADC) are not configured or have expired." >&2
    echo "Remediation: Run 'gcloud auth application-default login' (required by Terraform and Python ADK deploy scripts)." >&2
    exit 1
fi
echo "[OK] Application Default Credentials (ADC) verified"

# Helper to read simple string values from terraform/terraform.tfvars if it exists
read_tfvar() {
    local key="$1"
    if [[ ! -f "${TFVARS_FILE}" ]]; then
        return 0
    fi
    sed -nE "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/\1/p" "${TFVARS_FILE}" | tail -n 1
}

# 2. Resolve project and non-secret deployment parameters
# Precedence: CLI flag > environment variable > terraform.tfvars > sensible default
ACTIVE_PROJECT="${PROJECT_ID}"
if [[ -z "${ACTIVE_PROJECT}" ]]; then
    ACTIVE_PROJECT="${TF_VAR_project_id:-${GOOGLE_CLOUD_PROJECT:-${GCP_PROJECT:-}}}"
fi
if [[ -z "${ACTIVE_PROJECT}" ]]; then
    ACTIVE_PROJECT="$(read_tfvar "project_id")"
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

REGION="${REGION:-${TF_VAR_region:-$(read_tfvar "region")}}"
REGION="${REGION:-us-central1}"

BQ_LOCATION="${BQ_LOCATION:-${TF_VAR_bq_location:-$(read_tfvar "bq_location")}}"
BQ_LOCATION="${BQ_LOCATION:-US}"

ARTIFACT_REPO="${ARTIFACT_REPO:-${TF_VAR_artifact_repo:-$(read_tfvar "artifact_repo")}}"
ARTIFACT_REPO="${ARTIFACT_REPO:-cloud-run-source-deploy}"

SERVICE_NAME="${SERVICE_NAME:-${TF_VAR_service_name:-$(read_tfvar "service_name")}}"
SERVICE_NAME="${SERVICE_NAME:-feedbackloop-frontend}"

OKF_GITHUB_REPO_RESOLVED="${OKF_REPO_ARG:-${OKF_GITHUB_REPO:-${TF_VAR_okf_github_repo:-$(read_tfvar "okf_github_repo")}}}"
if [[ -z "${OKF_GITHUB_REPO_RESOLVED}" ]]; then
    echo "Error: Missing required OKF GitHub repository." >&2
    echo "Specify '--okf-repo <owner/repo|url>', export OKF_GITHUB_REPO, or set 'okf_github_repo' in terraform/terraform.tfvars." >&2
    echo "Note: The repository must already exist with 'main' and 'new_version' branches." >&2
    echo "" >&2
    print_usage >&2
    exit 1
fi

GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED="${GITHUB_DEPLOY_KEY_SECRET_ARG:-${GITHUB_DEPLOY_KEY_SECRET_NAME:-${TF_VAR_github_deploy_key_secret_name:-$(read_tfvar "github_deploy_key_secret_name")}}}"
GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED="${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED:-github-deploy-key}"

export TF_VAR_okf_github_repo="${OKF_GITHUB_REPO_RESOLVED}"
export TF_VAR_github_deploy_key_secret_name="${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"

echo "[OK] Active GCP Project: ${ACTIVE_PROJECT}"
echo "[OK] Region:             ${REGION}"
echo "[OK] BigQuery Location:  ${BQ_LOCATION}"
echo "[OK] Artifact Repo:      ${ARTIFACT_REPO}"
echo "[OK] Cloud Run Service:  ${SERVICE_NAME}"
echo "[OK] OKF GitHub Repo:    ${OKF_GITHUB_REPO_RESOLVED}"
echo "[OK] Deploy Key Secret:  ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"

# 2b. Preflight check: verify pre-existing Secret Manager secret & enabled version
if ! gcloud secrets describe "${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
    echo "Error: Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' was not found in project '${ACTIVE_PROJECT}'." >&2
    echo "Terraform does not create secrets or upload key material. Pre-create the secret and add an enabled version first:" >&2
    echo "" >&2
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
    echo "Error: Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' in project '${ACTIVE_PROJECT}' has no enabled version." >&2
    echo "Add an enabled version with your GitHub SSH deploy key before deploying:" >&2
    echo "" >&2
    echo "  gcloud secrets versions add ${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED} \\" >&2
    echo "    --data-file=/path/to/id_ed25519 \\" >&2
    echo "    --project=${ACTIVE_PROJECT}" >&2
    exit 1
fi
echo "[OK] Secret Manager secret '${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}' verified (enabled version present)"

export GOOGLE_CLOUD_PROJECT="${ACTIVE_PROJECT}"
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
gcloud config set project "${ACTIVE_PROJECT}" --quiet </dev/null >/dev/null 2>&1 || true

# Generate terraform.tfvars on a fresh clone (never clobber user-customized terraform.tfvars or write secrets)
if [[ ! -f "${TFVARS_FILE}" ]]; then
    echo ""
    echo "--> Creating ${TFVARS_FILE} with non-secret deployment settings..."
    cat > "${TFVARS_FILE}" <<EOF
# Generated by deploy_terraform.sh (non-secret deployment settings only)
project_id                    = "${ACTIVE_PROJECT}"
okf_github_repo               = "${OKF_GITHUB_REPO_RESOLVED}"
region                        = "${REGION}"
bq_location                   = "${BQ_LOCATION}"
artifact_repo                 = "${ARTIFACT_REPO}"
service_name                  = "${SERVICE_NAME}"
github_deploy_key_secret_name = "${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"
EOF
else
    echo "[OK] Using existing ${TFVARS_FILE} (preserving user customizations; CLI overrides passed via -var)"
fi

BASE_TF_VARS=(
    "-var=project_id=${ACTIVE_PROJECT}"
    "-var=okf_github_repo=${OKF_GITHUB_REPO_RESOLVED}"
    "-var=region=${REGION}"
    "-var=bq_location=${BQ_LOCATION}"
    "-var=artifact_repo=${ARTIFACT_REPO}"
    "-var=service_name=${SERVICE_NAME}"
    "-var=github_deploy_key_secret_name=${GITHUB_DEPLOY_KEY_SECRET_NAME_RESOLVED}"
)

# 3. Initialize Terraform & isolate state per project via workspace
echo ""
echo "--> Initializing Terraform in ${TF_DIR}..."
terraform -chdir="${TF_DIR}" init

echo ""
echo "--> Selecting Terraform workspace for project '${ACTIVE_PROJECT}'..."
terraform -chdir="${TF_DIR}" workspace select -or-create "${ACTIVE_PROJECT}"

# 3b. Reconcile pre-existing GCP resources into Terraform state (prevents 409 Already Exists errors)
echo ""
echo "--> Checking for pre-existing GCP resources to import into Terraform state..."
EXISTING_STATE="$(terraform -chdir="${TF_DIR}" state list 2>/dev/null || echo "")"

state_has() {
    local tf_addr="$1"
    echo "${EXISTING_STATE}" | grep -Fxq "${tf_addr}"
}

import_if_missing() {
    local tf_addr="$1"
    local import_id="$2"
    if ! state_has "${tf_addr}"; then
        echo "    Importing existing resource ${tf_addr} (${import_id})..."
        if ! terraform -chdir="${TF_DIR}" import "${BASE_TF_VARS[@]}" "${tf_addr}" "${import_id}"; then
            echo "Error: Failed to import existing GCP resource '${tf_addr}' (${import_id})." >&2
            exit 1
        fi
        EXISTING_STATE="$(printf '%s\n%s' "${EXISTING_STATE}" "${tf_addr}")"
    fi
}

# BigQuery datasets, tables, and Gemini Cloud Resource connection
if ! state_has "google_bigquery_dataset.demo"; then
    if bq --project_id="${ACTIVE_PROJECT}" show --dataset "${ACTIVE_PROJECT}:demo" </dev/null >/dev/null 2>&1; then
        import_if_missing "google_bigquery_dataset.demo" "projects/${ACTIVE_PROJECT}/datasets/demo"
    fi
fi

if ! state_has "google_bigquery_dataset.agent_telemetry"; then
    if bq --project_id="${ACTIVE_PROJECT}" show --dataset "${ACTIVE_PROJECT}:agent_telemetry" </dev/null >/dev/null 2>&1; then
        import_if_missing "google_bigquery_dataset.agent_telemetry" "projects/${ACTIVE_PROJECT}/datasets/agent_telemetry"
    fi
fi

if ! state_has "google_bigquery_table.customer_ratings"; then
    if bq --project_id="${ACTIVE_PROJECT}" show "${ACTIVE_PROJECT}:demo.customer_ratings" </dev/null >/dev/null 2>&1; then
        import_if_missing "google_bigquery_table.customer_ratings" "projects/${ACTIVE_PROJECT}/datasets/demo/tables/customer_ratings"
    fi
fi

if ! state_has "google_bigquery_connection.gemini"; then
    if bq --project_id="${ACTIVE_PROJECT}" show --connection --location="${BQ_LOCATION}" "${ACTIVE_PROJECT}.${BQ_LOCATION}.gemini" </dev/null >/dev/null 2>&1; then
        import_if_missing "google_bigquery_connection.gemini" "projects/${ACTIVE_PROJECT}/locations/${BQ_LOCATION}/connections/gemini"
    fi
fi

# Artifact Registry repository
if ! state_has "google_artifact_registry_repository.frontend_repo"; then
    if gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location="${REGION}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
        import_if_missing "google_artifact_registry_repository.frontend_repo" "projects/${ACTIVE_PROJECT}/locations/${REGION}/repositories/${ARTIFACT_REPO}"
    fi
fi

# Cloud Run frontend service
if ! state_has "google_cloud_run_v2_service.frontend"; then
    if gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1; then
        import_if_missing "google_cloud_run_v2_service.frontend" "projects/${ACTIVE_PROJECT}/locations/${REGION}/services/${SERVICE_NAME}"
    fi
fi

# Clean up tainted Cloud Run service from a prior failed deployment
if state_has "google_cloud_run_v2_service.frontend"; then
    if terraform -chdir="${TF_DIR}" state show google_cloud_run_v2_service.frontend 2>/dev/null | head -n 5 | grep -q "(tainted)"; then
        echo "    Cleaning up tainted google_cloud_run_v2_service.frontend so it can be cleanly recreated..."
        gcloud run services delete "${SERVICE_NAME}" --region="${REGION}" --project="${ACTIVE_PROJECT}" --quiet >/dev/null 2>&1 || true
        terraform -chdir="${TF_DIR}" state rm google_cloud_run_v2_service.frontend >/dev/null 2>&1 || true
    fi
fi

# 3c. Auto-detect whether frontend image exists in Artifact Registry
IMAGE_URI="${REGION}-docker.pkg.dev/${ACTIVE_PROJECT}/${ARTIFACT_REPO}/${SERVICE_NAME}:latest"
if [[ "${BUILD_IMAGE}" == "false" ]]; then
    if ! gcloud artifacts docker images describe "${IMAGE_URI}" --project="${ACTIVE_PROJECT}" --quiet </dev/null >/dev/null 2>&1; then
        echo "[INFO] Container image '${IMAGE_URI}' not found in Artifact Registry. Enabling Cloud Build (--build-image)."
        BUILD_IMAGE=true
    fi
fi

# 3d. Auto-detect Vertex AI Reasoning Engines & reconcile missing agent deployments
ENABLE_RE_IAM=false
CS_AGENT_ID=""
CUST_AGENT_ID=""
AUD_AGENT_ID=""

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
    IFS='|' read -r ENABLE_RE_IAM CS_AGENT_ID CUST_AGENT_ID AUD_AGENT_ID <<< "${parsed}"
}

resolve_agent_ids

if [[ "${DEPLOY_AGENTS}" == "true" ]]; then
    if state_has "null_resource.deploy_customer_service_agent[0]"; then
        if [[ -z "${CS_AGENT_ID}" ]]; then
            echo "    Agent 'customer_service_agent' missing in Agent Engine; marking for deployment..."
            terraform -chdir="${TF_DIR}" state rm "null_resource.deploy_customer_service_agent[0]" >/dev/null 2>&1 || true
        elif terraform -chdir="${TF_DIR}" state show "null_resource.deploy_customer_service_agent[0]" 2>/dev/null | head -n 5 | grep -q "(tainted)"; then
            terraform -chdir="${TF_DIR}" untaint "null_resource.deploy_customer_service_agent[0]" >/dev/null 2>&1 || true
        fi
    fi
    if state_has "null_resource.deploy_customer_agent[0]"; then
        if [[ -z "${CUST_AGENT_ID}" ]]; then
            echo "    Agent 'customer_agent' missing in Agent Engine; marking for deployment..."
            terraform -chdir="${TF_DIR}" state rm "null_resource.deploy_customer_agent[0]" >/dev/null 2>&1 || true
        elif terraform -chdir="${TF_DIR}" state show "null_resource.deploy_customer_agent[0]" 2>/dev/null | head -n 5 | grep -q "(tainted)"; then
            terraform -chdir="${TF_DIR}" untaint "null_resource.deploy_customer_agent[0]" >/dev/null 2>&1 || true
        fi
    fi
    if state_has "null_resource.deploy_auditor_agent[0]"; then
        if [[ -z "${AUD_AGENT_ID}" ]]; then
            echo "    Agent 'auditor_agent' missing in Agent Engine; marking for deployment..."
            terraform -chdir="${TF_DIR}" state rm "null_resource.deploy_auditor_agent[0]" >/dev/null 2>&1 || true
        elif terraform -chdir="${TF_DIR}" state show "null_resource.deploy_auditor_agent[0]" 2>/dev/null | head -n 5 | grep -q "(tainted)"; then
            terraform -chdir="${TF_DIR}" untaint "null_resource.deploy_auditor_agent[0]" >/dev/null 2>&1 || true
        fi
    fi
fi

# 4. Generate plan arguments
EXTRA_VARS=("${BASE_TF_VARS[@]}" "-var=deploy_vertex_agents=${DEPLOY_AGENTS}")
if [[ "${BUILD_IMAGE}" == "true" ]]; then
    EXTRA_VARS+=("-var=build_frontend_image=true")
fi
if [[ "${ENABLE_RE_IAM}" == "true" ]]; then
    EXTRA_VARS+=("-var=enable_reasoning_engine_iam=true")
fi
if [[ -n "${CS_AGENT_ID}" ]]; then
    EXTRA_VARS+=("-var=customer_service_agent_id=${CS_AGENT_ID}")
fi
if [[ -n "${CUST_AGENT_ID}" ]]; then
    EXTRA_VARS+=("-var=customer_agent_id=${CUST_AGENT_ID}")
fi
if [[ -n "${AUD_AGENT_ID}" ]]; then
    EXTRA_VARS+=("-var=auditor_agent_id=${AUD_AGENT_ID}")
fi

echo ""
echo "--> Generating Terraform Plan..."
terraform -chdir="${TF_DIR}" plan "${EXTRA_VARS[@]}"

if [[ "${PLAN_ONLY}" == "true" ]]; then
    echo ""
    echo "[OK] Plan completed. Exiting without applying changes (--plan-only)."
    exit 0
fi

# 5. Apply Terraform changes
PRE_CS_ID="${CS_AGENT_ID}"
PRE_CUST_ID="${CUST_AGENT_ID}"
PRE_AUD_ID="${AUD_AGENT_ID}"

echo ""
if [[ "${AUTO_APPROVE}" == "true" ]]; then
    echo "--> Applying Terraform changes (-auto-approve)..."
    terraform -chdir="${TF_DIR}" apply -auto-approve "${EXTRA_VARS[@]}"
else
    echo "--> Applying Terraform changes..."
    terraform -chdir="${TF_DIR}" apply "${EXTRA_VARS[@]}"
fi

# 5b. If any agents were newly created during apply, refresh their IDs into Cloud Run & Terraform outputs
if [[ "${DEPLOY_AGENTS}" == "true" ]] && [[ -z "${PRE_CS_ID}" || -z "${PRE_CUST_ID}" || -z "${PRE_AUD_ID}" ]]; then
    resolve_agent_ids
    if [[ "${CS_AGENT_ID}" != "${PRE_CS_ID}" || "${CUST_AGENT_ID}" != "${PRE_CUST_ID}" || "${AUD_AGENT_ID}" != "${PRE_AUD_ID}" ]]; then
        echo ""
        echo "--> Synchronizing newly deployed Vertex AI Agent Engine IDs with Cloud Run frontend..."
        SYNC_VARS=("${BASE_TF_VARS[@]}" "-var=deploy_vertex_agents=${DEPLOY_AGENTS}" "-var=enable_reasoning_engine_iam=true")
        [[ "${BUILD_IMAGE}" == "true" ]] && SYNC_VARS+=("-var=build_frontend_image=true")
        [[ -n "${CS_AGENT_ID}" ]] && SYNC_VARS+=("-var=customer_service_agent_id=${CS_AGENT_ID}")
        [[ -n "${CUST_AGENT_ID}" ]] && SYNC_VARS+=("-var=customer_agent_id=${CUST_AGENT_ID}")
        [[ -n "${AUD_AGENT_ID}" ]] && SYNC_VARS+=("-var=auditor_agent_id=${AUD_AGENT_ID}")
        if [[ "${AUTO_APPROVE}" == "true" ]]; then
            terraform -chdir="${TF_DIR}" apply -auto-approve "${SYNC_VARS[@]}"
        else
            terraform -chdir="${TF_DIR}" apply "${SYNC_VARS[@]}"
        fi
    fi
fi

# 6. Post-deploy verification
echo ""
echo "========================================================================"
echo " Deployment Successfully Completed!"
echo "========================================================================"
FRONTEND_URL="$(terraform -chdir="${TF_DIR}" output -raw frontend_url 2>/dev/null || echo "N/A")"
echo "Public Cloud Run Frontend URL: ${FRONTEND_URL}"
echo ""
echo "Verify application health:"
echo "  curl -s ${FRONTEND_URL}/health"
echo "========================================================================"
