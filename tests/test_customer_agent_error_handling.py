"""Unit tests verifying customer_agent never hides errors behind mocked/procedural data."""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from customer_agent import agent as customer_agent_mod


class TestCustomerAgentNoMockedFallbacks(unittest.TestCase):
    def test_procedural_fallback_and_static_catalog_removed(self):
        self.assertFalse(hasattr(customer_agent_mod, "_procedural_fallback_persona"))
        self.assertFalse(hasattr(customer_agent_mod, "FALLBACK_NAMES"))
        self.assertFalse(hasattr(customer_agent_mod, "FALLBACK_PRODUCTS"))
        self.assertFalse(hasattr(customer_agent_mod, "PERSONA_CATALOG"))

    def test_generate_customer_persona_surfaces_user_friendly_error_on_api_failure(self):
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = RuntimeError("503 Vertex AI backend unavailable")

        with patch.object(customer_agent_mod, "_get_genai_client", return_value=mock_client):
            result = customer_agent_mod.generate_customer_persona()

        self.assertEqual(result.get("status"), "error")
        self.assertIn("temporarily unavailable", result.get("error", "").lower())
        # Must NOT leak raw exception text or fabricate persona fields
        self.assertNotIn("503", result.get("error", ""))
        self.assertNotIn("customer_name", result)
        self.assertNotIn("opening", result)

    def test_generate_customer_persona_rejects_incomplete_json_without_mocking(self):
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = types.SimpleNamespace(
            text='{"customer_name": ""}'
        )

        with patch.object(customer_agent_mod, "_get_genai_client", return_value=mock_client):
            result = customer_agent_mod.generate_customer_persona()

        self.assertEqual(result.get("status"), "error")
        self.assertNotIn("customer_name", result)

    def test_generate_customer_turn_raises_user_friendly_error_instead_of_canned_reply(self):
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = RuntimeError("429 Quota exceeded")
        persona = {
            "customer_name": "Elena",
            "product": "OLED TV",
            "issue": "No power",
            "patience": "Low",
        }

        with patch.object(customer_agent_mod, "_get_genai_client", return_value=mock_client):
            with self.assertRaises(RuntimeError) as ctx:
                customer_agent_mod.generate_customer_turn([], persona, "Please unplug it.")

        msg = str(ctx.exception)
        self.assertIn("temporarily unavailable", msg.lower())
        self.assertNotIn("429", msg)

    def test_evaluate_customer_experience_raises_user_friendly_error_instead_of_expected_rating(self):
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = RuntimeError("gRPC deadline exceeded")
        persona = {
            "customer_name": "Elena",
            "product": "OLED TV",
            "issue": "No power",
            "patience": "Low",
            "expected_rating": 5,
            "rating_feedback": "Fake fallback feedback",
        }

        with patch.object(customer_agent_mod, "_get_genai_client", return_value=mock_client):
            with self.assertRaises(RuntimeError) as ctx:
                customer_agent_mod.evaluate_customer_experience(persona, [])

        msg = str(ctx.exception)
        self.assertIn("temporarily unavailable", msg.lower())
        self.assertNotIn("gRPC", msg)

    def test_root_agent_instruction_forbids_fabrication_on_error(self):
        instruction = customer_agent_mod.root_agent.instruction.lower()
        self.assertIn("never fabricate", instruction)
        self.assertIn("user-friendly error message", instruction)


if __name__ == "__main__":
    unittest.main()
