"""The quickstart and Axolotl example scripts build the documented recipe."""

from __future__ import annotations

import sys
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

import nebius_serverless as ns
from nebius_serverless.integrations.prefect import PrefectFlow

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def _load_module(path: Path) -> ModuleType:
    spec: ModuleSpec | None = spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_quickstart_creates_and_waits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module(EXAMPLES / "quickstarts" / "job_quickstart.py")
    created: list[ns.JobSpec] = []

    class _FakeQuickRun:
        def __init__(self) -> None:
            self.id = "job-quick-1"
            self.status = "COMPLETED"
            self.record = {"status": {"state": "COMPLETED"}}

        def wait(self) -> dict[str, object]:
            return self.record

        def display(self) -> None:
            print(f"{self.id}\n  {self.status}")

    def fake_create(self: ns.Job) -> _FakeQuickRun:
        created.append(self.spec)
        return _FakeQuickRun()

    monkeypatch.setattr(module.ns.Job, "create", fake_create)
    module.main()
    assert len(created) == 1
    assert created[0].command == ("nvidia-smi",)
    assert created[0].gpu == "h100"
    assert created[0].timeout == 3600
    out = capsys.readouterr().out
    assert "job-quick-1" in out
    assert "COMPLETED" in out


def test_axolotl_finetune_creates_and_waits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module(
        EXAMPLES / "training" / "axolotl-finetune" / "finetune.py"
    )
    created: list[ns.JobSpec] = []

    class _FakeTrainRun:
        def __init__(self) -> None:
            self.id = "job-train-1"
            self.status = "COMPLETED"
            self.record = {"status": {"state": "COMPLETED"}}

        def wait(self) -> dict[str, object]:
            return self.record

        def display(self) -> None:
            print(f"{self.id}\n  {self.status}")

    def fake_create(self: ns.Job) -> _FakeTrainRun:
        created.append(self.spec)
        return _FakeTrainRun()

    monkeypatch.setattr(module.ns.Job, "create", fake_create)
    module.main()
    assert len(created) == 1
    job = created[0]
    assert job.command == (
        "bash",
        "-lc",
        "RUN_ID=run-$(date +%Y%m%d-%H%M%S)"
        " && axolotl train /workspace/data/config.yaml"
        " && mkdir -p /workspace/data/output/$RUN_ID"
        " && cp -r /workspace/output/. /workspace/data/output/$RUN_ID",
    )
    assert (
        job.image
        == "docker.io/axolotlai/axolotl:main-20260309-py3.11-cu128-2.9.1"
    )
    assert job.gpu == "h100"
    assert job.pricing == "spot"
    assert job.disk == "500Gi"
    assert job.timeout == 24 * 3600
    assert job.volumes == ("s3://fine-tuning-axolotl:/workspace/data:rw",)
    out = capsys.readouterr().out
    assert "job-train-1" in out
    assert "COMPLETED" in out


def test_the_cli_tab_is_what_to_cli_prints() -> None:
    """docs show job_quickstart.sh as the CLI form of job_quickstart.py."""
    module = _load_module(EXAMPLES / "quickstarts" / "job_quickstart.py")
    created: list[ns.Job] = []

    def capture(self: ns.Job) -> None:
        created.append(self)
        raise SystemExit("stop before create")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module.ns.Job, "create", capture)
        with pytest.raises(SystemExit):
            module.main()

    def command(text: str) -> list[str]:
        start = text.index("nebius ai job create")
        lines = text[start:].strip().splitlines()
        return [line for line in lines if "--name" not in line]

    script = (EXAMPLES / "quickstarts" / "job_quickstart.sh").read_text()
    assert command(script) == command(created[0].to_cli())


def test_image_quickstart_builds_reuses_and_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module(EXAMPLES / "quickstarts" / "image_quickstart.py")
    built: list[ns.Image] = []
    created: list[ns.JobSpec] = []
    ref = "cr.eu-north1.nebius.cloud/e00abc/image:sha-0123456789ab"

    class _FakeJob:
        def wait(self) -> dict[str, object]:
            return {"status": {"state": "COMPLETED"}}

        def display(self) -> None:
            pass

    def fake_build(self: ns.Image) -> str:
        built.append(self)
        return ref

    def fake_create(self: ns.Job) -> _FakeJob:
        created.append(self.spec)
        return _FakeJob()

    monkeypatch.setattr(module.ns.Image, "build", fake_build)
    monkeypatch.setattr(module.ns.Job, "create", fake_create)
    logins: list[dict[str, object]] = []
    monkeypatch.setattr(module.ns, "login", lambda **kw: logins.append(kw))
    monkeypatch.setenv("NEBIUS_PROJECT", "project-test")
    module.main()
    assert logins == [{"project": "project-test", "use_personal_token": True}]
    assert len(built) == 2
    assert built[0].dockerfile_string == module.DOCKERFILE
    assert len(created) == 1
    assert created[0].image == ref
    assert created[0].gpu is None


