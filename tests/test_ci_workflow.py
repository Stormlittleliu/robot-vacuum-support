"""The shell scripts embedded in the CI workflow must be valid bash.

A step script that does not parse never runs at all, so nothing it prints
(annotations included) is ever produced and the run shows only an exit
code. Parsing every `run` block catches that before it reaches GitHub.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _scripts() -> list[tuple[str, str]]:
    if not WORKFLOW.is_file():
        return []
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for job_name, job in document.get("jobs", {}).items():
        for step in job.get("steps", []):
            if "run" in step:
                found.append((f"{job_name}: {step.get('name') or step.get('uses')}", step["run"]))
    return found


def _find_bash() -> str | None:
    candidates: list[str] = []
    on_path = shutil.which("bash")
    if on_path:
        candidates.append(on_path)
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("LOCALAPPDATA")):
            if base:
                candidates.append(str(Path(base) / "Git" / "bin" / "bash.exe"))
    for candidate in candidates:
        # System32\bash.exe on Windows is the WSL launcher: it cannot read
        # a Windows path.
        if "system32" in candidate.lower():
            continue
        if Path(candidate).is_file():
            return candidate
    return None


@pytest.fixture(scope="module")
def bash() -> str:
    found = _find_bash()
    if not found:
        pytest.skip("bash is not installed")
    return found


@pytest.mark.parametrize("name, script", _scripts(), ids=[name for name, _ in _scripts()])
def test_run_script_parses_as_bash(tmp_path, bash, name, script):
    path = tmp_path / "step.sh"
    # LF only: bash on Linux treats a CR at the end of a heredoc marker as
    # part of the marker.
    path.write_text(script, encoding="utf-8", newline="\n")

    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-n", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )

    assert result.returncode == 0, f"{name} does not parse:\n{result.stderr}"


def test_workflow_has_run_scripts_to_check():
    assert _scripts(), "no `run` steps found: the check above would pass vacuously"
