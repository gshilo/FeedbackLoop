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

    def _run_deploy_with_custom_stubs(self, args, gcloud_body: str, bq_body: str):
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_dir = Path(tmp_dir) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)

            gcloud_stub = bin_dir / "gcloud"
            gcloud_stub.write_text("#!/usr/bin/env bash\n" + gcloud_body, encoding="utf-8")
            gcloud_stub.chmod(gcloud_stub.stat().st_mode | stat.S_IXUSR)

            bq_stub = bin_dir / "bq"
            bq_stub.write_text("#!/usr/bin/env bash\n" + bq_body, encoding="utf-8")
            bq_stub.chmod(bq_stub.stat().st_mode | stat.S_IXUSR)

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "HOME": os.environ.get("HOME", tmp_dir),
            }
            return subprocess.run(
                [str(DEPLOY_SH), *args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

    def test_already_exists_errors_do_not_fail_deployment(self):
        """Even when describe/show pre-checks fail, ALREADY_EXISTS on create/mk must succeed."""
        gcloud_body = r'''
if [[ "$1" == "version" ]]; then echo "Google Cloud SDK 500.0.0"; exit 0; fi
if [[ "$1" == "auth" ]]; then echo "fake-token"; exit 0; fi
if [[ "$1" == "config" && "$2" == "get-value" && "$3" == "project" ]]; then echo ""; exit 0; fi
if [[ "$1" == "projects" && "$2" == "describe" ]]; then echo "123456789012"; exit 0; fi
if [[ "$1" == "secrets" && "$2" == "versions" && "$3" == "list" ]]; then echo "projects/123/secrets/k/versions/1"; exit 0; fi
if [[ "$1" == "iam" && "$2" == "service-accounts" && "$3" == "describe" ]]; then exit 1; fi
if [[ "$1" == "iam" && "$2" == "service-accounts" && "$3" == "create" ]]; then
    echo "ERROR: (gcloud.iam.service-accounts.create) ALREADY_EXISTS: Service account custom-sa already exists" >&2
    exit 1
fi
if [[ "$1" == "artifacts" && "$2" == "repositories" && "$3" == "describe" ]]; then exit 1; fi
if [[ "$1" == "artifacts" && "$2" == "repositories" && "$3" == "create" ]]; then
    echo "ERROR: (gcloud.artifacts.repositories.create) ALREADY_EXISTS: the repository already exists" >&2
    exit 1
fi
if [[ "$1" == "run" && "$2" == "services" && "$3" == "describe" ]]; then echo "https://demo.run.app"; exit 0; fi
exit 0
'''
        bq_body = r'''
args=" $* "
if [[ "${args}" == *"--format=prettyjson"* && "${args}" == *" show "* ]]; then
    echo '{"cloudResource": {"serviceAccountId": "bqcx-123-abc@gcp-sa-bigquery-condel.iam.gserviceaccount.com"}}'
    exit 0
fi
if [[ "${args}" == *" show "* ]]; then
    exit 1
fi
if [[ "${args}" == *" mk "* && "${args}" == *"--dataset"* ]]; then
    echo "BigQuery error in mk operation: Dataset already exists." >&2
    exit 1
fi
if [[ "${args}" == *" mk "* && "${args}" == *"--table"* ]]; then
    echo "BigQuery error in mk operation: Table 'demo-proj:demo.customer_ratings' already exists." >&2
    exit 1
fi
if [[ "${args}" == *" mk "* && "${args}" == *"--connection"* ]]; then
    echo "BigQuery error in mk operation: Already Exists: Connection projects/demo-proj/locations/US/connections/gemini" >&2
    exit 1
fi
exit 0
'''
        res = self._run_deploy_with_custom_stubs(
            [
                "--project",
                "demo-proj",
                "--okf-repo",
                "org/okf-repo",
                "--create-service-account",
                "--service-account-id",
                "custom-sa",
                "--frontend-image",
                "us-central1-docker.pkg.dev/demo-proj/cloud-run-source-deploy/feedbackloop-frontend:latest",
                "--skip-agents",
                "--auto-approve",
            ],
            gcloud_body,
            bq_body,
        )
        self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        self.assertIn("Service account 'custom-sa@demo-proj.iam.gserviceaccount.com' already exists (continuing).", res.stdout)
        self.assertIn("BigQuery dataset 'agent_telemetry' already exists (continuing).", res.stdout)
        self.assertIn("BigQuery dataset 'demo' already exists (continuing).", res.stdout)
        self.assertIn("BigQuery table 'demo.customer_ratings' already exists (continuing).", res.stdout)
        self.assertIn("BigQuery connection 'US.gemini' already exists (continuing).", res.stdout)
        self.assertIn("Artifact Registry repository 'cloud-run-source-deploy' already exists (continuing).", res.stdout)
        self.assertIn("Deployment Successfully Completed!", res.stdout)

    def test_non_already_exists_create_error_still_fails(self):
        """Real errors (e.g. PERMISSION_DENIED) on create must still fail fast."""
        gcloud_body = r'''
if [[ "$1" == "version" ]]; then echo "Google Cloud SDK 500.0.0"; exit 0; fi
if [[ "$1" == "auth" ]]; then echo "fake-token"; exit 0; fi
if [[ "$1" == "config" && "$2" == "get-value" && "$3" == "project" ]]; then echo ""; exit 0; fi
if [[ "$1" == "projects" && "$2" == "describe" ]]; then echo "123456789012"; exit 0; fi
if [[ "$1" == "secrets" && "$2" == "versions" && "$3" == "list" ]]; then echo "projects/123/secrets/k/versions/1"; exit 0; fi
if [[ "$1" == "iam" && "$2" == "service-accounts" && "$3" == "describe" ]]; then exit 1; fi
if [[ "$1" == "iam" && "$2" == "service-accounts" && "$3" == "create" ]]; then
    echo "ERROR: (gcloud.iam.service-accounts.create) PERMISSION_DENIED: Caller does not have permission" >&2
    exit 1
fi
exit 0
'''
        bq_body = "exit 0\n"
        res = self._run_deploy_with_custom_stubs(
            [
                "--project",
                "demo-proj",
                "--okf-repo",
                "org/okf-repo",
                "--create-service-account",
                "--service-account-id",
                "custom-sa",
                "--frontend-image",
                "us-central1-docker.pkg.dev/demo-proj/cloud-run-source-deploy/feedbackloop-frontend:latest",
                "--skip-agents",
                "--auto-approve",
            ],
            gcloud_body,
            bq_body,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to create Service account 'custom-sa@demo-proj.iam.gserviceaccount.com'", res.stderr)
        self.assertIn("PERMISSION_DENIED", res.stderr)

    def test_deploy_sh_apis_iam_roles_and_cloud_run_spec(self):
        """Verifies deploy.sh provisions all required APIs, IAM roles, Cloud Run env vars, and startup probe."""
        deploy_sh = DEPLOY_SH.read_text(encoding="utf-8")

        base_required_services = {
            "aiplatform.googleapis.com",
            "run.googleapis.com",
            "secretmanager.googleapis.com",
            "bigquery.googleapis.com",
            "bigqueryconnection.googleapis.com",
            "bigquerystorage.googleapis.com",
            "cloudbuild.googleapis.com",
            "artifactregistry.googleapis.com",
            "cloudresourcemanager.googleapis.com",
            "compute.googleapis.com",
            "iam.googleapis.com",
            "serviceusage.googleapis.com",
            "storage.googleapis.com",
            "logging.googleapis.com",
            "monitoring.googleapis.com",
            "cloudtrace.googleapis.com",
            "telemetry.googleapis.com",
        }
        for api in base_required_services:
            self.assertIn(f'"{api}"', deploy_sh, f"Required API {api} missing in deploy.sh")
        self.assertIn('"iap.googleapis.com"', deploy_sh)

        sa_roles = {
            "roles/secretmanager.secretAccessor",
            "roles/aiplatform.user",
            "roles/serviceusage.serviceUsageConsumer",
            "roles/run.invoker",
            "roles/storage.admin",
            "roles/artifactregistry.writer",
            "roles/logging.logWriter",
            "roles/cloudbuild.builds.builder",
        }
        for role in sa_roles:
            self.assertIn(f'"{role}"', deploy_sh, f"App SA role {role} missing in deploy.sh")

        reasoning_engine_roles = {
            "roles/aiplatform.user",
            "roles/bigquery.dataEditor",
            "roles/bigquery.jobUser",
            "roles/bigquery.connectionUser",
            "roles/secretmanager.secretAccessor",
            "roles/storage.objectAdmin",
            "roles/serviceusage.serviceUsageConsumer",
            "roles/cloudtrace.agent",
            "roles/logging.logWriter",
        }
        for role in reasoning_engine_roles:
            self.assertIn(f'"{role}"', deploy_sh, f"Reasoning Engine role {role} missing in deploy.sh")

        expected_env_names = {
            "GOOGLE_CLOUD_PROJECT",
            "GCP_REGION",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_CLOUD_LOCATION",
            "VERTEX_AI_LOCATION",
            "OKF_GITHUB_REPO",
            "GITHUB_DEPLOY_KEY_SECRET_NAME",
            "CUSTOMER_SERVICE_AGENT_ID",
            "CUSTOMER_AGENT_ID",
            "AUDITOR_AGENT_ID",
            "BUILD_REVISION_HASH",
        }
        for env_name in expected_env_names:
            self.assertIn(f'"{env_name}=', deploy_sh, f"Cloud Run env var {env_name} missing in deploy.sh")

        self.assertIn("periodSeconds=240,timeoutSeconds=240,failureThreshold=1,tcpSocket.port=8080", deploy_sh)
        non_comment_lines = "\n".join(
            line for line in deploy_sh.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("gcloud beta", non_comment_lines, "deploy.sh must not require optional 'gcloud beta' component")

    def test_source_hash_change_triggers_auto_cloud_build(self):
        """When Cloud Run's deployed BUILD_REVISION_HASH differs from current sources, deploy.sh auto-builds the image."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            calls_log = Path(tmp_dir) / "gcloud_calls.log"
            gcloud_body = f'''
echo "$*" >> "{calls_log}"
if [[ "$1" == "version" ]]; then echo "Google Cloud SDK 500.0.0"; exit 0; fi
if [[ "$1" == "auth" ]]; then echo "fake-token"; exit 0; fi
if [[ "$1" == "projects" && "$2" == "describe" ]]; then echo "123456789012"; exit 0; fi
if [[ "$1" == "secrets" && "$2" == "versions" && "$3" == "list" ]]; then echo "projects/123/secrets/k/versions/1"; exit 0; fi
if [[ "$1" == "artifacts" && "$2" == "docker" && "$3" == "images" && "$4" == "describe" ]]; then exit 0; fi
if [[ "$1" == "run" && "$2" == "services" && "$3" == "describe" && "$*" == *"--format=json"* ]]; then
    echo '{{"spec":{{"template":{{"spec":{{"containers":[{{"env":[{{"name":"BUILD_REVISION_HASH","value":"stale_old_hash_0000"}}]}}]}}}}}}}}'
    exit 0
fi
if [[ "$1" == "run" && "$2" == "services" && "$3" == "describe" ]]; then echo "https://demo.run.app"; exit 0; fi
exit 0
'''
            bq_body = '''
if [[ "$*" == *"--format=prettyjson"* ]]; then
    echo '{"cloudResource": {"serviceAccountId": "bqcx-123-abc@gcp-sa-bigquery-condel.iam.gserviceaccount.com"}}'
fi
exit 0
'''
            res = self._run_deploy_with_custom_stubs(
                [
                    "--project",
                    "demo-proj",
                    "--okf-repo",
                    "org/okf-repo",
                    "--skip-agents",
                    "--auto-approve",
                ],
                gcloud_body,
                bq_body,
            )
            self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
            self.assertIn("Frontend/agent source files changed since deployed revision", res.stdout)
            logged = calls_log.read_text(encoding="utf-8")
            self.assertIn("builds submit", logged)


if __name__ == "__main__":
    unittest.main()
