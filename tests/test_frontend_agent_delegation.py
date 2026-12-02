"""Unit tests verifying frontend delegates all operations to the 3 deployed Agent Engine agents and never touches BigQuery directly."""

import ast
import json
import os
import pathlib
import sys
import types
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _ensure_flask_available() -> None:
    """Uses real Flask if installed; otherwise registers a minimal stdlib Flask shim for unit tests."""
    try:
        import flask  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    flask_mod = types.ModuleType("flask")

    class _Response:
        def __init__(self, body="", status=200, mimetype="application/json", headers=None):
            self.data = body.encode("utf-8") if isinstance(body, str) else body
            self.status_code = status
            self.mimetype = mimetype
            self.headers = dict(headers or {})

        def get_json(self):
            return json.loads(self.data.decode("utf-8"))

    class _RequestProxy:
        def __init__(self):
            self.path = "/"
            self.args = {}
            self._json = None

        def get_json(self, silent=False):
            return self._json

    request_proxy = _RequestProxy()

    def jsonify(obj):
        return _Response(json.dumps(obj), status=200, mimetype="application/json")

    def render_template(*_args, **_kwargs):
        return ""

    class _TestClient:
        def __init__(self, flask_app):
            self._app = flask_app

        def _dispatch(self, method, url, json_body=None):
            parsed = urlsplit(url)
            request_proxy.path = parsed.path
            request_proxy.args = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
            request_proxy._json = json_body
            handler = self._app._routes.get((parsed.path, method.upper()))
            if handler is None:
                return _Response(json.dumps({"error": "Not Found"}), status=404)
            result = handler()
            if isinstance(result, tuple):
                resp, status = result[0], result[1]
                if isinstance(resp, _Response):
                    resp.status_code = status
                else:
                    resp = _Response(str(resp), status=status)
            elif isinstance(result, _Response):
                resp = result
            else:
                resp = _Response(str(result), status=200)
            for hook in self._app._after_hooks:
                resp = hook(resp)
            return resp

        def get(self, url):
            return self._dispatch("GET", url)

        def post(self, url, json=None):
            return self._dispatch("POST", url, json_body=json)

    class _Flask:
        def __init__(self, _name):
            self._routes = {}
            self._after_hooks = []

        def route(self, rule, methods=None):
            allowed = methods or ["GET"]

            def decorator(fn):
                for m in allowed:
                    self._routes[(rule, m.upper())] = fn
                return fn

            return decorator

        def after_request(self, fn):
            self._after_hooks.append(fn)
            return fn

        def test_client(self):
            return _TestClient(self)

    flask_mod.Flask = _Flask
    flask_mod.Response = _Response
    flask_mod.jsonify = jsonify
    flask_mod.render_template = render_template
    flask_mod.request = request_proxy
    sys.modules["flask"] = flask_mod


_ensure_flask_available()

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FRONTEND_APP_PATH = REPO_ROOT / "frontend" / "app.py"
FRONTEND_REQS_PATH = REPO_ROOT / "frontend" / "requirements.txt"


class TestFrontendNoBigQueryStatic(unittest.TestCase):
    """AST & source verification ensuring frontend never imports or calls BigQuery directly."""

    def test_frontend_app_has_zero_bigquery_imports_or_client_calls(self):
        source = FRONTEND_APP_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(FRONTEND_APP_PATH))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(
                        "bigquery",
                        alias.name.lower(),
                        f"Forbidden BigQuery import in frontend/app.py: {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lower()
                self.assertNotIn(
                    "bigquery",
                    mod,
                    f"Forbidden BigQuery from-import in frontend/app.py: {node.module}",
                )
                for alias in node.names:
                    self.assertNotEqual(
                        alias.name.lower(),
                        "bigquery",
                        f"Forbidden BigQuery import name in frontend/app.py: {alias.name}",
                    )

        self.assertNotIn("google.cloud.bigquery", source)
        self.assertNotIn("bigquery.Client", source)
        self.assertNotIn("BQ_LOCATION", source)
        self.assertNotIn("def query_analytics_summary_data", source)
        self.assertNotIn("def query_analytics_charts_data", source)

    def test_frontend_app_has_no_eager_top_level_agent_imports(self):
        source = FRONTEND_APP_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(FRONTEND_APP_PATH))
        forbidden_top_level = ("customer_agent", "customer_service_agent", "auditor_agent")

        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                for name in names:
                    for mod_prefix in forbidden_top_level:
                        self.assertFalse(
                            name.startswith(mod_prefix),
                            f"Eager top-level agent import found: {name}",
                        )
            elif isinstance(node, ast.Try):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.ImportFrom) and sub.module:
                        for mod_prefix in forbidden_top_level:
                            self.assertFalse(
                                sub.module.startswith(mod_prefix),
                                f"Eager top-level try/import of agent found: {sub.module}",
                            )

    def test_frontend_requirements_excludes_bigquery_packages(self):
        reqs = FRONTEND_REQS_PATH.read_text(encoding="utf-8").lower()
        self.assertNotIn("google-cloud-bigquery", reqs)
        self.assertNotIn("google-cloud-bigquery-storage", reqs)
        self.assertNotIn("pyarrow", reqs)


