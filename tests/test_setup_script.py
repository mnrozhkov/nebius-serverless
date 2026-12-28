"""``examples/setup/new_project.sh`` stops when a step fails.

It runs with a fake ``nebius`` command, so no test calls Nebius.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "examples/setup/new_project.sh"

# A project where nothing exists yet. The create that REFUSED names is
# refused, and the one that EMPTY names answers without an id. The registry
# is found once it is made: the script looks its id up by name.
FAKE_CLI = """#!/bin/bash
here=$(dirname "$0")
case "$*" in
  *" create "*)
    [[ -n "$REFUSED" && "$*" == "$REFUSED"* ]] && {
      echo PERMISSION_DENIED >&2; exit 1; }
    echo "$*" >>"$here/created"
    [[ -n "$EMPTY" && "$*" == "$EMPTY"* ]] && { echo '{}'; exit 0; }
    echo '{"metadata":{"id":"fake-1"}}' ;;
  "registry get-by-name"*)
    grep -qs "^registry create" "$here/created" || exit 1
    [[ "$EMPTY" == registry* ]] && { echo '{}'; exit 0; }
    echo '{"metadata":{"id":"registry-1"}}' ;;
  *get-by-name*) exit 1 ;;
  *) echo '{}' ;;
esac
"""

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="the script needs bash and jq",
)


def _run(
    folder: Path,
    *args: str,
    refused: str = "",
    empty: str = "",
    path: str = os.environ["PATH"],
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """The finished script, and the creates that Nebius accepted."""
    cli = folder / "nebius"
    cli.write_text(FAKE_CLI)
    cli.chmod(0o755)
    done = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={
            **os.environ,
            "PATH": f"{folder}:{path}",
            "REFUSED": refused,
            "EMPTY": empty,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    created = folder / "created"
    return done, created.read_text().splitlines() if created.exists() else []


def test_a_new_project_is_set_up(tmp_path: Path) -> None:
    done, created = _run(tmp_path, "project-x")
    assert done.returncode == 0, done.stderr
    assert "Done." in done.stdout
    # 3 groups, 2 accounts, 1 registry, 2 members, 4 permits.
    assert len(created) == 12
    # People are added by hand: it says how, and adds none.
    assert "--member-id useraccount-..." in done.stdout
    assert not any("useraccount" in line for line in created)


@pytest.mark.parametrize("args", [(), ("project-x", "useraccount-x")])
def test_it_takes_a_project_only(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    done, created = _run(tmp_path, *args)
    assert done.returncode == 2 and "usage" in done.stderr
    assert created == []


def test_without_jq_nothing_is_made(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "dirname", "grep"):
        (tools / name).symlink_to(shutil.which(name) or name)
    done, created = _run(tmp_path, "project-x", path=str(tools))
    assert done.returncode != 0 and "jq is not installed" in done.stderr
    assert created == []


@pytest.mark.parametrize(
    ("step", "before"),
    [
        ("iam group create", 0),
        ("iam service-account create", 1),
        ("iam group-membership create", 2),
        ("iam access-permit create", 3),
        ("registry create", 7),
    ],
)
def test_a_refused_step_stops_the_script(
    tmp_path: Path, step: str, before: int
) -> None:
    done, created = _run(tmp_path, "project-x", refused=step)
    assert done.returncode != 0
    assert "Done." not in done.stdout
    assert "PERMISSION_DENIED" in done.stderr  # why, from the CLI itself
    assert len(created) == before  # nothing after the refused step


@pytest.mark.parametrize(
    "step",
    ["iam group create", "iam service-account create", "registry create"],
)
def test_an_answer_without_an_id_stops_the_script(
    tmp_path: Path, step: str
) -> None:
    done, created = _run(tmp_path, "project-x", empty=step)
    assert done.returncode != 0
    assert "Done." not in done.stdout
    assert created[-1].startswith(step)  # no later step used an empty id
