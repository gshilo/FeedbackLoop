"""Unit tests for deploy.sh (syntax, CLI parsing, validation, and --dry-run)."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_SH = REPO_ROOT / "deploy.sh"


def _make_stub_bin_dir(tmp_dir: str) -> str:
    """Creates minimal stub gcloud and bq executables so tests never hit live GCP."""
    bin_dir = Path(tmp_dir) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    gcloud_stub = bin_dir / "gcloud"
    gcloud_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "version" ]]; then echo "Google Cloud SDK 500.0.0"; exit 0; fi\n'
        'if [[ "$1" == "config" && "$2" == "get-value" && "$3" == "project" ]]; then echo ""; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    gcloud_stub.chmod(gcloud_stub.stat().st_mode | stat.S_IXUSR)

    bq_stub = bin_dir / "bq"
    bq_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    bq_stub.chmod(bq_stub.stat().st_mode | stat.S_IXUSR)

    return str(bin_dir)


class TestDeploySh(unittest.TestCase):
    """Validates deploy.sh without mutating any GCP resources."""

    def _run_deploy(self, args, extra_env=None):
        with tempfile.TemporaryDirectory() as tmp_dir:
            stub_bin = _make_stub_bin_dir(tmp_dir)
            env = {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
                "HOME": os.environ.get("HOME", tmp_dir),
            }
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                [str(DEPLOY_SH), *args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

    def test_exists_executable_and_valid_bash_syntax(self):
        self.assertTrue(DEPLOY_SH.is_file(), "deploy.sh must exist at repository root")
        self.assertTrue(os.access(DEPLOY_SH, os.X_OK), "deploy.sh must be executable")
        res = subprocess.run(["bash", "-n", str(DEPLOY_SH)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"bash -n failed: {res.stderr}")

    def test_help_flag(self):
        res = self._run_deploy(["--help"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Usage: ./deploy.sh", res.stdout)
        self.assertIn("--enable-iap", res.stdout)
        self.assertIn("--create-service-account", res.stdout)

    def test_missing_okf_repo_fails(self):
        res = self._run_deploy(["--project", "demo-proj", "--dry-run"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Missing required OKF GitHub repository", res.stderr)

    def test_invalid_okf_repo_fails(self):
        res = self._run_deploy(["--project", "demo-proj", "--okf-repo", "not-a-valid-repo", "--dry-run"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Invalid --okf-repo value", res.stderr)

    def test_conflicting_service_account_flags_fail(self):
        res = self._run_deploy(
            [
                "--project",
                "demo-proj",
                "--okf-repo",
                "org/okf-repo",
                "--create-service-account",
                "--service-account",
                "custom@demo-proj.iam.gserviceaccount.com",
                "--dry-run",
            ]
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Cannot combine --create-service-account with --service-account", res.stderr)

    def test_dry_run_default_config(self):
        res = self._run_deploy(["--project", "demo-proj", "--okf-repo", "org/okf-repo", "--dry-run"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("GCP Project:        demo-proj", res.stdout)
        self.assertIn("OKF GitHub Repo:    org/okf-repo", res.stdout)
        self.assertIn("Deploy Agents:      true", res.stdout)
        self.assertIn("iap=false, invoker_iam_disabled=true, allow_public_allusers=false", res.stdout)
        self.assertIn("Dry-run completed. No GCP resources were modified.", res.stdout)

    def test_dry_run_iap_and_dedicated_sa(self):
        res = self._run_deploy(
            [
                "--project",
                "demo-proj",
                "--okf-repo",
                "git@github.com:org/okf-repo.git",
                "--create-service-account",
                "--service-account-id",
                "custom-sa",
                "--enable-iap",
                "--iap-member",
                "user:alice@example.com",
                "--skip-agents",
                "--plan-only",
            ]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("custom-sa@demo-proj.iam.gserviceaccount.com (create new: true)", res.stdout)
        self.assertIn("Deploy Agents:      false", res.stdout)
        self.assertIn("iap=true, invoker_iam_disabled=false, allow_public_allusers=false", res.stdout)
        self.assertIn("IAP Members:        user:alice@example.com", res.stdout)
        self.assertIn("+ iap.googleapis.com", res.stdout)


if __name__ == "__main__":
    unittest.main()
