data "google_project" "current" {
  project_id = var.project_id
}

# ==============================================================================
# 1. API Services Enablement
# ==============================================================================
locals {
  base_required_services = [
    "aiplatform.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "bigquery.googleapis.com",
    "bigqueryconnection.googleapis.com",
    "bigquerystorage.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "serviceusage.googleapis.com",
    "storage.googleapis.com", # Required by `adk deploy agent_engine` staging (not used for OKF context storage)
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "cloudtrace.googleapis.com",
    "telemetry.googleapis.com"
  ]

  required_services = concat(
    local.base_required_services,
    var.enable_iap ? ["iap.googleapis.com"] : []
  )
}

resource "google_project_service" "apis" {
  for_each                   = toset(local.required_services)
  project                    = var.project_id
  service                    = each.key
  disable_on_destroy         = false
  disable_dependent_services = false
}

# ==============================================================================
# 2. Service Account & IAM Roles
# ==============================================================================
resource "google_service_account" "app_sa" {
  count        = var.use_existing_service_account ? 0 : 1
  account_id   = var.service_account_id
  display_name = "FeedbackLoop Application Service Account"
  description  = "Dedicated service account for FeedbackLoop Cloud Run and Vertex AI agents"
  project      = var.project_id

  depends_on = [google_project_service.apis]
}

locals {
  app_service_account_email = var.use_existing_service_account ? (
    var.existing_service_account_email != "" ? var.existing_service_account_email : "${data.google_project.current.number}-compute@developer.gserviceaccount.com"
  ) : google_service_account.app_sa[0].email

  sa_roles = [
    "roles/secretmanager.secretAccessor",
    "roles/aiplatform.user",
    "roles/serviceusage.serviceUsageConsumer",
    "roles/run.invoker",
    "roles/storage.admin", # Required for `adk deploy agent_engine` staging buckets (not an OKF bucket)
    "roles/artifactregistry.writer",
    "roles/logging.logWriter",
    "roles/cloudbuild.builds.builder"
  ]
}

resource "google_project_iam_member" "sa_permissions" {
  for_each = toset(local.sa_roles)
  project  = var.project_id
  role     = each.key
  member   = "serviceAccount:${local.app_service_account_email}"

  depends_on = [google_project_service.apis]
}

# Vertex AI & Reasoning Engine Service Agent IAM permissions
locals {
  aiplatform_sa_email       = "service-${data.google_project.current.number}@gcp-sa-aiplatform.iam.gserviceaccount.com"
  reasoning_engine_sa_email = "service-${data.google_project.current.number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"

  aiplatform_sa_roles = [
    "roles/serviceusage.serviceUsageConsumer"
  ]

  reasoning_engine_roles = [
    "roles/aiplatform.user",
    "roles/bigquery.dataEditor",
    "roles/bigquery.jobUser",
    "roles/bigquery.connectionUser",
    "roles/secretmanager.secretAccessor",
    "roles/storage.objectAdmin", # Required for `adk deploy agent_engine` staging artifacts (not an OKF bucket)
    "roles/serviceusage.serviceUsageConsumer",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter"
  ]
}

