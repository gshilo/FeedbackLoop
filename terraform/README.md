# FeedbackLoop Demo - Terraform Infrastructure as Code

This directory contains the complete **Terraform (HCL)** configuration to deploy the entire **ApexHome & Electro Self-Improving Agent System** demonstration into a brand-new or existing Google Cloud project.

---

## 1. Architecture Overview & Provisioned Resources

The Terraform configuration declaratively defines, configures, and links all components required for the end-to-end demonstration:

```mermaid
flowchart TD
    subgraph GCP["Google Cloud Project (<YOUR_PROJECT_ID>)"]
        subgraph Services["API Services (google_project_service)"]
            APIs["aiplatform, run, secretmanager, bigquery,<br/>bigqueryconnection, bigquerystorage, cloudbuild,<br/>artifactregistry, logging, monitoring, cloudtrace, telemetry"]
        end

        subgraph IAM["Security & Identities"]
            SA["Application Service Account<br/>(Compute Engine SA / feedbackloop-app-sa)"]
            RESA["Reasoning Engine Service Agent<br/>(gcp-sa-aiplatform-re)"]
            SARoles["App SA Roles: aiplatform.user, secretAccessor,<br/>run.invoker, cloudbuild.builds.builder, logWriter"]
            RESARoles["Reasoning Engine Roles: aiplatform.user, bigquery.dataEditor,<br/>bigquery.jobUser, bigquery.connectionUser, secretAccessor, cloudtrace.agent, logWriter"]
        end

        subgraph Storage_Config["Storage & Secrets"]
            SecMgr["Cloud Secret Manager<br/>(github-deploy-key)"]
            AR["Artifact Registry<br/>(cloud-run-source-deploy)"]
        end

        subgraph Observability["BigQuery Data & AI Engine"]
            BQTele["Dataset: agent_telemetry"]
            BQDemo["Dataset: demo"]
            BQTable["Table: demo.customer_ratings"]
            BQConn["Cloud Resource Connection: us.gemini<br/>(roles/aiplatform.user)"]
        end

        subgraph Compute["Serverless Compute"]
            CloudRun["Cloud Run Service: feedbackloop-frontend<br/>(Flask App + SSE + Dashboard, cpu_idle=false)"]
        end

        subgraph AgentEngine["Vertex AI Agent Engine"]
            CustAgent["customer_agent<br/>(Reasoning Engine)"]
            CSAgent["customer_service_agent<br/>(Reasoning Engine)"]
            AudAgent["auditor_agent<br/>(Reasoning Engine)"]
        end
    end

    APIs --> CloudRun
    APIs --> AgentEngine
    SA --> SARoles
    RESA --> RESARoles
    CloudRun --> SA
    CloudRun --> SecMgr
    CloudRun --> CustAgent
    CloudRun --> CSAgent
    CloudRun --> AudAgent
    AgentEngine --> RESA
    AgentEngine --> BQTele
    AgentEngine --> BQTable
    AgentEngine --> BQConn
```

### Resource Inventory:
1. **Google Cloud Services (`google_project_service`):**
   - Vertex AI (`aiplatform.googleapis.com`)
   - Cloud Run (`run.googleapis.com`)
   - Secret Manager (`secretmanager.googleapis.com`)
   - BigQuery (`bigquery.googleapis.com`), BigQuery Connection (`bigqueryconnection.googleapis.com`), BigQuery Storage (`bigquerystorage.googleapis.com`)
   - Cloud Build (`cloudbuild.googleapis.com`)
   - Artifact Registry (`artifactregistry.googleapis.com`)
   - Resource Manager (`cloudresourcemanager.googleapis.com`), Compute Engine (`compute.googleapis.com`), Cloud IAM (`iam.googleapis.com`), Service Usage (`serviceusage.googleapis.com`)
   - Cloud Storage (`storage.googleapis.com`, used for `adk deploy agent_engine` staging buckets only)
   - Observability / OpenTelemetry (`logging.googleapis.com`, `monitoring.googleapis.com`, `cloudtrace.googleapis.com`, `telemetry.googleapis.com`)
   - Identity-Aware Proxy (`iap.googleapis.com`, enabled conditionally when `enable_iap = true`)
