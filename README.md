# FeedbackLoop: Self-Improving Agent Feedback Loop & Dynamic Context Demonstration

**FeedbackLoop** is an end-to-end, enterprise-grade demonstration of an **Autonomous Agent Feedback Loop and Self-Improving Agent System** built with **Google Agent Development Kit (ADK 2.0)**, **Gemini 3.8 Flash**, **Vertex AI Agent Engine**, **BigQuery**, **Cloud Secret Manager**, and **Cloud Run** for an electronics and home appliances e-commerce platform (**ApexHome & Electro**).

> [!IMPORTANT]
> **Agent Engine Logging & Observability Requirements:** In order to enable logging, telemetry, and Observability settings in Vertex AI Agent Engine (preventing the "Observability settings are not available for this agent" error), ensure all agents use `google-cloud-aiplatform[agent_engines]` ≥ v1.126.1 and `google-adk` ≥ v1.18.0, and are deployed with `--otel_to_cloud` / `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true`.

---

## 1. System Architecture

```mermaid
flowchart TD
    User["User Browser"] -->|"HTTP / SSE Stream"| CloudRun["Google Cloud Run<br/>(Frontend Web App)"]
    
    subgraph VertexAI["Vertex AI Agent Engine"]
        CustAgent["Customer Simulator Agent<br/>(customer_agent)"]
        CSAgent["Customer Service Agent<br/>(customer_service_agent)"]
        AudAgent["Auditor Agent Pipeline<br/>(auditor_agent)"]
    end

    subgraph Observability["BigQuery Datasets"]
        BQTele["agent_telemetry<br/>(Agent Analytics Plugin)"]
        BQRatings["demo.customer_ratings<br/>(CSAT Scores 1-5)"]
    end

    subgraph Knowledge["Open Knowledge Format (OKF) & Security"]
        GitHubRepo["GitHub Repo<br/>($YOUR_OKF_GITHUB_REPO)"]
        OKFFile["dynamic_context.md<br/>(OKF v0.2 Rules)"]
        SecretMgr["Cloud Secret Manager<br/>(github-deploy-key)"]
    end

    CloudRun <-->|"Orchestrates Turns (2-5s Delay)"| CustAgent
    CloudRun <-->|"Queries Support Responses"| CSAgent
    CloudRun -->|"Triggers Evaluation"| AudAgent

    CSAgent -->|"Logs Turns, Tokens, Latency"| BQTele
    CustAgent -->|"Persists Post-Chat Feedback"| BQRatings

    AudAgent -->|"Queries Telemetry & Ratings"| BQTele
    AudAgent -->|"Queries Customer Feedback"| BQRatings
    AudAgent -->|"Fetches Credentials"| SecretMgr
    AudAgent -->|"Commits Refined OKF Rules"| GitHubRepo
    GitHubRepo --- OKFFile

    CSAgent -->|"Fetches SSH Key"| SecretMgr
    CSAgent -->|"Pulls Dynamic Rules (2m TTL)"| OKFFile
```

---

## 2. End-to-End Data Flow

