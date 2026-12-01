"""Unit tests for Customer Service Agent BigQuery telemetry warm-container recovery."""

from __future__ import annotations

import asyncio
import importlib
import os
import pickle
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


class _StubBQConfig:
    def __init__(self, **kwargs):
        self.enabled = kwargs.get("enabled", True)
        self.__dict__.update(kwargs)


class _StubBQPlugin:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self._started = False
        self._schema_ready = False
        self._startup_error = None
        self._setup_failures = 0
        self._setup_retry_at = 0.0
        self._write_stream_name = None
        self._loop_state_by_loop = {}
        self.client = None
        self.parser = None
        self.offloader = None
        self._executor = None


def _ensure_google_stubs() -> None:
    """Install lightweight stubs for optional Google SDK packages if not installed locally."""
    try:
        import google.adk  # noqa: F401
        import google.cloud.secretmanager  # noqa: F401
        return
    except ImportError:
        pass

    def _pkg(name: str) -> types.ModuleType:
        if name in sys.modules:
            return sys.modules[name]
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod
        if "." in name:
            parent_name, attr = name.rsplit(".", 1)
            parent = _pkg(parent_name)
            setattr(parent, attr, mod)
        return mod

    g_auth = _pkg("google.auth")
    g_auth.default = lambda: (None, "test-project")  # type: ignore[attr-defined]

    g_genai = _pkg("google.genai")
    g_genai_types = _pkg("google.genai.types")

    class _DummyConfig:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    g_genai_types.GenerateContentConfig = _DummyConfig  # type: ignore[attr-defined]
    g_genai_types.ThinkingConfig = _DummyConfig  # type: ignore[attr-defined]
    g_genai.types = g_genai_types  # type: ignore[attr-defined]

    g_adk_agents = _pkg("google.adk.agents")
    g_adk_cb = _pkg("google.adk.agents.callback_context")
    g_adk_apps = _pkg("google.adk.apps")
    g_adk_bq_plugin = _pkg("google.adk.plugins.bigquery_agent_analytics_plugin")

    class _DummyAgent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _DummyApp:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _DummyCallbackContext:
        pass

    g_adk_agents.Agent = _DummyAgent  # type: ignore[attr-defined]
    g_adk_cb.CallbackContext = _DummyCallbackContext  # type: ignore[attr-defined]
    g_adk_apps.App = _DummyApp  # type: ignore[attr-defined]
    g_adk_bq_plugin.BigQueryLoggerConfig = _StubBQConfig  # type: ignore[attr-defined]
    g_adk_bq_plugin.BigQueryAgentAnalyticsPlugin = _StubBQPlugin  # type: ignore[attr-defined]

    g_bq = _pkg("google.cloud.bigquery")

    class _DummyBQClient:
        def __init__(self, **kwargs):
            pass

        def get_dataset(self, ref):
            return ref

        def create_dataset(self, dataset, exists_ok=True):
            return dataset

        def get_table(self, table_id):
            return table_id

        def close(self):
            pass

    g_bq.Client = _DummyBQClient  # type: ignore[attr-defined]
    g_bq.DatasetReference = lambda p, d: (p, d)  # type: ignore[attr-defined]
    g_bq.Dataset = lambda ref: types.SimpleNamespace(ref=ref)  # type: ignore[attr-defined]

    g_sm = _pkg("google.cloud.secretmanager")

    class _DummySMClient:
        def access_secret_version(self, request):
            raise RuntimeError("Mocked Secret Manager not configured")

    g_sm.SecretManagerServiceClient = _DummySMClient  # type: ignore[attr-defined]


REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_ensure_google_stubs()

with mock.patch.dict(
    os.environ, {"GOOGLE_CLOUD_PROJECT": "test-project", "GEMINI_API_KEY": "test-key-123"}
):
    cs_agent = importlib.import_module("customer_service_agent.agent")


class _FakeNotFound(Exception):
    code = 404


class _FakeServiceUnavailable(Exception):
    code = 503


class _FakeBQClient:
    def __init__(self, *, missing: bool = False, error: Exception | None = None):
        self.missing = missing
        self.error = error
        self.get_table_calls: list[str] = []
        self.closed = False

    def get_table(self, table_id: str):
        self.get_table_calls.append(table_id)
        if self.error is not None:
            raise self.error
        if self.missing:
            raise _FakeNotFound(f"404 Not found: Table {table_id}")
        return {"table_id": table_id}

    def close(self):
        self.closed = True


