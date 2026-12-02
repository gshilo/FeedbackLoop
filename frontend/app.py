"""Flask backend for ApexHome & Electro Self-Improving Agent Demo.

Orchestrates live customer-support simulations over SSE and polling,
and delegates all conversation, auditing, customer analysis, and analytics
operations exclusively to the three deployed Vertex AI Agent Engine agents.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import random
import re
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, render_template, request

# Add parent directory to sys.path to enable local imports of agent modules
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("frontend_app")

app = Flask(__name__)

def _resolve_project_id() -> str:
    env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if env_proj:
        return env_proj.strip()
    try:
        import google.auth
        _, default_proj = google.auth.default()
        if default_proj:
            return default_proj
    except Exception:
        pass
    return ""


_GITHUB_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _normalize_optional_github_repo(raw: Optional[str]) -> str:
    """Normalizes 'owner/repo' or a GitHub SSH/HTTPS URL to 'owner/repo', or returns '' if unset/invalid."""
    value = (raw or "").strip()
    if not value:
        return ""
    cleaned = value.rstrip("/")
    ssh_match = re.match(r"^(?:ssh://)?git@github\.com[:/](.+)$", cleaned, flags=re.IGNORECASE)
    https_match = re.match(r"^https?://(?:www\.)?github\.com/(.+)$", cleaned, flags=re.IGNORECASE)
    if ssh_match:
        cleaned = ssh_match.group(1)
    elif https_match:
        cleaned = https_match.group(1)
    elif "://" in cleaned or "@" in cleaned:
        logger.warning(f"Ignoring invalid OKF_GITHUB_REPO value: {raw!r}")
        return ""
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
        logger.warning(f"Ignoring invalid OKF_GITHUB_REPO value: {raw!r}")
        return ""
    return f"{parts[0]}/{parts[1]}"


PROJECT_ID = _resolve_project_id()
GCP_REGION = os.environ.get("GCP_REGION", "us-central1").strip()
CUSTOMER_SERVICE_AGENT_ID = os.environ.get("CUSTOMER_SERVICE_AGENT_ID", "").strip()
CUSTOMER_AGENT_ID = os.environ.get("CUSTOMER_AGENT_ID", "").strip()
AUDITOR_AGENT_ID = os.environ.get("AUDITOR_AGENT_ID", "").strip()
OKF_GITHUB_REPO = _normalize_optional_github_repo(os.environ.get("OKF_GITHUB_REPO"))
GITHUB_DEPLOY_KEY_SECRET_NAME = (
    os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "github-deploy-key").strip()
    or "github-deploy-key"
)

# =====================================================================
# User-Friendly Error Formatting & Agent Payload Error Detection
# =====================================================================
def _user_friendly_error(exc: Optional[Exception] = None, context: str = "request") -> str:
    """Maps internal exceptions to clear, user-friendly messages without exposing raw stack traces or internals."""
    context_messages = {
        "instructions": "We couldn't load the Customer Service Agent's instructions right now. Please try again in a moment.",
        "conversation_start": "We couldn't start a new conversation right now because the support agents are unavailable. Please try again shortly.",
        "conversation": "The live conversation was interrupted due to a temporary service issue. Please start a new conversation to try again.",
        "auditor_run": "The Auditor Agent couldn't complete the audit right now. Please try again in a moment.",
        "auditor_queries": "We couldn't load the Auditor Agent's BigQuery queries right now. Please try again shortly.",
        "customer_analysis_dashboard": "We couldn't load the customer analysis dashboard right now. Please try refreshing in a moment.",
        "customer_analysis_query": "We couldn't process your analysis question right now. Please try again in a moment.",
        "analytics_summary": "We couldn't load the analytics summary metrics right now. Please try refreshing in a moment.",
        "analytics_charts": "We couldn't load the analytics charts right now. Please try refreshing in a moment.",
    }
    base_msg = context_messages.get(
        context,
        "Something went wrong while processing your request. Please try again in a moment.",
    )
    if exc is not None:
        msg_lower = str(exc).lower()
        if "timeout" in msg_lower or "timed out" in msg_lower:
            return f"The request timed out while waiting for the agent service. {base_msg}"
        if "permission" in msg_lower or "unauthorized" in msg_lower or "forbidden" in msg_lower or "403" in msg_lower:
            return "We couldn't complete this action due to a service authorization issue. Please contact an administrator."
        if "quota" in msg_lower or "rate limit" in msg_lower or "429" in msg_lower or "resource exhausted" in msg_lower:
            return "The AI service is currently busy due to high demand. Please wait a moment and try again."
    return base_msg


def _extract_payload_error(payload: Any, context: str = "request") -> Optional[str]:
    """Detects structured error payloads returned by agents so they are surfaced rather than cached or treated as success."""
    if not isinstance(payload, dict):
        return None
    status = str(payload.get("status", "")).upper()
    if status == "ERROR":
        logger.error(f"Downstream agent returned ERROR payload for {context}: {payload}")
        user_msg = payload.get("user_message")
        if isinstance(user_msg, str) and user_msg.strip():
            return user_msg.strip()
        return _user_friendly_error(context=context)
    return None


def _is_partial_error_payload(payload: Any) -> bool:
    """Returns True if a downstream agent returned a PARTIAL_ERROR payload (which must not be cached)."""
    return isinstance(payload, dict) and str(payload.get("status", "")).upper() == "PARTIAL_ERROR"


# =====================================================================
# Lazy Local-Dev Agent Delegation (Used ONLY when *_AGENT_ID is unset)
# =====================================================================
def _local_generate_customer_persona() -> Dict[str, Any]:
    """Local-dev delegation for customer persona generation; strictly disabled when CUSTOMER_AGENT_ID is set."""
    if CUSTOMER_AGENT_ID:
        raise RuntimeError("Local customer persona generation is disabled when CUSTOMER_AGENT_ID is configured.")
    try:
        from customer_agent.agent import generate_customer_persona as _gen_persona
        persona = _gen_persona()
        if not isinstance(persona, dict) or not (persona.get("customer_name") or persona.get("product")):
            raise RuntimeError("Local customer_agent returned an invalid persona.")
        return persona
    except Exception as e:
        logger.error(f"Local customer_agent persona generation failed: {e}")
        raise RuntimeError(f"Local customer persona generation failed: {e}") from e


def _local_generate_customer_turn(
    history: List[Dict[str, str]],
    persona: Dict[str, Any],
    last_service_message: str,
) -> str:
    """Local-dev delegation for customer turns; strictly disabled when CUSTOMER_AGENT_ID is set."""
    if CUSTOMER_AGENT_ID:
        raise RuntimeError("Local customer turn generation is disabled when CUSTOMER_AGENT_ID is configured.")
    try:
        from customer_agent.agent import generate_customer_turn as _gen_turn
        reply = _gen_turn(history, persona, last_service_message)
        if not reply or not str(reply).strip():
            raise RuntimeError("Local customer_agent returned an empty turn.")
        return str(reply)
    except Exception as e:
        logger.error(f"Local customer_agent turn generation failed: {e}")
        raise RuntimeError(f"Local customer turn generation failed: {e}") from e


def _local_evaluate_customer_experience(
    persona: Dict[str, Any],
    history: List[Dict[str, str]],
) -> Tuple[int, str]:
    """Local-dev delegation for customer rating evaluation; strictly disabled when CUSTOMER_AGENT_ID is set."""
    if CUSTOMER_AGENT_ID:
        raise RuntimeError("Local customer rating evaluation is disabled when CUSTOMER_AGENT_ID is configured.")
    try:
        from customer_agent.agent import evaluate_customer_experience as _eval_exp
        rating, feedback = _eval_exp(persona, history)
        if rating is None or not feedback:
            raise RuntimeError("Local customer_agent returned an incomplete rating evaluation.")
        return int(rating), str(feedback)
    except Exception as e:
        logger.error(f"Local customer_agent rating evaluation failed: {e}")
        raise RuntimeError(f"Local customer rating evaluation failed: {e}") from e


def _local_write_customer_rating(
    customer_id: int,
    customer_name: str,
    rating: int,
    description: str,
    timestamp: Optional[str] = None,
    project_id: str = PROJECT_ID,
) -> bool:
    """Local-dev fallback for persisting customer ratings; strictly disabled when CUSTOMER_AGENT_ID is set."""
    if CUSTOMER_AGENT_ID:
        return False
    from customer_agent.agent import write_customer_rating_to_bigquery as _write_rating
    res = _write_rating(
        customer_id=customer_id,
        customer_name=customer_name,
        rating=rating,
        description=description,
        timestamp=timestamp,
        project_id=project_id,
    )
    if isinstance(res, dict):
        return str(res.get("status", "")).lower() == "success"
    return res is True


def _get_local_customer_service_module() -> Optional[Any]:
    """Lazy-imports customer_service_agent.agent strictly for local dev when CUSTOMER_SERVICE_AGENT_ID is unset."""
    if CUSTOMER_SERVICE_AGENT_ID:
        return None
    try:
        import customer_service_agent.agent as cs_agent
        return cs_agent
    except Exception as e:
        logger.warning(f"Local customer_service_agent import unavailable: {e}")
        return None


def _get_local_auditor_module() -> Optional[Any]:
    """Lazy-imports auditor_agent.agent strictly for local dev when AUDITOR_AGENT_ID is unset."""
    if AUDITOR_AGENT_ID:
        return None
    try:
        import auditor_agent.agent as aud_agent
        return aud_agent
    except Exception as e:
        logger.warning(f"Local auditor_agent import unavailable: {e}")
        return None


# In-memory storage for latest auditor run report and queries
LATEST_AUDIT_REPORT: Optional[Dict[str, Any]] = None
LATEST_AUDITOR_QUERIES: List[Dict[str, Any]] = []

# In-memory indefinite cache for Tab 2 (Analytics) and Tab 3 (Customer Analysis)
CUSTOMER_ANALYSIS_CACHE: Optional[Dict[str, Any]] = None
ANALYTICS_SUMMARY_CACHE: Optional[Dict[str, Any]] = None
ANALYTICS_CHARTS_CACHE: Optional[Dict[str, Any]] = None


from concurrent.futures import Future, ThreadPoolExecutor

# In-memory storage for active simulation sessions: {session_id: SessionState}
SESSIONS: Dict[str, "SimulationSession"] = {}

# Vertex AI Agent Engine client cache and local ADK fallback runtime
_AGENT_ENGINE_CLIENT: Optional[Any] = None
_AGENT_ENGINE_CACHE: Dict[str, Any] = {}
_AGENT_ENGINE_LOCK = threading.Lock()
_ADK_LOOP: Optional[asyncio.AbstractEventLoop] = None
_ADK_RUNNER: Optional[Any] = None
_ADK_INIT_LOCK = threading.Lock()
_TURN_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="TurnPrefetchWorker")

# Pre-warmed conversation pool configuration
PREWARM_POOL_TARGET = 2
PREWARM_POOL: List["PrewarmedDialogSlot"] = []
_PREWARM_LOCK = threading.Lock()
_PREWARM_GENERATION: int = 1
_PREWARM_BUILDER_SEMAPHORE = threading.Semaphore(1)


def _get_agent_engine(agent_id: str) -> Optional[Any]:
    """Returns a cached Vertex AI Agent Engine handle for the given agent ID or resource name."""
    if not agent_id or not PROJECT_ID:
        return None
    if agent_id in _AGENT_ENGINE_CACHE:
        return _AGENT_ENGINE_CACHE[agent_id]

    with _AGENT_ENGINE_LOCK:
        if agent_id in _AGENT_ENGINE_CACHE:
            return _AGENT_ENGINE_CACHE[agent_id]
        try:
            global _AGENT_ENGINE_CLIENT
            import vertexai

            if _AGENT_ENGINE_CLIENT is None:
                _AGENT_ENGINE_CLIENT = vertexai.Client(project=PROJECT_ID, location=GCP_REGION)

            resource_name = (
                agent_id
                if agent_id.startswith("projects/")
                else f"projects/{PROJECT_ID}/locations/{GCP_REGION}/reasoningEngines/{agent_id}"
            )
            engine = _AGENT_ENGINE_CLIENT.agent_engines.get(name=resource_name)
            _AGENT_ENGINE_CACHE[agent_id] = engine
            logger.info(f"Connected to Vertex AI Agent Engine: {resource_name}")
            return engine
        except Exception as e:
            logger.error(f"Failed to connect to Vertex AI Agent Engine '{agent_id}': {e}")
            return None


def _extract_agent_engine_events(events: Any) -> Tuple[str, List[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Extracts text, tool call names, tool call dicts, and tool response dicts from Agent Engine stream_query events."""
    text_parts: List[str] = []
    tool_names: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    tool_responses: List[Dict[str, Any]] = []

    for evt in events:
        if not isinstance(evt, dict):
            continue
        if evt.get("error_message") or evt.get("error_code"):
            raise RuntimeError(
                f"Agent Engine error ({evt.get('error_code')}): {evt.get('error_message')}"
            )
        content = evt.get("content")
        if not isinstance(content, dict):
            continue
        parts = content.get("parts") or []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("text"):
                text_parts.append(str(p["text"]))
            fc = p.get("function_call") or p.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                tool_names.append(str(fc["name"]))
                tool_calls.append({"name": str(fc["name"]), "args": fc.get("args") or {}})
            fr = p.get("function_response") or p.get("functionResponse")
            if isinstance(fr, dict) and fr.get("name"):
                tool_responses.append({"name": str(fr["name"]), "response": fr.get("response")})

    return "".join(text_parts).strip(), tool_names, tool_calls, tool_responses


