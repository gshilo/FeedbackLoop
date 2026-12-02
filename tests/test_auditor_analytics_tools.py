"""Unit tests for Auditor Agent analytics tools and ADK tool registration."""

from __future__ import annotations

import datetime
import importlib
import inspect
import json
import os
import sys
import types
import unittest
from unittest import mock


def _ensure_google_stubs() -> None:
    """Installs lightweight google.* stubs when GCP/ADK packages are not installed."""
    try:
        import google.adk.agents  # noqa: F401
        import google.cloud.secretmanager  # noqa: F401
        return
    except ImportError:
        pass

    google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
    auth_mod = types.ModuleType("google.auth")
    auth_mod.default = lambda: (None, "test-project")
    google_mod.auth = auth_mod
    sys.modules["google.auth"] = auth_mod

    adk_mod = types.ModuleType("google.adk")
    adk_agents_mod = types.ModuleType("google.adk.agents")

    class _DummyAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.name = kwargs.get("name", "")
            self.description = kwargs.get("description", "")
            self.model = kwargs.get("model", "")
            self.instruction = kwargs.get("instruction", "")
            self.tools = kwargs.get("tools", [])

    adk_agents_mod.Agent = _DummyAgent

    adk_apps_mod = types.ModuleType("google.adk.apps")

    class _DummyApp:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.name = kwargs.get("name", "")
            self.root_agent = kwargs.get("root_agent")

    adk_apps_mod.App = _DummyApp

    adk_mod.agents = adk_agents_mod
    adk_mod.apps = adk_apps_mod
    google_mod.adk = adk_mod
    sys.modules["google.adk"] = adk_mod
    sys.modules["google.adk.agents"] = adk_agents_mod
    sys.modules["google.adk.apps"] = adk_apps_mod

    cloud_mod = types.ModuleType("google.cloud")
    bq_mod = types.ModuleType("google.cloud.bigquery")
    bq_mod.Client = mock.MagicMock
    bq_mod.QueryJobConfig = mock.MagicMock

    sm_mod = types.ModuleType("google.cloud.secretmanager")
    sm_mod.SecretManagerServiceClient = mock.MagicMock

    cloud_mod.bigquery = bq_mod
    cloud_mod.secretmanager = sm_mod
    google_mod.cloud = cloud_mod
    sys.modules["google.cloud"] = cloud_mod
    sys.modules["google.cloud.bigquery"] = bq_mod
    sys.modules["google.cloud.secretmanager"] = sm_mod


_ensure_google_stubs()
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

auditor = importlib.import_module("auditor_agent.agent")


class _FakeQueryJob:
    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return self._rows


class TestAuditorToolRegistration(unittest.TestCase):
    """Verifies analytics & query tools are registered on auditor_agent root_agent."""

    def test_analytics_and_default_query_tools_registered(self) -> None:
        tools = auditor.root_agent.tools
        self.assertIn(auditor.get_analytics_summary, tools)
        self.assertIn(auditor.get_analytics_charts, tools)
        self.assertIn(auditor.get_default_audit_queries, tools)

    def test_get_default_audit_queries_signature_and_json_serializable(self) -> None:
        sig = inspect.signature(auditor.get_default_audit_queries)
        self.assertIn("project_id", sig.parameters)
        self.assertEqual(sig.parameters["project_id"].default, auditor.PROJECT_ID)

        queries = auditor.get_default_audit_queries("")
        self.assertIsInstance(queries, list)
        self.assertGreater(len(queries), 0)
        # Ensure JSON-serializable for ADK tool responses
        encoded = json.dumps(queries)
        self.assertIsInstance(encoded, str)

        custom_queries = auditor.get_default_audit_queries("custom-proj-123")
        self.assertTrue(any("custom-proj-123" in q["sql"] for q in custom_queries))

    def test_root_agent_instruction_mentions_direct_tool_routing(self) -> None:
        instruction = auditor.root_agent.instruction
        for tool_name in (
            "get_analytics_summary",
            "get_analytics_charts",
            "get_default_audit_queries",
            "query_customer_analysis_static_bq",
            "process_customer_analysis_query",
            "run_audit_pipeline",
        ):
            self.assertIn(tool_name, instruction)


