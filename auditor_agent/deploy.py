#!/usr/bin/env python3
"""Deployment script for Auditor Agent to Vertex AI Agent Engine."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Dict, Optional


def _ensure_venv() -> None:
    """Re-executes the script using the local .venv Python if google.adk or vertexai is missing."""
    try:
        import vertexai  # noqa: F401
        return
    except ImportError:
        pass

    if os.environ.get("_FEEDBACKLOOP_VENV_REEXEC") == "1":
        return

    repo_root = Path(__file__).resolve().parent.parent
    venv_python = repo_root / ".venv" / "bin" / "python3"
    if venv_python.is_file() and os.access(venv_python, os.X_OK):
        env = os.environ.copy()
        env["_FEEDBACKLOOP_VENV_REEXEC"] = "1"
        os.execve(str(venv_python), [str(venv_python), *sys.argv], env)


_ensure_venv()


_GITHUB_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_SYSTEM_APT_INSTALL_SNIPPET = (
    "# Install git and OpenSSH client for GitHub OKF SSH deploy-key sync\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends "
    "git openssh-client ca-certificates && rm -rf /var/lib/apt/lists/*\n"
)

_ADK_DEPLOY_BOOTSTRAP = """
import re
import sys

_SNIPPET = (
    "# Install git and OpenSSH client for GitHub OKF SSH deploy-key sync\\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends "
    "git openssh-client ca-certificates && rm -rf /var/lib/apt/lists/*\\n"
)

def _inject_git_ssh(dockerfile_content: str) -> str:
    if "openssh-client" in dockerfile_content:
        return dockerfile_content
    m = re.search(r"^(# Switch to the non-root user\\n)?USER\\s+\\S+", dockerfile_content, flags=re.MULTILINE)
    if m:
        return f"{dockerfile_content[:m.start()]}{_SNIPPET}\\n{dockerfile_content[m.start():]}"
    w = re.search(r"^WORKDIR\\s+\\S+.*$", dockerfile_content, flags=re.MULTILINE)
    if w:
        return f"{dockerfile_content[:w.end()]}\\n\\n{_SNIPPET}{dockerfile_content[w.end():]}"
    return dockerfile_content

try:
    from google.adk.cli import cli_deploy
    from google.adk.cli.deployers import _dockerfile_template
    _orig_render = _dockerfile_template._render_dockerfile
    def _patched_render(*args, **kwargs):
        return _inject_git_ssh(_orig_render(*args, **kwargs))
    _dockerfile_template._render_dockerfile = _patched_render
    if hasattr(cli_deploy, "_render_dockerfile"):
        cli_deploy._render_dockerfile = _patched_render
except Exception as exc:
    print(f"Warning: Could not patch ADK Dockerfile template ({exc})", file=sys.stderr)

from google.adk.cli.cli_tools_click import main as adk_main
sys.argv = ["adk", *sys.argv[1:]]
sys.exit(adk_main())
"""


def inject_git_ssh_into_dockerfile(dockerfile_content: str) -> str:
    """Injects git and openssh-client installation into ADK's generated Dockerfile before USER switch."""
    if "openssh-client" in dockerfile_content:
        return dockerfile_content
    user_match = re.search(
        r"^(# Switch to the non-root user\n)?USER\s+\S+",
        dockerfile_content,
        flags=re.MULTILINE,
    )
    if user_match:
        idx = user_match.start()
        return f"{dockerfile_content[:idx]}{_SYSTEM_APT_INSTALL_SNIPPET}\n{dockerfile_content[idx:]}"
    workdir_match = re.search(r"^WORKDIR\s+\S+.*$", dockerfile_content, flags=re.MULTILINE)
    if workdir_match:
        idx = workdir_match.end()
        return f"{dockerfile_content[:idx]}\n\n{_SYSTEM_APT_INSTALL_SNIPPET}{dockerfile_content[idx:]}"
    return dockerfile_content


