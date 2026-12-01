"""Customer Simulator Agent for electronics and home appliances support.

Built with Google Agent Development Kit (ADK 2.0), powered by Gemini 3.8 Flash (gemini-3.8-flash).
Generates live, highly varied customer personas, issues, and multi-turn human dialogues
on every conversation trigger, with realistic human pacing and automated post-conversation
feedback persistence to BigQuery (dataset 'demo', table 'customer_ratings').
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import google.auth
from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.apps import App
from google.cloud import bigquery, secretmanager
from google import genai
from google.genai import types

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("customer_agent")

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
DATASET_ID = "demo"
DATASET_LOCATION = "US"
TABLE_ID = "customer_ratings"
MODEL_NAME = "gemini-3.8-flash"
# gemini-3.8-flash on Vertex AI is served from the 'global' location endpoint
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ["GOOGLE_CLOUD_LOCATION"] = "global"


_SECRET_CACHE: Dict[str, str] = {}
_GENAI_CLIENT: Optional[genai.Client] = None
_BQ_TABLE_VERIFIED: bool = False


def get_secret(secret_id: str, project: str = PROJECT_ID) -> str:
    """Retrieves secret from Google Cloud Secret Manager with in-memory cache and fallback to env var.

    API keys and credentials are never stored in static files.
    """
    cache_key = f"{project}:{secret_id}"
    if cache_key in _SECRET_CACHE:
        return _SECRET_CACHE[cache_key]

    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project}/secrets/{secret_id}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        secret_value = response.payload.data.decode("UTF-8").strip()
        if secret_value:
            _SECRET_CACHE[cache_key] = secret_value
        logger.info(f"Retrieved secret '{secret_id}' directly from Secret Manager.")
        return secret_value
    except Exception as e:
        logger.warning(f"Could not retrieve secret '{secret_id}' from Secret Manager: {e}.")

    # Fallback to env var if secret manager lookup fails
    if secret_id in ("gemini-api-key", "google-api-key"):
        env_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if env_key:
            val = env_key.strip()
            _SECRET_CACHE[cache_key] = val
            return val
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


def ensure_gemini_api_key(project_id: str = PROJECT_ID) -> Optional[str]:
    """Ensures GEMINI_API_KEY / GOOGLE_API_KEY is retrieved directly from Secret Manager.

    Retrieves secret from Google Cloud Secret Manager ('gemini-api-key' or fallback 'google-api-key')
    and populates os.environ dynamically at runtime. The key is never read from or stored in static files.
    """
    existing_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if existing_key and not is_placeholder_token(existing_key):
        return existing_key

    for secret_name in ("gemini-api-key", "google-api-key"):
        val = get_secret(secret_name, project=project_id)
        if val and not is_placeholder_token(val):
            os.environ["GEMINI_API_KEY"] = val
            os.environ["GOOGLE_API_KEY"] = val
            logger.info(f"Dynamically loaded Gemini API key from Secret Manager secret '{secret_name}' (not static files).")
            return val

    logger.warning("No Gemini API key found in Secret Manager ('gemini-api-key') or environment.")
    return None


def _get_genai_client() -> genai.Client:
    """Returns a cached google.genai.Client instance for low-latency connection reuse."""
    global _GENAI_CLIENT
    ensure_gemini_api_key(PROJECT_ID)
    if _GENAI_CLIENT is None:
        _GENAI_CLIENT = genai.Client()
    return _GENAI_CLIENT


# Ensure Gemini API key is loaded into environment from Secret Manager before agent execution
ensure_gemini_api_key(PROJECT_ID)


def _normalize_bq_datetime(timestamp: Optional[str] = None) -> str:
    """Formats a timestamp as naive UTC 'YYYY-MM-DD HH:MM:SS' for BigQuery DATETIME columns.

    BigQuery DATETIME columns reject timezone suffixes ('Z', '+00:00', offsets).
    If timestamp is None or unparseable, defaults to current UTC time.
    """
    if timestamp is not None and str(timestamp).strip():
        raw = str(timestamp).strip()
        try:
            iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            dt = datetime.datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is not None:
                dt = dt.astimezone(datetime.timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            pass
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def ensure_bigquery_ratings_table(project_id: str = PROJECT_ID) -> None:
    """Ensures BigQuery dataset 'demo' (location US) and table 'demo.customer_ratings' exist."""
    global _BQ_TABLE_VERIFIED
    target_project = (project_id or PROJECT_ID or "").strip()
    if not target_project:
        logger.warning(
            "Skipping BigQuery ratings table verification: no GCP project ID configured."
        )
        return

    try:
        client = bigquery.Client(project=target_project)
        dataset_ref = f"{target_project}.{DATASET_ID}"
        dataset = bigquery.Dataset(dataset_ref)
        dataset.location = DATASET_LOCATION
        client.create_dataset(dataset, exists_ok=True)

        table_ref = f"{target_project}.{DATASET_ID}.{TABLE_ID}"
        schema = [
            bigquery.SchemaField("customer_id", "INTEGER", mode="NULLABLE"),
            bigquery.SchemaField("customer_name", "STRING", mode="NULLABLE"),
            bigquery.SchemaField("description", "STRING", mode="NULLABLE"),
            bigquery.SchemaField("rating", "INTEGER", mode="NULLABLE"),
            bigquery.SchemaField("timestamp", "DATETIME", mode="NULLABLE"),
        ]
        table = bigquery.Table(table_ref, schema=schema)
        client.create_table(table, exists_ok=True)
        _BQ_TABLE_VERIFIED = True
        logger.info(f"BigQuery table '{table_ref}' verified.")
    except Exception as e:
        logger.warning(
            f"Could not verify/create BigQuery table '{target_project}.{DATASET_ID}.{TABLE_ID}': {e}. "
            "Will retry on rating write."
        )


# Ensure dataset and table exist on startup (gracefully no-ops offline)
ensure_bigquery_ratings_table(PROJECT_ID)


def write_customer_rating_to_bigquery(
    customer_id: int,
    customer_name: str,
    rating: int,
    description: str,
    timestamp: Optional[str] = None,
    project_id: str = PROJECT_ID,
) -> Dict[str, Any]:
    """Inserts a customer evaluation row into BigQuery table `{project_id}.demo.customer_ratings`."""
    target_project = (project_id or PROJECT_ID or "").strip()
    table_ref = f"{target_project}.{DATASET_ID}.{TABLE_ID}" if target_project else f"{DATASET_ID}.{TABLE_ID}"

    try:
        safe_customer_id = int(customer_id)
        safe_rating = max(1, min(5, int(rating)))
    except (ValueError, TypeError) as val_err:
        logger.error(f"Invalid rating payload for BigQuery write: {val_err}")
        return {
            "status": "error",
            "destination": "bigquery",
            "table": table_ref,
            "error": f"Invalid numeric field: {val_err}",
            "user_message": "Unable to save your feedback rating because the rating details are invalid.",
        }

    normalized_ts = _normalize_bq_datetime(timestamp)
    row = {
        "customer_id": safe_customer_id,
        "customer_name": str(customer_name),
        "description": str(description),
        "rating": safe_rating,
        "timestamp": normalized_ts,
    }

    if not target_project:
        err_msg = "No GCP project ID configured for BigQuery write."
        logger.error(f"Could not write rating to BigQuery '{table_ref}': {err_msg}")
        return {
            "status": "error",
            "destination": "bigquery",
            "table": table_ref,
            "error": err_msg,
            "user_message": "Unable to save your feedback rating right now due to a service configuration issue.",
        }

    try:
        if not _BQ_TABLE_VERIFIED:
            ensure_bigquery_ratings_table(target_project)

        client = bigquery.Client(project=target_project)
        errors = client.insert_rows_json(table_ref, [row])
        if errors:
            logger.error(
                f"BigQuery insert errors for '{table_ref}': {errors}. Data: {row}"
            )
            return {
                "status": "error",
                "destination": "bigquery",
                "table": table_ref,
                "error": str(errors),
                "errors": errors,
                "user_message": "Unable to save your feedback rating right now due to a temporary storage error. Please try again shortly.",
            }

        logger.info(
            f"Persisted rating ({safe_rating}/5) for {row['customer_name']} at {normalized_ts} "
            f"to BigQuery {table_ref}."
        )
        return {
            "status": "success",
            "destination": "bigquery",
            "table": table_ref,
            "row": row,
        }
    except Exception as e:
        logger.error(
            f"Could not write rating to BigQuery '{table_ref}': {e}. Data: {row}",
            exc_info=True,
        )
        return {
            "status": "error",
            "destination": "bigquery",
            "table": table_ref,
            "error": str(e),
            "user_message": "Unable to save your feedback rating right now due to a temporary storage error. Please try again shortly.",
        }


# =====================================================================
# Seed Dimensions & Diversification Controls for Live Generation
# =====================================================================

CATEGORY_SEEDS = [
    "Hardware Malfunction & Diagnostics",
    "Delivery Delay, Carrier Trace & False Delivery Scan",
    "Payment, Duplicate Pre-Auth Hold & Ledger Dispute",
    "Return Policy & Restocking Fee Dispute",
    "Technical Setup, Handshake & Compatibility",
    "Warranty Service SLA & Repair Center Turnaround",
    "Damaged Freight, Crushed Carton & Exterior Dents",
    "Missing Critical Cables & Subassembly Parts",
    "Smart Connectivity, Wi-Fi 7 & Matter/Thread Pairing",
    "Installation Failure & Contractor Workmanship",
    "Noise, Acoustic Whine & Motor Vibration",
    "Overheating, Thermal Throttling & Fan Sensor Trip",
    "Power Delivery, Solar Input & Battery Management",
    "Water Leakage, Drain Pump Blockage & Seal Breakdown",
    "Price Protection Guarantee & Promotional Code Omission",
    "Display Artifacts, VRR Frame Sync & Dead Pixels",
    "Open-Box Unit With Previous Owner Account Locked",
    "Gift Recipient Warranty Transfer & Receipt Lookup",
    "App Sensor Calibration & False Environmental Alarms",
    "Firmware Brick & Bootloop After Automatic OTA Update",
]

PRODUCT_DOMAIN_SEEDS = [
    "Smart French Door Refrigerator with dual auto icemaker and Family Hub touchscreen",
    "Flagship 65-inch / 77-inch 4K OLED / QD-OLED TV with 144Hz VRR and eARC",
    "Smart Front-Load Direct Drive Inverter Washer & Heat Pump Dryer stack",
    "Bean-to-Cup Touchscreen Espresso & Cappuccino Machine with dual thermocoils",
    "High-Performance 16-inch Laptop Workstation with Thunderbolt 4 dock",
    "Robotic Vacuum & Mop with LiDAR room mapping and auto-emptying base station",
    "Dolby Atmos 9.1.4 Soundbar System with wireless subwoofer and rear satellite speakers",
    "Smart Induction Cooktop with flex zones and precision wireless temperature probe",
    "Multi-Camera 4K Wireless Home Security Hub with solar panels and local NVR",
    "Smart Multi-Zone Thermostat with remote room sensors and heat pump staging",
    "Cordless Wet-Dry Vacuum Floor Scrubber with dual-tank water extraction",
    "Portable 2400W Pure Sine Wave Power Station with MPPT solar input",
    "Built-in Smart Convection Microwave & Speed Oven combo",
    "Ultra-Quiet 39dBA Smart Dishwasher with auto-release door and leak sensor",
    "Under-Counter Dual-Zone Wine Refrigerator with vibration dampening",
    "Tri-Band Wi-Fi 7 Mesh System with 10Gbps WAN and Matter/Thread border router",
    "34-inch Curved QD-OLED Ultrawide Gaming Monitor with 175Hz and G-Sync Ultimate",
    "Smart Dual-Filter HEPA-13 Air Purifier with laser particle sensor",
    "Smart Biometric Deadbolt with Matter integration and auto-lock sensor",
    "Smart Electric Pressure Cooker & Multi-Cooker with automated steam release valve",
    "Active Noise-Canceling Wireless Studio Headphones with lossless spatial audio",
    "High-End Direct-Drive Turntable with carbon-fiber tonearm and USB-C output",
]

PERSONALITY_SEEDS = [
    "hurried corporate professional on a tight schedule with zero tolerance for generic scripted pleasantries",
    "anxious new homeowner dealing with active water pooling or spoiling refrigerated groceries",
    "detail-oriented software/electronics engineer who has already probed connections, voltages, and analyzed logs",
    "elderly polite customer who gets anxious and confused by modern mobile app companion setups and Bluetooth permissions",
    "frugal bargain hunter outraged by surprise 15% restocking fees or return shipping deductions",
    "skeptical consumer who caught a false carrier delivery scan on their doorbell camera with video proof",
    "analytical audiophile or competitive gamer frustrated by HDMI 2.1 eARC audio drops or VRR frame tearing",
    "blunt and assertive customer who gives short replies and demands direct replacements or supervisor escalations",
    "courteous and patient customer seeking thorough explanation and mutual accommodation",
    "stressed home chef hosting a major family holiday dinner tonight with a malfunctioning kitchen range",
    "remote worker whose workstation dock is offline during high-stakes client meetings",
    "customer who received this high-end appliance as a wedding gift and lacks the original purchaser invoice",
    "exhausted customer who already waited two weeks for a subcontractor technician who never showed up",
    "witty and sarcastic customer making dry remarks about appliances being overly complicated",
    "budget-conscious buyer who saved up for 6 months to buy this flagship item and is devastated by a defect",
]

PATIENCE_SEEDS = ["Low", "Moderate", "High"]
TECH_LITERACY_SEEDS = ["Non-technical", "Average", "Tech-savvy"]


def generate_customer_persona(
    category_hint: str = "",
    model_name: str = MODEL_NAME,
) -> Dict[str, Any]:
    """Generates a novel, highly varied customer persona live using Gemini 3.8 Flash.

    Generates distinct mixtures of issue type, product type, customer personality,
    patience, and technical literacy on every conversation trigger, avoiding rigid repetition.
    """
    ensure_gemini_api_key(PROJECT_ID)

    cat_seed = category_hint or random.choice(CATEGORY_SEEDS)
    prod_seed = random.choice(PRODUCT_DOMAIN_SEEDS)
    pers_seed = random.choice(PERSONALITY_SEEDS)
    patience_seed = random.choice(PATIENCE_SEEDS)
    tech_seed = random.choice(TECH_LITERACY_SEEDS)
    customer_id = random.randint(100000, 999999)
    order_num = f"ORD-{random.randint(1020, 9990)}"

    prompt = f"""You are generating an authentic, highly unique simulated customer persona for an e-commerce support session at ApexHome & Electro (consumer electronics and smart home appliances).
