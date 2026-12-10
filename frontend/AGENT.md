# Frontend Web Application Orchestration (AGENT.md)

## 1. System Role & Responsibilities
The **Frontend Web Application** is a pure orchestration and presentation layer. **It never interacts directly with BigQuery** (no `google-cloud-bigquery` dependency, no direct SQL queries, and no BigQuery IAM roles on the frontend service account). Instead, it communicates exclusively with the three deployed **Vertex AI Agent Engine** agents and presents their outputs to the end user:
1. Coordinates live interactions between the **Customer Simulator Agent** (`CUSTOMER_AGENT_ID`) and **Customer Service Agent** (`CUSTOMER_SERVICE_AGENT_ID`).
2. Streams real-time turns to the browser over **Server-Sent Events (SSE)** with authentic human chat pacing (~5–7s per turn, with animated typing indicators and live status updates).
3. Facilitates interactive manual termination ("End conversation") that delegates customer evaluation and rating persistence exclusively to the **Customer Simulator Agent**.
4. Delegates all **Auditor Agent** (`AUDITOR_AGENT_ID`) operations—audit pipeline execution (`run_audit_pipeline`), default audit queries (`get_default_audit_queries`), customer analysis dashboard (`query_customer_analysis_static_bq`), natural-language customer analysis queries (`process_customer_analysis_query`), and Tab 2 analytics (`get_analytics_summary`, `get_analytics_charts`)—to the deployed Auditor Agent and renders its structured output using **Chart.js** and **A2UI 0.9.1**.
5. Delegates `/api/agent/instructions` directly to the deployed **Customer Service Agent**'s `get_instructions` tool.
6. Enforces human-like response sanitization (`_sanitize_human_service_text`) capping customer service agent messages to 2–3 sentences and stripping bolding (`**`) and em/en/double-dashes (`—`, `–`, `--`).

---

## 2. Server-Sent Events (SSE) Protocol

### Endpoint: `GET /api/conversation/stream/<session_id>`
Content-Type: `text/event-stream`

### Event Types:
* `event: init`: Emitted immediately upon session launch with generated customer persona (`customer_name`, `product`, `issue`).
* `event: typing`: Emitted during typing and system review/search periods (`sender`, `name`, `status_text`, `tools`, `timestamp`).
* `event: customer_turn`: Emitted when the simulated customer speaks (`text`, `turn_index`, `timestamp`).
* `event: service_turn`: Emitted when the customer service agent responds (`text`, `turn_index`, `tools_called`, `latency_ms`).
* `event: rating`: Emitted when the customer rates the interaction (`rating` [1–5], `description`, `customer_id`).
* `event: complete`: Emitted when the session is finalized and persisted.
* `event: aborted`: Emitted when the user manually terminates the dialogue early.

### Endpoint: `POST /api/conversation/prewarm`
Triggers and reports status of the 2-slot background dialog pre-warming pool (`PREWARM_POOL_TARGET = 2`). Each pre-warmed slot prepares a live Customer Persona (Turn 1), dynamic order registration, ADK `InMemoryRunner` session on a shared persistent event loop, OKF dynamic context, and the first Customer Service reply (Turn 2). Consuming a slot via `POST /api/conversation/start` immediately triggers background replenishment, and `POST /api/auditor/run` invalidates and rebuilds the pool with the updated OKF rules.

---

## 3. UI Workflows & User Actions

### Tab 1: Live Conversation & Auditor Workspace
* **Start conversation:** Pops a pre-warmed dialog slot (`< 50ms` response time), renders the customer's opening message (Turn 1) in `~0.3s` and the pre-warmed Customer Service reply (Turn 2) in `~1.5s`, and streams Turn 3+ live while overlapping LLM generation with the current turn's typing animation. Displays animated typing indicators while agents formulate replies.
* **End conversation:** Triggers immediate graceful abortion, prompting the **Customer Simulator Agent** to evaluate the interaction up to that point and persist its rating via its own tools.
* **Show instructions:** Queries `/api/agent/instructions`, which delegates to the deployed **Customer Service Agent**'s `get_instructions` tool on Vertex AI Agent Engine to retrieve its full system prompt—including dynamic OKF rules loaded from `dynamic_context.md` on the `main` branch of your configured OKF GitHub repository (`OKF_GITHUB_REPO`, authenticated via Secret Manager `github-deploy-key`) and behavioral style constraints—and renders them in an interactive modal with copy functionality and status badges, as well as an inline viewer.
* **Run Auditor Agent:** Invokes the deployed **Auditor Agent**'s `run_audit_pipeline` tool on demand, displays detected policy/latency issues, token optimization metrics, and synchronizes merged OKF rules to `dynamic_context.md` on the `new_version` branch of your configured OKF GitHub repository (`OKF_GITHUB_REPO`) via Git over SSH using the deploy key secret from Secret Manager (`GITHUB_DEPLOY_KEY_SECRET_NAME`, default `github-deploy-key`), awaiting human review before merging to `main`. Displays branch badge (`new_version` / `main`), review status, and GitHub synchronization status.

### Tab 2: Telemetry & Analytics Dashboard
* **CSAT Distribution:** Bar chart showing 1 to 5 star rating counts (fetched from the **Auditor Agent** via `get_analytics_charts`).
* **Latency over Time:** Line chart displaying turn response times and 95th percentile latency.
* **Token Consumption:** Bar chart contrasting input vs. output token counts.
* **Tool Usage Breakdown:** Donut chart illustrating calls to catalog search, order lookup, warranty policy, and return initiation tools.
* **Auto-Refresh Toggle:** Automatically refreshes metrics from the **Auditor Agent** (`get_analytics_summary` and `get_analytics_charts`) every 15 seconds.

