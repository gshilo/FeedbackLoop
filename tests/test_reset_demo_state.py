"""Unit tests for BigQuery truncation hardening in reset_demo_state.py."""

import contextlib
import io
import os
import subprocess
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import reset_demo_state


class _FakeNotFound(Exception):
    """Fake google.api_core.exceptions.NotFound."""

    code = 404


class _FakeForbidden(Exception):
    """Fake google.api_core.exceptions.Forbidden."""

    code = 403


def _build_fake_google_modules(mock_client):
    """Builds minimal stub google.cloud.bigquery and google.api_core.exceptions modules."""
    google_mod = types.ModuleType("google")
    cloud_mod = types.ModuleType("google.cloud")
    bigquery_mod = types.ModuleType("google.cloud.bigquery")
    api_core_mod = types.ModuleType("google.api_core")
    exceptions_mod = types.ModuleType("google.api_core.exceptions")

    bigquery_mod.Client = MagicMock(return_value=mock_client)
    exceptions_mod.NotFound = _FakeNotFound

    cloud_mod.bigquery = bigquery_mod
    api_core_mod.exceptions = exceptions_mod
    google_mod.cloud = cloud_mod
    google_mod.api_core = api_core_mod

    return {
        "google": google_mod,
        "google.cloud": cloud_mod,
        "google.cloud.bigquery": bigquery_mod,
        "google.api_core": api_core_mod,
        "google.api_core.exceptions": exceptions_mod,
    }


class TestTruncateBigQueryTables(unittest.TestCase):
    def test_truncates_both_tables_when_present(self):
        mock_client = MagicMock()
        before_table = MagicMock(num_rows=12)
        after_table = MagicMock(num_rows=0)
        mock_client.get_table.side_effect = [
            before_table,
            after_table,
            before_table,
            after_table,
        ]
        mock_job = MagicMock()
        mock_client.query.return_value = mock_job

        fake_mods = _build_fake_google_modules(mock_client)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, fake_mods), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.truncate_bigquery_tables("test-proj", dry_run=False)

        self.assertTrue(ok)
        self.assertEqual(mock_client.query.call_count, 2)
        queries = [call.args[0] for call in mock_client.query.call_args_list]
        self.assertEqual(
            queries,
            [
                "TRUNCATE TABLE `test-proj.demo.customer_ratings`",
                "TRUNCATE TABLE `test-proj.agent_telemetry.agent_events`",
            ],
        )
        self.assertEqual(stderr.getvalue(), "")

    def test_skips_missing_agent_events_table_on_404_not_found(self):
        mock_client = MagicMock()
        before_ratings = MagicMock(num_rows=5)
        after_ratings = MagicMock(num_rows=0)

        def get_table_side_effect(table_id):
            if table_id == "test-proj.agent_telemetry.agent_events":
                raise _FakeNotFound("404 Not found: Table test-proj:agent_telemetry.agent_events")
            return get_table_side_effect.ratings_returns.pop(0)

        get_table_side_effect.ratings_returns = [before_ratings, after_ratings]
        mock_client.get_table.side_effect = get_table_side_effect
        mock_client.query.return_value = MagicMock()

        fake_mods = _build_fake_google_modules(mock_client)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, fake_mods), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.truncate_bigquery_tables("test-proj", dry_run=False)

        self.assertTrue(ok)
        mock_client.query.assert_called_once_with("TRUNCATE TABLE `test-proj.demo.customer_ratings`")
        self.assertIn("does not exist yet (404 NotFound); skipping truncation.", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_skips_when_truncate_query_raises_404_not_found(self):
        mock_client = MagicMock()
        mock_client.get_table.return_value = MagicMock(num_rows=3)
        mock_job = MagicMock()
        mock_job.result.side_effect = _FakeNotFound("404 Not found: Table")
        mock_client.query.return_value = mock_job

        fake_mods = _build_fake_google_modules(mock_client)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, fake_mods), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.truncate_bigquery_tables("test-proj", dry_run=False)

        self.assertTrue(ok)
        self.assertIn("does not exist yet (404 NotFound); skipping truncation.", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_returns_false_on_non_404_error(self):
        mock_client = MagicMock()
        mock_client.get_table.side_effect = [
            _FakeForbidden("403 Access Denied"),
            _FakeNotFound("404 Not found: Table"),
        ]

        fake_mods = _build_fake_google_modules(mock_client)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, fake_mods), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.truncate_bigquery_tables("test-proj", dry_run=False)

        self.assertFalse(ok)
        self.assertIn("[ERROR] Failed to truncate table 'test-proj.demo.customer_ratings'", stderr.getvalue())
        self.assertIn("test-proj.agent_telemetry.agent_events", stdout.getvalue())

    def test_dry_run_skips_query_and_handles_404(self):
        mock_client = MagicMock()
        mock_client.get_table.side_effect = [
            MagicMock(num_rows=4),
            _FakeNotFound("404 Not found: Table"),
        ]

        fake_mods = _build_fake_google_modules(mock_client)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, fake_mods), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.truncate_bigquery_tables("test-proj", dry_run=True)

        self.assertTrue(ok)
        mock_client.query.assert_not_called()
        self.assertIn("[DRY-RUN] Would execute: TRUNCATE TABLE `test-proj.demo.customer_ratings`", stdout.getvalue())
        self.assertIn("does not exist yet (404 NotFound); skipping truncation.", stdout.getvalue())


