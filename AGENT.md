# FeedbackLoop Agent Ecosystem Specification (`AGENT.md`)

Welcome to the **ApexHome & Electro Self-Improving Agent System** specification. This document outlines the architecture, personas, behavioral protocols, dynamic context integration, and security/credential management across all autonomous agents in the FeedbackLoop platform.

---

## 1. System Architecture Overview

FeedbackLoop is a closed-loop, self-improving multi-agent system built on the **Google Agent Development Kit (ADK 2.0)**, powered by **Gemini 3.8 Flash**, integrated with **Vertex AI Agent Engine**, **BigQuery Agent Analytics**, and **Google Cloud Secret Manager**.

```
┌────────────────────────────────────────────────────────────────────────┐
│                       FeedbackLoop Multi-Agent System                  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
         ┌──────────────────────────┼──────────────────────────┐
         ▼                          ▼                          ▼
┌──────────────────┐       ┌──────────────────┐       ┌──────────────────┐
│  Customer Agent  │       │ Customer Service │       │  Auditor Agent   │
│   (Simulator)    │       │     Agent        │       │  (Optimization)  │
└────────┬─────────┘       └────────┬─────────┘       └────────┬─────────┘
         │                          │                          │
         │   Evaluations / Ratings  │   Telemetry & Spans      │
         └─────────────┬────────────┴─────────────┬────────────┘
                       ▼                          ▼
         ┌─────────────────────────────────────────────────────┐
         │     BigQuery Datasets (demo & agent_telemetry)      │
         └─────────────────────────┬───────────────────────────┘
                                   │
                                   ▼
         ┌─────────────────────────────────────────────────────┐
         │  Dynamic OKF Rules in GitHub (<YOUR_OKF_GITHUB_REPO>)│
         │        (dynamic_context.md: new_version -> main)    │
         └─────────────────────────────────────────────────────┘
```

The system consists of three specialized agents:
1. [**Customer Service Agent**](customer_service_agent/AGENT.md): Realistic human-like customer support agent on live chat (max 2-3 sentences, plain text without bolding or long dashes, non-sycophantic tone with realistic pushback and slight conflict when defending store policies).
2. [**Customer Simulator Agent**](customer_agent/AGENT.md): Model-driven simulator (`gemini-3.8-flash`) generating novel personas, diverse complaints, and authentic multi-turn pushback live on every session trigger.
3. [**Auditor Agent**](auditor_agent/AGENT.md): Multi-stage analytical engine evaluating CSAT ratings and telemetry, formulating token optimizations, authoring Open Knowledge Format (OKF v0.2) rules, and powering the Customer Analysis engine with in-database BigQuery AI functions and A2UI 0.9.1 dynamic visualizations.

---

## 2. Model Authentication & Secret Manager Credentials

### Zero Hardcoding Policy
In accordance with Google Cloud enterprise security best practices:
* **API keys are NEVER stored hardcoded in source code, configuration files, Dockerfiles, or git repositories.**
* Credentials are securely provisioned and stored in **Google Cloud Secret Manager**.

### Secret Manager Credential Inventory
| Secret ID | Version | Description | Target Component |
| :--- | :--- | :--- | :--- |
| `github-deploy-key` *(default; configurable via `GITHUB_DEPLOY_KEY_SECRET_NAME`)* | `latest` | Pre-created SSH deploy key for `<YOUR_OKF_GITHUB_REPO>` (`OKF_GITHUB_REPO`) OKF sync | Customer Service, Auditor, Reset CLI |

### Vertex AI IAM / ADC Authentication
All Gemini model inference (`gemini-3.8-flash`) authenticates natively through **Google Cloud IAM / Application Default Credentials (ADC)**—no Gemini API key is required:
1. All three agents and the Cloud Run frontend set `GOOGLE_GENAI_USE_VERTEXAI=true` and `GOOGLE_CLOUD_LOCATION=global`, routing `google.genai.Client` and ADK `Agent` calls through Vertex AI using the service account's `roles/aiplatform.user` role.
2. BigQuery AI functions (`AI.IF`, `AI.GENERATE`, `AI.CLASSIFY`, `AI.SCORE`) authenticate via the `us.gemini` BigQuery Cloud Resource connection service account (`roles/aiplatform.user`).

