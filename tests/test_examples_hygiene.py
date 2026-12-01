"""No tracked file publishes a real Nebius resource id or tunnel host.

Real ids are a prefix, ``-e00`` and 15 to 19 more characters, e.g. a
project, subnet, job, endpoint, secret or compute instance. Placeholders
such as ``project-e00…``, ``mbsec-...`` and ``aijob-test-0001`` do not
match. Failures name the file, line and id prefix, never the id.
"""

import random
import re
import shutil
import string
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCANNED = (
    "src",
    "tests",
    "examples",
    "docs",
    "overrides",
    "README.md",
    "mkdocs.yml",
    ".github",
)
TEXT_SUFFIXES = frozenset(
    {
        ".py",
        ".md",
        ".ipynb",
        ".yaml",
        ".yml",
        ".toml",
        ".txt",
        ".json",
        ".sh",
        ".html",
    }
)
RESOURCE_ID = re.compile(r"\b([a-z]+)-e00[a-z0-9]{12,}\b")
TUNNEL_HOST = re.compile(r"\bport\d+-[a-z0-9]{8,}\.tunnel\.applications\.")


def find_ids(paths: Iterable[Path], root: Path) -> list[str]:
    """Return ``file:line prefix`` for each match, without the id."""
    found: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        where = path.relative_to(root)
        for number, line in enumerate(text.splitlines(), start=1):
            for match in RESOURCE_ID.finditer(line):
                found.append(f"{where}:{number} {match.group(1)}-e00…")
            if TUNNEL_HOST.search(line):
                found.append(f"{where}:{number} tunnel host")
    return found