2. **Service Account & IAM (`google_project_iam_member`):**
   - Application SA (`local.sa_roles`): `roles/secretmanager.secretAccessor`, `roles/aiplatform.user`, `roles/serviceusage.serviceUsageConsumer`, `roles/run.invoker`, `roles/storage.admin`, `roles/artifactregistry.writer`, `roles/logging.logWriter`, `roles/cloudbuild.builds.builder` (no direct BigQuery roles — frontend delegates all BigQuery access to Vertex AI Agent Engine).
   - Reasoning Engine Service Agent (`local.reasoning_engine_roles`): `roles/aiplatform.user`, `roles/bigquery.dataEditor`, `roles/bigquery.jobUser`, `roles/bigquery.connectionUser`, `roles/secretmanager.secretAccessor`, `roles/storage.objectAdmin`, `roles/serviceusage.serviceUsageConsumer`, `roles/cloudtrace.agent`, `roles/logging.logWriter`.
   - BigQuery `us.gemini` Connection SA: `roles/aiplatform.user`.
3. **Secret Manager (`data.google_secret_manager_secret`, `google_secret_manager_secret_iam_member`):**
   - Looks up the **pre-existing** `github-deploy-key` secret (customizable via `github_deploy_key_secret_name`) storing the GitHub SSH deploy key for Open Knowledge Format (OKF) dynamic context sync. Terraform does **not** create the secret or upload secret versions.
   - Grants `roles/secretmanager.secretAccessor` on the secret to the application service account and (when enabled) the Reasoning Engine service agent.
4. **BigQuery Engine (`google_bigquery_dataset`, `google_bigquery_table`, `google_bigquery_connection`):**
   - Dataset `agent_telemetry`: Populated by ADK 2.0 `BigQueryAgentAnalyticsPlugin` with token counts, latencies, and tool calls.
   - Dataset `demo`: Dedicated dataset for application data.
   - Table `demo.customer_ratings`: Stores post-conversation CSAT ratings (1–5) and customer feedback (`customer_id`, `customer_name`, `rating`, `description`, `timestamp`).
   - Cloud Resource Connection `gemini` (`us.gemini` when `bq_location = "US"`): Enables BigQuery `AI.IF` / `AI.GENERATE` / `AI.CLASSIFY` / `AI.SCORE` SQL queries against Vertex AI Gemini.
5. **Artifact Registry (`google_artifact_registry_repository`):**
   - Docker container repository for Cloud Run frontend builds.
6. **Container Build & Agent Deployers (`null_resource` / provisioners):**
   - Automated Cloud Build trigger (`build_frontend_image`) for compiling and pushing the frontend image, with `BUILD_REVISION_HASH` injected into Cloud Run to force a fresh revision on rebuilds.
   - Automated deployment provisioners (`deploy_vertex_agents`) for registering `customer_service_agent`, `customer_agent`, and `auditor_agent` to Vertex AI Agent Engine.
7. **Cloud Run Frontend (`google_cloud_run_v2_service`):**
   - Serverless runtime serving the Flask web application, Server-Sent Events (SSE) streaming engine, and analytics dashboard with always-allocated CPU (`cpu_idle = false`), Vertex AI environment variables (`GOOGLE_GENAI_USE_VERTEXAI=true`, `GOOGLE_CLOUD_LOCATION=global`, `VERTEX_AI_LOCATION=global`), OKF repository configuration (`OKF_GITHUB_REPO`, `GITHUB_DEPLOY_KEY_SECRET_NAME`), startup probe, and optional opt-in IAP (`enable_iap`, `iap_members`).

---

## 2. File Structure

```text
terraform/
├── versions.tf               # Terraform requirements and Google provider definitions
├── variables.tf              # Input variables with descriptions, types, and defaults
├── main.tf                   # Primary resource declarations (APIs, IAM, Secrets, BigQuery, Cloud Run)
├── outputs.tf                # Deployment outputs (Cloud Run URL, dataset/connection IDs, agent IDs)
├── terraform.tfvars.example  # Reference variable template for other environments
└── README.md                 # This documentation file
```

---

## 3. Clean-Project Quick Start