---

## 3. Dynamic Context & GitHub Lifecycle

The system self-improves by maintaining an Open Knowledge Format (OKF v0.2) document (`dynamic_context.md`) in your configured GitHub repository (`OKF_GITHUB_REPO`, accepting `owner/repo` or a full GitHub SSH/HTTPS URL), authenticated over SSH via a pre-created Google Cloud Secret Manager secret (`github-deploy-key` by default, configurable via `GITHUB_DEPLOY_KEY_SECRET_NAME`).

### Branching & Dynamic Loading Protocol:
1. **Auditor Rule Authoring (`new_version` branch):**
   * The Auditor Agent clones `<YOUR_OKF_GITHUB_REPO>` using the deploy key secret from Secret Manager.
   * Reads existing OKF rules from `dynamic_context.md` (if present), deduplicates newly formulated policies and directives, and commits/pushes the updated file to branch `new_version` awaiting human review.
2. **Human Review & Promotion (`new_version` -> `main`):**
   * An operator reviews the proposed OKF rule changes on `new_version` and merges them into `main`.
3. **Live Context Consumption (`main` branch):**
   * The Customer Service Agent retrieves `dynamic_context.md` from branch `main` of `<YOUR_OKF_GITHUB_REPO>` (using the deploy key secret from Secret Manager with TTL caching).
   * When dynamic rules are present on `main`, they supersede baseline friction and gatekeeping. If the file is not yet populated on `main`, the agent uses its baseline demeanor.

---

## 4. Agent Profiles & Reference Documentation

* [**Customer Service Agent Documentation (`customer_service_agent/AGENT.md`)**](customer_service_agent/AGENT.md): Realistic human-like customer support representative protocols, strict 2-3 sentence response limits, zero markdown bolding (`**`), zero long dashes, dynamic order registry (`register_customer_order`), instruction inspection tool (`get_instructions`), fuzzy catalog search, and realistic slight conflict when defending store policies.
* [**Customer Simulator Agent Documentation (`customer_agent/AGENT.md`)**](customer_agent/AGENT.md): Live model-based persona synthesis (`gemini-3.8-flash`), live turn generation (`generate_customer_turn`), diverse mixtures of problem domains, products, personalities, and patience, multi-turn dialogue progression, and BigQuery customer ratings persistence rubric (`demo.customer_ratings`).
* [**Auditor Agent Documentation (`auditor_agent/AGENT.md`)**](auditor_agent/AGENT.md): 3-stage sequential multi-agent audit pipeline (Telemetry Analyzer, Token Efficiency Optimizer, OKF Author & Committer), BigQuery AI pushdown engine (`query_customer_analysis_static_bq`, `process_customer_analysis_query`), dynamic A2UI 0.9.1 protocol generation, BigQuery AI functions skill (`bigquery-ai-functions`), ADK Agent Analytics telemetry skill (`adk-agent-telemetry`), and GitHub sync protocol.
* [**Frontend Application Documentation (`frontend/AGENT.md`)**](frontend/AGENT.md): Flask orchestration, dynamic ADK `InMemoryRunner` session execution, SSE streaming protocol, Customer Analysis tab (static BigQuery AI dashboard & dynamic A2UI 0.9.1 surfaces), "Show instructions" inspection modal and API (`/api/agent/instructions`), telemetry graphs, and human-in-the-loop review interface.

---

## 5. Runtime Dependencies & Observability Standards

