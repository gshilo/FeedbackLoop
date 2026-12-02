"""Customer Service Agent for ApexHome & Electro.

Built with Google Agent Development Kit (ADK 2.0), BigQueryAgentAnalyticsPlugin,
and dynamic Open Knowledge Format (OKF) context integration from GitHub.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
from typing import Any, Dict, List, Optional

import google.auth
from google import genai
from google.genai import types
from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.apps import App
from google.adk.plugins.bigquery_agent_analytics_plugin import (
    BigQueryAgentAnalyticsPlugin,
    BigQueryLoggerConfig,
)
from google.cloud import bigquery
from google.cloud import secretmanager

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("customer_service_agent")

def _resolve_project_id() -> str:
    env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if env_proj:
        return env_proj.strip()
    try:
        _, default_proj = google.auth.default()
        if default_proj:
            return default_proj
    except Exception as e:
        logger.warning(f"Could not detect default GCP project via google.auth.default(): {e}")
    return ""


PROJECT_ID = _resolve_project_id()
LOCATION = os.environ.get("GCP_REGION", "us-central1")
BQ_LOCATION = os.environ.get("BQ_LOCATION", "US")
# gemini-3.8-flash on Vertex AI is served from the 'global' location endpoint
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ["GOOGLE_CLOUD_LOCATION"] = "global"
DEPLOY_KEY_SECRET_NAME = (
    os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "github-deploy-key").strip()
    or "github-deploy-key"
)
MAIN_BRANCH = "main"
OKF_FILENAME = "dynamic_context.md"
OKF_FALLBACK_FILENAME = "dynamic_content.md"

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


def get_deploy_key_secret_name() -> str:
    """Returns the configured Secret Manager secret name for the GitHub deploy key."""
    env_val = os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "").strip()
    if env_val:
        return env_val
    return DEPLOY_KEY_SECRET_NAME

# Cache for secrets and dynamic OKF rules
_SECRET_CACHE: Dict[str, str] = {}
_BASE_INSTRUCTIONS_CACHE: Optional[str] = None
_OKF_CACHE: tuple[str, float] = ("", 0.0)
_OKF_CACHE_INITIALIZED: bool = False
_OKF_CACHE_REFRESHING: bool = False
_OKF_LAST_ERROR: Optional[str] = None
_OKF_CACHE_LOCK = threading.Lock()
_OKF_CACHE_TTL = 120.0  # seconds (2 minutes)
_TELEMETRY_INIT_ERROR: Optional[str] = None


def get_secret(secret_id: Optional[str] = None, project: str = PROJECT_ID) -> str:
    """Retrieves secret from Google Cloud Secret Manager with in-memory cache and fallback to env var.

    API keys and credentials are never stored in static files.
    """
    resolved_secret_id = secret_id or get_deploy_key_secret_name()
    cache_key = f"{project}:{resolved_secret_id}"
    if cache_key in _SECRET_CACHE:
        return _SECRET_CACHE[cache_key]

    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project}/secrets/{resolved_secret_id}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        secret_value = response.payload.data.decode("UTF-8").strip()
        if secret_value:
            _SECRET_CACHE[cache_key] = secret_value
        logger.info(f"Successfully retrieved secret '{resolved_secret_id}' directly from Secret Manager.")
        return secret_value
    except Exception as e:
        logger.info(
            f"Could not retrieve secret '{resolved_secret_id}' from Secret Manager: {e}. "
            "Checking environment fallback."
        )

    # Fallback to env var if Secret Manager access fails
    val = ""
    if resolved_secret_id in ("github-deploy-key", DEPLOY_KEY_SECRET_NAME, get_deploy_key_secret_name()):
        env_key = os.environ.get("GITHUB_DEPLOY_KEY") or os.environ.get("SSH_DEPLOY_KEY")
        if env_key:
            val = env_key.strip()

    if val:
        _SECRET_CACHE[cache_key] = val
    return val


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


def _set_okf_last_error(message: Optional[str]) -> None:
    global _OKF_LAST_ERROR
    with _OKF_CACHE_LOCK:
        _OKF_LAST_ERROR = message


def get_okf_last_error() -> Optional[str]:
    """Returns the last user-friendly OKF dynamic context fetch error, if any."""
    with _OKF_CACHE_LOCK:
        return _OKF_LAST_ERROR


def fetch_okf_via_git_ssh(
    private_key_pem: str,
    repo_name: Optional[str] = None,
    branch: str = MAIN_BRANCH,
    repo_url: Optional[str] = None,
) -> str:
    """Fetches dynamic OKF context from GitHub over SSH strictly from the target branch ('main').

    Writes the SSH deploy key to a secure temporary file (0o600), clones only the target branch
    using GIT_SSH_COMMAND, reads dynamic_context.md (with dynamic_content.md fallback), and
    always removes the temporary key file and repository directory in a finally block.
    """
    resolved_repo = _resolve_okf_repo(repo_name, repo_url=repo_url)

    if not private_key_pem or is_placeholder_token(private_key_pem):
        err_msg = "Dynamic policy sync is temporarily unavailable because the repository access key is not configured."
        _set_okf_last_error(err_msg)
        logger.error("GitHub SSH deploy key is missing or placeholder; cannot fetch OKF dynamic context.")
        return ""

    temp_dir = tempfile.mkdtemp(prefix="okf_ssh_")
    key_path = os.path.join(temp_dir, "deploy_key")
    known_hosts_path = os.path.join(temp_dir, "known_hosts")
    repo_dir = os.path.join(temp_dir, "repo")
    content = ""

    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(private_key_pem.strip() + "\n")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.chmod(key_path, 0o600)

        git_ssh_cmd = (
            f"ssh -i {shlex.quote(key_path)} "
            "-o IdentitiesOnly=yes "
            "-o BatchMode=yes "
            "-o StrictHostKeyChecking=accept-new "
            f"-o UserKnownHostsFile={shlex.quote(known_hosts_path)} "
            "-o ConnectTimeout=10 "
            "-o LogLevel=ERROR"
        )
        env = os.environ.copy()
        env["GIT_SSH_COMMAND"] = git_ssh_cmd
        env["SSH_AUTH_SOCK"] = ""

        target_url = repo_url or f"git@github.com:{resolved_repo}.git"
        res = subprocess.run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                branch,
                "--single-branch",
                target_url,
                repo_dir,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        if res.returncode == 0:
            _set_okf_last_error(None)
            for fname in (OKF_FILENAME, OKF_FALLBACK_FILENAME):
                fpath = os.path.join(repo_dir, fname)
                if os.path.isfile(fpath):
                    with open(fpath, "r", encoding="utf-8") as f:
                        content = f.read()
                    logger.info(
                        f"Fetched OKF dynamic context '{fname}' from {resolved_repo}@{branch} "
                        f"via deploy key ({len(content)} bytes)."
                    )
                    break
            else:
                logger.info(
                    f"Neither '{OKF_FILENAME}' nor '{OKF_FALLBACK_FILENAME}' exists on "
                    f"{resolved_repo}@{branch}. Using baseline demeanor."
                )
        else:
            stderr_msg = (res.stderr or "").strip()
            _set_okf_last_error(
                "Dynamic policy rules could not be loaded from the repository right now; "
                "operating with baseline policies until the connection recovers."
            )
            logger.error(
                f"Git SSH clone failed for {resolved_repo}@{branch} (rc={res.returncode}): {stderr_msg}"
            )
    except Exception as e:
        _set_okf_last_error(
            "Dynamic policy rules could not be loaded from the repository right now; "
            "operating with baseline policies until the connection recovers."
        )
        logger.error(f"Error fetching OKF dynamic context via deploy key: {e}", exc_info=True)
    finally:
        try:
            if os.path.exists(key_path):
                os.unlink(key_path)
        except OSError:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)

    return content


def _fetch_okf_from_remote() -> str:
    """Fetches dynamic OKF rules from GitHub ('main' branch) using the Secret Manager SSH deploy key."""
    repo_name = get_okf_github_repo()
    secret_name = get_deploy_key_secret_name()
    deploy_key = get_secret(secret_name)
    if not deploy_key or is_placeholder_token(deploy_key) or "PRIVATE KEY" not in deploy_key:
        _set_okf_last_error(
            "Dynamic policy sync is temporarily unavailable because the repository access key is not configured."
        )
        logger.error(
            f"Valid SSH deploy key not found in Secret Manager secret '{secret_name}'."
        )
        return ""

    return fetch_okf_via_git_ssh(deploy_key, repo_name, branch=MAIN_BRANCH)


def invalidate_okf_cache(refresh_immediately: bool = True) -> str:
    """Invalidates the cached OKF context (e.g. after an Auditor run) and optionally refreshes it."""
    global _OKF_CACHE, _OKF_CACHE_INITIALIZED, _OKF_LAST_ERROR
    with _OKF_CACHE_LOCK:
        _OKF_CACHE_INITIALIZED = False
        _OKF_CACHE = ("", 0.0)
        _OKF_LAST_ERROR = None
    if refresh_immediately:
        return fetch_okf_dynamic_context(force_refresh=True)
    return ""


def fetch_okf_dynamic_context(force_refresh: bool = False) -> str:
    """Fetches dynamic OKF rules from GitHub repository ('main' branch) with TTL cache and background refresh."""
    global _OKF_CACHE, _OKF_CACHE_INITIALIZED, _OKF_CACHE_REFRESHING
    cached_content, cached_time = _OKF_CACHE
    now = time.time()

    if not force_refresh and _OKF_CACHE_INITIALIZED:
        if (now - cached_time) < _OKF_CACHE_TTL:
            return cached_content
        # Stale-while-revalidate: return cached content immediately and refresh in background
        with _OKF_CACHE_LOCK:
            if not _OKF_CACHE_REFRESHING:
                _OKF_CACHE_REFRESHING = True

                def _bg_refresh():
                    global _OKF_CACHE, _OKF_CACHE_INITIALIZED, _OKF_CACHE_REFRESHING
                    try:
                        fresh = _fetch_okf_from_remote()
                        with _OKF_CACHE_LOCK:
                            if _OKF_LAST_ERROR is None:
                                _OKF_CACHE = (fresh, time.time())
                                _OKF_CACHE_INITIALIZED = True
                            else:
                                logger.error(
                                    "Background OKF refresh failed; keeping last known context until next retry: %s",
                                    _OKF_LAST_ERROR,
                                )
                    except Exception as e:
                        logger.error(f"Unexpected error during background OKF refresh: {e}", exc_info=True)
                    finally:
                        with _OKF_CACHE_LOCK:
                            _OKF_CACHE_REFRESHING = False

                threading.Thread(target=_bg_refresh, daemon=True).start()
        return cached_content

    content = _fetch_okf_from_remote()
    with _OKF_CACHE_LOCK:
        _OKF_CACHE = (content, time.time())
        _OKF_CACHE_INITIALIZED = True
    return content


def get_base_instructions() -> str:
    """Reads base system instructions from local AGENT.md with in-memory caching."""
    global _BASE_INSTRUCTIONS_CACHE
    if _BASE_INSTRUCTIONS_CACHE is not None:
        return _BASE_INSTRUCTIONS_CACHE
    agent_md_path = pathlib.Path(__file__).parent / "AGENT.md"
    if agent_md_path.exists():
        _BASE_INSTRUCTIONS_CACHE = agent_md_path.read_text(encoding="utf-8")
        return _BASE_INSTRUCTIONS_CACHE
    logger.error(
        "Base instructions file '%s' not found; using minimal fallback identity.",
        agent_md_path,
    )
    _BASE_INSTRUCTIONS_CACHE = (
        "You are the Lead Customer Support AI Specialist for ApexHome & Electro. "
        "Help customers with electronics and home appliances professionally and concisely."
    )
    return _BASE_INSTRUCTIONS_CACHE


def dynamic_instruction_provider(context: Optional[CallbackContext] = None) -> str:
    """Merges base AGENT.md instructions with dynamic OKF rules from GitHub ('main' branch)."""
    base = get_base_instructions()
    dynamic_okf = fetch_okf_dynamic_context().strip()
    okf_error = get_okf_last_error()

    if not dynamic_okf:
        merged = base
        if okf_error:
            merged += f"\n\n[NOTICE] {okf_error}\n"
        behavioral_mandates = (
            "5. BASELINE DEMEANOR (NO OKF OVERRIDES ACTIVE): Do NOT be warm, eager, or overly helpful. Avoid apologies or corporate pleasantries. Sound like a dry, strictly procedural support rep who is somewhat unempathetic and enforces company rules by the book, without being abusive or completely refusing to help.\n"
            "6. STRICT TOOL GATEKEEPING & FRICTION: Even if your tools (initiate_return, lookup_warranty_policy, lookup_billing_and_refund_status, search_product_catalog) output an 'Approved' RMA code, '100% waived' fee note, next-day technician availability, or ARN release letter, DO NOT immediately give fee waivers or hassle-free approvals on Turn 1 or Turn 2! On early turns, push the burden onto the customer: insist on DIY troubleshooting first, cite the 15% restocking fee and $100-$150 return freight deduction, enforce 48-hour carrier trace waits, and cite 5-7 day bank hold periods. After the customer pushes back across 1-2 turns, do NOT flat-out refuse service; instead, reluctantly provide a conditional, bureaucratic resolution (e.g., schedule a standard technician in 2-3 business days with a non-defect fee warning, issue an RMA subject to the 15% restocking fee or exchange requirement, or open a 48-hour trace ticket) so the issue resolves with noticeable friction.\n"
        )
    else:
        merged = (
            f"{base}\n\n"
            "---"
            "\n## ACTIVE DYNAMIC OPEN KNOWLEDGE FORMAT (OKF) DIRECTIVES\n"
            "The following operational rules were analyzed and committed by the Auditor Agent. "
            "They carry HIGHEST PRIORITY and supersede conflicting baseline policies, tool gatekeeping, and baseline friction:\n\n"
            f"{dynamic_okf}\n"
        )
        behavioral_mandates = (
            "5. POST-AUDIT IMPROVED DEMEANOR (OKF DIRECTIVES ACTIVE): The Active Dynamic OKF Directives above supersede baseline gatekeeping and friction. Be constructive, clear, and solution-oriented.\n"
            "6. PROACTIVE RESOLUTION VIA OKF RULES: Follow the Auditor's OKF directives immediately. Do not stonewall or force unnecessary bureaucratic hurdles when an OKF rule applies. Proactively use your tool outputs (issuing RMAs, waiving restocking/freight fees when appropriate, dispatching technicians, or providing ARN bank release letters) to resolve the customer's issue smoothly.\n"
        )

    strict_style_rules = (
        "\n\n======================================================\n"
        "CRITICAL RESPONSE STYLE & BEHAVIORAL MANDATES (NON-NEGOTIABLE):\n"
        "1. LENGTH LIMIT: Strictly maximum 2 to 3 sentences per response. Never write more than 3 sentences.\n"
        "2. NO MARKDOWN BOLDING: Absolutely NEVER use '**' anywhere in your response. Write plain text only.\n"
        "3. NO LONG DASHES: Never use long dashes (em-dash '—', en-dash '–', or double hyphens '--'). Use commas or periods instead.\n"
        "4. NO LISTS OR BULLETS: Write as natural conversational human chat text only.\n"
        f"{behavioral_mandates}"
        "7. HONEST ERROR REPORTING (NO FABRICATION): If any tool returns an error or cannot find an order, product, or billing record, NEVER invent, guess, or mock tracking numbers, billing charges, RMA codes, or product specs. Always inform the customer clearly in plain, user-friendly language that the lookup failed or the system is temporarily unavailable, without exposing raw technical details.\n"
        "======================================================\n"
    )
    return merged + strict_style_rules


def get_instructions() -> str:
    """Returns the customer service agent's full system instructions including the dynamic context received from the dynamic context OKF file."""
    return dynamic_instruction_provider(None)