### Tab 3: Customer Analysis (Auditor AI & A2UI 0.9.1)
* **Static Dashboard (Top Section):**
  * **Customer Sentiment:** Sentiment distribution (Positive, Neutral, Negative) computed with BigQuery AI reasoning (`AI.CLASSIFY` / `AI.GENERATE`).
  * **Customer Satisfaction:** Star rating distribution (1-5 stars) and verbal feedback praises/complaints synthesized directly in BigQuery from `demo.customer_ratings`.
  * **Product Rating by Returns & Defects:** Product-level ratings, defect incidence %, return counts, and primary reported defect descriptions.
  * **Auditor BigQuery AI Pushdown Trace:** Expandable view of the SQL query, duration (~850ms), and AI functions used (`AI.IF`, `AI.GENERATE`).
  * **Refresh Analysis:** On-demand refresh button backed by `/api/customer-analysis/dashboard` with 60-second in-memory caching.
* **Dynamic Query & Visualization (Bottom Section):**
  * **Natural Language Text Box:** Enables users to ask arbitrary customer service, defect, return, or satisfaction questions.
  * **One-Click Suggestion Chips:** Quick execution for popular queries ("Satisfaction over time", "Top defect complaints by product", "Negative verbal feedback drivers", "Return reasons vs star ratings", "Appliance sentiment breakdown").
  * **Auditor Agent Backend (`POST /api/customer-analysis/query`):** Pushes down AI reasoning to BigQuery with BigQuery AI functions and formats response into **A2UI 0.9.1** protocol format.
  * **A2UI 0.9.1 Client Engine:** Standard-compliant client renderer converting A2UI v0.9.1 adjacency list messages (`createSurface`, `updateComponents`, `updateDataModel`) into interactive cards, metric callouts, responsive tables, and dynamic Chart.js visualizations.
  * **Auditor SQL Trace & A2UI Inspector:** Collapsible panel showing the executed BigQuery SQL with execution duration, plus a dedicated "View A2UI 0.9.1 JSON" modal.

---

## 4. Runtime Dependencies, Telemetry & Agent Engine Observability
In order to enable logging, telemetry, and Observability settings in Vertex AI Agent Engine across the orchestration pipeline, ensure all agents are using:
* `google-cloud-aiplatform[agent_engines]` ≥ v1.126.1
* `google-adk` ≥ v1.18.0
* Deployment configured with `--otel_to_cloud` and environment variables `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true` and `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`.

These library standards provide comprehensive Cloud Logging capture, OpenTelemetry tracing, and Observability integration across all deployed agents.

---

## 5. Model Authentication & Secret Manager Key Management
* **Vertex AI IAM / ADC Authentication:** The frontend delegates all agent execution to Vertex AI Agent Engine via IAM (`roles/aiplatform.user`), and all agents authenticate Gemini calls via Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true`)—no Gemini API key is required.
* **GitHub Context Sync Authentication:** Both the Customer Service Agent (reading `main`) and Auditor Agent (pushing to `new_version`) authenticate to your configured OKF GitHub repository (`OKF_GITHUB_REPO`) over SSH using the pre-created deploy key stored in Google Cloud Secret Manager (`github-deploy-key`, configured via `GITHUB_DEPLOY_KEY_SECRET_NAME`).
* **Zero-Hardcoding Policy:** The application does not store credentials or SSH deploy keys in plaintext or hardcode them in Dockerfiles or Cloud Run environment variables.

---

## 6. Cloud Run Deployment & Service Configuration
* **Service Name:** `feedbackloop-frontend`
* **Live Service URL:** `<YOUR_CLOUD_RUN_URL>` (available in Terraform output `frontend_url`)
* **Associated Agent Engine IDs** (available in Terraform output `vertex_ai_agent_ids`):
  * `CUSTOMER_SERVICE_AGENT_ID`: `<CUSTOMER_SERVICE_REASONING_ENGINE_ID>`
  * `CUSTOMER_AGENT_ID`: `<CUSTOMER_SIMULATOR_REASONING_ENGINE_ID>`
  * `AUDITOR_AGENT_ID`: `<AUDITOR_REASONING_ENGINE_ID>`
* **Redeployment Command** (or run `./deploy_terraform.sh --build-image`):
  ```bash
  gcloud run deploy feedbackloop-frontend \
      --source . \
      --region us-central1 \
      --project <YOUR_GCP_PROJECT_ID> \
      --allow-unauthenticated \
      --set-env-vars GOOGLE_CLOUD_PROJECT=<YOUR_GCP_PROJECT_ID>,GCP_REGION=us-central1,OKF_GITHUB_REPO=<YOUR_OKF_GITHUB_REPO>,GITHUB_DEPLOY_KEY_SECRET_NAME=github-deploy-key,CUSTOMER_SERVICE_AGENT_ID=<CUSTOMER_SERVICE_REASONING_ENGINE_ID>,CUSTOMER_AGENT_ID=<CUSTOMER_SIMULATOR_REASONING_ENGINE_ID>,AUDITOR_AGENT_ID=<AUDITOR_REASONING_ENGINE_ID>
  ```