1. **Live Customer Interaction (Dynamic & Human-Like Simulation):**
   * The user clicks **"Start conversation"** in the web interface.
   * The **Customer Simulator Agent** dynamically generates a completely novel customer persona live via `gemini-3.8-flash` on every trigger across 20+ problem categories, 22 product domains, and real-world stakes.
    * The simulator exchanges messages with the **Customer Service Agent** across an extensive **6–8 turn back-and-forth dialogue** with realistic **human chat pacing (~5–7s per turn, with typing indicators)**, streamed in real time via **Server-Sent Events (SSE)**.
   * **Agent Instruction Inspection ("Show instructions"):**
     * The frontend provides a **"Show instructions"** button in the Live Conversation tab.
     * Clicking it invokes `/api/agent/instructions`, which queries the Customer Service Agent (`customer_service_agent.agent.get_instructions()`) to fetch its full system prompt.
     * The retrieved instructions include base operational policies from `AGENT.md`, active dynamic directives loaded from the Open Knowledge Format (`dynamic_context.md`) on GitHub, and strict response style mandates.
     * Instructions are presented in an accessible modal dialog with copy functionality and dynamic OKF status indicators, as well as an inline viewer.
   * **Human-Like Customer Service Communication (Baseline Friction vs. Post-Audit Improvement):**
     * **Strict Sentence Limit:** Customer service responses are strictly capped at maximum **2 to 3 sentences** per turn, mirroring concise live support chat messaging.
     * **Plain Text Only:** Zero markdown bolding (`**`) and zero long dashes (`—`, `–`, `--`).
     * **Initial Baseline Demeanor & Gatekeeping (Pre-Audit):** When no Dynamic OKF Directives are active, the agent behaves like a dry, strictly procedural support rep who withholds immediate tool-generated fee waivers or hassle-free approvals on early turns, insists on DIY troubleshooting first, enforces the 15% open-box restocking fee and 48-hour carrier trace waits, and offers only reluctant, string-attached resolutions after customer pushback.
     * **Post-Audit Improvement (OKF Directives Active):** Once the Auditor Agent's corrective OKF rules are merged into `main`, they supersede baseline gatekeeping and friction, guiding the agent to proactively issue RMAs, waive restocking/freight fees on defects or exchanges, schedule technicians, and resolve issues smoothly.
   * The **Agent Analytics Plugin** automatically captures token counts, response latencies, tool calls, and error states into BigQuery dataset `agent_telemetry`.
2. **Realistic Customer Feedback Persistence:**
   * Upon dialogue conclusion, the Customer Agent evaluates the conversation transcript itself on a 1–5 scale (naturally producing lower 2-star and 3-star ratings during baseline friction, and improving to 4-star and 5-star ratings after Auditor rules are active) and commits the rating, feedback description, and submission timestamp to BigQuery table `demo.customer_ratings`.
3. **Auditor Multi-Agent Inspection:**
   * The user triggers **"Run Auditor Agent"**.
   * A 3-stage sequential multi-agent pipeline analyzes the actual customer ratings and telemetry in BigQuery:
     * *Telemetry & Feedback Analyzer Sub-Agent:* Detects real customer complaints (restocking fee surprises, delivery trace delays, repetitive diagnostics).
     * *Token Efficiency Optimizer Sub-Agent:* Devises prompt and completion token compression directives (-32% savings) focused on consolidating multi-turn diagnostics and disclosing return conditions upfront.
     * *OKF Rule Author Sub-Agent:* Formulates valid **Open Knowledge Format (OKF v0.2)** directives.
4. **Self-Improving Dynamic Context Update & GitHub Lifecycle:**
   * The Auditor persists rules to your configured OKF GitHub repository (`OKF_GITHUB_REPO`) over SSH using the deploy key stored in Secret Manager (`github-deploy-key` by default, configurable via `GITHUB_DEPLOY_KEY_SECRET_NAME`):
     * **Branch Isolation (`new_version`):** The Auditor reads existing rules from `dynamic_context.md`, appends newly formulated policies and directives, and commits/pushes to branch `new_version` awaiting human review.
     * **Human Review & Merge Gate:** After human review, changes on `new_version` are merged into `main`.
5. **Immediate Dynamic Injection:**
   * On subsequent conversation turns, the Customer Service Agent retrieves `dynamic_context.md` from branch `main` of your OKF GitHub repository (via Secret Manager and TTL caching) and merges the rules into its system prompt, preventing repeat mistakes and conserving tokens without requiring redeployment.
6. **Analytics Dashboard:**
   * The user navigates to **Tab 2** (Visualization & Telemetry Analytics Dashboard) to observe real-time CSAT distributions (1 to 5 stars), response latency trends over time, token consumption over time (prompt, completion, and total tokens), tool usage breakdowns, and turn-by-turn token consumption.

---

## 3. Dependencies, Telemetry & Agent Engine Observability

In order to enable logging, telemetry, and Observability settings in Vertex AI Agent Engine, ensure all agents are configured with:
* `google-cloud-aiplatform[agent_engines]` ≥ v1.126.1
* `google-adk` ≥ v1.18.0
* OpenTelemetry reporting enabled via `--otel_to_cloud` and environment variables `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true` and `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`.