class TestGetAnalyticsSummary(unittest.TestCase):
    """Tests get_analytics_summary with mocked BigQuery, empty tables, and 404 errors."""

    def test_summary_success_schema_and_location(self) -> None:
        fake_client = mock.MagicMock()
        captured_calls = []

        def _fake_query(sql, job_config=None, location=None):
            captured_calls.append((sql, location))
            if "demo.customer_ratings" in sql:
                return _FakeQueryJob([{"total": 42, "avg_score": 4.66}])
            if "agent_telemetry.v_llm_response" in sql:
                return _FakeQueryJob([{"avg_lat": 1.84}])
            raise AssertionError(f"Unexpected SQL: {sql}")

        fake_client.query.side_effect = _fake_query

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client) as mock_client_cls, \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_summary("proj-analytics")

        mock_client_cls.assert_called_once_with(project="proj-analytics")
        self.assertEqual(len(captured_calls), 2)
        for sql, loc in captured_calls:
            self.assertIn("proj-analytics.", sql)
            self.assertEqual(loc, auditor.BQ_LOCATION)

        self.assertEqual(
            result,
            {
                "status": "SUCCESS",
                "total_sessions": 42,
                "avg_rating": 4.7,
                "avg_latency_s": 1.8,
                "token_savings_percent": None,
            },
        )
        json.dumps(result)

    def test_summary_empty_tables_graceful(self) -> None:
        fake_client = mock.MagicMock()

        def _fake_query(sql, job_config=None, location=None):
            if "demo.customer_ratings" in sql:
                return _FakeQueryJob([{"total": 0, "avg_score": None}])
            if "agent_telemetry.v_llm_response" in sql:
                return _FakeQueryJob([{"avg_lat": None}])
            return _FakeQueryJob([])

        fake_client.query.side_effect = _fake_query

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client), \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_summary("")

        self.assertEqual(
            set(result.keys()),
            {"status", "total_sessions", "avg_rating", "avg_latency_s", "token_savings_percent"},
        )
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["total_sessions"], 0)
        self.assertIsNone(result["avg_rating"])
        self.assertIsNone(result["avg_latency_s"])
        self.assertIsNone(result["token_savings_percent"])

    def test_summary_404_tables_surfaces_user_friendly_error(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.side_effect = Exception("404 Not found: Table demo.customer_ratings")

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client), \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_summary("proj-missing")

        self.assertEqual(result["status"], "ERROR")
        self.assertIsNone(result["total_sessions"])
        self.assertIsNone(result["avg_rating"])
        self.assertIsNone(result["avg_latency_s"])
        self.assertIn("error", result)
        self.assertIn("user_message", result)
        self.assertIn("not available", result["error"].lower())
        self.assertNotIn("Table demo.customer_ratings", result["error"])
        json.dumps(result)