### Prerequisites
- [Terraform](https://developer.hashicorp.com/terraform/downloads) ≥ v1.5.0 installed.
- [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) and `bq` CLI installed and authenticated:
  ```bash
  gcloud auth login
  gcloud auth application-default login
  gcloud config set project <YOUR_PROJECT_ID>
  ```
- Python 3 (`python3` with `venv`) available locally for Vertex AI Agent Engine deployment scripts.
- Billing enabled on `<YOUR_PROJECT_ID>`.

### Pre-Creating the OKF GitHub Repository & Secret Manager Deploy Key
Before running Terraform, you must prepare two prerequisites:
1. **OKF GitHub Repository**: Create (or reuse) a GitHub repository containing both `main` and `new_version` branches, and add your SSH deploy key with write access under the repository's Deploy Keys settings.
2. **Secret Manager Secret**: Pre-create the Secret Manager secret (default name `github-deploy-key`) and upload an enabled version containing the SSH private deploy key. Terraform does not create secrets or upload key material:
   ```bash
   gcloud secrets create github-deploy-key \
     --replication-policy="automatic" \
     --project=<YOUR_PROJECT_ID>

   gcloud secrets versions add github-deploy-key \
     --data-file=/path/to/id_ed25519 \
     --project=<YOUR_PROJECT_ID>
   ```
   *(If you use a custom secret name, pass `--github-deploy-key-secret <SECRET_NAME>` to `./deploy_terraform.sh` or set `github_deploy_key_secret_name` in `terraform.tfvars`.)*

### Automated Deployment Script (Recommended)
From the repository root, run `./deploy_terraform.sh`:
```bash
./deploy_terraform.sh \
  --project <YOUR_PROJECT_ID> \
  --okf-repo <OWNER/REPO> \
  --build-image \
  --deploy-agents
```
The script validates prerequisites (including verifying that the Secret Manager secret exists and has an enabled version), selects a per-project Terraform workspace, imports any pre-existing resources, builds the frontend image, deploys the three Vertex AI agents, and synchronizes their Agent Engine IDs into Cloud Run.

### Manual Terraform Execution
Alternatively, copy `terraform.tfvars.example` to `terraform.tfvars` from within the `terraform/` directory:
```bash
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform workspace select -or-create <YOUR_PROJECT_ID>
terraform plan -var="project_id=<YOUR_PROJECT_ID>" -var="okf_github_repo=<OWNER/REPO>"
terraform apply -var="project_id=<YOUR_PROJECT_ID>" -var="okf_github_repo=<OWNER/REPO>"
```

To run non-interactively in automated CI/CD pipelines:
```bash
terraform apply -auto-approve -var="project_id=<YOUR_PROJECT_ID>" -var="okf_github_repo=<OWNER/REPO>"
```

---

## 4. Configuration Variables

Variables can be customized in `terraform.tfvars`, via `TF_VAR_<name>` environment variables, or supplied via command-line flags `-var="key=value"`:

| Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `project_id` | `string` | *(required)* | GCP Project ID. |
| `okf_github_repo` | `string` | *(required)* | GitHub repository for OKF context sync (`owner/repo` or full GitHub SSH/HTTPS URL). Must already exist with `main` and `new_version` branches. |
| `region` | `string` | `"us-central1"` | GCP Region for Cloud Run, Artifact Registry, and Vertex AI. |
| `bq_location` | `string` | `"US"` | BigQuery dataset and connection location (`US` multi-region or regional). |
| `github_deploy_key_secret_name` | `string` | `"github-deploy-key"` | Name of the pre-created Secret Manager secret storing the GitHub SSH deploy key. |
| `use_existing_service_account` | `bool` | `true` | Use Compute Engine default SA instead of creating a new SA. |
| `existing_service_account_email` | `string` | `""` *(auto-resolves `<number>-compute@...`)* | Email of existing service account. |
| `service_account_id` | `string` | `"feedbackloop-app-sa"` | Service account ID to create when `use_existing_service_account = false`. |
| `artifact_repo` | `string` | `"cloud-run-source-deploy"` | Artifact Registry Docker repository ID. |
| `service_name` | `string` | `"feedbackloop-frontend"` | Name of the Cloud Run frontend service. |
| `frontend_image` | `string` | `""` | Optional explicit container image URI. |
| `build_frontend_image` | `bool` | `false` | Build frontend container with Cloud Build during apply. |
| `deploy_vertex_agents` | `bool` | `true` | Trigger agent deployment scripts during apply. |
| `enable_reasoning_engine_iam` | `bool` | `false` | Bind IAM roles to the Reasoning Engine Service Agent (auto-enabled when `deploy_vertex_agents = true`). |
| `customer_service_agent_id` | `string` | `""` | Vertex AI Reasoning Engine ID for Customer Service Agent. |
| `customer_agent_id` | `string` | `""` | Vertex AI Reasoning Engine ID for Customer Simulator. |
| `auditor_agent_id` | `string` | `""` | Vertex AI Reasoning Engine ID for Auditor Agent. |
| `invoker_iam_disabled` | `bool` | `true` | Disable Cloud Run IAM check (allows public traffic in domain-restricted orgs). |
| `allow_public_allusers` | `bool` | `false` | Bind `allUsers` to `roles/run.invoker` if organization policy permits. |
| `enable_iap` | `bool` | `false` | Opt-in Identity-Aware Proxy (IAP) protection for Cloud Run (`iap.googleapis.com` + native `iap_enabled` + service-scoped IAP IAM). |
| `iap_members` | `list(string)` | `[]` | IAM principals granted `roles/iap.httpsResourceAccessor` when `enable_iap = true`. |

---

## 5. Automated Build & Deploy Flags

If you are provisioning from scratch in a fresh GCP project, enable end-to-end building and agent staging via CLI flags (`./deploy_terraform.sh --build-image --deploy-agents`) or in `terraform.tfvars`:

```hcl
build_frontend_image = true
deploy_vertex_agents = true
```

When enabled:
1. Terraform triggers `gcloud builds submit` to package the root `Dockerfile` and push it to Artifact Registry.
2. Terraform creates/updates `.venv` and triggers each component's `deploy.py` to register `customer_service_agent`, `customer_agent`, and `auditor_agent` in Vertex AI Agent Engine.
3. Terraform creates and starts the Cloud Run frontend pointing to the freshly built image (with `BUILD_REVISION_HASH` ensuring a new revision rolls out whenever frontend sources change).

---

## 6. Outputs

Upon successful completion, Terraform displays key resource URIs and identifiers:

```text
Outputs:

artifact_registry_repository = "projects/<PROJECT_ID>/locations/us-central1/repositories/cloud-run-source-deploy"
bigquery_datasets = {
  "agent_telemetry" = "agent_telemetry"
  "demo" = "demo"
}
bq_gemini_connection_id = "projects/<PROJECT_ID>/locations/US/connections/gemini"
customer_ratings_table = "demo.customer_ratings"
frontend_service_name = "feedbackloop-frontend"
frontend_url = "https://feedbackloop-frontend-<hash>-uc.a.run.app"
okf_github_repo = "<OWNER/REPO>"
project_id = "<YOUR_PROJECT_ID>"
region = "us-central1"
secret_manager_github_deploy_key = "projects/<PROJECT_NUMBER>/secrets/github-deploy-key"
service_account_email = "<PROJECT_NUMBER>-compute@developer.gserviceaccount.com"
vertex_ai_agent_ids = {
  "auditor_agent" = ""
  "customer_agent" = ""
  "customer_service_agent" = ""
}
```

---

## 7. Verification

Verify the deployed frontend application:
```bash
# Health check endpoint
curl -s $(terraform output -raw frontend_url)/health

# Analytics KPI summary endpoint
curl -s $(terraform output -raw frontend_url)/api/analytics/summary
```

---

## 8. Teardown / Cleanup

To destroy the provisioned demo resources:
```bash
terraform destroy
```
*(Note: `google_bigquery_table.customer_ratings` and `google_cloud_run_v2_service.frontend` set `deletion_protection = false` so demo teardown succeeds cleanly, while `google_bigquery_dataset.agent_telemetry` and `google_bigquery_dataset.demo` set `delete_contents_on_destroy = false` to prevent accidental deletion of non-empty datasets.)*