resource "null_resource" "ensure_aiplatform_service_identities" {
  triggers = {
    project_id = var.project_id
  }

  provisioner "local-exec" {
    command = "python3 -c 'import urllib.request, subprocess; tok=subprocess.check_output([\"gcloud\",\"auth\",\"print-access-token\"], text=True).strip(); req=urllib.request.Request(\"https://serviceusage.googleapis.com/v1beta1/projects/${var.project_id}/services/aiplatform.googleapis.com:generateServiceIdentity\", data=b\"{}\", method=\"POST\", headers={\"Authorization\": f\"Bearer {tok}\", \"Content-Type\": \"application/json\"}); urllib.request.urlopen(req, timeout=20).read()' >/dev/null 2>&1 || true"
  }

  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "aiplatform_sa_permissions" {
  for_each = (var.enable_reasoning_engine_iam || var.deploy_vertex_agents) ? toset(local.aiplatform_sa_roles) : toset([])
  project  = var.project_id
  role     = each.key
  member   = "serviceAccount:${local.aiplatform_sa_email}"

  depends_on = [
    google_project_service.apis,
    null_resource.ensure_aiplatform_service_identities
  ]
}

resource "google_project_iam_member" "reasoning_engine_permissions" {
  for_each = (var.enable_reasoning_engine_iam || var.deploy_vertex_agents) ? toset(local.reasoning_engine_roles) : toset([])
  project  = var.project_id
  role     = each.key
  member   = "serviceAccount:${local.reasoning_engine_sa_email}"

  depends_on = [
    google_project_service.apis,
    null_resource.ensure_aiplatform_service_identities,
    null_resource.deploy_customer_service_agent
  ]
}

# ==============================================================================
# 3. Google Cloud Secret Manager (Pre-existing GitHub SSH Deploy Key)
# ==============================================================================
data "google_secret_manager_secret" "github_deploy_key" {
  secret_id = var.github_deploy_key_secret_name
  project   = var.project_id

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "sa_deploy_key_access" {
  secret_id = data.google_secret_manager_secret.github_deploy_key.secret_id
  project   = var.project_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.app_service_account_email}"

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "reasoning_engine_deploy_key_access" {
  count     = (var.enable_reasoning_engine_iam || var.deploy_vertex_agents) ? 1 : 0
  secret_id = data.google_secret_manager_secret.github_deploy_key.secret_id
  project   = var.project_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.reasoning_engine_sa_email}"

  depends_on = [
    google_project_service.apis,
    null_resource.ensure_aiplatform_service_identities,
    null_resource.deploy_customer_service_agent
  ]
}

# ==============================================================================
# 4. BigQuery Telemetry, Ratings & Vertex AI Connection
# ==============================================================================

# Telemetry dataset for Agent Analytics Plugin
resource "google_bigquery_dataset" "agent_telemetry" {
  dataset_id                 = "agent_telemetry"
  friendly_name              = "Agent Analytics Telemetry"
  description                = "Telemetry dataset populated by ADK 2.0 Agent Analytics Plugin"
  location                   = var.bq_location
  project                    = var.project_id
  delete_contents_on_destroy = false

  labels = {
    app       = "feedbackloop"
    component = "telemetry"
  }

  depends_on = [google_project_service.apis]
}

# Demo dataset for Customer Ratings
resource "google_bigquery_dataset" "demo" {
  dataset_id                 = "demo"
  friendly_name              = "ApexHome Customer Ratings"
  description                = "Customer ratings and feedback dataset for ApexHome & Electro demo"
  location                   = var.bq_location
  project                    = var.project_id
  delete_contents_on_destroy = false

  labels = {
    app       = "feedbackloop"
    component = "ratings"
  }

  depends_on = [google_project_service.apis]
}

# Customer Ratings Table
resource "google_bigquery_table" "customer_ratings" {
  dataset_id          = google_bigquery_dataset.demo.dataset_id
  table_id            = "customer_ratings"
  project             = var.project_id
  description         = "Customer post-conversation evaluation ratings (1-5) and feedback"
  deletion_protection = false

  schema = jsonencode([
    {
      name = "customer_id"
      type = "INTEGER"
    },
    {
      name = "customer_name"
      type = "STRING"
    },
    {
      name = "rating"
      type = "INTEGER"
    },
    {
      name = "description"
      type = "STRING"
    },
    {
      name = "timestamp"
      type = "DATETIME"
      mode = "NULLABLE"
    }
  ])

  labels = {
    app = "feedbackloop"
  }
}

# BigQuery Cloud Resource Connection for Vertex AI / Gemini SQL functions (us.gemini)
resource "google_bigquery_connection" "gemini" {
  connection_id = "gemini"
  project       = var.project_id
  location      = var.bq_location
  friendly_name = "Vertex AI Gemini Connection"
  description   = "Cloud Resource connection for BigQuery AI.IF / AI.GENERATE / AI.CLASSIFY / AI.SCORE queries"

  cloud_resource {}

  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "bq_gemini_connection_vertex" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_bigquery_connection.gemini.cloud_resource[0].service_account_id}"

  depends_on = [
    google_project_service.apis,
    google_bigquery_connection.gemini
  ]
}