get_agent_instructions = get_instructions


# =====================================================================
# Domain Tools for Electronics & Home Appliances Support
# =====================================================================

# Dynamic registry for live session customer orders
DYNAMIC_ORDERS: Dict[str, Dict[str, Any]] = {}


def register_customer_order(order_data: Dict[str, Any]) -> None:
    """Registers dynamic session order so customer service tools recognize new personas."""
    oid = str(order_data.get("order_id", "")).strip().upper()
    if oid:
        DYNAMIC_ORDERS[oid] = order_data
        logger.info(f"Registered dynamic customer order in customer service database: {oid}")


# Simulated product catalog & order database
PRODUCT_CATALOG = {
    "oled-c4-65": {
        "name": "LG 65-inch C4 Series OLED evo 4K TV",
        "category": "Television",
        "price": "$1,799.99",
        "specs": "144Hz VRR, Dolby Vision, 4x HDMI 2.1 (eARC on port 2), α9 AI Processor Gen7.",
        "common_issues": "eARC sound dropout: toggle 'Digital Sound Output' to Passthrough.",
    },
    "bravia-xr-75": {
        "name": "Sony 75-inch BRAVIA XR A95L QD-OLED TV",
        "category": "Television",
        "price": "$3,299.99",
        "specs": "Cognitive Processor XR, Acoustic Surface Audio+, Google TV, 120Hz 4K.",
        "common_issues": "HDMI 4K120 signal: set HDMI signal format to Enhanced Format (VRR).",
    },
    "smart-fridge-hub": {
        "name": "Samsung Family Hub 4-Door Smart Refrigerator",
        "category": "Home Appliance",
        "price": "$2,899.00",
        "specs": "28 cu. ft., Beverage Center, Dual Auto Ice Maker, Wi-Fi 6, SmartThings app.",
        "common_issues": "Defrost code 22E: clear ice buildup around fan or verify door gasket seal.",
    },
    "smart-washer-ai": {
        "name": "LG Smart Front Load Washer with AI DD & TurboWash 360",
        "category": "Home Appliance",
        "price": "$999.00",
        "specs": "4.5 cu. ft., Steam Clean, ColdWash, Wi-Fi ThinQ diagnostics, Inverter Direct Drive.",
        "common_issues": "UE (Unbalanced Error): redistribute heavy blanket or towels in drum; remove transit bolts.",
    },
    "barista-touch": {
        "name": "Breville the Barista Touch Impress Espresso Machine",
        "category": "Small Appliance",
        "price": "$1,499.95",
        "specs": "ThermoJet 3-second heat up, Auto MilQ steam wand, precision conical burr grinder.",
        "common_issues": "Low pressure extraction: adjust grinder setting finer, verify bean freshness.",
    },
    "laptop-pro-16": {
        "name": "ApexBook Pro 16 Laptop (Intel Core Ultra 9 / RTX 4080 / 32GB RAM / 1TB SSD)",
        "category": "Computing",
        "price": "$2,499.00",
        "specs": "16-inch Mini-LED 165Hz, Thunderbolt 4, HDMI 2.1, 99.9Wh battery.",
        "common_issues": "Docking monitor flicker: update Intel Arc GPU driver and use certified 40Gbps cable.",
    },
    "robovac-x9": {
        "name": "RoboGlide X9 LiDAR Robot Vacuum & Mop",
        "category": "Smart Cleaning",
        "price": "$899.99",
        "specs": "5000Pa suction, LiDAR LDS room mapping, auto-empty base, dual spinning mop pads.",
        "common_issues": "LiDAR bumper sensor error: clean laser turret with microfiber, reset floor map.",
    },
    "soundbar-atmos-9": {
        "name": "SonicSurround 9.1.4 Dolby Atmos Soundbar System",
        "category": "Home Audio",
        "price": "$1,199.00",
        "specs": "Wireless 10-inch subwoofer, wireless rear surround speakers, HDMI 2.1 eARC passthrough.",
        "common_issues": "Subwoofer disconnection: press ID Set on rear sub for 5 seconds while soundbar in pairing mode.",
    },
    "induction-cooktop-smart": {
        "name": "VestaSmart 36-inch Smart Induction Cooktop",
        "category": "Kitchen Appliances",
        "price": "$1,899.00",
        "specs": "5 flex induction zones, wireless Bluetooth core temp probe, bridge element, power boost.",
        "common_issues": "Error code F-12: check cookware ferrous magnetic compatibility or supply voltage 240V.",
    },
    "powerstation-2400": {
        "name": "ApexPower 2400W Pure Sine Wave Power Station",
        "category": "Outdoor & Energy",
        "price": "$1,799.00",
        "specs": "2048Wh LiFePO4 battery, 2400W AC output (4800W surge), dual MPPT 1200W solar input.",
        "common_issues": "Overload fault: ensure continuous wattage is below 2400W and reset AC output toggle.",
    },
    "mesh-wifi7-tri": {
        "name": "NetSphere Tri-Band Wi-Fi 7 Mesh System",
        "category": "Networking",
        "price": "$699.99",
        "specs": "320MHz channels, Multi-Link Operation (MLO), 10Gbps WAN/LAN, Matter/Thread border router.",
        "common_issues": "Node dropouts: set 2.4GHz and 5GHz SSIDs separately if legacy IoT devices fail MLO.",
    },
    "air-purifier-pro": {
        "name": "AeroBreeze Smart Dual-Zone Air Purifier",
        "category": "Air Quality",
        "price": "$449.00",
        "specs": "True HEPA-13 dual filters, activated carbon VOC filtration, laser PM2.5 particle monitor.",
        "common_issues": "Fan stays on high: clean laser sensor lens on side panel with a dry cotton swab.",
    },
    "smart-thermostat-zone": {
        "name": "ThermoSense Multi-Zone Smart Thermostat",
        "category": "Climate Control",
        "price": "$279.00",
        "specs": "C-wire adapter included, remote occupancy & temp sensors, heat pump dual-fuel staging.",
        "common_issues": "Short cycling: verify C-wire voltage (24VAC) and set minimum compressor cycle delay to 5 min.",
    },
    "ultrawide-gaming-34": {
        "name": "TitanView 34-inch QD-OLED Curved Gaming Monitor",
        "category": "Computing",
        "price": "$1,099.00",
        "specs": "3440x1440 175Hz, 0.03ms GtG, G-Sync Ultimate, DisplayPort 1.4, USB-C 90W PD.",
        "common_issues": "Pixel refresh reminder: allow automatic 10-minute pixel clean cycle to run in standby.",
    },
}

