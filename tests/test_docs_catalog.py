"""The examples catalog, ``docs/examples/index.md``, lists every example.

An example is a tracked folder ``examples/<group>/<name>/`` that holds a
README or a Python script, or a tracked notebook. Folders that are not in
git, such as leftovers on a maintainer's disk, don't count. Each catalog
entry has an outcome title, one sentence, "Uses", "Format", and two links.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "docs" / "examples" / "index.md"
REPO = "https://github.com/mnrozhkov/nebius-serverless/"
USES = {"Jobs", "Endpoints", "Tasks", "Images", "Prefect"}
FORMATS = {"Python", "Notebook", "YAML", "Shell"}


def _tracked(prefix: str) -> list[str]:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout: only tracked examples count")
    return subprocess.run(
        [git, "ls-files", "--", prefix],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()


def examples() -> list[str]:
    """``tree/main/<folder>`` and ``blob/main/<notebook>`` link targets."""
    folders: set[str] = set()
    notebooks: set[str] = set()
    for name in _tracked("examples"):
        parts = name.split("/")
        if name.endswith(".ipynb"):
            notebooks.add(f"blob/main/{name}")
        if len(parts) == 4 and (
            parts[3] == "README.md" or parts[3].endswith(".py")
        ):
            folders.add(f"tree/main/{'/'.join(parts[:3])}")
    return sorted(folders) + sorted(notebooks)


def entries() -> dict[str, str]:
    """Each ``###`` entry of the catalog: title to body."""
    text = CATALOG.read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for block in re.split(r"^### ", text, flags=re.MULTILINE)[1:]:
        title, _, body = block.partition("\n")
        found[title.strip()] = body.split("\n## ", 1)[0]
    return found


def _values(body: str, label: str) -> set[str]:
    match = re.search(rf"\*\*{label}:\*\* ([^*\n]+)", body)
    assert match, label
    values = (value.strip() for value in match.group(1).split("·"))
    return {value for value in values if value}


def test_every_example_is_in_the_catalog() -> None:
    text = CATALOG.read_text(encoding="utf-8")
    targets = examples()
    assert any("agents/" in target for target in targets)
    missing = [t for t in targets if f"({REPO}{t})" not in text]
    assert missing == [], f"Add these to {CATALOG.name}: {missing}"


def test_every_entry_has_a_sentence_uses_format_and_both_links() -> None:
    found = entries()
    assert len(found) >= len(examples())
    for title, body in found.items():
        paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
        assert paragraphs[0].endswith("."), title
        assert _values(body, "Uses") <= USES, title
        assert _values(body, "Format") <= FORMATS, title
        assert "[Read walkthrough →](" in body, title
        assert f"[View files →]({REPO}" in body, title


def test_view_files_links_point_at_tracked_paths() -> None:
    text = CATALOG.read_text(encoding="utf-8")
    tracked = _tracked("examples")
    links = re.findall(
        rf"\[View files →\]\({re.escape(REPO)}(?:tree|blob)/main/([^)]+)\)",
        text,
    )
    assert links
    for path in links:
        assert any(
            name == path or name.startswith(f"{path}/") for name in tracked
        ), path
