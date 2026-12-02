"""Unit tests verifying frontend never hides errors behind mocked data/fallbacks and always surfaces user-friendly errors."""

import json
import os
import pathlib
import sys
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Reuse Flask stdlib shim when Flask is not installed in the test environment
from tests.test_frontend_agent_delegation import _ensure_flask_available

_ensure_flask_available()

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FRONTEND_APP_PATH = REPO_ROOT / "frontend" / "app.py"
FRONTEND_HTML_PATH = REPO_ROOT / "frontend" / "templates" / "index.html"


class TestFrontendNoMockFallbacksStatic(unittest.TestCase):
    """Static verification that mocked fallbacks and hidden-error patterns are removed."""

    def test_frontend_app_has_no_static_mock_persona_or_fake_success_fallbacks(self):
        source = FRONTEND_APP_PATH.read_text(encoding="utf-8")
        self.assertNotIn("_FALLBACK_PERSONA_CATALOG", source)
        self.assertNotIn("_static_fallback_persona", source)
        self.assertNotIn("system_diagnostics", source)
        self.assertNotIn("Session completed with system assistance.", source)
        self.assertNotIn("HIT-FALLBACK", source)

    def test_frontend_html_has_no_hardcoded_mock_fallbacks_and_handles_errors(self):
        html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
        # Hardcoded mock fallback numbers removed
        self.assertNotIn("s.positive || 16", html)
        self.assertNotIn("sd['2_star'] || 4", html)
        self.assertNotIn(": '3.9'", html)
        self.assertNotIn(": '69.6%'", html)
        self.assertNotIn("eq.duration_ms || 850", html)
        self.assertNotIn("alert('Auditor pipeline error:", html)
        # Error event handling & inline error surfaces present
        self.assertIn("eventType === 'error'", html)
        self.assertIn("eventSource.addEventListener('error'", html)
        self.assertIn("auditor-error-banner", html)
        self.assertIn("appendChatError", html)
        self.assertIn("PARTIAL_ERROR", html)
        self.assertIn("q.status === 'NOT_RUN'", html)