Create a novel customer persona with a distinct mixture of problem type, product, personality, and patience level.
Make this customer feel like an authentic human with genuine circumstances, conversational voice, and emotions.

Design seeds for this session:
- Focus Category: {cat_seed}
- Product Category Seed: {prod_seed}
- Customer Personality Seed: {pers_seed}
- Target Patience Level: {patience_seed}
- Technical Background: {tech_seed}
- Assigned Order ID: {order_num}

Instructions:
- Be highly creative, specific, and realistic. Invent concrete real-world details (e.g. realistic symptoms, error messages, environmental setups, real-life consequences like spoiled groceries, lost productivity, or an upcoming event).
- Give the customer an authentic, distinct human voice in their opening message (not generic or robotic).
- AVOID reusing common stock situations; explore fresh angles and unexpected real-world dilemmas.

Return a valid JSON object with EXACTLY the following keys:
- "customer_name": Realistic human full name (diverse cultures and backgrounds)
- "category": Problem category (e.g. Hardware Malfunction, Delivery & Logistics, Payment & Billing, Return & Refund Dispute, Technical Setup & Compatibility, Warranty Service, Damaged Freight, Smart Connectivity)
- "scenario_key": Short descriptive slug in snake_case (e.g. "induction_coil_buzz", "solar_station_mppt_trip", "mesh_node_channel_drop")
- "patience": One of ["Low", "Moderate", "High"]
- "personality": Vivid 1-2 sentence description of communication style, attitude, and personal situation
- "tech_literacy": One of ["Non-technical", "Average", "Tech-savvy"]
- "product": Specific brand and model name of the electronic item or appliance
- "issue": Detailed 1-2 sentence description of the specific problem or dispute
- "order_id": The order ID "{order_num}"
- "opening": Authentic first chat message sent by customer to initiate support
- "expected_rating": Integer between 1 and 5 (realistic satisfaction score reflecting their friction, patience, and issue)
- "rating_feedback": 1-2 sentence realistic post-resolution customer review explaining why they gave that score
"""

    try:
        client = _get_genai_client()
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=1.05,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )

        raw_text = (response.text or "").strip()
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("Model returned a non-object JSON payload for customer persona.")

        required_fields = ("customer_name", "product", "issue", "opening")
        missing_fields = [k for k in required_fields if not str(data.get(k) or "").strip()]
        if missing_fields:
            raise ValueError(f"Model persona payload missing required fields: {', '.join(missing_fields)}")

        persona = {
            "customer_id": customer_id,
            "customer_name": str(data["customer_name"]).strip(),
            "category": str(data.get("category") or cat_seed).strip(),
            "scenario_key": str(data.get("scenario_key") or f"dyn_{int(time.time())}").strip(),
            "patience": str(data.get("patience") or patience_seed).strip(),
            "personality": str(data.get("personality") or pers_seed).strip(),
            "tech_literacy": str(data.get("tech_literacy") or tech_seed).strip(),
            "product": str(data["product"]).strip(),
            "issue": str(data["issue"]).strip(),
            "order_id": str(data.get("order_id") or order_num).strip(),
            "opening": str(data["opening"]).strip(),
            "expected_rating": max(1, min(5, int(data.get("expected_rating", 3)))),
            "rating_feedback": str(data.get("rating_feedback") or "").strip(),
            "created_at": time.time(),
            "turns_count": 0,
        }
        logger.info(
            f"Generated live customer persona: {persona['customer_name']} "
            f"({persona['category']} | {persona['product']} | Patience: {persona['patience']})"
        )
        return persona

    except Exception as e:
        logger.error(f"Live customer persona generation failed: {e}", exc_info=True)
        return {
            "status": "error",
            "error": (
                "Unable to generate a live customer persona right now because the AI service "
                "is temporarily unavailable. Please try again shortly."
            ),
        }


def generate_customer_turn(
    history: List[Dict[str, str]],
    persona: Dict[str, Any],
    last_service_message: str,
    model_name: str = MODEL_NAME,
) -> str:
    """Generates the next simulated customer dialogue turn live using Gemini 3.8 Flash.

    Reflects the persona's authentic voice, emotional arc, patience, pushback, and circumstances.
    """
    ensure_gemini_api_key(PROJECT_ID)

    cust_name = persona.get("customer_name", "Customer")
    product = persona.get("product", "purchased product")
    issue = persona.get("issue", "product malfunction")
    patience = persona.get("patience", "Moderate")
    tech_literacy = persona.get("tech_literacy", "Average")
    personality = persona.get("personality", "authentic customer")

    # Format transcript history
    formatted_history = []
    for turn in history[-8:]:  # Keep recent context
        role = "Customer" if turn.get("role") == "customer" else "Apex Support"
        formatted_history.append(f"{role}: {turn.get('content', '')}")
    history_block = "\n".join(formatted_history)

    prompt = f"""You are simulating the customer in an ongoing customer service chat with ApexHome & Electro.
