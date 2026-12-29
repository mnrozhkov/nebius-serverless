"""E3, task_eval.ipynb: every cell runs offline in IPython, sync calls only.

The jobs are simulated: a create writes the result the function would
return, so the image needs no PyTorch here.
"""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import FakeClock
from test_task import FakeBackend, RunningTransport

import nebius_serverless as ns
from nebius_serverless.core import session as _session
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


class SimulatedJobs(RunningTransport):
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
        (folder / "result.json").write_text(json.dumps(result))


@pytest.fixture
def jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimulatedJobs]:
    _session.configure(project="project-1")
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
    # The notebook signs in first; here nobody signs in.
    monkeypatch.setattr(ns, "login", lambda **kwargs: None)
    submit_module._stamps.clear()
    yield fake
    _session.configure()


def test_the_notebook_uses_sync_calls_only() -> None:
    cells = _code_cells()
    assert cells
    for source in cells:
        assert "await " not in source
        assert "_async" not in source
        compile(source, "<cell>", "exec")


def test_every_cell_runs(
    jobs: SimulatedJobs, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("IPython")
    from IPython.core.interactiveshell import InteractiveShell

    shell = InteractiveShell.instance()
    try:
        for source in _code_cells():
            outcome = shell.run_cell(source)
            if outcome.error_in_exec is not None:
                raise outcome.error_in_exec
            assert outcome.success, source
        names = shell.user_ns
        assert names["metrics"] == {"device": "H100", "threshold": 0.5}
        run = names["run"]
        assert run.output_uri.startswith("s3://")
        assert "/tasks/evaluate/" in run.output_uri
        assert run.result() == {"device": "H100", "threshold": 0.7}
    finally:
        InteractiveShell.clear_instance()
    out = capsys.readouterr().out
    assert "ValueError: threshold must be between 0 and 1" in out
    # The call, the submit and the failure.
    assert len(jobs.bodies) == 3