class TestGetAnalyticsCharts(unittest.TestCase):
    """Tests get_analytics_charts with mocked BigQuery, empty tables, and 404 errors."""

    def test_charts_success_schema_multiday_and_fallback_turns(self) -> None:
        fake_client = mock.MagicMock()
        captured_locations = []

        t1 = datetime.datetime(2026, 12, 1, 10, 0, tzinfo=datetime.timezone.utc)
        t2 = datetime.datetime(2026, 12, 2, 11, 15, tzinfo=datetime.timezone.utc)

        def _fake_query(sql, job_config=None, location=None):
            captured_locations.append(location)
            if "demo.customer_ratings" in sql:
                return _FakeQueryJob([
                    {"rating": 1, "cnt": 2},
                    {"rating": 4, "cnt": 5},
                    {"rating": 5, "cnt": 10},
                ])
            if "v_tool_completed" in sql:
                return _FakeQueryJob([
                    {"tool_name": "check_order_status", "cnt": 7},
                    {"tool_name": "initiate_return", "cnt": 3},
                    {"tool_name": "untracked_tool", "cnt": 99},
                ])
            if "APPROX_QUANTILES" in sql:
                return _FakeQueryJob([
                    {"bucket_time": t1, "time_label_hm": "10:00", "time_label_full": "12/01 10:00", "avg_s": 1.25, "p95_s": 2.5},
                    {"bucket_time": t2, "time_label_hm": "11:15", "time_label_full": "12/02 11:15", "avg_s": 1.75, "p95_s": 3.1},
                ])
            if "COALESCE(usage_total_tokens" in sql:
                return _FakeQueryJob([
                    {"bucket_time": t1, "time_label_hm": "10:00", "time_label_full": "12/01 10:00", "prompt_tokens": 500, "completion_tokens": 120, "total_tokens": 620},
                ])
            if "WITH latest_session" in sql:
                # Force fallback query path
                return _FakeQueryJob([])
            if "ORDER BY timestamp DESC" in sql and "LIMIT 6" in sql:
                return _FakeQueryJob([
                    {"usage_prompt_tokens": 300, "usage_completion_tokens": 60},
                    {"usage_prompt_tokens": 200, "usage_completion_tokens": 40},
                ])
            raise AssertionError(f"Unexpected SQL: {sql}")

        fake_client.query.side_effect = _fake_query

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client) as mock_client_cls, \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_charts("proj-charts")

        mock_client_cls.assert_called_once_with(project="proj-charts")
        self.assertEqual(len(captured_locations), 6)
        self.assertTrue(all(loc == auditor.BQ_LOCATION for loc in captured_locations))

        self.assertEqual(
            set(result.keys()),
            {
                "status",
                "ratings_dist",
                "latency_timeline",
                "tokens_timeline",
                "tokens_over_time",
                "tokens_by_turn",
                "tools_breakdown",
            },
        )
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["ratings_dist"], [2, 0, 0, 5, 10])
        self.assertEqual(result["tools_breakdown"], [7, 0, 0, 3, 0])
        self.assertEqual(
            result["latency_timeline"],
            {
                "labels": ["12/01 10:00", "12/02 11:15"],
                "avg": [1.25, 1.75],
                "p95": [2.5, 3.1],
            },
        )
        expected_tokens_time = {
            "labels": ["10:00"],
            "input_tokens": [500],
            "output_tokens": [120],
            "total_tokens": [620],
        }
        self.assertEqual(result["tokens_timeline"], expected_tokens_time)
        self.assertEqual(result["tokens_over_time"], expected_tokens_time)
        # Fallback rows are reversed into chronological order
        self.assertEqual(
            result["tokens_by_turn"],
            {
                "labels": ["Turn 1", "Turn 2"],
                "input_tokens": [200, 300],
                "output_tokens": [40, 60],
            },
        )
        json.dumps(result)

    def test_charts_empty_tables_returns_empty_series(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.query.return_value = _FakeQueryJob([])

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client), \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_charts("proj-empty")

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["ratings_dist"], [0, 0, 0, 0, 0])
        self.assertEqual(result["tools_breakdown"], [0, 0, 0, 0, 0])
        self.assertEqual(result["latency_timeline"], {"labels": [], "avg": [], "p95": []})
        self.assertEqual(result["tokens_timeline"], result["tokens_over_time"])
        self.assertEqual(result["tokens_by_turn"], {"labels": [], "input_tokens": [], "output_tokens": []})

    def test_charts_partial_404_surfaces_partial_error_without_mock_data(self) -> None:
        fake_client = mock.MagicMock()

        def _fake_query(sql, job_config=None, location=None):
            if "demo.customer_ratings" in sql:
                raise Exception("404 Not found: Table demo.customer_ratings")
            if "v_tool_completed" in sql:
                return _FakeQueryJob([{"tool_name": "search_product_catalog", "cnt": 9}])
            raise Exception("404 Not found: Table agent_telemetry.v_llm_response")

        fake_client.query.side_effect = _fake_query

        with mock.patch.object(auditor.bigquery, "Client", return_value=fake_client), \
             mock.patch.object(auditor.bigquery, "QueryJobConfig", return_value=mock.sentinel.cfg):
            result = auditor.get_analytics_charts("proj-partial-404")

        # Failed charts must NOT contain mocked data; live tools data is preserved and errors are surfaced
        self.assertEqual(result["status"], "PARTIAL_ERROR")
        self.assertIn("error", result)
        self.assertIn("errors", result)
        self.assertIn("ratings_dist", result["errors"])
        self.assertNotIn("Table demo.customer_ratings", result["error"])
        self.assertEqual(result["ratings_dist"], [0, 0, 0, 0, 0])
        self.assertEqual(result["tools_breakdown"], [0, 9, 0, 0, 0])
        self.assertEqual(result["latency_timeline"], {"labels": [], "avg": [], "p95": []})
        self.assertEqual(
            result["tokens_over_time"],
            {"labels": [], "input_tokens": [], "output_tokens": [], "total_tokens": []},
        )
        self.assertEqual(
            result["tokens_by_turn"],
            {"labels": [], "input_tokens": [], "output_tokens": []},
        )
        json.dumps(result)


if __name__ == "__main__":
    unittest.main()