# ==============================================================================
# 5. Artifact Registry (Frontend Docker Container Repository)
# ==============================================================================
resource "google_artifact_registry_repository" "frontend_repo" {
  repository_id = var.artifact_repo
  location      = var.region
  project       = var.project_id
  description   = "Docker repository for FeedbackLoop Cloud Run frontend"
  format        = "DOCKER"

  labels = {
    app = "feedbackloop"
  }

  depends_on = [google_project_service.apis]
}

# ==============================================================================
# 6. Container Image Build (Optional automated Cloud Build)
# ==============================================================================
locals {
  default_image_tag  = "latest"
  target_image_uri   = "${var.region}-docker.pkg.dev/${var.project_id}/${var.artifact_repo}/${var.service_name}:${local.default_image_tag}"
  frontend_image_url = var.frontend_image != "" ? var.frontend_image : local.target_image_uri

  frontend_source_hashes = {
    dockerfile_sha        = filesha256("${path.module}/../Dockerfile")
    app_sha               = filesha256("${path.module}/../frontend/app.py")
    frontend_reqs_sha     = filesha256("${path.module}/../frontend/requirements.txt")
    template_sha          = filesha256("${path.module}/../frontend/templates/index.html")
    auditor_sha           = filesha256("${path.module}/../auditor_agent/agent.py")
    customer_service_sha  = filesha256("${path.module}/../customer_service_agent/agent.py")
    customer_sha          = filesha256("${path.module}/../customer_agent/agent.py")
    frontend_agent_md_sha = filesha256("${path.module}/../frontend/AGENT.md")
    cs_agent_md_sha       = filesha256("${path.module}/../customer_service_agent/AGENT.md")
    customer_agent_md_sha = filesha256("${path.module}/../customer_agent/AGENT.md")
    auditor_agent_md_sha  = filesha256("${path.module}/../auditor_agent/AGENT.md")
  }

  frontend_build_revision_hash = sha256(jsonencode(local.frontend_source_hashes))
}

resource "null_resource" "build_frontend" {
  count = var.build_frontend_image ? 1 : 0

  triggers = local.frontend_source_hashes

  provisioner "local-exec" {
    command = "gcloud builds submit --project=${var.project_id} --tag=${local.target_image_uri} ${path.module}/.."
  }

  depends_on = [
    google_artifact_registry_repository.frontend_repo,
    google_project_service.apis,
    google_project_iam_member.sa_permissions
  ]
}

# ==============================================================================
# 7. Vertex AI Agent Engine Deployment Provisioners (Automated by default)
# ==============================================================================
resource "null_resource" "prepare_agent_venv" {
  count = var.deploy_vertex_agents ? 1 : 0

  triggers = {
    cs_reqs   = filesha256("${path.module}/../customer_service_agent/requirements.txt")
    cust_reqs = filesha256("${path.module}/../customer_agent/requirements.txt")
    aud_reqs  = filesha256("${path.module}/../auditor_agent/requirements.txt")
  }

  provisioner "local-exec" {
    working_dir = "${path.module}/.."
    command     = "(test -x .venv/bin/python3 || python3 -m venv .venv) && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r customer_service_agent/requirements.txt -r customer_agent/requirements.txt -r auditor_agent/requirements.txt"
  }
}