def _ensure_adk_runtime() -> Tuple[Optional[asyncio.AbstractEventLoop], Optional[Any]]:
    """Initializes and returns a persistent background asyncio event loop and shared ADK InMemoryRunner (local fallback)."""
    global _ADK_LOOP, _ADK_RUNNER
    if CUSTOMER_SERVICE_AGENT_ID:
        return None, None
    if _ADK_LOOP is not None and _ADK_RUNNER is not None and not _ADK_LOOP.is_closed():
        return _ADK_LOOP, _ADK_RUNNER

    cs_mod = _get_local_customer_service_module()
    cs_app = getattr(cs_mod, "app", None) if cs_mod else None
    if not cs_app:
        return None, None

    with _ADK_INIT_LOCK:
        if _ADK_LOOP is not None and _ADK_RUNNER is not None and not _ADK_LOOP.is_closed():
            return _ADK_LOOP, _ADK_RUNNER

        try:
            from google.adk.runners import InMemoryRunner

            loop_ready = threading.Event()

            def _run_persistent_adk_loop():
                global _ADK_LOOP, _ADK_RUNNER
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                _ADK_LOOP = loop
                _ADK_RUNNER = InMemoryRunner(app=cs_app)
                loop_ready.set()
                loop.run_forever()

            t = threading.Thread(
                target=_run_persistent_adk_loop,
                daemon=True,
                name="ADKPersistentEventLoop",
            )
            t.start()
            loop_ready.wait(timeout=5.0)
            logger.info("Initialized persistent local ADK event loop and shared InMemoryRunner.")
        except Exception as e:
            logger.warning(f"Could not initialize persistent local ADK runtime: {e}")

    return _ADK_LOOP, _ADK_RUNNER


def _create_adk_session(user_id: str) -> Optional[str]:
    """Creates a new Customer Service Agent session (Vertex AI Agent Engine if configured, else local ADK)."""
    if CUSTOMER_SERVICE_AGENT_ID:
        engine = _get_agent_engine(CUSTOMER_SERVICE_AGENT_ID)
        if engine is not None:
            try:
                sess = engine.create_session(user_id=user_id)
                sid = sess["id"] if isinstance(sess, dict) else getattr(sess, "id", None)
                if sid:
                    return str(sid)
            except Exception as e:
                logger.error(f"Remote Customer Service Agent session creation failed: {e}")
                return None
        return None

    loop, runner = _ensure_adk_runtime()
    cs_mod = _get_local_customer_service_module()
    cs_app = getattr(cs_mod, "app", None) if cs_mod else None
    if not loop or not runner or not cs_app:
        return None
    try:
        coro = runner.session_service.create_session(
            app_name=cs_app.name, user_id=user_id
        )
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        adk_session = fut.result(timeout=10.0)
        return adk_session.id
    except Exception as e:
        logger.warning(f"Local ADK session creation failed: {e}")
        return None


def _create_customer_agent_session(user_id: str) -> Optional[str]:
    """Creates a new Customer Simulator Agent session on Vertex AI Agent Engine if configured."""
    if not CUSTOMER_AGENT_ID:
        return None
    engine = _get_agent_engine(CUSTOMER_AGENT_ID)
    if engine is None:
        return None
    try:
        sess = engine.create_session(user_id=user_id)
        sid = sess["id"] if isinstance(sess, dict) else getattr(sess, "id", None)
        return str(sid) if sid else None
    except Exception as e:
        logger.error(f"Remote Customer Agent session creation failed: {e}")
        return None