class TestTruncateBigQueryViaCli(unittest.TestCase):
    def test_cli_skips_missing_table_on_not_found(self):
        show_missing = subprocess.CompletedProcess(
            args=["bq", "show"],
            returncode=1,
            stdout="BigQuery error in show operation: Not found: Table test-proj:agent_telemetry.agent_events",
            stderr="",
        )
        show_ok = subprocess.CompletedProcess(
            args=["bq", "show"],
            returncode=0,
            stdout='{"numRows": "7"}',
            stderr="",
        )
        query_ok = subprocess.CompletedProcess(
            args=["bq", "query"],
            returncode=0,
            stdout="",
            stderr="",
        )

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("shutil.which", return_value="/usr/bin/bq"), \
             patch("subprocess.run", side_effect=[show_ok, query_ok, show_missing]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state._truncate_bigquery_via_cli(
                "test-proj",
                ["demo.customer_ratings", "agent_telemetry.agent_events"],
                dry_run=False,
            )

        self.assertTrue(ok)
        self.assertIn("does not exist yet (404 NotFound); skipping truncation.", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_cli_fails_on_non_not_found_error(self):
        show_denied = subprocess.CompletedProcess(
            args=["bq", "show"],
            returncode=1,
            stdout="",
            stderr="BigQuery error in show operation: Access Denied",
        )

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("shutil.which", return_value="/usr/bin/bq"), \
             patch("subprocess.run", return_value=show_denied), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state._truncate_bigquery_via_cli(
                "test-proj",
                ["agent_telemetry.agent_events"],
                dry_run=False,
            )

        self.assertFalse(ok)
        self.assertIn("[ERROR] Failed to truncate table 'test-proj.agent_telemetry.agent_events'", stderr.getvalue())


class TestResetGitAndCliErrorSurfacing(unittest.TestCase):
    def test_reset_git_fails_when_ls_remote_errors_instead_of_assuming_branch_missing(self):
        clone_ok = subprocess.CompletedProcess(args=["git", "clone"], returncode=0, stdout="", stderr="")
        fetch_ok = subprocess.CompletedProcess(args=["git", "fetch"], returncode=0, stdout="", stderr="")
        ls_remote_err = subprocess.CompletedProcess(
            args=["git", "ls-remote"],
            returncode=128,
            stdout="",
            stderr="fatal: Could not read from remote repository.",
        )

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("subprocess.run", side_effect=[clone_ok, fetch_ok, ls_remote_err]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.reset_git_repository(
                project_id="test-proj",
                repo_url_ssh="example-org/example-okf-repo",
                deploy_key_override="-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
                dry_run=False,
            )

        self.assertFalse(ok)
        self.assertIn("[ERROR] Git reset failed:", stderr.getvalue())
        self.assertIn("check remote new_version branch", stderr.getvalue())

    def test_reset_git_fails_when_ls_files_errors_instead_of_assuming_empty_branch(self):
        ok_proc = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="refs/heads/new_version\n", stderr="")
        ls_files_err = subprocess.CompletedProcess(
            args=["git", "ls-files"],
            returncode=128,
            stdout="",
            stderr="fatal: index file corrupt",
        )

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("subprocess.run", side_effect=[ok_proc, ok_proc, ok_proc, ok_proc, ls_files_err]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ok = reset_demo_state.reset_git_repository(
                project_id="test-proj",
                repo_url_ssh="example-org/example-okf-repo",
                deploy_key_override="-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
                dry_run=False,
            )

        self.assertFalse(ok)
        self.assertIn("[ERROR] Git reset failed:", stderr.getvalue())
        self.assertIn("list tracked files on new_version", stderr.getvalue())

    def test_main_exits_with_clear_error_when_project_id_missing(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["reset_demo_state.py", "--project", "", "--yes"]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                reset_demo_state.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Google Cloud project ID could not be determined", stderr.getvalue())

    def test_main_exits_with_clear_error_when_key_file_unreadable(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(
            sys,
            "argv",
            [
                "reset_demo_state.py",
                "--project",
                "test-proj",
                "--okf-repo",
                "example-org/example-okf-repo",
                "--yes",
                "--key-file",
                "/nonexistent/deploy_key",
            ],
        ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                reset_demo_state.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Unable to read SSH deploy key file", stderr.getvalue())

    def test_main_requires_okf_repo_unless_skip_github(self):
        env_without_repo = {k: v for k, v in os.environ.items() if k != "OKF_GITHUB_REPO"}
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env_without_repo, clear=True), \
             patch.object(sys, "argv", ["reset_demo_state.py", "--project", "test-proj", "--yes", "--dry-run"]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                reset_demo_state.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("OKF GitHub repository is required", stderr.getvalue())

        stdout2, stderr2 = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env_without_repo, clear=True), \
             patch.object(reset_demo_state, "truncate_bigquery_tables", return_value=True) as mock_bq, \
             patch.object(
                 sys,
                 "argv",
                 ["reset_demo_state.py", "--project", "test-proj", "--skip-github", "--yes", "--dry-run"],
             ), \
             contextlib.redirect_stdout(stdout2), contextlib.redirect_stderr(stderr2):
            with self.assertRaises(SystemExit) as ctx2:
                reset_demo_state.main()

        self.assertEqual(ctx2.exception.code, 0)
        mock_bq.assert_called_once_with("test-proj", dry_run=True)

    def test_to_github_ssh_url_normalizes_all_formats(self):
        self.assertEqual(
            reset_demo_state.to_github_ssh_url("example-org/example-okf-repo"),
            "git@github.com:example-org/example-okf-repo.git",
        )
        self.assertEqual(
            reset_demo_state.to_github_ssh_url("https://github.com/example-org/example-okf-repo/"),
            "git@github.com:example-org/example-okf-repo.git",
        )
        self.assertEqual(
            reset_demo_state.to_github_ssh_url("git@github.com:example-org/example-okf-repo.git"),
            "git@github.com:example-org/example-okf-repo.git",
        )
        with self.assertRaises(ValueError):
            reset_demo_state.to_github_ssh_url("not-a-repo")


if __name__ == "__main__":
    unittest.main()