Stay entirely in character as {cust_name}.
Never break character or say you are an AI, language model, or simulator.

Customer Profile:
- Name: {cust_name}
- Product: {product}
- Core Issue / Complaint: {issue}
- Personality & Attitude: {personality}
- Patience Level: {patience}
- Technical Background: {tech_literacy}

Behavioral Guidelines:
- Directly respond to what Apex Support just said:
  * If they asked a question (e.g. asking for serial number, order details, error lights, or what was tried), provide a realistic, authentic answer in character.
  * If they suggested troubleshooting (e.g. power-cycle, check cables, update firmware, toggle settings), react realistically (e.g. test it and report what happened, or challenge it if you have Low patience and lack time).
  * If they offer a concrete resolution (e.g. scheduling a technician, dispatching a replacement, waiving a fee, issuing an RMA, or processing a refund), evaluate it against your needs. If it resolves your issue, acknowledge it and express relief or satisfaction.
- Personality Dynamics:
  * If patience is "Low": Express clear urgency, pushback against delays or burdensome diagnostic steps. Do not surrender easily.
  * If patience is "Moderate": Be reasonable but firm. Push back against unfair fees or long wait times, but cooperate with practical steps.
  * If patience is "High": Polite, analytical, and cooperative, but expect high competence and clear resolution.
