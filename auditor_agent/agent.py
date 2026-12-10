"""Auditor Agent implementation for ApexHome & Electro.

Built with Google Agent Development Kit (ADK 2.0), Gemini 3.8 Flash,
BigQuery analytics integration, and automated GitHub OKF rule commits.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import google.auth
from google.adk.agents import Agent
from google.adk.apps import App
from google.cloud import bigquery
from google.cloud import secretmanager

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("auditor_agent")

def _resolve_project_id() -> str:
    env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if env_proj:
        return env_proj.strip()
    try:
        _, default_proj = google.auth.default()
        if default_proj:
            return default_proj
    except Exception as e:
        logger.warning(f"Could not resolve default Google Cloud project ID via ADC: {e}")
    return ""


def _format_user_friendly_error(action: str, err: Optional[Exception] = None) -> str:
    """Converts internal/technical exceptions into a clear, user-friendly error message.

    Callers should always log the full exception details server-side via logger.error(..., exc_info=True).
    """
    if err is None:
        return f"Unable to {action} right now. Please try again in a moment."

    raw = str(err).lower()
    if "404" in raw or "not found" in raw:
        return (
            f"Unable to {action} because the required analytics data source is not available yet. "
            "Please verify the data tables exist or try again after running customer sessions."
        )
    if (
        "403" in raw
        or "permission" in raw
        or "access denied" in raw
        or "unauthorized" in raw
        or "publickey" in raw
        or "credentials" in raw
    ):
        return (
            f"Unable to {action} due to a permissions or authentication issue. "
            "Please ask an administrator to verify the service credentials."
        )
    if "timeout" in raw or "timed out" in raw or "deadline" in raw:
        return (
            f"The request to {action} took too long and timed out. "
            "Please try again in a moment."
        )
    if "quota" in raw or "429" in raw or "rate limit" in raw or "resource exhausted" in raw:
        return (
            f"Unable to {action} because the analytics service is temporarily busy. "
            "Please wait a moment and try again."
        )
    if "connection" in raw or "network" in raw or "unavailable" in raw or "503" in raw:
        return (
            f"Unable to {action} because the analytics service is temporarily unreachable. "
            "Please try again shortly."
        )
    return (
        f"Unable to {action} right now due to an unexpected service error. "
        "Please try again later or contact support if the issue persists."
    )


def _build_error_a2ui_payload(
    surface_id: str,
    question: str,
    friendly_error: str,
) -> List[Dict[str, Any]]:
    """Builds a minimal A2UI 0.9.1 error card surfacing a user-friendly error message."""
    components = [
        {
            "id": "result-card",
            "type": "a2ui.Card",
            "props": {
                "title": f"Auditor Analysis Error: {question}",
            },
            "children": ["error-text"],
        },
        {
            "id": "error-text",
            "type": "a2ui.Text",
            "props": {
                "content": friendly_error,
                "variant": "error",
            },
        },
    ]
    return [
        {
            "type": "createSurface",
            "surfaceId": surface_id,
            "catalogId": "basic-catalog-v0.9.1",
        },
        {
            "type": "updateComponents",
            "surfaceId": surface_id,
            "components": components,
        },
        {
            "type": "updateDataModel",
            "surfaceId": surface_id,
            "data": {
                "question": question,
                "status": "ERROR",
                "error": friendly_error,
                "summary": friendly_error,
            },
        },
    ]


PROJECT_ID = _resolve_project_id()
BQ_LOCATION = os.environ.get("BQ_LOCATION", "US")
# gemini-3.8-flash on Vertex AI is served from the 'global' location endpoint
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ["GOOGLE_CLOUD_LOCATION"] = "global"
DEPLOY_KEY_SECRET_NAME = (
    os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "github-deploy-key").strip()
    or "github-deploy-key"
)
MAIN_BRANCH = "main"
NEW_VERSION_BRANCH = "new_version"
OKF_FILENAME = "dynamic_context.md"
OKF_FALLBACK_FILENAME = "dynamic_content.md"
LATEST_AUDIT_QUERIES: List[Dict[str, Any]] = []

_GITHUB_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def normalize_github_repo(raw: Optional[str]) -> str:
    """Normalizes 'owner/repo' or a GitHub SSH/HTTPS URL into canonical 'owner/repo'.

    Raises ValueError if unset, empty, or not a valid GitHub repository identifier.
    """
    value = (raw or "").strip()
    if not value:
        raise ValueError(
            "OKF_GITHUB_REPO is required and must be set to 'owner/repo' or a GitHub "
            "SSH/HTTPS URL (e.g., 'my-org/my-okf-repo' or 'git@github.com:my-org/my-okf-repo.git')."
        )

    cleaned = value.rstrip("/")
    ssh_match = re.match(r"^(?:ssh://)?git@github\.com[:/](.+)$", cleaned, flags=re.IGNORECASE)
    https_match = re.match(r"^https?://(?:www\.)?github\.com/(.+)$", cleaned, flags=re.IGNORECASE)
    if ssh_match:
        cleaned = ssh_match.group(1)
    elif https_match:
        cleaned = https_match.group(1)
    elif "://" in cleaned or "@" in cleaned:
        raise ValueError(
            f"Invalid OKF_GITHUB_REPO value {raw!r}: only GitHub repositories "
            "('owner/repo', 'git@github.com:owner/repo.git', or 'https://github.com/owner/repo') are supported."
        )

    cleaned = cleaned.rstrip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.rstrip("/")

    parts = cleaned.split("/")
    if (
        len(parts) != 2
        or not all(parts)
        or any(p in (".", "..") or not _GITHUB_REPO_SEGMENT_RE.match(p) for p in parts)
    ):
        raise ValueError(
            f"Invalid OKF_GITHUB_REPO value {raw!r}: expected 'owner/repo' or a GitHub "
            "SSH/HTTPS URL (e.g., 'my-org/my-okf-repo')."
        )
    return f"{parts[0]}/{parts[1]}"


def get_okf_github_repo() -> str:
    """Reads and normalizes the required OKF_GITHUB_REPO environment variable."""
    return normalize_github_repo(os.environ.get("OKF_GITHUB_REPO"))


def _resolve_okf_repo(repo_name: Optional[str] = None, repo_url: Optional[str] = None) -> str:
    """Resolves and validates the target OKF GitHub repository name."""
    if repo_name is not None:
        return normalize_github_repo(repo_name)
    if repo_url is None:
        return get_okf_github_repo()
    try:
        return get_okf_github_repo()
    except ValueError:
        return "local/repo"


def _try_get_okf_github_repo() -> str:
    """Best-effort lookup of OKF_GITHUB_REPO for non-fatal error report metadata."""
    try:
        return get_okf_github_repo()
    except ValueError:
        return ""


def get_deploy_key_secret_name() -> str:
    """Returns the configured Secret Manager secret name for the GitHub deploy key."""
    env_val = os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "").strip()
    if env_val:
        return env_val
    return DEPLOY_KEY_SECRET_NAME


def get_secret(secret_id: Optional[str] = None, project: str = PROJECT_ID) -> str:
    """Retrieves secret from Google Cloud Secret Manager with fallback to env var.

    API keys and credentials are never stored in static files.
    """
    resolved_secret_id = secret_id or get_deploy_key_secret_name()
    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project}/secrets/{resolved_secret_id}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        secret_value = response.payload.data.decode("UTF-8").strip()
        logger.info(f"Retrieved secret '{resolved_secret_id}' directly from Secret Manager.")
        return secret_value
    except Exception as e:
        logger.info(
            f"Could not retrieve secret '{resolved_secret_id}' from Secret Manager: {e}. "
            "Checking environment fallback."
        )

    # Fallback to env var if Secret Manager access fails
    if resolved_secret_id in ("github-deploy-key", DEPLOY_KEY_SECRET_NAME, get_deploy_key_secret_name()):
        env_key = os.environ.get("GITHUB_DEPLOY_KEY") or os.environ.get("SSH_DEPLOY_KEY")
        if env_key:
            return env_key.strip()

    return ""


def is_placeholder_token(token: str) -> bool:
    """Checks whether token is empty or an unconfigured placeholder."""
    if not token:
        return True
    t = token.strip().upper()
    return (
        t.startswith("PLACEHOLDER")
        or t.startswith("YOUR_")
        or "PLACEHOLDER" in t
        or t in ("DUMMY", "TEST", "NONE", "NULL")
    )


def execute_bigquery_query(query: str, project_id: str = PROJECT_ID) -> Dict[str, Any]:
    """Executes a read-only SQL query against BigQuery using BigQuery AI functions or analytics views.

    Allows the Auditor Agent to construct and run queries on the fly to inspect
    agent telemetry, customer feedback, token usage, and latency.
    Enforces read-only safety: only SELECT / WITH statements targeting agent_telemetry
    and demo datasets or AI functions are permitted.

    Args:
        query: The SQL query to execute. Must be read-only (SELECT / WITH) targeting
               agent_telemetry or demo datasets or BigQuery AI functions.
        project_id: Google Cloud Project ID.

    Returns:
        Dict containing status, row_count, and query rows.
    """
    q_stripped = query.strip()
    q_upper = q_stripped.upper()

    if not (q_upper.startswith("SELECT") or q_upper.startswith("WITH")):
        return {
            "status": "ERROR",
            "error": "Only read-only queries starting with SELECT or WITH are permitted.",
        }

    forbidden_keywords = [
        "DROP ", "DELETE ", "UPDATE ", "INSERT ", "TRUNCATE ", "ALTER ", "MERGE ", "CREATE "
    ]
    for kw in forbidden_keywords:
        if kw in q_upper:
            return {
                "status": "ERROR",
                "error": f"Query contains forbidden modification keyword: '{kw.strip()}'. Only read-only queries are allowed.",
            }

    try:
        client = bigquery.Client(project=project_id)
        job_config = bigquery.QueryJobConfig(use_query_cache=True)
        query_job = client.query(query, job_config=job_config, location=BQ_LOCATION)
        results = list(query_job.result())

        cleaned_rows = []
        for row in results:
            row_dict = dict(row)
            cleaned_row = {}
            for k, v in row_dict.items():
                if isinstance(v, (datetime.datetime, datetime.date)):
                    cleaned_row[k] = v.isoformat()
                elif isinstance(v, bytes):
                    cleaned_row[k] = v.decode("utf-8", errors="replace")
                else:
                    cleaned_row[k] = v
            cleaned_rows.append(cleaned_row)

        return {
            "status": "SUCCESS",
            "row_count": len(cleaned_rows),
            "rows": cleaned_rows[:100],
        }
    except Exception as e:
        logger.error(f"Error executing BigQuery query: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("run the requested analytics query", e)
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
        }


def _synthesize_customer_feedback_policies_fallback(
    client: bigquery.Client,
    project_id: str,
    issues: List[str],
    feedback_summary: str,
    max_retries: int = 2,
) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    """Defensive fallback to synthesize candidate_policies when Stage 1 AI.GENERATE omits them."""
    source_text = (
        "\n".join(f"- {issue}" for issue in issues)
        if issues
        else (feedback_summary or "")
    ).strip()
    if not source_text or source_text == "No friction or customer complaints found in feedback records.":
        return [], None

    fallback_sql = f"""
        WITH ComplaintContext AS (
          SELECT {json.dumps(source_text)} AS context_text
        ),
        GeneratedPolicies AS (
          SELECT
            AI.GENERATE(
              CONCAT(
                "You are the Lead Quality Auditor. Convert each customer complaint or operational issue below into a concrete, actionable operational policy rule for the customer service agent:\\n\\n",
                c.context_text, "\\n\\n",
                "Return 3-5 clear, direct operational rules in 'candidate_policies'. The 'candidate_policies' array MUST NOT be empty."
              ),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "candidate_policies ARRAY<STRING>"
            ) AS res
          FROM ComplaintContext c
        )
        SELECT
          res.candidate_policies AS candidate_policies,
          res.status AS ai_status
        FROM GeneratedPolicies
    """
    t0 = time.time()
    for attempt in range(max_retries):
        try:
            results = list(client.query(fallback_sql, location=BQ_LOCATION).result())
            duration_ms = max(1, int((time.time() - t0) * 1000))
            if results:
                row = results[0]
                ai_status = row.get("ai_status") or ""
                if ai_status:
                    logger.warning(f"Stage 1 fallback AI.GENERATE status: {ai_status}")
                policies = [p.strip() for p in (row.get("candidate_policies") or []) if isinstance(p, str) and p.strip()]
                if policies:
                    logger.info(f"Stage 1 secondary BigQuery AI.GENERATE fallback synthesized {len(policies)} customer feedback policies.")
                    q_record = {
                        "id": "stage_1b_feedback_policy_synthesis",
                        "stage": "Stage 1b: Customer Feedback Policy Synthesis",
                        "stage_key": "feedback",
                        "title": "Customer Feedback Policy Rule Synthesis via AI.GENERATE",
                        "description": "Synthesizes concrete operational policy rules from detected demo.customer_ratings complaints in BigQuery.",
                        "sql": fallback_sql.strip(),
                        "status": "SUCCESS",
                        "duration_ms": duration_ms,
                        "tables_referenced": [f"{project_id}.demo.customer_ratings"],
                        "ai_functions": ["AI.GENERATE"],
                    }
                    return policies, q_record
            break
        except Exception as e:
            logger.warning(
                f"Stage 1 fallback policy synthesis attempt {attempt + 1}/{max_retries} failed: {e}"
            )
            if attempt + 1 < max_retries:
                time.sleep(2 ** attempt)

    # Final deterministic safeguard if secondary AI.GENERATE also returned empty/failed
    if issues:
        logger.warning("Stage 1 secondary AI.GENERATE returned no policies; deriving direct operational rules from detected customer issues.")
        return [
            f"Proactively resolve and prevent this customer-reported issue without rigid gatekeeping: {issue.strip()}"
            for issue in issues[:5]
            if isinstance(issue, str) and issue.strip()
        ], None
    return [], None


def query_customer_feedback_analysis_bq(
    project_id: str = PROJECT_ID,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Pushes down customer feedback AI analysis to BigQuery using AI functions.

    Uses BigQuery managed AI function `AI.IF` for semantic filtering of customer friction,
    and generative AI function `AI.GENERATE` with connection `us.gemini` and endpoint `gemini-3.8-flash`
    to analyze ratings and customer feedback from `{project_id}.demo.customer_ratings`.
    All AI processing occurs in BigQuery without sending telemetry to Python LLM.
    """
    logger.info("Executing customer feedback AI pushdown query in BigQuery (AI.IF + AI.GENERATE)...")
    client = bigquery.Client(project=project_id)
    sql = f"""
        WITH AllRatingsStats AS (
          SELECT
            ROUND(AVG(rating), 2) AS overall_avg_rating,
            COUNTIF(rating <= 3) AS low_ratings_count,
            COUNT(*) AS total_ratings
          FROM `{project_id}.demo.customer_ratings`
        ),
        FilteredFeedback AS (
          SELECT
            customer_name,
            rating,
            description,
            timestamp
          FROM `{project_id}.demo.customer_ratings`
          WHERE rating <= 3
             OR AI.IF(
               CONCAT("Does this review express negative friction, customer complaint, policy dispute, or product defect? ", description),
               connection_id => "us.gemini"
             )
        ),
        FeedbackStats AS (
          SELECT
            a.overall_avg_rating AS avg_rating,
            a.low_ratings_count,
            a.total_ratings,
            COALESCE(
              (
                SELECT STRING_AGG(
                  CONCAT("Customer ", customer_name, " (Rating: ", CAST(rating AS STRING), "/5): ", description),
                  "\\n" ORDER BY rating ASC, timestamp DESC
                  LIMIT 8
                )
                FROM FilteredFeedback
              ),
              "No friction or customer complaints found in feedback records."
            ) AS feedback_summary
          FROM AllRatingsStats a
        ),
        GeneratedAnalysis AS (
          SELECT
            f.avg_rating,
            f.low_ratings_count,
            f.total_ratings,
            f.feedback_summary,
            AI.GENERATE(
              CONCAT(
                "You are the Lead Quality Auditor. Analyze the following explicit customer complaints and low-rated reviews from customer_ratings:\\n\\n",
                f.feedback_summary, "\\n\\n",
                "Produce BOTH required JSON arrays (both arrays MUST be non-empty whenever customer complaints are present):\\n",
                "1. 'issues': 3-5 specific operational problems, policy disputes, or customer friction points reported in these reviews.\\n",
                "2. 'candidate_policies': 3-5 concrete, actionable operational policy rules for the customer service agent directly addressing each customer complaint."
              ),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "issues ARRAY<STRING>, candidate_policies ARRAY<STRING>"
            ) AS res
          FROM FeedbackStats f
        )
        SELECT
          COALESCE(avg_rating, 5.0) AS avg_rating,
          COALESCE(low_ratings_count, 0) AS low_ratings_count,
          COALESCE(total_ratings, 0) AS total_ratings,
          feedback_summary,
          res.issues AS issues,
          res.candidate_policies AS candidate_policies,
          res.status AS ai_status
        FROM GeneratedAnalysis
    """
    last_err = None
    t0 = time.time()
    for attempt in range(max_retries):
        try:
            query_job = client.query(sql, location=BQ_LOCATION)
            results = list(query_job.result())
            duration_ms = max(1, int((time.time() - t0) * 1000))
            if results:
                row = results[0]
                ai_status = row.get("ai_status") or ""
                if ai_status:
                    logger.warning(f"Stage 1 BigQuery AI.GENERATE returned status warning: {ai_status}")
                avg_rating = float(row["avg_rating"]) if row.get("avg_rating") is not None else None
                low_ratings_count = int(row.get("low_ratings_count") or 0)
                total_ratings = int(row.get("total_ratings") or 0)
                feedback_summary = str(row.get("feedback_summary") or "")
                issues = [i.strip() for i in (row.get("issues") or []) if isinstance(i, str) and i.strip()]
                candidate_policies = [p.strip() for p in (row.get("candidate_policies") or []) if isinstance(p, str) and p.strip()]
                extra_queries: List[Dict[str, Any]] = []

                if (issues or low_ratings_count > 0) and not candidate_policies:
                    logger.warning(
                        f"Stage 1 AI.GENERATE returned {len(issues)} issue(s) and {low_ratings_count} low rating(s) "
                        "but 0 candidate_policies; triggering secondary customer feedback policy synthesis."
                    )
                    candidate_policies, fallback_q = _synthesize_customer_feedback_policies_fallback(
                        client=client,
                        project_id=project_id,
                        issues=issues,
                        feedback_summary=feedback_summary,
                    )
                    if fallback_q:
                        extra_queries.append(fallback_q)

                q_record = {
                    "id": "stage_1_feedback",
                    "stage": "Stage 1: Customer Feedback Analysis",
                    "stage_key": "feedback",
                    "title": "Customer Feedback Friction & Policy AI Pushdown",
                    "description": "Filters customer ratings for friction with AI.IF and synthesizes operational issues and candidate policies with AI.GENERATE in BigQuery.",
                    "sql": sql.strip(),
                    "status": "SUCCESS",
                    "duration_ms": duration_ms,
                    "tables_referenced": [f"{project_id}.demo.customer_ratings"],
                    "ai_functions": ["AI.IF", "AI.GENERATE"],
                }
                return {
                    "average_rating": avg_rating,
                    "low_ratings_count": low_ratings_count,
                    "total_rated_sessions": total_ratings,
                    "detected_issues": issues,
                    "candidate_policies": candidate_policies,
                    "executed_queries": [q_record] + extra_queries,
                }
            break
        except Exception as e:
            last_err = e
            wait_sec = 2 ** attempt
            logger.warning(
                f"BigQuery customer feedback AI pushdown attempt {attempt + 1}/{max_retries} failed: {e}. "
                f"Retrying in {wait_sec}s..."
            )
            time.sleep(wait_sec)

    logger.error(f"Customer feedback AI pushdown failed after {max_retries} retries: {last_err}")
    raise RuntimeError(
        f"BigQuery AI customer feedback pushdown failed after {max_retries} attempts: {last_err}"
    )


