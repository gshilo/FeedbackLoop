variable "project_id" {
  type        = string
  description = "Google Cloud Project ID where all resources will be deployed."
}

variable "region" {
  type        = string
  description = "Google Cloud Region for Cloud Run, Artifact Registry, and Vertex AI resources."
  default     = "us-central1"
}

variable "bq_location" {
  type        = string
  description = "BigQuery dataset and connection location (e.g. US multi-region or regional)."
  default     = "US"
}

variable "okf_github_repo" {
  type        = string
  description = "GitHub repository for Open Knowledge Format (OKF) context sync, specified as 'owner/repo' or a full GitHub SSH/HTTPS URL (e.g. 'git@github.com:owner/repo.git' or 'https://github.com/owner/repo.git'). The repository must already exist with 'main' and 'new_version' branches."

  validation {
    condition     = can(regex("^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|(git@github\\.com:|https://github\\.com/)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\\.git)?)$", var.okf_github_repo))
    error_message = "okf_github_repo must be in 'owner/repo' format or a full GitHub SSH/HTTPS URL (e.g. 'git@github.com:owner/repo.git' or 'https://github.com/owner/repo.git')."
  }
}

variable "github_deploy_key_secret_name" {
  type        = string
  description = "Name of the pre-existing Google Cloud Secret Manager secret storing the GitHub SSH deploy key for OKF context sync. Users must create this secret and add an enabled version before running Terraform."
  default     = "github-deploy-key"
}

variable "use_existing_service_account" {
  type        = bool
  description = "Whether to use an existing service account (e.g. Compute Engine default SA) instead of provisioning a new one."
  default     = true
}

variable "existing_service_account_email" {
  type        = string
  description = "Email of the existing service account to use if use_existing_service_account is true. If empty, defaults to <project_number>-compute@developer.gserviceaccount.com."
  default     = ""
}

variable "service_account_id" {
  type        = string
  description = "Service account ID to create if use_existing_service_account is false."
  default     = "feedbackloop-app-sa"
}

variable "artifact_repo" {
  type        = string
  description = "Artifact Registry Docker repository ID."
  default     = "cloud-run-source-deploy"
}

variable "service_name" {
  type        = string
  description = "Name of the Google Cloud Run frontend service."
  default     = "feedbackloop-frontend"
}

variable "frontend_image" {
  type        = string
  description = "Pre-built container image URI for Cloud Run frontend. If empty, points to Artifact Registry."
  default     = ""
}

variable "build_frontend_image" {
  type        = bool
  description = "Whether to build and push the frontend Docker image using Cloud Build during terraform apply."
  default     = false
}

variable "deploy_vertex_agents" {
  type        = bool
  description = "Whether to invoke agent deploy scripts for Vertex AI Agent Engine during terraform apply."
  default     = true
}

variable "enable_reasoning_engine_iam" {
  type        = bool
  description = "Whether to bind IAM roles to the Vertex AI Reasoning Engine Service Agent (requires Reasoning Engine service agent to exist in the project)."
  default     = false
}

variable "customer_service_agent_id" {
  type        = string
  description = "Vertex AI Reasoning Engine ID for the Customer Service Agent."
  default     = ""
}

variable "customer_agent_id" {
  type        = string
  description = "Vertex AI Reasoning Engine ID for the Customer Simulator Agent."
  default     = ""
}

variable "auditor_agent_id" {
  type        = string
  description = "Vertex AI Reasoning Engine ID for the Auditor Agent."
  default     = ""
}

variable "invoker_iam_disabled" {
  type        = bool
  description = "Whether to disable IAM invoker checks on Cloud Run (enables public access in organizations restricting allUsers)."
  default     = true
}

variable "allow_public_allusers" {
  type        = bool
  description = "Whether to bind roles/run.invoker to allUsers. Keep false if organization policies restrict domain sharing."
  default     = false
}

variable "enable_iap" {
  type        = bool
  description = "Whether to enable Identity-Aware Proxy (IAP) on the Cloud Run frontend service."
  default     = false
}

variable "iap_members" {
  type        = list(string)
  description = "List of IAM members (e.g. user:alice@example.com, group:team@example.com) granted roles/iap.httpsResourceAccessor when enable_iap is true."
  default     = []
}