These version baselines and telemetry flags enable native execution tracing, OpenTelemetry span collection, Cloud Trace export, container stdout/stderr capture, and structured log streaming to Cloud Logging from within Vertex AI Agent Engine.

All agent components maintain these requirements in their respective `requirements.txt` files:
```text
google-cloud-aiplatform[agent_engines]>=1.126.1
google-adk>=1.18.0
```

---

## 4. Repository Structure

```text
.
├── README.md                          # Root documentation + Mermaid architecture diagram
├── AGENT.md                           # Master agent ecosystem specification & Secret Manager auth
├── deploy.sh                          # Automated end-to-end pure shell deployment script (no Terraform)
├── deploy_terraform.sh                # Automated end-to-end Terraform deployment script
├── reset_demo_state.py                # Safe demo reset utility (BigQuery TRUNCATE + GitHub OKF reset)
├── terraform/                         # Terraform Infrastructure as Code configuration
│   ├── versions.tf                    # Provider versions and Terraform baseline
│   ├── variables.tf                   # Input variables, defaults, and type definitions
│   ├── main.tf                        # APIs, IAM, BigQuery, Secrets, Artifact Registry, Cloud Run
│   ├── outputs.tf                     # Deployed URLs, BigQuery tables/connections, and Agent IDs
│   ├── terraform.tfvars.example       # Template parameter file
│   └── README.md                      # Detailed Terraform usage guide
├── customer_service_agent/
│   ├── AGENT.md                       # Instructions, 2-3 sentence limit, plain text, and conflict rules
│   ├── README.md                      # Component overview, telemetry config, and deployment steps
│   ├── agent.py                       # ADK 2.0 agent + Agent Analytics Plugin + GitHub OKF loader
│   ├── deploy.py                      # Script to deploy agent to Vertex AI Agent Engine (--otel_to_cloud)
│   └── requirements.txt               # Component dependencies (aiplatform[agent_engines] >= 1.126.1, adk >= 1.18.0)
├── customer_agent/
│   ├── AGENT.md                       # Simulator instructions, persona catalog, and termination rules
│   ├── README.md                      # Component overview, BigQuery rating schema, and deployment steps
│   ├── agent.py                       # ADK 2.0 customer simulator + human pacing + BigQuery writer
│   ├── deploy.py                      # Script to deploy agent to Vertex AI Agent Engine (--otel_to_cloud)
│   └── requirements.txt               # Component dependencies (aiplatform[agent_engines] >= 1.126.1, adk >= 1.18.0)
├── auditor_agent/
│   ├── AGENT.md                       # Audit criteria, token optimization heuristics, and OKF rules
│   ├── README.md                      # Component overview, BigQuery/GitHub integration, and deployment
│   ├── agent.py                       # ADK 2.0 multi-agent auditor + OKF GitHub committer
│   ├── deploy.py                      # Script to deploy agent to Vertex AI Agent Engine (--otel_to_cloud)
│   └── requirements.txt               # Component dependencies (aiplatform[agent_engines] >= 1.126.1, adk >= 1.18.0)
└── frontend/
    ├── AGENT.md                       # Frontend orchestration, streaming protocol, and UI workflows
    ├── README.md                      # Flask app documentation, Cloud Run deployment, and dashboard
    ├── app.py                         # Flask backend wiring Agent Engine endpoints and BigQuery queries
    ├── templates/
    │   └── index.html                 # Two-tab UI (Live Conversation + Analytics Dashboard)
    ├── Dockerfile                     # Production container definition for Cloud Run
    └── requirements.txt               # Component dependencies
```

---

## 5. Local Execution & Testing

1. **Activate the Virtual Environment & Export Required Environment Variables:**
   ```bash
   source .venv/bin/activate

   export YOUR_GCP_PROJECT_ID="my-gcp-project-id"
   export YOUR_OKF_GITHUB_REPO="my-org/feedbackloop-context"   # owner/repo or SSH/HTTPS URL

   export GOOGLE_CLOUD_PROJECT="$YOUR_GCP_PROJECT_ID"
   export OKF_GITHUB_REPO="$YOUR_OKF_GITHUB_REPO"
   export GITHUB_DEPLOY_KEY_SECRET_NAME=github-deploy-key   # optional; defaults to github-deploy-key
   ```