class _FakeTaskRun:
    """A task run that computes its result here, with runs resolved."""

    def __init__(self, task: ns.Task, kwargs: dict[str, object]) -> None:
        self.task = task
        self.kwargs = kwargs

    def result(self) -> object:
        kwargs = {key: _resolved(value) for key, value in self.kwargs.items()}
        if self.task.function is None:
            return {"greeting": f"hello {kwargs['who']}"}
        return self.task.function(**kwargs)


def _resolved(value: object) -> object:
    if isinstance(value, _FakeTaskRun):
        return value.result()
    if isinstance(value, list):
        return [_resolved(item) for item in value]
    return value


def _fake_submit(self: ns.Task, **kwargs: object) -> _FakeTaskRun:
    return _FakeTaskRun(self, kwargs)


def test_task_quickstart_calls_and_chains_tasks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module(EXAMPLES / "quickstarts" / "task_quickstart.py")
    monkeypatch.setattr(module.ns.Task, "submit", _fake_submit)
    module.main()
    out = capsys.readouterr().out
    assert "'to': 2" in out
    assert "hello world" in out
    assert "most common: to" in out
    assert module.hello.inputs == ("who",)
    assert module.count.name == "count-words"


def test_flow_quickstart_submits_the_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module(EXAMPLES / "quickstarts" / "flow_quickstart.py")
    monkeypatch.setenv("PREFECT_API_URL", "https://prefect.example.com/api")
    submitted: list[PrefectFlow] = []

    class _FakeFlowRun:
        def __init__(self, value: object) -> None:
            self.value = value

        def result(self) -> object:
            return self.value

    def fake_flow_submit(self: PrefectFlow, **kwargs: object) -> object:
        submitted.append(self)
        return _FakeFlowRun(self.function(**kwargs))

    monkeypatch.setattr(module.ns.Task, "submit", _fake_submit)
    monkeypatch.setattr(module.PrefectFlow, "submit", fake_flow_submit)
    logins: list[dict[str, object]] = []
    monkeypatch.setattr(module.ns, "login", lambda **kw: logins.append(kw))
    monkeypatch.setenv("NEBIUS_PROJECT", "project-test")
    module.main()
    assert logins == [{"project": "project-test", "use_personal_token": True}]
    assert len(submitted) == 1
    assert submitted[0].flow_name == "sum-of-squares"
    assert submitted[0].remote_job is True
    assert "sum of squares: 5" in capsys.readouterr().out


# --- #14 part B: E1 (Axolotl sweep as tasks) and E2 (fine-tune, evaluate)


class _PipelineRun:
    """A task run for the pipeline examples. GPU and script steps return
    canned results; the pure-Python steps run here."""

    def __init__(
        self, task: ns.Task, kwargs: dict[str, object], canned: object
    ) -> None:
        self.task = task
        self.kwargs = kwargs
        self.canned = canned

    def result(self) -> object:
        if self.canned is not None:
            return self.canned
        assert self.task.function is not None
        kwargs = {
            key: _resolved_run(value) for key, value in self.kwargs.items()
        }
        return self.task.function(**kwargs)


def _resolved_run(value: object) -> object:
    if isinstance(value, _PipelineRun):
        return value.result()
    if isinstance(value, list):
        return [_resolved_run(item) for item in value]
    return value


def _run_modes(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    script: str,
    mode: str,
) -> list[PrefectFlow]:
    """Run ``main()`` in ``mode``; return the flows it submitted."""
    flows: list[PrefectFlow] = []

    class _FlowRun:
        flow_run_url = "https://prefect.example.com/runs/flow-run/1"

        def __init__(self, value: object) -> None:
            self.value = value

        def result(self) -> object:
            return self.value

    def fake_flow_submit(self: PrefectFlow, **kwargs: object) -> _FlowRun:
        flows.append(self)
        return _FlowRun(self.function(**kwargs))

    monkeypatch.setattr(PrefectFlow, "submit", fake_flow_submit)
    monkeypatch.setattr(
        module, "PREFECT_API_URL", "https://prefect.example.com/api"
    )
    monkeypatch.setattr(sys, "argv", [script, "--mode", mode])
    module.main()
    return flows