def _resolve_adk_python(agent_dir: str, adk_bin: str = "adk") -> Optional[str]:
    """Resolves a Python interpreter with google.adk installed for Dockerfile-patched deployment."""
    venv_py = os.path.abspath(os.path.join(agent_dir, "..", ".venv", "bin", "python3"))
    candidates = [venv_py, sys.executable]
    resolved_adk = adk_bin if os.path.isfile(adk_bin) else shutil.which(adk_bin)
    if resolved_adk:
        adk_dir = os.path.dirname(os.path.abspath(resolved_adk))
        candidates.extend([os.path.join(adk_dir, "python3"), os.path.join(adk_dir, "python")])
        try:
            with open(resolved_adk, "r", encoding="utf-8", errors="ignore") as f:
                first_line = f.readline().strip()
            if first_line.startswith("#!"):
                shebang_parts = first_line[2:].strip().split()
                if shebang_parts:
                    candidates.append(shebang_parts[-1])
        except OSError:
            pass
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        resolved = candidate if os.path.isfile(candidate) else shutil.which(candidate)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            check = subprocess.run(
                [resolved, "-c", "import google.adk.cli.cli_tools_click"],
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode == 0:
                return resolved
    return None


def normalize_github_repo(raw: Optional[str]) -> str:
    """Normalizes 'owner/repo' or a GitHub SSH/HTTPS URL into canonical 'owner/repo'."""
    value = (raw or "").strip()
    if not value:
        raise ValueError(
            "OKF_GITHUB_REPO is required. Set OKF_GITHUB_REPO (or pass --okf_github_repo) "
            "to 'owner/repo' or a GitHub SSH/HTTPS URL (e.g. 'my-org/my-okf-repo')."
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
            f"Invalid OKF_GITHUB_REPO value {raw!r}: only GitHub repositories "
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
            f"Invalid OKF_GITHUB_REPO value {raw!r}: expected 'owner/repo' or a GitHub SSH/HTTPS URL."
        )
    return f"{parts[0]}/{parts[1]}"


def _load_env_file(path: str) -> Dict[str, str]:
    """Parses simple KEY=VALUE lines from an existing .env file."""
    env_vars: Dict[str, str] = {}
    if not os.path.isfile(path):
        return env_vars
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                env_vars[key] = val
    return env_vars


def _build_temp_deploy_files(
    agent_dir: str,
    tmp_dir: str,
    okf_github_repo: str,
    deploy_key_secret_name: str,
) -> tuple[str, str]:
    """Creates temporary .env and .agent_engine_config.json without mutating tracked files."""
    base_config_path = os.path.join(agent_dir, ".agent_engine_config.json")
    agent_config: Dict[str, object] = {}
    if os.path.isfile(base_config_path):
        with open(base_config_path, "r", encoding="utf-8") as f:
            agent_config = json.load(f)

    merged_env: Dict[str, str] = {}
    existing_cfg_env = agent_config.get("env_vars")
    if isinstance(existing_cfg_env, dict):
        for k, v in existing_cfg_env.items():
            if v is not None:
                merged_env[str(k)] = str(v)
    merged_env.update(_load_env_file(os.path.join(agent_dir, ".env")))
    merged_env["OKF_GITHUB_REPO"] = okf_github_repo
    merged_env["GITHUB_DEPLOY_KEY_SECRET_NAME"] = deploy_key_secret_name

    agent_config["env_vars"] = merged_env

    temp_config_path = os.path.abspath(os.path.join(tmp_dir, ".agent_engine_config.json"))
    with open(temp_config_path, "w", encoding="utf-8") as f:
        json.dump(agent_config, f, indent=2)
        f.write("\n")

    temp_env_path = os.path.abspath(os.path.join(tmp_dir, ".env"))
    with open(temp_env_path, "w", encoding="utf-8") as f:
        for k, v in merged_env.items():
            f.write(f"{k}={v}\n")

    return temp_config_path, temp_env_path


def get_default_project() -> str:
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
        if res.returncode != 0:
            print(
                "Warning: Could not determine default Google Cloud project from gcloud CLI. "
                "Pass --project or set GOOGLE_CLOUD_PROJECT.",
                file=sys.stderr,
            )
    except Exception as e:
        print(
            f"Warning: Unable to run gcloud to detect default project ({type(e).__name__}). "
            "Pass --project or set GOOGLE_CLOUD_PROJECT.",
            file=sys.stderr,
        )
    return ""


def parse_args():
    parser = argparse.ArgumentParser(description="Deploy Auditor Agent to Vertex AI Agent Engine.")
    parser.add_argument(
        "--project",
        default=get_default_project(),
        help="Google Cloud project ID.",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("GCP_REGION", "us-central1"),
        help="Google Cloud region for Agent Engine.",
    )
    parser.add_argument(
        "--display_name",
        default="auditor_agent",
        help="Display name for the auditor agent in Agent Engine.",
    )
    parser.add_argument(
        "--agent_engine_id",
        default=os.environ.get("AGENT_ENGINE_ID"),
        help="Optional existing Agent Engine ID to update.",
    )
    parser.add_argument(
        "--otel_to_cloud",
        action="store_true",
        default=True,
        help="Enable OpenTelemetry and telemetry reporting to Google Cloud Agent Engine (default: True).",
    )
    parser.add_argument(
        "--no-otel_to_cloud",
        dest="otel_to_cloud",
        action="store_false",
        help="Disable OpenTelemetry reporting to Google Cloud Agent Engine.",
    )
    parser.add_argument(
        "--okf_github_repo",
        default=os.environ.get("OKF_GITHUB_REPO", ""),
        help="Required OKF GitHub repository ('owner/repo' or GitHub SSH/HTTPS URL). Defaults to OKF_GITHUB_REPO env var.",
    )
    parser.add_argument(
        "--github_deploy_key_secret_name",
        default=os.environ.get("GITHUB_DEPLOY_KEY_SECRET_NAME", "github-deploy-key"),
        help="Secret Manager secret name for the GitHub deploy key (default: GITHUB_DEPLOY_KEY_SECRET_NAME or 'github-deploy-key').",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and stage agent without executing remote deployment.",
    )
    return parser.parse_args()


def find_existing_agent_engine_id(project: str, region: str, display_name: str) -> Optional[str]:
    lookup_errors = []
    try:
        import vertexai
        client = vertexai.Client(project=project, location=region)
        for re in client.agent_engines.list():
            if re.api_resource.display_name == display_name:
                return re.api_resource.name.split("/")[-1]
        return None
    except Exception as e:
        lookup_errors.append(f"vertexai.Client: {type(e).__name__}: {e}")
    try:
        import vertexai
        from vertexai.preview import reasoning_engines
        vertexai.init(project=project, location=region)
        for re in reasoning_engines.ReasoningEngine.list():
            if re.display_name == display_name:
                return re.resource_name.split("/")[-1]
        return None
    except Exception as e:
        lookup_errors.append(f"reasoning_engines: {type(e).__name__}: {e}")
    try:
        tok_res = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            capture_output=True,
            text=True,
            check=False,
        )
        tok = tok_res.stdout.strip()
        if tok_res.returncode == 0 and tok:
            url = f"https://{region}-aiplatform.googleapis.com/v1beta1/projects/{project}/locations/{region}/reasoningEngines"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                for re_obj in data.get("reasoningEngines", []):
                    if re_obj.get("displayName") == display_name:
                        return re_obj.get("name", "").split("/")[-1]
            return None
        lookup_errors.append("gcloud auth print-access-token returned no token")
    except Exception as e:
        lookup_errors.append(f"REST API: {type(e).__name__}: {e}")

    if lookup_errors:
        print(
            f"Warning: Could not check for an existing '{display_name}' Agent Engine in "
            f"{project}/{region}. Deployment will continue, or pass --agent_engine_id explicitly.",
            file=sys.stderr,
        )
    return None


