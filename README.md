# Self-Improving Agent Feedback Loop & Dynamic Context Demonstration

An end-to-end, enterprise-grade demonstration of an **Autonomous Agent Feedback Loop and Self-Improving Agent System** built with **Google Agent Development Kit (ADK 2.0)**, **Gemini 3.8 Flash**, **Vertex AI Agent Engine**, **BigQuery**, **Cloud Secret Manager**, and **Cloud Run** for an electronics and home appliances e-commerce platform (**ApexHome & Electro**).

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
        GitHubRepo["GitHub Repo<br/>(gshilo/experthub_context)"]
        OKFFile["dynamic_context.md<br/>(OKF v0.2 Rules)"]
        SecretMgr["Cloud Secret Manager<br/>(gemini-api-key, github-deploy-key)"]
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

    CSAgent -->|"Fetches Dynamic Key & SSH Key"| SecretMgr
    CustAgent -->|"Fetches Dynamic Key"| SecretMgr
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
   * The Auditor persists rules to GitHub repository `gshilo/experthub_context` over SSH using the deploy key stored in Secret Manager (`github-deploy-key`):
     * **Branch Isolation (`new_version`):** The Auditor reads existing rules from `dynamic_context.md`, appends newly formulated policies and directives, and commits/pushes to branch `new_version` awaiting human review.
     * **Human Review & Merge Gate:** After human review, changes on `new_version` are merged into `main`.
5. **Immediate Dynamic Injection:**
   * On subsequent conversation turns, the Customer Service Agent retrieves `dynamic_context.md` from branch `main` of `gshilo/experthub_context` (via Secret Manager `github-deploy-key` and TTL caching) and merges the rules into its system prompt, preventing repeat mistakes and conserving tokens without requiring redeployment.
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
├── PLAN.md                            # Autonomous build and deployment specification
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

1. **Activate the Virtual Environment:**
   ```bash
   source .venv/bin/activate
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

## 6. Clean-Project Deployment with Terraform (`deploy_terraform.sh`)

The entire system can be cloned and deployed into a brand-new, empty Google Cloud project with a single command using `./deploy_terraform.sh` and the Infrastructure as Code configuration in `terraform/` (see [`terraform/README.md`](terraform/README.md) for the full variable and output reference).

### Prerequisites

Install and authenticate the following tools before deploying:

* [Terraform](https://developer.hashicorp.com/terraform/downloads) ≥ v1.5.0 (`terraform`)
* [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) (`gcloud`) and the BigQuery CLI (`bq`)
* Python 3.10+ (`python3` with `venv`)
* A Google Cloud project with **billing enabled** and IAM permissions to enable APIs and provision resources (`roles/owner` or admin roles for Vertex AI, BigQuery, Secret Manager, Cloud Run, Artifact Registry, Cloud Build, IAM, and Service Usage).

Authenticate both the `gcloud` CLI and Application Default Credentials (required by Terraform and the Python ADK deployment scripts):

```bash
gcloud auth login
gcloud auth application-default login
```

### Quick Start (Brand-New GCP Project)

Clone the repository and run `./deploy_terraform.sh` from the repository root:

```bash
git clone <YOUR_REPO_URL>
cd experthub

./deploy_terraform.sh \
  --project <YOUR_PROJECT_ID> \
  --github-deploy-key-file /path/to/id_ed25519 \
  --gemini-api-key "YOUR_GEMINI_API_KEY" \
  -y