def _query_telemetry_technical_errors_bq(
    client: bigquery.Client,
    project_id: str = PROJECT_ID,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Stage 2a: Queries BigQuery for agent runtime errors and synthesizes operational guardrails using AI functions."""
    logger.info("Executing telemetry technical errors AI query in BigQuery...")
    check_sql = f"""
        WITH RawErrors AS (
          SELECT
            'TOOL_ERROR' AS error_source,
            tool_name AS component,
            error_message,
            total_ms AS latency_ms
          FROM `{project_id}.agent_telemetry.v_tool_error`
          UNION ALL
          SELECT
            'LLM_ERROR' AS error_source,
            'llm' AS component,
            error_message,
            total_ms AS latency_ms
          FROM `{project_id}.agent_telemetry.v_llm_error`
          UNION ALL
          SELECT
            'AGENT_ERROR' AS error_source,
            'agent' AS component,
            COALESCE(error_message, SUBSTR(error_traceback, 1, 100)) AS error_message,
            total_ms AS latency_ms
          FROM `{project_id}.agent_telemetry.v_agent_error`
        )
        SELECT
          COUNT(*) AS total_errors,
          STRING_AGG(CONCAT(error_source, ' [', component, ']: ', SUBSTR(error_message, 1, 150)), '\\n' LIMIT 15) AS error_samples
        FROM RawErrors
    """
    total_errors = 0
    error_samples = None
    check_start = time.time()
    check_success = False
    check_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            results = list(client.query(check_sql, location=BQ_LOCATION).result())
            check_success = True
            if results:
                total_errors = int(results[0].get("total_errors") or 0)
                error_samples = results[0].get("error_samples")
            break
        except Exception as e:
            check_err = e
            logger.warning(f"Error checking telemetry errors (attempt {attempt + 1}/{max_retries}): {e}")
            time.sleep(2 ** attempt)

    check_duration_ms = max(1, int((time.time() - check_start) * 1000))
    check_query: Dict[str, Any] = {
        "id": "stage_2a_errors_scan",
        "stage": "Stage 2a: Technical Runtime Errors",
        "stage_key": "errors",
        "title": "Agent Runtime Error Scan Across Error Views",
        "description": "Scans agent execution error views (v_tool_error, v_llm_error, v_agent_error) to detect failures and gather sample traces.",
        "sql": check_sql.strip(),
        "status": "SUCCESS" if check_success else "FAILED",
        "duration_ms": check_duration_ms,
        "tables_referenced": [
            f"{project_id}.agent_telemetry.v_tool_error",
            f"{project_id}.agent_telemetry.v_llm_error",
            f"{project_id}.agent_telemetry.v_agent_error",
        ],
        "ai_functions": [],
    }

    if not check_success:
        logger.error(f"Telemetry error scan failed after {max_retries} attempts: {check_err}", exc_info=True)
        friendly_msg = _format_user_friendly_error("scan agent runtime error telemetry", check_err)
        check_query["error"] = friendly_msg
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "total_errors": None,
            "error_issues": [],
            "guardrail_policies": [],
            "executed_queries": [check_query],
        }

    if total_errors == 0 or not error_samples:
        return {
            "status": "SUCCESS",
            "total_errors": 0,
            "error_issues": [],
            "guardrail_policies": [],
            "executed_queries": [check_query],
        }

    ai_sql = f"""
        WITH ErrorData AS (
          SELECT {total_errors} AS total_errors, {json.dumps(error_samples)} AS error_samples
        )
        SELECT
          res.error_issues,
          res.guardrail_policies
        FROM ErrorData e,
        UNNEST([AI.GENERATE(
          CONCAT(
            "Analyze the following runtime execution errors from customer service AI agent telemetry:\\n",
            e.error_samples, "\\n\\n",
            "Identify root causes of operational tool or model failures, and synthesize direct policy guardrails and fallback actions to prevent customer impact."
          ),
          connection_id => "us.gemini",
          endpoint => "gemini-3.8-flash",
          output_schema => "error_issues ARRAY<STRING>, guardrail_policies ARRAY<STRING>"
        )]) AS res
    """
    ai_start = time.time()
    ai_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            results = list(client.query(ai_sql, location=BQ_LOCATION).result())
            ai_duration_ms = max(1, int((time.time() - ai_start) * 1000))
            ai_query = {
                "id": "stage_2a_errors_ai",
                "stage": "Stage 2a: Technical Runtime Errors",
                "stage_key": "errors",
                "title": "Runtime Error Guardrail Synthesis via AI.GENERATE",
                "description": "Analyzes collected runtime error traces and synthesizes operational guardrail policies to prevent customer impact.",
                "sql": ai_sql.strip(),
                "status": "SUCCESS",
                "duration_ms": ai_duration_ms,
                "tables_referenced": [],
                "ai_functions": ["AI.GENERATE"],
            }
            if results:
                row = results[0]
                return {
                    "status": "SUCCESS",
                    "total_errors": total_errors,
                    "error_issues": list(row.get("error_issues") or []),
                    "guardrail_policies": list(row.get("guardrail_policies") or []),
                    "executed_queries": [check_query, ai_query],
                }
            break
        except Exception as e:
            ai_err = e
            logger.warning(f"Error synthesizing error guardrails (attempt {attempt + 1}/{max_retries}): {e}")
            time.sleep(2 ** attempt)

    ai_duration_ms = max(1, int((time.time() - ai_start) * 1000))
    logger.error(f"Error guardrail synthesis failed after {max_retries} attempts: {ai_err}", exc_info=True)
    friendly_msg = _format_user_friendly_error("analyze agent runtime errors", ai_err)
    ai_query = {
        "id": "stage_2a_errors_ai",
        "stage": "Stage 2a: Technical Runtime Errors",
        "stage_key": "errors",
        "title": "Runtime Error Guardrail Synthesis via AI.GENERATE",
        "description": "Analyzes collected runtime error traces and synthesizes operational guardrail policies to prevent customer impact.",
        "sql": ai_sql.strip(),
        "status": "FAILED",
        "error": friendly_msg,
        "duration_ms": ai_duration_ms,
        "tables_referenced": [],
        "ai_functions": ["AI.GENERATE"],
    }
    return {
        "status": "ERROR",
        "error": friendly_msg,
        "total_errors": total_errors,
        "error_issues": [f"Detected {total_errors} runtime execution error(s) in agent telemetry."],
        "guardrail_policies": [],
        "executed_queries": [check_query, ai_query],
    }


def _query_telemetry_dialogue_quality_bq(
    client: bigquery.Client,
    project_id: str = PROJECT_ID,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Stage 2b: Pushes down dialogue quality & sub-optimal answer critique to BigQuery using AI functions."""
    logger.info("Executing dialogue quality AI pushdown query in BigQuery (AI.IF + AI.GENERATE)...")
    sql = f"""
        WITH Turns AS (
          SELECT
            session_id,
            timestamp,
            'USER' AS role,
            JSON_VALUE(content, '$.text_summary') AS text
          FROM `{project_id}.agent_telemetry.agent_events`
          WHERE event_type = 'USER_MESSAGE_RECEIVED'
          UNION ALL
          SELECT
            session_id,
            timestamp,
            'AGENT' AS role,
            REGEXP_REPLACE(response_text, r"^text:\\s*'(.*)'$", r"\\1") AS text
          FROM `{project_id}.agent_telemetry.v_agent_response`
        ),
        SessionTranscripts AS (
          SELECT
            session_id,
            STRING_AGG(CONCAT(role, ': ', SUBSTR(text, 1, 200)), '\\n' ORDER BY timestamp ASC) AS conversation_transcript
          FROM Turns
          WHERE text IS NOT NULL
          GROUP BY session_id
          HAVING COUNT(*) >= 2
        ),
        ProblematicTranscripts AS (
          SELECT
            session_id,
            conversation_transcript
          FROM SessionTranscripts
          WHERE AI.IF(
            CONCAT("Does this dialogue contain agent stonewalling, sub-optimal answers, repeated questions, customer complaints, or friction? ", SUBSTR(conversation_transcript, 1, 500)),
            connection_id => "us.gemini"
          )
        ),
        SampleCorpus AS (
          SELECT COALESCE(
            (SELECT STRING_AGG(conversation_transcript, '\\n---\\n' LIMIT 6) FROM ProblematicTranscripts),
            (SELECT STRING_AGG(conversation_transcript, '\\n---\\n' LIMIT 6) FROM SessionTranscripts),
            "No multi-turn dialogue interactions found in telemetry."
          ) AS dialogue_samples
        )
        SELECT
          res.suboptimal_issues,
          res.quality_policies
        FROM SampleCorpus s,
        UNNEST([AI.GENERATE(
          CONCAT(
            "You are the Lead Quality Auditor. Audit the following real customer service agent multi-turn interaction transcripts from telemetry:\\n\\n",
            COALESCE(s.dialogue_samples, "No dialogue interactions found."), "\\n\\n",
            "Produce:\\n",
            "1. 'suboptimal_issues': 3-5 specific sub-optimal agent behaviors, policy stonewalling, missed customer needs, repetitive responses, or unhelpful diagnostic hurdles.\\n",
            "2. 'quality_policies': 3-5 actionable corrective operational policy rules for the customer service agent to prevent these issues."
          ),
          connection_id => "us.gemini",
          endpoint => "gemini-3.8-flash",
          output_schema => "suboptimal_issues ARRAY<STRING>, quality_policies ARRAY<STRING>"
        )]) AS res
    """
    last_err = None
    start_time = time.time()
    for attempt in range(max_retries):
        try:
            results = list(client.query(sql, location=BQ_LOCATION).result())
            duration_ms = max(1, int((time.time() - start_time) * 1000))
            diag_query = {
                "id": "stage_2b_dialogue_quality",
                "stage": "Stage 2b: Dialogue Quality Critique",
                "stage_key": "dialogue",
                "title": "Multi-Turn Dialogue Quality Critique & Policy Synthesis",
                "description": "Reconstructs user-agent sessions, flags stonewalling or repeated friction via AI.IF, and synthesizes corrective policies via AI.GENERATE.",
                "sql": sql.strip(),
                "status": "SUCCESS",
                "duration_ms": duration_ms,
                "tables_referenced": [
                    f"{project_id}.agent_telemetry.agent_events",
                    f"{project_id}.agent_telemetry.v_agent_response",
                ],
                "ai_functions": ["AI.IF", "AI.GENERATE"],
            }
            if results:
                row = results[0]
                issues = list(row.get("suboptimal_issues") or [])
                policies = list(row.get("quality_policies") or [])
                return {
                    "suboptimal_issues": issues,
                    "quality_policies": policies,
                    "executed_queries": [diag_query],
                }
            break
        except Exception as e:
            last_err = e
            wait_sec = 2 ** attempt
            logger.warning(
                f"Dialogue quality AI pushdown attempt {attempt + 1}/{max_retries} failed: {e}. "
                f"Retrying in {wait_sec}s..."
            )
            time.sleep(wait_sec)

    duration_ms = max(1, int((time.time() - start_time) * 1000))
    logger.error(f"Dialogue quality analysis failed after {max_retries} attempts: {last_err}", exc_info=True)
    friendly_msg = _format_user_friendly_error("analyze agent dialogue quality", last_err)
    diag_query = {
        "id": "stage_2b_dialogue_quality",
        "stage": "Stage 2b: Dialogue Quality Critique",
        "stage_key": "dialogue",
        "title": "Multi-Turn Dialogue Quality Critique & Policy Synthesis",
        "description": "Reconstructs user-agent sessions, flags stonewalling or repeated friction via AI.IF, and synthesizes corrective policies via AI.GENERATE.",
        "sql": sql.strip(),
        "status": "FAILED",
        "error": friendly_msg,
        "duration_ms": duration_ms,
        "tables_referenced": [
            f"{project_id}.agent_telemetry.agent_events",
            f"{project_id}.agent_telemetry.v_agent_response",
        ],
        "ai_functions": ["AI.IF", "AI.GENERATE"],
    }
    return {
        "status": "ERROR",
        "error": friendly_msg,
        "suboptimal_issues": [],
        "quality_policies": [],
        "executed_queries": [diag_query],
    }


def _query_telemetry_token_efficiency_bq(
    client: bigquery.Client,
    project_id: str = PROJECT_ID,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Stage 2c: Pushes down token efficiency & latency metrics to BigQuery using AI functions."""
    logger.info("Executing token efficiency AI pushdown query in BigQuery...")
    sql = f"""
        WITH TelemetrySummary AS (
          SELECT
            COUNT(*) AS total_calls,
            ROUND(AVG(usage_prompt_tokens), 1) AS avg_prompt_tokens,
            ROUND(AVG(usage_completion_tokens), 1) AS avg_completion_tokens,
            ROUND(AVG(total_ms), 1) AS avg_latency_ms,
            APPROX_QUANTILES(total_ms, 100)[OFFSET(95)] AS p95_latency_ms,
            STRING_AGG(SUBSTR(TO_JSON_STRING(response), 1, 150), "\\n" LIMIT 5) AS sample_responses
          FROM `{project_id}.agent_telemetry.v_llm_response`
        ),
        GeneratedTokenOpt AS (
          SELECT
            t.total_calls,
            t.avg_prompt_tokens,
            t.avg_completion_tokens,
            t.avg_latency_ms,
            t.p95_latency_ms,
            AI.GENERATE(
              CONCAT(
                "You are the Lead Quality Auditor. Analyze the following customer service LLM agent execution telemetry metrics:\\n",
                "- Total calls: ", CAST(t.total_calls AS STRING), "\\n",
                "- Avg prompt tokens: ", CAST(t.avg_prompt_tokens AS STRING), "\\n",
                "- Avg completion tokens: ", CAST(t.avg_completion_tokens AS STRING), "\\n",
                "- Avg latency: ", CAST(t.avg_latency_ms AS STRING), "ms\\n",
                "- P95 latency: ", CAST(t.p95_latency_ms AS STRING), "ms\\n",
                "Sample model completions:\\n", COALESCE(t.sample_responses, "None"), "\\n\\n",
                "Produce ALL THREE required JSON fields (both arrays MUST be non-empty):\\n",
                "1. 'token_recommendations': 2-4 actionable prompt compression and latency reduction recommendations.\\n",
                "2. 'token_directives': 2-4 direct, concrete operational token-efficiency directives for the agent system prompt.\\n",
                "3. 'estimated_savings_percent': estimated percentage token savings (e.g., '35%')."
              ),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "token_recommendations ARRAY<STRING>, token_directives ARRAY<STRING>, estimated_savings_percent STRING"
            ) AS res
          FROM TelemetrySummary t
        )
        SELECT
          total_calls,
          avg_prompt_tokens,
          avg_completion_tokens,
          avg_latency_ms,
          p95_latency_ms,
          res.token_recommendations AS token_recommendations,
          res.token_directives AS token_directives,
          res.estimated_savings_percent AS estimated_savings_percent,
          res.status AS ai_status
        FROM GeneratedTokenOpt
    """
    last_err = None
    start_time = time.time()
    for attempt in range(max_retries):
        try:
            results = list(client.query(sql, location=BQ_LOCATION).result())
            duration_ms = max(1, int((time.time() - start_time) * 1000))
            token_query = {
                "id": "stage_2c_token_efficiency",
                "stage": "Stage 2c: Token & Latency Optimization",
                "stage_key": "token",
                "title": "Token Overhead & Latency Percentile Analysis",
                "description": "Aggregates prompt tokens, completion tokens, and P95 latency percentiles to generate token reduction directives via AI.GENERATE.",
                "sql": sql.strip(),
                "status": "SUCCESS",
                "duration_ms": duration_ms,
                "tables_referenced": [f"{project_id}.agent_telemetry.v_llm_response"],
                "ai_functions": ["AI.GENERATE"],
            }
            if results:
                row = results[0]
                ai_status = row.get("ai_status") or ""
                if ai_status:
                    logger.warning(f"Stage 2c BigQuery AI.GENERATE returned status warning: {ai_status}")
                recs = [r.strip() for r in (row.get("token_recommendations") or []) if isinstance(r, str) and r.strip()]
                directives = [d.strip() for d in (row.get("token_directives") or []) if isinstance(d, str) and d.strip()]
                if recs and not directives:
                    logger.warning(
                        f"Stage 2c AI.GENERATE returned {len(recs)} token_recommendations but 0 token_directives; deriving directives from recommendations."
                    )
                    directives = list(recs[:4])
                savings = str(row.get("estimated_savings_percent") or "").strip() or None
                return {
                    "status": "SUCCESS",
                    "total_calls": int(row.get("total_calls") or 0),
                    "avg_prompt_tokens": float(row.get("avg_prompt_tokens") or 0.0),
                    "avg_completion_tokens": float(row.get("avg_completion_tokens") or 0.0),
                    "avg_latency_ms": float(row.get("avg_latency_ms") or 0.0),
                    "p95_latency_ms": int(row.get("p95_latency_ms") or 0),
                    "token_recommendations": recs,
                    "token_directives": directives,
                    "estimated_savings_percent": savings,
                    "executed_queries": [token_query],
                }
            break
        except Exception as e:
            last_err = e
            wait_sec = 2 ** attempt
            logger.warning(
                f"BigQuery agent token efficiency AI pushdown attempt {attempt + 1}/{max_retries} failed: {e}. "
                f"Retrying in {wait_sec}s..."
            )
            time.sleep(wait_sec)

    duration_ms = max(1, int((time.time() - start_time) * 1000))
    logger.error(f"Token efficiency AI pushdown failed after {max_retries} attempts: {last_err}", exc_info=True)
    friendly_msg = _format_user_friendly_error("analyze token and latency efficiency", last_err)
    token_query = {
        "id": "stage_2c_token_efficiency",
        "stage": "Stage 2c: Token & Latency Optimization",
        "stage_key": "token",
        "title": "Token Overhead & Latency Percentile Analysis",
        "description": "Aggregates prompt tokens, completion tokens, and P95 latency percentiles to generate token reduction directives via AI.GENERATE.",
        "sql": sql.strip(),
        "status": "FAILED",
        "error": friendly_msg,
        "duration_ms": duration_ms,
        "tables_referenced": [f"{project_id}.agent_telemetry.v_llm_response"],
        "ai_functions": ["AI.GENERATE"],
    }
    return {
        "status": "ERROR",
        "error": friendly_msg,
        "total_calls": None,
        "avg_prompt_tokens": None,
        "avg_completion_tokens": None,
        "avg_latency_ms": None,
        "p95_latency_ms": None,
        "token_recommendations": [],
        "token_directives": [],
        "estimated_savings_percent": None,
        "executed_queries": [token_query],
    }


def query_agent_telemetry_analysis_bq(
    project_id: str = PROJECT_ID,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Pushes down comprehensive agent execution telemetry AI analysis to BigQuery using AI functions.

    Executes modular multi-stage BigQuery AI queries:
    1. Technical Errors & Execution Bottlenecks (_query_telemetry_technical_errors_bq)
    2. Dialogue Quality & Sub-Optimal Answers Critique (_query_telemetry_dialogue_quality_bq)
    3. Token Optimization & Latency Efficiency (_query_telemetry_token_efficiency_bq)

    All AI processing occurs in BigQuery without sending telemetry to Python LLM.
    """
    logger.info("Executing comprehensive agent telemetry AI pushdown analysis in BigQuery...")
    client = bigquery.Client(project=project_id)

    # Stage 2a: Technical runtime errors & execution bottlenecks
    errors_res = _query_telemetry_technical_errors_bq(client, project_id, max_retries=max_retries)

    # Stage 2b: Dialogue quality & sub-optimal response critique
    quality_res = _query_telemetry_dialogue_quality_bq(client, project_id, max_retries=max_retries)

    # Stage 2c: Token consumption & latency metrics
    token_res = _query_telemetry_token_efficiency_bq(client, project_id, max_retries=max_retries)

    telemetry_issues: List[str] = []
    telemetry_issues.extend(errors_res.get("error_issues", []))
    telemetry_issues.extend(quality_res.get("suboptimal_issues", []))

    candidate_policies: List[str] = []
    candidate_policies.extend(errors_res.get("guardrail_policies", []))
    candidate_policies.extend(quality_res.get("quality_policies", []))

    executed_queries: List[Dict[str, Any]] = []
    executed_queries.extend(errors_res.get("executed_queries", []))
    executed_queries.extend(quality_res.get("executed_queries", []))
    executed_queries.extend(token_res.get("executed_queries", []))

    stage_errors: Dict[str, str] = {}
    for stage_name, stage_res in (
        ("technical_errors", errors_res),
        ("dialogue_quality", quality_res),
        ("token_efficiency", token_res),
    ):
        if stage_res.get("status") == "ERROR" or stage_res.get("error"):
            stage_errors[stage_name] = stage_res.get("error") or f"Stage '{stage_name}' failed."

    if len(stage_errors) == 3:
        overall_status = "ERROR"
    elif stage_errors:
        overall_status = "PARTIAL_ERROR"
    else:
        overall_status = "SUCCESS"

    result: Dict[str, Any] = {
        "status": overall_status,
        "total_calls": token_res.get("total_calls"),
        "avg_prompt_tokens": token_res.get("avg_prompt_tokens"),
        "avg_completion_tokens": token_res.get("avg_completion_tokens"),
        "avg_latency_ms": token_res.get("avg_latency_ms"),
        "p95_latency_ms": token_res.get("p95_latency_ms"),
        "token_recommendations": token_res.get("token_recommendations", []),
        "token_directives": token_res.get("token_directives", []),
        "estimated_savings_percent": token_res.get("estimated_savings_percent"),
        "total_errors": errors_res.get("total_errors"),
        "error_issues": errors_res.get("error_issues", []),
        "error_guardrails": errors_res.get("guardrail_policies", []),
        "suboptimal_issues": quality_res.get("suboptimal_issues", []),
        "quality_policies": quality_res.get("quality_policies", []),
        "telemetry_issues": telemetry_issues,
        "candidate_policies": candidate_policies,
        "executed_queries": executed_queries,
    }
    if stage_errors:
        result["errors"] = stage_errors
        result["error"] = " ".join(dict.fromkeys(stage_errors.values()))
    return result


def query_audit_data_from_bigquery(
    project_id: str = PROJECT_ID,
    limit: int = 15,
) -> Dict[str, Any]:
    """Compatibility query function returning raw rows if requested."""
    try:
        client = bigquery.Client(project=project_id)
        ratings = [dict(r) for r in client.query(f"SELECT * FROM `{project_id}.demo.customer_ratings` LIMIT {limit}").result()]
        telemetry = [dict(r) for r in client.query(f"SELECT * FROM `{project_id}.agent_telemetry.agent_events` LIMIT {limit}").result()]
        return {"status": "SUCCESS", "ratings": ratings, "telemetry": telemetry}
    except Exception as e:
        logger.error(f"Error querying audit data from BigQuery: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("retrieve audit data from BigQuery", e)
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "ratings": [],
            "telemetry": [],
        }


def analyze_interactions(data: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility analyzer delegating to BigQuery AI pushdown."""
    return query_customer_feedback_analysis_bq(PROJECT_ID)


def normalize_rule_text(rule: str) -> str:
    """Strips [Based on: ...] or [Source: ...] tag and normalizes rule text."""
    r = re.sub(
        r"\[(based on|source|basis):\s*(customer feedback|agent metrics)\]",
        "",
        rule,
        flags=re.IGNORECASE,
    ).strip()
    r = re.sub(
        r"\((based on|source|basis):\s*(customer feedback|agent metrics)\)",
        "",
        r,
        flags=re.IGNORECASE,
    ).strip()
    r = re.sub(
        r"\[(customer feedback|agent metrics)\]",
        "",
        r,
        flags=re.IGNORECASE,
    ).strip()
    return r.strip()


def classify_rule_basis(rule_text: str) -> str:
    """Determines whether a rule is based on 'Customer Feedback' or 'Agent Metrics'."""
    text_lower = rule_text.lower()
    if "agent metrics" in text_lower:
        return "Agent Metrics"
    if "customer feedback" in text_lower:
        return "Customer Feedback"

    agent_metrics_keywords = [
        "token",
        "latency",
        "pleasantry",
        "words",
        "checklist under",
        "overhead",
        "tool execution",
        "response time",
        "p95",
        "seconds",
        "conciseness",
        "preamble",
        "disclaimers after initial",
        "single-line direct",
        "sequential tool calls",
        "processing time",
        "tool invocation",
        "data retrieval",
        "batch",
        "error",
        "exception",
        "guardrail",
        "fallback",
        "retry",
        "failure",
        "telemetry",
        "suboptimal",
        "sub-optimal",
        "stonewall",
        "stonewalling",
        "diagnostic verification",
        "troubleshooting verification",
        "carrier discrepancy",
    ]
    for kw in agent_metrics_keywords:
        if kw in text_lower:
            return "Agent Metrics"

    return "Customer Feedback"


def format_rule_with_basis(rule_text: str, default_basis: Optional[str] = None) -> str:
    """Formats a rule string ensuring it includes the '[Based on: ...]' indication."""
    if re.search(
        r"\[(based on|source|basis):\s*(customer feedback|agent metrics)\]",
        rule_text,
        flags=re.IGNORECASE,
    ):
        return rule_text

    basis = default_basis or classify_rule_basis(rule_text)
    clean_text = normalize_rule_text(rule_text)
    return f"[Based on: {basis}] {clean_text}"


def optimize_token_efficiency(analysis: Dict[str, Any]) -> Dict[str, Any]:
    """Sub-Agent 2: Token Efficiency Optimizer.

    Dynamically extracts token recommendations, directives, and savings percentage
    from telemetry analysis without hardcoded strings.
    """
    return {
        "token_recommendations": list(analysis.get("token_recommendations", [])),
        "token_directives": [
            format_rule_with_basis(d, "Agent Metrics")
            for d in analysis.get("token_directives", [])
        ],
        "estimated_savings_percent": str(analysis.get("estimated_savings_percent", "35%")),
    }


def generate_initial_okf_rules(analysis: Dict[str, Any], token_opt: Dict[str, Any]) -> str:
    """Sub-Agent 3: OKF Rule Author - generates dynamic initial OKF document from BigQuery AI pushdown findings."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    directives_list = [
        format_rule_with_basis(d, "Agent Metrics")
        for d in token_opt.get("token_directives", [])
    ]
    if not directives_list:
        directives_list = [
            format_rule_with_basis("Provide direct, concise resolutions without conversational filler or redundant preamble.", "Agent Metrics")
        ]
    directives_bullets = "\n".join(f"- {d}" for d in directives_list)

    all_issues = []
    if analysis.get("detected_issues"):
        all_issues.extend(analysis["detected_issues"])
    if token_opt.get("telemetry_issues"):
        all_issues.extend(token_opt["telemetry_issues"])
    if token_opt.get("suboptimal_issues"):
        for sub_issue in token_opt["suboptimal_issues"]:
            if sub_issue not in all_issues:
                all_issues.append(sub_issue)

    issues_bullets = "\n".join(f"- {issue}" for issue in all_issues) if all_issues else "- Continuous operational telemetry and feedback monitored."

    # Assemble dynamic policies purely from BigQuery AI pushdown findings
    # Prioritize Stage 1 Customer Feedback policies ahead of Stage 2 Agent Metrics policies
    policy_rules: List[str] = []
    for p in analysis.get("candidate_policies", []):
        formatted_p = format_rule_with_basis(p, "Customer Feedback")
        if formatted_p not in policy_rules and not rule_already_present(formatted_p, [(0, x) for x in policy_rules]):
            policy_rules.append(formatted_p)

    for p in token_opt.get("candidate_policies", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in policy_rules and not rule_already_present(formatted_p, [(0, x) for x in policy_rules]):
            policy_rules.append(formatted_p)

    for p in token_opt.get("quality_policies", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in policy_rules and not rule_already_present(formatted_p, [(0, x) for x in policy_rules]):
            policy_rules.append(formatted_p)

    for p in token_opt.get("error_guardrails", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in policy_rules and not rule_already_present(formatted_p, [(0, x) for x in policy_rules]):
            policy_rules.append(formatted_p)

    if not policy_rules:
        policy_rules = [
            format_rule_with_basis("Prioritize first-contact resolution and eliminate rigid gatekeeping protocols during customer disputes.", "Customer Feedback")
        ]

    policy_lines = "\n".join(f"{idx + 1}. {rule}" for idx, rule in enumerate(policy_rules))

    okf_document = f"""---
type: Operational Rule
title: Precision Multi-Turn Support, Diagnostics & Token Efficiency Directives
description: Enforces structured troubleshooting, policy transparency, and token conservation across multi-turn interactions.
tags: [customer-service, policy, token-efficiency, self-improving, multi-turn]
status: stable
generated: {{ by: auditor_agent/gemini-3.8-flash, at: {now_iso} }}
verified: {{ by: process:auditor-agent, at: {now_iso} }}
sources:
  - id: agent-telemetry
    resource: bigquery://{PROJECT_ID}/agent_telemetry
    title: Agent Telemetry Logs
  - id: customer-ratings
    resource: bigquery://{PROJECT_ID}/demo/customer_ratings
    title: Customer Feedback Ratings
---

# Definition
Telemetry and customer sentiment analysis identified operational issues and friction points:
{issues_bullets}

# Policy
{policy_lines}

# Token Optimization Directive
To reduce multi-turn token consumption by {token_opt.get('estimated_savings_percent', '35%')} while accelerating resolution latency:
{directives_bullets}
"""
    return okf_document


def generate_okf_rules(analysis: Dict[str, Any], token_opt: Dict[str, Any]) -> str:
    """Sub-Agent 3: OKF Rule Author (conforms to OKF v0.2 spec)."""
    return generate_initial_okf_rules(analysis, token_opt)


def parse_policies_and_directives(content: str) -> Tuple[List[Tuple[int, str]], List[str]]:
    """Parses an OKF markdown document to extract existing numbered policies and token directives."""
    policies: List[Tuple[int, str]] = []
    directives: List[str] = []
    current_sec = None

    for line in content.splitlines():
        line_s = line.strip()
        if line_s.startswith("# Policy"):
            current_sec = "policy"
            continue
        elif line_s.startswith("# Token Optimization Directive"):
            current_sec = "token"
            continue
        elif line_s.startswith("# ") and current_sec:
            current_sec = None
            continue

        if current_sec == "policy":
            m = re.match(r"^\s*(\d+)[\.\)]\s*(.+)$", line)
            if m:
                policies.append((int(m.group(1)), m.group(2).strip()))
            elif line_s.startswith("- ") or line_s.startswith("* "):
                policies.append((len(policies) + 1, line_s[2:].strip()))
        elif current_sec == "token":
            if line_s.startswith("- ") or line_s.startswith("* "):
                directives.append(line_s[2:].strip())

    return policies, directives


def get_candidate_new_rules(
    analysis: Dict[str, Any],
    token_opt: Dict[str, Any],
) -> Tuple[List[str], List[str]]:
    """Synthesizes candidate policy rules and token directives purely from BigQuery AI pushdown."""
    candidate_policies: List[str] = []

    # 1. Dynamically synthesized policies from customer feedback AI pushdown
    for p in analysis.get("candidate_policies", []):
        formatted_p = format_rule_with_basis(p, "Customer Feedback")
        if formatted_p not in candidate_policies:
            candidate_policies.append(formatted_p)

    # 2. Dynamically synthesized policies from agent telemetry (error guardrails & sub-optimal response corrections)
    for p in token_opt.get("candidate_policies", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in candidate_policies:
            candidate_policies.append(formatted_p)

    for p in token_opt.get("quality_policies", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in candidate_policies:
            candidate_policies.append(formatted_p)

    for p in token_opt.get("error_guardrails", []):
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if formatted_p not in candidate_policies:
            candidate_policies.append(formatted_p)

    # 3. Directives from BigQuery AI pushdown token efficiency
    candidate_directives: List[str] = []
    for d in token_opt.get("token_directives", []):
        formatted_d = format_rule_with_basis(d, "Agent Metrics")
        if formatted_d not in candidate_directives:
            candidate_directives.append(formatted_d)

    return candidate_policies, candidate_directives


LEGACY_HARDCODED_PATTERNS = [
    r"refrigerator\s+error\s+22e",
    r"washing\s+machine\s+vibration",
    r"shipping\s+transit\s+bolts",
    r"tv\s+earc",
    r"audio\s+dropouts",
    r"digital\s+sound\s+output",
    r"freesync\s+premium",
    r"30-day\s+(window|return\s+policy)",
    r"15%\s+restocking\s+fee",
    r"missing\s+deliveries\s+marked\s+delivered",
    r"formal\s+24-48h\s+carrier\s+trace",
    r"pre-authorization\s+holds\s+vs\s+settled\s+captures",
    r"bank\s+release\s+authorization\s+letters",
    r"warehouse\s+quarantine",
    r"coffee\s+machines\s+&\s+small\s+appliance",
    r"pump\s+prime\s+and\s+descale\s+cycles",
    r"stalled\s+delivery\s+scans",
    r"smart\s+appliance\s+connectivity",
    r"router\s+frequency\s+to\s+2\.4ghz",
    r"restrict\s+sequential\s+tool\s+lookups\s+to\s+at\s+most\s+2",
    r"limit\s+technical\s+triage\s+responses\s+to\s+under\s+60\s+words",
    r"batch\s+order\s+status\s+and\s+tracking\s+queries",
    r"omit\s+pleasantry\s+preambles\s+after\s+turn\s+1",
    r"single\s+3-point\s+checklist\s+under\s+45\s+words",
    r"omit\s+redundant\s+policy\s+disclaimers",
    r"single-line\s+direct\s+answers\s+for\s+order\s+tracking",
    r"eliminate\s+multi-turn\s+diagnostic\s+preambles",
]


def is_customer_feedback_rule(text: str) -> bool:
    """Returns True if the rule is explicitly tagged as originating from Customer Feedback."""
    return bool(
        re.search(
            r"\[(based on|source|basis):\s*customer feedback\]",
            text,
            flags=re.IGNORECASE,
        )
    )


def is_legacy_hardcoded_rule(text: str) -> bool:
    """Checks whether text matches any of the legacy hardcoded rule templates."""
    if is_customer_feedback_rule(text):
        return False
    clean = normalize_rule_text(text).lower()
    for pat in LEGACY_HARDCODED_PATTERNS:
        if re.search(pat, clean, flags=re.IGNORECASE):
            return True
    return False


def purge_legacy_hardcoded_rules(content: str) -> str:
    """Purges known legacy hardcoded templates from an existing OKF markdown document and re-numbers policies.

    Rules explicitly tagged `[Based on: Customer Feedback]` are always preserved.
    """
    lines = content.splitlines()
    cleaned_lines: List[str] = []
    current_sec = None
    policy_counter = 1

    for line in lines:
        line_s = line.strip()
        if line_s.startswith("# Policy"):
            current_sec = "policy"
            cleaned_lines.append(line)
            continue
        elif line_s.startswith("# Token Optimization Directive"):
            current_sec = "token"
            cleaned_lines.append(line)
            continue
        elif line_s.startswith("# ") and current_sec:
            current_sec = None

        if current_sec == "policy":
            m = re.match(r"^\s*(\d+)[\.\)]\s*(.+)$", line)
            if m:
                p_text = m.group(2).strip()
                if not is_customer_feedback_rule(p_text) and is_legacy_hardcoded_rule(p_text):
                    logger.info(f"Purging legacy hardcoded policy rule: {p_text}")
                    continue
                cleaned_lines.append(f"{policy_counter}. {p_text}")
                policy_counter += 1
                continue
            elif line_s.startswith("- ") or line_s.startswith("* "):
                p_text = line_s[2:].strip()
                if not is_customer_feedback_rule(p_text) and is_legacy_hardcoded_rule(p_text):
                    logger.info(f"Purging legacy hardcoded policy bullet: {p_text}")
                    continue
                cleaned_lines.append(f"{policy_counter}. {p_text}")
                policy_counter += 1
                continue
        elif current_sec == "token":
            if line_s.startswith("- ") or line_s.startswith("* "):
                d_text = line_s[2:].strip()
                if not is_customer_feedback_rule(d_text) and is_legacy_hardcoded_rule(d_text):
                    logger.info(f"Purging legacy hardcoded token directive: {d_text}")
                    continue
                cleaned_lines.append(f"- {d_text}")
                continue

        cleaned_lines.append(line)

    result = "\n".join(cleaned_lines)
    if not result.endswith("\n"):
        result += "\n"
    return result


def extract_keywords(text: str) -> set:
    """Extracts significant keywords for semantic overlap comparison."""
    stopwords = {
        "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
        "by", "from", "up", "about", "into", "over", "after", "is", "are", "was", "were",
        "be", "been", "being", "have", "has", "had", "do", "does", "did", "can", "could",
        "will", "would", "shall", "should", "may", "might", "must", "that", "this", "these",
        "those", "based", "source", "basis", "customer", "feedback", "agent", "metrics",
        "turn", "dialogue", "response", "when", "then", "their", "them", "they", "your"
    }
    cleaned = re.sub(r"[^\w\s]", " ", text.lower())
    return {w for w in cleaned.split() if len(w) > 2 and w not in stopwords}


def compute_similarity(text1: str, text2: str) -> float:
    """Computes Jaccard keyword overlap similarity between two rule strings."""
    kw1 = extract_keywords(text1)
    kw2 = extract_keywords(text2)
    if not kw1 or not kw2:
        return 0.0
    intersection = kw1.intersection(kw2)
    union = kw1.union(kw2)
    return len(intersection) / len(union)


def rule_already_present(candidate: str, existing_rules: List[Tuple[int, str]], threshold: float = 0.50) -> bool:
    """Checks if candidate rule topic is already covered by existing policy rules using token similarity."""
    cand_clean = normalize_rule_text(candidate)
    for _, ex in existing_rules:
        ex_clean = normalize_rule_text(ex)
        if cand_clean.lower() == ex_clean.lower():
            return True
        if compute_similarity(cand_clean, ex_clean) >= threshold:
            return True
    return False


def directive_already_present(candidate: str, existing_directives: List[str], threshold: float = 0.50) -> bool:
    """Checks if candidate directive is already covered by existing token directives using token similarity."""
    cand_clean = normalize_rule_text(candidate)
    for ex in existing_directives:
        ex_clean = normalize_rule_text(ex)
        if cand_clean.lower() == ex_clean.lower():
            return True
        if compute_similarity(cand_clean, ex_clean) >= threshold:
            return True
    return False


def merge_and_append_new_rules(
    existing_content: str,
    analysis: Dict[str, Any],
    token_opt: Dict[str, Any],
) -> Tuple[str, List[str], List[str]]:
    """Keeps existing dynamic rules, purges legacy hardcoded rules, ensures source indications, and appends new rules.

    Returns (updated_markdown_content, new_policies_added, new_directives_added).
    """
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Step 1: Purge any legacy hardcoded rules from existing content
    cleaned_existing = purge_legacy_hardcoded_rules(existing_content)

    existing_policies, existing_directives = parse_policies_and_directives(cleaned_existing)
    candidate_policies, candidate_directives = get_candidate_new_rules(analysis, token_opt)

    existing_cf_policies = [
        (num, ex) for num, ex in existing_policies if is_customer_feedback_rule(ex)
    ]

    # Prioritize Customer Feedback candidates ahead of Agent Metrics candidates.
    # Customer Feedback rules only deduplicate against existing/queued Customer Feedback rules
    # so they are never silently dropped because an Agent Metrics rule covers a similar topic.
    cf_candidates = [p for p in candidate_policies if is_customer_feedback_rule(p)]
    am_candidates = [p for p in candidate_policies if not is_customer_feedback_rule(p)]

    new_policies_to_add: List[str] = []
    for p in cf_candidates:
        formatted_p = format_rule_with_basis(p, "Customer Feedback")
        queued_cf = [(0, x) for x in new_policies_to_add if is_customer_feedback_rule(x)]
        if not rule_already_present(formatted_p, existing_cf_policies) and not rule_already_present(formatted_p, queued_cf):
            new_policies_to_add.append(formatted_p)

    for p in am_candidates:
        formatted_p = format_rule_with_basis(p, "Agent Metrics")
        if not rule_already_present(formatted_p, existing_policies) and not rule_already_present(formatted_p, [(0, x) for x in new_policies_to_add]):
            new_policies_to_add.append(formatted_p)

    new_directives_to_add: List[str] = []
    for d in candidate_directives:
        if not directive_already_present(d, existing_directives) and not directive_already_present(d, new_directives_to_add):
            new_directives_to_add.append(format_rule_with_basis(d))

    # If document has no existing rules, initialize full dynamic template
    if not existing_policies and not existing_directives:
        initial = generate_initial_okf_rules(analysis, token_opt)
        return initial, candidate_policies, candidate_directives

    lines = cleaned_existing.splitlines()
    policy_last_idx = -1
    token_last_idx = -1
    current_sec = None

    for idx, line in enumerate(lines):
        line_s = line.strip()
        if line_s.startswith("# Policy"):
            current_sec = "policy"
            policy_last_idx = idx + 1
            continue
        elif line_s.startswith("# Token Optimization Directive"):
            current_sec = "token"
            token_last_idx = idx + 1
            continue
        elif line_s.startswith("# ") and current_sec:
            current_sec = None
            continue

        if current_sec == "policy":
            m = re.match(r"^\s*(\d+)[\.\)]\s*(.+)$", line)
            if m or line_s.startswith("- ") or line_s.startswith("* "):
                policy_last_idx = idx + 1
        elif current_sec == "token":
            if line_s.startswith("- ") or line_s.startswith("* "):
                token_last_idx = idx + 1

    # Combine all existing + newly added policies, ordering [Based on: Customer Feedback]
    # rules FIRST so customer-reported issues are never buried below Agent Metrics rules.
    upgraded_existing_policies: List[str] = []
    for _, ex_text in existing_policies:
        if not re.search(r"\[(based on|source|basis):\s*(customer feedback|agent metrics)\]", ex_text, flags=re.IGNORECASE):
            upgraded_existing_policies.append(format_rule_with_basis(ex_text))
        else:
            upgraded_existing_policies.append(ex_text)

    combined_policies = upgraded_existing_policies + [format_rule_with_basis(p) for p in new_policies_to_add]
    ordered_policies = (
        [p for p in combined_policies if is_customer_feedback_rule(p)]
        + [p for p in combined_policies if not is_customer_feedback_rule(p)]
    )
    rendered_policy_lines: List[str] = [
        f"{idx + 1}. {rule}" for idx, rule in enumerate(ordered_policies)
    ]

    new_directive_lines: List[str] = [f"- {format_rule_with_basis(d)}" for d in new_directives_to_add]

    output_lines: List[str] = []
    current_sec = None
    policies_emitted = False
    for idx, line in enumerate(lines):
        line_s = line.strip()
        if line_s.startswith("verified:"):
            output_lines.append(f"verified: {{ by: process:auditor-agent, at: {now_iso} }}")
            continue

        if line_s.startswith("# Policy"):
            current_sec = "policy"
            output_lines.append(line)
            output_lines.extend(rendered_policy_lines)
            policies_emitted = True
            continue
        elif line_s.startswith("# Token Optimization Directive"):
            current_sec = "token"
            output_lines.append(line)
            continue
        elif line_s.startswith("# ") and current_sec:
            current_sec = None

        # Skip old policy lines since we already emitted the cleanly ordered # Policy section
        if current_sec == "policy":
            m = re.match(r"^\s*(\d+)[\.\)]\s*(.+)$", line)
            if m or line_s.startswith("- ") or line_s.startswith("* "):
                continue
        elif current_sec == "token":
            m = re.match(r"^(\s*[-\*]\s*)(.+)$", line)
            if m:
                d_text = m.group(2)
                if not re.search(r"\[(based on|source|basis):\s*(customer feedback|agent metrics)\]", d_text, flags=re.IGNORECASE):
                    line = f"{m.group(1)}{format_rule_with_basis(d_text)}"

        output_lines.append(line)
        if idx == token_last_idx - 1 and new_directive_lines:
            output_lines.extend(new_directive_lines)

    # If sections were completely missing from the existing document, append them
    if not policies_emitted and rendered_policy_lines:
        output_lines.append("\n# Policy")
        output_lines.extend(rendered_policy_lines)
    if token_last_idx == -1 and new_directive_lines:
        output_lines.append("\n# Token Optimization Directive")
        output_lines.extend(new_directive_lines)

    updated_content = "\n".join(output_lines)
    if not updated_content.endswith("\n"):
        updated_content += "\n"

    return updated_content, new_policies_to_add, new_directives_to_add


def _build_git_ssh_env(key_path: str) -> Dict[str, str]:
    """Builds a subprocess environment configured to authenticate Git via the given SSH key."""
    known_hosts_path = os.path.join(os.path.dirname(key_path), "known_hosts")
    env = os.environ.copy()
    env["GIT_SSH_COMMAND"] = (
        f"ssh -i {shlex.quote(key_path)} "
        "-o IdentitiesOnly=yes "
        "-o BatchMode=yes "
        "-o StrictHostKeyChecking=accept-new "
        f"-o UserKnownHostsFile={shlex.quote(known_hosts_path)} "
        "-o ConnectTimeout=10 "
        "-o LogLevel=ERROR"
    )
    env["SSH_AUTH_SOCK"] = ""
    env["GIT_AUTHOR_NAME"] = "FeedbackLoop Auditor Agent"
    env["GIT_AUTHOR_EMAIL"] = "auditor@feedbackloop.local"
    env["GIT_COMMITTER_NAME"] = "FeedbackLoop Auditor Agent"
    env["GIT_COMMITTER_EMAIL"] = "auditor@feedbackloop.local"
    return env


def _read_existing_okf_from_checkout(
    repo_dir: str,
    filename: str = OKF_FILENAME,
    fallback_filename: str = OKF_FALLBACK_FILENAME,
) -> str:
    """Reads existing OKF content from the checked-out working tree (with fallback filename)."""
    for candidate in (filename, fallback_filename):
        candidate_path = os.path.join(repo_dir, candidate)
        if os.path.isfile(candidate_path):
            with open(candidate_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if content:
                return content
    return ""


def sync_okf_via_git_ssh(
    analysis: Dict[str, Any],
    token_opt: Dict[str, Any],
    private_key_pem: str,
    repo_name: Optional[str] = None,
    filename: str = OKF_FILENAME,
    repo_url: Optional[str] = None,
) -> Tuple[bool, str, str, str]:
    """Clones the GitHub context repository over SSH, merges OKF rules, and pushes to 'new_version'.

    All new or updated OKF rules created by the Auditor Agent are strictly
    committed to the 'new_version' branch and await human review before merge into main.
    Only ONE dynamic context file (dynamic_context.md) is maintained.

    Returns:
        (success, status_message, final_content, target_branch)
    """
    resolved_repo = _resolve_okf_repo(repo_name, repo_url=repo_url)
    secret_name = get_deploy_key_secret_name()

    if is_placeholder_token(private_key_pem) or "PRIVATE KEY" not in private_key_pem:
        initial = generate_initial_okf_rules(analysis, token_opt)
        msg = (
            f"Missing or placeholder SSH deploy key in Secret Manager ('{secret_name}'). "
            f"Configure a valid private key with write access to https://github.com/{resolved_repo}/settings/keys."
        )
        logger.warning(msg)
        return False, msg, initial, NEW_VERSION_BRANCH

    temp_dir = tempfile.mkdtemp(prefix="okf_git_")
    key_path = os.path.join(temp_dir, "id_ed25519")
    repo_dir = os.path.join(temp_dir, "repo")
    effective_repo_url = repo_url or f"git@github.com:{resolved_repo}.git"

    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(private_key_pem.strip() + "\n")
        except Exception:
            os.close(fd)
            raise
        os.chmod(key_path, 0o600)

        env = _build_git_ssh_env(key_path)
        logger.info(f"Cloning {effective_repo_url} via SSH deploy key...")

        clone_res = subprocess.run(
            ["git", "clone", effective_repo_url, repo_dir],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        if clone_res.returncode != 0:
            stderr_out = clone_res.stderr.strip()
            if "Permission denied (publickey)" in stderr_out:
                msg = (
                    "SSH Permission denied (publickey): The deploy key is not added to "
                    f"https://github.com/{resolved_repo}/settings/keys with 'Allow write access'."
                )
                logger.error(msg)
                return False, msg, generate_initial_okf_rules(analysis, token_opt), NEW_VERSION_BRANCH
            if "Repository not found" in stderr_out or "does not exist" in stderr_out:
                msg = (
                    f"Repository '{resolved_repo}' not found on GitHub. "
                    f"Ensure https://github.com/{resolved_repo} exists and your deploy key is attached."
                )
                logger.error(msg)
                return False, msg, generate_initial_okf_rules(analysis, token_opt), NEW_VERSION_BRANCH

            # Initialize locally if repository is completely empty / unreachable default ref
            os.makedirs(repo_dir, exist_ok=True)
            subprocess.run(["git", "init", "-b", MAIN_BRANCH], cwd=repo_dir, check=True, capture_output=True, text=True, env=env)
            subprocess.run(["git", "remote", "add", "origin", effective_repo_url], cwd=repo_dir, check=True, capture_output=True, text=True, env=env)

        # Configure git author/committer identity inside the repo
        subprocess.run(["git", "config", "user.name", "FeedbackLoop Auditor Agent"], cwd=repo_dir, check=True, capture_output=True, text=True, env=env)
        subprocess.run(["git", "config", "user.email", "auditor@feedbackloop.local"], cwd=repo_dir, check=True, capture_output=True, text=True, env=env)

        # Fetch all remote refs
        subprocess.run(["git", "fetch", "origin"], cwd=repo_dir, capture_output=True, text=True, env=env, timeout=30)

        # Check remote branches
        nv_check = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", NEW_VERSION_BRANCH],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        has_remote_nv = bool(nv_check.stdout.strip())

        main_check = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", MAIN_BRANCH],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        has_remote_main = bool(main_check.stdout.strip())

        if has_remote_nv:
            subprocess.run(
                ["git", "checkout", "-B", NEW_VERSION_BRANCH, f"origin/{NEW_VERSION_BRANCH}"],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
        elif has_remote_main:
            subprocess.run(
                ["git", "checkout", "-B", NEW_VERSION_BRANCH, f"origin/{MAIN_BRANCH}"],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
        else:
            # Completely empty repository: create orphan/initial new_version branch
            subprocess.run(
                ["git", "checkout", "--orphan", NEW_VERSION_BRANCH],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )

        existing_content = _read_existing_okf_from_checkout(repo_dir, filename, OKF_FALLBACK_FILENAME)

        # Fallback: if not present on new_version, check origin/main
        if not existing_content and has_remote_main:
            for candidate in (filename, OKF_FALLBACK_FILENAME):
                main_show = subprocess.run(
                    ["git", "show", f"origin/{MAIN_BRANCH}:{candidate}"],
                    cwd=repo_dir,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                if main_show.returncode == 0 and main_show.stdout.strip():
                    existing_content = main_show.stdout.strip()
                    break

        if existing_content:
            updated_content, new_policies, new_directives = merge_and_append_new_rules(
                existing_content, analysis, token_opt
            )
        else:
            updated_content = generate_initial_okf_rules(analysis, token_opt)
            cand_policies, cand_directives = get_candidate_new_rules(analysis, token_opt)
            new_policies, new_directives = cand_policies, cand_directives

        target_file_path = os.path.join(repo_dir, filename)
        with open(target_file_path, "w", encoding="utf-8") as f:
            f.write(updated_content)

        # Remove obsolete dynamic_content.md if lingering in git
        fallback_path = os.path.join(repo_dir, OKF_FALLBACK_FILENAME)
        if filename != OKF_FALLBACK_FILENAME and os.path.exists(fallback_path):
            subprocess.run(
                ["git", "rm", "-f", OKF_FALLBACK_FILENAME],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                env=env,
            )

        subprocess.run(["git", "add", filename], cwd=repo_dir, check=True, capture_output=True, text=True, env=env)

        diff_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if not diff_res.stdout.strip():
            sha_res = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                env=env,
            )
            commit_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else "HEAD"
            return (
                True,
                f"Rules in {filename} on '{NEW_VERSION_BRANCH}' already up to date (@ {commit_sha})",
                updated_content,
                NEW_VERSION_BRANCH,
            )

        commit_msg = (
            f"auditor: update {filename} on {NEW_VERSION_BRANCH} ({now_str}) - awaiting human review"
        )
        subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )

        sha_res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        commit_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else "HEAD"

        push_res = subprocess.run(
            ["git", "push", "-u", "origin", NEW_VERSION_BRANCH],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        if push_res.returncode != 0:
            err_text = push_res.stderr.strip()
            if "Permission denied (publickey)" in err_text:
                return (
                    False,
                    f"SSH Permission denied (publickey) pushing to {NEW_VERSION_BRANCH}.",
                    updated_content,
                    NEW_VERSION_BRANCH,
                )
            logger.error(f"Git push failed to {NEW_VERSION_BRANCH}: {err_text}")
            return (
                False,
                (
                    f"Unable to push updated rules to branch '{NEW_VERSION_BRANCH}'. "
                    "Please verify repository write permissions and network connectivity."
                ),
                updated_content,
                NEW_VERSION_BRANCH,
            )

        logger.info(
            f"Successfully committed and pushed rules to {resolved_repo}@{NEW_VERSION_BRANCH} (@ {commit_sha}). "
            f"Added {len(new_policies)} policies and {len(new_directives)} directives."
        )
        msg = (
            f"Successfully pushed {len(new_policies)} new policies and {len(new_directives)} new directives "
            f"to {filename} on '{NEW_VERSION_BRANCH}' (@ {commit_sha}). "
            "Awaiting human review before merge into main."
        )
        return True, msg, updated_content, NEW_VERSION_BRANCH

    except Exception as e:
        logger.error(f"Error in sync_okf_via_git_ssh: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error(
            f"sync updated rules to GitHub branch '{NEW_VERSION_BRANCH}'", e
        )
        return False, friendly_msg, generate_initial_okf_rules(analysis, token_opt), NEW_VERSION_BRANCH
    finally:
        try:
            if os.path.exists(key_path):
                os.unlink(key_path)
        except OSError:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)


def sync_okf_rules_to_github(
    analysis: Dict[str, Any],
    token_opt: Dict[str, Any],
    repo_name: Optional[str] = None,
    filename: str = OKF_FILENAME,
    repo_url: Optional[str] = None,
) -> Tuple[bool, str, str, str]:
    """Fetches the GitHub SSH deploy key from Secret Manager and syncs OKF rules to 'new_version'."""
    resolved_repo = _resolve_okf_repo(repo_name, repo_url=repo_url)
    secret_name = get_deploy_key_secret_name()
    deploy_key = get_secret(secret_name, project=PROJECT_ID)
    if is_placeholder_token(deploy_key) or "PRIVATE KEY" not in deploy_key:
        initial = generate_initial_okf_rules(analysis, token_opt)
        msg = (
            f"No valid SSH deploy key found in Secret Manager ('{secret_name}'). "
            f"Add the deploy key to https://github.com/{resolved_repo}/settings/keys with 'Allow write access'."
        )
        logger.warning(msg)
        return False, msg, initial, NEW_VERSION_BRANCH

    return sync_okf_via_git_ssh(
        analysis=analysis,
        token_opt=token_opt,
        private_key_pem=deploy_key,
        repo_name=resolved_repo,
        filename=filename,
        repo_url=repo_url,
    )


def commit_okf_via_git_ssh(
    okf_content: str,
    private_key_pem: str,
    repo_name: Optional[str] = None,
    filename: str = OKF_FILENAME,
    repo_url: Optional[str] = None,
) -> Tuple[bool, str]:
    """Compatibility wrapper for committing OKF rules via SSH deploy key."""
    analysis = {"detected_issues": []}
    token_opt = {"token_directives": [], "token_recommendations": [], "estimated_savings_percent": "32%"}
    success, msg, _, _ = sync_okf_via_git_ssh(
        analysis, token_opt, private_key_pem, repo_name, filename, repo_url=repo_url
    )
    return success, msg


def commit_okf_to_github(
    okf_content: str,
    repo_name: Optional[str] = None,
    filename: str = OKF_FILENAME,
    repo_url: Optional[str] = None,
) -> Tuple[bool, str]:
    """Compatibility wrapper for committing OKF rules to GitHub via Secret Manager deploy key."""
    analysis = {"detected_issues": []}
    token_opt = {"token_directives": [], "token_recommendations": [], "estimated_savings_percent": "32%"}
    success, msg, _, _ = sync_okf_rules_to_github(
        analysis, token_opt, repo_name, filename, repo_url=repo_url
    )
    return success, msg


def run_audit_pipeline() -> Dict[str, Any]:
    """Executes the full 3-stage Auditor Agent pipeline with BigQuery AI pushdown and syncs OKF rules to GitHub.

    Stage 1: Pushes down customer feedback AI analysis to BigQuery (connection us.gemini, endpoint gemini-3.8-flash).
    Stage 2: Pushes down telemetry, runtime errors, and response quality AI analysis to BigQuery (connection us.gemini, endpoint gemini-3.8-flash).
    Stage 3: OKF Rule Author & Committer formats and pushes rules to GitHub branch 'new_version' via SSH deploy key.
    """
    logger.info("Executing Auditor Agent Multi-Agent Pipeline with BigQuery AI Pushdown...")
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    all_queries: List[Dict[str, Any]] = []

    # Stage 1: BigQuery AI Customer Feedback Analysis (In-Database Pushdown)
    try:
        analysis = query_customer_feedback_analysis_bq(PROJECT_ID)
    except Exception as e:
        logger.error(f"Auditor pipeline Stage 1 (customer feedback) failed: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("run the customer feedback audit", e)
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "timestamp": now_iso,
            "failed_stage": "stage_1_feedback",
            "github_commit_success": False,
            "workflow_state": "FAILED",
            "repo": _try_get_okf_github_repo(),
            "target_branch": NEW_VERSION_BRANCH,
            "okf_file": OKF_FILENAME,
            "queries": all_queries,
        }

    # Stage 2: BigQuery AI Telemetry, Runtime Errors, Sub-Optimal Answers & Token Efficiency Analysis (In-Database Pushdown)
    try:
        token_opt = query_agent_telemetry_analysis_bq(PROJECT_ID)
    except Exception as e:
        logger.error(f"Auditor pipeline Stage 2 (agent telemetry) failed: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("run the agent telemetry audit", e)
        all_queries.extend(analysis.get("executed_queries", []))
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "timestamp": now_iso,
            "failed_stage": "stage_2_telemetry",
            "github_commit_success": False,
            "workflow_state": "FAILED",
            "repo": _try_get_okf_github_repo(),
            "target_branch": NEW_VERSION_BRANCH,
            "okf_file": OKF_FILENAME,
            "queries": all_queries,
        }

    # Stage 3: OKF Rule Author & Committer (pushes rules to GitHub new_version branch)
    commit_success, commit_status, final_okf_rules, target_branch = sync_okf_rules_to_github(
        analysis, token_opt
    )
    resolved_repo = _try_get_okf_github_repo()

    # Combine customer feedback issues and telemetry issues for backward compatibility
    combined_issues: List[str] = list(analysis.get("detected_issues", []))
    for t_issue in token_opt.get("telemetry_issues", []):
        if t_issue not in combined_issues:
            combined_issues.append(t_issue)

    # Collect queries actually executed across all stages (never substitute fake default queries)
    all_queries.extend(analysis.get("executed_queries", []))
    all_queries.extend(token_opt.get("executed_queries", []))

    global LATEST_AUDIT_QUERIES
    LATEST_AUDIT_QUERIES = all_queries

    stage_errors: Dict[str, str] = {}
    if token_opt.get("errors"):
        stage_errors.update(token_opt["errors"])
    if not commit_success:
        stage_errors["github_sync"] = commit_status

    if stage_errors:
        pipeline_status = "PARTIAL_ERROR" if commit_success or token_opt.get("status") != "ERROR" else "ERROR"
    else:
        pipeline_status = "COMPLETED"

    report: Dict[str, Any] = {
        "status": pipeline_status,
        "timestamp": now_iso,
        "detected_issues": combined_issues,
        "average_rating": analysis["average_rating"],
        "token_recommendations": token_opt["token_recommendations"],
        "estimated_token_savings": token_opt["estimated_savings_percent"],
        "okf_rule_block": final_okf_rules,
        "github_commit_status": commit_status,
        "github_commit_success": commit_success,
        "target_branch": target_branch,
        "repo": resolved_repo,
        "workflow_state": "AWAITING_HUMAN_REVIEW" if commit_success else "GITHUB_SYNC_FAILED",
        "okf_file": OKF_FILENAME,
        # Detailed customer feedback & telemetry findings
        "total_rated_sessions": analysis.get("total_rated_sessions", 0),
        "low_ratings_count": analysis.get("low_ratings_count", 0),
        "customer_feedback_issues": list(analysis.get("detected_issues", [])),
        "customer_feedback_policies": analysis.get("candidate_policies", []),
        "telemetry_issues": token_opt.get("telemetry_issues", []),
        "runtime_errors_count": token_opt.get("total_errors", 0),
        "suboptimal_issues": token_opt.get("suboptimal_issues", []),
        "error_guardrails": token_opt.get("error_guardrails", []),
        "quality_policies": token_opt.get("quality_policies", []),
        "queries": all_queries,
    }
    if stage_errors:
        report["errors"] = stage_errors
        combined_err_msg = " ".join(dict.fromkeys(stage_errors.values()))
        report["error"] = combined_err_msg
        report["user_message"] = combined_err_msg
    logger.info(
        f"Auditor Agent Pipeline finished with status={pipeline_status} via BigQuery AI pushdown with {len(all_queries)} queries "
        f"(repo: {resolved_repo}, branch: {target_branch})."
    )
    return report


def get_default_audit_queries(project_id: str = PROJECT_ID) -> List[Dict[str, Any]]:
    """Returns the default/template queries executed by the Auditor Agent against BigQuery."""
    project_id = project_id or PROJECT_ID
    return [
        {
            "id": "stage_1_feedback",
            "stage": "Stage 1: Customer Feedback Analysis",
            "stage_key": "feedback",
            "title": "Customer Feedback Friction & Policy AI Pushdown",
            "description": "Filters customer ratings for friction with AI.IF and synthesizes operational issues and candidate policies with AI.GENERATE in BigQuery.",
            "sql": f"""WITH AllRatingsStats AS (
  SELECT
    ROUND(AVG(rating), 2) AS overall_avg_rating,
    COUNTIF(rating <= 3) AS low_ratings_count,
    COUNT(*) AS total_ratings
  FROM `{project_id}.demo.customer_ratings`
),
FilteredFeedback AS (
  SELECT
    customer_name,
    rating,
    description,
    timestamp
  FROM `{project_id}.demo.customer_ratings`
  WHERE rating <= 3
     OR AI.IF(
       CONCAT("Does this review express negative friction, customer complaint, policy dispute, or product defect? ", description),
       connection_id => "us.gemini"
     )
),
FeedbackStats AS (
  SELECT
    a.overall_avg_rating AS avg_rating,
    a.low_ratings_count,
    a.total_ratings,
    COALESCE(
      (
        SELECT STRING_AGG(
          CONCAT("Customer ", customer_name, " (Rating: ", CAST(rating AS STRING), "/5): ", description),
          "\\n" ORDER BY rating ASC, timestamp DESC
          LIMIT 8
        )
        FROM FilteredFeedback
      ),
      "No friction or customer complaints found in feedback records."
    ) AS feedback_summary
  FROM AllRatingsStats a
),
GeneratedAnalysis AS (
  SELECT
    f.avg_rating,
    f.low_ratings_count,
    f.total_ratings,
    f.feedback_summary,
    AI.GENERATE(
      CONCAT(
        "You are the Lead Quality Auditor. Analyze the following explicit customer complaints and low-rated reviews from customer_ratings:\\n\\n",
        f.feedback_summary, "\\n\\n",
        "Produce BOTH required JSON arrays (both arrays MUST be non-empty whenever customer complaints are present):\\n",
        "1. 'issues': 3-5 specific operational problems, policy disputes, or customer friction points reported in these reviews.\\n",
        "2. 'candidate_policies': 3-5 concrete, actionable operational policy rules for the customer service agent directly addressing each customer complaint."
      ),
      connection_id => "us.gemini",
      endpoint => "gemini-3.8-flash",
      output_schema => "issues ARRAY<STRING>, candidate_policies ARRAY<STRING>"
    ) AS res
  FROM FeedbackStats f
)
SELECT
  COALESCE(avg_rating, 5.0) AS avg_rating,
  COALESCE(low_ratings_count, 0) AS low_ratings_count,
  COALESCE(total_ratings, 0) AS total_ratings,
  feedback_summary,
  res.issues AS issues,
  res.candidate_policies AS candidate_policies,
  res.status AS ai_status
FROM GeneratedAnalysis""".strip(),
            "status": "NOT_RUN",
            "duration_ms": None,
            "tables_referenced": [f"{project_id}.demo.customer_ratings"],
            "ai_functions": ["AI.IF", "AI.GENERATE"],
        },
        {
            "id": "stage_2a_errors_scan",
            "stage": "Stage 2a: Technical Runtime Errors",
            "stage_key": "errors",
            "title": "Agent Runtime Error Scan Across Error Views",
            "description": "Scans agent execution error views (v_tool_error, v_llm_error, v_agent_error) to detect failures and gather sample traces.",
            "sql": f"""WITH RawErrors AS (
  SELECT
    'TOOL_ERROR' AS error_source,
    tool_name AS component,
    error_message,
    total_ms AS latency_ms
  FROM `{project_id}.agent_telemetry.v_tool_error`
  UNION ALL
  SELECT
    'LLM_ERROR' AS error_source,
    'llm' AS component,
    error_message,
    total_ms AS latency_ms
  FROM `{project_id}.agent_telemetry.v_llm_error`
  UNION ALL
  SELECT
    'AGENT_ERROR' AS error_source,
    'agent' AS component,
    COALESCE(error_message, SUBSTR(error_traceback, 1, 100)) AS error_message,
    total_ms AS latency_ms
  FROM `{project_id}.agent_telemetry.v_agent_error`
)
SELECT
  COUNT(*) AS total_errors,
  STRING_AGG(CONCAT(error_source, ' [', component, ']: ', SUBSTR(error_message, 1, 150)), '\\n' LIMIT 15) AS error_samples
FROM RawErrors""".strip(),
            "status": "NOT_RUN",
            "duration_ms": None,
            "tables_referenced": [
                f"{project_id}.agent_telemetry.v_tool_error",
                f"{project_id}.agent_telemetry.v_llm_error",
                f"{project_id}.agent_telemetry.v_agent_error",
            ],
            "ai_functions": [],
        },
        {
            "id": "stage_2b_dialogue_quality",
            "stage": "Stage 2b: Dialogue Quality Critique",
            "stage_key": "dialogue",
            "title": "Multi-Turn Dialogue Quality Critique & Policy Synthesis",
            "description": "Reconstructs user-agent sessions, flags stonewalling or repeated friction via AI.IF, and synthesizes corrective policies via AI.GENERATE.",
            "sql": f"""WITH Turns AS (
  SELECT
    session_id,
    timestamp,
    'USER' AS role,
    JSON_VALUE(content, '$.text_summary') AS text
  FROM `{project_id}.agent_telemetry.agent_events`
  WHERE event_type = 'USER_MESSAGE_RECEIVED'
  UNION ALL
  SELECT
    session_id,
    timestamp,
    'AGENT' AS role,
    REGEXP_REPLACE(response_text, r"^text:\\s*'(.*)'$", r"\\1") AS text
  FROM `{project_id}.agent_telemetry.v_agent_response`
),
SessionTranscripts AS (
  SELECT
    session_id,
    STRING_AGG(CONCAT(role, ': ', SUBSTR(text, 1, 200)), '\\n' ORDER BY timestamp ASC) AS conversation_transcript
  FROM Turns
  WHERE text IS NOT NULL
  GROUP BY session_id
  HAVING COUNT(*) >= 2
),
ProblematicTranscripts AS (
  SELECT
    session_id,
    conversation_transcript
  FROM SessionTranscripts
  WHERE AI.IF(
    CONCAT("Does this dialogue contain agent stonewalling, sub-optimal answers, repeated questions, customer complaints, or friction? ", SUBSTR(conversation_transcript, 1, 500)),
    connection_id => "us.gemini"
  )
),
SampleCorpus AS (
  SELECT COALESCE(
    (SELECT STRING_AGG(conversation_transcript, '\\n---\\n' LIMIT 6) FROM ProblematicTranscripts),
    (SELECT STRING_AGG(conversation_transcript, '\\n---\\n' LIMIT 6) FROM SessionTranscripts),
    "No multi-turn dialogue interactions found in telemetry."
  ) AS dialogue_samples
)
SELECT
  res.suboptimal_issues,
  res.quality_policies
FROM SampleCorpus s,
UNNEST([AI.GENERATE(
  CONCAT(
    "You are the Lead Quality Auditor. Audit the following real customer service agent multi-turn interaction transcripts from telemetry:\\n\\n",
    COALESCE(s.dialogue_samples, "No dialogue interactions found."), "\\n\\n",
    "Produce:\\n",
    "1. 'suboptimal_issues': 3-5 specific sub-optimal agent behaviors, policy stonewalling, missed customer needs, repetitive responses, or unhelpful diagnostic hurdles.\\n",
    "2. 'quality_policies': 3-5 actionable corrective operational policy rules for the customer service agent to prevent these issues."
  ),
  connection_id => "us.gemini",
  endpoint => "gemini-3.8-flash",
  output_schema => "suboptimal_issues ARRAY<STRING>, quality_policies ARRAY<STRING>"
)]) AS res""".strip(),
            "status": "NOT_RUN",
            "duration_ms": None,
            "tables_referenced": [
                f"{project_id}.agent_telemetry.agent_events",
                f"{project_id}.agent_telemetry.v_agent_response",
            ],
            "ai_functions": ["AI.IF", "AI.GENERATE"],
        },
        {
            "id": "stage_2c_token_efficiency",
            "stage": "Stage 2c: Token & Latency Optimization",
            "stage_key": "token",
            "title": "Token Overhead & Latency Percentile Analysis",
            "description": "Aggregates prompt tokens, completion tokens, and P95 latency percentiles to generate token reduction directives via AI.GENERATE.",
            "sql": f"""WITH TelemetrySummary AS (
  SELECT
    COUNT(*) AS total_calls,
    ROUND(AVG(usage_prompt_tokens), 1) AS avg_prompt_tokens,
    ROUND(AVG(usage_completion_tokens), 1) AS avg_completion_tokens,
    ROUND(AVG(total_ms), 1) AS avg_latency_ms,
    APPROX_QUANTILES(total_ms, 100)[OFFSET(95)] AS p95_latency_ms,
    STRING_AGG(SUBSTR(TO_JSON_STRING(response), 1, 150), "\\n" LIMIT 5) AS sample_responses
  FROM `{project_id}.agent_telemetry.v_llm_response`
),
GeneratedTokenOpt AS (
  SELECT
    t.total_calls,
    t.avg_prompt_tokens,
    t.avg_completion_tokens,
    t.avg_latency_ms,
    t.p95_latency_ms,
    AI.GENERATE(
      CONCAT(
        "You are the Lead Quality Auditor. Analyze the following customer service LLM agent execution telemetry metrics:\\n",
        "- Total calls: ", CAST(t.total_calls AS STRING), "\\n",
        "- Avg prompt tokens: ", CAST(t.avg_prompt_tokens AS STRING), "\\n",
        "- Avg completion tokens: ", CAST(t.avg_completion_tokens AS STRING), "\\n",
        "- Avg latency: ", CAST(t.avg_latency_ms AS STRING), "ms\\n",
        "- P95 latency: ", CAST(t.p95_latency_ms AS STRING), "ms\\n",
        "Sample model completions:\\n", COALESCE(t.sample_responses, "None"), "\\n\\n",
        "Produce ALL THREE required JSON fields (both arrays MUST be non-empty):\\n",
        "1. 'token_recommendations': 2-4 actionable prompt compression and latency reduction recommendations.\\n",
        "2. 'token_directives': 2-4 direct, concrete operational token-efficiency directives for the agent system prompt.\\n",
        "3. 'estimated_savings_percent': estimated percentage token savings (e.g., '35%')."
      ),
      connection_id => "us.gemini",
      endpoint => "gemini-3.8-flash",
      output_schema => "token_recommendations ARRAY<STRING>, token_directives ARRAY<STRING>, estimated_savings_percent STRING"
    ) AS res
  FROM TelemetrySummary t
)
SELECT
  total_calls,
  avg_prompt_tokens,
  avg_completion_tokens,
  avg_latency_ms,
  p95_latency_ms,
  res.token_recommendations AS token_recommendations,
  res.token_directives AS token_directives,
  res.estimated_savings_percent AS estimated_savings_percent,
  res.status AS ai_status
FROM GeneratedTokenOpt""".strip(),
            "status": "NOT_RUN",
            "duration_ms": None,
            "tables_referenced": [f"{project_id}.agent_telemetry.v_llm_response"],
            "ai_functions": ["AI.GENERATE"],
        },
    ]


def get_latest_auditor_queries() -> List[Dict[str, Any]]:
    """Returns the queries executed during the most recent auditor run, or default templates."""
    if LATEST_AUDIT_QUERIES:
        return list(LATEST_AUDIT_QUERIES)
    return get_default_audit_queries(PROJECT_ID)


def get_base_instructions() -> str:
    """Reads base system instructions from local AGENT.md."""
    agent_md_path = pathlib.Path(__file__).parent / "AGENT.md"
    if agent_md_path.exists():
        return agent_md_path.read_text(encoding="utf-8")
    return (
        "You are the Lead Quality Auditor. Evaluate customer satisfaction, detect errors, "
        "formulate token optimization guidelines, and output valid Open Knowledge Format rules."
    )


def get_bigquery_ai_skill_instructions() -> str:
    """Returns the BigQuery AI & Generative AI Functions skill guide for SQL query inspection and optimization."""
    skill_file = pathlib.Path(__file__).parent / "bigquery_ai_functions_skill.md"
    if skill_file.exists():
        return skill_file.read_text(encoding="utf-8")
    alt_file = pathlib.Path(__file__).parent / "skills" / "bigquery-ai-functions" / "SKILL.md"
    if alt_file.exists():
        return alt_file.read_text(encoding="utf-8")
    return "BigQuery AI functions skill guide not found."


def get_agent_analytics_plugin_skill_instructions() -> str:
    """Returns the ADK BigQuery Agent Analytics Plugin & Telemetry skill guide for navigating and querying BigQuery analytics tables and views."""
    skill_file = pathlib.Path(__file__).parent / "agent_analytics_plugin_skill.md"
    if skill_file.exists():
        return skill_file.read_text(encoding="utf-8")
    alt_file = pathlib.Path(__file__).parent / "skills" / "adk-agent-telemetry" / "SKILL.md"
    if alt_file.exists():
        return alt_file.read_text(encoding="utf-8")
    return "ADK Agent Analytics plugin skill guide not found."


def get_auditor_skills() -> list:
    """Loads specialized skills for the auditor agent from the local skills directory."""
    skills_dir = pathlib.Path(__file__).parent / "skills"
    if skills_dir.exists():
        try:
            from google.adk.skills import load_skills_from_dir
            return load_skills_from_dir(skills_dir)
        except Exception as e:
            logger.warning(f"Could not load skills from {skills_dir}: {e}")
    return []


def get_skill_toolset() -> Optional[Any]:
    """Initializes ADK SkillToolset with local auditor skills."""
    skills = get_auditor_skills()
    if not skills:
        return None
    try:
        from google.adk.tools.skill_toolset import SkillToolset
        toolset = SkillToolset(skills=skills)
        logger.info(f"Initialized SkillToolset with {len(skills)} skill(s): {[s.name for s in skills]}")
        return toolset
    except Exception as e:
        logger.warning(f"Could not initialize SkillToolset for auditor agent: {e}")
        return None


def query_customer_analysis_static_bq(
    project_id: str = PROJECT_ID,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Pushes down static customer feedback, sentiment, satisfaction, and defect analysis to BigQuery using AI functions.

    Computes:
    1. Sentiment breakdown (Positive, Neutral, Negative) from customer ratings.
    2. Customer satisfaction: Star rating distribution (1-5 stars) and verbal feedback praises/complaints extracted via AI.GENERATE.
    3. Return volume from agent telemetry tool completions.

    Never substitutes mocked data on BigQuery failure; surfaces structured user-friendly errors instead.
    """
    logger.info("Executing static customer analysis query in BigQuery (AI.GENERATE / AI.IF)...")
    t0 = time.time()

    try:
        client = bigquery.Client(project=project_id)
    except Exception as e:
        logger.error(f"Error initializing BigQuery client for static customer analysis: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("load the customer analysis dashboard", e)
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
        }

    total_ratings = 0
    avg_rating: Optional[float] = None
    pos_count = 0
    neu_count = 0
    neg_count = 0
    stars_dist = {"1_star": 0, "2_star": 0, "3_star": 0, "4_star": 0, "5_star": 0}
    total_returns = 0
    section_errors: Dict[str, str] = {}

    # Step 1: Base stats from customer_ratings
    sql_counts = f"""
        SELECT
          COUNT(*) as total_ratings,
          ROUND(AVG(rating), 2) as avg_rating,
          COUNTIF(rating >= 4) as positive_count,
          COUNTIF(rating = 3) as neutral_count,
          COUNTIF(rating <= 2) as negative_count,
          COUNTIF(rating = 1) as star_1,
          COUNTIF(rating = 2) as star_2,
          COUNTIF(rating = 3) as star_3,
          COUNTIF(rating = 4) as star_4,
          COUNTIF(rating = 5) as star_5
        FROM `{project_id}.demo.customer_ratings`
    """
    try:
        job = client.query(sql_counts, location=BQ_LOCATION)
        rows = list(job.result())
        if rows:
            r = rows[0]
            total_ratings = int(r["total_ratings"] or 0)
            avg_rating = float(r["avg_rating"]) if r.get("avg_rating") is not None else None
            pos_count = int(r["positive_count"] or 0)
            neu_count = int(r["neutral_count"] or 0)
            neg_count = int(r["negative_count"] or 0)
            stars_dist = {
                "1_star": int(r["star_1"] or 0),
                "2_star": int(r["star_2"] or 0),
                "3_star": int(r["star_3"] or 0),
                "4_star": int(r["star_4"] or 0),
                "5_star": int(r["star_5"] or 0),
            }
    except Exception as e:
        logger.error(f"Error fetching base rating counts from BigQuery: {e}", exc_info=True)
        section_errors["customer_ratings"] = _format_user_friendly_error("load customer rating metrics", e)

    # Step 1b: Return invocations from v_tool_completed
    sql_ret = f"""
        SELECT COUNT(*) as total_returns
        FROM `{project_id}.agent_telemetry.v_tool_completed`
        WHERE tool_name = 'initiate_return'
    """
    try:
        rows_ret = list(client.query(sql_ret, location=BQ_LOCATION).result())
        if rows_ret and rows_ret[0]["total_returns"] is not None:
            total_returns = int(rows_ret[0]["total_returns"])
    except Exception as e:
        logger.error(f"Error fetching telemetry returns from BigQuery: {e}", exc_info=True)
        section_errors["returns"] = _format_user_friendly_error("load product return telemetry", e)

    # Step 2: Pushdown AI query for verbal feedback themes (praises and complaints)
    key_praises: List[str] = []
    key_complaints: List[str] = []

    ai_sql = f"""
        WITH FeedbackSample AS (
          SELECT STRING_AGG(CONCAT('Rating: ', CAST(rating AS STRING), ' | ', description), '\\n' LIMIT 8) as corpus
          FROM `{project_id}.demo.customer_ratings`
        )
        SELECT
          res.key_praises,
          res.key_complaints
        FROM FeedbackSample f,
        UNNEST([AI.GENERATE(
          CONCAT('Extract 3 key praises and 3 key customer complaints from these reviews:\\n', f.corpus),
          connection_id => 'us.gemini',
          endpoint => 'gemini-3.8-flash',
          output_schema => 'key_praises ARRAY<STRING>, key_complaints ARRAY<STRING>'
        )]) AS res
    """
    ai_success = False
    ai_err: Optional[Exception] = None
    if total_ratings > 0 and "customer_ratings" not in section_errors:
        for attempt in range(max_retries):
            try:
                ai_job = client.query(ai_sql, location=BQ_LOCATION)
                ai_rows = list(ai_job.result())
                if ai_rows:
                    row = ai_rows[0]
                    key_praises = [str(p).strip() for p in (row.get("key_praises") or []) if str(p).strip()]
                    key_complaints = [str(c).strip() for c in (row.get("key_complaints") or []) if str(c).strip()]
                    ai_success = True
                break
            except Exception as e:
                ai_err = e
                logger.warning(f"Static feedback AI pushdown attempt {attempt + 1}/{max_retries} failed: {e}")
                time.sleep(1)
        if not ai_success and ai_err is not None:
            logger.error(f"Static feedback AI pushdown failed after {max_retries} attempts: {ai_err}", exc_info=True)
            section_errors["feedback_themes"] = _format_user_friendly_error(
                "extract customer praise and complaint themes", ai_err
            )
    elif "customer_ratings" not in section_errors:
        ai_success = True

    duration_ms = max(1, int((time.time() - t0) * 1000))
    pos_pct = round((pos_count / total_ratings) * 100, 1) if total_ratings > 0 else 0.0
    neu_pct = round((neu_count / total_ratings) * 100, 1) if total_ratings > 0 else 0.0
    neg_pct = round((neg_count / total_ratings) * 100, 1) if total_ratings > 0 else 0.0

    q_record: Dict[str, Any] = {
        "id": "static_customer_analysis",
        "stage": "Static Customer Analysis",
        "stage_key": "customer_analysis_static",
        "title": "Customer Sentiment, Satisfaction & Product Defect BigQuery AI Pushdown",
        "description": "Computes sentiment ratios, star rating distribution, and AI verbal themes (AI.GENERATE) from BigQuery.",
        "sql": ai_sql.strip(),
        "status": "FAILED" if section_errors else "SUCCESS",
        "duration_ms": duration_ms,
        "tables_referenced": [
            f"{project_id}.demo.customer_ratings",
            f"{project_id}.agent_telemetry.v_tool_completed",
        ],
        "ai_functions": ["AI.GENERATE"],
    }

    if section_errors:
        combined_err = " ".join(dict.fromkeys(section_errors.values()))
        q_record["error"] = combined_err
        return {
            "status": "ERROR",
            "error": combined_err,
            "user_message": combined_err,
            "errors": section_errors,
            "kpis": {
                "overall_csat": avg_rating,
                "sentiment_positivity_pct": pos_pct if "customer_ratings" not in section_errors else None,
                "total_feedback_count": total_ratings if "customer_ratings" not in section_errors else None,
                "total_returns": total_returns if "returns" not in section_errors else None,
                "highest_defect_category": None,
            },
            "sentiment": {
                "positive": pos_count,
                "neutral": neu_count,
                "negative": neg_count,
                "positive_pct": pos_pct,
                "neutral_pct": neu_pct,
                "negative_pct": neg_pct,
            },
            "satisfaction": {
                "avg_rating": avg_rating,
                "stars_distribution": stars_dist,
                "key_praises": key_praises,
                "key_complaints": key_complaints,
            },
            "product_ratings": [],
            "executed_query": q_record,
        }

    return {
        "status": "SUCCESS",
        "kpis": {
            "overall_csat": avg_rating,
            "sentiment_positivity_pct": pos_pct,
            "total_feedback_count": total_ratings,
            "total_returns": total_returns,
            "highest_defect_category": "N/A",
        },
        "sentiment": {
            "positive": pos_count,
            "neutral": neu_count,
            "negative": neg_count,
            "positive_pct": pos_pct,
            "neutral_pct": neu_pct,
            "negative_pct": neg_pct,
        },
        "satisfaction": {
            "avg_rating": avg_rating,
            "stars_distribution": stars_dist,
            "key_praises": key_praises,
            "key_complaints": key_complaints,
        },
        "product_ratings": [],
        "executed_query": q_record,
    }


def _get_telemetry_and_ai_schema_guide(project_id: str = PROJECT_ID) -> str:
    """Returns comprehensive BigQuery schema and AI function reference for dynamic query generation."""
    return f"""Target Google Cloud BigQuery Datasets & Views (Project `{project_id}`):

1. `{project_id}.agent_telemetry.agent_events` (Base Event Table - best for full session/turn chronology and user messages):
   - Columns: `timestamp` TIMESTAMP, `event_id` STRING, `event_type` STRING, `agent` STRING, `session_id` STRING, `invocation_id` STRING, `user_id` STRING, `trace_id` STRING, `span_id` STRING, `parent_span_id` STRING, `content` JSON, `attributes` JSON, `latency_ms` JSON, `status` STRING, `error_message` STRING
   - Key `event_type` values and how to extract their qualitative payloads:
     * `'USER_MESSAGE_RECEIVED'`: Customer/user message & intent text is `JSON_VALUE(content, '$.text_summary')`. (Note: `v_user_message_received` only has metadata columns; always query `agent_events WHERE event_type = 'USER_MESSAGE_RECEIVED'` to extract `JSON_VALUE(content, '$.text_summary')`).
     * `'TOOL_STARTING'`: Tool invocation decision; tool name is `JSON_VALUE(content, '$.tool')`, arguments are `TO_JSON_STRING(JSON_QUERY(content, '$.args'))`.
     * `'TOOL_COMPLETED'`: Tool execution output/policy result; tool name is `JSON_VALUE(content, '$.tool')`, result text is `COALESCE(JSON_VALUE(content, '$.result'), TO_JSON_STRING(content))`.
     * `'AGENT_RESPONSE'`: Final agent decision/answer sent to customer; text is `REGEXP_REPLACE(JSON_VALUE(content, '$.response'), r"^text:\\s*'(.*)'$", r"\\1")`.
   - Reconstructing multi-turn session decision traces (`Customer Intent -> Tool Called -> Tool Output -> Agent Decision`):
     Group events by `session_id` (and/or `invocation_id`) ordered by `timestamp ASC` to evaluate agent decision quality, tool adherence vs. policy hallucinations, intent handling, and conversation flow.

2. `{project_id}.agent_telemetry` Analytical Views (`v_*`):
   - `{project_id}.agent_telemetry.v_agent_response`: `timestamp`, `session_id`, `invocation_id`, `response_text` STRING (clean via `REGEXP_REPLACE(response_text, r"^text:\\s*'(.*)'$", r"\\1")`), `source_event_author` STRING.
   - `{project_id}.agent_telemetry.v_tool_starting`: `timestamp`, `session_id`, `invocation_id`, `tool_name` STRING, `tool_args` JSON, `tool_origin` STRING.
   - `{project_id}.agent_telemetry.v_tool_completed`: `timestamp`, `session_id`, `invocation_id`, `tool_name` STRING, `tool_result` JSON, `tool_origin` STRING, `total_ms` INT64.
   - `{project_id}.agent_telemetry.v_llm_request`: `timestamp`, `session_id`, `invocation_id`, `model` STRING, `request_content` JSON, `llm_config` JSON, `tools` JSON.
   - `{project_id}.agent_telemetry.v_llm_response`: `timestamp`, `session_id`, `invocation_id`, `response` JSON, `usage_prompt_tokens` INT64, `usage_completion_tokens` INT64, `usage_total_tokens` INT64, `total_ms` INT64, `ttft_ms` INT64, `model_version` STRING, `finish_reason` STRING.
   - `{project_id}.agent_telemetry.v_tool_error`, `v_llm_error`, `v_agent_error`: `timestamp`, `session_id`, `error_message` STRING, `total_ms` INT64.

3. `{project_id}.demo.customer_ratings` (Post-Session Customer Satisfaction & Reviews):
   - `customer_id` INT64, `customer_name` STRING, `rating` INT64 (1 to 5), `description` STRING (verbal review), `timestamp` DATETIME (note: `DATETIME`, NOT `TIMESTAMP`; use `DATETIME_TRUNC(timestamp, HOUR)` for time-bucketing `demo.customer_ratings`).

Available BigQuery AI Functions (Connection `'us.gemini'`):
- `AI.GENERATE(prompt, connection_id => 'us.gemini', endpoint => 'gemini-3.8-flash', output_schema => '...')`: Returns a typed STRUCT matching `output_schema`. Unpack in `FROM` clause using `UNNEST([AI.GENERATE(...)]) AS res`.
- `AI.IF(condition_prompt, connection_id => 'us.gemini')`: Boolean semantic filter in `WHERE` or `COUNTIF`.
- `AI.CLASSIFY(input_text, categories => ['Cat1', 'Cat2', ...], connection_id => 'us.gemini')`: Zero-shot categorical label per row.
- `AI.SCORE(scoring_prompt, connection_id => 'us.gemini')`: Numerical quality/severity score (`FLOAT64`) per row.
"""


def generate_dynamic_analysis_query(question: str, project_id: str = PROJECT_ID) -> Optional[Dict[str, Any]]:
    """Uses Gemini 3.8 Flash to interpret quantitative/visual user questions into BigQuery SQL with AI pushdown."""
    try:
        from google import genai
        client = genai.Client()
        schema_guide = _get_telemetry_and_ai_schema_guide(project_id)
        prompt = f"""You are a BigQuery AI SQL and analytics expert for an e-commerce customer service platform.
Convert this user analytics question into a read-only BigQuery SQL query:
User Question: "{question}"

{schema_guide}

CRITICAL RULES:
1. Select the appropriate table(s)/view(s) based on the user's question:
   - If the question is about agent telemetry, user intents, agent decisions, tool calls, latency, or tokens, query `{project_id}.agent_telemetry` (`agent_events`, `v_tool_completed`, `v_tool_starting`, `v_agent_response`, `v_llm_response`, etc.).
   - If the question is about customer ratings, CSAT, or post-session feedback, query `{project_id}.demo.customer_ratings`.
2. If the question asks for trends, satisfaction/sentiment/interactions over time, history, or hourly/daily change:
   - Must use `AI.CLASSIFY` to assign sentiment ('Positive', 'Neutral', 'Negative') to each row.
   - By default, query `{project_id}.demo.customer_ratings` (classifying `description` and averaging `rating`). Only query `{project_id}.agent_telemetry.agent_events` (`event_type = 'USER_MESSAGE_RECEIVED'` with `JSON_VALUE(content, '$.text_summary')`) if the user explicitly asks for turn-level chat messages.
   - Aggregate by hourly time unit AS `time_bucket` (always use `HOUR` granularity for time-series charts, not `DAY`): use `DATETIME_TRUNC(timestamp, HOUR)` when querying `{project_id}.demo.customer_ratings` (because `demo.customer_ratings.timestamp` is `DATETIME`), and `TIMESTAMP_TRUNC(timestamp, HOUR)` when querying `{project_id}.agent_telemetry.agent_events` (because `agent_events.timestamp` is `TIMESTAMP`).
   - Group by `time_bucket` and calculate:
     - `total_interactions`: COUNT(*)
     - `positive_count`: COUNTIF(sentiment = 'Positive')
     - `neutral_count`: COUNTIF(sentiment = 'Neutral')
     - `negative_count`: COUNTIF(sentiment = 'Negative')
     - `positive_pct`: ROUND(100.0 * COUNTIF(sentiment = 'Positive') / COUNT(*), 1)
     - `neutral_pct`: ROUND(100.0 * COUNTIF(sentiment = 'Neutral') / COUNT(*), 1)
     - `negative_pct`: ROUND(100.0 * COUNTIF(sentiment = 'Negative') / COUNT(*), 1)
     - `avg_csat`: ROUND(AVG(rating), 2) (or mapped 1-5 score for turn sentiment)
   - Sort by `time_bucket ASC`, set `chart_type` to 'line', `time_bucket` to 'HOUR', and `is_time_series` to true.
3. If the question is a categorical, qualitative breakdown, or aggregate chart (not time-series):
   - Write a BigQuery SQL query (using `AI.CLASSIFY`, `AI.IF`, `AI.SCORE`, or `GROUP BY` on telemetry/ratings columns) that returns rows where the first column is `category_label` (STRING) and the second column is `metric_value` (INT64 or FLOAT64), plus any descriptive detail columns (e.g. `detail_1`, `detail_2`).
   - Set `is_time_series` to false and `chart_type` to 'bar' or 'doughnut'.
4. Return ONLY a JSON object conforming to this schema (no markdown, no backticks):
{{
  "is_time_series": true | false,
  "time_bucket": "HOUR",
  "chart_type": "line" | "bar" | "doughnut",
  "title": "Short descriptive title",
  "target_sentiment": "positive" | "negative" | "neutral" | "all",
  "tables_referenced": ["{project_id}.demo.customer_ratings"],
  "ai_functions": ["AI.CLASSIFY"],
  "sql": "SELECT ..."
}}
"""
        resp = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        text = resp.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            text = text.strip()
        parsed = json.loads(text)
        if isinstance(parsed, dict) and "sql" in parsed:
            return parsed
    except Exception as e:
        logger.info(f"Dynamic Gemini text-to-SQL notice (using deterministic router): {e}")
    return None


def route_analysis_intent(
    question: str,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    project_id: str = PROJECT_ID,
) -> Dict[str, Any]:
    """Uses Gemini 3.8 Flash to interpret user questions into intent mode and resolved query.

    Evaluates the question in light of the conversation history to classify into:
    - 'chart_and_sql': Quantitative inquiries that ask for a chart, graph, plot, percentage over time,
      or numerical breakdown table.
    - 'conversational_verbal': Open-ended, qualitative, evaluative, strategic, advisory, exploratory,
      or dialogue questions where the user asks about decision quality, customer intents, agent behavior,
      root causes, what can be done better, explanations, or recommendations.
    - 'dual': Hybrid requests explicitly asking for BOTH a visual chart/plot AND verbal strategic recommendations.

    Resolves pronouns and conversational coreferences (e.g. 'Can you graph that?', 'What about that second issue?').
    """
    q_stripped = question.strip()
    q_lower = q_stripped.lower()

    # Build conversation context string if history is present
    formatted_history = ""
    if conversation_history:
        turns = []
        for turn in conversation_history[-6:]:
            role = "User" if turn.get("role") in ("user", "human") else "Auditor Agent"
            content = turn.get("content") or turn.get("verbal_response") or turn.get("answer_summary") or ""
            if content:
                turns.append(f"{role}: {content[:300]}")
        if turns:
            formatted_history = "\n".join(turns)

    try:
        from google import genai
        client = genai.Client()
        prompt = f"""You are the Lead Auditor & Quality Routing Intelligence for an e-commerce customer service platform.
Classify the user inquiry and determine whether it should be served as:
1. "chart_and_sql": ONLY if the inquiry is asking for a chart, plot, time-series trend, percentage over time, or quantitative distribution chart (e.g., "What is the percentage of positive customer interactions over time", "Show return rate by product chart", "Graph defect complaints").
2. "conversational_verbal": If the inquiry is open-ended, qualitative, evaluative, strategic, advisory, or asking for an evaluation of agent decisions, customer intents, conversation quality, explanations, root causes, or what can be done better (e.g., "What is the quality of the decisions that the customer support agent takes ? What can be done better ?", "What are the main customer intents?", "How well does the agent use its tools?", "What do you suggest us to do in order to improve customer experience ?", "Why did ratings drop?").
3. "dual": If the inquiry explicitly requests BOTH a visual chart/graph AND verbal strategic recommendations (e.g., "Chart negative reviews over time and suggest how to fix them").

Recent Conversation History:
{formatted_history or "None (New Session)"}

Current User Inquiry: "{q_stripped}"

Instructions:
- If the current inquiry is a follow-up referring to previous turns (e.g. "Can you graph that?", "Elaborate on that suggestion", "What about the second one?"), use the conversation history to resolve pronouns and produce a complete, self-contained `resolved_query`.
- Return ONLY a JSON object:
{{
  "intent": "chart_and_sql" | "conversational_verbal" | "dual",
  "resolved_query": "<self-contained query resolving pronouns/history>",
  "reasoning": "<short rationale>"
}}
"""
        resp = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        text = resp.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            text = text.strip()
        parsed = json.loads(text)
        if isinstance(parsed, dict) and "intent" in parsed:
            intent_val = parsed["intent"]
            if intent_val not in ("chart_and_sql", "conversational_verbal", "dual"):
                intent_val = "conversational_verbal"
            return {
                "intent": intent_val,
                "resolved_query": parsed.get("resolved_query") or q_stripped,
                "reasoning": parsed.get("reasoning", "Gemini intent routing"),
            }
    except Exception as e:
        logger.info(f"Gemini intent router notice (using deterministic heuristics): {e}")

    # Robust deterministic fallback
    is_conversational = any(
        w in q_lower
        for w in [
            "suggest", "recommend", "how can we", "what should we", "advice",
            "what do you suggest", "why is", "why did", "why ", "explain", "opinion",
            "improve", "conversation", "thoughts", "strategy", "help us",
            "action item", "what steps", "how to improve", "best practice",
            "elaborate", "tell me more", "quality", "decision", "decisions",
            "better", "done better", "evaluate", "assess", "intent", "intents",
            "behavior", "how well", "how does the agent", "what are the", "analyze",
            "audit", "hallucinat", "mistake", "wrong", "good", "bad", "weakness",
            "strength", "what is the"
        ]
    ) and not any(w in q_lower for w in ["percentage of positive", "percentage of negative", "over time"])
    is_chart = any(
        w in q_lower
        for w in [
            "chart", "plot", "graph", "histogram", "over time", "trend",
            "percentage", "pct", "rate over", "daily", "hourly", "timeline",
            "timeseries", "curve", "distribution", "breakdown"
        ]
    )

    if is_chart and is_conversational:
        intent = "dual"
    elif is_conversational:
        intent = "conversational_verbal"
    else:
        intent = "chart_and_sql"

    return {
        "intent": intent,
        "resolved_query": q_stripped,
        "reasoning": "Deterministic keyword routing",
    }


def generate_conversational_audit_sql(
    question: str,
    resolved_query: str,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    project_id: str = PROJECT_ID,
) -> Optional[Dict[str, Any]]:
    """Dynamically generates a question-specific BigQuery AI pushdown SQL query for open-ended questions.

    Selects the relevant tables/views from `agent_telemetry` (`agent_events`, `v_tool_starting`,
    `v_tool_completed`, `v_agent_response`, `v_llm_response`, `v_tool_error`, etc.) and/or
    `demo.customer_ratings` depending on what the user is asking, and pushes down the qualitative
    analysis into BigQuery via `AI.GENERATE` (plus `AI.IF` / `AI.CLASSIFY` / `AI.SCORE` where helpful).
    """
    formatted_history = ""
    if conversation_history:
        turns = []
        for turn in conversation_history[-4:]:
            role = "User" if turn.get("role") in ("user", "human") else "Auditor Agent"
            content = turn.get("content") or turn.get("verbal_response") or turn.get("answer_summary") or ""
            if content:
                turns.append(f"{role}: {content[:250]}")
        if turns:
            formatted_history = "\n".join(turns)

    schema_guide = _get_telemetry_and_ai_schema_guide(project_id)
    try:
        from google import genai
        client = genai.Client()
        prompt = f"""You are the Lead BigQuery AI SQL Architect for the Auditor Agent.
Write a read-only BigQuery SQL query (using `WITH ... SELECT ...` and a single `AI.GENERATE` pushdown) that answers this open-ended user question directly inside BigQuery:

User Question: "{resolved_query}"
Recent Conversation Context:
{formatted_history or "None"}

{schema_guide}

CRITICAL DESIGN REQUIREMENTS FOR YOUR SQL QUERY:
1. **Dynamic Table & View Selection (Choose ONLY what is relevant to the question)**:
   - When the question asks about **agent decisions, decision quality, conversation quality, user intents, tool usage, policy adherence, troubleshooting accuracy, or what the agent can do better**:
     * Query `{project_id}.agent_telemetry.agent_events` (filtering `event_type IN ('USER_MESSAGE_RECEIVED', 'TOOL_STARTING', 'TOOL_COMPLETED', 'AGENT_RESPONSE')`) or join `v_tool_starting`, `v_tool_completed`, and `v_agent_response` by `session_id` / `invocation_id` to reconstruct multi-turn session decision traces (`CUSTOMER_INTENT` -> `TOOL_CALLED` -> `TOOL_OUTPUT` -> `AGENT_DECISION`).
     * Aggregate a concise corpus of reconstructed session traces (`LIMIT 8` sessions, with `SUBSTR(session_trace, 1, 1100)`) so `AI.GENERATE` can inspect the actual conversations, customer intents, tool arguments, tool outputs, and agent decisions quickly.
   - **Always correlate with `{project_id}.demo.customer_ratings`** whenever the question evaluates agent quality, decision quality, customer satisfaction, ratings, CSAT, reviews, complaints, or asks what can be done better / how to improve (include a `CustomerRatingsContext` CTE aggregating total ratings, avg rating, low ratings count, and recent verbal reviews from `{project_id}.demo.customer_ratings`). Only omit `demo.customer_ratings` if the user asks purely about low-level runtime infrastructure metrics (e.g., raw token counts, latency percentiles, or tool stack traces).
   - Include `{project_id}.agent_telemetry.v_llm_response` or `v_tool_error` / `v_llm_error` ONLY if the question asks about latency, response speed, token usage, cost, or technical/runtime errors. Do NOT clutter decision-quality or intent queries with unrequested token/latency KPIs.
   - **Performance Rule**: Do NOT run row-level `AI.IF`, `AI.CLASSIFY`, or `AI.SCORE` on unaggregated rows inside CTEs before `AI.GENERATE` (doing multiple AI calls per row causes query timeouts). Instead, do standard SQL filtering/aggregation in CTEs and perform a SINGLE `AI.GENERATE` call on the aggregated single-row corpus in the final `SELECT`.

2. **Outer SELECT & `AI.GENERATE` Output Schema**:
   - The final `SELECT` MUST unpack `UNNEST([AI.GENERATE(prompt_expr, connection_id => 'us.gemini', endpoint => 'gemini-3.8-flash', output_schema => 'markdown_response STRING, executive_summary STRING, follow_up_questions ARRAY<STRING>')]) AS res` and `SELECT res.markdown_response, res.executive_summary, res.follow_up_questions` (plus any scalar SQL counts from your CTE such as `total_sessions`, `total_turns`, `total_tool_calls`).
   - Inside the `AI.GENERATE` prompt string (`prompt_expr`), pass the aggregated telemetry/trace corpus from your CTE(s) and instruct the model:
     * Answer the user's exact question (`{resolved_query}`).
     * Structure `markdown_response` dynamically around the user's specific question using clear Markdown headings (`### ...`) and bullet points (`- ...`).
     * NEVER force the answer into boilerplate sections like "Key Customer Sentiment Insights", "Agent Telemetry & Operational Signals", and "Concrete Recommendations" unless the user specifically asked for those exact three categories.
     * Only include a recommendations section if the user asked what can be done better, how to improve, or asked for recommendations.
     * Cite concrete qualitative evidence from the telemetry traces (e.g., `session_id` prefixes, order IDs like `ORD-...`, customer intents, tool names & outputs vs. actual agent decisions).
     * Do NOT mention prompt token counts or latency unless asked by the user.
     * Populate `follow_up_questions` with 3-4 contextual follow-up questions.

3. **SQL Syntax Safety**:
   - Must be valid GoogleSQL for BigQuery starting with `WITH` or `SELECT`.
   - Escape string literals inside SQL carefully (prefer double-quoted strings `"..."` in `CONCAT(...)` or properly escaped quotes).
   - Never reference a column called `text` on `v_user_message_received` (it does not exist; use `JSON_VALUE(content, '$.text_summary')` on `agent_events WHERE event_type = 'USER_MESSAGE_RECEIVED'`).

Return ONLY a JSON object (no markdown fences):
{{
  "title": "Short descriptive title of the BigQuery AI query",
  "description": "1-sentence description of what telemetry views/tables and AI functions this query uses",
  "tables_referenced": ["{project_id}.agent_telemetry.agent_events", "..."],
  "ai_functions": ["AI.GENERATE"],
  "sql": "WITH ... SELECT res.markdown_response, res.executive_summary, res.follow_up_questions FROM ..., UNNEST([AI.GENERATE(...)]) AS res"
}}
"""
        resp = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        text = resp.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            text = text.strip()
        parsed = json.loads(text)
        if isinstance(parsed, dict) and parsed.get("sql"):
            q_up = parsed["sql"].strip().upper()
            if (q_up.startswith("WITH") or q_up.startswith("SELECT")) and not any(
                kw in q_up for kw in ["DROP ", "DELETE ", "UPDATE ", "INSERT ", "ALTER ", "TRUNCATE "]
            ):
                return parsed
    except Exception as e:
        logger.info(f"Dynamic conversational SQL generation notice (will use adaptive pushdown query): {e}")
    return None


def _build_adaptive_conversational_fallback_sql(
    effective_q: str,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    project_id: str = PROJECT_ID,
) -> Dict[str, Any]:
    """Builds a verified, question-adapted BigQuery AI pushdown SQL query over qualitative session traces.

    Selects CTEs based on what the question asks (qualitative session traces from `agent_events` /
    `v_tool_starting` / `v_tool_completed` / `v_agent_response`, plus optional `customer_ratings` or
    `v_llm_response` only when relevant to the prompt).
    """
    q_lower = effective_q.lower()
    escaped_q = effective_q.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"')

    history_snippet = ""
    if conversation_history:
        turns = []
        for turn in conversation_history[-4:]:
            role = "User" if turn.get("role") in ("user", "human") else "Auditor"
            c = (turn.get("content") or turn.get("verbal_response") or turn.get("answer_summary") or "")[:200]
            if c:
                turns.append(f"{role}: {c}")
        if turns:
            history_snippet = " | ".join(turns).replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"')

    wants_perf_kpis = any(
        w in q_lower
        for w in [
            "latency", "token", "tokens", "speed", "slow", "fast", "cost", "ttft",
            "error", "errors", "exception", "crash", "performance", "kpi"
        ]
    )
    # Include demo.customer_ratings by default for evaluative, quality, improvement, or customer-facing questions;
    # only skip it when the user asks exclusively about low-level performance/token/error infrastructure.
    is_pure_infra_query = wants_perf_kpis and not any(
        w in q_lower
        for w in [
            "rating", "ratings", "csat", "satisfaction", "sentiment", "review", "reviews",
            "star", "stars", "feedback", "customer", "praise", "complaint", "quality",
            "decision", "decisions", "better", "improve", "suggest", "recommend"
        ]
    )
    wants_ratings = not is_pure_infra_query

    tables_referenced = [
        f"{project_id}.agent_telemetry.agent_events",
        f"{project_id}.agent_telemetry.v_tool_starting",
        f"{project_id}.agent_telemetry.v_tool_completed",
        f"{project_id}.agent_telemetry.v_agent_response",
    ]

    extra_ctes = []
    extra_joins = []
    extra_prompt_parts = []

    if wants_ratings:
        tables_referenced.append(f"{project_id}.demo.customer_ratings")
        extra_ctes.append(f"""
        CustomerRatingsContext AS (
          SELECT
            COUNT(*) AS total_ratings,
            ROUND(AVG(rating), 2) AS avg_csat,
            COUNTIF(rating <= 3) AS low_csat_count,
            COALESCE(
              STRING_AGG(
                CONCAT(customer_name, " (", CAST(rating AS STRING), "/5): ", description),
                "\\n" ORDER BY timestamp DESC LIMIT 10
              ),
              "No ratings recorded"
            ) AS ratings_corpus
          FROM `{project_id}.demo.customer_ratings`
        )""")
        extra_joins.append("CROSS JOIN CustomerRatingsContext cr")
        extra_prompt_parts.append(
            '"\\n\\nCustomer Ratings & Verbal Reviews (total: ", CAST(cr.total_ratings AS STRING), '
            '", avg CSAT: ", CAST(cr.avg_csat AS STRING), ", low ratings <=3: ", CAST(cr.low_csat_count AS STRING), "):\\n", cr.ratings_corpus'
        )

    if wants_perf_kpis:
        tables_referenced.extend([
            f"{project_id}.agent_telemetry.v_llm_response",
            f"{project_id}.agent_telemetry.v_tool_error",
        ])
        extra_ctes.append(f"""
        OperationalPerfContext AS (
          SELECT
            COUNT(*) AS llm_calls,
            ROUND(AVG(total_ms) / 1000.0, 2) AS avg_latency_s,
            ROUND(APPROX_QUANTILES(total_ms / 1000.0, 100)[OFFSET(95)], 2) AS p95_latency_s,
            ROUND(AVG(usage_prompt_tokens), 0) AS avg_prompt_tokens,
            ROUND(AVG(usage_completion_tokens), 0) AS avg_completion_tokens,
            (SELECT COUNT(*) FROM `{project_id}.agent_telemetry.v_tool_error`) AS tool_errors
          FROM `{project_id}.agent_telemetry.v_llm_response`
          WHERE total_ms IS NOT NULL
        )""")
        extra_joins.append("CROSS JOIN OperationalPerfContext op")
        extra_prompt_parts.append(
            '"\\n\\nOperational Performance Telemetry (LLM calls: ", CAST(op.llm_calls AS STRING), '
            '", avg latency: ", CAST(COALESCE(op.avg_latency_s, 0.0) AS STRING), "s, P95 latency: ", CAST(COALESCE(op.p95_latency_s, 0.0) AS STRING), '
            '"s, avg prompt tokens: ", CAST(COALESCE(op.avg_prompt_tokens, 0.0) AS STRING), '
            '", avg completion tokens: ", CAST(COALESCE(op.avg_completion_tokens, 0.0) AS STRING), '
            '", tool errors: ", CAST(op.tool_errors AS STRING), ")"'
        )

    ctes_sql = (",\n" + ",\n".join(extra_ctes)) if extra_ctes else ""
    joins_sql = ("\n        " + "\n        ".join(extra_joins)) if extra_joins else ""
    prompt_extras_sql = (",\n            " + ",\n            ".join(extra_prompt_parts)) if extra_prompt_parts else ""
    history_prompt_sql = (
        f',\n            "\\nRecent Conversation Context: {history_snippet}\\n"'
        if history_snippet else ""
    )

    sql = f"""
        WITH TurnEvents AS (
          SELECT
            session_id,
            invocation_id,
            timestamp,
            event_type,
            CASE
              WHEN event_type = 'USER_MESSAGE_RECEIVED' THEN CONCAT('CUSTOMER_INTENT: ', COALESCE(JSON_VALUE(content, '$.text_summary'), ''))
              WHEN event_type = 'TOOL_STARTING' THEN CONCAT('TOOL_CALLED [', COALESCE(JSON_VALUE(content, '$.tool'), ''), ']: args=', COALESCE(TO_JSON_STRING(JSON_QUERY(content, '$.args')), ''))
              WHEN event_type = 'TOOL_COMPLETED' THEN CONCAT('TOOL_OUTPUT [', COALESCE(JSON_VALUE(content, '$.tool'), ''), ']: ', SUBSTR(COALESCE(JSON_VALUE(content, '$.result'), TO_JSON_STRING(content)), 1, 260))
              WHEN event_type = 'AGENT_RESPONSE' THEN CONCAT('AGENT_DECISION: ', COALESCE(REGEXP_REPLACE(JSON_VALUE(content, '$.response'), r"^text:\\s*'(.*)'$", r"\\1"), ''))
            END AS step_detail
          FROM `{project_id}.agent_telemetry.agent_events`
          WHERE event_type IN ('USER_MESSAGE_RECEIVED', 'TOOL_STARTING', 'TOOL_COMPLETED', 'AGENT_RESPONSE')
        ),
        SessionDecisionTraces AS (
          SELECT
            session_id,
            COUNTIF(event_type = 'USER_MESSAGE_RECEIVED') AS turns_count,
            COUNTIF(event_type = 'TOOL_COMPLETED') AS tools_used_count,
            STRING_AGG(step_detail, '\\n' ORDER BY timestamp ASC) AS session_trace
          FROM TurnEvents
          WHERE step_detail IS NOT NULL
          GROUP BY session_id
        ),
        TraceCorpus AS (
          SELECT
            COUNT(*) AS total_sessions,
            COALESCE(SUM(turns_count), 0) AS total_turns,
            COALESCE(SUM(tools_used_count), 0) AS total_tool_calls,
            COALESCE(
              STRING_AGG(
                CONCAT('--- Session ', SUBSTR(session_id, 1, 8), ' (Turns: ', CAST(turns_count AS STRING), ', Tools: ', CAST(tools_used_count AS STRING), ') ---\\n', SUBSTR(session_trace, 1, 1100)),
                '\\n\\n' ORDER BY turns_count DESC LIMIT 8
              ),
              'No session traces recorded'
            ) AS decision_traces_corpus
          FROM SessionDecisionTraces
        ){ctes_sql}
        SELECT
          tc.total_sessions,
          tc.total_turns,
          tc.total_tool_calls,
          res.markdown_response,
          res.executive_summary,
          res.follow_up_questions
        FROM TraceCorpus tc{joins_sql},
        UNNEST([AI.GENERATE(
          CONCAT(
            "You are the Lead AI System Auditor for ApexHome & Electro. Answer the user's exact question by evaluating the real multi-turn agent telemetry traces below.\\n\\n",
            "User Question: {escaped_q}\\n"{history_prompt_sql},
            "\\nCRITICAL INSTRUCTIONS:\\n",
            "1. Structure `markdown_response` directly and naturally around what the user asked using clear Markdown headings (###) and bullet points (- ).\\n",
            "2. Do NOT use a rigid template of 'Key Customer Sentiment Insights', 'Agent Telemetry & Operational Signals', and 'Concrete Recommendations' unless the user specifically asked for those three sections.\\n",
            "3. Only include a recommendations/improvements section if the user asked what can be done better, how to improve, or requested recommendations.\\n",
            "4. Evaluate qualitative telemetry deeply: inspect how the agent interprets customer intent, which tools and arguments it chooses, whether its final decision (`AGENT_DECISION`) aligns with or contradicts the tool's output (`TOOL_OUTPUT`), where it hallucinates or gatekeeps policies, and cite specific Session IDs and Order IDs (`ORD-...`) from the traces.\\n",
            "5. Do NOT report unrequested operational KPIs like prompt token counts or response latency unless the user asked about performance, latency, or tokens.\\n\\n",
            "Agent Telemetry Session Decision Traces (", CAST(tc.total_sessions AS STRING), " sessions, ", CAST(tc.total_turns AS STRING), " turns, ", CAST(tc.total_tool_calls AS STRING), " tool calls):\\n",
            tc.decision_traces_corpus{prompt_extras_sql}
          ),
          connection_id => "us.gemini",
          endpoint => "gemini-3.8-flash",
          output_schema => "markdown_response STRING, executive_summary STRING, follow_up_questions ARRAY<STRING>"
        )]) AS res
    """
    return {
        "title": "Qualitative Session Decision Trace & Telemetry AI Pushdown",
        "description": f"Reconstructs multi-turn Customer Intent -> Tool Call -> Tool Output -> Agent Decision traces in BigQuery and evaluates: '{effective_q}'",
        "tables_referenced": tables_referenced,
        "ai_functions": ["AI.GENERATE"],
        "sql": sql.strip(),
    }


def process_conversational_audit_query(
    question: str,
    resolved_query: Optional[str] = None,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    project_id: str = PROJECT_ID,
) -> Dict[str, Any]:
    """Answers open-ended, evaluative, strategic, or advisory questions via BigQuery AI pushdown.

    Dynamically generates a question-specific BigQuery SQL query over the relevant `agent_telemetry`
    views (`agent_events`, `v_tool_starting`, `v_tool_completed`, `v_agent_response`, `v_llm_response`,
    `v_tool_error`) and/or `demo.customer_ratings`, with an adaptive qualitative session-trace pushdown
    fallback. Structures the response directly around the user's question without forced categories.
    """
    logger.info(f"Processing conversational audit query via BigQuery AI pushdown: {question}")
    t0 = time.time()
    effective_q = (resolved_query or question).strip()

    # Step 1: Generate a question-specific BigQuery SQL query (or use adaptive fallback)
    dynamic_plan = generate_conversational_audit_sql(
        question=question,
        resolved_query=effective_q,
        conversation_history=conversation_history,
        project_id=project_id,
    )
    fallback_plan = _build_adaptive_conversational_fallback_sql(
        effective_q=effective_q,
        conversation_history=conversation_history,
        project_id=project_id,
    )

    active_plan = dynamic_plan or fallback_plan
    sql = active_plan["sql"]
    rows: List[Dict[str, Any]] = []
    duration_ms = 0
    bq_error: Optional[Exception] = None

    try:
        client = bigquery.Client(project=project_id)
        job = client.query(sql, location=BQ_LOCATION)
        rows = [dict(row) for row in job.result(timeout=90)]
        duration_ms = max(1, int((time.time() - t0) * 1000))
    except Exception as e:
        if dynamic_plan is not None:
            logger.warning(f"Dynamic conversational SQL failed ({e}); executing verified qualitative trace pushdown fallback...")
            active_plan = fallback_plan
            sql = active_plan["sql"]
            try:
                client = bigquery.Client(project=project_id)
                job = client.query(sql, location=BQ_LOCATION)
                rows = [dict(row) for row in job.result(timeout=90)]
            except Exception as e2:
                bq_error = e2
                logger.error(f"Fallback conversational BigQuery AI pushdown failed: {e2}", exc_info=True)
        else:
            bq_error = e
            logger.error(f"Conversational BigQuery AI pushdown failed: {e}", exc_info=True)
        duration_ms = max(1, int((time.time() - t0) * 1000))

    if bq_error is not None:
        friendly_msg = _format_user_friendly_error("run your audit analysis query", bq_error)
        query_record = {
            "id": f"dynamic_conv_query_{int(time.time())}",
            "stage": "Dynamic Conversational Audit Query",
            "stage_key": "customer_analysis_conversational",
            "title": active_plan.get("title", "Conversational AI Pushdown Query via BigQuery AI Functions"),
            "description": active_plan.get("description", f"Executed BigQuery AI pushdown query for: '{effective_q}'"),
            "sql": sql.strip(),
            "status": "FAILED",
            "error": friendly_msg,
            "duration_ms": duration_ms,
            "tables_referenced": active_plan.get("tables_referenced", [f"{project_id}.agent_telemetry.agent_events"]),
            "ai_functions": active_plan.get("ai_functions", ["AI.GENERATE"]),
            "row_count": 0,
        }
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "response_type": "error",
            "intent": "conversational_verbal",
            "question": question,
            "resolved_query": effective_q,
            "verbal_response": friendly_msg,
            "answer_summary": friendly_msg,
            "a2ui_payload": _build_error_a2ui_payload(
                "customer-analysis-conversational", question, friendly_msg
            ),
            "query_record": query_record,
            "suggestions": [],
        }

    verbal_response = ""
    summary_text = ""
    metric_1 = {"label": "Telemetry Scope", "value": "Multi-Turn Traces", "subtext": "Customer -> Tool -> Decision"}
    metric_2 = {"label": "Evaluation Mode", "value": "Qualitative Audit", "subtext": "In-database AI.GENERATE"}
    metric_3 = {"label": "Data Source", "value": "agent_telemetry", "subtext": "Live BigQuery views & events"}
    suggestions: List[str] = []

    if rows:
        r = rows[0]
        if r.get("markdown_response"):
            verbal_response = str(r["markdown_response"]).strip()
            summary_text = str(r.get("executive_summary") or "").strip()
            if r.get("total_sessions") is not None:
                metric_1 = {
                    "label": "Evaluated Sessions",
                    "value": str(r["total_sessions"]),
                    "subtext": f"{r.get('total_turns', 0)} turns analyzed",
                }
            if r.get("total_tool_calls") is not None:
                metric_2 = {
                    "label": "Tool Executions Audited",
                    "value": str(r["total_tool_calls"]),
                    "subtext": "v_tool_starting & v_tool_completed",
                }
            if r.get("metric_1_label") and r.get("metric_1_value"):
                metric_1 = {
                    "label": str(r["metric_1_label"]),
                    "value": str(r["metric_1_value"]),
                    "subtext": str(r.get("metric_1_subtext") or ""),
                }
            if r.get("metric_2_label") and r.get("metric_2_value"):
                metric_2 = {
                    "label": str(r["metric_2_label"]),
                    "value": str(r["metric_2_value"]),
                    "subtext": str(r.get("metric_2_subtext") or ""),
                }
            if r.get("metric_3_label") and r.get("metric_3_value"):
                metric_3 = {
                    "label": str(r["metric_3_label"]),
                    "value": str(r["metric_3_value"]),
                    "subtext": str(r.get("metric_3_subtext") or ""),
                }
            raw_follow_ups = r.get("follow_up_questions")
            if isinstance(raw_follow_ups, list) and raw_follow_ups:
                suggestions = [str(s).strip() for s in raw_follow_ups if str(s).strip()][:4]
        else:
            # Dynamic SQL returned custom columns instead of markdown_response struct; format directly for the question
            try:
                from google import genai
                gclient = genai.Client()
                synth_prompt = f"""You are the Lead AI System Auditor. Format these BigQuery query results to directly answer the user's question.
User Question: "{effective_q}"
BigQuery Results JSON:
{json.dumps(rows[:20], default=str, indent=2)}

Instructions:
- Organize your response using clean Markdown headings (###) and bullet points (- ) tailored strictly to what the user asked.
- Do NOT use fixed boilerplate sections like 'Key Customer Sentiment Insights', 'Agent Telemetry & Operational Signals', or 'Concrete Recommendations' unless requested.
- Do NOT include unrequested token or latency KPIs unless relevant.
"""
                resp = gclient.models.generate_content(model="gemini-3.8-flash", contents=synth_prompt)
                verbal_response = resp.text.strip()
            except Exception as synth_err:
                logger.warning(f"Gemini synthesis formatting failed; formatting raw BigQuery rows directly: {synth_err}")
                lines = [f"### Analysis for: {question}\n"]
                for idx, row_item in enumerate(rows[:10], 1):
                    kv_str = ", ".join(f"**{k}**: {v}" for k, v in row_item.items() if v is not None)
                    lines.append(f"- {kv_str}")
                verbal_response = "\n".join(lines)

    if not verbal_response:
        verbal_response = (
            f"### No Data Available for: {effective_q}\n\n"
            "No matching telemetry or customer feedback records were found in BigQuery. "
            "Run customer sessions first and re-submit your question once data is recorded."
        )

    if not summary_text:
        first_line = next(
            (ln.strip().lstrip("#*- ").strip() for ln in verbal_response.splitlines() if ln.strip() and not ln.strip().startswith("#")),
            f"Analyzed agent telemetry and session traces in BigQuery for: '{effective_q}'.",
        )
        summary_text = first_line[:260]

    if not suggestions:
        suggestions = [
            "🔍 Which sessions show the biggest discrepancy between tool output and agent decision?",
            "📊 What are the most common customer intents in the telemetry logs?",
            "🛠️ How accurately does the agent use search_product_catalog and initiate_return?",
            "📈 What is the percentage of positive customer interactions over time?",
        ]

    # Build A2UI 0.9.1 components dynamically reflecting the question & findings
    components = [
        {
            "id": "result-card",
            "type": "a2ui.Card",
            "props": {
                "title": f"Auditor Analysis: {question}"
            },
            "children": ["narrative-text", "metrics-row"]
        },
        {
            "id": "narrative-text",
            "type": "a2ui.Text",
            "props": {
                "content": verbal_response,
                "variant": "body"
            }
        },
        {
            "id": "metrics-row",
            "type": "a2ui.Row",
            "children": ["metric-1", "metric-2", "metric-3"]
        },
        {
            "id": "metric-1",
            "type": "a2ui.Metric",
            "props": metric_1
        },
        {
            "id": "metric-2",
            "type": "a2ui.Metric",
            "props": metric_2
        },
        {
            "id": "metric-3",
            "type": "a2ui.Metric",
            "props": metric_3
        },
    ]

    a2ui_payload = [
        {
            "type": "createSurface",
            "surfaceId": "customer-analysis-conversational",
            "catalogId": "basic-catalog-v0.9.1"
        },
        {
            "type": "updateComponents",
            "surfaceId": "customer-analysis-conversational",
            "components": components
        },
        {
            "type": "updateDataModel",
            "surfaceId": "customer-analysis-conversational",
            "data": {
                "question": question,
                "summary": summary_text,
                "verbal_response": verbal_response,
                "metrics": [metric_1, metric_2, metric_3],
            }
        }
    ]

    query_record = {
        "id": f"dynamic_conv_query_{int(time.time())}",
        "stage": "Dynamic Conversational Audit Query",
        "stage_key": "customer_analysis_conversational",
        "title": active_plan.get("title", "Conversational AI Pushdown Query via BigQuery AI Functions"),
        "description": active_plan.get("description", f"Executed BigQuery AI pushdown query for: '{effective_q}'"),
        "sql": sql.strip(),
        "status": "SUCCESS",
        "duration_ms": duration_ms,
        "tables_referenced": active_plan.get("tables_referenced", [f"{project_id}.agent_telemetry.agent_events"]),
        "ai_functions": active_plan.get("ai_functions", ["AI.GENERATE"]),
        "row_count": len(rows),
    }

    return {
        "status": "SUCCESS",
        "response_type": "conversational_verbal",
        "intent": "conversational_verbal",
        "question": question,
        "resolved_query": effective_q,
        "verbal_response": verbal_response,
        "answer_summary": summary_text,
        "a2ui_payload": a2ui_payload,
        "query_record": query_record,
        "suggestions": suggestions,
    }


def _process_chart_analysis_query(
    question: str,
    project_id: str = PROJECT_ID,
) -> Dict[str, Any]:
    """Processes natural language questions requiring SQL queries and charts."""
    logger.info(f"Processing dynamic customer analysis query: {question}")
    t0 = time.time()
    q_lower = question.lower()

    # Step 1: Attempt dynamic text-to-SQL generation via Gemini 3.8 Flash
    dynamic_gen = generate_dynamic_analysis_query(question, project_id)

    # Step 2: Determine if this is a time-series / temporal query
    is_time_series = False
    time_bucket = "HOUR"
    chart_type = "bar"
    chart_title = "Analysis Results"
    ai_functions = ["AI.CLASSIFY"]
    tables_referenced = [f"{project_id}.demo.customer_ratings"]

    if dynamic_gen and dynamic_gen.get("is_time_series"):
        is_time_series = True
        time_bucket = "HOUR"
        chart_type = dynamic_gen.get("chart_type", "line")
        grain_label = "hourly"
        chart_title = dynamic_gen.get("title", f"Customer Satisfaction Over Time ({grain_label})")
        ai_functions = dynamic_gen.get("ai_functions", ["AI.CLASSIFY"])
        tables_referenced = dynamic_gen.get("tables_referenced", [f"{project_id}.demo.customer_ratings"])
        sql = dynamic_gen["sql"]
        sql_lower = sql.lower()
        targets_ratings_only = (
            "customer_ratings" in sql_lower
            and "agent_telemetry" not in sql_lower
            and "agent_events" not in sql_lower
        )
        trunc_fn = "DATETIME_TRUNC" if targets_ratings_only else "TIMESTAMP_TRUNC"
        sql = re.sub(
            r"DATETIME_TRUNC\(\s*([^,]+?)\s*,\s*DAY\s*\)",
            r"DATETIME_TRUNC(\1, HOUR)",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(
            r"TIMESTAMP_TRUNC\(\s*([^,]+?)\s*,\s*DAY\s*\)",
            rf"{trunc_fn}(\1, HOUR)",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(
            r"DATE_TRUNC\(\s*([^,]+?)\s*,\s*DAY\s*\)",
            rf"{trunc_fn}(\1, HOUR)",
            sql,
            flags=re.IGNORECASE,
        )
        if targets_ratings_only:
            sql = re.sub(
                r"TIMESTAMP_TRUNC\(\s*(?!TIMESTAMP\()([^,]+?)\s*,\s*([A-Za-z_]+)\s*\)",
                r"DATETIME_TRUNC(\1, \2)",
                sql,
                flags=re.IGNORECASE,
            )
    elif any(
        w in q_lower
        for w in [
            "over time", "trend", "daily", "hourly", "by day", "by hour",
            "timeline", "history", "time series", "timeseries", "over days",
            "satisfaction over", "sentiment over", "ratings over", "changes over",
            "evolution"
        ]
    ):
        is_time_series = True
        time_bucket = "HOUR"
        grain_label = "hourly"
        chart_type = "line"
        chart_title = f"Customer Satisfaction & Sentiment Trend Over Time ({grain_label})"
        ai_functions = ["AI.CLASSIFY"]

        # Check if query specifically targets turn-level conversational messages
        use_chat_turns = any(k in q_lower for k in ["turn", "message", "chat message", "dialogue turn"])
        if use_chat_turns:
            tables_referenced = [f"{project_id}.agent_telemetry.agent_events"]
            sql = f"""
                WITH CategorizedTurns AS (
                  SELECT
                    timestamp,
                    TIMESTAMP_TRUNC(timestamp, {time_bucket}) AS time_bucket,
                    JSON_VALUE(content, '$.text_summary') AS text,
                    AI.CLASSIFY(
                      JSON_VALUE(content, '$.text_summary'),
                      categories => ['Positive', 'Neutral', 'Negative'],
                      connection_id => 'us.gemini'
                    ) AS sentiment
                  FROM `{project_id}.agent_telemetry.agent_events`
                  WHERE event_type = 'USER_MESSAGE_RECEIVED'
                    AND JSON_VALUE(content, '$.text_summary') IS NOT NULL
                    AND TRIM(JSON_VALUE(content, '$.text_summary')) != ''
                ),
                AggregatedTurns AS (
                  SELECT
                    time_bucket,
                    COUNT(*) AS total_interactions,
                    COUNTIF(sentiment = 'Positive') AS positive_count,
                    COUNTIF(sentiment = 'Neutral') AS neutral_count,
                    COUNTIF(sentiment = 'Negative') AS negative_count,
                    ROUND(100.0 * COUNTIF(sentiment = 'Positive') / COUNT(*), 1) AS positive_pct,
                    ROUND(100.0 * COUNTIF(sentiment = 'Neutral') / COUNT(*), 1) AS neutral_pct,
                    ROUND(100.0 * COUNTIF(sentiment = 'Negative') / COUNT(*), 1) AS negative_pct,
                    ROUND(AVG(CASE WHEN sentiment = 'Positive' THEN 5.0 WHEN sentiment = 'Neutral' THEN 3.0 ELSE 1.0 END), 2) AS avg_csat
                  FROM CategorizedTurns
                  GROUP BY time_bucket
                  ORDER BY time_bucket ASC
                )
                SELECT
                  time_bucket,
                  total_interactions,
                  positive_count,
                  neutral_count,
                  negative_count,
                  positive_pct,
                  neutral_pct,
                  negative_pct,
                  avg_csat
                FROM AggregatedTurns
            """
        else:
            tables_referenced = [f"{project_id}.demo.customer_ratings"]
            sql = f"""
                WITH CategorizedFeedback AS (
                  SELECT
                    timestamp,
                    DATETIME_TRUNC(timestamp, {time_bucket}) AS time_bucket,
                    rating,
                    description,
                    AI.CLASSIFY(
                      description,
                      categories => ['Positive', 'Neutral', 'Negative'],
                      connection_id => 'us.gemini'
                    ) AS sentiment
                  FROM `{project_id}.demo.customer_ratings`
                  WHERE description IS NOT NULL
                ),
                AggregatedFeedback AS (
                  SELECT
                    time_bucket,
                    COUNT(*) AS total_interactions,
                    COUNTIF(sentiment = 'Positive') AS positive_count,
                    COUNTIF(sentiment = 'Neutral') AS neutral_count,
                    COUNTIF(sentiment = 'Negative') AS negative_count,
                    ROUND(100.0 * COUNTIF(sentiment = 'Positive') / COUNT(*), 1) AS positive_pct,
                    ROUND(100.0 * COUNTIF(sentiment = 'Neutral') / COUNT(*), 1) AS neutral_pct,
                    ROUND(100.0 * COUNTIF(sentiment = 'Negative') / COUNT(*), 1) AS negative_pct,
                    ROUND(AVG(rating), 2) AS avg_csat
                  FROM CategorizedFeedback
                  GROUP BY time_bucket
                  ORDER BY time_bucket ASC
                )
                SELECT
                  time_bucket,
                  total_interactions,
                  positive_count,
                  neutral_count,
                  negative_count,
                  positive_pct,
                  neutral_pct,
                  negative_pct,
                  avg_csat
                FROM AggregatedFeedback
            """
    elif dynamic_gen and dynamic_gen.get("sql"):
        sql = dynamic_gen["sql"]
        chart_type = dynamic_gen.get("chart_type", "bar")
        chart_title = dynamic_gen.get("title", f"Auditor Analysis: {question}")
        ai_functions = dynamic_gen.get("ai_functions", ["AI.GENERATE"])
        tables_referenced = dynamic_gen.get("tables_referenced", [f"{project_id}.agent_telemetry.agent_events"])
    elif any(k in q_lower for k in ["defect", "broken", "malfunction", "hardware", "damage", "fault"]):
        sql = f"""
            WITH DefectFeedback AS (
              SELECT
                customer_name,
                rating,
                description,
                timestamp
              FROM `{project_id}.demo.customer_ratings`
              WHERE rating <= 3
                 OR AI.IF(
                   CONCAT("Does this review express a hardware defect, malfunction, or damaged product? ", description),
                   connection_id => "us.gemini"
                 )
            ),
            DefectSummary AS (
              SELECT
                COUNT(*) AS total_defect_cases,
                ROUND(AVG(rating), 2) AS defect_avg_csat,
                COALESCE(STRING_AGG(CONCAT(customer_name, " (", CAST(rating AS STRING), "): ", description), "\\n" LIMIT 8), "No defect records") AS corpus
              FROM DefectFeedback
            )
            SELECT
              s.total_defect_cases,
              s.defect_avg_csat,
              res.top_defect_products,
              res.root_causes
            FROM DefectSummary s,
            UNNEST([AI.GENERATE(
              CONCAT(
                "Analyze customer feedback reporting product defects:\\n",
                s.corpus,
                "\\n\\nIdentify top defect product categories and root causes."
              ),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "top_defect_products ARRAY<STRUCT<product STRING, defect_count INT64, issue STRING>>, root_causes ARRAY<STRING>"
            )]) AS res
        """
        chart_type = "bar"
        chart_title = "Defect Incidence by Product Category"
        ai_functions = ["AI.IF", "AI.GENERATE"]
    elif any(k in q_lower for k in ["return", "refund", "exchange", "rma", "restocking", "fee"]):
        sql = f"""
            WITH ReturnFeedback AS (
              SELECT
                customer_name,
                rating,
                description
              FROM `{project_id}.demo.customer_ratings`
              WHERE AI.IF(
                CONCAT("Does this feedback complain about return fees, refund delays, or return merchandise authorization (RMA)? ", description),
                connection_id => "us.gemini"
              )
            ),
            ReturnSummary AS (
              SELECT
                COUNT(*) AS return_friction_cases,
                ROUND(AVG(rating), 2) AS return_avg_csat,
                COALESCE(STRING_AGG(CONCAT(customer_name, ": ", description), "\\n" LIMIT 8), "No return records") AS corpus
              FROM ReturnFeedback
            )
            SELECT
              s.return_friction_cases,
              s.return_avg_csat,
              res.return_reasons,
              res.policy_friction_points
            FROM ReturnSummary s,
            UNNEST([AI.GENERATE(
              CONCAT(
                "Analyze customer feedback regarding returns and refunds:\\n",
                s.corpus,
                "\\n\\nIdentify primary return reasons and policy friction points."
              ),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "return_reasons ARRAY<STRUCT<reason STRING, volume INT64>>, policy_friction_points ARRAY<STRING>"
            )]) AS res
        """
        chart_type = "doughnut"
        chart_title = "Return Reasons Distribution (%)"
        ai_functions = ["AI.IF", "AI.GENERATE"]
    elif any(k in q_lower for k in ["sentiment", "satisfaction", "verbal", "feedback", "praise", "complaint", "driver"]):
        sql = f"""
            WITH TurnCorpus AS (
              SELECT STRING_AGG(CONCAT(customer_name, " (", CAST(rating AS STRING), "): ", description), "\\n" LIMIT 10) as corpus
              FROM `{project_id}.demo.customer_ratings`
            )
            SELECT
              res.overall_sentiment,
              res.key_drivers,
              res.sentiment_scores
            FROM TurnCorpus t,
            UNNEST([AI.GENERATE(
              CONCAT("Perform customer sentiment driver analysis on these reviews:\\n", t.corpus),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "overall_sentiment STRING, key_drivers ARRAY<STRING>, sentiment_scores ARRAY<STRUCT<category STRING, score FLOAT64>>"
            )]) AS res
        """
        chart_type = "bar"
        chart_title = "Customer Sentiment Drivers (% Impact)"
        ai_functions = ["AI.GENERATE"]
    else:
        escaped_q = question.replace('"', '\\"').replace("'", "\\'")
        sql = f"""
            WITH GeneralAnalysis AS (
              SELECT
                ROUND(AVG(rating), 2) as avg_rating,
                COUNT(*) as total_ratings,
                STRING_AGG(CONCAT(customer_name, " (", CAST(rating AS STRING), "): ", description), "\\n" LIMIT 8) as samples
              FROM `{project_id}.demo.customer_ratings`
            )
            SELECT
              g.avg_rating,
              g.total_ratings,
              res.insights
            FROM GeneralAnalysis g,
            UNNEST([AI.GENERATE(
              CONCAT("Answer this user question: '{escaped_q}'. Customer reviews sample:\\n", g.samples),
              connection_id => "us.gemini",
              endpoint => "gemini-3.8-flash",
              output_schema => "insights ARRAY<STRING>"
            )]) AS res
        """
        chart_type = "doughnut"
        chart_title = "Ratings & Sentiment Overview"
        ai_functions = ["AI.GENERATE"]

    # Step 3: Execute the generated SQL query in BigQuery
    duration_ms = 0
    rows: List[Dict[str, Any]] = []
    bq_error: Optional[Exception] = None
    try:
        client = bigquery.Client(project=project_id)
        job = client.query(sql, location=BQ_LOCATION)
        rows = [dict(row) for row in job.result(timeout=45)]
        duration_ms = max(1, int((time.time() - t0) * 1000))
    except Exception as e:
        bq_error = e
        logger.error(f"BigQuery AI dynamic chart query execution failed: {e}", exc_info=True)
        duration_ms = max(1, int((time.time() - t0) * 1000))

    if bq_error is not None:
        friendly_msg = _format_user_friendly_error("run your customer analysis query", bq_error)
        query_record = {
            "id": f"dynamic_query_{int(time.time())}",
            "stage": "Dynamic Customer Analysis Query",
            "stage_key": "customer_analysis_dynamic",
            "title": "Natural Language Query Execution via BigQuery AI Functions",
            "description": f"Executed BigQuery AI pushdown query for: '{question}'",
            "sql": sql.strip(),
            "status": "FAILED",
            "error": friendly_msg,
            "duration_ms": duration_ms,
            "tables_referenced": tables_referenced,
            "ai_functions": ai_functions,
            "row_count": 0,
        }
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "question": question,
            "answer_summary": friendly_msg,
            "a2ui_payload": _build_error_a2ui_payload(
                "customer-analysis-dynamic", question, friendly_msg
            ),
            "query_record": query_record,
        }

    # Step 4: Handle time-series results
    if is_time_series:
        if not rows:
            # Empty state per design interview decision
            empty_summary = (
                f"No customer interaction records were found in BigQuery table ({project_id}.demo.customer_ratings). "
                "Run customer simulations in the Customer Service Agent tab (Tab 1) to generate live dialogue sessions and post-conversation ratings, "
                "then re-submit this inquiry to view customer satisfaction and sentiment trends over time."
            )
            metric_1 = {"label": "Recorded Interactions", "value": "0 Records", "subtext": "demo.customer_ratings is empty"}
            metric_2 = {"label": "Data Status", "value": "Awaiting Simulation", "subtext": "Run Tab 1 customer sessions"}
            metric_3 = {"label": "Pushdown Engine", "value": "AI.CLASSIFY Ready", "subtext": "BigQuery us.gemini connection"}

            components = [
                {
                    "id": "result-card",
                    "type": "a2ui.Card",
                    "props": {
                        "title": f"Auditor Analysis: {question}"
                    },
                    "children": ["narrative-text", "metrics-row"]
                },
                {
                    "id": "narrative-text",
                    "type": "a2ui.Text",
                    "props": {
                        "content": empty_summary,
                        "variant": "lead"
                    }
                },
                {
                    "id": "metrics-row",
                    "type": "a2ui.Row",
                    "children": ["metric-1", "metric-2", "metric-3"]
                },
                {
                    "id": "metric-1",
                    "type": "a2ui.Metric",
                    "props": metric_1
                },
                {
                    "id": "metric-2",
                    "type": "a2ui.Metric",
                    "props": metric_2
                },
                {
                    "id": "metric-3",
                    "type": "a2ui.Metric",
                    "props": metric_3
                }
            ]

            a2ui_payload = [
                {"type": "createSurface", "surfaceId": "customer-analysis-dynamic", "catalogId": "basic-catalog-v0.9.1"},
                {"type": "updateComponents", "surfaceId": "customer-analysis-dynamic", "components": components},
                {"type": "updateDataModel", "surfaceId": "customer-analysis-dynamic", "data": {"question": question, "summary": empty_summary, "metrics": [metric_1, metric_2, metric_3]}}
            ]

            query_record = {
                "id": f"dynamic_query_{int(time.time())}",
                "stage": "Dynamic Customer Analysis Query",
                "stage_key": "customer_analysis_dynamic",
                "title": f"Time-Series Pushdown via BigQuery {ai_functions[0] if ai_functions else 'AI.CLASSIFY'}",
                "description": f"Executed BigQuery AI pushdown query for: '{question}'",
                "sql": sql.strip(),
                "status": "SUCCESS",
                "duration_ms": duration_ms,
                "tables_referenced": tables_referenced,
                "ai_functions": ai_functions,
                "row_count": 0,
            }

            return {
                "status": "SUCCESS",
                "question": question,
                "answer_summary": empty_summary,
                "a2ui_payload": a2ui_payload,
                "query_record": query_record,
            }

        # Determine sentiment focus from question and dynamic gen
        q_words = set(re.findall(r"\b[a-zA-Z]+\b", q_lower))
        has_positive = bool({"positive", "favorable", "praise", "positives"}.intersection(q_words)) or "positive feedback" in q_lower or "positive sentiment" in q_lower
        has_negative = bool({"negative", "unfavorable", "complaint", "complaints", "negatives", "detractor", "detractors"}.intersection(q_words)) or "negative feedback" in q_lower or "negative sentiment" in q_lower
        has_neutral = bool({"neutral", "neutrals"}.intersection(q_words)) or "neutral feedback" in q_lower or "neutral sentiment" in q_lower

        if has_positive and not has_negative and not has_neutral:
            sentiment_target = "positive"
        elif has_negative and not has_positive and not has_neutral:
            sentiment_target = "negative"
        elif has_neutral and not has_positive and not has_negative:
            sentiment_target = "neutral"
        elif dynamic_gen and dynamic_gen.get("target_sentiment") in ["positive", "negative", "neutral", "all"]:
            sentiment_target = dynamic_gen["target_sentiment"]
        else:
            sentiment_target = "all"

        # Format time-series rows
        labels: List[str] = []
        pos_pcts: List[float] = []
        neu_pcts: List[float] = []
        neg_pcts: List[float] = []
        table_rows: List[List[Any]] = []
        total_volume = 0
        total_pos = 0
        total_neu = 0
        total_neg = 0
        total_rating_weighted = 0.0

        for r in rows:
            tb = r.get("time_bucket")
            if isinstance(tb, (datetime.datetime, datetime.date)):
                label_str = tb.strftime("%Y-%m-%d %H:%M") if time_bucket == "HOUR" else tb.strftime("%Y-%m-%d")
            else:
                label_str = str(tb) if tb is not None else "N/A"
            labels.append(label_str)

            cnt = int(r.get("total_interactions") or 0)
            p_cnt = int(r.get("positive_count") or 0)
            n_cnt = int(r.get("neutral_count") or 0)
            ng_cnt = int(r.get("negative_count") or 0)
            p_pct = float(r.get("positive_pct") or 0.0)
            neu_pct = float(r.get("neutral_pct") or 0.0)
            ng_pct = float(r.get("negative_pct") or 0.0)
            csat = float(r.get("avg_csat") or 0.0)

            pos_pcts.append(p_pct)
            neu_pcts.append(neu_pct)
            neg_pcts.append(ng_pct)
            total_volume += cnt
            total_pos += p_cnt
            total_neu += n_cnt
            total_neg += ng_cnt
            total_rating_weighted += csat * cnt

            table_rows.append([
                label_str,
                f"{cnt} cases",
                f"{p_pct}%",
                f"{neu_pct}%",
                f"{ng_pct}%",
                f"{csat:.2f} / 5.0"
            ])

        overall_pos_pct = round(100.0 * total_pos / max(1, total_volume), 1)
        overall_neu_pct = round(100.0 * total_neu / max(1, total_volume), 1)
        overall_neg_pct = round(100.0 * total_neg / max(1, total_volume), 1)
        avg_csat_overall = round(total_rating_weighted / max(1, total_volume), 2)
        grain_label = "hourly" if time_bucket == "HOUR" else "daily"

        pos_dataset = {
            "label": "Positive Sentiment (%)",
            "data": pos_pcts,
            "borderColor": "#10b981",
            "backgroundColor": "rgba(16, 185, 129, 0.15)",
            "borderWidth": 2.5,
            "tension": 0.3,
            "fill": False
        }
        neu_dataset = {
            "label": "Neutral Sentiment (%)",
            "data": neu_pcts,
            "borderColor": "#f59e0b",
            "backgroundColor": "rgba(245, 158, 11, 0.15)",
            "borderWidth": 2.5,
            "tension": 0.3,
            "fill": False
        }
        neg_dataset = {
            "label": "Negative Sentiment (%)",
            "data": neg_pcts,
            "borderColor": "#f43f5e",
            "backgroundColor": "rgba(244, 63, 94, 0.15)",
            "borderWidth": 2.5,
            "tension": 0.3,
            "fill": False
        }

        if sentiment_target == "positive":
            chart_datasets = [pos_dataset]
            if len(pos_pcts) >= 2:
                diff = pos_pcts[-1] - pos_pcts[0]
                sign = "+" if diff >= 0 else ""
                trend_text = f"{sign}{diff:.1f}% period change"
            else:
                trend_text = "Baseline period"

            metric_1 = {
                "label": "Overall Positive Sentiment",
                "value": f"{overall_pos_pct}%",
                "subtext": trend_text
            }
            chart_title = f"Positive Customer Feedback Percentage Over Time ({grain_label})"
            summary_text = (
                f"BigQuery AI pushdown assigned sentiment to each interaction using AI.CLASSIFY across {total_volume} "
                f"customer interaction records, aggregating positive feedback percentages by {grain_label}. "
                f"Overall positive customer feedback is {overall_pos_pct}% (avg CSAT: {avg_csat_overall}/5.0) with a {trend_text.lower()}."
            )
        elif sentiment_target == "negative":
            chart_datasets = [neg_dataset]
            if len(neg_pcts) >= 2:
                diff = neg_pcts[-1] - neg_pcts[0]
                sign = "+" if diff >= 0 else ""
                trend_text = f"{sign}{diff:.1f}% period change"
            else:
                trend_text = "Baseline period"

            metric_1 = {
                "label": "Overall Negative Sentiment",
                "value": f"{overall_neg_pct}%",
                "subtext": trend_text
            }
            chart_title = f"Negative Customer Feedback Percentage Over Time ({grain_label})"
            summary_text = (
                f"BigQuery AI pushdown assigned sentiment to each interaction using AI.CLASSIFY across {total_volume} "
                f"customer interaction records, aggregating negative feedback percentages by {grain_label}. "
                f"Overall negative customer feedback is {overall_neg_pct}% (avg CSAT: {avg_csat_overall}/5.0) with a {trend_text.lower()}."
            )
        elif sentiment_target == "neutral":
            chart_datasets = [neu_dataset]
            if len(neu_pcts) >= 2:
                diff = neu_pcts[-1] - neu_pcts[0]
                sign = "+" if diff >= 0 else ""
                trend_text = f"{sign}{diff:.1f}% period change"
            else:
                trend_text = "Baseline period"

            metric_1 = {
                "label": "Overall Neutral Sentiment",
                "value": f"{overall_neu_pct}%",
                "subtext": trend_text
            }
            chart_title = f"Neutral Customer Feedback Percentage Over Time ({grain_label})"
            summary_text = (
                f"BigQuery AI pushdown assigned sentiment to each interaction using AI.CLASSIFY across {total_volume} "
                f"customer interaction records, aggregating neutral feedback percentages by {grain_label}. "
                f"Overall neutral customer feedback is {overall_neu_pct}% (avg CSAT: {avg_csat_overall}/5.0) with a {trend_text.lower()}."
            )
        else:
            chart_datasets = [pos_dataset, neu_dataset, neg_dataset]
            if len(pos_pcts) >= 2:
                diff = pos_pcts[-1] - pos_pcts[0]
                sign = "+" if diff >= 0 else ""
                trend_text = f"{sign}{diff:.1f}% positive period change"
            else:
                trend_text = "Baseline period"

            metric_1 = {
                "label": "Overall Positive Sentiment",
                "value": f"{overall_pos_pct}%",
                "subtext": trend_text
            }
            chart_title = f"Customer Sentiment Trends Over Time ({grain_label})"
            summary_text = (
                f"BigQuery AI pushdown assigned sentiment to each interaction using AI.CLASSIFY across {total_volume} "
                f"customer interaction records, aggregating sentiment percentages by {grain_label}. "
                f"Overall positive sentiment is {overall_pos_pct}%, neutral is {overall_neu_pct}%, and negative is {overall_neg_pct}% (avg CSAT: {avg_csat_overall}/5.0)."
            )

        metric_2 = {
            "label": "Average CSAT Rating",
            "value": f"{avg_csat_overall} / 5.0",
            "subtext": f"{total_volume} total interactions analyzed"
        }

        metric_3 = {
            "label": "Pushdown AI Engine",
            "value": "AI.CLASSIFY",
            "subtext": f"Granularity: {grain_label} time buckets"
        }

        components = [
            {
                "id": "result-card",
                "type": "a2ui.Card",
                "props": {
                    "title": f"Auditor Analysis: {question}"
                },
                "children": ["narrative-text", "metrics-row", "chart-box", "details-table"]
            },
            {
                "id": "narrative-text",
                "type": "a2ui.Text",
                "props": {
                    "content": summary_text,
                    "variant": "body"
                }
            },
            {
                "id": "metrics-row",
                "type": "a2ui.Row",
                "children": ["metric-1", "metric-2", "metric-3"]
            },
            {
                "id": "metric-1",
                "type": "a2ui.Metric",
                "props": metric_1
            },
            {
                "id": "metric-2",
                "type": "a2ui.Metric",
                "props": metric_2
            },
            {
                "id": "metric-3",
                "type": "a2ui.Metric",
                "props": metric_3
            },
            {
                "id": "chart-box",
                "type": "a2ui.Chart",
                "props": {
                    "chartType": "line",
                    "title": chart_title,
                    "labels": labels,
                    "datasets": chart_datasets
                }
            },
            {
                "id": "details-table",
                "type": "a2ui.Table",
                "props": {
                    "title": f"Time-Series Sentiment & CSAT Breakdown ({grain_label})",
                    "headers": ["Time Window", "Total Interactions", "Positive %", "Neutral %", "Negative %", "Avg CSAT"],
                    "rows": table_rows
                }
            }
        ]

        a2ui_payload = [
            {"type": "createSurface", "surfaceId": "customer-analysis-dynamic", "catalogId": "basic-catalog-v0.9.1"},
            {"type": "updateComponents", "surfaceId": "customer-analysis-dynamic", "components": components},
            {"type": "updateDataModel", "surfaceId": "customer-analysis-dynamic", "data": {
                "question": question,
                "summary": summary_text,
                "metrics": [metric_1, metric_2, metric_3],
                "chart": {"type": "line", "title": chart_title, "labels": labels, "datasets": chart_datasets},
                "table": {"headers": ["Time Window", "Total Interactions", "Positive %", "Neutral %", "Negative %", "Avg CSAT"], "rows": table_rows}
            }}
        ]

        query_record = {
            "id": f"dynamic_query_{int(time.time())}",
            "stage": "Dynamic Customer Analysis Query",
            "stage_key": "customer_analysis_dynamic",
            "title": f"Time-Series Pushdown via BigQuery AI.CLASSIFY ({grain_label})",
            "description": f"Executed BigQuery AI pushdown query for: '{question}'",
            "sql": sql.strip(),
            "status": "SUCCESS",
            "duration_ms": duration_ms,
            "tables_referenced": tables_referenced,
            "ai_functions": ai_functions,
            "row_count": len(table_rows),
        }

        return {
            "status": "SUCCESS",
            "question": question,
            "answer_summary": summary_text,
            "a2ui_payload": a2ui_payload,
            "query_record": query_record,
        }

    # Step 5: Handle dynamic multi-row BigQuery results for non-timeseries chart queries if available
    dynamic_mapped = False
    if rows and len(rows) >= 2 and isinstance(rows[0], dict):
        keys = list(rows[0].keys())
        num_key = None
        label_key = keys[0]
        for k in keys[1:]:
            val = rows[0].get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                num_key = k
                break
        if num_key is not None:
            chart_labels = [str(r.get(label_key, "N/A")) for r in rows[:10]]
            chart_values = [float(r.get(num_key) or 0) for r in rows[:10]]
            table_headers = [k.replace("_", " ").title() for k in keys]
            table_rows = [[str(r.get(k, "")) for k in keys] for r in rows[:15]]
            top_label = chart_labels[0] if chart_labels else "N/A"
            top_val = chart_values[0] if chart_values else 0
            total_val = sum(chart_values)
            metric_1 = {"label": "Categories Analyzed", "value": f"{len(rows)} Groups", "subtext": f"Grouped by {label_key}"}
            metric_2 = {"label": f"Top {label_key.replace('_', ' ').title()}", "value": str(top_label)[:24], "subtext": f"{num_key}: {top_val:g}"}
            metric_3 = {"label": f"Total {num_key.replace('_', ' ').title()}", "value": f"{total_val:g}", "subtext": "Live BigQuery aggregation"}
            summary_text = (
                f"BigQuery analysis for '{question}' returned {len(rows)} groups. "
                f"The leading category is '{top_label}' ({num_key}: {top_val:g} out of {total_val:g} total)."
            )
            dynamic_mapped = True

    # Step 6: Handle single-row AI.GENERATE results or genuine empty results (never fabricate mock data)
    if not dynamic_mapped:
        if rows and isinstance(rows[0], dict):
            row0 = rows[0]
            chart_labels = []
            chart_values = []
            table_headers = []
            table_rows = []

            if isinstance(row0.get("top_defect_products"), list) and row0["top_defect_products"]:
                table_headers = ["Product", "Defect Count", "Primary Issue"]
                for item in row0["top_defect_products"][:10]:
                    if isinstance(item, dict):
                        prod = str(item.get("product") or "Unknown")
                        cnt = float(item.get("defect_count") or 0)
                        issue = str(item.get("issue") or "")
                        chart_labels.append(prod)
                        chart_values.append(cnt)
                        table_rows.append([prod, f"{cnt:g}", issue])
                total_cases = row0.get("total_defect_cases", sum(chart_values))
                avg_csat = row0.get("defect_avg_csat")
                metric_1 = {"label": "Defect Cases", "value": str(total_cases), "subtext": "From BigQuery customer_ratings"}
                metric_2 = {"label": "Avg Defect CSAT", "value": f"{avg_csat} / 5.0" if avg_csat is not None else "N/A", "subtext": "Defect-related reviews"}
                metric_3 = {"label": "Products Flagged", "value": str(len(chart_labels)), "subtext": "BigQuery AI.GENERATE"}
                summary_text = f"BigQuery AI analysis identified {total_cases} defect-related review(s) across {len(chart_labels)} product(s)."
            elif isinstance(row0.get("return_reasons"), list) and row0["return_reasons"]:
                table_headers = ["Return Reason", "Volume"]
                for item in row0["return_reasons"][:10]:
                    if isinstance(item, dict):
                        reason = str(item.get("reason") or "Other")
                        vol = float(item.get("volume") or 0)
                        chart_labels.append(reason)
                        chart_values.append(vol)
                        table_rows.append([reason, f"{vol:g}"])
                total_cases = row0.get("return_friction_cases", sum(chart_values))
                avg_csat = row0.get("return_avg_csat")
                metric_1 = {"label": "Return Friction Cases", "value": str(total_cases), "subtext": "From BigQuery customer_ratings"}
                metric_2 = {"label": "Avg Return CSAT", "value": f"{avg_csat} / 5.0" if avg_csat is not None else "N/A", "subtext": "Return-related reviews"}
                metric_3 = {"label": "Reasons Identified", "value": str(len(chart_labels)), "subtext": "BigQuery AI.GENERATE"}
                summary_text = f"BigQuery AI analysis identified {total_cases} return-related review(s) across {len(chart_labels)} reason category(ies)."
            elif isinstance(row0.get("sentiment_scores"), list) and row0["sentiment_scores"]:
                table_headers = ["Sentiment Category", "Score"]
                for item in row0["sentiment_scores"][:10]:
                    if isinstance(item, dict):
                        cat = str(item.get("category") or "Other")
                        sc = float(item.get("score") or 0)
                        chart_labels.append(cat)
                        chart_values.append(sc)
                        table_rows.append([cat, f"{sc:g}"])
                overall = str(row0.get("overall_sentiment") or "N/A")
                drivers = row0.get("key_drivers") or []
                metric_1 = {"label": "Overall Sentiment", "value": overall, "subtext": "BigQuery AI.GENERATE"}
                metric_2 = {"label": "Key Drivers", "value": str(len(drivers)), "subtext": "Extracted from reviews"}
                metric_3 = {"label": "Categories Scored", "value": str(len(chart_labels)), "subtext": "Live BigQuery data"}
                summary_text = f"BigQuery sentiment analysis returned overall sentiment '{overall}' across {len(chart_labels)} scored category(ies)."
            else:
                table_headers = ["Metric", "Value"]
                for k, v in row0.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        chart_labels.append(k.replace("_", " ").title())
                        chart_values.append(float(v))
                    table_rows.append([k.replace("_", " ").title(), json.dumps(v, default=str) if isinstance(v, (list, dict)) else str(v)])
                insights = row0.get("insights") if isinstance(row0.get("insights"), list) else []
                metric_1 = {"label": "Records Returned", "value": str(len(rows)), "subtext": "Live BigQuery result"}
                metric_2 = {"label": "Fields Analyzed", "value": str(len(row0)), "subtext": "BigQuery AI pushdown"}
                metric_3 = {"label": "Insights Extracted", "value": str(len(insights)), "subtext": "AI.GENERATE"}
                summary_text = (
                    " ".join(str(i) for i in insights[:3])
                    if insights
                    else f"BigQuery analysis for '{question}' returned {len(rows)} result record(s)."
                )
        else:
            empty_summary = (
                f"No matching records were found in BigQuery for '{question}'. "
                "Run customer sessions to populate live telemetry and feedback data, then try your query again."
            )
            metric_1 = {"label": "Matching Records", "value": "0", "subtext": "No rows returned"}
            metric_2 = {"label": "Data Status", "value": "No Data Yet", "subtext": "Query succeeded with 0 rows"}
            metric_3 = {"label": "Data Source", "value": "BigQuery", "subtext": "Live query"}
            empty_components = [
                {
                    "id": "result-card",
                    "type": "a2ui.Card",
                    "props": {"title": f"Auditor Analysis: {question}"},
                    "children": ["narrative-text", "metrics-row"],
                },
                {
                    "id": "narrative-text",
                    "type": "a2ui.Text",
                    "props": {"content": empty_summary, "variant": "lead"},
                },
                {
                    "id": "metrics-row",
                    "type": "a2ui.Row",
                    "children": ["metric-1", "metric-2", "metric-3"],
                },
                {"id": "metric-1", "type": "a2ui.Metric", "props": metric_1},
                {"id": "metric-2", "type": "a2ui.Metric", "props": metric_2},
                {"id": "metric-3", "type": "a2ui.Metric", "props": metric_3},
            ]
            empty_a2ui = [
                {"type": "createSurface", "surfaceId": "customer-analysis-dynamic", "catalogId": "basic-catalog-v0.9.1"},
                {"type": "updateComponents", "surfaceId": "customer-analysis-dynamic", "components": empty_components},
                {
                    "type": "updateDataModel",
                    "surfaceId": "customer-analysis-dynamic",
                    "data": {"question": question, "summary": empty_summary, "metrics": [metric_1, metric_2, metric_3]},
                },
            ]
            empty_query_record = {
                "id": f"dynamic_query_{int(time.time())}",
                "stage": "Dynamic Customer Analysis Query",
                "stage_key": "customer_analysis_dynamic",
                "title": "Natural Language Query Execution via BigQuery AI Functions",
                "description": f"Executed BigQuery AI pushdown query for: '{question}'",
                "sql": sql.strip(),
                "status": "SUCCESS",
                "duration_ms": duration_ms,
                "tables_referenced": tables_referenced,
                "ai_functions": ai_functions,
                "row_count": 0,
            }
            return {
                "status": "SUCCESS",
                "question": question,
                "answer_summary": empty_summary,
                "a2ui_payload": empty_a2ui,
                "query_record": empty_query_record,
            }

    components = [
        {
            "id": "result-card",
            "type": "a2ui.Card",
            "props": {
                "title": f"Auditor Analysis: {question}"
            },
            "children": ["narrative-text", "metrics-row", "chart-box", "details-table"]
        },
        {
            "id": "narrative-text",
            "type": "a2ui.Text",
            "props": {
                "content": summary_text,
                "variant": "body"
            }
        },
        {
            "id": "metrics-row",
            "type": "a2ui.Row",
            "children": ["metric-1", "metric-2", "metric-3"]
        },
        {
            "id": "metric-1",
            "type": "a2ui.Metric",
            "props": metric_1
        },
        {
            "id": "metric-2",
            "type": "a2ui.Metric",
            "props": metric_2
        },
        {
            "id": "metric-3",
            "type": "a2ui.Metric",
            "props": metric_3
        },
        {
            "id": "chart-box",
            "type": "a2ui.Chart",
            "props": {
                "chartType": chart_type,
                "title": chart_title,
                "labels": chart_labels,
                "datasets": [
                    {
                        "label": "Metric",
                        "data": chart_values,
                        "backgroundColor": [
                            "rgba(59, 130, 246, 0.7)",
                            "rgba(16, 185, 129, 0.7)",
                            "rgba(245, 158, 11, 0.7)",
                            "rgba(139, 92, 246, 0.7)",
                            "rgba(244, 63, 94, 0.7)"
                        ]
                    }
                ]
            }
        },
        {
            "id": "details-table",
            "type": "a2ui.Table",
            "props": {
                "title": "Correlated Findings & Operational Details",
                "headers": table_headers,
                "rows": table_rows
            }
        }
    ]

    a2ui_payload = [
        {
            "type": "createSurface",
            "surfaceId": "customer-analysis-dynamic",
            "catalogId": "basic-catalog-v0.9.1"
        },
        {
            "type": "updateComponents",
            "surfaceId": "customer-analysis-dynamic",
            "components": components
        },
        {
            "type": "updateDataModel",
            "surfaceId": "customer-analysis-dynamic",
            "data": {
                "question": question,
                "summary": summary_text,
                "metrics": [metric_1, metric_2, metric_3],
                "chart": {"type": chart_type, "title": chart_title, "labels": chart_labels, "values": chart_values},
                "table": {"headers": table_headers, "rows": table_rows}
            }
        }
    ]

    query_record = {
        "id": f"dynamic_query_{int(time.time())}",
        "stage": "Dynamic Customer Analysis Query",
        "stage_key": "customer_analysis_dynamic",
        "title": "Natural Language Query Execution via BigQuery AI Functions",
        "description": f"Executed BigQuery AI pushdown query for: '{question}'",
        "sql": sql.strip(),
        "status": "SUCCESS",
        "duration_ms": duration_ms,
        "tables_referenced": tables_referenced,
        "ai_functions": ai_functions,
        "row_count": len(table_rows),
    }

    return {
        "status": "SUCCESS",
        "question": question,
        "answer_summary": summary_text,
        "a2ui_payload": a2ui_payload,
        "query_record": query_record,
    }


def process_customer_analysis_query(
    question: str,
    project_id: str = PROJECT_ID,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Processes natural language questions from the Customer Analysis workspace.

    Splits requests into distinct functionalities depending on input and conversation context:
    1. 'chart_and_sql': Quantitative inquiries satisfied by executing a BigQuery SQL query
       and rendering interactive A2UI charts, metrics, and details table.
    2. 'conversational_verbal': Open-ended, evaluative, strategic, or advisory inquiries that push AI
       reasoning down directly to BigQuery (AI.GENERATE over relevant agent_telemetry views and/or
       demo.customer_ratings) and return a question-driven verbal analysis without forced categories.
    3. 'dual': Hybrid requests that render both the interactive A2UI chart/metrics AND the
       question-driven verbal analysis in the same turn.
    """
    logger.info(f"Processing customer analysis query with dual routing: {question}")
    routing = route_analysis_intent(question, conversation_history=conversation_history, project_id=project_id)
    intent = routing.get("intent", "conversational_verbal")
    resolved_query = routing.get("resolved_query") or question
    logger.info(f"Routed intent: {intent} (resolved query: '{resolved_query}')")

    if intent == "conversational_verbal":
        return process_conversational_audit_query(
            question=question,
            resolved_query=resolved_query,
            conversation_history=conversation_history,
            project_id=project_id,
        )

    if intent == "dual":
        chart_res = _process_chart_analysis_query(resolved_query, project_id=project_id)
        conv_res = process_conversational_audit_query(
            question=question,
            resolved_query=resolved_query,
            conversation_history=conversation_history,
            project_id=project_id,
        )
        chart_failed = chart_res.get("status") == "ERROR"
        conv_failed = conv_res.get("status") == "ERROR"
        if chart_failed and conv_failed:
            dual_status = "ERROR"
        elif chart_failed or conv_failed:
            dual_status = "PARTIAL_ERROR"
        else:
            dual_status = "SUCCESS"

        dual_result: Dict[str, Any] = {
            "status": dual_status,
            "response_type": "error" if dual_status == "ERROR" else "dual",
            "intent": "dual",
            "question": question,
            "resolved_query": resolved_query,
            "verbal_response": conv_res["verbal_response"],
            "answer_summary": conv_res["answer_summary"],
            "a2ui_payload": chart_res["a2ui_payload"],
            "query_record": conv_res["query_record"],
            "chart_query_record": chart_res["query_record"],
            "suggestions": conv_res.get("suggestions", []),
        }
        if chart_failed or conv_failed:
            errs = {}
            if chart_failed:
                errs["chart"] = chart_res.get("error", "Chart query failed.")
            if conv_failed:
                errs["conversational"] = conv_res.get("error", "Conversational audit query failed.")
            combined_err = " ".join(dict.fromkeys(errs.values()))
            dual_result["errors"] = errs
            dual_result["error"] = combined_err
            dual_result["user_message"] = combined_err
        return dual_result

    # Default: chart_and_sql
    chart_res = _process_chart_analysis_query(resolved_query, project_id=project_id)
    chart_res["response_type"] = "chart_and_sql"
    chart_res["intent"] = "chart_and_sql"
    chart_res["verbal_response"] = chart_res.get("answer_summary", "")
    chart_res["suggestions"] = [
        "🎯 What is the quality of the decisions that the customer support agent takes? What can be done better?",
        "🔍 Which sessions show discrepancies between tool outputs and agent decisions?",
        "📊 What are the most common customer intents in the telemetry logs?",
    ]
    return chart_res


def get_analytics_summary(project_id: str = PROJECT_ID) -> Dict[str, Any]:
    """Queries BigQuery for top-level KPIs for the Analytics dashboard.

    Never hides BigQuery failures behind mocked KPI numbers; surfaces structured
    user-friendly errors when queries fail.
    """
    resolved_project = project_id or PROJECT_ID
    total_sessions: Optional[int] = 0
    avg_rating: Optional[float] = None
    avg_latency: Optional[float] = None
    query_errors: Dict[str, str] = {}

    try:
        client = bigquery.Client(project=resolved_project)
        job_config = bigquery.QueryJobConfig(use_query_cache=False)

        try:
            q = f"""
                SELECT COUNT(*) as total, AVG(rating) as avg_score
                FROM `{resolved_project}.demo.customer_ratings`
            """
            rows = list(client.query(q, job_config=job_config, location=BQ_LOCATION).result())
            if rows and rows[0]["total"] is not None:
                total_sessions = int(rows[0]["total"])
                if rows[0]["avg_score"] is not None:
                    avg_rating = round(float(rows[0]["avg_score"]), 1)
        except Exception as e:
            logger.error(f"BigQuery summary ratings query failed: {e}", exc_info=True)
            total_sessions = None
            query_errors["customer_ratings"] = _format_user_friendly_error("load customer rating summary", e)

        # Query BigQuery telemetry for average latency
        try:
            q_lat = f"""
                SELECT AVG(total_ms)/1000.0 as avg_lat
                FROM `{resolved_project}.agent_telemetry.v_llm_response`
                WHERE total_ms IS NOT NULL
            """
            lat_rows = list(client.query(q_lat, job_config=job_config, location=BQ_LOCATION).result())
            if lat_rows and lat_rows[0]["avg_lat"] is not None:
                avg_latency = round(float(lat_rows[0]["avg_lat"]), 1)
        except Exception as e:
            logger.error(f"BigQuery telemetry latency query failed: {e}", exc_info=True)
            query_errors["telemetry_latency"] = _format_user_friendly_error("load response latency metrics", e)
    except Exception as e:
        logger.error(f"BigQuery analytics summary client error: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("load analytics summary metrics", e)
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "total_sessions": None,
            "avg_rating": None,
            "avg_latency_s": None,
            "token_savings_percent": None,
        }

    result: Dict[str, Any] = {
        "status": "ERROR" if len(query_errors) == 2 else ("PARTIAL_ERROR" if query_errors else "SUCCESS"),
        "total_sessions": total_sessions,
        "avg_rating": avg_rating,
        "avg_latency_s": avg_latency,
        "token_savings_percent": None,
    }
    if query_errors:
        combined_err = " ".join(dict.fromkeys(query_errors.values()))
        result["errors"] = query_errors
        result["error"] = combined_err
        result["user_message"] = combined_err
    return result


def get_analytics_charts(project_id: str = PROJECT_ID) -> Dict[str, Any]:
    """Queries BigQuery for chart datasets for the Analytics dashboard.

    Never hides BigQuery failures behind mocked chart datasets; returns empty/zero
    series for genuinely empty tables and surfaces structured user-friendly errors on failure.
    """
    resolved_project = project_id or PROJECT_ID
    ratings_dist = [0, 0, 0, 0, 0]
    tools_breakdown = [0, 0, 0, 0, 0]
    latency_labels: List[str] = []
    latency_avg: List[float] = []
    latency_p95: List[float] = []
    tokens_time_labels: List[str] = []
    tokens_time_input: List[int] = []
    tokens_time_output: List[int] = []
    tokens_time_total: List[int] = []
    tokens_labels: List[str] = []
    tokens_input: List[int] = []
    tokens_output: List[int] = []
    chart_errors: Dict[str, str] = {}

    try:
        client = bigquery.Client(project=resolved_project)
        job_config = bigquery.QueryJobConfig(use_query_cache=False)

        # 1. Customer ratings distribution
        try:
            q = f"""
                SELECT rating, COUNT(*) as cnt
                FROM `{resolved_project}.demo.customer_ratings`
                GROUP BY rating
                ORDER BY rating ASC
            """
            counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
            for row in client.query(q, job_config=job_config, location=BQ_LOCATION).result():
                if row["rating"] is None:
                    continue
                r = int(row["rating"])
                if 1 <= r <= 5:
                    counts[r] = int(row["cnt"])
            ratings_dist = [counts[1], counts[2], counts[3], counts[4], counts[5]]
        except Exception as e:
            logger.error(f"BigQuery ratings chart query failed: {e}", exc_info=True)
            chart_errors["ratings_dist"] = _format_user_friendly_error("load ratings distribution chart", e)

        # 2. Tools breakdown from agent_telemetry.v_tool_completed
        tool_keys = [
            "check_order_status",
            "search_product_catalog",
            "lookup_warranty_policy",
            "initiate_return",
            "lookup_billing_and_refund_status",
        ]
        tool_counts = {k: 0 for k in tool_keys}
        try:
            q_tools = f"""
                SELECT tool_name, COUNT(*) as cnt
                FROM `{resolved_project}.agent_telemetry.v_tool_completed`
                GROUP BY tool_name
            """
            for row in client.query(q_tools, job_config=job_config, location=BQ_LOCATION).result():
                tname = row["tool_name"]
                if tname in tool_counts:
                    tool_counts[tname] = int(row["cnt"])
            tools_breakdown = [tool_counts[k] for k in tool_keys]
        except Exception as e:
            logger.error(f"BigQuery tools breakdown chart query failed: {e}", exc_info=True)
            chart_errors["tools_breakdown"] = _format_user_friendly_error("load tool usage breakdown chart", e)

        # 3. Latency timeline from agent_telemetry.v_llm_response
        try:
            q_latency = f"""
                SELECT
                    bucket_time,
                    FORMAT_TIMESTAMP('%H:%M', bucket_time) as time_label_hm,
                    FORMAT_TIMESTAMP('%m/%d %H:%M', bucket_time) as time_label_full,
                    avg_s,
                    p95_s
                FROM (
                    SELECT
                        TIMESTAMP_TRUNC(timestamp, MINUTE) as bucket_time,
                        ROUND(AVG(total_ms) / 1000.0, 2) as avg_s,
                        ROUND(APPROX_QUANTILES(total_ms / 1000.0, 100)[OFFSET(95)], 2) as p95_s
                    FROM `{resolved_project}.agent_telemetry.v_llm_response`
                    WHERE total_ms IS NOT NULL
                    GROUP BY bucket_time
                    ORDER BY bucket_time DESC
                    LIMIT 8
                )
                ORDER BY bucket_time ASC
            """
            lat_rows = list(client.query(q_latency, job_config=job_config, location=BQ_LOCATION).result())
            if lat_rows:
                has_multidays = len(set(r["bucket_time"].date() for r in lat_rows)) > 1
                latency_labels = [r["time_label_full" if has_multidays else "time_label_hm"] for r in lat_rows]
                latency_avg = [float(r["avg_s"]) for r in lat_rows]
                latency_p95 = [float(r["p95_s"]) for r in lat_rows]
        except Exception as e:
            logger.error(f"BigQuery latency timeline chart query failed: {e}", exc_info=True)
            chart_errors["latency_timeline"] = _format_user_friendly_error("load latency timeline chart", e)

        # 4. Token consumption over time timeline from agent_telemetry.v_llm_response
        try:
            q_tokens_time = f"""
                SELECT
                    bucket_time,
                    FORMAT_TIMESTAMP('%H:%M', bucket_time) as time_label_hm,
                    FORMAT_TIMESTAMP('%m/%d %H:%M', bucket_time) as time_label_full,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens
                FROM (
                    SELECT
                        TIMESTAMP_TRUNC(timestamp, MINUTE) as bucket_time,
                        CAST(SUM(usage_prompt_tokens) AS INT64) as prompt_tokens,
                        CAST(SUM(usage_completion_tokens) AS INT64) as completion_tokens,
                        CAST(SUM(COALESCE(usage_total_tokens, usage_prompt_tokens + usage_completion_tokens)) AS INT64) as total_tokens
                    FROM `{resolved_project}.agent_telemetry.v_llm_response`
                    WHERE usage_prompt_tokens IS NOT NULL AND usage_completion_tokens IS NOT NULL
                    GROUP BY bucket_time
                    ORDER BY bucket_time DESC
                    LIMIT 8
                )
                ORDER BY bucket_time ASC
            """
            token_time_rows = list(client.query(q_tokens_time, job_config=job_config, location=BQ_LOCATION).result())
            if token_time_rows:
                has_multidays = len(set(r["bucket_time"].date() for r in token_time_rows)) > 1
                tokens_time_labels = [r["time_label_full" if has_multidays else "time_label_hm"] for r in token_time_rows]
                tokens_time_input = [int(r["prompt_tokens"]) for r in token_time_rows]
                tokens_time_output = [int(r["completion_tokens"]) for r in token_time_rows]
                tokens_time_total = [int(r["total_tokens"]) for r in token_time_rows]
        except Exception as e:
            logger.error(f"BigQuery tokens timeline chart query failed: {e}", exc_info=True)
            chart_errors["tokens_timeline"] = _format_user_friendly_error("load token usage timeline chart", e)

        # 5. Token usage per turn from agent_telemetry.v_llm_response
        try:
            q_tokens_session = f"""
                WITH latest_session AS (
                    SELECT session_id
                    FROM `{resolved_project}.agent_telemetry.v_llm_response`
                    WHERE session_id IS NOT NULL
                    ORDER BY timestamp DESC
                    LIMIT 1
                )
                SELECT
                    usage_prompt_tokens,
                    usage_completion_tokens
                FROM `{resolved_project}.agent_telemetry.v_llm_response`
                WHERE session_id = (SELECT session_id FROM latest_session)
                  AND usage_prompt_tokens IS NOT NULL
                  AND usage_completion_tokens IS NOT NULL
                ORDER BY timestamp ASC
                LIMIT 8
            """
            token_rows = list(client.query(q_tokens_session, job_config=job_config, location=BQ_LOCATION).result())
            if not token_rows:
                q_tokens_fb = f"""
                    SELECT
                        usage_prompt_tokens,
                        usage_completion_tokens
                    FROM `{resolved_project}.agent_telemetry.v_llm_response`
                    WHERE usage_prompt_tokens IS NOT NULL AND usage_completion_tokens IS NOT NULL
                    ORDER BY timestamp DESC
                    LIMIT 6
                """
                token_rows = list(client.query(q_tokens_fb, job_config=job_config, location=BQ_LOCATION).result())
                if token_rows:
                    token_rows.reverse()

            if token_rows:
                tokens_labels = [f"Turn {i+1}" for i in range(len(token_rows))]
                tokens_input = [int(r["usage_prompt_tokens"]) for r in token_rows]
                tokens_output = [int(r["usage_completion_tokens"]) for r in token_rows]
        except Exception as e:
            logger.error(f"BigQuery tokens by turn chart query failed: {e}", exc_info=True)
            chart_errors["tokens_by_turn"] = _format_user_friendly_error("load token usage by turn chart", e)

    except Exception as e:
        logger.error(f"BigQuery analytics charts client error: {e}", exc_info=True)
        friendly_msg = _format_user_friendly_error("load analytics charts", e)
        empty_tokens = {"labels": [], "input_tokens": [], "output_tokens": [], "total_tokens": []}
        return {
            "status": "ERROR",
            "error": friendly_msg,
            "user_message": friendly_msg,
            "ratings_dist": [0, 0, 0, 0, 0],
            "latency_timeline": {"labels": [], "avg": [], "p95": []},
            "tokens_timeline": empty_tokens,
            "tokens_over_time": dict(empty_tokens),
            "tokens_by_turn": {"labels": [], "input_tokens": [], "output_tokens": []},
            "tools_breakdown": [0, 0, 0, 0, 0],
        }

    tokens_time_data = {
        "labels": tokens_time_labels,
        "input_tokens": tokens_time_input,
        "output_tokens": tokens_time_output,
        "total_tokens": tokens_time_total,
    }

    if len(chart_errors) == 5:
        overall_status = "ERROR"
    elif chart_errors:
        overall_status = "PARTIAL_ERROR"
    else:
        overall_status = "SUCCESS"

    result: Dict[str, Any] = {
        "status": overall_status,
        "ratings_dist": ratings_dist,
        "latency_timeline": {
            "labels": latency_labels,
            "avg": latency_avg,
            "p95": latency_p95,
        },
        "tokens_timeline": tokens_time_data,
        "tokens_over_time": dict(tokens_time_data),
        "tokens_by_turn": {
            "labels": tokens_labels,
            "input_tokens": tokens_input,
            "output_tokens": tokens_output,
        },
        "tools_breakdown": tools_breakdown,
    }
    if chart_errors:
        combined_err = " ".join(dict.fromkeys(chart_errors.values()))
        result["errors"] = chart_errors
        result["error"] = combined_err
        result["user_message"] = combined_err
    return result


# Assemble tools including BigQuery AI pushdown, on-the-fly SQL execution, and skill capabilities
_auditor_tools: list[Any] = [
    run_audit_pipeline,
    execute_bigquery_query,
    query_customer_analysis_static_bq,
    process_customer_analysis_query,
    get_analytics_summary,
    get_analytics_charts,
    get_default_audit_queries,
    get_bigquery_ai_skill_instructions,
    get_agent_analytics_plugin_skill_instructions,
]
_skill_toolset = get_skill_toolset()
if _skill_toolset is not None:
    _auditor_tools.append(_skill_toolset)

_DIRECT_TOOL_ROUTING_INSTRUCTION = (
    "\n\n## Direct Tool Invocation & Error Handling Policy\n"
    "When asked to run `get_analytics_summary`, `get_analytics_charts`, "
    "`get_default_audit_queries`, `query_customer_analysis_static_bq`, "
    "`process_customer_analysis_query`, or `run_audit_pipeline`, "
    "invoke that exact tool immediately without running unnecessary extra queries.\n"
    "NEVER hide tool errors behind mocked data, placeholder numbers, or fabricated activity. "
    "If any tool returns `status: \"ERROR\"` or `status: \"PARTIAL_ERROR\"`, clearly communicate "
    "the user-friendly error message to the user without inventing missing metrics, charts, or findings, "
    "and without exposing raw stack traces or internal jargon."
)

# ADK 2.0 Auditor Agent Definition
root_agent = Agent(
    name="auditor_agent",
    description="Multi-agent auditor analyzing telemetry, token efficiency, and authoring OKF rules.",
    model="gemini-3.8-flash",
    instruction=get_base_instructions() + _DIRECT_TOOL_ROUTING_INSTRUCTION,
    tools=_auditor_tools,
)

app = App(
    name="auditor_agent",
    root_agent=root_agent,
)


if __name__ == "__main__":
    print("Testing Auditor Agent locally...")
    result = run_audit_pipeline()
    print(json.dumps(result, indent=2))