All agents and services adhere to the following dependency and telemetry baselines:
* `google-cloud-aiplatform[agent_engines]` ≥ `1.126.1`
* `google-adk` ≥ `1.18.0`
* `google-genai` ≥ `1.0.0`
* `google-cloud-secret-manager` ≥ `2.31.0`
* `google-cloud-bigquery` ≥ `3.46.0`
* Telemetry enabled via `--otel_to_cloud`, exporting traces, spans, and metrics to Google Cloud Trace, BigQuery, and Vertex AI Agent Engine Observability.

---

## 6. Deployed Vertex AI Agent Engine Endpoints & Reasoning Engine IDs

After deploying with `./deploy_terraform.sh` (or `terraform apply`), Terraform outputs the provisioned resource identifiers and URLs for your GCP project:

| Component | Architecture | Resource Identifier Pattern | Terraform Output |
| :--- | :--- | :--- | :--- |
| **Customer Service Agent** | Vertex AI Agent Engine | `projects/<YOUR_GCP_PROJECT_NUMBER>/locations/<REGION>/reasoningEngines/<REASONING_ENGINE_ID>` | `vertex_ai_agent_ids` |
| **Customer Simulator Agent** | Vertex AI Agent Engine | `projects/<YOUR_GCP_PROJECT_NUMBER>/locations/<REGION>/reasoningEngines/<REASONING_ENGINE_ID>` | `vertex_ai_agent_ids` |
| **Auditor Agent** | Vertex AI Agent Engine | `projects/<YOUR_GCP_PROJECT_NUMBER>/locations/<REGION>/reasoningEngines/<REASONING_ENGINE_ID>` | `vertex_ai_agent_ids` |
| **Frontend Web Application** | Google Cloud Run | Service: `feedbackloop-frontend` (`<YOUR_CLOUD_RUN_URL>`) | `frontend_url` |

### Component Redeployment Commands:
```bash
# Redeploy Customer Service Agent to Vertex AI Agent Engine
OKF_GITHUB_REPO=<YOUR_OKF_GITHUB_REPO> \
python customer_service_agent/deploy.py \
    --project=<YOUR_GCP_PROJECT_ID> \
    --region=us-central1 \
    --agent_engine_id=<REASONING_ENGINE_ID> \
    --otel_to_cloud

# Redeploy Customer Simulator Agent to Vertex AI Agent Engine
python customer_agent/deploy.py \
    --project=<YOUR_GCP_PROJECT_ID> \
    --region=us-central1 \
    --agent_engine_id=<REASONING_ENGINE_ID> \
    --otel_to_cloud

# Redeploy Auditor Agent to Vertex AI Agent Engine
OKF_GITHUB_REPO=<YOUR_OKF_GITHUB_REPO> \
python auditor_agent/deploy.py \
    --project=<YOUR_GCP_PROJECT_ID> \
    --region=us-central1 \
    --agent_engine_id=<REASONING_ENGINE_ID> \
    --otel_to_cloud

# Redeploy Frontend Web Application to Google Cloud Run (or run ./deploy_terraform.sh --build-image)
gcloud run deploy feedbackloop-frontend \
    --source . \
    --region us-central1 \
    --project <YOUR_GCP_PROJECT_ID> \
    --allow-unauthenticated \
    --set-env-vars GOOGLE_CLOUD_PROJECT=<YOUR_GCP_PROJECT_ID>,GCP_REGION=us-central1
```

---

## 7. Dynamic Simulation & Creative Customer Service Architecture

To eliminate conversational rigidity, repetitive dialogues, and rigid script formulas, the interaction pipeline was re-architected across all three layers:

