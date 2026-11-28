"""State names in the docs' state diagrams are Nebius states.

Every ``stateDiagram-v2`` Mermaid block in ``docs/`` says which kind of
states it draws, with a ``%% states: job`` or ``%% states: endpoint``
line. Each ALL_CAPS name in it must be a state of that kind in the Nebius
SDK, so a diagram can't show a state that doesn't exist.
"""

import re
from pathlib import Path

import nebius.api.nebius.ai.v1 as ai

ROOT = Path(__file__).resolve().parents[1]
FENCE = re.compile(r"```mermaid\n(.*?)```", re.DOTALL)
KIND = re.compile(r"^\s*%%\s*states:\s*(\w+)\s*$", re.MULTILINE)
NAME = re.compile(r"\b[A-Z][A-Z_]{2,}\b")
MISSING_KIND = "add a '%% states: job' or '%% states: endpoint' line"
STATES = {
    "job": {state.name for state in ai.JobStatus__State},
    "endpoint": {state.name for state in ai.EndpointStatus__State},
}


def state_diagrams() -> list[tuple[str, str]]:
    found = []
    for path in sorted((ROOT / "docs").rglob("*.md")):
        for block in FENCE.findall(path.read_text(encoding="utf-8")):
            if block.lstrip().startswith("stateDiagram"):
                found.append((path.relative_to(ROOT).as_posix(), block))
    return found


def problems(where: str, block: str) -> list[str]:
    kind = KIND.search(block)
    if kind is None or kind.group(1) not in STATES:
        return [f"{where}: {MISSING_KIND}"]
    drawn = "\n".join(
        line
        for line in block.splitlines()
        if not line.strip().startswith("%%")
    )
    names = set(NAME.findall(drawn))
    unknown = sorted(names - STATES[kind.group(1)] - {"STATE_UNSPECIFIED"})
    if not names:
        return [f"{where}: no state names"]
    return [
        f"{where}: not a Nebius {kind.group(1)} state: {name}"
        for name in unknown
    ]


def test_state_diagrams_use_nebius_state_names() -> None:
    diagrams = state_diagrams()
    drawn = {where for where, _ in diagrams}
    assert {
        "docs/includes/diagrams/job.md",
        "docs/includes/diagrams/endpoint.md",
    } <= drawn
    found = [p for where, block in diagrams for p in problems(where, block)]
    assert found == []


def test_a_wrong_state_or_a_missing_kind_is_caught() -> None:
    wrong = (
        "stateDiagram-v2\n    %% states: endpoint\n    RUNNING --> CANCELLED\n"
    )
    assert problems("x.md", wrong) == [
        "x.md: not a Nebius endpoint state: CANCELLED"
    ]
    no_kind = "stateDiagram-v2\n    [*] --> RUNNING\n"
    assert problems("y.md", no_kind) == [f"y.md: {MISSING_KIND}"]


def test_the_reference_pages_show_the_shared_diagrams() -> None:
    pages = (("jobs", "job"), ("endpoints", "endpoint"), ("tasks", "task"))
    for page, diagram in pages:
        include = f'--8<-- "docs/includes/diagrams/{diagram}.md"'
        for where in (f"reference/{page}.md", "quickstarts/concepts.md"):
            text = (ROOT / "docs" / where).read_text(encoding="utf-8")
            assert include in text, where