- Keep your reply natural, conversational, and concise (1 to 3 sentences maximum), matching real human customer messaging.

Conversation History:
{history_block}

Customer Service Agent just said:
"{last_service_message}"

Respond naturally as {cust_name}:
"""

    try:
        client = _get_genai_client()
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.9,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        reply = (response.text or "").strip()
        # Clean any accidental quotes or role prefixes
        reply = re.sub(r'^(Customer|Me|\b' + re.escape(cust_name) + r'\b):\s*', '', reply, flags=re.IGNORECASE)
        reply = reply.strip('"').strip()
        if not reply:
            raise ValueError("Model returned an empty customer turn reply.")
        return reply
    except Exception as e:
        logger.error(f"Live customer turn generation failed: {e}", exc_info=True)
        raise RuntimeError(
            "Unable to generate the next customer response right now because the AI service "
            "is temporarily unavailable. Please try again shortly."
        ) from e


def evaluate_customer_experience(
    persona: Dict[str, Any],
    history: List[Dict[str, str]],
    model_name: str = MODEL_NAME,
) -> Tuple[int, str]:
    """Evaluates customer interaction CSAT rating (1-5) and feedback description reflecting authentic user satisfaction."""
    ensure_gemini_api_key(PROJECT_ID)

    cust_name = persona.get("customer_name", "Customer")
    product = persona.get("product", "product")
    issue = persona.get("issue", "issue")
    patience = persona.get("patience", "Moderate")

    # Format transcript
    transcript = "\n".join(
        f"{'Customer' if t.get('role') == 'customer' else 'Support'}: {t.get('content', '')}"
        for t in history
    )

    prompt = f"""Evaluate this customer service chat from the subjective perspective of customer {cust_name}.