```
┌────────────────────────────────────────────────────────────────────────┐
│                        Frontend Orchestrator (app.py)                  │
│  - Triggers live persona synthesis                                     │
│  - Automatically registers order in Customer Service Agent             │
│  - Executes live back-and-forth loop using ADK InMemoryRunner (35s)   │
│  - Emits real-time SSE events with human pacing (5-7s)                 │
└──────────────────┬──────────────────────────────────┬──────────────────┘
                   │                                  │
                   ▼                                  ▼
      ┌─────────────────────────┐        ┌─────────────────────────┐
      │ Customer Simulator Agent│        │ Customer Service Agent  │
      │   (customer_agent)      │        │ (customer_service_agent)│
      ├─────────────────────────┤        ├─────────────────────────┤
      │ • 20+ Problem Domains   │        │ • Dynamic Order Registry│
      │ • 22 Product Categories │        │ • Fuzzy Catalog Lookup  │
      │ • Live Persona Synthesis│        │ • Creative Compromises  │
      │ • Live Turn Generation  │        │ • Diagnostic Checklists │
      │ • Authentic Pushback    │        │ • BigQuery Telemetry    │
      │ • Evaluates CSAT (1-5)  │        │ • Dynamic OKF Rules     │
      └─────────────────────────┘        └─────────────────────────┘
```

### 1. Elimination of Legacy Canned Scripts
* **Legacy Bottleneck:** Previously, `frontend/app.py` employed static keyword matching (`_build_conversation_script`) mapping terms like `"tv"`, `"fridge"`, or `"washer"` into 10 hardcoded dialog scripts.
* **Modern Architecture:** Canned scripts have been completely removed. Conversations are 100% generated live in real time using `gemini-3.8-flash`, with `generate_customer_turn()` producing authentic customer replies to actual service statements.

### 2. Elimination of Catalog and Order Deadlocks
* **Legacy Bottleneck:** Customer Service tools (`check_order_status`, `lookup_billing_and_refund_status`, `initiate_return`) originally checked only 10 hardcoded orders (`ORD-1001` through `ORD-1010`) and 6 static products. When the simulator generated a new order ID or appliance, tools failed with *"Order not found"*, stalling the dialogue.
* **Modern Solution (`register_customer_order`):**
  * `customer_service_agent/agent.py` exposes `register_customer_order(...)`, maintaining an in-memory dynamic order registry (`_DYNAMIC_ORDERS_REGISTRY`).
  * On every session initiation, `frontend/app.py` registers the customer's dynamically generated order, shipping carrier, tracking number, and product specifications.
  * `search_product_catalog()` includes fuzzy fallback parsing so arbitrary consumer appliances and electronic gadgets are recognized and provided with technical specs.

### 3. Emotional Realism & Authentic Multi-Turn Progression
* **Domain & Circumstantial Diversity:** Seeded across 20+ problem categories (firmware handshakes, defrost errors, carrier misdeliveries, pre-auth holds, restocking fees) and high-stakes real-world contexts (sleeping infant during storm, guests arriving in 2 hours, sim racing tournaments).
* **Variable Pushback:** Customers have distinct patience levels (Low, Moderate, High) and do not concede on turn 1 or 2. They question fees, verify diagnostics, and negotiate alternatives.

### 4. Human-Like Customer Service Communication & Baseline vs. Post-Audit Behavior
* **Strict Sentence Limit:** Customer service agent responses are strictly capped at 2 to 3 sentences maximum per turn. No essays, multi-paragraph explanations, or multi-step bulleted lists.
* **Plain Text Only (Zero Bolding & Long Dashes):** Absolutely zero markdown bolding (`**`) and zero long dashes (`—`, `–`, `--`) in responses. Plain conversational chat text only.
* **Baseline Demeanor & Strict Gatekeeping (Pre-Audit):** When no Dynamic OKF Directives are active, the agent acts like a dry, strictly procedural rep who withholds immediate fee waivers or hassle-free approvals on early turns (even when internal tools output pre-generated RMA codes or waiver notes), insists on DIY troubleshooting first, enforces the 15% open-box restocking fee and 48-hour carrier trace waits, and offers only reluctant, conditional resolutions after customer pushback.
* **Post-Audit Improvement (OKF Directives Active):** When Dynamic OKF Directives from the Auditor Agent are present on `main`, they supersede baseline gatekeeping and friction, enabling the agent to proactively issue RMAs, waive restocking/freight fees on defects or exchanges, schedule technicians, and resolve issues smoothly.

