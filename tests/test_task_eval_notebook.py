"""E3, task_eval.ipynb: every cell runs offline in IPython, sync calls only.

The jobs are simulated: a create writes the result the function would
return, so the image needs no PyTorch here. The kernel restart is a new
IPython shell.
"""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import FakeClock
from test_reattach import Nebius
from test_task import FakeBackend

import nebius_serverless as ns
from nebius_serverless.images.image import Image
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import runtime as runner_module
from nebius_serverless.tasks import storage as storage_module
from nebius_serverless.tasks import submit as submit_module

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "examples" / "quickstarts" / "notebooks" / "task_eval.ipynb"


def _code_cells() -> list[str]:
    notebook = json.loads(NOTEBOOK.read_text())
    return [
        "".join(cell["source"])
        for cell in notebook["cells"]
        if cell["cell_type"] == "code"
    ]


class SimulatedJobs(Nebius):
    """A create writes what evaluate() would return, without running it."""

    def _execute(self, spec: object) -> None:
        assert isinstance(spec, dict)
        files = {
            Path(item["container_path"]).name: item["content"]
            for item in spec["injected_files"]
        }
        pointer = json.loads(files["pointer.json"])
        folder = Path(pointer["root"]) / pointer["run"]
        payload = json.loads((folder / "payload.json").read_text())
        assert "def evaluate" in payload["source"]
        threshold = payload["kwargs"].get("threshold", 0.5)
        if 0.0 < threshold < 1.0:
            result: dict[str, object] = {
                "ok": True,
                "value": {"device": "H100", "threshold": threshold},
            }
            self.states = ["COMPLETED"]
        else:
            result = {
                "ok": False,
                "error": {
                    "type": "ValueError",
                    "message": "threshold must be between 0 and 1",
                    "traceback": "Traceback (most recent call last):\n"
                    "ValueError: threshold must be between 0 and 1\n",
                },
            }
            self.states = ["FAILED"]
        result["attempt"] = pointer["attempt"]
        (folder / "result.json").write_text(json.dumps(result))


@pytest.fixture
def jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimulatedJobs]:
    ns.configure(project="project-1", region="eu-north1")
    monkeypatch.setattr(runner_module, "MOUNT", str(tmp_path / "bucket"))
    monkeypatch.setattr(run_module, "RESULT_PAUSE", 0.0)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    clock = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", clock.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", clock.sleep)
    backend = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: backend)
    fake = SimulatedJobs(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)

    def build(self: Image, progress: object, **kwargs: object) -> object:
        return f"cr.test/registry/image:{self.tag}"

    monkeypatch.setattr(Image, "_build", build)
    submit_module._stamps.clear()
    yield fake
    ns.configure()


def test_the_notebook_uses_sync_calls_only() -> None:
    cells = _code_cells()
    assert cells
    for source in cells:
        assert "await " not in source
        assert "_async" not in source
        compile(source, "<cell>", "exec")


def test_every_cell_runs_and_a_kernel_restart_reattaches(
    jobs: SimulatedJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("IPython")
    from IPython.core.interactiveshell import InteractiveShell

    *before, after = _code_cells()
    shell = InteractiveShell.instance()
    try:
        for source in before:
            outcome = shell.run_cell(source)
            if outcome.error_in_exec is not None:
                raise outcome.error_in_exec
            assert outcome.success, source
        names = shell.user_ns
        assert names["plan"]["job"]["gpu"] == "h100"
        assert names["metrics"] == {"device": "H100", "threshold": 0.5}
        assert names["keyed"].id.startswith("tasks/evaluate/k-")
        run_id = names["run"].id
    finally:
        InteractiveShell.clear_instance()
    out = capsys.readouterr().out
    assert "ValueError: threshold must be between 0 and 1" in out
    assert "attempt 1 (first)" in out
    # The call, the submit, the failure and one keyed run: the second
    # keyed cell made no job.
    assert len(jobs.bodies) == 4

    restarted = InteractiveShell.instance()
    try:
        outcome = restarted.run_cell(after)
        if outcome.error_in_exec is not None:
            raise outcome.error_in_exec
        assert restarted.user_ns["run_id"] == run_id
        assert outcome.result == {"device": "H100", "threshold": 0.7}
    finally:
        InteractiveShell.clear_instance()
    assert len(jobs.bodies) == 4
