"""Roadmap 2.5: the scheduled botocore update opens a pull request that carries its evidence, red or green. The step's
own script runs here with a `uv` that only writes down what it was asked."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FLOW = yaml.safe_load((ROOT / ".github/workflows/botocore-bump.yml").read_text(encoding="utf-8"))
STEPS = {s.get("name", s.get("uses", "").split("@")[0]): s for s in FLOW["jobs"]["bump"]["steps"]}
EVIDENCE = STEPS["Walk every operation, compare with the AWS snapshots"]

needs_bash = pytest.mark.skipif(not shutil.which("bash"), reason="the step is a bash script; CI has bash")


@needs_bash
@pytest.mark.parametrize("red", ["", "conformance"])
def test_the_pull_request_says_what_the_walk_and_the_conformance_run_found(tmp_path, red):
    uv = tmp_path / "uv"
    uv.write_text(f'#!/bin/bash\necho "ran: $*"\n[ -z "{red}" ] || [ "${{@: -1}}" != "{red}" ]\n')
    uv.chmod(0o755)
    (tmp_path / "lock.txt").write_text("Resolved 90 packages\nUpdated botocore v1.43.74 -> v1.43.117\n")
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    script = tmp_path / "step.sh"
    script.write_text(EVIDENCE["run"])
    done = subprocess.run(
        ["bash", "-e", str(script)], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    body = (tmp_path / "body.md").read_text()
    assert "Updated botocore v1.43.74 -> v1.43.117" in body and "`dod-change`" in body
    assert "ran: run python tests/aws_walk.py --write" in body
    said = [line for line in body.splitlines() if line.startswith("### ")]
    assert len(said) == 3 and [line.endswith(": passed") for line in said] == [True, True, not red]
    assert ("FAILED (1)" in body) == bool(red)


def test_the_update_changes_the_lock_file_and_the_page_that_names_the_version_only():
    assert STEPS["peter-evans/create-pull-request"]["with"]["add-paths"].split() == ["uv.lock", "docs/services.md"]
    lock = STEPS["Take the newest boto3 and botocore that the other packages allow"]["run"]
    assert "uv lock --upgrade-package boto3 --upgrade-package botocore" in lock
    assert FLOW["jobs"]["bump"]["if"] == "github.ref == 'refs/heads/main'"


@needs_bash
@pytest.mark.parametrize("code", [0, 1])
def test_a_failing_uv_lock_is_a_red_job_not_nothing_to_update(tmp_path, code):
    for tool, script in (("uv", f"echo locked\nexit {code}"), ("git", "exit 1")):
        (tmp_path / tool).write_text(f"#!/bin/bash\n{script}\n")
        (tmp_path / tool).chmod(0o755)
    step = STEPS["Take the newest boto3 and botocore that the other packages allow"]
    assert step["shell"] == "bash", "GitHub starts it as `bash -eo pipefail`; without `shell` there is no pipefail"
    (tmp_path / "step.sh").write_text(step["run"])
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
    env["GITHUB_OUTPUT"] = str(tmp_path / "output")
    cmd = ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(tmp_path / "step.sh")]
    done = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert (done.returncode != 0) == bool(code)
    assert (tmp_path / "output").exists() == (not code)