```

On a clean project, `./deploy_terraform.sh` automatically:
1. Validates `terraform`, `gcloud`, `bq`, `python3`, and active `gcloud` + ADC authentication.
2. Generates a non-secret `terraform/terraform.tfvars` (if none exists) and selects a per-project Terraform workspace (`<YOUR_PROJECT_ID>`).
3. Imports any pre-existing GCP resources into Terraform state (making re-runs idempotent).
4. Auto-enables Cloud Build if the frontend image is not yet present in Artifact Registry, deploys all three Vertex AI Agent Engine agents, and synchronizes their Reasoning Engine IDs into Cloud Run.
5. Prints the public Cloud Run `frontend_url` and health-check command upon completion.

### `deploy_terraform.sh` Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-p`, `--project ID` | `GOOGLE_CLOUD_PROJECT`, `terraform.tfvars`, or `gcloud` config | Target Google Cloud Project ID. |
| `--region REGION` | `us-central1` | GCP region for Cloud Run, Artifact Registry, and Vertex AI. |
| `--bq-location LOCATION` | `US` | BigQuery dataset and Gemini connection location. |
| `--artifact-repo REPO` | `cloud-run-source-deploy` | Artifact Registry Docker repository ID. |
| `--service-name NAME` | `experthub-frontend` | Cloud Run frontend service name. |
| `--github-deploy-key-file PATH` | *(optional)* | Path to SSH private deploy key file for GitHub OKF sync (passed via `TF_VAR_github_deploy_key`; never written to `terraform.tfvars`). |
| `--gemini-api-key KEY` | *(optional)* | Optional Gemini API key fallback (passed via `TF_VAR_gemini_api_key`; never written to `terraform.tfvars`). |
| `-y`, `--auto-approve` | `false` | Apply Terraform changes without interactive confirmation. |
| `--build-image` | auto-enabled if missing | Force a Cloud Build rebuild of the frontend container image. |
| `--deploy-agents` | `true` | Deploy/update the three Vertex AI Agent Engine agents. |
| `--skip-agents` | `false` | Skip Vertex AI Agent Engine deploy scripts (infrastructure/frontend only). |
| `--plan-only` | `false` | Run `terraform plan` and exit without applying changes. |
| `-h`, `--help` | — | Display usage and all available options. |

### What Terraform Provisions

Running `./deploy_terraform.sh` (or `terraform apply` inside `terraform/`) provisions and wires together:

1. **Google Cloud APIs:** Enables `aiplatform`, `run`, `secretmanager`, `bigquery`, `bigqueryconnection`, `bigquerystorage`, `cloudbuild`, `artifactregistry`, `cloudresourcemanager`, `compute`, `iam`, `serviceusage`, `storage`, `logging`, `monitoring`, `cloudtrace`, `telemetry`, and conditionally `iap` when `enable_iap = true`.
2. **IAM Roles:** Grants required roles to both the Cloud Run application service account (`<project-number>-compute@developer.gserviceaccount.com` by default, or a dedicated `experthub-app-sa`) and the Vertex AI Reasoning Engine service agent (`service-<project-number>@gcp-sa-aiplatform-re.iam.gserviceaccount.com`).
3. **BigQuery Datasets, Table & Vertex AI Connection:** Creates datasets `agent_telemetry` and `demo`, table `demo.customer_ratings`, and Cloud Resource connection `us.gemini` (with `roles/aiplatform.user` granted to its connection service account for BigQuery `AI.*` SQL functions).
4. **Secret Manager:** Creates secrets `github-deploy-key` and `gemini-api-key`, binds secret accessor permissions, and optionally creates secret versions when values are supplied.
5. **Artifact Registry & Cloud Build:** Creates the Docker repository (`cloud-run-source-deploy` by default) and builds/pushes the frontend container image via Cloud Build (`BUILD_REVISION_HASH` triggers a fresh Cloud Run revision on rebuilds).
6. **Vertex AI Agent Engine (3 Agents):** Deploys `customer_service_agent`, `customer_agent`, and `auditor_agent` with OpenTelemetry cloud export enabled (`--otel_to_cloud`).
7. **Cloud Run Frontend:** Deploys `experthub-frontend` with always-allocated CPU (`cpu_idle = false`), Vertex AI environment variables, Agent Engine IDs, and optional Identity-Aware Proxy protection (`enable_iap = true`, `iap_members = [...]`).

### Native Terraform Workflow

