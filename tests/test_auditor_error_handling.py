"""Unit tests verifying Auditor Agent never hides errors behind mocked data or silent fallbacks."""

from __future__ import annotations

import importlib
import io
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

auditor = importlib.import_module("auditor_agent.agent")


class _FakeQueryJob:
    def __init__(self, rows):
        self._rows = rows

    def result(self, timeout=None):
        return self._rows


class TestAuditorErrorHandling(unittest.TestCase):
    """Verifies all Auditor Agent tools surface user-friendly errors instead of mocked data."""

    def test_execute_bigquery_query_returns_user_friendly_error(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError(
            "403 Access Denied: Table experthub-510907:demo.customer_ratings: User does not have permission"
        )

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
            res = auditor.execute_bigquery_query("SELECT * FROM `proj.demo.customer_ratings`", project_id="proj")

        self.assertEqual(res["status"], "ERROR")
        self.assertIn("permissions", res["error"].lower())
        self.assertEqual(res["error"], res["user_message"])
        self.assertNotIn("experthub-510907:demo.customer_ratings", res["error"])

    def test_query_customer_analysis_static_bq_error_never_returns_mock_data(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError("503 Service Unavailable: BigQuery backend")

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
            res = auditor.query_customer_analysis_static_bq("test-proj", max_retries=1)

        self.assertEqual(res["status"], "ERROR")
        self.assertIn("error", res)
        self.assertIn("user_message", res)
        self.assertNotIn("503 Service Unavailable", res["error"])
        self.assertEqual(res["product_ratings"], [])
        self.assertEqual(res["satisfaction"]["key_praises"], [])
        self.assertEqual(res["satisfaction"]["key_complaints"], [])
        self.assertIsNone(res["kpis"]["overall_csat"])
        self.assertIsNone(res["kpis"]["total_feedback_count"])
        self.assertEqual(res["executed_query"]["status"], "FAILED")

    def test_process_conversational_audit_query_error_never_returns_mock_narrative(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError("Deadline Exceeded: query timed out")

        with mock.patch.object(auditor, "generate_conversational_audit_sql", return_value=None), \
             mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
            res = auditor.process_conversational_audit_query(
                "What is the quality of the decisions?", project_id="test-proj"
            )

        self.assertEqual(res["status"], "ERROR")
        self.assertEqual(res["response_type"], "error")
        self.assertIn("timed out", res["error"].lower())
        self.assertNotIn("Deadline Exceeded", res["error"])
        self.assertNotIn("15% restocking fees", res["verbal_response"])
        self.assertEqual(res["query_record"]["status"], "FAILED")
        self.assertEqual(res["query_record"]["row_count"], 0)

    def test_chart_analysis_query_error_never_returns_mock_charts(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError("404 Not found: Dataset test-proj:demo")

        for question in (
            "Show top product defects",
            "Analyze return reasons and restocking fees",
            "Show customer sentiment drivers",
            "Show customer satisfaction over time",
            "General overview",
        ):
            with self.subTest(question=question):
                with mock.patch.object(auditor, "generate_dynamic_analysis_query", return_value=None), \
                     mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
                    res = auditor._process_chart_analysis_query(question, project_id="test-proj")

                self.assertEqual(res["status"], "ERROR")
                self.assertIn("error", res)
                self.assertNotIn("Dataset test-proj:demo", res["error"])
                self.assertEqual(res["query_record"]["status"], "FAILED")
                self.assertEqual(res["query_record"]["row_count"], 0)
                self.assertNotIn("18 Cases", str(res))
                self.assertNotIn("62%", str(res))
                self.assertNotIn("3.87 / 5.0", str(res))

    def test_chart_analysis_query_empty_rows_never_returns_mock_charts(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.return_value = _FakeQueryJob([])

        with mock.patch.object(auditor, "generate_dynamic_analysis_query", return_value=None), \
             mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
            res = auditor._process_chart_analysis_query("Show top product defects", project_id="test-proj")

        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["query_record"]["row_count"], 0)
        self.assertIn("No matching records", res["answer_summary"])
        self.assertNotIn("18 Cases", str(res))
        self.assertNotIn("Defrost 22E", str(res))

    def test_dual_query_propagates_error_status(self) -> None:
        with mock.patch.object(
            auditor,
            "route_analysis_intent",
            return_value={"intent": "dual", "resolved_query": "Chart defects and suggest fixes"},
        ), mock.patch.object(
            auditor,
            "_process_chart_analysis_query",
            return_value={
                "status": "ERROR",
                "error": "Unable to run chart query.",
                "a2ui_payload": [],
                "query_record": {"status": "FAILED"},
            },
        ), mock.patch.object(
            auditor,
            "process_conversational_audit_query",
            return_value={
                "status": "ERROR",
                "error": "Unable to run audit query.",
                "verbal_response": "Unable to run audit query.",
                "answer_summary": "Unable to run audit query.",
                "query_record": {"status": "FAILED"},
                "suggestions": [],
            },
        ):
            res = auditor.process_customer_analysis_query("Chart defects and suggest fixes", project_id="test-proj")

        self.assertEqual(res["status"], "ERROR")
        self.assertEqual(res["response_type"], "error")
        self.assertIn("error", res)
        self.assertIn("errors", res)

    def test_telemetry_stages_surface_errors_without_fake_defaults(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError("503 Service Unavailable")

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client), \
             mock.patch.object(auditor.time, "sleep"):
            res = auditor.query_agent_telemetry_analysis_bq("test-proj", max_retries=1)

        self.assertEqual(res["status"], "ERROR")
        self.assertIn("errors", res)
        self.assertEqual(set(res["errors"].keys()), {"technical_errors", "dialogue_quality", "token_efficiency"})
        self.assertIsNone(res["estimated_savings_percent"])
        self.assertIsNone(res["total_errors"])
        self.assertIsNone(res["total_calls"])
        for q in res["executed_queries"]:
            self.assertEqual(q["status"], "FAILED")
            self.assertIn("error", q)

    def test_query_audit_data_from_bigquery_returns_error_not_silent_empty(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = RuntimeError("403 Permission denied")

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client):
            res = auditor.query_audit_data_from_bigquery("test-proj")

        self.assertEqual(res["status"], "ERROR")
        self.assertIn("permissions", res["error"].lower())
        self.assertEqual(res["ratings"], [])
        self.assertEqual(res["telemetry"], [])

    def test_run_audit_pipeline_stage1_failure_returns_structured_error(self) -> None:
        with mock.patch.object(
            auditor,
            "query_customer_feedback_analysis_bq",
            side_effect=RuntimeError("404 Not found: Table demo.customer_ratings"),
        ):
            report = auditor.run_audit_pipeline()

        self.assertEqual(report["status"], "ERROR")
        self.assertEqual(report["failed_stage"], "stage_1_feedback")
        self.assertEqual(report["workflow_state"], "FAILED")
        self.assertFalse(report["github_commit_success"])
        self.assertIn("error", report)
        self.assertNotIn("Table demo.customer_ratings", report["error"])
        self.assertEqual(report["queries"], [])

    def test_run_audit_pipeline_github_failure_does_not_claim_completed(self) -> None:
        sample_analysis = {
            "average_rating": 4.0,
            "detected_issues": [],
            "candidate_policies": [],
            "executed_queries": [{"id": "stage_1_feedback", "status": "SUCCESS"}],
        }
        sample_token_opt = {
            "status": "SUCCESS",
            "token_recommendations": [],
            "token_directives": [],
            "estimated_savings_percent": None,
            "telemetry_issues": [],
            "total_errors": 0,
            "suboptimal_issues": [],
            "error_guardrails": [],
            "quality_policies": [],
            "candidate_policies": [],
            "executed_queries": [],
        }

        with mock.patch.object(auditor, "query_customer_feedback_analysis_bq", return_value=sample_analysis), \
             mock.patch.object(auditor, "query_agent_telemetry_analysis_bq", return_value=sample_token_opt), \
             mock.patch.object(
                 auditor,
                 "sync_okf_rules_to_github",
                 return_value=(False, "Missing deploy key.", "# Policy", "new_version"),
             ):
            report = auditor.run_audit_pipeline()

        self.assertEqual(report["status"], "PARTIAL_ERROR")
        self.assertEqual(report["workflow_state"], "GITHUB_SYNC_FAILED")
        self.assertFalse(report["github_commit_success"])
        self.assertIn("github_sync", report["errors"])

    def test_get_default_audit_queries_marked_as_not_run(self) -> None:
        queries = auditor.get_default_audit_queries("test-proj")
        self.assertGreater(len(queries), 0)
        for q in queries:
            self.assertEqual(q["status"], "NOT_RUN")
            self.assertIsNone(q["duration_ms"])

    def test_agent_instructions_forbid_mocking_errors(self) -> None:
        instruction = auditor.root_agent.instruction.lower()
        self.assertIn("never hide tool errors", instruction)
        self.assertIn("user-friendly error", instruction)

    def test_deploy_find_existing_engine_warns_when_all_lookups_fail(self) -> None:
        deploy_mod = importlib.import_module("auditor_agent.deploy")
        fake_vertexai = mock.MagicMock()
        fake_vertexai.Client.side_effect = RuntimeError("auth failure")
        fake_vertexai.init.side_effect = RuntimeError("auth failure")

        stderr_buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"vertexai": fake_vertexai, "vertexai.preview": mock.MagicMock()}), \
             mock.patch.object(
                 deploy_mod.subprocess,
                 "run",
                 return_value=mock.MagicMock(returncode=1, stdout="", stderr="not logged in"),
             ), \
             mock.patch.object(sys, "stderr", stderr_buf):
            engine_id = deploy_mod.find_existing_agent_engine_id("proj", "us-central1", "auditor_agent")

        self.assertIsNone(engine_id)
        self.assertIn("Warning: Could not check for an existing 'auditor_agent'", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