class TestFrontendAgentDelegation(unittest.TestCase):
    def test_extract_agent_engine_events_parses_text_tools_and_responses(self):
        import frontend.app as frontend_app

        events = [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"function_call": {"name": "check_order_status", "args": {"order_id": "ORD-1001"}}}
                    ],
                }
            },
            {
                "content": {
                    "role": "user",
                    "parts": [
                        {
                            "function_response": {
                                "name": "check_order_status",
                                "response": {"result": "Delivered"},
                            }
                        }
                    ],
                }
            },
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "Your order ORD-1001 was delivered. Please check the cables first."}],
                }
            },
        ]

        text, tools, calls, responses = frontend_app._extract_agent_engine_events(events)
        self.assertEqual(text, "Your order ORD-1001 was delivered. Please check the cables first.")
        self.assertEqual(tools, ["check_order_status"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], {"order_id": "ORD-1001"})
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["name"], "check_order_status")

    def test_execute_service_turn_delegates_to_agent_engine(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {"function_call": {"name": "lookup_warranty_policy", "args": {"category_or_product": "TV"}}},
                        {"text": "Please power cycle the unit first. We cannot dispatch a technician yet."},
                    ]
                }
            }
        ]

        with patch.object(frontend_app, "CUSTOMER_SERVICE_AGENT_ID", "1111111111111111111"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            text, tools = frontend_app._execute_service_turn(
                adk_session_id="sess-123",
                adk_user_id="cust_999",
                last_customer_text="My TV has audio dropouts.",
                persona={"product": "LG OLED TV"},
                history=[],
            )

        fake_engine.stream_query.assert_called_once_with(
            user_id="cust_999",
            session_id="sess-123",
            message="My TV has audio dropouts.",
        )
        self.assertIn("power cycle", text)
        self.assertEqual(tools, ["lookup_warranty_policy"])

    def test_initiate_customer_persona_delegates_to_customer_agent_engine(self):
        import frontend.app as frontend_app

        fake_persona = {
            "customer_id": 424242,
            "customer_name": "Elena Rostova",
            "category": "Hardware Malfunction",
            "product": "LG C4 OLED TV",
            "order_id": "ORD-1001",
            "opening": "My TV audio keeps cutting out.",
            "patience": "Moderate",
        }
        fake_engine = MagicMock()
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {
                            "function_response": {
                                "name": "generate_customer_persona",
                                "response": fake_persona,
                            }
                        }
                    ]
                }
            },
            {
                "content": {
                    "parts": [{"text": "My TV audio keeps cutting out."}]
                }
            },
        ]

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            persona = frontend_app._initiate_customer_persona_via_agent("cust-sess-1", "cust_424242")

        fake_engine.stream_query.assert_called_once()
        self.assertEqual(persona["customer_name"], "Elena Rostova")
        self.assertEqual(persona["order_id"], "ORD-1001")

    def test_evaluate_and_persist_rating_delegates_to_customer_agent_engine(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {
                            "function_call": {
                                "name": "write_customer_rating_to_bigquery",
                                "args": {
                                    "customer_id": 424242,
                                    "customer_name": "Elena Rostova",
                                    "rating": 2,
                                    "description": "Too many diagnostic hoops.",
                                },
                            }
                        }
                    ]
                }
            },
            {
                "content": {
                    "parts": [
                        {
                            "function_response": {
                                "name": "write_customer_rating_to_bigquery",
                                "response": {
                                    "status": "success",
                                    "row": {
                                        "rating": 2,
                                        "description": "Too many diagnostic hoops.",
                                    },
                                },
                            }
                        }
                    ]
                }
            },
        ]

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            rating, desc, persisted = frontend_app._evaluate_and_persist_customer_rating(
                cust_session_id="cust-sess-1",
                cust_user_id="cust_424242",
                persona={"customer_id": 424242, "customer_name": "Elena Rostova"},
                history=[],
                aborted=False,
            )

        self.assertEqual(rating, 2)
        self.assertEqual(desc, "Too many diagnostic hoops.")
        self.assertTrue(persisted)

    def test_local_write_customer_rating_disabled_when_customer_agent_id_set(self):
        import frontend.app as frontend_app

        with patch.object(frontend_app, "CUSTOMER_AGENT_ID", "2222222222222222222"):
            result = frontend_app._local_write_customer_rating(
                customer_id=123,
                customer_name="Test User",
                rating=5,
                description="Great!",
            )
        self.assertFalse(result)

    def test_call_auditor_agent_tool_extracts_function_response_and_text_json_fallback(self):
        import frontend.app as frontend_app

        fake_engine = MagicMock()
        fake_engine.create_session.return_value = {"id": "aud-sess-1"}
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {
                            "function_response": {
                                "name": "get_analytics_summary",
                                "response": {
                                    "result": {
                                        "total_sessions": 42,
                                        "avg_rating": 4.5,
                                        "avg_latency_s": 1.9,
                                        "token_savings_percent": "28%",
                                    }
                                },
                            }
                        }
                    ]
                }
            }
        ]

        with patch.object(frontend_app, "AUDITOR_AGENT_ID", "3333333333333333333"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            res = frontend_app._call_auditor_agent_tool("get_analytics_summary", "Run summary")

        self.assertEqual(res["total_sessions"], 42)
        self.assertEqual(res["avg_rating"], 4.5)

        # Verify JSON-from-text fallback when no matching function_response is emitted
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {"text": '```json\n{"total_sessions": 10, "avg_rating": 4.1}\n```'}
                    ]
                }
            }
        ]
        with patch.object(frontend_app, "AUDITOR_AGENT_ID", "3333333333333333333"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine):
            res_text = frontend_app._call_auditor_agent_tool("get_analytics_summary", "Run summary")

        self.assertEqual(res_text["total_sessions"], 10)
        self.assertEqual(res_text["avg_rating"], 4.1)

    def test_all_six_auditor_and_analytics_endpoints_delegate_to_auditor_agent(self):
        import frontend.app as frontend_app

        client = frontend_app.app.test_client()

        mock_responses = {
            "run_audit_pipeline": {
                "status": "COMPLETED",
                "timestamp": "2026-12-01T12:00:00Z",
                "detected_issues": ["Long response latency"],
                "queries": [{"id": "q1", "title": "Stage 1"}],
            },
            "get_default_audit_queries": [
                {"id": "stage_1_feedback", "title": "Customer Feedback AI Pushdown"}
            ],
            "query_customer_analysis_static_bq": {
                "status": "SUCCESS",
                "kpis": {"overall_csat": 4.4},
                "sentiment": {"positive": 10, "neutral": 2, "negative": 1},
            },
            "process_customer_analysis_query": {
                "status": "SUCCESS",
                "question": "Top complaints?",
                "answer_summary": "Delivery delays.",
                "a2ui_payload": [],
            },
            "get_analytics_summary": {
                "total_sessions": 33,
                "avg_rating": 4.6,
                "avg_latency_s": 1.7,
                "token_savings_percent": "28%",
            },
            "get_analytics_charts": {
                "ratings_dist": [0, 1, 2, 10, 20],
                "latency_timeline": {"labels": ["12:00"], "avg": [1.7], "p95": [2.5]},
                "tokens_timeline": {"labels": ["12:00"], "input_tokens": [100], "output_tokens": [40], "total_tokens": [140]},
                "tokens_over_time": {"labels": ["12:00"], "input_tokens": [100], "output_tokens": [40], "total_tokens": [140]},
                "tokens_by_turn": {"labels": ["Turn 1"], "input_tokens": [100], "output_tokens": [40]},
                "tools_breakdown": [5, 4, 3, 2, 1],
            },
        }

        called_tools = []

        import threading

        main_tid = threading.get_ident()

        def _fake_call_auditor(tool_name, prompt, user_id_prefix="frontend_auditor"):
            if threading.get_ident() == main_tid:
                called_tools.append(tool_name)
            return mock_responses[tool_name]

        with patch.object(frontend_app, "AUDITOR_AGENT_ID", "3333333333333333333"), \
             patch.object(frontend_app, "_call_auditor_agent_tool", side_effect=_fake_call_auditor), \
             patch.object(frontend_app, "invalidate_prewarm_pool"), \
             patch.object(frontend_app, "LATEST_AUDITOR_QUERIES", []), \
             patch.object(frontend_app, "LATEST_AUDIT_REPORT", None), \
             patch.object(frontend_app, "CUSTOMER_ANALYSIS_CACHE", None), \
             patch.object(frontend_app, "ANALYTICS_SUMMARY_CACHE", None), \
             patch.object(frontend_app, "ANALYTICS_CHARTS_CACHE", None):

            # 1. GET /api/auditor/queries (uncached -> get_default_audit_queries)
            r_queries = client.get("/api/auditor/queries")
            self.assertEqual(r_queries.status_code, 200)
            self.assertEqual(r_queries.get_json()["total_queries"], 1)

            # 2. POST /api/auditor/run -> run_audit_pipeline
            r_run = client.post("/api/auditor/run")
            self.assertEqual(r_run.status_code, 200)
            self.assertEqual(r_run.get_json()["status"], "COMPLETED")

            # 3. GET /api/customer-analysis/dashboard -> query_customer_analysis_static_bq
            r_dash = client.get("/api/customer-analysis/dashboard?refresh=true")
            self.assertEqual(r_dash.status_code, 200)
            self.assertEqual(r_dash.get_json()["kpis"]["overall_csat"], 4.4)

            # 4. POST /api/customer-analysis/query -> process_customer_analysis_query
            r_q = client.post("/api/customer-analysis/query", json={"question": "Top complaints?"})
            self.assertEqual(r_q.status_code, 200)
            self.assertEqual(r_q.get_json()["answer_summary"], "Delivery delays.")

            # 5. GET /api/analytics/summary -> get_analytics_summary
            r_sum = client.get("/api/analytics/summary?refresh=true")
            self.assertEqual(r_sum.status_code, 200)
            self.assertEqual(r_sum.get_json()["total_sessions"], 33)

            # 6. GET /api/analytics/charts -> get_analytics_charts
            r_charts = client.get("/api/analytics/charts?refresh=true")
            self.assertEqual(r_charts.status_code, 200)
            self.assertEqual(r_charts.get_json()["ratings_dist"], [0, 1, 2, 10, 20])

        self.assertEqual(
            called_tools,
            [
                "get_default_audit_queries",
                "run_audit_pipeline",
                "query_customer_analysis_static_bq",
                "process_customer_analysis_query",
                "get_analytics_summary",
                "get_analytics_charts",
            ],
        )

    def test_agent_instructions_endpoint_delegates_to_customer_service_agent_engine(self):
        import frontend.app as frontend_app

        full_instructions = (
            "Base CS instructions.\n\n"
            "---\n"
            "## ACTIVE DYNAMIC OPEN KNOWLEDGE FORMAT (OKF) DIRECTIVES\n"
            "The following operational rules were analyzed and committed by the Auditor Agent:\n\n"
            "- Waive restocking fee for defective appliances.\n\n"
            "======================================================\n"
            "CRITICAL RESPONSE STYLE\n"
        )
        fake_engine = MagicMock()
        fake_engine.create_session.return_value = {"id": "cs-instr-sess-1"}
        fake_engine.stream_query.return_value = [
            {
                "content": {
                    "parts": [
                        {
                            "function_response": {
                                "name": "get_instructions",
                                "response": {"result": full_instructions},
                            }
                        }
                    ]
                }
            }
        ]

        client = frontend_app.app.test_client()
        with patch.object(frontend_app, "CUSTOMER_SERVICE_AGENT_ID", "1111111111111111111"), \
             patch.object(frontend_app, "_get_agent_engine", return_value=fake_engine), \
             patch.object(frontend_app, "_get_local_customer_service_module", side_effect=AssertionError("Must not import locally")):
            resp = client.get("/api/agent/instructions")

        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertEqual(payload["instructions"], full_instructions)
        self.assertTrue(payload["has_dynamic_context"])
        self.assertIn("Waive restocking fee", payload["dynamic_context"])
        fake_engine.create_session.assert_called_once()
        fake_engine.stream_query.assert_called_once()


if __name__ == "__main__":
    unittest.main()