class TestFrontendErrorSurfacing(unittest.TestCase):
    """Behavioral tests ensuring errors raise/surface user-friendly messages without leaking raw internals or mocks."""

    RAW_SECRET_ERROR = "INTERNAL_GRPC_FAILURE_0xDEAD: projects/secret-proj/reasoningEngines/12345 traceback"

    def test_customer_agent_persona_failure_raises_instead_of_mocking(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.stream_query.side_effect = RuntimeError(self.RAW_SECRET_ERROR)

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            with self.assertRaises(RuntimeError):
                frontend_app._initiate_customer_persona_via_agent("cust-sess-1", "cust_1")

    def test_customer_agent_turn_failure_raises_instead_of_mocking(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.stream_query.side_effect = RuntimeError(self.RAW_SECRET_ERROR)

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            with self.assertRaises(RuntimeError):
                frontend_app._execute_customer_turn(
                    cust_session_id="cust-sess-1",
                    cust_user_id="cust_1",
                    service_text="Hello, how can I help?",
                    history_snapshot=[],
                    persona={"customer_name": "Elena", "product": "TV"},
                )

    def test_customer_agent_rating_failure_raises_instead_of_mocking(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.stream_query.side_effect = RuntimeError(self.RAW_SECRET_ERROR)

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            with self.assertRaises(RuntimeError):
                frontend_app._evaluate_and_persist_customer_rating(
                    cust_session_id="cust-sess-1",
                    cust_user_id="cust_1",
                    persona={"customer_id": 1, "customer_name": "Elena", "expected_rating": 5},
                    history=[],
                    aborted=False,
                )

    def test_prewarm_slot_failure_records_error_without_mock_persona(self):
        import frontend.app as frontend_app

        pinned_gen = 9999
        slot = frontend_app.PrewarmedDialogSlot(slot_id="pw-test-err", generation=pinned_gen)
        with patch.object(frontend_app, "_PREWARM_BUILDER_SEMAPHORE", threading.Semaphore(1)), \
             patch.object(frontend_app, "_PREWARM_GENERATION", pinned_gen), \
             patch.object(frontend_app, "_create_customer_agent_session", return_value="sess-1"), \
             patch.object(frontend_app, "_initiate_customer_persona_via_agent", side_effect=RuntimeError("boom")):
            frontend_app._populate_prewarm_slot(slot)

        self.assertIsNotNone(slot.error)
        self.assertIsNone(slot.persona)
        self.assertTrue(slot.persona_ready.is_set())
        self.assertTrue(slot.turn2_ready.is_set())

    def test_local_write_customer_rating_handles_error_and_success_dicts(self):
        import frontend.app as frontend_app

        fake_ca_pkg = types.ModuleType("customer_agent")
        fake_ca_agent = types.ModuleType("customer_agent.agent")
        fake_write = MagicMock(side_effect=[
            {"status": "error", "error": "BigQuery write failed"},
            {"status": "success", "row": {"rating": 5}},
        ])
        fake_ca_agent.write_customer_rating_to_bigquery = fake_write
        fake_ca_pkg.agent = fake_ca_agent

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", ""), \
             patch.dict(sys.modules, {"customer_agent": fake_ca_pkg, "customer_agent.agent": fake_ca_agent}):
            self.assertFalse(
                frontend_app._local_write_customer_rating(1, "Alice", 2, "Issue")
            )
            self.assertTrue(
                frontend_app._local_write_customer_rating(2, "Bob", 5, "Great")
            )

    def test_partial_error_payloads_are_not_cached(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()
        partial_payload = {
            "status": "PARTIAL_ERROR",
            "user_message": "Some metrics could not be loaded right now.",
            "error": "Some metrics could not be loaded right now.",
            "kpis": {},
        }

        with patch.object(frontend_app, "ANALYTICS_SUMMARY_CACHE", None), \
             patch.object(frontend_app, "ANALYTICS_CHARTS_CACHE", None), \
             patch.object(frontend_app, "CUSTOMER_ANALYSIS_CACHE", None), \
             patch.object(frontend_app, "_invoke_analytics_summary", return_value=partial_payload), \
             patch.object(frontend_app, "_invoke_analytics_charts", return_value=partial_payload), \
             patch.object(frontend_app, "_invoke_customer_analysis_dashboard", return_value=partial_payload):

            for url in (
                "/api/analytics/summary?refresh=true",
                "/api/analytics/charts?refresh=true",
                "/api/customer-analysis/dashboard?refresh=true",
            ):
                resp = client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("X-Cache"), "BYPASS")
                self.assertEqual(resp.get_json()["status"], "PARTIAL_ERROR")

            self.assertIsNone(frontend_app.ANALYTICS_SUMMARY_CACHE)
            self.assertIsNone(frontend_app.ANALYTICS_CHARTS_CACHE)
            self.assertIsNone(frontend_app.CUSTOMER_ANALYSIS_CACHE)

    def test_start_conversation_returns_503_user_friendly_error_on_agent_failure(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()
        with patch.object(frontend_app, "acquire_prewarmed_slot", side_effect=RuntimeError(self.RAW_SECRET_ERROR)):
            resp = client.post("/api/conversation/start", json={"pacing": "turbo"})

        self.assertEqual(resp.status_code, 503)
        payload = resp.get_json()
        self.assertEqual(payload["status"], "ERROR")
        self.assertNotIn(self.RAW_SECRET_ERROR, payload["error"])
        self.assertIn("couldn't start a new conversation", payload["error"].lower())

    def test_simulation_loop_emits_error_event_instead_of_fake_turn_and_rating(self):
        import frontend.app as frontend_app

        persona = {
            "customer_id": 101,
            "customer_name": "Elena Rostova",
            "product": "LG C4 OLED TV",
            "opening": "My TV audio keeps dropping out.",
            "patience": "Moderate",
        }
        session = frontend_app.SimulationSession(
            session_id="sim-err-test",
            persona=persona,
            pacing="turbo",
            prewarm_slot=None,
        )

        with patch.object(frontend_app, "_create_adk_session", return_value="adk-1"), \
             patch.object(frontend_app, "_create_customer_agent_session", return_value="cust-1"), \
             patch.object(frontend_app, "_execute_service_turn", side_effect=RuntimeError(self.RAW_SECRET_ERROR)):
            session._run_loop()

        event_types = [e["type"] for e in session.events_history]
        self.assertIn("error", event_types)
        self.assertNotIn("service_turn", event_types)
        self.assertNotIn("rating", event_types)
        self.assertNotIn("complete", event_types)

        err_evt = next(e for e in session.events_history if e["type"] == "error")
        self.assertEqual(err_evt["data"]["status"], "ERROR")
        self.assertNotIn(self.RAW_SECRET_ERROR, err_evt["data"]["message"])
        self.assertIn("interrupted", err_evt["data"]["message"].lower())
        self.assertTrue(session.is_finished)

    def test_analytics_and_customer_analysis_refresh_errors_do_not_hide_behind_stale_cache(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()
        stale_summary = {"total_sessions": 99, "avg_rating": 4.9}
        stale_charts = {"ratings_dist": [0, 0, 0, 1, 9]}
        stale_ca = {"status": "SUCCESS", "kpis": {"overall_csat": 4.8}}

        with patch.object(frontend_app, "ANALYTICS_SUMMARY_CACHE", stale_summary), \
             patch.object(frontend_app, "ANALYTICS_CHARTS_CACHE", stale_charts), \
             patch.object(frontend_app, "CUSTOMER_ANALYSIS_CACHE", stale_ca), \
             patch.object(frontend_app, "_invoke_analytics_summary", side_effect=RuntimeError(self.RAW_SECRET_ERROR)), \
             patch.object(frontend_app, "_invoke_analytics_charts", side_effect=RuntimeError(self.RAW_SECRET_ERROR)), \
             patch.object(frontend_app, "_invoke_customer_analysis_dashboard", side_effect=RuntimeError(self.RAW_SECRET_ERROR)):

            r_sum = client.get("/api/analytics/summary?refresh=true")
            self.assertEqual(r_sum.status_code, 500)
            p_sum = r_sum.get_json()
            self.assertEqual(p_sum["status"], "ERROR")
            self.assertNotIn(self.RAW_SECRET_ERROR, p_sum["error"])

            r_charts = client.get("/api/analytics/charts?refresh=true")
            self.assertEqual(r_charts.status_code, 500)
            p_charts = r_charts.get_json()
            self.assertEqual(p_charts["status"], "ERROR")
            self.assertNotIn(self.RAW_SECRET_ERROR, p_charts["error"])

            r_ca = client.get("/api/customer-analysis/dashboard?refresh=true")
            self.assertEqual(r_ca.status_code, 500)
            p_ca = r_ca.get_json()
            self.assertEqual(p_ca["status"], "ERROR")
            self.assertNotIn(self.RAW_SECRET_ERROR, p_ca["error"])

    def test_endpoints_surface_downstream_agent_error_payloads_and_do_not_cache_them(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()
        downstream_err = {
            "status": "ERROR",
            "error": self.RAW_SECRET_ERROR,
            "user_message": "Unable to query analytics right now. Please try again shortly.",
        }

        with patch.object(frontend_app, "ANALYTICS_SUMMARY_CACHE", None), \
             patch.object(frontend_app, "ANALYTICS_CHARTS_CACHE", None), \
             patch.object(frontend_app, "CUSTOMER_ANALYSIS_CACHE", None), \
             patch.object(frontend_app, "_invoke_analytics_summary", return_value=downstream_err), \
             patch.object(frontend_app, "_invoke_analytics_charts", return_value=downstream_err), \
             patch.object(frontend_app, "_invoke_customer_analysis_dashboard", return_value=downstream_err), \
             patch.object(frontend_app, "_invoke_customer_analysis_query", return_value=downstream_err), \
             patch.object(frontend_app, "_invoke_run_audit_pipeline", return_value=downstream_err):

            for method, url, body in [
                ("GET", "/api/analytics/summary?refresh=true", None),
                ("GET", "/api/analytics/charts?refresh=true", None),
                ("GET", "/api/customer-analysis/dashboard?refresh=true", None),
                ("POST", "/api/customer-analysis/query", {"question": "Top defects?"}),
                ("POST", "/api/auditor/run", None),
            ]:
                resp = client.get(url) if method == "GET" else client.post(url, json=body)
                self.assertEqual(resp.status_code, 502, f"Expected 502 for {url}")
                data = resp.get_json()
                self.assertEqual(data["status"], "ERROR")
                self.assertEqual(data["error"], downstream_err["user_message"])
                self.assertNotIn(self.RAW_SECRET_ERROR, data["error"])

            self.assertIsNone(frontend_app.ANALYTICS_SUMMARY_CACHE)
            self.assertIsNone(frontend_app.ANALYTICS_CHARTS_CACHE)
            self.assertIsNone(frontend_app.CUSTOMER_ANALYSIS_CACHE)

    def test_instructions_and_auditor_queries_errors_are_user_friendly(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()
        with patch.object(frontend_app, "CUSTOMER_SERVICE_AGENT_ID", "1111111111111111111"), \
             patch.object(frontend_app, "_call_customer_service_instructions_via_agent", side_effect=RuntimeError(self.RAW_SECRET_ERROR)):
            r_inst = client.get("/api/agent/instructions")
        self.assertEqual(r_inst.status_code, 503)
        self.assertEqual(r_inst.get_json()["status"], "ERROR")
        self.assertNotIn(self.RAW_SECRET_ERROR, r_inst.get_json()["error"])

        with patch.object(frontend_app, "LATEST_AUDITOR_QUERIES", []), \
             patch.object(frontend_app, "AUDITOR_AGENT_ID", ""), \
             patch.object(frontend_app, "_get_local_auditor_module", return_value=None):
            r_q = client.get("/api/auditor/queries")
        self.assertEqual(r_q.status_code, 500)
        self.assertEqual(r_q.get_json()["status"], "ERROR")
        self.assertNotIn("RuntimeError", r_q.get_json()["error"])

    def test_index_renders_configured_okf_repo_and_deploy_key_secret(self):
        import frontend.app as frontend_app

        captured = {}

        def fake_render(template_name, **kwargs):
            captured["template"] = template_name
            captured["kwargs"] = kwargs
            return "ok"

        with patch.dict(
            os.environ,
            {
                "OKF_GITHUB_REPO": "https://github.com/example-org/example-okf-repo.git",
                "GITHUB_DEPLOY_KEY_SECRET_NAME": "custom-deploy-key",
            },
        ), patch.object(frontend_app, "ensure_prewarm_pool"), \
             patch.object(frontend_app, "render_template", side_effect=fake_render):
            frontend_app.index()

        self.assertEqual(captured["template"], "index.html")
        self.assertEqual(captured["kwargs"]["okf_github_repo"], "example-org/example-okf-repo")
        self.assertEqual(captured["kwargs"]["github_deploy_key_secret_name"], "custom-deploy-key")

        html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("okf_github_repo", html)
        self.assertIn("github_deploy_key_secret_name", html)
        self.assertIn("https://github.com/${encodeURI(effectiveRepo)}/settings/keys/new", html)


if __name__ == "__main__":
    unittest.main()