class TestBigQueryTelemetryRecovery(unittest.TestCase):
    def _make_plugin(self, *, ttl: float = 10.0) -> cs_agent.ResilientBigQueryAgentAnalyticsPlugin:
        cfg = cs_agent.BigQueryLoggerConfig(
            enabled=True,
            table_id="agent_events",
            flush_on_run_end=True,
            create_views=True,
            view_prefix="v",
        )
        return cs_agent.ResilientBigQueryAgentAnalyticsPlugin(
            project_id="test-project",
            dataset_id="agent_telemetry",
            table_id="agent_events",
            location="US",
            config=cfg,
            health_check_ttl=ttl,
        )

    def test_module_instantiates_resilient_plugin(self) -> None:
        self.assertIsInstance(
            cs_agent.telemetry_plugin,
            cs_agent.ResilientBigQueryAgentAnalyticsPlugin,
        )
        self.assertIsInstance(
            cs_agent.telemetry_plugin,
            cs_agent.BigQueryAgentAnalyticsPlugin,
        )

    def test_healthy_table_uses_ttl_cache_without_redundant_rpcs(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(missing=False)
        plugin.client = fake_client
        plugin._started = True
        plugin._schema_ready = True

        async def _run():
            await plugin._ensure_table_healthy()
            await plugin._ensure_table_healthy()
            await plugin._ensure_table_healthy()

        asyncio.run(_run())
        self.assertEqual(
            fake_client.get_table_calls,
            ["test-project.agent_telemetry.agent_events"],
        )

    def test_warm_container_recovers_when_table_is_missing(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(missing=True)
        plugin.client = fake_client
        plugin._started = True
        plugin._schema_ready = True
        plugin._startup_error = RuntimeError("stale error")
        plugin._setup_failures = 3
        plugin._setup_retry_at = 999999999.0
        plugin._write_stream_name = "projects/test-project/datasets/agent_telemetry/tables/agent_events/streams/old"
        plugin._loop_state_by_loop = {"stale_loop": object()}

        events: list[tuple[str, object]] = []

        async def fake_shutdown(timeout=None, *, close_background_transport=False):
            # Mimic real ADK 2.x shutdown(): clears _started & client, but keeps _schema_ready=True!
            events.append(("shutdown", (timeout, close_background_transport)))
            plugin._started = False
            plugin.client = None
            plugin._loop_state_by_loop.clear()

        async def fake_ensure_started():
            # At the moment _ensure_started() runs, _schema_ready MUST already be False
            # so _lazy_setup() will recreate agent_events and v_* views.
            events.append(
                (
                    "ensure_started",
                    {
                        "_schema_ready": plugin._schema_ready,
                        "_started": plugin._started,
                        "_setup_failures": plugin._setup_failures,
                        "_write_stream_name": plugin._write_stream_name,
                    },
                )
            )
            plugin._schema_ready = True
            plugin._started = True
            plugin.client = _FakeBQClient(missing=False)
            return "ok"

        plugin.shutdown = fake_shutdown  # type: ignore[method-assign]
        plugin._ensure_started = fake_ensure_started  # type: ignore[method-assign]

        with mock.patch.object(cs_agent, "ensure_bigquery_telemetry_dataset") as mock_ensure_ds:
            asyncio.run(plugin._ensure_table_healthy())
            # Second call immediately after recovery should hit TTL cache and do no RPCs
            asyncio.run(plugin._ensure_table_healthy())

        mock_ensure_ds.assert_called_once_with("test-project", "agent_telemetry")
        self.assertEqual(
            events,
            [
                ("shutdown", (2.0, True)),
                (
                    "ensure_started",
                    {
                        "_schema_ready": False,
                        "_started": False,
                        "_setup_failures": 0,
                        "_write_stream_name": None,
                    },
                ),
            ],
        )
        self.assertTrue(plugin._started)
        self.assertTrue(plugin._schema_ready)
        self.assertEqual(plugin.client.get_table_calls, [])

    def test_transient_non_not_found_error_preserves_plugin_state(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(error=_FakeServiceUnavailable("503 backend error"))
        plugin.client = fake_client
        plugin._started = True
        plugin._schema_ready = True

        shutdown_mock = mock.AsyncMock()
        plugin.shutdown = shutdown_mock  # type: ignore[method-assign]

        with mock.patch.object(cs_agent, "ensure_bigquery_telemetry_dataset") as mock_ensure_ds:
            asyncio.run(plugin._ensure_table_healthy())

        shutdown_mock.assert_not_called()
        mock_ensure_ds.assert_not_called()
        self.assertTrue(plugin._started)
        self.assertTrue(plugin._schema_ready)

    def test_drop_increase_in_after_run_invalidates_ttl_cache(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(missing=False)
        plugin.client = fake_client
        plugin._started = True
        plugin._schema_ready = True

        drop_stats = {"write_failed": 0}
        plugin.get_drop_stats = lambda: dict(drop_stats)  # type: ignore[method-assign]

        async def _run():
            # Initial check caches healthy state
            await plugin._ensure_table_healthy()
            self.assertEqual(len(fake_client.get_table_calls), 1)
            self.assertGreater(plugin._last_table_check_at, 0.0)

            # Turn finishes with 0 drops -> cache remains warm
            await plugin.after_run_callback(invocation_context=None)
            self.assertGreater(plugin._last_table_check_at, 0.0)

            # Next turn experiences a write drop -> cache is invalidated immediately
            drop_stats["write_failed"] = 1
            await plugin.after_run_callback(invocation_context=None)
            self.assertEqual(plugin._last_table_check_at, 0.0)

            # Following turn bypasses TTL and re-checks BigQuery immediately
            await plugin._ensure_table_healthy()
            self.assertEqual(len(fake_client.get_table_calls), 2)

        asyncio.run(_run())

    def test_shutdown_fallback_for_older_adk_signature_and_error_resilience(self) -> None:
        plugin = self._make_plugin(ttl=0.0)
        plugin.client = _FakeBQClient(missing=True)
        plugin._started = True
        plugin._schema_ready = True
        plugin._loop_state_by_loop = {"loop1": object()}

        called_legacy = {"called": False}

        async def legacy_shutdown():
            called_legacy["called"] = True
            raise RuntimeError("stale gRPC stream broken")

        ensure_called = {"called": False}

        async def fake_ensure_started():
            ensure_called["called"] = True
            plugin._started = True
            plugin._schema_ready = True
            return "ok"

        plugin.shutdown = legacy_shutdown  # type: ignore[method-assign]
        plugin._ensure_started = fake_ensure_started  # type: ignore[method-assign]

        with mock.patch.object(cs_agent, "ensure_bigquery_telemetry_dataset"):
            asyncio.run(plugin._ensure_table_healthy())

        self.assertTrue(called_legacy["called"])
        self.assertTrue(ensure_called["called"])
        self.assertEqual(plugin._loop_state_by_loop, {})
        self.assertIsNone(plugin.client)
        self.assertTrue(plugin._started)
        self.assertTrue(plugin._schema_ready)

    def test_disabled_plugin_skips_health_check(self) -> None:
        plugin = self._make_plugin(ttl=0.0)
        plugin.config.enabled = False
        fake_client = _FakeBQClient(missing=True)
        plugin.client = fake_client

        asyncio.run(plugin._ensure_table_healthy())
        self.assertEqual(fake_client.get_table_calls, [])

    def test_concurrent_calls_coalesce_single_health_check(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(missing=False)
        plugin.client = fake_client

        async def _run():
            await asyncio.gather(
                plugin._ensure_table_healthy(),
                plugin._ensure_table_healthy(),
                plugin._ensure_table_healthy(),
            )

        asyncio.run(_run())
        self.assertEqual(len(fake_client.get_table_calls), 1)

    def test_pickle_roundtrip_preserves_config_and_resets_locks(self) -> None:
        plugin = self._make_plugin(ttl=15.0)
        plugin._last_table_check_at = 12345.0

        async def _touch_lock():
            plugin._get_health_check_lock()

        asyncio.run(_touch_lock())

        restored = pickle.loads(pickle.dumps(plugin))
        self.assertIsInstance(restored, cs_agent.ResilientBigQueryAgentAnalyticsPlugin)
        self.assertEqual(restored._health_check_ttl, 15.0)
        self.assertEqual(restored._last_table_check_at, 0.0)
        self.assertIsNotNone(restored._health_check_locks)

    def test_callbacks_trigger_health_check_before_delegating(self) -> None:
        plugin = self._make_plugin(ttl=60.0)
        fake_client = _FakeBQClient(missing=False)
        plugin.client = fake_client

        async def _run():
            # Patch super-class callbacks cleanly if present (real ADK) or absent (stubs)
            with mock.patch.object(
                cs_agent.BigQueryAgentAnalyticsPlugin,
                "on_user_message_callback",
                new=mock.AsyncMock(return_value=None),
                create=True,
            ) as mock_user_cb, mock.patch.object(
                cs_agent.BigQueryAgentAnalyticsPlugin,
                "before_run_callback",
                new=mock.AsyncMock(return_value=None),
                create=True,
            ) as mock_before_cb:
                await plugin.on_user_message_callback(
                    invocation_context=None, user_message=None
                )
                await plugin.before_run_callback(invocation_context=None)
                mock_user_cb.assert_awaited_once()
                mock_before_cb.assert_awaited_once()

        asyncio.run(_run())
        # Both callbacks ran in the same turn, but TTL cache kept it to 1 get_table RPC
        self.assertEqual(
            fake_client.get_table_calls,
            ["test-project.agent_telemetry.agent_events"],
        )


if __name__ == "__main__":
    unittest.main()