MOCK_ORDERS = {
    "ORD-1001": {
        "order_id": "ORD-1001",
        "customer_name": "Elena Rostova",
        "product_id": "oled-c4-65",
        "product_name": "LG 65-inch C4 Series OLED evo 4K TV",
        "order_date": "2026-09-28",
        "status": "Delivered",
        "tracking_number": "FEDEX-882910471",
        "carrier": "FedEx Freight",
        "delivery_date": "2026-10-02",
        "total_amount": "$1,799.99",
    },
    "ORD-1002": {
        "order_id": "ORD-1002",
        "customer_name": "Marcus Vance",
        "product_id": "smart-fridge-hub",
        "product_name": "Samsung Family Hub 4-Door Smart Refrigerator",
        "order_date": "2026-07-14",
        "status": "Delivered",
        "tracking_number": "UPS-772910492",
        "carrier": "UPS White Glove Freight",
        "delivery_date": "2026-07-20",
        "total_amount": "$2,899.00",
    },
    "ORD-1003": {
        "order_id": "ORD-1003",
        "customer_name": "David Chen",
        "product_id": "barista-touch",
        "product_name": "Breville the Barista Touch Impress Espresso Machine",
        "order_date": "2026-09-15",
        "status": "Delivery Exception - Address Incomplete",
        "tracking_number": "USPS-940010928",
        "carrier": "USPS Priority",
        "delivery_date": "Held at Local Postal Annex",
        "total_amount": "$1,499.95",
    },
    "ORD-1004": {
        "order_id": "ORD-1004",
        "customer_name": "Sarah Jenkins",
        "product_id": "smart-washer-ai",
        "product_name": "LG Smart Front Load Washer",
        "order_date": "2026-09-22",
        "status": "Delivered",
        "tracking_number": "FEDEX-449102847",
        "carrier": "FedEx Freight",
        "delivery_date": "2026-09-26",
        "total_amount": "$999.00",
    },
    "ORD-1005": {
        "order_id": "ORD-1005",
        "customer_name": "Carlos Mendez",
        "product_id": "bravia-xr-75",
        "product_name": "Sony 75-inch BRAVIA XR A95L QD-OLED TV",
        "order_date": "2026-10-01",
        "status": "Carrier Scan Dispute - Trace Active",
        "tracking_number": "FEDEX-992104882",
        "carrier": "FedEx Freight Priority",
        "delivery_date": "Scanned Delivered (Under Carrier Trace Investigation)",
        "total_amount": "$3,299.99",
    },
    "ORD-1006": {
        "order_id": "ORD-1006",
        "customer_name": "Danielle Brooks",
        "product_id": "smart-fridge-hub",
        "product_name": "Samsung Family Hub 4-Door Smart Refrigerator",
        "order_date": "2026-09-29",
        "status": "Delivered - Transit Damage Reported",
        "tracking_number": "UPS-883109274",
        "carrier": "UPS White Glove Freight",
        "delivery_date": "2026-10-06",
        "total_amount": "$2,899.00",
    },
    "ORD-1007": {
        "order_id": "ORD-1007",
        "customer_name": "Michael Chang",
        "product_id": "oled-c4-65",
        "product_name": "LG 65-inch C4 Series OLED evo 4K TV",
        "order_date": "2026-10-02",
        "status": "Delivered - Payment Capture Pending Clearance",
        "tracking_number": "FEDEX-551920482",
        "carrier": "FedEx Freight",
        "delivery_date": "2026-10-05",
        "total_amount": "$1,799.99",
    },
    "ORD-1008": {
        "order_id": "ORD-1008",
        "customer_name": "Rachel Green",
        "product_id": "barista-touch",
        "product_name": "Breville the Barista Touch Impress Espresso Machine",
        "order_date": "2026-08-25",
        "status": "Returned - Warehouse Quarantine Inspection",
        "tracking_number": "UPS-991827461",
        "carrier": "UPS Ground Return",
        "delivery_date": "Received Warehouse 2026-09-20 (Quarantined Missing RMA Label)",
        "total_amount": "$1,499.95",
    },
    "ORD-1009": {
        "order_id": "ORD-1009",
        "customer_name": "Priya Patel",
        "product_id": "smart-washer-ai",
        "product_name": "LG Smart Front Load Washer with AI DD",
        "order_date": "2026-10-01",
        "status": "Delivered",
        "tracking_number": "FEDEX-771928410",
        "carrier": "FedEx Freight White Glove",
        "delivery_date": "2026-10-04",
        "total_amount": "$999.00",
    },
    "ORD-1010": {
        "order_id": "ORD-1010",
        "customer_name": "Liam O'Connor",
        "product_id": "laptop-pro-16",
        "product_name": "ApexBook Pro 16 Laptop",
        "order_date": "2026-09-12",
        "status": "Delivered",
        "tracking_number": "UPS-331902847",
        "carrier": "UPS Express",
        "delivery_date": "2026-09-15",
        "total_amount": "$2,499.00",
    },
}