You can also invoke Terraform directly from the `terraform/` directory:

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform workspace select -or-create <YOUR_PROJECT_ID>
terraform plan -var="project_id=<YOUR_PROJECT_ID>"
terraform apply -var="project_id=<YOUR_PROJECT_ID>"
```

Key Terraform outputs include `frontend_url`, `bigquery_datasets`, `customer_ratings_table`, `bq_gemini_connection_id`, `secret_manager_github_deploy_key`, `secret_manager_gemini_api_key`, `artifact_registry_repository`, `service_account_email`, and `vertex_ai_agent_ids`.

### Deployment Notes

* **Secrets (`github-deploy-key` & `gemini-api-key`):** Credentials are never hardcoded or written to `terraform.tfvars`. Supply them at deploy time via `--github-deploy-key-file` / `--gemini-api-key` or `TF_VAR_github_deploy_key` / `TF_VAR_gemini_api_key` environment variables, or add secret versions after provisioning:
  ```bash
  gcloud secrets versions add github-deploy-key \
    --data-file=/path/to/id_ed25519 \
    --project=<YOUR_PROJECT_ID>

  printf '%s' "YOUR_GEMINI_API_KEY" | gcloud secrets versions add gemini-api-key \
    --data-file=- \
    --project=<YOUR_PROJECT_ID>
  ```
  *(Vertex AI is enabled by default for inference; `gemini-api-key` is only needed as a fallback.)*
* **OKF GitHub Repository (`gshilo/experthub_context`) for Forks / New Projects:** By default, the Customer Service Agent, Auditor Agent, and `reset_demo_state.py` synchronize `dynamic_context.md` with `gshilo/experthub_context` over SSH using `github-deploy-key`. If you are deploying a fork or want an isolated context store for your own GCP project, create your own GitHub repository with `main` and `new_version` branches, register a **write-enabled SSH deploy key** on that repository, store its private key in `github-deploy-key`, and update the repository URL references accordingly.
* **Manual / Step-by-Step Alternative:** For classroom or walkthrough environments, [`deploy_all.sh`](deploy_all.sh) provides a flat sequential command guide, and individual agents can be redeployed directly with `python <agent_dir>/deploy.py --project=<YOUR_PROJECT_ID> --region=us-central1 --otel_to_cloud`.

---

## 7. Reset Demo State (Run Fresh Demo)

> [!WARNING]
> **Always use `reset_demo_state.py` (`TRUNCATE TABLE`) to clear demo data.** Do **not** delete/recreate the `agent_telemetry` dataset or drop `agent_telemetry.agent_events` while Vertex AI Agent Engine is warm. The ADK `BigQueryAgentAnalyticsPlugin` caches table creation in-process, so dropping or recreating the dataset/table underneath warm agent instances causes subsequent BigQuery Storage Write API writes to fail with `403` errors.

To reset the demo environment to a clean slate:

```bash
# Preview what will be reset (both BigQuery and Git by default)
python3 reset_demo_state.py --project <YOUR_PROJECT_ID> --dry-run

# Run full reset with interactive confirmation prompt
python3 reset_demo_state.py --project <YOUR_PROJECT_ID>

# Run full reset automatically without confirmation
python3 reset_demo_state.py --project <YOUR_PROJECT_ID> -y

# Reset ONLY BigQuery tables
python3 reset_demo_state.py --project <YOUR_PROJECT_ID> --bq-only -y

# Reset ONLY GitHub OKF dynamic context branches (new_version and main)
python3 reset_demo_state.py --project <YOUR_PROJECT_ID> --git-only -y
```

This utility supports:
1. **BigQuery Truncation (`--bq-only` or default):** Executes `TRUNCATE TABLE` on `demo.customer_ratings` and `agent_telemetry.agent_events` (preserving schema, clustering, partitioning, and warm Agent Engine write streams, and skipping gracefully if a table has not been lazily created yet).
2. **GitHub Context Reset (`--git-only` or default):** Uses Secret Manager `github-deploy-key` to clear `dynamic_context.md` from branch `new_version` in `gshilo/experthub_context`, merge into `main`, and push both branches to restore the agent to baseline demeanor.