def tracked_files(root: Path) -> list[Path]:
    """Tracked text files under ``SCANNED``; a walk when git is absent."""
    git = shutil.which("git")
    if git is not None and (root / ".git").exists():
        listed = subprocess.run(
            [git, "ls-files", "--", *SCANNED],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        candidates = [root / name for name in listed]
    else:
        candidates = []
        for name in SCANNED:
            base = root / name
            candidates.extend(base.rglob("*") if base.is_dir() else [base])
    return [
        path
        for path in candidates
        if path.is_file()
        and ".venv" not in path.parts
        and path.suffix in TEXT_SUFFIXES | {""}
    ]


def _fake_id(prefix: str) -> str:
    rng = random.Random(7)
    tail = "".join(rng.choices(string.ascii_lowercase + string.digits, k=16))
    return f"{prefix}-e00{tail}"


def test_tracked_files_hold_no_resource_ids() -> None:
    files = tracked_files(ROOT)
    assert any(path.suffix == ".ipynb" for path in files)
    found = find_ids(files, ROOT)
    assert found == [], "Replace these ids with placeholders: " + "; ".join(
        found
    )


@pytest.mark.parametrize(
    ("name", "template"),
    [
        ("leak.ipynb", '{{"cells": [{{"source": ["{id}"]}}]}}\n'),
        ("test_leak.py", 'PROJECT = "{id}"\n'),
    ],
)
def test_a_synthetic_id_is_caught_without_echoing_it(
    tmp_path: Path, name: str, template: str
) -> None:
    fake = _fake_id("project")
    path = tmp_path / name
    path.write_text(template.format(id=fake), encoding="utf-8")
    found = find_ids([path], tmp_path)
    assert found == [f"{name}:1 project-e00…"]
    assert fake not in found[0]


def test_placeholders_pass(tmp_path: Path) -> None:
    path = tmp_path / "ok.md"
    path.write_text(
        "project-e00… mbsec-... mbsecver-... aijob-test-0001 "
        "https://port8000-….tunnel.applications.eu-north1.nebius.cloud\n",
        encoding="utf-8",
    )
    assert find_ids([path], tmp_path) == []


# 0.1.0 calls that no longer exist (removed in 0.2.0, no aliases).
OLD_CALLS = re.compile(
    r"\bspec\.create(_async)?\("
    r"|\bcreate(_async)?\(\s*dry_run"
    r"|\bspec\.to_cli\("
    r"|\b(Job|Endpoint)Spec\(\s*\["
)
# The release notes show the old calls next to their replacements.
OLD_CALLS_ALLOWED = {Path("docs/whats-new.md")}
OLD_CALLS_ALLOWED_DIRS = {Path(".github/release-notes")}


def find_old_calls(paths: Iterable[Path], root: Path) -> list[str]:
    """Return ``file:line`` for each 0.1.0 call."""
    found: list[str] = []
    for path in paths:
        where = path.relative_to(root)
        allowed = where in OLD_CALLS_ALLOWED
        if allowed or where.parent in OLD_CALLS_ALLOWED_DIRS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in OLD_CALLS.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            found.append(f"{where}:{line} {match.group(0).strip()}")
    return found


def test_docs_examples_and_readme_use_no_0_1_0_calls() -> None:
    # .github too: the publish workflow runs a smoke script.
    files = [
        path
        for path in tracked_files(ROOT)
        if path.relative_to(ROOT).parts[0]
        in {"docs", "examples", "README.md", ".github"}
    ]
    assert any(path.suffix == ".md" for path in files)
    assert find_old_calls(files, ROOT) == []


@pytest.mark.parametrize(
    "text",
    [
        "job = spec.create()",
        "spec.create(dry_run=True)",
        "await spec.create_async(quiet=True)",
        "print(spec.to_cli())",
        'ns.JobSpec(\n    ["python", "x.py"],\n    image="a:b",\n)',
        'ns.EndpointSpec(["vllm"], image="a:b")',
    ],
)
def test_an_old_call_is_caught(tmp_path: Path, text: str) -> None:
    path = tmp_path / "page.md"
    path.write_text(text + "\n", encoding="utf-8")
    assert find_old_calls([path], tmp_path) != []


def test_new_calls_pass(tmp_path: Path) -> None:
    path = tmp_path / "page.md"
    path.write_text(
        "ns.Job(spec).create()\njob.dry_run(server=True)\n"
        "job.to_cli()\nns.JobSpec(command=['python'], image='a:b')\n"
        "ns.Job(command=['python'], image='a:b', timeout='1h')\n",
        encoding="utf-8",
    )
    assert find_old_calls([path], tmp_path) == []


# Job-first and Endpoint-first (spec 06): the pages a new user copies from
# build with ns.Job(...) and ns.Endpoint(...). A spec appears only where a
# page is about a spec feature: the reference pages and What's new. Loading
# YAML (JobSpec.from_yaml) is allowed everywhere.
SPEC_FIRST = re.compile(r"\bns\.(?:Job|Endpoint)Spec\(")
UNNAMED_COMMAND = re.compile(r"\bns\.(?:Job|Endpoint)\(\s*[\[(\"']")


def getting_started_pages(root: Path) -> list[Path]:
    """The README, the homepage, the quickstarts and the guides."""
    return [
        path
        for path in tracked_files(root)
        if path.relative_to(root).as_posix() in ("README.md", "docs/index.md")
        or path.relative_to(root).parts[:2]
        in (("docs", "quickstarts"), ("docs", "guides"))
    ]


def find_pattern(
    pattern: re.Pattern[str], paths: Iterable[Path], root: Path
) -> list[str]:
    found = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            found.append(f"{path.relative_to(root)}:{line}")
    return found


def test_getting_started_pages_build_jobs_and_endpoints_directly() -> None:
    pages = getting_started_pages(ROOT)
    assert any(path.name == "first-job.md" for path in pages)
    assert find_pattern(SPEC_FIRST, pages, ROOT) == []


def test_no_command_is_passed_unnamed() -> None:
    files = [
        path
        for path in tracked_files(ROOT)
        if path.relative_to(ROOT).parts[0] in {"docs", "examples", "README.md"}
    ]
    assert find_pattern(UNNAMED_COMMAND, files, ROOT) == []


@pytest.mark.parametrize(
    ("pattern", "text"),
    [
        (SPEC_FIRST, "spec = ns.JobSpec(command=['x'], image='a:b')"),
        (SPEC_FIRST, "ns.EndpointSpec(image='a:b', port=80)"),
        (UNNAMED_COMMAND, "ns.Job(['nvidia-smi'], image='a:b')"),
        (UNNAMED_COMMAND, "ns.Job(\n    [\"python\", \"x.py\"],\n)"),
        (UNNAMED_COMMAND, 'ns.Endpoint(["vllm"], image="a:b")'),
        (UNNAMED_COMMAND, "ns.Job('nvidia-smi', image='a:b')"),
    ],
)
def test_spec_first_and_unnamed_calls_are_caught(
    tmp_path: Path, pattern: re.Pattern[str], text: str
) -> None:
    path = tmp_path / "page.md"
    path.write_text(text + "\n", encoding="utf-8")
    assert find_pattern(pattern, [path], tmp_path) != []


def test_job_first_calls_and_yaml_pass(tmp_path: Path) -> None:
    path = tmp_path / "page.md"
    path.write_text(
        "ns.Job(command=['x'], image='a:b', timeout='1h')\n"
        "ns.Job(ns.JobSpec.from_yaml('job.yaml'))\n"
        "ns.Endpoint(image='a:b', port=80)\nns.Job(spec)\n",
        encoding="utf-8",
    )
    assert find_pattern(SPEC_FIRST, [path], tmp_path) == []
    assert find_pattern(UNNAMED_COMMAND, [path], tmp_path) == []


# Task and job calls that 0.2.1 removes. The examples use none of them.
REMOVED_CALLS = re.compile(
    r"\bns\.tasks\.|\bclone\(\s*key=|\bNS_TASK_ATTEMPT\b|\bNS_TASK_RUN\b"
    r"|\bpreemption_retries\b"
)
# The examples whose tasks used a dry run.
NO_TASK_DRY_RUN = (
    Path("examples/quickstarts/notebooks/task_eval.ipynb"),
    Path("examples/agents/tasks-image-agent/tools.py"),
)


def example_files(root: Path) -> list[Path]:
    return [
        path
        for path in tracked_files(root)
        if path.relative_to(root).parts[0] == "examples"
    ]


def test_examples_use_no_removed_calls() -> None:
    files = example_files(ROOT)
    assert any(path.suffix == ".ipynb" for path in files)
    assert find_pattern(REMOVED_CALLS, files, ROOT) == []


def test_task_examples_make_no_dry_run() -> None:
    for name in NO_TASK_DRY_RUN:
        assert "dry_run" not in (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    [
        "run = ns.tasks.get(run_id)",
        "task.clone(key='k').submit()",
        'outputs[run]="$NS_TASK_RUN"',
        "attempt = os.environ['NS_TASK_ATTEMPT']",
        "ns.Task(f, image='i', gpu='h100', preemption_retries=1)",
    ],
)
def test_a_removed_call_is_caught(tmp_path: Path, text: str) -> None:
    path = tmp_path / "page.md"
    path.write_text(text + "\n", encoding="utf-8")
    assert find_pattern(REMOVED_CALLS, [path], tmp_path) != []