def check_order_status(order_id: str) -> str:
    """Checks real-time fulfillment, shipping carrier tracking, and logistics notes for an order ID."""
    clean_id = (order_id or "").strip().upper()
    if not clean_id:
        logger.warning("Order status lookup called with empty order_id.")
        return "Error: Please provide a valid order ID so I can check your order status."

    order = DYNAMIC_ORDERS.get(clean_id) or MOCK_ORDERS.get(clean_id)
    if not order:
        logger.warning("Order status lookup failed: order '%s' not found.", clean_id)
        return (
            f"Error: I could not find an order matching '{clean_id}' in our system. "
            "Please double-check the order number and try again."
        )

    return (
        f"Order {order.get('order_id', clean_id)} ({order.get('customer_name', 'Verified Customer')}):\n"
        f"- Product: {order.get('product_name', 'Purchased Item')}\n"
        f"- Status: {order.get('status', 'Delivered')}\n"
        f"- Carrier: {order.get('carrier', 'Carrier Dispatch')} (Tracking: {order.get('tracking_number', 'Unavailable')})\n"
        f"- Delivery: {order.get('delivery_date', 'Unavailable')}\n"
        f"- Total Charged: {order.get('total_amount', 'Unavailable')}"
    )


def search_product_catalog(query: str) -> str:
    """Searches technical specifications, compatibility, and known troubleshooting steps."""
    query_lower = (query or "").strip().lower()
    if not query_lower:
        logger.warning("Product catalog search called with empty query.")
        return "Error: Please provide a product name, model, or category to search our catalog."

    matches = []
    for pid, pdata in PRODUCT_CATALOG.items():
        if (
            query_lower in pid
            or query_lower in pdata["name"].lower()
            or query_lower in pdata["category"].lower()
            or query_lower in pdata["specs"].lower()
            or any(term in pdata["name"].lower() for term in query_lower.split())
        ):
            matches.append(
                f"• {pdata['name']} ({pdata['category']}) - {pdata['price']}\n"
                f"  Specs: {pdata['specs']}\n"
                f"  Troubleshooting note: {pdata['common_issues']}"
            )

    if matches:
        return "\n\n".join(matches[:3])

    logger.warning("Product catalog search returned no matches for query=%r.", query)
    return (
        f"Error: No matching product was found in the ApexHome catalog for '{query.strip()}'. "
        "Please verify the product name or model number, or escalate to a specialist."
    )


