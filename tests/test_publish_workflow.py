"""The publish workflow's smoke script runs against this package.

``publish.yml`` installs the release from TestPyPI and runs a short
script with no credentials before the PyPI upload. That script is run
here too, so a change to the API that breaks it fails in CI, not during
a release.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"
STEP = "Import and dry-run without credentials"


def smoke_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["smoke"]["steps"]
    run = next(step["run"] for step in steps if step.get("name") == STEP)
    return run.split("<<'EOF'\n", 1)[1].rsplit("\nEOF", 1)[0]


def test_the_smoke_script_runs_without_credentials(tmp_path: Path) -> None:
    # Python 3.10 has no tomllib; the version line is enough.
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE)
    assert version is not None
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("NEBIUS_", "AWS_"))
    }
    # No Nebius profile or credentials: HOME is an empty folder.
    env.update(HOME=str(tmp_path), VERSION=version.group(1))
    result = subprocess.run(
        [sys.executable, "-"],
        input=smoke_script(),
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("ok ")