def main():
    args = parse_args()
    if not args.project:
        print("Error: Google Cloud project ID is required. Pass --project or set GOOGLE_CLOUD_PROJECT.", file=sys.stderr)
        return 1
    try:
        okf_github_repo = normalize_github_repo(args.okf_github_repo)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    deploy_key_secret_name = (args.github_deploy_key_secret_name or "").strip() or "github-deploy-key"

    print("=" * 70)
    print(" Deploying Auditor Agent to Vertex AI Agent Engine")
    print(f" Project:           {args.project}")
    print(f" Region:            {args.region}")
    print(f" Display Name:      {args.display_name}")
    print(f" OKF GitHub Repo:   {okf_github_repo}")
    print(f" Deploy Key Secret: {deploy_key_secret_name}")

    engine_id = args.agent_engine_id
    if not engine_id and not args.dry_run:
        engine_id = find_existing_agent_engine_id(args.project, args.region, args.display_name)
    if engine_id:
        print(f" Engine ID:         {engine_id} (Updating existing instance)")
    print("=" * 70)

    agent_dir = os.path.dirname(os.path.abspath(__file__))

    adk_bin = os.path.join(agent_dir, "..", ".venv", "bin", "adk")
    if not os.path.exists(adk_bin):
        adk_bin = "adk"

    with tempfile.TemporaryDirectory(prefix="auditor_deploy_cfg_") as tmp_dir:
        temp_config_path, temp_env_path = _build_temp_deploy_files(
            agent_dir=agent_dir,
            tmp_dir=tmp_dir,
            okf_github_repo=okf_github_repo,
            deploy_key_secret_name=deploy_key_secret_name,
        )

        adk_subargs = [
            "deploy",
            "agent_engine",
            f"--project={args.project}",
            f"--region={args.region}",
            f"--display_name={args.display_name}",
            f"--agent_engine_config_file={temp_config_path}",
            f"--env_file={temp_env_path}",
        ]
        if args.otel_to_cloud:
            adk_subargs.append("--otel_to_cloud")
        if engine_id:
            adk_subargs.append(f"--agent_engine_id={engine_id}")
        adk_subargs.append(agent_dir)

        display_cmd = [adk_bin, *adk_subargs]
        print(f"Executing command: {' '.join(display_cmd)} (with git + openssh-client in runtime Dockerfile)")
        if args.dry_run:
            print("[DRY-RUN] Staging validated. Skipping actual remote API call.")
            return 0

        adk_python = _resolve_adk_python(agent_dir, adk_bin)
        exec_cmd = (
            [adk_python, "-c", _ADK_DEPLOY_BOOTSTRAP, *adk_subargs]
            if adk_python
            else display_cmd
        )

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                result = subprocess.run(exec_cmd, input="n\n", text=True, check=True)
                print("Auditor Agent deployed successfully to Vertex AI Agent Engine.")
                return result.returncode
            except subprocess.CalledProcessError as e:
                if attempt < max_attempts:
                    print(
                        f"[WARN] Deployment attempt {attempt}/{max_attempts} failed (exit code {e.returncode}). "
                        "Waiting 20s for IAM propagation before retrying...",
                        file=sys.stderr,
                    )
                    time.sleep(20)
                else:
                    print(f"Deployment failed with exit code {e.returncode}.", file=sys.stderr)
                    return e.returncode
            except FileNotFoundError:
                print(f"Error: ADK CLI '{adk_bin}' not found.", file=sys.stderr)
                return 1
        return 1


if __name__ == "__main__":
    sys.exit(main())