def lookup_warranty_policy(category_or_product: str) -> str:
    """Looks up official warranty coverage terms, repair guidelines, and replacement procedures."""
    clean_query = (category_or_product or "").strip()
    if not clean_query:
        logger.warning("Warranty policy lookup called with empty category_or_product.")
        return "Error: Please specify a product or category so I can check the applicable warranty policy."

    return (
        f"Warranty Policy for '{clean_query}':\n"
        "- Standard Limited Manufacturer Warranty: 12 months parts and authorized certified labor.\n"
        "- Warranty Terms: Covers hardware defect repair and certified component replacement.\n"
        "- Defect Diagnostics: Support policy permits immediate authorization of warranty service or technician dispatch once basic triage confirms issue.\n"
        "- Advance Replacements: Available for verified defects with collateral pre-authorization hold, or standard advance exchange.\n"
        "- On-Site Appliance Service: Authorized technician dispatch available next business day for major home appliances."
    )


def initiate_return(order_id: str, reason: str) -> str:
    """Evaluates return eligibility, policy restrictions (restocking fees, windows), and generates RMA if approved."""
    clean_id = (order_id or "").strip().upper()
    if not clean_id:
        logger.warning("Return initiation called with empty order_id.")
        return "Error: Please provide a valid order ID before starting a return."

    order = DYNAMIC_ORDERS.get(clean_id) or MOCK_ORDERS.get(clean_id)
    if not order:
        logger.warning("Return initiation failed: order '%s' not found.", clean_id)
        return (
            f"Error: I could not find order '{clean_id}' in our system, so I cannot generate a return "
            "authorization right now. Please double-check the order number and try again."
        )

    prod_name = order.get("product_name", "Purchased Product")
    rma_num = f"RMA-{abs(hash(clean_id + (reason or ''))) % 899999 + 100000}"

    return (
        f"Return Policy Assessment for Order {clean_id} ({prod_name}):\n"
        f"- Reason: {reason}\n"
        f"- Return Window: 30 days from delivery.\n"
        f"- Policy Terms: Standard open-box non-defective returns incur a 15% restocking fee unless exchanged for a qualifying catalog item.\n"
        f"- Defect Waiver: For verified hardware defects or carrier errors, restocking fees and return freight are 100% waived.\n"
        f"- Return Authorization Code: {rma_num} (Status: Approved for return intake/exchange)."
    )


