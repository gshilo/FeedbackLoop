"""Unit tests verifying customer_service_agent tools and OKF sync surface errors instead of mocked data."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

with mock.patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "test-project"}):
    cs_agent = importlib.import_module("customer_service_agent.agent")


class TestCustomerServiceErrorHandling(unittest.TestCase):
    def setUp(self) -> None:
        cs_agent.DYNAMIC_ORDERS.clear()
        cs_agent.invalidate_okf_cache(refresh_immediately=False)

    def test_check_order_status_returns_error_for_unknown_order_instead_of_fake_tracking(self):
        res = cs_agent.check_order_status("ORD-99999")
        self.assertTrue(res.startswith("Error:"))
        self.assertIn("ORD-99999", res)
        self.assertNotIn("TRK-", res)
        self.assertNotIn("Customer Verified", res)

    def test_check_order_status_returns_error_for_empty_order_id(self):
        res = cs_agent.check_order_status("   ")
        self.assertTrue(res.startswith("Error:"))

    def test_search_product_catalog_returns_error_for_unknown_product_instead_of_fake_match(self):
        res = cs_agent.search_product_catalog("NonExistentQuantumToaster9000")
        self.assertTrue(res.startswith("Error:"))
        self.assertNotIn("ApexHome Product Catalog match", res)

    def test_initiate_return_returns_error_for_unknown_order_instead_of_fake_rma(self):
        res = cs_agent.initiate_return("ORD-99999", "Broken screen")
        self.assertTrue(res.startswith("Error:"))
        self.assertNotIn("RMA-", res)
        self.assertNotIn("Approved", res)

    def test_lookup_billing_returns_error_for_unknown_order_instead_of_fake_charge(self):
        res = cs_agent.lookup_billing_and_refund_status("ORD-99999")
        self.assertTrue(res.startswith("Error:"))
        self.assertNotIn("$1,299.00", res)
        self.assertNotIn("Valued Customer", res)

    def test_lookup_warranty_policy_returns_error_for_empty_input(self):
        res = cs_agent.lookup_warranty_policy("   ")
        self.assertTrue(res.startswith("Error:"))

    def test_known_order_and_catalog_lookups_still_succeed(self):
        order_res = cs_agent.check_order_status("ORD-1001")
        self.assertIn("Elena Rostova", order_res)
        self.assertIn("FEDEX-882910471", order_res)

        cat_res = cs_agent.search_product_catalog("OLED")
        self.assertIn("LG 65-inch C4 Series OLED evo 4K TV", cat_res)

    def test_okf_fetch_failure_records_user_friendly_error_and_surfaces_notice(self):
        fake_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"
        failed_proc = subprocess.CompletedProcess(
            args=["git", "clone"],
            returncode=128,
            stdout="",
            stderr="Permission denied (publickey).",
        )
        with mock.patch.object(cs_agent.subprocess, "run", return_value=failed_proc):
            content = cs_agent.fetch_okf_via_git_ssh(fake_key, repo_name="example-org/example-okf-repo")

        self.assertEqual(content, "")
        last_err = cs_agent.get_okf_last_error()
        self.assertIsNotNone(last_err)
        self.assertNotIn("publickey", last_err)
        self.assertIn("could not be loaded", last_err.lower())

        with mock.patch.object(cs_agent, "fetch_okf_dynamic_context", return_value=""):
            instructions = cs_agent.dynamic_instruction_provider(None)
        self.assertIn("[NOTICE]", instructions)
        self.assertIn("HONEST ERROR REPORTING", instructions)


if __name__ == "__main__":
    unittest.main()
