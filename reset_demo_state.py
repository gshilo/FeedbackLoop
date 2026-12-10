#!/usr/bin/env python3
"""
reset_demo_state.py

Resets the state of the system for a fresh demo run:
1. Truncates BigQuery tables:
   - demo.customer_ratings
   - agent_telemetry.agent_events
2. In the configured OKF GitHub repository (via `--okf-repo` or `OKF_GITHUB_REPO`
   and Secret Manager deploy key `--deploy-key-secret` / `GITHUB_DEPLOY_KEY_SECRET_NAME`,
   default `github-deploy-key`):
   - Removes all files from branch `new_version`, merges into `main`, and pushes both branches (restoring Customer Service Agent to baseline demeanor)

IMPORTANT (BigQuery / Agent Engine telemetry):
NEVER delete/recreate the `agent_telemetry` dataset or drop `agent_events` while
Vertex AI Agent Engine is warm. `BigQueryAgentAnalyticsPlugin` caches table
creation in-process, so dropping or recreating the dataset/table breaks subsequent
Storage Write API writes (`403 ... (or it may not exist)`). Always use
`TRUNCATE TABLE`, and skip gracefully if a table has not been lazily created yet.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple


def _ensure_venv() -> None:
    """Re-executes the script using the local .venv Python if google-cloud-bigquery is missing."""
    try:
        import google.cloud.bigquery  # noqa: F401
        return
    except ImportError:
        pass

    if os.environ.get("_FEEDBACKLOOP_VENV_REEXEC") == "1":
        return

    script_dir = Path(__file__).resolve().parent
    venv_python = script_dir / ".venv" / "bin" / "python3"
    if venv_python.is_file() and os.access(venv_python, os.X_OK):
        env = os.environ.copy()
        env["_FEEDBACKLOOP_VENV_REEXEC"] = "1"
        os.execve(str(venv_python), [str(venv_python), *sys.argv], env)


_ensure_venv()


_GITHUB_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def normalize_github_repo(raw: Optional[str]) -> str:
    """Normalizes 'owner/repo' or a GitHub SSH/HTTPS URL into canonical 'owner/repo'.

    Raises ValueError if unset, empty, or not a valid GitHub repository identifier.
    """
    value = (raw or "").strip()
    if not value:
        raise ValueError(
            "OKF GitHub repository is required. Pass --okf-repo <owner/repo|url> "
            "or set OKF_GITHUB_REPO (unless --skip-github / --bq-only is used)."
        )
    cleaned = value.rstrip("/")
    ssh_match = re.match(r"^(?:ssh://)?git@github\.com[:/](.+)$", cleaned, flags=re.IGNORECASE)
    https_match = re.match(r"^https?://(?:www\.)?github\.com/(.+)$", cleaned, flags=re.IGNORECASE)
    if ssh_match:
        cleaned = ssh_match.group(1)
    elif https_match:
        cleaned = https_match.group(1)
    elif "://" in cleaned or "@" in cleaned:
        raise ValueError(
            f"Invalid --okf-repo / OKF_GITHUB_REPO value {raw!r}: only GitHub repositories "
            "('owner/repo', 'git@github.com:owner/repo.git', or 'https://github.com/owner/repo') are supported."
        )
    cleaned = cleaned.rstrip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.rstrip("/")
    parts = cleaned.split("/")
    if (
        len(parts) != 2
        or not all(parts)
        or any(p in (".", "..") or not _GITHUB_REPO_SEGMENT_RE.match(p) for p in parts)
    ):
        raise ValueError(
            f"Invalid --okf-repo / OKF_GITHUB_REPO value {raw!r}: expected 'owner/repo' "
            "or a GitHub SSH/HTTPS URL."
        )
    return f"{parts[0]}/{parts[1]}"


def to_github_ssh_url(raw: Optional[str]) -> str:
    """Normalizes a GitHub repo spec to 'git@github.com:<owner>/<repo>.git'."""
    owner_repo = normalize_github_repo(raw)
    return f"git@github.com:{owner_repo}.git"


def get_default_project() -> str:
    """Detects GCP project from env, gcloud config, or Application Default Credentials."""
    env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if env_proj:
        return env_proj.strip()
    try:
        res = subprocess.run(
            ["gcloud", "config", "get-value", "project"],
            capture_output=True,
            text=True,
            check=False,
        )
        proj = res.stdout.strip()
        if res.returncode == 0 and proj and proj != "(unset)":
            return proj
    except Exception:
        pass
    try:
        import google.auth
        _, default_proj = google.auth.default()
        if default_proj:
            return default_proj
    except Exception:
        pass
    return ""


def get_deploy_key(project_id: str, secret_id: str = "github-deploy-key") -> Optional[str]:
    """Retrieves deploy SSH key from Secret Manager or environment variables."""
    # 1. Environment variable fallback
    env_key = os.environ.get("GITHUB_DEPLOY_KEY") or os.environ.get("SSH_DEPLOY_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    # 2. Secret Manager
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8").strip()
    except Exception as e:
        print(f"[WARN] Could not retrieve secret '{secret_id}' from Secret Manager: {e}", file=sys.stderr)

    # 3. gcloud CLI fallback
    try:
        res = subprocess.run(
            ["gcloud", "secrets", "versions", "access", "latest", f"--secret={secret_id}", f"--project={project_id}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        err_detail = (res.stderr or res.stdout or "").strip()
        if err_detail:
            print(f"[WARN] Could not retrieve secret '{secret_id}' via gcloud CLI: {err_detail}", file=sys.stderr)
    except Exception as e:
        print(f"[WARN] Could not retrieve secret '{secret_id}' via gcloud CLI: {e}", file=sys.stderr)

    return None


def _is_not_found_error(exc: Exception) -> bool:
    """Returns True if exc represents a BigQuery 404 NotFound error."""
    try:
        from google.api_core.exceptions import NotFound
        if isinstance(exc, NotFound):
            return True
    except ImportError:
        pass
    if getattr(exc, "code", None) == 404:
        return True
    return type(exc).__name__ == "NotFound"


def _is_bq_cli_not_found(output: str) -> bool:
    """Returns True if `bq` CLI output indicates a missing table or dataset."""
    return "not found" in output.lower()


def _truncate_bigquery_via_cli(project_id: str, tables: list, dry_run: bool = False) -> bool:
    """Fallback to truncate BigQuery tables using the `bq` CLI."""
    if not shutil.which("bq"):
        print("[ERROR] Neither google-cloud-bigquery nor `bq` CLI is available.", file=sys.stderr)
        return False

    success = True
    for table_name in tables:
        full_table_id = f"{project_id}.{table_name}"
        bq_table_spec = f"{project_id}:{table_name}"
        try:
            show_res = subprocess.run(
                ["bq", "show", "--format=json", bq_table_spec],
                capture_output=True,
                text=True,
                check=False,
            )
            if show_res.returncode != 0:
                err = show_res.stderr.strip() or show_res.stdout.strip()
                if _is_bq_cli_not_found(err):
                    print(f"[INFO] Table '{full_table_id}' does not exist yet (404 NotFound); skipping truncation.")
                    continue
                raise RuntimeError(f"bq show failed: {err}")
            table_info = json.loads(show_res.stdout)
            current_rows = table_info.get("numRows", "unknown")
            print(f"[*] Table '{full_table_id}': current row count = {current_rows}")

            if dry_run:
                print(f"    [DRY-RUN] Would execute: TRUNCATE TABLE `{full_table_id}`")
                continue

            query = f"TRUNCATE TABLE `{full_table_id}`"
            q_res = subprocess.run(
                ["bq", f"--project_id={project_id}", "query", "--use_legacy_sql=false", query],
                capture_output=True,
                text=True,
                check=False,
            )
            if q_res.returncode != 0:
                err = q_res.stderr.strip() or q_res.stdout.strip()
                if _is_bq_cli_not_found(err):
                    print(f"[INFO] Table '{full_table_id}' does not exist yet (404 NotFound); skipping truncation.")
                    continue
                raise RuntimeError(f"bq query failed: {err}")

            print("    [OK] Truncated successfully via bq CLI.")
        except Exception as e:
            print(f"    [ERROR] Failed to truncate table '{full_table_id}': {e}", file=sys.stderr)
            success = False

    return success


def truncate_bigquery_tables(project_id: str, dry_run: bool = False) -> bool:
    """Truncates demo.customer_ratings and agent_telemetry.agent_events.

    WARNING: Never delete/recreate the `agent_telemetry` dataset or drop
    `agent_events` while Vertex AI Agent Engine is warm; `BigQueryAgentAnalyticsPlugin`
    caches table creation and drops batches with Storage Write API 403 errors if
    the table/dataset is recreated underneath it. Always use `TRUNCATE TABLE` and
    skip gracefully on 404 NotFound when a table has not been lazily created yet.
    """
    print("\n--- [1/2] BigQuery Table Truncation ---")
    tables = [
        "demo.customer_ratings",
        "agent_telemetry.agent_events",
    ]

    try:
        from google.cloud import bigquery
        client = bigquery.Client(project=project_id)
    except ImportError:
        print("[WARN] google-cloud-bigquery package not installed; falling back to `bq` CLI...", file=sys.stderr)
        return _truncate_bigquery_via_cli(project_id, tables, dry_run=dry_run)
    except Exception as e:
        print(f"[ERROR] Failed to initialize BigQuery client: {e}", file=sys.stderr)
        return False

    success = True
    for table_name in tables:
        full_table_id = f"{project_id}.{table_name}"
        try:
            table_ref = client.get_table(full_table_id)
            current_rows = table_ref.num_rows
            print(f"[*] Table '{full_table_id}': current row count = {current_rows}")

            if dry_run:
                print(f"    [DRY-RUN] Would execute: TRUNCATE TABLE `{full_table_id}`")
                continue

            # Always TRUNCATE TABLE (never DROP TABLE or delete/recreate the dataset)
            # so warm Agent Engine instances keep writing to the same BigQuery table.
            query = f"TRUNCATE TABLE `{full_table_id}`"
            job = client.query(query)
            job.result()  # Wait for query to complete

            updated_table = client.get_table(full_table_id)
            print(f"    [OK] Truncated successfully. New row count = {updated_table.num_rows}")
        except Exception as e:
            if _is_not_found_error(e):
                print(f"[INFO] Table '{full_table_id}' does not exist yet (404 NotFound); skipping truncation.")
                continue
            print(f"    [ERROR] Failed to truncate table '{full_table_id}': {e}", file=sys.stderr)
            success = False

    return success


def run_git_command(cmd: list, cwd: str, env: dict, desc: str) -> subprocess.CompletedProcess:
    """Runs a git command with error handling."""
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        err_msg = res.stderr.strip() or res.stdout.strip()
        raise RuntimeError(f"Git failed during '{desc}': {err_msg}")
    return res


def reset_git_repository(
    project_id: str,
    repo_url_ssh: Optional[str] = None,
    deploy_key_override: Optional[str] = None,
    deploy_key_secret: Optional[str] = None,
    dry_run: bool = False,
) -> bool:
    """
    Deletes all files from branch new_version and merges it into main,
    then pushes both branches to origin.
    """
    print("\n--- [2/2] Git Repository State Reset ---")
    if repo_url_ssh is None:
        resolved_ssh_url = to_github_ssh_url(os.environ.get("OKF_GITHUB_REPO"))
    elif repo_url_ssh.startswith("file://") or os.path.isabs(repo_url_ssh):
        resolved_ssh_url = repo_url_ssh
    else:
        resolved_ssh_url = to_github_ssh_url(repo_url_ssh)

    secret_name = (
        (deploy_key_secret or os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME") or "github-deploy-key").strip()
        or "github-deploy-key"
    )
    print(f"[*] Target repository: {resolved_ssh_url}")

    deploy_key = deploy_key_override or get_deploy_key(project_id, secret_id=secret_name)
    if not deploy_key:
        print(
            f"[ERROR] Could not find SSH deploy key in Secret Manager ('{secret_name}') or environment.",
            file=sys.stderr,
        )
        return False

    # Setup temporary key file
    key_file = tempfile.NamedTemporaryFile(mode="w", delete=False)
    try:
        key_file.write(deploy_key)
        if not deploy_key.endswith("\n"):
            key_file.write("\n")
        key_file.close()
        os.chmod(key_file.name, 0o600)

        git_env = os.environ.copy()
        git_env["GIT_SSH_COMMAND"] = (
            f"ssh -i {key_file.name} "
            "-o IdentitiesOnly=yes "
            "-o StrictHostKeyChecking=no "
            "-o UserKnownHostsFile=/dev/null "
            "-o LogLevel=ERROR"
        )
        git_env["GIT_AUTHOR_NAME"] = "FeedbackLoop Reset Tool"
        git_env["GIT_AUTHOR_EMAIL"] = "reset-demo@feedbackloop.local"
        git_env["GIT_COMMITTER_NAME"] = "FeedbackLoop Reset Tool"
        git_env["GIT_COMMITTER_EMAIL"] = "reset-demo@feedbackloop.local"

        with tempfile.TemporaryDirectory() as temp_dir:
            print(f"[*] Cloning repository into temporary directory...")
            run_git_command(
                ["git", "clone", resolved_ssh_url, temp_dir],
                cwd=".",
                env=git_env,
                desc="git clone",
            )

            # Fetch all branches
            run_git_command(["git", "fetch", "origin"], cwd=temp_dir, env=git_env, desc="git fetch")

            # Check if remote new_version exists (fail loudly on git error instead of assuming absent)
            ls_remote = run_git_command(
                ["git", "ls-remote", "--heads", "origin", "new_version"],
                cwd=temp_dir,
                env=git_env,
                desc="check remote new_version branch",
            )
            has_remote_nv = bool(ls_remote.stdout.strip())

            # Switch to new_version branch
            if has_remote_nv:
                print("[*] Checking out branch 'new_version' from origin/new_version...")
                run_git_command(
                    ["git", "checkout", "-B", "new_version", "origin/new_version"],
                    cwd=temp_dir,
                    env=git_env,
                    desc="checkout new_version",
                )
            else:
                print("[*] Remote 'new_version' does not exist yet. Creating branch 'new_version' from origin/main...")
                run_git_command(
                    ["git", "checkout", "-B", "new_version", "origin/main"],
                    cwd=temp_dir,
                    env=git_env,
                    desc="checkout new_version from main",
                )

            # Inspect files on new_version (fail loudly on git error instead of assuming empty)
            ls_files = run_git_command(
                ["git", "ls-files"],
                cwd=temp_dir,
                env=git_env,
                desc="list tracked files on new_version",
            )
            tracked_files = [f for f in ls_files.stdout.strip().splitlines() if f]

            print(f"[*] Tracked files currently on 'new_version': {len(tracked_files)}")
            for f in tracked_files:
                print(f"    - {f}")

            if dry_run:
                print("[DRY-RUN] Would remove all tracked files from 'new_version', commit, merge to 'main', and push both branches.")
                return True

            if tracked_files:
                # Remove all files
                print("[*] Removing all tracked files on 'new_version'...")
                run_git_command(["git", "rm", "-rf", "."], cwd=temp_dir, env=git_env, desc="git rm -rf .")
                run_git_command(
                    ["git", "commit", "-m", "reset: delete all files from new_version for fresh demo"],
                    cwd=temp_dir,
                    env=git_env,
                    desc="commit deletion on new_version",
                )
                print("    [OK] Committed deletion of all files on 'new_version'.")
            else:
                print("[*] Branch 'new_version' is already empty.")

            # Checkout main
            print("[*] Checking out branch 'main' from origin/main...")
            run_git_command(
                ["git", "checkout", "-B", "main", "origin/main"],
                cwd=temp_dir,
                env=git_env,
                desc="checkout main",
            )

            # Merge new_version into main
            print("[*] Merging 'new_version' into 'main'...")
            run_git_command(
                ["git", "merge", "new_version", "-m", "reset: merge empty new_version into main for fresh demo"],
                cwd=temp_dir,
                env=git_env,
                desc="merge new_version into main",
            )
            print("    [OK] Merged 'new_version' into 'main'.")

            # Push both branches to origin
            print("[*] Pushing 'main' to origin...")
            run_git_command(
                ["git", "push", "origin", "main"],
                cwd=temp_dir,
                env=git_env,
                desc="push origin main",
            )
            print("    [OK] Pushed 'main' to origin.")

            print("[*] Pushing 'new_version' to origin...")
            run_git_command(
                ["git", "push", "origin", "new_version"],
                cwd=temp_dir,
                env=git_env,
                desc="push origin new_version",
            )
            print("    [OK] Pushed 'new_version' to origin.")

            print("[OK] Git repository reset completed successfully.")
            return True

    except Exception as e:
        print(f"[ERROR] Git reset failed: {e}", file=sys.stderr)
        return False
    finally:
        if os.path.exists(key_file.name):
            try:
                os.remove(key_file.name)
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(
        description="Reset FeedbackLoop demo state (truncate BigQuery tables and clear OKF dynamic context in the configured GitHub repository)."
    )
    parser.add_argument(
        "--project",
        default=get_default_project(),
        help="Google Cloud Project ID (default: detected from env or gcloud config)",
    )
    parser.add_argument(
        "--okf-repo",
        default=os.environ.get("OKF_GITHUB_REPO", ""),
        help="Target OKF GitHub repository ('owner/repo' or GitHub SSH/HTTPS URL). Defaults to OKF_GITHUB_REPO env var; required unless --skip-github / --bq-only is set.",
    )
    parser.add_argument(
        "--deploy-key-secret",
        default=os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "github-deploy-key"),
        help="Secret Manager secret name for the SSH deploy key (default: GITHUB_DEPLOY_KEY_SECRET_NAME or 'github-deploy-key').",
    )
    parser.add_argument(
        "--key-file",
        help="Optional path to private SSH deploy key file (overrides Secret Manager deploy key).",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Bypass interactive confirmation prompt and proceed immediately.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview all operations without modifying BigQuery or GitHub.",
    )
    parser.add_argument(
        "--bq-only",
        "--only-bq",
        "--skip-github",
        action="store_true",
        dest="bq_only",
        help="Reset ONLY BigQuery tables (skip GitHub OKF repository reset).",
    )
    parser.add_argument(
        "--git-only",
        "--only-git",
        action="store_true",
        dest="git_only",
        help="Reset ONLY the GitHub repository context branches (new_version and main).",
    )

    args = parser.parse_args()

    if not args.project:
        print(
            "[ERROR] Google Cloud project ID could not be determined. "
            "Pass --project <PROJECT_ID> or set GOOGLE_CLOUD_PROJECT.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Determine scope: bq, git (default: both BigQuery and GitHub)
    if args.bq_only and args.git_only:
        reset_bq = True
        reset_git = True
    elif args.bq_only:
        reset_bq = True
        reset_git = False
    elif args.git_only:
        reset_bq = False
        reset_git = True
    else:
        reset_bq = True
        reset_git = True

    normalized_okf_repo = ""
    repo_url_ssh = ""
    deploy_key_secret = (args.deploy_key_secret or "").strip() or "github-deploy-key"
    if reset_git:
        try:
            normalized_okf_repo = normalize_github_repo(args.okf_repo)
            repo_url_ssh = f"git@github.com:{normalized_okf_repo}.git"
        except ValueError as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)

    print("=====================================================")
    print("       FEEDBACKLOOP DEMO STATE RESET UTILITY         ")
    print("=====================================================")
    print(f"Project ID: {args.project}")
    print(f"Dry Run   : {args.dry_run}")
    print(f"Scope     : BigQuery={'YES' if reset_bq else 'SKIPPED'}, Git={'YES' if reset_git else 'SKIPPED'}")
    if reset_git:
        print(f"OKF Repo  : {normalized_okf_repo}")
        print(f"Key Secret: {deploy_key_secret}")
    print("Actions to be performed:")
    if reset_bq:
        print("  - Truncate BigQuery: demo.customer_ratings")
        print("  - Truncate BigQuery: agent_telemetry.agent_events")
    if reset_git:
        print(f"  - GitHub Repo {repo_url_ssh}:")
        print("     - Delete all files from branch 'new_version' & commit")
        print("     - Merge 'new_version' into 'main'")
        print("     - Push both 'new_version' and 'main' to origin")
    print("=====================================================")

    # Interactive confirmation prompt
    if not args.yes and not args.dry_run:
        try:
            confirm = input("\nAre you sure you want to proceed with resetting the demo state? [y/N]: ").strip().lower()
            if confirm not in ("y", "yes"):
                print("[INFO] Reset aborted by user.")
                sys.exit(0)
        except (KeyboardInterrupt, EOFError):
            print("\n[INFO] Reset aborted.")
            sys.exit(0)

    deploy_key_override = None
    if args.key_file:
        try:
            with open(args.key_file, "r", encoding="utf-8") as f:
                deploy_key_override = f.read().strip()
        except OSError as e:
            print(
                f"[ERROR] Unable to read SSH deploy key file '{args.key_file}': {e}",
                file=sys.stderr,
            )
            sys.exit(1)

    bq_ok = True
    git_ok = True

    if reset_bq:
        bq_ok = truncate_bigquery_tables(args.project, dry_run=args.dry_run)
    else:
        print("\n--- [1/2] BigQuery Table Truncation: SKIPPED ---")

    if reset_git:
        git_ok = reset_git_repository(
            project_id=args.project,
            repo_url_ssh=repo_url_ssh,
            deploy_key_override=deploy_key_override,
            deploy_key_secret=deploy_key_secret,
            dry_run=args.dry_run,
        )
    else:
        print("\n--- [2/2] Git Repository State Reset: SKIPPED ---")

    print("\n=====================================================")
    if bq_ok and git_ok:
        status_msg = "DRY RUN COMPLETE - NO CHANGES MADE" if args.dry_run else "DEMO STATE RESET COMPLETED SUCCESSFULLY"
        print(f"  [SUCCESS] {status_msg}")
        if reset_bq:
            print("            BigQuery Truncation  : SUCCESS")
        if reset_git:
            print("            Git Repository Reset : SUCCESS")
        print("=====================================================")
        sys.exit(0)
    else:
        print("  [FAILURE] One or more reset operations failed.")
        if reset_bq:
            print(f"            BigQuery Truncation  : {'SUCCESS' if bq_ok else 'FAILED'}")
        if reset_git:
            print(f"            Git Repository Reset : {'SUCCESS' if git_ok else 'FAILED'}")
        print("=====================================================")
        sys.exit(1)


if __name__ == "__main__":
    main()

