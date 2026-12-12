import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[2]
    / ".github"
    / "workflows"
    / "preflight-summary.yml"
)
HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.skipif(
    not WORKFLOW.exists() or shutil.which("bash") is None,
    reason="needs the workflow file and bash",
)


def load_environment_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["submit-summary"]["steps"]
    step = next(step for step in steps if step["name"] == "Load Environment")
    return step["run"]


def run_load_environment(
    tmp_path: Path, environment=None, pr_head_sha=HEAD_SHA
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    if environment is not None:
        (work_dir / "environment.txt").write_text(environment)
    # gh reports the PR to be at pr_head_sha, by default the commit
    # Preflight ran for
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\necho {pr_head_sha}\n")
    gh.chmod(0o755)
    github_env = tmp_path / "github_env"
    github_env.touch()
    script = tmp_path / "step.sh"
    script.write_text(load_environment_script())
    result = subprocess.run(
        # The way GitHub runs steps with "shell: bash"
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=work_dir,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_ENV": str(github_env),
            "GITHUB_REPOSITORY": "AlmaLinux/albs-web-server",
            "HEAD_SHA": HEAD_SHA,
        },
        capture_output=True,
        text=True,
    )
    return result, github_env.read_text()


def test_pr_number_is_passed_on(tmp_path):
    result, github_env = run_load_environment(
        tmp_path, "PR_NUMBER=42\nOTHER=value\n"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert github_env == "PR_NUMBER=42\n"


def test_first_pr_number_of_a_large_file_is_passed_on(tmp_path):
    # Far more output than a pipe holds, so a reader that stops after the
    # first line must not make the step fail
    result, github_env = run_load_environment(
        tmp_path, "PR_NUMBER=42\n" + "PR_NUMBER=43\n" * 200_000
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert github_env == "PR_NUMBER=42\n"


def test_summary_is_skipped_when_pr_moved_on(tmp_path):
    result, github_env = run_load_environment(
        tmp_path, "PR_NUMBER=42\n", pr_head_sha="f" * 40
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "::warning::PR #42 is not at the commit Preflight ran for"
        in result.stdout
    )
    assert github_env == ""


@pytest.mark.parametrize(
    "environment, error",
    [
        (None, "environment.txt is missing"),
        ("OTHER=value\n", "Invalid PR number"),
        ("PR_NUMBER=42; rm -rf /\n", "Invalid PR number"),
    ],
)
def test_bad_artifacts_fail_with_an_error(tmp_path, environment, error):
    result, github_env = run_load_environment(tmp_path, environment)
    assert result.returncode != 0
    assert f"::error::{error}" in result.stdout, result.stdout + result.stderr
    assert github_env == ""