2. **Verify Agent Modules:**
   ```bash
   # Test Customer Service Agent
   python customer_service_agent/agent.py

   # Test Customer Simulator Agent
   python customer_agent/agent.py

   # Test Auditor Agent Pipeline
   python auditor_agent/agent.py
   ```

3. **Launch Frontend Web Application:**
   ```bash
   python frontend/app.py
   ```
   Open your browser at `http://localhost:8080` to experience the live conversation simulation and analytics dashboard.

---

## 6. Deploy in a New GCP Project & New GitHub Repository

The entire system can be deployed into a **brand-new Google Cloud project** connected to a **brand-new GitHub repository** using either:
* **`./deploy.sh`** — pure shell script using only `gcloud`, `bq`, and `python3` (**no Terraform required**; ideal for constrained disk/VM environments)
* **`./deploy_terraform.sh`** — Infrastructure as Code configuration in `terraform/` (see [`terraform/README.md`](terraform/README.md) for the full variable and output reference).

### Prerequisites

Install the following tools locally before starting:

* [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) (`gcloud`) and the BigQuery CLI (`bq`)
* Python 3.10+ (`python3` with `venv` — on Debian/Ubuntu VMs where `ensurepip` is packaged separately, run `sudo apt-get update && sudo apt-get install -y python3-venv` first)
* [Terraform](https://developer.hashicorp.com/terraform/downloads) ≥ v1.5.0 (`terraform`) — *only required if using `./deploy_terraform.sh`; not needed for `./deploy.sh`*
* `git` and OpenSSH (`ssh-keygen`)
* A GitHub account with permission to create a repository and add a Deploy Key
* A Google Cloud billing account and IAM permissions to enable APIs and provision resources (`roles/owner` or admin roles for Vertex AI, BigQuery, Secret Manager, Cloud Run, Artifact Registry, Cloud Build, IAM, and Service Usage).

### End-to-End Setup Walkthrough

First, export your target Google Cloud Project ID and OKF GitHub repository (`owner/repo` format) **once** in your shell—every command below reuses these two variables:

```bash
export YOUR_GCP_PROJECT_ID="my-gcp-project-id"
export YOUR_OKF_GITHUB_REPO="my-github-user/feedbackloop-context"
```

#### Step 1: Create (or Select) a GCP Project, Enable Billing & Authenticate

Create a new GCP project (or pick an existing empty one), link it to a billing account in the [Google Cloud Billing Console](https://console.cloud.google.com/billing) (or via `gcloud billing projects link`), and authenticate both the `gcloud` CLI and Application Default Credentials (ADC):

```bash
# Optional: create a brand-new GCP project
gcloud projects create "$YOUR_GCP_PROJECT_ID" --name="FeedbackLoop Demo"

# Set your active project (ensure billing is linked to this project!)
gcloud config set project "$YOUR_GCP_PROJECT_ID"

# Authenticate gcloud CLI
gcloud auth login

# Enable bootstrap APIs upfront on a brand-new GCP project:
# - secretmanager: store the GitHub deploy key in Step 4
# - cloudresourcemanager & serviceusage: required by ADC quota-project setup and `terraform plan`
gcloud services enable \
  secretmanager.googleapis.com \
  cloudresourcemanager.googleapis.com \
  serviceusage.googleapis.com \
  --project="$YOUR_GCP_PROJECT_ID"

# Authenticate Application Default Credentials (required by Terraform & ADK).
# Note: If running on a GCE VM, answer 'Y' at the prompt so ADC uses your user
# account rather than the VM's default metadata service account scopes.
gcloud auth application-default login
```

#### Step 2: Create the OKF GitHub Repository & Register an `ed25519` SSH Deploy Key

FeedbackLoop stores self-improving Open Knowledge Format (`dynamic_context.md`) rules in a dedicated GitHub repository that you own. The repository can be **private or public** (both the initial push in Step 3 and the deployed agents authenticate over SSH using the deploy key).

1. Create a new empty repository on GitHub matching `$YOUR_OKF_GITHUB_REPO` (without initializing a README, e.g. `https://github.com/$YOUR_OKF_GITHUB_REPO`).
2. Generate a dedicated `ed25519` SSH key pair and display the public key:

```bash
ssh-keygen -t ed25519 -C "feedbackloop-deploy-key" -f ~/.ssh/feedbackloop_deploy_key -N ""
cat ~/.ssh/feedbackloop_deploy_key.pub
```

3. In your OKF GitHub repository (`https://github.com/$YOUR_OKF_GITHUB_REPO/settings/keys`):
   * Open **Settings → Deploy keys → Add deploy key**.
   * Give it a title (e.g., `feedbackloop-agent-deploy-key`) and paste the full output of `~/.ssh/feedbackloop_deploy_key.pub`.
   * Check **Allow write access** (required for pushing the initial branches and so the Auditor Agent can push proposed OKF rules to `new_version`).
   * Click **Add key**.

#### Step 3: Initialize the OKF Repository (`main` and `new_version` Branches)

Initialize the repository locally with both required branches (`main` for approved live rules and `new_version` for Auditor proposals) and push them to GitHub using the deploy key registered in Step 2:

```bash
# Configure Git identity if not already set on this machine
git config --global user.name "<YOUR_NAME>"
git config --global user.email "<YOUR_EMAIL>"

mkdir -p feedbackloop-context && cd feedbackloop-context
git init -b main
touch dynamic_context.md
git add dynamic_context.md
git commit -m "Initialize OKF dynamic context"
git remote add origin "git@github.com:${YOUR_OKF_GITHUB_REPO}.git"

GIT_SSH_COMMAND="ssh -i ~/.ssh/feedbackloop_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" git push -u origin main
git checkout -b new_version
GIT_SSH_COMMAND="ssh -i ~/.ssh/feedbackloop_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" git push -u origin new_version
cd ..
```

#### Step 4: Store the Private Deploy Key in GCP Secret Manager

Pre-create the Secret Manager secret in your GCP project and upload the private key. Terraform reads this existing secret and grants `roles/secretmanager.secretAccessor` IAM permissions to your Cloud Run and Vertex AI Agent Engine service accounts:

```bash
# Ensure Secret Manager API is enabled (safe to re-run)
gcloud services enable secretmanager.googleapis.com --project="$YOUR_GCP_PROJECT_ID"

# Create the secret and upload the private SSH deploy key
gcloud secrets create github-deploy-key \
  --replication-policy="automatic" \
  --project="$YOUR_GCP_PROJECT_ID"

gcloud secrets versions add github-deploy-key \
  --data-file ~/.ssh/feedbackloop_deploy_key \
  --project="$YOUR_GCP_PROJECT_ID"
```

*(If you prefer a custom secret name instead of `github-deploy-key`, pass `--github-deploy-key-secret <SECRET_NAME>` to `./deploy_terraform.sh` or set `github_deploy_key_secret_name` in Terraform.)*

#### Step 5: Clone This Repository & Deploy (`./deploy.sh` or `./deploy_terraform.sh`)

Clone this repository and run **`./deploy.sh`** (no Terraform required) or **`./deploy_terraform.sh`** from the repository root:

```bash
git clone <YOUR_REPO_URL>
cd FeedbackLoop

# Option A: Pure shell deployment (no Terraform required; uses only gcloud, bq, python3)
./deploy.sh \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO" \
  -y

# Option B: Terraform deployment
./deploy_terraform.sh \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO" \
  -y
```

*`--okf-repo` is required (no default) and accepts `owner/repo` or a full GitHub SSH/HTTPS URL. If you used a custom Secret Manager secret name in Step 4, add `--github-deploy-key-secret <SECRET_NAME>`.*

`./deploy.sh` provides full parity with `./deploy_terraform.sh` (including `--dry-run`, `--build-image`, `--skip-agents`, `--create-service-account`, `--service-account`, `--allow-public-allusers`, `--enable-iap`, and `--iap-member`), reuses any pre-installed `adk`/`vertexai` Python environment before falling back to `.venv` with `pip install --no-cache-dir`, and is safe to re-run idempotently.

On a clean project, `./deploy_terraform.sh` automatically:
1. Validates `terraform`, `gcloud`, `bq`, `python3`, active `gcloud` + ADC authentication, and that the pre-created Secret Manager secret exists with an enabled version.
2. Generates a non-secret `terraform/terraform.tfvars` (if none exists) and selects a per-project Terraform workspace (`$YOUR_GCP_PROJECT_ID`).
3. Imports any pre-existing GCP resources into Terraform state (making re-runs idempotent).
4. Enables all required GCP APIs, provisions IAM, BigQuery datasets/tables/connections, Artifact Registry, builds the frontend container via Cloud Build, deploys all three Vertex AI Agent Engine agents, and wires their Reasoning Engine IDs into Cloud Run.
5. Prints the public Cloud Run `frontend_url` and health-check command upon completion.

#### Step 6: Verify & Run the Self-Improving Loop

1. Open the `frontend_url` printed at the end of Step 5.
2. In **Tab 1 (Live Conversation)**, click **Start conversation** a few times to run baseline support chats (note the dry, gatekeeping baseline demeanor and 2–3 star ratings).
3. Click **Run Auditor Agent** to analyze BigQuery telemetry and customer ratings and push synthesized OKF rules to `dynamic_context.md` on the `new_version` branch of your OKF GitHub repository.
4. In your OKF GitHub repository, open a Pull Request from `new_version` → `main`, review the generated OKF rules, and **Merge** it into `main`.
5. Back in the web UI, click **Show instructions** to confirm the merged dynamic OKF directives are loaded, then run a new conversation to observe the improved support behavior and higher CSAT scores—and explore **Tab 2 (Telemetry & Analytics)** and **Tab 3 (Customer Analysis)**.

### Configuration Reference

| Setting | Terraform Variable | `./deploy_terraform.sh` Flag | `reset_demo_state.py` Flag | Runtime Env Var | Default / Format |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **OKF GitHub Repository** | `okf_github_repo` | `--okf-repo` | `--okf-repo` | `OKF_GITHUB_REPO` | **Required (no default)**; accepts `owner/repo` or full GitHub SSH/HTTPS URL |
| **Secret Manager Deploy Key Name** | `github_deploy_key_secret_name` | `--github-deploy-key-secret` | `--deploy-key-secret` | `GITHUB_DEPLOY_KEY_SECRET_NAME` | `github-deploy-key` (must be pre-created in Secret Manager) |

### `deploy_terraform.sh` Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-p`, `--project ID` | `GOOGLE_CLOUD_PROJECT`, `terraform.tfvars`, or `gcloud` config | Target Google Cloud Project ID. |
| `--okf-repo REPO` | *(required — no default)* | Target OKF GitHub repository (`owner/repo` or full GitHub SSH/HTTPS URL) with `main` and `new_version` branches (or set `OKF_GITHUB_REPO`). |
| `--github-deploy-key-secret NAME` | `github-deploy-key` | Name of the pre-created Secret Manager secret containing the SSH private deploy key (or set `GITHUB_DEPLOY_KEY_SECRET_NAME`). |
| `--region REGION` | `us-central1` | GCP region for Cloud Run, Artifact Registry, and Vertex AI. |
| `--bq-location LOCATION` | `US` | BigQuery dataset and Gemini connection location. |
| `--artifact-repo REPO` | `cloud-run-source-deploy` | Artifact Registry Docker repository ID. |
| `--service-name NAME` | `feedbackloop-frontend` | Cloud Run frontend service name. |
| `-y`, `--auto-approve` | `false` | Apply Terraform changes without interactive confirmation. |
| `--build-image` | auto-enabled if missing | Force a Cloud Build rebuild of the frontend container image. |
| `--deploy-agents` | `true` | Deploy/update the three Vertex AI Agent Engine agents. |
| `--skip-agents` | `false` | Skip Vertex AI Agent Engine deploy scripts (infrastructure/frontend only). |
| `--plan-only` | `false` | Run `terraform plan` and exit without applying changes. |
| `-h`, `--help` | — | Display usage and all available options. |

### What Terraform Provisions

Running `./deploy_terraform.sh` (or `terraform apply` inside `terraform/`) provisions and wires together:

1. **Google Cloud APIs:** Enables `aiplatform`, `run`, `secretmanager`, `bigquery`, `bigqueryconnection`, `bigquerystorage`, `cloudbuild`, `artifactregistry`, `cloudresourcemanager`, `compute`, `iam`, `serviceusage`, `storage`, `logging`, `monitoring`, `cloudtrace`, `telemetry`, and conditionally `iap` when `enable_iap = true`.
2. **IAM Roles:** Grants required roles to both the Cloud Run application service account (`<project-number>-compute@developer.gserviceaccount.com` by default, or a dedicated `feedbackloop-app-sa`) and the Vertex AI Reasoning Engine service agent (`service-<project-number>@gcp-sa-aiplatform-re.iam.gserviceaccount.com`, including `roles/bigquery.dataEditor`, `roles/bigquery.jobUser`, `roles/bigquery.connectionUser`, `roles/secretmanager.secretAccessor`, and `roles/aiplatform.user`).
3. **BigQuery Datasets, Table & Vertex AI Connection:** Creates datasets `agent_telemetry` and `demo`, table `demo.customer_ratings`, and Cloud Resource connection `us.gemini` (with `roles/aiplatform.user` granted to its connection service account and `roles/bigquery.connectionUser` granted to the Reasoning Engine service agent so the Auditor Agent can execute BigQuery `AI.*` SQL functions).
4. **Secret Manager IAM:** Reads your pre-created Secret Manager deploy-key secret (`github-deploy-key` by default, configurable via `github_deploy_key_secret_name`) and binds `roles/secretmanager.secretAccessor` permissions.
5. **Artifact Registry & Cloud Build:** Creates the Docker repository (`cloud-run-source-deploy` by default) and builds/pushes the frontend container image via Cloud Build (`BUILD_REVISION_HASH` triggers a fresh Cloud Run revision on rebuilds).
6. **Vertex AI Agent Engine (3 Agents):** Deploys `customer_service_agent`, `customer_agent`, and `auditor_agent` with OpenTelemetry cloud export enabled (`--otel_to_cloud`), `okf_github_repo` and `github_deploy_key_secret_name` wired in, and `git` + `openssh-client` installed into the `customer_service_agent` and `auditor_agent` runtime containers for GitHub SSH deploy-key sync.
7. **Cloud Run Frontend:** Deploys `feedbackloop-frontend` with always-allocated CPU (`cpu_idle = false`), Vertex AI environment variables, Agent Engine IDs, and optional Identity-Aware Proxy protection (`enable_iap = true`, `iap_members = [...]`).

### Native Terraform Workflow

You can also invoke Terraform directly from the `terraform/` directory:

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform workspace select -or-create "$YOUR_GCP_PROJECT_ID"
terraform plan \
  -var="project_id=$YOUR_GCP_PROJECT_ID" \
  -var="okf_github_repo=$YOUR_OKF_GITHUB_REPO" \
  -var="github_deploy_key_secret_name=github-deploy-key"
terraform apply \
  -var="project_id=$YOUR_GCP_PROJECT_ID" \
  -var="okf_github_repo=$YOUR_OKF_GITHUB_REPO" \
  -var="github_deploy_key_secret_name=github-deploy-key"
```

Key Terraform outputs include `frontend_url`, `bigquery_datasets`, `customer_ratings_table`, `bq_gemini_connection_id`, `secret_manager_github_deploy_key`, `okf_github_repo`, `artifact_registry_repository`, `service_account_email`, and `vertex_ai_agent_ids`.

### Deployment Notes

* **Secret Manager Deploy Key:** Credentials are never hardcoded or written to `terraform.tfvars` or Terraform state. Pre-create the secret in Secret Manager before running Terraform (see Step 4 above). To rotate the key later, add a new version:
  ```bash
  gcloud secrets versions add github-deploy-key \
    --data-file=~/.ssh/feedbackloop_deploy_key \
    --project="$YOUR_GCP_PROJECT_ID"
  ```
  *(All Gemini model calls use Vertex AI IAM / ADC via `GOOGLE_GENAI_USE_VERTEXAI=true` and BigQuery `AI.*` functions via the `us.gemini` connection — no Gemini API key is needed.)*
* **First-Run IAM Propagation & `.venv` Recovery:**
  * On a brand-new GCP project, IAM bindings granted to the default Compute Engine / Cloud Build service account (`roles/serviceusage.serviceUsageConsumer`) can take 1–2 minutes to propagate. If `gcloud builds submit` fails on the first run with `PERMISSION_DENIED: Caller does not have required permission to use project ...`, wait ~60 seconds and re-run `./deploy_terraform.sh` (which is idempotent).
  * If `python3 -m venv .venv` fails on Debian/Ubuntu before `python3-venv` is installed, it leaves behind a partial `.venv/bin/python3` without `pip`. Install `python3-venv` (`sudo apt-get update && sudo apt-get install -y python3-venv`) and remove the incomplete `.venv` directory (`rm -rf .venv`) before re-running `./deploy_terraform.sh`.
* **Single Deployment Path:** `./deploy.sh` and `./deploy_terraform.sh` (or native `terraform apply`) are the unified deployment paths for the entire stack. Individual agents can also be redeployed directly using their `deploy.py` wrapper (always use `<agent_dir>/deploy.py` rather than bare `adk deploy agent_engine`, as `deploy.py` injects `OKF_GITHUB_REPO`, `GITHUB_DEPLOY_KEY_SECRET_NAME`, and the `git` + `openssh-client` packages required in the Agent Engine container for GitHub SSH sync):
  ```bash
  OKF_GITHUB_REPO="$YOUR_OKF_GITHUB_REPO" \
  python <agent_dir>/deploy.py --project="$YOUR_GCP_PROJECT_ID" --region=us-central1 --otel_to_cloud
  ```

---

## 7. Reset Demo State (Run Fresh Demo)

> [!WARNING]
> **Always use `reset_demo_state.py` (`TRUNCATE TABLE`) to clear demo data.** Do **not** delete/recreate the `agent_telemetry` dataset or drop `agent_telemetry.agent_events` while Vertex AI Agent Engine is warm. The ADK `BigQueryAgentAnalyticsPlugin` caches table creation in-process, so dropping or recreating the dataset/table underneath warm agent instances causes subsequent BigQuery Storage Write API writes to fail with `403` errors.

To reset the demo environment to a clean slate (reusing `YOUR_GCP_PROJECT_ID` and `YOUR_OKF_GITHUB_REPO` from Section 6, or setting `OKF_GITHUB_REPO` / `GITHUB_DEPLOY_KEY_SECRET_NAME` directly):

```bash
# Preview what will be reset (both BigQuery and Git by default)
python3 reset_demo_state.py \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO" \
  --dry-run

# Run full reset with interactive confirmation prompt
python3 reset_demo_state.py \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO"

# Run full reset automatically without confirmation (with optional custom secret name)
python3 reset_demo_state.py \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO" \
  --deploy-key-secret github-deploy-key \
  -y

# Reset ONLY BigQuery tables
python3 reset_demo_state.py --project "$YOUR_GCP_PROJECT_ID" --bq-only -y

# Reset ONLY GitHub OKF dynamic context branches (new_version and main)
python3 reset_demo_state.py \
  --project "$YOUR_GCP_PROJECT_ID" \
  --okf-repo "$YOUR_OKF_GITHUB_REPO" \
  --git-only -y
```

This utility supports:
1. **BigQuery Truncation (`--bq-only` or default):** Executes `TRUNCATE TABLE` on `demo.customer_ratings` and `agent_telemetry.agent_events` (preserving schema, clustering, partitioning, and warm Agent Engine write streams, and skipping gracefully if a table has not been lazily created yet).
2. **GitHub Context Reset (`--git-only` or default):** Uses the Secret Manager deploy key (`--deploy-key-secret` / `GITHUB_DEPLOY_KEY_SECRET_NAME`, default `github-deploy-key`) to clear `dynamic_context.md` from branch `new_version` in your OKF GitHub repository (`--okf-repo` / `OKF_GITHUB_REPO`), merge into `main`, and push both branches to restore the agent to baseline demeanor.