@pytest.mark.parametrize("mode", ["local", "prefect-local"])
def test_axolotl_sweep_tasks_trains_evaluates_and_picks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    module = _load_module(EXAMPLES / "tasks" / "axolotl-sweep" / "sweep.py")
    scores = {"lr-2e-4-r8": 12.5, "lr-1e-4-r16": 11.25, "lr-5e-5-r16": 13.0}
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_submit(self: ns.Task, **kwargs: object) -> _PipelineRun:
        calls.append((self.name, kwargs))
        canned: object = None
        if self.name == "axolotl-train":
            name = str(kwargs["name"])
            canned = {
                "name": name,
                "model": f"/ns/tasks/axolotl-train/{name}/files/model",
            }
        elif self.name == "evaluate":
            trained = _resolved_run(kwargs["trained"])
            assert isinstance(trained, dict)
            canned = {**trained, "perplexity": scores[trained["name"]]}
        return _PipelineRun(self, kwargs, canned)

    monkeypatch.setattr(module.ns.Task, "submit", fake_submit)
    flows = _run_modes(monkeypatch, module, "sweep.py", mode)

    names = [name for name, _ in calls]
    assert names == ["axolotl-train"] * 3 + ["evaluate"] * 3 + ["pick-best"]
    configs = [kwargs["config"] for name, kwargs in calls[:3]]
    for config, run in zip(configs, module.SWEEP, strict=True):
        assert isinstance(config, dict)
        assert config["learning_rate"] == run["learning_rate"]
        assert config["lora_alpha"] == 2 * run["lora_r"]
        assert config["base_model"] == "Qwen/Qwen2.5-0.5B"
        assert config["output_dir"] == "/workspace/output"
        assert "name" not in config
    # A GPU with the task's pricing default; the pick on a CPU.
    for task in (module.train, module.evaluate):
        assert task._options["gpu"] == "h100"
        assert "pricing" not in task._options
        assert "preemption_retries" not in task._options
    assert "gpu" not in module.pick._options
    assert module.train.inputs == ("name", "config")
    assert "axolotl train" in str(module.train.command)
    assert "NS_TASK_RUN" not in str(module.train.command)

    out = capsys.readouterr().out
    assert "best: lr-1e-4-r16, perplexity 11.25" in out
    assert "'learning_rate': 0.0001" in out
    assert (
        "adapter: tasks/axolotl-train/lr-1e-4-r16/files/model/"
        " in the task bucket"
    ) in out
    if mode == "prefect-local":
        assert len(flows) == 1 and flows[0].remote_job is False
        assert flows[0].flow_name == "axolotl-sweep"
    else:
        assert flows == []


@pytest.mark.parametrize("mode", ["local", "prefect-local"])
def test_finetune_eval_mixes_cpu_and_gpu_and_hands_off_files(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    folder = EXAMPLES / "tasks" / "finetune-eval"
    # pipeline.py imports the local package lib, as when run from its folder.
    monkeypatch.syspath_prepend(str(folder))
    for name in [name for name in sys.modules if name.split(".")[0] == "lib"]:
        monkeypatch.delitem(sys.modules, name)
    module = _load_module(folder / "pipeline.py")
    data_dir = "/ns/tasks/prepare-data/20261129-100000/files"
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_submit(self: ns.Task, **kwargs: object) -> _PipelineRun:
        calls.append((self.name, kwargs))
        canned: object = None
        if self.name == "prepare-data":
            canned = {
                "train": f"{data_dir}/train.jsonl",
                "train_rows": 2000,
                "heldout": f"{data_dir}/heldout.jsonl",
                "heldout_rows": 200,
            }
        elif self.name == "finetune":
            canned = {
                "model": "/ns/tasks/finetune/20261129-100500/files/model",
            }
        elif self.name == "evaluate":
            trained = _resolved_run(kwargs["trained"])
            assert isinstance(trained, dict)
            canned = {
                **trained,
                "perplexity_base": 31.2,
                "perplexity_tuned": 24.8,
                "samples": [{"prompt": "The game", "text": "The game is"}],
            }
        return _PipelineRun(self, kwargs, canned)

    monkeypatch.setattr(module.ns.Task, "submit", fake_submit)
    flows = _run_modes(monkeypatch, module, "pipeline.py", mode)

    assert [name for name, _ in calls] == [
        "prepare-data",
        "finetune",
        "evaluate",
        "report",
    ]
    # The fine-tune reads the file prepare wrote, through the /ns mount.
    config = calls[1][1]["config"]
    assert isinstance(config, dict)
    assert config["datasets"][0]["path"] == f"{data_dir}/train.jsonl"
    assert config["datasets"][0]["ds_type"] == "json"
    assert calls[2][1]["heldout"] == f"{data_dir}/heldout.jsonl"
    # Different machines per step, and project code sent with local_libs.
    assert "gpu" not in module.prepare._options
    for task in (module.finetune, module.evaluate):
        assert task._options["gpu"] == "h100"
        assert "pricing" not in task._options
        assert "preemption_retries" not in task._options
    assert "NS_TASK_RUN" not in str(module.finetune.command)
    assert "gpu" not in module.report._options
    assert module.prepare.local_libs == ("lib",)
    assert module.evaluate.local_libs == ("lib",)

    out = capsys.readouterr().out
    assert "perplexity: 31.2 before, 24.8 after" in out
    assert "rows: 2000 train, 200 held out" in out
    assert (
        "model: tasks/finetune/20261129-100500/files/model/ in the task bucket"
    ) in out
    if mode == "prefect-local":
        assert len(flows) == 1 and flows[0].flow_name == "finetune-eval"
    else:
        assert flows == []