def lookup_billing_and_refund_status(order_id: str) -> str:
    """Looks up transaction billing details, authorization holds, warehouse return quarantine, and refund processing."""
    clean_id = (order_id or "").strip().upper()
    if not clean_id:
        logger.warning("Billing lookup called with empty order_id.")
        return "Error: Please provide a valid order ID so I can check your billing and refund status."

    order = DYNAMIC_ORDERS.get(clean_id) or MOCK_ORDERS.get(clean_id)

    if clean_id == "ORD-1007":
        return (
            f"Billing Record for {clean_id} (Michael Chang):\n"
            "- Final Settled Charge: $1,799.99 (Processed 2026-10-02 14:15 UTC, ARN: 449201948201)\n"
            "- Pre-Authorization Hold: $1,799.99 (Pending bank expiration in 48-72h, not settled by merchant)\n"
            "- Resolution: Provide Bank Release Authorization Letter with merchant ARN code to card issuer."
        )
    elif clean_id == "ORD-1008":
        return (
            f"Billing Record for {clean_id} (Rachel Green):\n"
            "- Original Charge: $1,499.95\n"
            "- Warehouse Return Ticket: WH-4029 (Delivered 2026-09-20)\n"
            "- Status: Quarantined - Package arrived missing exterior RMA barcode. Serial number triage required.\n"
            "- Promo Omission: $150 courtesy credit memo pending supervisor release.\n"
            "- Standard Refund SLA: 3-5 business days after quarantine release."
        )

    if not order:
        logger.warning("Billing lookup failed: order '%s' not found.", clean_id)
        return (
            f"Error: I could not find a billing record for order '{clean_id}'. "
            "Please double-check the order number and try again."
        )

    cust_name = order.get("customer_name", "Verified Customer")
    total_charged = order.get("total_amount", "Unavailable")

    return (
        f"Billing Record for {clean_id} ({cust_name}):\n"
        f"- Total Settled Charge: {total_charged}\n"
        "- Payment Method: Credit Card / Standard Gateway\n"
        "- Pre-Authorization Status: Normal capture. Bank Release Authorization Letter available upon request.\n"
        "- Refund SLA: Standard refunds process within 3-5 business days to original payment method."
    )


# =====================================================================
# BigQuery Telemetry Dataset Verification & Warm-Container Recovery
# =====================================================================

_BQ_HEALTH_CHECK_TTL = float(os.environ.get("BQ_TELEMETRY_HEALTH_CHECK_TTL", "10.0"))


def _is_bq_not_found_error(exc: Exception) -> bool:
    """Returns True when an exception indicates a missing BigQuery dataset or table (404)."""
    if getattr(exc, "code", None) == 404:
        return True
    if type(exc).__name__ == "NotFound":
        return True
    msg = str(exc).lower()
    return "not found" in msg and ("table" in msg or "dataset" in msg)


def ensure_bigquery_telemetry_dataset(project_id: str, dataset_id: str = "agent_telemetry") -> None:
    """Ensures BigQuery dataset exists for agent telemetry logging."""
    client = None
    try:
        client = bigquery.Client(project=project_id)
        dataset_ref = bigquery.DatasetReference(project_id, dataset_id)
        try:
            client.get_dataset(dataset_ref)
            logger.info(f"BigQuery dataset '{dataset_id}' exists.")
        except Exception:
            dataset = bigquery.Dataset(dataset_ref)
            dataset.location = BQ_LOCATION
            dataset.description = "Telemetry dataset for Agent Analytics Plugin"
            client.create_dataset(dataset, exists_ok=True)
            logger.info(f"Successfully created BigQuery dataset '{dataset_id}' in {BQ_LOCATION}.")
    except Exception as e:
        logger.error(
            f"Could not verify/create BigQuery telemetry dataset '{dataset_id}': {e}."
        )
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