def _sanitize_human_service_text_static(text: str) -> str:
    """Sanitizes service text to ensure human-like brevity, no markdown bolding, and no long dashes."""
    if not text:
        return ""
    cleaned = text.replace("**", "").replace("*", "")
    cleaned = re.sub(r'[\u2014\u2013]|--', ', ', cleaned)
    cleaned = re.sub(r'^(Apex Support AI|Apex Support|Support|Agent):\s*', '', cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip('"').strip()

    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', cleaned) if s.strip()]
    if len(sentences) > 3:
        cleaned = " ".join(sentences[:3]).strip()
    return cleaned


def _initiate_customer_persona_via_agent(
    cust_session_id: Optional[str],
    cust_user_id: str,
) -> Dict[str, Any]:
    """Delegates customer persona & opening turn generation to the deployed Customer Agent."""
    if CUSTOMER_AGENT_ID:
        if not cust_session_id:
            raise RuntimeError("Failed to create a Customer Agent session for persona generation.")
        engine = _get_agent_engine(CUSTOMER_AGENT_ID)
        if engine is None:
            raise RuntimeError(f"Customer Agent Engine '{CUSTOMER_AGENT_ID}' is unavailable.")
        try:
            prompt = (
                "Start a new customer support simulation session. "
                "Call your generate_customer_persona tool once to create your customer persona, "
                "then output ONLY your opening chat message as that customer (1 to 3 sentences, in character)."
            )
            text, _tools, _calls, responses = _extract_agent_engine_events(
                engine.stream_query(
                    user_id=cust_user_id,
                    session_id=cust_session_id,
                    message=prompt,
                )
            )
            persona: Optional[Dict[str, Any]] = None
            for resp in responses:
                if resp.get("name") == "generate_customer_persona":
                    raw = resp.get("response")
                    if isinstance(raw, dict):
                        # ADK wraps dict returns either directly or under 'result'
                        candidate = raw.get("result") if isinstance(raw.get("result"), dict) else raw
                        if str(candidate.get("status", "")).upper() == "ERROR":
                            raise RuntimeError(
                                f"Customer Agent generate_customer_persona returned error: {candidate}"
                            )
                        if candidate.get("customer_name") or candidate.get("product"):
                            persona = dict(candidate)
                            break
            if persona is not None:
                if text and not persona.get("opening"):
                    persona["opening"] = text
                logger.info(
                    f"[Customer Agent Engine] Generated persona: {persona.get('customer_name')} "
                    f"({persona.get('category')} | {persona.get('product')})"
                )
                return persona
            raise RuntimeError("Customer Agent did not return a structured persona tool response.")
        except Exception as e:
            logger.error(f"Remote Customer Agent persona generation failed: {e}")
            raise

    return _local_generate_customer_persona()


def _execute_customer_turn(
    cust_session_id: Optional[str],
    cust_user_id: str,
    service_text: str,
    history_snapshot: List[Dict[str, str]],
    persona: Dict[str, Any],
) -> str:
    """Delegates the next simulated customer reply to the deployed Customer Agent."""
    cust_name = persona.get("customer_name") or persona.get("name", "Customer")
    if CUSTOMER_AGENT_ID:
        if not cust_session_id:
            raise RuntimeError("Customer Agent session is unavailable for customer turn.")
        engine = _get_agent_engine(CUSTOMER_AGENT_ID)
        if engine is None:
            raise RuntimeError(f"Customer Agent Engine '{CUSTOMER_AGENT_ID}' is unavailable.")
        try:
            prompt = (
                f"The ApexHome & Electro customer service representative just replied to you:\n"
                f"\"{service_text}\"\n\n"
                f"Respond naturally in character as {cust_name} (1 to 3 sentences maximum). "
                "Do not call any tools; just write your direct reply to customer service."
            )
            reply, _tools, _calls, _responses = _extract_agent_engine_events(
                engine.stream_query(
                    user_id=cust_user_id,
                    session_id=cust_session_id,
                    message=prompt,
                )
            )
            if reply:
                reply = re.sub(
                    r'^(Customer|Me|\b' + re.escape(cust_name) + r'\b):\s*',
                    '',
                    reply,
                    flags=re.IGNORECASE,
                ).strip('"').strip()
                if reply:
                    return reply
            raise RuntimeError("Customer Agent Engine returned an empty customer turn.")
        except Exception as e:
            logger.error(f"Remote Customer Agent turn failed: {e}")
            raise

    return _local_generate_customer_turn(history_snapshot, persona, service_text)


def _evaluate_and_persist_customer_rating(
    cust_session_id: Optional[str],
    cust_user_id: str,
    persona: Dict[str, Any],
    history: List[Dict[str, str]],
    aborted: bool = False,
) -> Tuple[int, str, bool]:
    """Delegates post-conversation rating evaluation and BigQuery persistence to the deployed Customer Agent.

    Returns (rating, description, persisted_by_agent).
    """
    cust_id = int(persona.get("customer_id") or random.randint(100000, 999999))
    cust_name = str(persona.get("customer_name") or persona.get("name", "Customer"))

    if CUSTOMER_AGENT_ID:
        if not cust_session_id:
            raise RuntimeError("Customer Agent session is unavailable for rating evaluation.")
        engine = _get_agent_engine(CUSTOMER_AGENT_ID)
        if engine is None:
            raise RuntimeError(f"Customer Agent Engine '{CUSTOMER_AGENT_ID}' is unavailable.")
        try:
            abort_note = (
                "The conversation was ended early by the user before full resolution. "
                if aborted
                else "The conversation has now concluded. "
            )
            prompt = (
                f"{abort_note}"
                f"Evaluate your overall customer support experience as {cust_name} (customer_id={cust_id}) "
                "on a scale of 1 to 5 with a concise 1-2 sentence review description. "
                f"You MUST call write_customer_rating_to_bigquery(customer_id={cust_id}, customer_name=\"{cust_name}\", "
                "rating=<1-5>, description=<your review>) to save your rating to BigQuery. "
                'Then return ONLY a JSON object: {"rating": <1-5>, "description": "<your review>"}.'
            )
            text, _tools, calls, responses = _extract_agent_engine_events(
                engine.stream_query(
                    user_id=cust_user_id,
                    session_id=cust_session_id,
                    message=prompt,
                )
            )
            rating: Optional[int] = None
            description: str = ""
            persisted = False

            for call in calls:
                if call.get("name") == "write_customer_rating_to_bigquery":
                    args = call.get("args") or {}
                    if args.get("rating") is not None:
                        try:
                            rating = max(1, min(5, int(args["rating"])))
                        except (ValueError, TypeError):
                            pass
                    if args.get("description"):
                        description = str(args["description"])

            for resp in responses:
                if resp.get("name") == "write_customer_rating_to_bigquery":
                    raw = resp.get("response")
                    if isinstance(raw, dict):
                        res_obj = raw.get("result") if isinstance(raw.get("result"), dict) else raw
                        if str(res_obj.get("status", "")).lower() == "success":
                            persisted = True
                        elif str(res_obj.get("status", "")).lower() == "error":
                            logger.error(f"Customer Agent BigQuery rating persistence failed: {res_obj}")
                        row = res_obj.get("row")
                        if isinstance(row, dict):
                            if rating is None and row.get("rating") is not None:
                                rating = max(1, min(5, int(row["rating"])))
                            if not description and row.get("description"):
                                description = str(row["description"])

            if (rating is None or not description) and text:
                m = re.search(r'\{[^{}]*"rating"[^{}]*\}', text, flags=re.DOTALL)
                if m:
                    try:
                        parsed = json.loads(m.group(0))
                        if rating is None and parsed.get("rating") is not None:
                            rating = max(1, min(5, int(parsed["rating"])))
                        if not description and parsed.get("description"):
                            description = str(parsed["description"])
                    except Exception:
                        pass

            if rating is not None and description:
                logger.info(
                    f"[Customer Agent Engine] Evaluated rating={rating}/5 "
                    f"(persisted_by_agent={persisted}) for {cust_name}"
                )
                return rating, description, persisted
            raise RuntimeError("Customer Agent did not return a valid rating and feedback description.")
        except Exception as e:
            logger.error(f"Remote Customer Agent rating evaluation failed: {e}")
            raise

    r, fb = _local_evaluate_customer_experience(persona, history)
    return int(r), str(fb), False


def _execute_service_turn(
    adk_session_id: Optional[str],
    adk_user_id: str,
    last_customer_text: str,
    persona: Dict[str, Any],
    history: List[Dict[str, str]],
) -> Tuple[str, List[str]]:
    """Delegates a Customer Service Agent turn to Vertex AI Agent Engine (or local ADK runtime if unconfigured).

    The frontend never generates customer service responses itself.
    """
    live_text = ""
    live_tools: List[str] = []

    # 1. Primary path: Deployed Customer Service Agent on Vertex AI Agent Engine
    if CUSTOMER_SERVICE_AGENT_ID:
        engine = _get_agent_engine(CUSTOMER_SERVICE_AGENT_ID)
        if engine is not None and last_customer_text:
            session_id_to_use = adk_session_id or _create_adk_session(adk_user_id)
            if session_id_to_use:
                try:
                    live_text, live_tools, _calls, _responses = _extract_agent_engine_events(
                        engine.stream_query(
                            user_id=adk_user_id,
                            session_id=session_id_to_use,
                            message=last_customer_text,
                        )
                    )
                    logger.info(
                        f"[Customer Service Agent Engine] Turn completed "
                        f"(session={session_id_to_use}, tools={live_tools})"
                    )
                except Exception as remote_err:
                    logger.error(f"Remote Customer Service Agent turn failed: {remote_err}")
                    raise
        if not live_text.strip():
            raise RuntimeError("Customer Service Agent Engine returned an empty response.")
    else:
        # 2. Local development fallback: run local ADK Customer Service App via InMemoryRunner
        loop, runner = _ensure_adk_runtime()
        if loop and runner and adk_session_id and last_customer_text:
            async def _run_agent_turn():
                nonlocal live_text, live_tools
                from google.genai.types import Content, Part
                c_content = Content(role="user", parts=[Part.from_text(text=last_customer_text)])
                async for evt in runner.run_async(
                    session_id=adk_session_id, user_id=adk_user_id, new_message=c_content
                ):
                    if evt.content and evt.content.parts:
                        for p in evt.content.parts:
                            if p.text:
                                live_text += p.text
                            if p.function_call:
                                live_tools.append(p.function_call.name)
                cs_mod = _get_local_customer_service_module()
                cs_telemetry_plugin = getattr(cs_mod, "telemetry_plugin", None) if cs_mod else None
                if cs_telemetry_plugin:
                    try:
                        await cs_telemetry_plugin.flush()
                    except Exception:
                        pass

            fut = asyncio.run_coroutine_threadsafe(_run_agent_turn(), loop)
            fut.result(timeout=35.0)
        if not live_text.strip():
            raise RuntimeError("Local Customer Service ADK agent returned an empty response.")

    service_text = _sanitize_human_service_text_static(live_text)
    tools = live_tools or []
    return service_text, tools


def _register_order_for_persona(persona: Dict[str, Any]) -> None:
    """Registers dynamic order with local customer service tools (used in local dev mode)."""
    if CUSTOMER_SERVICE_AGENT_ID:
        return
    try:
        cs_mod = _get_local_customer_service_module()
        if cs_mod and hasattr(cs_mod, "register_customer_order"):
            cs_mod.register_customer_order({
                "order_id": persona.get("order_id"),
                "customer_name": persona.get("customer_name"),
                "product_name": persona.get("product"),
                "status": "Delivered" if "Return" in persona.get("category", "") or "Hardware" in persona.get("category", "") else "In Transit",
                "carrier": "FedEx Freight Priority" if "freight" in persona.get("product", "").lower() or "tv" in persona.get("product", "").lower() else "UPS Expedited",
                "tracking_number": f"TRK-{abs(hash(persona.get('order_id', '1000'))) % 89999999 + 10000000}",
                "delivery_date": "Recently Delivered" if "Hardware" in persona.get("category", "") else "Expected Tomorrow by 2:00 PM",
                "total_amount": f"${random.randint(399, 2899)}.00",
                "issue_category": persona.get("category"),
                "issue_notes": persona.get("issue"),
            })
    except Exception as reg_err:
        logger.info(f"Dynamic order registration note: {reg_err}")


def _extract_json_from_text(text: str) -> Optional[Any]:
    """Safely extracts a JSON object or array from model text output (stripping markdown fences if present)."""
    if not text:
        return None
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        return json.loads(cleaned)
    except Exception:
        pass

    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = cleaned.find(open_ch)
        end = cleaned.rfind(close_ch)
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except Exception:
                continue
    return None


def _unwrap_tool_response(raw: Any) -> Any:
    """Unwraps ADK Agent Engine function_response payloads (handling optional {'result': ...} envelope)."""
    if isinstance(raw, dict):
        if "result" in raw and len(raw) == 1:
            return raw["result"]
        if isinstance(raw.get("result"), (dict, list)) and "status" not in raw:
            return raw["result"]
    return raw


def _call_auditor_agent_tool(
    tool_name: str,
    prompt: str,
    user_id_prefix: str = "frontend_auditor",
) -> Any:
    """Invokes a deployed Auditor Agent ADK tool via Vertex AI Agent Engine and extracts its structured output."""
    if not AUDITOR_AGENT_ID:
        raise RuntimeError("AUDITOR_AGENT_ID is not configured.")

    engine = _get_agent_engine(AUDITOR_AGENT_ID)
    if engine is None:
        raise RuntimeError(f"Auditor Agent Engine '{AUDITOR_AGENT_ID}' is unavailable.")

    user_id = f"{user_id_prefix}_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    sess = engine.create_session(user_id=user_id)
    session_id = sess["id"] if isinstance(sess, dict) else getattr(sess, "id", None)
    if not session_id:
        raise RuntimeError("Failed to create Auditor Agent Engine session.")

    text, _tools, _calls, responses = _extract_agent_engine_events(
        engine.stream_query(
            user_id=user_id,
            session_id=str(session_id),
            message=prompt,
        )
    )

    for resp in reversed(responses):
        if resp.get("name") == tool_name:
            unwrapped = _unwrap_tool_response(resp.get("response"))
            if unwrapped is not None:
                logger.info(f"[Auditor Agent Engine] Tool '{tool_name}' returned structured response.")
                return unwrapped

    parsed = _extract_json_from_text(text)
    if parsed is not None:
        logger.info(f"[Auditor Agent Engine] Parsed JSON fallback for tool '{tool_name}'.")
        return parsed

    raise RuntimeError(f"Auditor Agent did not return a structured result for tool '{tool_name}'.")


def _invoke_run_audit_pipeline() -> Dict[str, Any]:
    """Runs the Auditor Agent pipeline via Agent Engine (or local dev fallback when AUDITOR_AGENT_ID is unset)."""
    if AUDITOR_AGENT_ID:
        res = _call_auditor_agent_tool(
            "run_audit_pipeline",
            "Call your run_audit_pipeline tool immediately to execute the full audit pipeline and return the report.",
            user_id_prefix="auditor_run",
        )
        if isinstance(res, dict):
            return res
        raise RuntimeError(f"Unexpected run_audit_pipeline response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "run_audit_pipeline"):
        return aud_mod.run_audit_pipeline()
    raise RuntimeError("Auditor Agent is unavailable (AUDITOR_AGENT_ID unset and local auditor_agent not found).")


def _invoke_get_default_audit_queries() -> List[Dict[str, Any]]:
    """Fetches default audit queries via Auditor Agent Engine (or local dev fallback when AUDITOR_AGENT_ID is unset)."""
    if AUDITOR_AGENT_ID:
        res = _call_auditor_agent_tool(
            "get_default_audit_queries",
            f"Call your get_default_audit_queries tool with project_id={json.dumps(PROJECT_ID)} and return the queries.",
            user_id_prefix="auditor_queries",
        )
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and isinstance(res.get("queries"), list):
            return res["queries"]
        raise RuntimeError(f"Unexpected get_default_audit_queries response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "get_default_audit_queries"):
        return aud_mod.get_default_audit_queries(PROJECT_ID)
    raise RuntimeError("Auditor Agent is unavailable for default audit queries.")


def _invoke_customer_analysis_dashboard() -> Dict[str, Any]:
    """Fetches static customer analysis dashboard data via Auditor Agent Engine (or local dev fallback)."""
    if AUDITOR_AGENT_ID:
        res = _call_auditor_agent_tool(
            "query_customer_analysis_static_bq",
            f"Call your query_customer_analysis_static_bq tool with project_id={json.dumps(PROJECT_ID)} and return the dashboard data.",
            user_id_prefix="cust_analysis_dash",
        )
        if isinstance(res, dict):
            return res
        raise RuntimeError(f"Unexpected query_customer_analysis_static_bq response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "query_customer_analysis_static_bq"):
        return aud_mod.query_customer_analysis_static_bq(PROJECT_ID)
    raise RuntimeError("Auditor Agent is unavailable for customer analysis dashboard.")


def _invoke_customer_analysis_query(
    question: str,
    history: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Runs a natural-language customer analysis query via Auditor Agent Engine (or local dev fallback)."""
    if AUDITOR_AGENT_ID:
        prompt = (
            "Call your process_customer_analysis_query tool with "
            f"question={json.dumps(question)}, project_id={json.dumps(PROJECT_ID)}, "
            f"conversation_history={json.dumps(history or [])} and return its result."
        )
        res = _call_auditor_agent_tool(
            "process_customer_analysis_query",
            prompt,
            user_id_prefix="cust_analysis_query",
        )
        if isinstance(res, dict):
            return res
        raise RuntimeError(f"Unexpected process_customer_analysis_query response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "process_customer_analysis_query"):
        return aud_mod.process_customer_analysis_query(
            question, PROJECT_ID, conversation_history=history
        )
    raise RuntimeError("Auditor Agent is unavailable for customer analysis query.")


def _invoke_analytics_summary() -> Dict[str, Any]:
    """Fetches Tab 2 analytics summary KPIs via Auditor Agent Engine (or local dev fallback)."""
    if AUDITOR_AGENT_ID:
        res = _call_auditor_agent_tool(
            "get_analytics_summary",
            f"Call your get_analytics_summary tool with project_id={json.dumps(PROJECT_ID)} and return the summary metrics.",
            user_id_prefix="analytics_summary",
        )
        if isinstance(res, dict):
            return res
        raise RuntimeError(f"Unexpected get_analytics_summary response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "get_analytics_summary"):
        return aud_mod.get_analytics_summary(PROJECT_ID)
    raise RuntimeError("Auditor Agent is unavailable for analytics summary.")


def _invoke_analytics_charts() -> Dict[str, Any]:
    """Fetches Tab 2 analytics chart datasets via Auditor Agent Engine (or local dev fallback)."""
    if AUDITOR_AGENT_ID:
        res = _call_auditor_agent_tool(
            "get_analytics_charts",
            f"Call your get_analytics_charts tool with project_id={json.dumps(PROJECT_ID)} and return the chart datasets.",
            user_id_prefix="analytics_charts",
        )
        if isinstance(res, dict):
            return res
        raise RuntimeError(f"Unexpected get_analytics_charts response type: {type(res).__name__}")

    aud_mod = _get_local_auditor_module()
    if aud_mod and hasattr(aud_mod, "get_analytics_charts"):
        return aud_mod.get_analytics_charts(PROJECT_ID)
    raise RuntimeError("Auditor Agent is unavailable for analytics charts.")


def _extract_dynamic_okf_from_instructions(instructions_text: str) -> str:
    """Extracts the active dynamic OKF directives section from the Customer Service Agent's full instructions."""
    if not instructions_text:
        return ""
    marker = "## ACTIVE DYNAMIC OPEN KNOWLEDGE FORMAT (OKF) DIRECTIVES"
    idx = instructions_text.find(marker)
    if idx == -1:
        return ""
    section = instructions_text[idx + len(marker) :]
    # Skip the introductory sentence block if present
    intro_sep = "\n\n"
    sep_idx = section.find(intro_sep)
    if sep_idx != -1:
        section = section[sep_idx + len(intro_sep) :]
    # Stop before the trailing style-rules banner if present
    end_marker = "======================================================"
    end_idx = section.find(end_marker)
    if end_idx != -1:
        section = section[:end_idx]
    return section.strip()


def _call_customer_service_instructions_via_agent() -> Tuple[str, str]:
    """Calls the deployed Customer Service Agent's get_instructions tool via Vertex AI Agent Engine."""
    engine = _get_agent_engine(CUSTOMER_SERVICE_AGENT_ID)
    if engine is None:
        raise RuntimeError(f"Customer Service Agent Engine '{CUSTOMER_SERVICE_AGENT_ID}' is unavailable.")

    user_id = f"frontend_instructions_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    sess = engine.create_session(user_id=user_id)
    session_id = sess["id"] if isinstance(sess, dict) else getattr(sess, "id", None)
    if not session_id:
        raise RuntimeError("Failed to create Customer Service Agent Engine session.")

    prompt = (
        "Call your get_instructions tool once and return the exact instructions text "
        "without summarizing or modifying it."
    )
    text, _tools, _calls, responses = _extract_agent_engine_events(
        engine.stream_query(
            user_id=user_id,
            session_id=str(session_id),
            message=prompt,
        )
    )

    instructions_text = ""
    for resp in reversed(responses):
        if resp.get("name") == "get_instructions":
            unwrapped = _unwrap_tool_response(resp.get("response"))
            if isinstance(unwrapped, str) and unwrapped.strip():
                instructions_text = unwrapped
                break
            if isinstance(unwrapped, dict):
                candidate = unwrapped.get("instructions") or unwrapped.get("result")
                if isinstance(candidate, str) and candidate.strip():
                    instructions_text = candidate
                    break

    if not instructions_text:
        instructions_text = text

    okf_content = _extract_dynamic_okf_from_instructions(instructions_text)
    return instructions_text, okf_content


# =====================================================================
# Pre-Warmed Dialog Pool Manager (Target Pool Size = 2)
# =====================================================================
class PrewarmedDialogSlot:
    """Holds a pre-warmed customer persona (Turn 1), remote agent sessions, and Customer Service reply (Turn 2)."""

    def __init__(self, slot_id: str, generation: int):
        self.slot_id = slot_id
        self.generation = generation
        self.created_at = time.time()
        self.persona: Optional[Dict[str, Any]] = None
        self.cust_session_id: Optional[str] = None
        self.cust_user_id: Optional[str] = None
        self.adk_session_id: Optional[str] = None
        self.adk_user_id: Optional[str] = None
        self.turn2_text: Optional[str] = None
        self.turn2_tools: List[str] = []
        self.error: Optional[Exception] = None
        self.turn2_error: Optional[Exception] = None
        self.persona_ready = threading.Event()
        self.turn2_ready = threading.Event()
        self.is_building = True


def _populate_prewarm_slot(slot: PrewarmedDialogSlot) -> None:
    """Background worker that populates a PrewarmedDialogSlot via Customer Agent and Customer Service Agent."""
    with _PREWARM_BUILDER_SEMAPHORE:
        if slot.generation != _PREWARM_GENERATION:
            slot.is_building = False
            slot.persona_ready.set()
            slot.turn2_ready.set()
            return

        t0 = time.time()
        try:
            # 1. Create Customer Agent session and delegate Turn 1 persona + opening generation
            temp_uid = f"cust_{random.randint(100000, 999999)}"
            slot.cust_user_id = temp_uid
            slot.cust_session_id = _create_customer_agent_session(temp_uid)

            if slot.persona is None:
                slot.persona = _initiate_customer_persona_via_agent(
                    slot.cust_session_id, slot.cust_user_id
                )

            if slot.generation != _PREWARM_GENERATION:
                return

            _register_order_for_persona(slot.persona)
            cust_id = slot.persona.get("customer_id") or random.randint(100000, 999999)
            slot.adk_user_id = f"cust_{cust_id}"
            slot.adk_session_id = _create_adk_session(slot.adk_user_id)
            slot.persona_ready.set()
            t_persona = time.time()
            logger.info(
                f"[Prewarm Pool] Slot {slot.slot_id} Turn 1 & agent sessions ready in {t_persona - t0:.2f}s "
                f"({slot.persona.get('customer_name')} | {slot.persona.get('product')})"
            )

            # 2. Pre-warm Turn 2 (Customer Service Agent first reply)
            if slot.generation != _PREWARM_GENERATION:
                return

            opening_text = slot.persona.get(
                "opening", "Hello, I need assistance with an appliance I purchased."
            )
            try:
                srv_text, srv_tools = _execute_service_turn(
                    adk_session_id=slot.adk_session_id,
                    adk_user_id=slot.adk_user_id,
                    last_customer_text=opening_text,
                    persona=slot.persona,
                    history=[{"role": "customer", "content": opening_text}],
                )
                slot.turn2_text = srv_text
                slot.turn2_tools = srv_tools
            except Exception as turn2_err:
                slot.turn2_error = turn2_err
                logger.error(f"[Prewarm Pool] Slot {slot.slot_id} Turn 2 failed: {turn2_err}")
            finally:
                slot.turn2_ready.set()
            if slot.turn2_error is None:
                logger.info(
                    f"[Prewarm Pool] Slot {slot.slot_id} fully pre-warmed (Turn 1 + Turn 2) in {time.time() - t0:.2f}s "
                    f"(tools={slot.turn2_tools})"
                )
        except Exception as e:
            slot.error = e
            logger.error(f"[Prewarm Pool] Error populating slot {slot.slot_id}: {e}")
            slot.persona_ready.set()
            slot.turn2_ready.set()
        finally:
            slot.is_building = False


def ensure_prewarm_pool(target_size: int = PREWARM_POOL_TARGET) -> None:
    """Ensures up to `target_size` pre-warmed dialog slots are ready or being built in the background."""
    with _PREWARM_LOCK:
        # Remove any stale or failed slots from an older generation
        valid_slots = [
            s for s in PREWARM_POOL
            if s.generation == _PREWARM_GENERATION and s.error is None
        ]
        PREWARM_POOL.clear()
        PREWARM_POOL.extend(valid_slots)

        needed = max(0, target_size - len(PREWARM_POOL))
        for _ in range(needed):
            slot_id = f"pw-{int(time.time() * 1000)}-{random.randint(100, 999)}"
            slot = PrewarmedDialogSlot(slot_id=slot_id, generation=_PREWARM_GENERATION)
            PREWARM_POOL.append(slot)
            threading.Thread(
                target=_populate_prewarm_slot,
                args=(slot,),
                daemon=True,
                name=f"PrewarmSlotWorker-{slot_id}",
            ).start()


def invalidate_prewarm_pool() -> None:
    """Invalidates all existing pre-warmed slots (e.g., after Auditor updates OKF rules) and rebuilds the pool."""
    global _PREWARM_GENERATION
    with _PREWARM_LOCK:
        _PREWARM_GENERATION += 1
        PREWARM_POOL.clear()
    logger.info(f"[Prewarm Pool] Invalidated pool (generation={_PREWARM_GENERATION}) and triggering fresh pre-warm.")
    ensure_prewarm_pool(PREWARM_POOL_TARGET)


def get_prewarm_pool_status() -> Dict[str, Any]:
    """Returns current pre-warm pool readiness status."""
    with _PREWARM_LOCK:
        valid = [
            s for s in PREWARM_POOL
            if s.generation == _PREWARM_GENERATION and s.error is None
        ]
        turn2_ready_count = sum(1 for s in valid if s.turn2_ready.is_set() and s.turn2_text is not None)
        persona_ready_count = sum(1 for s in valid if s.persona_ready.is_set() and s.persona is not None)
        total_slots = len(valid)
    return {
        "target_size": PREWARM_POOL_TARGET,
        "total_slots": total_slots,
        "persona_ready_slots": persona_ready_count,
        "fully_warmed_slots": turn2_ready_count,
        "generation": _PREWARM_GENERATION,
        "ready": turn2_ready_count > 0 or persona_ready_count > 0,
    }


def acquire_prewarmed_slot() -> PrewarmedDialogSlot:
    """Pops the best available pre-warmed dialog slot and immediately triggers background replenishment."""
    chosen: Optional[PrewarmedDialogSlot] = None

    with _PREWARM_LOCK:
        valid = [
            s for s in PREWARM_POOL
            if s.generation == _PREWARM_GENERATION and s.error is None
        ]
        PREWARM_POOL.clear()
        PREWARM_POOL.extend(valid)

        # 1. Prefer a slot where both Turn 1 and Turn 2 are completely ready
        for idx, s in enumerate(PREWARM_POOL):
            if s.turn2_ready.is_set() and s.turn2_text is not None and s.persona is not None:
                chosen = PREWARM_POOL.pop(idx)
                break

        # 2. Otherwise prefer a slot where Persona (Turn 1) is ready and Turn 2 is in-flight
        if chosen is None:
            for idx, s in enumerate(PREWARM_POOL):
                if s.persona_ready.is_set() and s.persona is not None:
                    chosen = PREWARM_POOL.pop(idx)
                    break

        # 3. Otherwise take an in-flight slot currently generating its persona
        if chosen is None and PREWARM_POOL:
            chosen = PREWARM_POOL.pop(0)

    # Immediately replenish the pool in the background
    ensure_prewarm_pool(PREWARM_POOL_TARGET)

    # Wait briefly if the chosen slot is still finishing its persona
    if chosen is not None and not chosen.persona_ready.is_set():
        chosen.persona_ready.wait(timeout=1.2)

    # If no slot had a valid persona ready within 1.2s (e.g., instant cold start), delegate immediately
    if chosen is None or chosen.error is not None or chosen.persona is None:
        slot_id = f"pw-fast-{int(time.time() * 1000)}"
        fast_slot = PrewarmedDialogSlot(slot_id=slot_id, generation=_PREWARM_GENERATION)
        fast_slot.cust_user_id = f"cust_{random.randint(100000, 999999)}"
        fast_slot.cust_session_id = _create_customer_agent_session(fast_slot.cust_user_id)
        fast_slot.persona = _initiate_customer_persona_via_agent(
            fast_slot.cust_session_id, fast_slot.cust_user_id
        )
        _register_order_for_persona(fast_slot.persona)
        cust_id = fast_slot.persona.get("customer_id") or random.randint(100000, 999999)
        fast_slot.adk_user_id = f"cust_{cust_id}"
        fast_slot.adk_session_id = _create_adk_session(fast_slot.adk_user_id)
        fast_slot.persona_ready.set()

        def _warm_fast_turn2():
            try:
                opening_text = fast_slot.persona.get(
                    "opening", "Hello, I need assistance with an appliance I purchased."
                )
                srv_text, srv_tools = _execute_service_turn(
                    adk_session_id=fast_slot.adk_session_id,
                    adk_user_id=fast_slot.adk_user_id,
                    last_customer_text=opening_text,
                    persona=fast_slot.persona,
                    history=[{"role": "customer", "content": opening_text}],
                )
                fast_slot.turn2_text = srv_text
                fast_slot.turn2_tools = srv_tools
            except Exception as e:
                fast_slot.turn2_error = e
                logger.error(f"[Prewarm Pool] Fast slot Turn 2 failed: {e}")
            finally:
                fast_slot.is_building = False
                fast_slot.turn2_ready.set()

        threading.Thread(target=_warm_fast_turn2, daemon=True).start()
        return fast_slot

    return chosen


# =====================================================================
# Simulation Session Manager
# =====================================================================
class SimulationSession:
    """Manages state, background execution, and dual SSE/polling streaming for a conversation."""

    def __init__(
        self,
        session_id: str,
        persona: Dict[str, Any],
        pacing: str = "human",
        prewarm_slot: Optional[PrewarmedDialogSlot] = None,
    ):
        self.session_id = session_id
        self.persona = persona
        self.pacing = pacing if pacing in ("human", "relaxed", "fast", "turbo") else "human"
        self.prewarm_slot = prewarm_slot
        self.events_queue: queue.Queue = queue.Queue()
        self.events_history: List[Dict[str, Any]] = []
        self.stop_requested = threading.Event()
        self.is_finished = False
        self.history: List[Dict[str, str]] = []
        self.start_time = time.time()
        self.thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.cust_user_id: Optional[str] = (
            prewarm_slot.cust_user_id if prewarm_slot and prewarm_slot.cust_user_id else None
        )
        self.cust_session_id: Optional[str] = (
            prewarm_slot.cust_session_id if prewarm_slot and prewarm_slot.cust_session_id else None
        )

    def start(self):
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_requested.set()

    def emit(self, event_type: str, data: Dict[str, Any]):
        with self._lock:
            event_id = len(self.events_history) + 1
            record = {
                "id": event_id,
                "type": event_type,
                "data": data,
                "timestamp": time.time(),
            }
            self.events_history.append(record)

            payload = f"id: {event_id}\nevent: {event_type}\ndata: {json.dumps(data)}\n\n"
            self.events_queue.put(payload)

    def _sleep_interruptible(self, duration: float) -> bool:
        """Sleeps in small slices, returning True if interrupted by user stop request."""
        if duration <= 0:
            return self.stop_requested.is_set()
        end = time.time() + duration
        while time.time() < end:
            if self.stop_requested.is_set():
                return True
            time.sleep(0.05 if duration < 0.5 else 0.15)
        return self.stop_requested.is_set()

    def _get_turn_delay(self, role: str, text: str = "") -> float:
        """Calculates realistic human-mimicking delay based on role, text length, and pacing setting."""
        word_count = len(text.split()) if text else 30

        if self.pacing == "turbo":
            # Turbo machine pacing: zero artificial delay
            return 0.0
        elif self.pacing == "fast":
            # Fast demo pacing
            return random.uniform(2.0, 2.5)
        elif self.pacing == "relaxed":
            # Extra relaxed human cadence (~7.0 - 9.5s)
            base = random.uniform(6.5, 8.5)
            length_factor = min(2.0, word_count * 0.03)
            return base + length_factor
        else:
            # Default authentic human pacing (~4.8 - 6.8s)
            # Mimics human reading time, cognitive formulation, and typing speed
            if role == "service":
                base = random.uniform(5.0, 6.8)
            else:
                base = random.uniform(4.5, 6.2)
            length_factor = min(1.5, word_count * 0.02)
            return base + length_factor

    def _is_resolution_reached(self, service_text: str) -> bool:
        """Determines if customer service offered a definitive resolution or closure."""
        lower = service_text.lower()
        resolution_markers = [
            "ticket #", "ticket number", "service ticket", "case #", "rma-", "return authorization",
            "replacement has been", "replacement order", "technician window", "technician dispatch",
            "dispatch is confirmed", "refund of $", "refund has been processed", "processed a full refund",
            "credit memo", "courtesy voucher", "waived", "authorization release letter",
            "document #", "exchange order", "reship", "tracer #", "scheduled for installation",
            "technician will arrive", "credit back to your card", "barcode release",
        ]
        return any(m in lower for m in resolution_markers)

    def _is_customer_closing(self, customer_text: str) -> bool:
        """Determines if customer signaled satisfaction, closure, or accepted next steps."""
        lower = customer_text.lower()
        closing_markers = [
            "thank you", "thanks", "sounds good", "see you tomorrow", "appreciate your help",
            "appreciate the", "ticket noted", "case noted", "works for me", "i will try that",
            "glad it is resolved", "glad it's resolved", "glad it's working", "finally quiet",
            "have a good day", "i'll take the", "will do that", "that works", "see you then",
        ]
        return any(m in lower for m in closing_markers)

    def _sanitize_human_service_text(self, text: str) -> str:
        """Sanitizes service text to ensure human-like brevity, no markdown bolding, and no long dashes."""
        return _sanitize_human_service_text_static(text)

    def _safe_generate_customer_turn(self, history_snapshot: List[Dict[str, str]], service_text: str) -> str:
        """Delegates the next customer reply to the Customer Simulator Agent."""
        cust_user_id = self.cust_user_id or f"cust_{self.persona.get('customer_id', 100001)}"
        return _execute_customer_turn(
            cust_session_id=self.cust_session_id,
            cust_user_id=cust_user_id,
            service_text=service_text,
            history_snapshot=history_snapshot,
            persona=self.persona,
        )

    def _run_loop(self):
        """Simulates an engaging, realistic multi-turn (6-8 turns) conversation with pre-warmed start & overlapped pacing."""
        cust_name = self.persona.get("customer_name") or self.persona.get("name", "Customer")
        cust_id = self.persona.get("customer_id") or random.randint(100000, 999999)
        logger.info(f"Starting simulation session {self.session_id} for {cust_name} (pacing: {self.pacing})")

        try:
            # 1. Opening customer turn (Turn 1) - Pre-warmed & emitted almost immediately (~0.3s)
            turn_counter = 1
            opening_text = self.persona.get(
                "opening", "Hello, I need assistance with an appliance I purchased."
            )

            opening_status = (
                f"{cust_name} initiating inquiry..."
                if self.pacing == "turbo"
                else f"{cust_name} is typing..."
            )
            self.emit(
                "typing",
                {
                    "sender": "customer",
                    "name": cust_name,
                    "status_text": opening_status,
                    "pacing": self.pacing,
                    "timestamp": time.time(),
                },
            )
            if self.pacing == "turbo":
                opening_delay = 0.0
            elif self.pacing == "fast":
                opening_delay = 0.15
            else:
                opening_delay = 0.3
            if self._sleep_interruptible(opening_delay):
                return

            self.history.append({"role": "customer", "content": opening_text})
            self.emit(
                "customer_turn",
                {
                    "customer_name": cust_name,
                    "text": opening_text,
                    "turn_index": turn_counter,
                    "timestamp": time.time(),
                },
            )
            last_customer_text = opening_text

            # Resolve agent session IDs from prewarm slot or create them on Vertex AI Agent Engine
            adk_user_id = (
                self.prewarm_slot.adk_user_id
                if self.prewarm_slot and self.prewarm_slot.adk_user_id
                else f"cust_{cust_id}"
            )
            adk_session_id = (
                self.prewarm_slot.adk_session_id
                if self.prewarm_slot and self.prewarm_slot.adk_session_id
                else _create_adk_session(adk_user_id)
            )
            if not self.cust_user_id:
                self.cust_user_id = f"cust_{cust_id}"
            if not self.cust_session_id:
                self.cust_session_id = _create_customer_agent_session(self.cust_user_id)

            # Futures for overlapping Turn N+1 generation while Turn N is typing/displayed
            prefetched_customer_future: Optional[Future] = None
            prefetched_service_future: Optional[Future] = None

            # Dynamic live conversation turns (targeting 6 to 8 turns total)
            max_turns = 8
            while turn_counter < max_turns and not self.stop_requested.is_set():
                # --- CUSTOMER SERVICE TURN ---
                is_first_service_turn = (turn_counter == 1)
                t_srv_start = time.time()

                initial_srv_status = (
                    "Apex Support AI processing request..."
                    if self.pacing == "turbo"
                    else "Apex Support AI is reviewing details..."
                )
                self.emit(
                    "typing",
                    {
                        "sender": "service",
                        "name": "Apex Support AI",
                        "status_text": initial_srv_status,
                        "pacing": self.pacing,
                        "timestamp": time.time(),
                    },
                )

                service_text = ""
                tools: List[str] = []

                if is_first_service_turn and self.prewarm_slot is not None:
                    # Wait for pre-warmed Turn 2 (returns immediately in 0.0s if already warm!)
                    self.prewarm_slot.turn2_ready.wait(timeout=35.0)
                    if self.prewarm_slot.turn2_text:
                        service_text = self.prewarm_slot.turn2_text
                        tools = list(self.prewarm_slot.turn2_tools or [])

                if not service_text:
                    if prefetched_service_future is not None:
                        try:
                            service_text, tools = prefetched_service_future.result(timeout=35.0)
                        except Exception as pf_err:
                            logger.info(f"Prefetched service turn fallback: {pf_err}")
                        finally:
                            prefetched_service_future = None

                if not service_text:
                    service_text, tools = _execute_service_turn(
                        adk_session_id=adk_session_id,
                        adk_user_id=adk_user_id,
                        last_customer_text=last_customer_text,
                        persona=self.persona,
                        history=list(self.history),
                    )

                llm_elapsed = time.time() - t_srv_start

                # Show tool usage in typing indicator
                tool_desc = ", ".join(t.replace("_", " ") for t in tools)
                if self.pacing == "turbo":
                    status_text = f"Apex Support AI querying {tool_desc}..." if tools else "Apex Support AI processing request..."
                else:
                    status_text = f"Apex Support AI reviewing {tool_desc}..." if tools else "Apex Support AI is typing..."
                self.emit(
                    "typing",
                    {
                        "sender": "service",
                        "name": "Apex Support AI",
                        "status_text": status_text,
                        "tools": tools,
                        "pacing": self.pacing,
                        "timestamp": time.time(),
                    },
                )

                # Calculate remaining typing delay (brief ~1.2-1.8s on pre-warmed Turn 2; subtract LLM time on Turn 4+)
                if self.pacing == "turbo":
                    rem_srv_delay = 0.0
                elif is_first_service_turn:
                    target_first_srv = 0.6 if self.pacing == "fast" else random.uniform(1.2, 1.8)
                    rem_srv_delay = max(0.0, target_first_srv - llm_elapsed)
                else:
                    target_srv_delay = self._get_turn_delay("service", service_text)
                    rem_srv_delay = max(0.4, target_srv_delay - llm_elapsed)

                # Overlap: start generating the next Customer turn in the background while Service is typing!
                next_history_after_srv = list(self.history) + [{"role": "service", "content": service_text}]
                if (turn_counter + 1) < max_turns and not self.stop_requested.is_set():
                    prefetched_customer_future = _TURN_EXECUTOR.submit(
                        self._safe_generate_customer_turn,
                        next_history_after_srv,
                        service_text,
                    )

                if self._sleep_interruptible(rem_srv_delay):
                    break

                turn_counter += 1
                self.history.append({"role": "service", "content": service_text})
                self.emit(
                    "service_turn",
                    {
                        "text": service_text,
                        "turn_index": turn_counter,
                        "timestamp": time.time(),
                        "tools_used": tools,
                    },
                )

                # Check if resolution was reached and we have conducted at least 5 turns
                is_resolved = self._is_resolution_reached(service_text)
                if is_resolved and turn_counter >= 5:
                    cust_closing_status = (
                        f"{cust_name} concluding inquiry..."
                        if self.pacing == "turbo"
                        else f"{cust_name} is typing..."
                    )
                    self.emit(
                        "typing",
                        {
                            "sender": "customer",
                            "name": cust_name,
                            "status_text": cust_closing_status,
                            "pacing": self.pacing,
                            "timestamp": time.time(),
                        },
                    )
                    t_close_start = time.time()
                    if prefetched_customer_future is not None:
                        try:
                            customer_closing = prefetched_customer_future.result(timeout=15.0)
                        except Exception:
                            customer_closing = self._safe_generate_customer_turn(list(self.history), service_text)
                        finally:
                            prefetched_customer_future = None
                    else:
                        customer_closing = self._safe_generate_customer_turn(list(self.history), service_text)

                    close_elapsed = time.time() - t_close_start
                    target_close_delay = self._get_turn_delay("customer", customer_closing or "Thank you.")
                    rem_close_delay = 0.0 if self.pacing == "turbo" else max(0.3, target_close_delay - close_elapsed)
                    if self._sleep_interruptible(rem_close_delay):
                        break

                    if customer_closing:
                        turn_counter += 1
                        self.history.append({"role": "customer", "content": customer_closing})
                        self.emit(
                            "customer_turn",
                            {
                                "customer_name": cust_name,
                                "text": customer_closing,
                                "turn_index": turn_counter,
                                "timestamp": time.time(),
                            },
                        )
                    break

                # --- CUSTOMER TURN ---
                t_cust_start = time.time()
                cust_reply_status = (
                    f"{cust_name} generating response..."
                    if self.pacing == "turbo"
                    else f"{cust_name} is typing..."
                )
                self.emit(
                    "typing",
                    {
                        "sender": "customer",
                        "name": cust_name,
                        "status_text": cust_reply_status,
                        "pacing": self.pacing,
                        "timestamp": time.time(),
                    },
                )

                customer_reply = None
                if prefetched_customer_future is not None:
                    try:
                        customer_reply = prefetched_customer_future.result(timeout=20.0)
                    except Exception as pf_cust_err:
                        logger.info(f"Prefetched customer turn fallback: {pf_cust_err}")
                    finally:
                        prefetched_customer_future = None

                if not customer_reply:
                    customer_reply = self._safe_generate_customer_turn(list(self.history), service_text)

                cust_llm_elapsed = time.time() - t_cust_start
                target_cust_delay = self._get_turn_delay("customer", customer_reply)
                rem_cust_delay = 0.0 if self.pacing == "turbo" else max(0.4, target_cust_delay - cust_llm_elapsed)

                # Overlap: if conversation will continue after this customer turn, start computing next Service turn now!
                will_close = self._is_customer_closing(customer_reply) and (turn_counter + 1) >= 5
                if not will_close and (turn_counter + 1) < max_turns and not self.stop_requested.is_set():
                    next_history_after_cust = list(self.history) + [{"role": "customer", "content": customer_reply}]
                    prefetched_service_future = _TURN_EXECUTOR.submit(
                        _execute_service_turn,
                        adk_session_id,
                        adk_user_id,
                        customer_reply,
                        self.persona,
                        next_history_after_cust,
                    )

                if self._sleep_interruptible(rem_cust_delay):
                    break

                turn_counter += 1
                last_customer_text = customer_reply
                self.history.append({"role": "customer", "content": customer_reply})
                self.emit(
                    "customer_turn",
                    {
                        "customer_name": cust_name,
                        "text": customer_reply,
                        "turn_index": turn_counter,
                        "timestamp": time.time(),
                    },
                )

                # If customer expressed a closing statement and we've reached sufficient depth
                if will_close:
                    break

            # Overlap rating evaluation with the final evaluation pause
            if self.pacing == "turbo":
                eval_delay = 0.0
                eval_status = f"{cust_name} evaluating satisfaction score..."
            elif self.pacing == "fast":
                eval_delay = 1.0
                eval_status = f"{cust_name} is evaluating interaction satisfaction..."
            else:
                eval_delay = random.uniform(2.0, 3.0)
                eval_status = f"{cust_name} is evaluating interaction satisfaction..."
            self.emit(
                "typing",
                {
                    "sender": "customer",
                    "name": cust_name,
                    "status_text": eval_status,
                    "pacing": self.pacing,
                    "timestamp": time.time(),
                },
            )
            t_eval_start = time.time()
            rating, description, persisted_by_agent = _evaluate_and_persist_customer_rating(
                cust_session_id=self.cust_session_id,
                cust_user_id=self.cust_user_id or f"cust_{cust_id}",
                persona=self.persona,
                history=list(self.history),
                aborted=self.stop_requested.is_set(),
            )
            eval_elapsed = time.time() - t_eval_start
            rem_eval_delay = max(0.0, eval_delay - eval_elapsed)
            self._sleep_interruptible(rem_eval_delay)

            now_iso = datetime.now(timezone.utc).isoformat()
            persisted = bool(persisted_by_agent)
            persistence_warning: Optional[str] = None
            if not persisted:
                if CUSTOMER_AGENT_ID:
                    logger.warning(
                        f"Customer Agent did not confirm rating persistence for {cust_name}; "
                        "skipping direct local persistence because CUSTOMER_AGENT_ID is configured."
                    )
                    persistence_warning = "Customer feedback was generated, but could not be saved to BigQuery."
                else:
                    try:
                        persisted = _local_write_customer_rating(
                            customer_id=cust_id,
                            customer_name=cust_name,
                            rating=rating,
                            description=description,
                            timestamp=now_iso,
                            project_id=PROJECT_ID,
                        )
                        if not persisted:
                            persistence_warning = "Customer feedback was generated, but could not be saved to BigQuery."
                    except Exception as db_err:
                        logger.error(f"Local customer rating persistence failed: {db_err}")
                        persistence_warning = "Customer feedback was generated, but could not be saved to BigQuery."

            rating_event: Dict[str, Any] = {
                "customer_id": cust_id,
                "rating": rating,
                "description": description,
                "timestamp": now_iso,
                "persisted": persisted,
            }
            if persistence_warning:
                rating_event["warning"] = persistence_warning
            self.emit("rating", rating_event)

            if self.stop_requested.is_set():
                self.emit("aborted", {"reason": "Terminated early by user"})
            else:
                self.emit("complete", {"status": "SUCCESS"})

            logger.info(f"Session {self.session_id} finished successfully with score {rating}/5 ({turn_counter} turns)")

        except Exception as e:
            logger.exception(f"Unexpected error in simulation loop {self.session_id}: {e}")
            self.emit(
                "error",
                {
                    "status": "ERROR",
                    "message": _user_friendly_error(e, context="conversation"),
                    "timestamp": time.time(),
                },
            )

        finally:
            self.is_finished = True


# =====================================================================
# Flask HTTP & Streaming Endpoints
# =====================================================================

@app.route("/")
def index():
    """Serves the web dashboard and ensures pre-warmed conversation pool is topped up."""
    ensure_prewarm_pool(PREWARM_POOL_TARGET)
    okf_repo = _normalize_optional_github_repo(os.environ.get("OKF_GITHUB_REPO")) or OKF_GITHUB_REPO
    deploy_key_secret = (
        (os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME") or "").strip()
        or GITHUB_DEPLOY_KEY_SECRET_NAME
    )
    return render_template(
        "index.html",
        project_id=PROJECT_ID,
        okf_github_repo=okf_repo,
        github_deploy_key_secret_name=deploy_key_secret,
    )


@app.after_request
def add_cache_control_headers(response):
    """Ensures responses for API endpoints are never cached by browsers or intermediate proxies."""
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.route("/health")
def health():
    """Cloud Run health check endpoint."""
    return jsonify({
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_sessions": len(SESSIONS),
        "prewarm_pool": get_prewarm_pool_status(),
    })


@app.route("/api/conversation/prewarm", methods=["GET", "POST"])
def prewarm_conversation_endpoint():
    """Triggers or inspects the background conversation pre-warming pool."""
    ensure_prewarm_pool(PREWARM_POOL_TARGET)
    return jsonify({
        "status": "OK",
        "pool": get_prewarm_pool_status(),
    })


@app.route("/api/agent/instructions", methods=["GET"])
@app.route("/api/instructions", methods=["GET"])
@app.route("/api/customer-service/instructions", methods=["GET"])
def get_customer_service_agent_instructions():
    """Retrieves full system instructions including dynamic OKF context from the Customer Service Agent."""
    try:
        instructions_text = ""
        okf_content = ""

        if CUSTOMER_SERVICE_AGENT_ID:
            instructions_text, okf_content = _call_customer_service_instructions_via_agent()
        else:
            cs_agent = _get_local_customer_service_module()
            if cs_agent is None:
                raise RuntimeError("Customer Service Agent is unavailable (CUSTOMER_SERVICE_AGENT_ID unset and local module not found).")
            if hasattr(cs_agent, "get_instructions"):
                instructions_text = cs_agent.get_instructions()
            elif hasattr(cs_agent, "dynamic_instruction_provider"):
                instructions_text = cs_agent.dynamic_instruction_provider(None)
            if hasattr(cs_agent, "fetch_okf_dynamic_context"):
                okf_content = cs_agent.fetch_okf_dynamic_context()
            if not okf_content and instructions_text:
                okf_content = _extract_dynamic_okf_from_instructions(instructions_text)

        if not instructions_text or not str(instructions_text).strip():
            raise RuntimeError("Customer Service Agent returned empty instructions.")

        return jsonify({
            "status": "SUCCESS",
            "instructions": instructions_text,
            "dynamic_context": okf_content or "",
            "has_dynamic_context": bool(okf_content and okf_content.strip()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as e:
        logger.exception(f"Error retrieving agent instructions: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="instructions"),
        }), 503


@app.route("/api/conversation/start", methods=["POST"])
def start_conversation():
    """Initiates a new customer support simulation session using a pre-warmed dialog slot."""
    try:
        data = request.get_json(silent=True) or {}
        pacing = data.get("pacing", "human")
        if pacing not in ("human", "relaxed", "fast", "turbo"):
            pacing = "human"

        session_id = f"sim-{int(time.time())}-{random.randint(1000, 9999)}"
        slot = acquire_prewarmed_slot()
        persona = slot.persona
        if not persona:
            raise RuntimeError("No customer persona available from Customer Agent.")
        was_turn2_prewarmed = slot.turn2_ready.is_set() and slot.turn2_text is not None

        session = SimulationSession(
            session_id=session_id,
            persona=persona,
            pacing=pacing,
            prewarm_slot=slot,
        )
        SESSIONS[session_id] = session
        session.start()

        logger.info(
            f"Initiated new conversation session: {session_id} "
            f"(pacing={pacing}, slot={slot.slot_id}, turn2_prewarmed={was_turn2_prewarmed})"
        )
        return jsonify({
            "status": "STARTED",
            "session_id": session_id,
            "persona": persona,
            "pacing": pacing,
            "prewarmed": True,
            "turn2_prewarmed": was_turn2_prewarmed,
        })
    except Exception as e:
        logger.exception(f"Error starting conversation session: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="conversation_start"),
        }), 503


@app.route("/api/conversation/poll/<session_id>")
def poll_conversation(session_id: str):
    """Polling endpoint as fallback and sync mechanism for live turns."""
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify({"status": "ERROR", "error": "This conversation session was not found or has expired."}), 404

    with session._lock:
        events_copy = list(session.events_history)
        is_done = session.is_finished

    return jsonify({
        "session_id": session_id,
        "is_finished": is_done,
        "events": events_copy,
        "persona": session.persona,
        "pacing": session.pacing,
    })


@app.route("/api/conversation/stream/<session_id>")
def stream_conversation(session_id: str):
    """Server-Sent Events (SSE) streaming endpoint for live simulation turns."""
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify({"status": "ERROR", "error": "This conversation session was not found or has expired."}), 404

    def event_stream():
        import queue as q_mod

        # 1. Immediately replay any events already generated to eliminate race conditions
        with session._lock:
            history_snapshot = list(session.events_history)
            already_done = session.is_finished

        for evt in history_snapshot:
            yield f"id: {evt['id']}\nevent: {evt['type']}\ndata: {json.dumps(evt['data'])}\n\n"

        if already_done and session.events_queue.empty():
            return

        # 2. Stream subsequent events with keep-alives
        idle_counter = 0
        while True:
            try:
                msg = session.events_queue.get(timeout=2.0)
                yield msg
                if session.is_finished and session.events_queue.empty():
                    break
            except q_mod.Empty:
                idle_counter += 1
                yield ": keep-alive\n\n"
                if session.is_finished and session.events_queue.empty():
                    break
                if idle_counter > 60:  # 120s safety limit
                    break
            except GeneratorExit:
                break
            except Exception as stream_err:
                logger.exception(f"Error in SSE stream for session {session_id}: {stream_err}")
                err_payload = {
                    "status": "ERROR",
                    "message": _user_friendly_error(stream_err, context="conversation"),
                    "timestamp": time.time(),
                }
                yield f"event: error\ndata: {json.dumps(err_payload)}\n\n"
                break

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/conversation/stop/<session_id>", methods=["POST"])
def stop_conversation(session_id: str):
    """Aborts an ongoing simulation session immediately."""
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify({"status": "ERROR", "error": "This conversation session was not found or has already ended."}), 404

    session.stop()
    return jsonify({"status": "ABORT_REQUESTED", "session_id": session_id})


@app.route("/api/auditor/run", methods=["POST"])
def run_auditor():
    """Executes the Auditor Agent multi-agent pipeline and refreshes OKF + pre-warmed conversation pool."""
    try:
        global LATEST_AUDIT_REPORT, LATEST_AUDITOR_QUERIES
        report = _invoke_run_audit_pipeline()
        payload_err = _extract_payload_error(report, context="auditor_run")
        if payload_err:
            return jsonify({"status": "ERROR", "error": payload_err}), 502

        queries = report.get("queries")
        if not queries:
            queries = _invoke_get_default_audit_queries()
            report["queries"] = queries
        LATEST_AUDIT_REPORT = report
        LATEST_AUDITOR_QUERIES = queries

        # Refresh local OKF cache (dev mode only) and invalidate pre-warmed dialogs so next conversation uses updated rules
        def _refresh_after_audit():
            if not CUSTOMER_SERVICE_AGENT_ID:
                try:
                    cs_mod = _get_local_customer_service_module()
                    if cs_mod and hasattr(cs_mod, "invalidate_okf_cache"):
                        cs_mod.invalidate_okf_cache(refresh_immediately=True)
                except Exception as okf_err:
                    logger.warning(f"OKF cache refresh note after audit: {okf_err}")
            invalidate_prewarm_pool()

        threading.Thread(target=_refresh_after_audit, daemon=True, name="PostAuditPrewarmRefresh").start()
        return jsonify(report)
    except Exception as e:
        logger.exception(f"Error executing auditor pipeline: {e}")
        return jsonify({"status": "ERROR", "error": _user_friendly_error(e, context="auditor_run")}), 500


@app.route("/api/auditor/queries", methods=["GET"])
def get_auditor_queries():
    """Returns audit queries executed during the current or most recent Auditor Agent run."""
    try:
        has_run = bool(LATEST_AUDITOR_QUERIES)
        queries = LATEST_AUDITOR_QUERIES if has_run else _invoke_get_default_audit_queries()
        timestamp = LATEST_AUDIT_REPORT.get("timestamp") if LATEST_AUDIT_REPORT else None
        return jsonify({
            "status": "SUCCESS",
            "has_run": has_run,
            "timestamp": timestamp,
            "total_queries": len(queries),
            "queries": queries,
        })
    except Exception as e:
        logger.exception(f"Error retrieving auditor queries: {e}")
        return jsonify({"status": "ERROR", "error": _user_friendly_error(e, context="auditor_queries")}), 500


@app.route("/api/customer-analysis/dashboard", methods=["GET"])
def get_customer_analysis_dashboard():
    """Returns static customer sentiment, satisfaction, and product defect/return analysis from Auditor Agent."""
    global CUSTOMER_ANALYSIS_CACHE
    force_refresh = request.args.get("refresh", "false").lower() == "true"

    if not force_refresh and CUSTOMER_ANALYSIS_CACHE is not None:
        resp = jsonify(CUSTOMER_ANALYSIS_CACHE)
        resp.headers["X-Cache"] = "HIT"
        return resp

    try:
        data = _invoke_customer_analysis_dashboard()
        payload_err = _extract_payload_error(data, context="customer_analysis_dashboard")
        if payload_err:
            return jsonify({"status": "ERROR", "error": payload_err}), 502

        is_partial = _is_partial_error_payload(data)
        if not is_partial:
            CUSTOMER_ANALYSIS_CACHE = data
        resp = jsonify(data)
        resp.headers["X-Cache"] = "BYPASS" if is_partial else "MISS"
        return resp
    except Exception as e:
        logger.exception(f"Error computing customer analysis dashboard: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="customer_analysis_dashboard"),
        }), 500


@app.route("/api/customer-analysis/query", methods=["POST"])
def post_customer_analysis_query():
    """Handles natural language customer analysis queries via the Auditor Agent (A2UI 0.9.1)."""
    try:
        req_json = request.get_json(silent=True) or {}
        question = req_json.get("question", "").strip()
        history = req_json.get("history", [])
        if not question:
            return jsonify({"status": "ERROR", "error": "Please enter a question to analyze."}), 400

        result = _invoke_customer_analysis_query(question, history=history)
        payload_err = _extract_payload_error(result, context="customer_analysis_query")
        if payload_err:
            return jsonify({"status": "ERROR", "error": payload_err}), 502

        return jsonify(result)
    except Exception as e:
        logger.exception(f"Error handling customer analysis dynamic query: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="customer_analysis_query"),
        }), 500


def prewarm_tab_caches():
    """Warms Tab 1 dialog pool, Tab 2 (Analytics), and Tab 3 (Customer Analysis) caches in background daemon thread on startup."""
    # Immediately trigger the 2-slot conversation pre-warm pool in the background
    try:
        ensure_prewarm_pool(PREWARM_POOL_TARGET)
    except Exception as e:
        logger.warning(f"[Startup Warmup] Error starting dialog prewarm pool: {e}")

    def _worker():
        global ANALYTICS_SUMMARY_CACHE, ANALYTICS_CHARTS_CACHE, CUSTOMER_ANALYSIS_CACHE
        logger.info("[Startup Warmup] Pre-warming background caches for Tab 2 & Tab 3 via Auditor Agent...")
        try:
            summary_data = _invoke_analytics_summary()
            if not _extract_payload_error(summary_data, context="analytics_summary") and not _is_partial_error_payload(summary_data):
                ANALYTICS_SUMMARY_CACHE = summary_data
                logger.info("[Startup Warmup] Analytics summary cache pre-warmed successfully.")
        except Exception as e:
            logger.warning(f"[Startup Warmup] Error pre-warming analytics summary: {e}")

        try:
            charts_data = _invoke_analytics_charts()
            if not _extract_payload_error(charts_data, context="analytics_charts") and not _is_partial_error_payload(charts_data):
                ANALYTICS_CHARTS_CACHE = charts_data
                logger.info("[Startup Warmup] Analytics charts cache pre-warmed successfully.")
        except Exception as e:
            logger.warning(f"[Startup Warmup] Error pre-warming analytics charts: {e}")

        try:
            ca_data = _invoke_customer_analysis_dashboard()
            if not _extract_payload_error(ca_data, context="customer_analysis_dashboard") and not _is_partial_error_payload(ca_data):
                CUSTOMER_ANALYSIS_CACHE = ca_data
                logger.info("[Startup Warmup] Customer analysis cache pre-warmed successfully.")
        except Exception as e:
            logger.warning(f"[Startup Warmup] Error pre-warming customer analysis: {e}")

        logger.info("[Startup Warmup] Background cache pre-warm completed.")

    thread = threading.Thread(target=_worker, daemon=True, name="StartupCachePrewarmThread")
    thread.start()


@app.route("/api/analytics/summary")
def analytics_summary():
    """Returns top-level KPIs for the analytics dashboard via Auditor Agent with caching until manual refresh."""
    global ANALYTICS_SUMMARY_CACHE
    force_refresh = request.args.get("refresh", "false").lower() == "true"

    if not force_refresh and ANALYTICS_SUMMARY_CACHE is not None:
        resp = jsonify(ANALYTICS_SUMMARY_CACHE)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Cache"] = "HIT"
        return resp

    try:
        data = _invoke_analytics_summary()
        payload_err = _extract_payload_error(data, context="analytics_summary")
        if payload_err:
            return jsonify({"status": "ERROR", "error": payload_err}), 502

        is_partial = _is_partial_error_payload(data)
        if not is_partial:
            ANALYTICS_SUMMARY_CACHE = data
        resp = jsonify(data)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Cache"] = "BYPASS" if is_partial else "MISS"
        return resp
    except Exception as e:
        logger.exception(f"Error computing analytics summary: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="analytics_summary"),
        }), 500


@app.route("/api/analytics/charts")
def analytics_charts():
    """Returns chart datasets for Chart.js in Tab 2 via Auditor Agent with caching until manual refresh."""
    global ANALYTICS_CHARTS_CACHE
    force_refresh = request.args.get("refresh", "false").lower() == "true"

    if not force_refresh and ANALYTICS_CHARTS_CACHE is not None:
        resp = jsonify(ANALYTICS_CHARTS_CACHE)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Cache"] = "HIT"
        return resp

    try:
        data = _invoke_analytics_charts()
        payload_err = _extract_payload_error(data, context="analytics_charts")
        if payload_err:
            return jsonify({"status": "ERROR", "error": payload_err}), 502

        is_partial = _is_partial_error_payload(data)
        if not is_partial:
            ANALYTICS_CHARTS_CACHE = data
        resp = jsonify(data)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Cache"] = "BYPASS" if is_partial else "MISS"
        return resp
    except Exception as e:
        logger.exception(f"Error computing analytics charts: {e}")
        return jsonify({
            "status": "ERROR",
            "error": _user_friendly_error(e, context="analytics_charts"),
        }), 500


# Start the background cache warmup daemon on server startup
prewarm_tab_caches()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False)