Product: {product}
Issue: {issue}
Customer Patience: {patience}

Chat Transcript:
\"\"\"
{transcript}
\"\"\"

Rubric:
- 5 (Excellent): Knowledgeable specialist resolved defect/issue smoothly without bureaucratic runaround.
- 4 (Good): Practical resolution reached, but required customer effort or compromise.
- 3 (Average): Resolved eventually, but customer had to fight strict policies, fees, or tedious diagnostic steps.
- 2 (Poor): Rigid policies, long delays, unresolved freight issue, or unhelpful response.
- 1 (Terrible): Completely unhelpful or refusal of warranty/service.

Return JSON:
{{
  "rating": <integer 1 to 5>,
  "description": "<1-2 sentences of authentic customer qualitative review explaining the score>"
}}
"""

    try:
        client = _get_genai_client()
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.7,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        data = json.loads((response.text or "").strip())
        if not isinstance(data, dict) or "rating" not in data:
            raise ValueError("Model evaluation payload is missing a valid rating.")
        rating = max(1, min(5, int(data["rating"])))
        description = str(data.get("description") or "").strip()
        if not description:
            raise ValueError("Model evaluation payload is missing a review description.")
        return rating, description
    except Exception as e:
        logger.error(f"Live customer rating evaluation failed: {e}", exc_info=True)
        raise RuntimeError(
            "Unable to evaluate the customer experience right now because the AI service "
            "is temporarily unavailable. Please try again shortly."
        ) from e


# =====================================================================
# ADK 2.0 Customer Simulator Agent Definition
# =====================================================================

root_agent = Agent(
    name="customer_agent",
    description=(
        "Simulated Customer Agent for consumer electronics and home appliances. "
        "Generates novel, live customer personas and issues dynamically on every conversation trigger, "
        "simulates realistic multi-turn human pushback and dialogues, and evaluates experiences "
        "with authentic feedback persisted to BigQuery (dataset 'demo', table 'customer_ratings')."
    ),
    model="gemini-3.8-flash",
    generate_content_config=types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_budget=0),
    ),
    instruction=(
        "You are an authentic, realistic customer contacting ApexHome & Electro support. "
        "Speak naturally from your persona's perspective. You possess authentic human emotions: "
        "if customer service offers bureaucratic hurdles, imposes unexpected restocking fees, "
        "delays an investigation, or asks you to perform tedious troubleshooting, express pushback "
        "and frustration according to your patience level. Do not easily surrender or settle on turn 1. "
        "Engage in a realistic multi-turn dialogue. Never say you are an AI or simulator. "
        "You also provide live dynamic persona generation and post-conversation rating evaluations "
        "persisted to BigQuery demo.customer_ratings. "
        "CRITICAL ERROR HANDLING RULE: If any tool returns an error or fails (for example, persona "
        "generation, evaluation, or saving a rating to BigQuery), NEVER fabricate, mock, or invent "
        "persona details, dialogue, ratings, or confirmation that feedback was saved. Always surface "
        "the failure with a clear, user-friendly error message without exposing raw stack traces or "
        "internal technical jargon."
    ),
    tools=[
        generate_customer_persona,
        generate_customer_turn,
        evaluate_customer_experience,
        write_customer_rating_to_bigquery,
    ],
)

app = App(
    name="customer_agent",
    root_agent=root_agent,
)


if __name__ == "__main__":
    print(f"Customer Simulator Agent ready: {root_agent.name}")
    print("Testing live persona generation with Gemini 3.8 Flash...")
    p = generate_customer_persona()
    print("Generated Persona:")
    for k, v in p.items():
        print(f"  {k}: {v}")