resource "null_resource" "deploy_customer_service_agent" {
  count = var.deploy_vertex_agents ? 1 : 0

  triggers = {
    project_id                    = var.project_id
    region                        = var.region
    okf_github_repo               = var.okf_github_repo
    github_deploy_key_secret_name = var.github_deploy_key_secret_name
    agent_code                    = filesha256("${path.module}/../customer_service_agent/agent.py")
    agent_md                      = filesha256("${path.module}/../customer_service_agent/AGENT.md")
    reqs                          = filesha256("${path.module}/../customer_service_agent/requirements.txt")
    deploy_py                     = filesha256("${path.module}/../customer_service_agent/deploy.py")
    config                        = filesha256("${path.module}/../customer_service_agent/.agent_engine_config.json")
  }

  provisioner "local-exec" {
    working_dir = "${path.module}/.."
    command     = ".venv/bin/python3 customer_service_agent/deploy.py --project=${var.project_id} --region=${var.region} --otel_to_cloud"
    environment = {
      OKF_GITHUB_REPO               = var.okf_github_repo
      GITHUB_DEPLOY_KEY_SECRET_NAME = var.github_deploy_key_secret_name
    }
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.sa_permissions,
    google_project_iam_member.aiplatform_sa_permissions,
    data.google_secret_manager_secret.github_deploy_key,
    google_secret_manager_secret_iam_member.sa_deploy_key_access,
    google_bigquery_dataset.agent_telemetry,
    google_bigquery_table.customer_ratings,
    google_bigquery_connection.gemini,
    google_project_iam_member.bq_gemini_connection_vertex,
    null_resource.prepare_agent_venv
  ]
}

resource "null_resource" "deploy_customer_agent" {
  count = var.deploy_vertex_agents ? 1 : 0

  triggers = {
    project_id = var.project_id
    region     = var.region
    agent_code = filesha256("${path.module}/../customer_agent/agent.py")
    agent_md   = filesha256("${path.module}/../customer_agent/AGENT.md")
    reqs       = filesha256("${path.module}/../customer_agent/requirements.txt")
    deploy_py  = filesha256("${path.module}/../customer_agent/deploy.py")
    config     = filesha256("${path.module}/../customer_agent/.agent_engine_config.json")
  }

  provisioner "local-exec" {
    working_dir = "${path.module}/.."
    command     = ".venv/bin/python3 customer_agent/deploy.py --project=${var.project_id} --region=${var.region} --otel_to_cloud"
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.sa_permissions,
    google_project_iam_member.aiplatform_sa_permissions,
    google_project_iam_member.reasoning_engine_permissions,
    google_bigquery_table.customer_ratings,
    google_bigquery_connection.gemini,
    google_project_iam_member.bq_gemini_connection_vertex,
    null_resource.prepare_agent_venv
  ]
}

resource "null_resource" "deploy_auditor_agent" {
  count = var.deploy_vertex_agents ? 1 : 0

  triggers = {
    project_id                    = var.project_id
    region                        = var.region
    okf_github_repo               = var.okf_github_repo
    github_deploy_key_secret_name = var.github_deploy_key_secret_name
    agent_code                    = filesha256("${path.module}/../auditor_agent/agent.py")
    agent_md                      = filesha256("${path.module}/../auditor_agent/AGENT.md")
    reqs                          = filesha256("${path.module}/../auditor_agent/requirements.txt")
    deploy_py                     = filesha256("${path.module}/../auditor_agent/deploy.py")
    config                        = filesha256("${path.module}/../auditor_agent/.agent_engine_config.json")
    skills_sha                    = sha256(join("", [for f in sort(fileset("${path.module}/../auditor_agent/skills", "**")) : filesha256("${path.module}/../auditor_agent/skills/${f}")]))
  }

  provisioner "local-exec" {
    working_dir = "${path.module}/.."
    command     = ".venv/bin/python3 auditor_agent/deploy.py --project=${var.project_id} --region=${var.region} --otel_to_cloud"
    environment = {
      OKF_GITHUB_REPO               = var.okf_github_repo
      GITHUB_DEPLOY_KEY_SECRET_NAME = var.github_deploy_key_secret_name
    }
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.sa_permissions,
    google_project_iam_member.aiplatform_sa_permissions,
    google_project_iam_member.reasoning_engine_permissions,
    data.google_secret_manager_secret.github_deploy_key,
    google_secret_manager_secret_iam_member.sa_deploy_key_access,
    google_secret_manager_secret_iam_member.reasoning_engine_deploy_key_access,
    google_bigquery_dataset.agent_telemetry,
    google_bigquery_table.customer_ratings,
    google_bigquery_connection.gemini,
    google_project_iam_member.bq_gemini_connection_vertex,
    null_resource.prepare_agent_venv
  ]
}