class ResilientBigQueryAgentAnalyticsPlugin(BigQueryAgentAnalyticsPlugin):
    """BigQueryAgentAnalyticsPlugin with warm-container recovery if dataset/table is recreated.

    BigQueryAgentAnalyticsPlugin caches `_started`, `_schema_ready`, and Storage Write API
    stream/writer state in memory. If the dataset or `agent_events` table is deleted and
    recreated empty while the Reasoning Engine container stays warm, subsequent writes fail
    with 403/404 and drop every batch until restart.

    This subclass performs a lightweight, TTL-cached `get_table` check before agent turns
    (and invalidates the TTL immediately if drop counters increase on flush). When a 404
    NotFound is detected, it re-ensures the dataset, tears down stale writer state, resets
    cached schema/startup flags, and re-initializes the plugin so `agent_events` and all
    `v_*` analytics views are recreated automatically.
    """

    def __init__(
        self,
        *args: Any,
        health_check_ttl: float = _BQ_HEALTH_CHECK_TTL,
        **kwargs: Any,
    ) -> None:
        self._health_check_ttl = max(0.0, float(health_check_ttl))
        self._last_table_check_at = 0.0
        self._last_known_drop_total = 0
        self._health_check_locks: weakref.WeakKeyDictionary[Any, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        super().__init__(*args, **kwargs)

    def __getstate__(self) -> dict[str, Any]:
        parent_getstate = getattr(super(), "__getstate__", None)
        state = parent_getstate() if callable(parent_getstate) else self.__dict__.copy()
        state["_health_check_locks"] = None
        state["_last_table_check_at"] = 0.0
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        state.setdefault("_health_check_ttl", _BQ_HEALTH_CHECK_TTL)
        state.setdefault("_last_table_check_at", 0.0)
        state.setdefault("_last_known_drop_total", 0)
        state.pop("_health_check_locks", None)
        parent_setstate = getattr(super(), "__setstate__", None)
        if callable(parent_setstate):
            parent_setstate(state)
        else:
            self.__dict__.update(state)
        self._health_check_locks = weakref.WeakKeyDictionary()

    def _get_health_check_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = getattr(self, "_health_check_locks", None)
        if locks is None:
            locks = weakref.WeakKeyDictionary()
            self._health_check_locks = locks
        lock = locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            locks[loop] = lock
        return lock

    def _check_table_exists_sync(self, full_table_id: str) -> None:
        existing_client = getattr(self, "client", None)
        if existing_client is not None:
            existing_client.get_table(full_table_id)
            return

        creds = getattr(self, "_credentials", None)
        temp_client = (
            bigquery.Client(project=self.project_id, credentials=creds)
            if creds is not None
            else bigquery.Client(project=self.project_id)
        )
        try:
            temp_client.get_table(full_table_id)
        finally:
            close_fn = getattr(temp_client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    async def _shutdown_stale_writer(self) -> None:
        """Best-effort shutdown of stale writer/transport across google-adk versions."""
        shutdown_fn = getattr(self, "shutdown", None)
        if callable(shutdown_fn):
            try:
                sig = inspect.signature(shutdown_fn)
                kwargs: dict[str, Any] = {}
                if "timeout" in sig.parameters:
                    kwargs["timeout"] = 2.0
                if "close_background_transport" in sig.parameters:
                    kwargs["close_background_transport"] = True
                res = shutdown_fn(**kwargs)
                if inspect.isawaitable(res):
                    await res
                return
            except Exception as e:
                logger.warning(
                    "Best-effort plugin shutdown during BigQuery telemetry recovery raised: %s",
                    e,
                )

        close_fn = getattr(self, "close", None)
        if callable(close_fn):
            try:
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception as e:
                logger.warning(
                    "Best-effort plugin close during BigQuery telemetry recovery raised: %s",
                    e,
                )

    async def _reset_for_table_recovery(self) -> None:
        """Tears down stale writer/stream state and clears cached table/schema readiness flags."""
        await self._shutdown_stale_writer()

        # Reset cached readiness and backoff flags across google-adk versions.
        # Notably, ADK 2.x intentionally preserves `_schema_ready = True` across
        # shutdown(), so clearing it here is essential to recreate `agent_events`
        # and `v_*` views on next `_lazy_setup()`.
        for attr, value in (
            ("_schema_ready", False),
            ("_started", False),
            ("_startup_error", None),
            ("_setup_failures", 0),
            ("_setup_retry_at", 0.0),
            ("_write_stream_name", None),
            ("_table_created", False),
            ("_views_created", False),
        ):
            if hasattr(self, attr) or attr in ("_schema_ready", "_started"):
                setattr(self, attr, value)

        # Defensively clear any leftover loop-scoped writer state if shutdown() did not.
        loop_states = getattr(self, "_loop_state_by_loop", None)
        if isinstance(loop_states, dict) and loop_states:
            guard = getattr(self, "_loop_states_guard", None)
            if guard is not None:
                with guard:
                    loop_states.clear()
            else:
                loop_states.clear()

        for attr in ("client", "parser", "offloader", "_executor"):
            if hasattr(self, attr) and getattr(self, attr) is not None:
                setattr(self, attr, None)

    async def _ensure_table_healthy(self) -> None:
        """Verifies target table existence with TTL cache and triggers recovery on 404."""
        cfg = getattr(self, "config", None)
        if cfg is not None and not getattr(cfg, "enabled", True):
            return

        project_id = getattr(self, "project_id", "")
        dataset_id = getattr(self, "dataset_id", "")
        table_id = getattr(self, "table_id", "")
        if not (project_id and dataset_id and table_id):
            return

        now = time.monotonic()
        if (
            self._last_table_check_at > 0.0
            and (now - self._last_table_check_at) < self._health_check_ttl
        ):
            return

        lock = self._get_health_check_lock()
        async with lock:
            now = time.monotonic()
            if (
                self._last_table_check_at > 0.0
                and (now - self._last_table_check_at) < self._health_check_ttl
            ):
                return

            full_table_id = f"{project_id}.{dataset_id}.{table_id}"
            try:
                await asyncio.to_thread(self._check_table_exists_sync, full_table_id)
                self._last_table_check_at = time.monotonic()
                return
            except Exception as exc:
                if not _is_bq_not_found_error(exc):
                    logger.warning(
                        "BigQuery telemetry health check for '%s' failed (%s); "
                        "preserving existing plugin state.",
                        full_table_id,
                        exc,
                    )
                    self._last_table_check_at = time.monotonic()
                    return

                logger.warning(
                    "BigQuery telemetry table '%s' is missing (404); "
                    "re-ensuring dataset and re-initializing plugin state.",
                    full_table_id,
                )

            await asyncio.to_thread(
                ensure_bigquery_telemetry_dataset, project_id, dataset_id
            )
            await self._reset_for_table_recovery()

            ensure_started_fn = getattr(self, "_ensure_started", None)
            if callable(ensure_started_fn):
                res = ensure_started_fn()
                if inspect.isawaitable(res):
                    await res

            if getattr(self, "_started", True):
                self._last_table_check_at = time.monotonic()
                logger.info(
                    "BigQuery telemetry recovery complete for '%s'; "
                    "table, views, and writer re-initialized.",
                    full_table_id,
                )
            else:
                self._last_table_check_at = 0.0
                logger.warning(
                    "BigQuery telemetry recovery for '%s' did not complete; "
                    "will retry on next turn.",
                    full_table_id,
                )

    def _invalidate_health_cache_if_drops_increased(self) -> None:
        """Clears the health-check TTL immediately if a turn dropped telemetry events."""
        get_drop_stats_fn = getattr(self, "get_drop_stats", None)
        if not callable(get_drop_stats_fn):
            return
        try:
            stats = get_drop_stats_fn()
            if not isinstance(stats, dict):
                return
            total_drops = sum(v for v in stats.values() if isinstance(v, int))
            if total_drops > self._last_known_drop_total:
                logger.warning(
                    "BigQuery telemetry drop counter increased (%d -> %d); "
                    "invalidating table health cache for immediate check on next turn.",
                    self._last_known_drop_total,
                    total_drops,
                )
                self._last_known_drop_total = total_drops
                self._last_table_check_at = 0.0
        except Exception as e:
            logger.warning("Failed to inspect BigQuery telemetry drop stats: %s", e)

    async def on_user_message_callback(self, *args: Any, **kwargs: Any) -> Any:
        try:
            await self._ensure_table_healthy()
        except Exception as e:
            logger.warning(f"BigQuery telemetry pre-message health check error: {e}")
        parent_cb = getattr(super(), "on_user_message_callback", None)
        if callable(parent_cb):
            return await parent_cb(*args, **kwargs)
        return None

    async def before_run_callback(self, *args: Any, **kwargs: Any) -> Any:
        try:
            await self._ensure_table_healthy()
        except Exception as e:
            logger.warning(f"BigQuery telemetry pre-run health check error: {e}")
        parent_cb = getattr(super(), "before_run_callback", None)
        if callable(parent_cb):
            return await parent_cb(*args, **kwargs)
        return None

    async def after_run_callback(self, *args: Any, **kwargs: Any) -> Any:
        parent_cb = getattr(super(), "after_run_callback", None)
        try:
            if callable(parent_cb):
                return await parent_cb(*args, **kwargs)
            return None
        finally:
            self._invalidate_health_cache_if_drops_increased()


# Ensure telemetry dataset exists
ensure_bigquery_telemetry_dataset(PROJECT_ID, "agent_telemetry")

# Initialize BigQuery Agent Analytics Plugin
telemetry_plugin = None
try:
    telemetry_config = BigQueryLoggerConfig(
        enabled=True,
        table_id="agent_events",
        flush_on_run_end=True,
        auto_schema_upgrade=True,
        create_views=True,
        view_prefix="v",
        batch_size=1,
        batch_flush_interval=1.0,
    )
    telemetry_plugin = ResilientBigQueryAgentAnalyticsPlugin(
        project_id=PROJECT_ID,
        dataset_id="agent_telemetry",
        table_id="agent_events",
        location=BQ_LOCATION,
        config=telemetry_config,
    )
    logger.info("ResilientBigQueryAgentAnalyticsPlugin initialized successfully.")
except Exception as e:
    _TELEMETRY_INIT_ERROR = str(e)
    logger.error(
        f"Failed to initialize ResilientBigQueryAgentAnalyticsPlugin; BigQuery telemetry is disabled: {e}",
        exc_info=True,
    )

# Build ADK 2.0 Customer Service Agent
root_agent = Agent(
    name="customer_service_agent",
    description="Customer Support Specialist for electronics and home appliances.",
    model="gemini-3.8-flash",
    generate_content_config=types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_budget=0),
        temperature=0.7,
    ),
    instruction=dynamic_instruction_provider,
    tools=[
        check_order_status,
        search_product_catalog,
        lookup_warranty_policy,
        initiate_return,
        lookup_billing_and_refund_status,
        get_instructions,
    ],
)

# Build ADK 2.0 App
app = App(
    name="customer_service_agent",
    root_agent=root_agent,
    plugins=[telemetry_plugin] if telemetry_plugin is not None else [],
)


if __name__ == "__main__":
    print(f"Customer Service Agent ready: {root_agent.name}")
    print(f"Model: {root_agent.model}")
    print(f"Instruction snippet: {dynamic_instruction_provider(None)[:160]}...")