# ==============================================================================
# 8. Google Cloud Run Service (Frontend Web Application)
# ==============================================================================
resource "google_cloud_run_v2_service" "frontend" {
  provider             = google-beta
  name                 = var.service_name
  location             = var.region
  project              = var.project_id
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = var.enable_iap ? false : var.invoker_iam_disabled
  iap_enabled          = var.enable_iap
  launch_stage         = var.enable_iap ? "BETA" : null
  deletion_protection  = false

  template {
    service_account = local.app_service_account_email
    timeout         = "300s"

    scaling {
      max_instance_count = 100
    }

    containers {
      image = local.frontend_image_url

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1000m"
          memory = "512Mi"
        }
        cpu_idle = false
      }

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GCP_REGION"
        value = var.region
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "true"
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = "global"
      }
      env {
        name  = "VERTEX_AI_LOCATION"
        value = "global"
      }
      env {
        name  = "OKF_GITHUB_REPO"
        value = var.okf_github_repo
      }
      env {
        name  = "GITHUB_DEPLOY_KEY_SECRET_NAME"
        value = var.github_deploy_key_secret_name
      }
      env {
        name  = "CUSTOMER_SERVICE_AGENT_ID"
        value = var.customer_service_agent_id
      }
      env {
        name  = "CUSTOMER_AGENT_ID"
        value = var.customer_agent_id
      }
      env {
        name  = "AUDITOR_AGENT_ID"
        value = var.auditor_agent_id
      }
      env {
        name  = "BUILD_REVISION_HASH"
        value = local.frontend_build_revision_hash
      }

      startup_probe {
        period_seconds    = 240
        timeout_seconds   = 240
        failure_threshold = 1
        tcp_socket {
          port = 8080
        }
      }
    }
  }

  labels = {
    app       = "feedbackloop"
    component = "frontend"
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.sa_permissions,
    google_secret_manager_secret_iam_member.sa_deploy_key_access,
    google_bigquery_connection.gemini,
    google_project_iam_member.bq_gemini_connection_vertex,
    google_artifact_registry_repository.frontend_repo,
    null_resource.build_frontend,
    null_resource.deploy_customer_service_agent,
    null_resource.deploy_customer_agent,
    null_resource.deploy_auditor_agent
  ]
}

# Allow unauthenticated web traffic for the demo frontend (if organization policy permits allUsers)
resource "google_cloud_run_v2_service_iam_member" "public_access" {
  count    = var.allow_public_allusers ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.frontend.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# Optional opt-in IAP Service Agent & IAM Accessors (only provisioned when enable_iap = true)
resource "null_resource" "ensure_iap_service_identity" {
  count = var.enable_iap ? 1 : 0

  triggers = {
    project_id = var.project_id
  }

  provisioner "local-exec" {
    command = "python3 -c 'import urllib.request, subprocess; tok=subprocess.check_output([\"gcloud\",\"auth\",\"print-access-token\"], text=True).strip(); req=urllib.request.Request(\"https://serviceusage.googleapis.com/v1beta1/projects/${var.project_id}/services/iap.googleapis.com:generateServiceIdentity\", data=b\"{}\", method=\"POST\", headers={\"Authorization\": f\"Bearer {tok}\", \"Content-Type\": \"application/json\"}); urllib.request.urlopen(req, timeout=20).read()' >/dev/null 2>&1 || true"
  }

  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_service_iam_member" "iap_invoker" {
  count    = var.enable_iap ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.frontend.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-iap.iam.gserviceaccount.com"

  depends_on = [
    google_project_service.apis,
    null_resource.ensure_iap_service_identity
  ]
}

resource "google_iap_web_cloud_run_service_iam_member" "iap_access" {
  for_each               = var.enable_iap ? toset(var.iap_members) : toset([])
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.frontend.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.key

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_service.frontend
  ]
}
