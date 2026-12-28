"""A task makes a new attempt after a preemption or a lack of capacity,
until its timeout, all attempts together, runs out."""

from collections.abc import Mapping
from pathlib import Path

import pytest
from fakes import FakeClock
from test_task import (  # noqa: F401  (fixtures)
    IMAGE,
    STAMP,
    FakeBackend,
    RunningTransport,
    _setup,
    backend,
    needs_bash,
)

import nebius_serverless as ns
from nebius_serverless.core import session
from nebius_serverless.core.transport import CreateResult
from nebius_serverless.integrations.prefect import artifacts
from nebius_serverless.integrations.prefect.adapter import prefect_task
from nebius_serverless.tasks import attempts as attempts_module
from nebius_serverless.tasks import driver, runtime
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import submit as submit_module
from nebius_serverless.tasks import task as task_module

# The fixtures this module takes from test_task.
FIXTURES = (_setup, backend)

REFUSAL = (
    "Requested resources are currently unavailable.\n"
    "Try again later or choose a different platform or preset"
)


def double(x: int) -> int:
    return x * 2


class Nebius(RunningTransport):
    """Each create's outcome by its number, from 1.

    ``preempt``: not run, ends ``ERROR`` with ``Preempted``.
    ``late-preempt``: runs and writes its result, then ends ``ERROR``
    with ``Preempted``. ``failed-preempt``: not run, ends ``FAILED``
    with ``Preempted``. ``refuse``: not run, ends ``ERROR`` with
    ``NotEnoughResources``. ``fail``: not run, ends ``FAILED``. ``lost``:
    not run, ends ``ERROR`` with no code. ``late-error``: runs, then ends
    ``ERROR`` with no code. Any
    other number runs. ``every`` applies to every create. Each ``get``
    takes a minute on ``clock``.
    """

    def __init__(self, folder: Path, clock: FakeClock) -> None:
        super().__init__(folder)
        self.clock = clock
        self.plan: dict[int, str] = {}
        self.every: str | None = None
        self.started: set[int] = set()
        self.ids: list[str] = []
        self.machine: dict[str, str] = {}

    def create(
        self, body: Mapping[str, object], idempotency_key: str = ""
    ) -> CreateResult:
        kind = self.every or self.plan.get(len(self.bodies) + 1)
        self.run = kind in (None, "late-preempt", "late-error")
        if self.run:
            self.started.add(len(self.bodies) + 1)
        result = super().create(body, idempotency_key)
        ended = {
            "preempt": "ERROR:Preempted",
            "late-preempt": "ERROR:Preempted",
            "failed-preempt": "FAILED:Preempted",
            "refuse": "ERROR:NotEnoughResources",
            "failed-refuse": "FAILED:NotEnoughResources",
            "fail": "FAILED",
            "lost": "ERROR",
            "late-error": "ERROR",
        }.get(kind or "")
        if ended is not None:
            self.ended[str(result.resource_id)] = ended
        self.ids.append(str(result.resource_id))
        return result

    def get(self, job_id: str) -> dict[str, object]:
        self.clock.now += 60
        record = super().get(job_id)
        state, _, code = self.ended.get(job_id, "RUNNING").partition(":")
        status: dict[str, object] = {"state": state}
        if code:
            details = {"code": code}
            if code == "NotEnoughResources":
                details["message"] = REFUSAL
            status["state_details"] = details
        if self.ids.index(job_id) + 1 in self.started:
            status["started_at"] = "2026-11-24T15:40:00Z"
        record["status"] = status
        record["spec"] = dict(self.machine)
        return record


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", fake.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", fake.sleep)
    return fake


@pytest.fixture
def nebius(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> Nebius:
    fake = Nebius(tmp_path / "containers", clock)
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)
    return fake


def _names(nebius: Nebius) -> list[str]:
    return [str(body["metadata"]["name"]) for body in nebius.bodies]  # type: ignore[index]


def _spec(nebius: Nebius, n: int) -> dict[str, object]:
    spec = nebius.bodies[n - 1]["spec"]
    assert isinstance(spec, dict)
    return spec


def _env(nebius: Nebius, n: int) -> dict[str, object]:
    return {
        item["name"]: item["value"]
        for item in _spec(nebius, n)["environment_variables"]  # type: ignore[union-attr]
    }


def test_a_preempted_attempt_is_created_again_with_the_time_left(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "preempt"}
    run = ns.Task(
        double, image=ns.Image(IMAGE), gpu="h100", timeout="2h"
    ).submit(21)
    assert run.result() == 42
    assert _names(nebius) == [f"double-{STAMP}", f"double-{STAMP}-r2"]
    assert [_env(nebius, n)["NS_TASK_ATTEMPT"] for n in (1, 2)] == ["1", "2"]
    assert [a["timeout"] for a in run.attempts] == [7200, 7140]
    assert [(a["reason"], a["state"]) for a in run.attempts] == [
        ("first", "ERROR"),
        ("preempted", "COMPLETED"),
    ]
    assert run.attempts[0]["code"] == "Preempted"
    assert run.job.id == run.attempts[1]["job_id"]
    assert backend.exists(None, f"tasks/double/{STAMP}/result.r2.json")  # type: ignore[arg-type]


def test_a_failed_job_with_code_preempted_is_retried(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "failed-preempt"}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(1)
    assert run.result() == 2
    assert [a["reason"] for a in run.attempts] == ["first", "preempted"]


def test_no_capacity_waits_then_makes_another_attempt(
    backend: FakeBackend, nebius: Nebius, clock: FakeClock
) -> None:
    nebius.plan = {1: "refuse"}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(3)
    assert run.result() == 6
    # One poll of each job, and the pause between them.
    assert clock.now == 60 + attempts_module.CAPACITY_PAUSE + 60
    assert [a["reason"] for a in run.attempts] == ["first", "no-capacity"]
    assert run.attempts[0]["message"] == " ".join(REFUSAL.split())


def test_attempts_stop_when_the_timeout_is_used_up(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.every = "preempt"
    run = ns.Task(
        double, image=ns.Image(IMAGE), gpu="h100", timeout="10m"
    ).submit(1)
    with pytest.raises(ns.TaskFailed) as caught:
        run.result()
    # A minute per attempt; none starts with under 5 minutes left.
    assert len(nebius.bodies) == 6
    timeouts = [a["timeout"] for a in run.attempts]
    assert timeouts == [600, 540, 480, 420, 360, 300]
    message = str(caught.value)
    assert "was preempted" in message
    assert "timeout (10m) is used up after 6 attempts" in message
    assert run.output_uri in caught.value.recovery


def test_no_capacity_until_the_timeout_says_so(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.every = "refuse"
    run = ns.Task(
        double, image=ns.Image(IMAGE), gpu="h100", timeout="10m"
    ).submit(1)
    with pytest.raises(ns.TaskFailed, match="NotEnoughResources"):
        run.result()
    # Two minutes per attempt: a poll and the pause.
    assert len(nebius.bodies) == 3


def test_a_result_left_by_a_preempted_attempt_is_never_returned(
    backend: FakeBackend, nebius: Nebius
) -> None:
    # Attempt 1 writes its result and is then preempted; attempt 2
    # fails before it writes anything.
    nebius.plan = {1: "late-preempt", 2: "fail"}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(5)
    assert backend.exists(None, f"tasks/double/{STAMP}/result.json")  # type: ignore[arg-type]
    with pytest.raises(ns.TaskFailed, match="ended FAILED without a result"):
        run.result()


@needs_bash
def test_a_script_attempt_writes_its_own_outputs(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "late-preempt"}
    task = ns.Task(
        command='outputs[word]="$(echo ${inputs[word]} | tr a-z A-Z)"',
        inputs=["word"],
        name="shout",
        image=ns.Image(IMAGE),
    )
    run = task.submit(word="hi")
    assert run.result() == {"word": "HI"}
    folder = f"tasks/shout/{STAMP}"
    assert backend.exists(None, f"{folder}/outputs.bin")  # type: ignore[arg-type]
    assert backend.exists(None, f"{folder}/outputs.r2.bin")  # type: ignore[arg-type]


@pytest.mark.parametrize("outcome", ["fail", None])
def test_other_endings_are_not_retried(
    backend: FakeBackend, nebius: Nebius, outcome: str | None
) -> None:
    if outcome:
        nebius.plan = {1: outcome}
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(1)
    if outcome:
        with pytest.raises(ns.TaskFailed):
            run.result()
    else:
        assert run.result() == 2
    assert len(nebius.bodies) == 1


def test_the_job_artifact_lists_the_settings_then_every_attempt(
    backend: FakeBackend,
    nebius: Nebius,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        run_module.CONSOLE_ENV, "https://c.test/{project}/{job}"
    )
    nebius.plan = {1: "refuse"}
    nebius.machine = {
        "platform": "gpu-h100-sxm",
        "preset": "1gpu-16vcpu-200gb",
    }
    run = ns.Task(
        double, image=ns.Image(IMAGE), gpu="h100", timeout="2h"
    ).submit(2)
    before = artifacts.job_markdown(run)
    assert before.splitlines()[:3] == [
        "### Details of `double`",
        "",
        f"- Image: `{IMAGE}`",
    ]
    assert "- Job type: `on-demand`" in before
    assert "- Timeout: `2h`" in before
    assert "- Deadline: `2026-11-24 17:39 UTC`" in before
    assert "- Machine given" not in before
    assert before.splitlines()[-1] == (
        f"| 1 | 2026-11-24 15:39:22 | provisioning | [double-{STAMP}]"
        "(https://c.test/project-1/job-1) |"
    )
    assert run.result() == 4
    after = artifacts.job_markdown(run)
    # The machine Nebius gave is right below the one asked for.
    assert (
        "- Machine: `gpu h100`\n"
        "- Machine given: `gpu-h100-sxm / 1gpu-16vcpu-200gb`\n"
    ) in after
    settings = after.split("####")[0].splitlines()[2:]
    assert all(
        line.endswith("`") and ": `" in line for line in settings if line
    )
    assert after.splitlines()[-2:] == [
        f"| 1 | 2026-11-24 15:39:22 | no capacity | [double-{STAMP}]"
        "(https://c.test/project-1/job-1) |",
        f"| 2 | 2026-11-24 15:39:22 | completed | [double-{STAMP}-r2]"
        "(https://c.test/project-1/job-2) |",
    ]


def test_watchers_hear_each_end_and_each_new_attempt(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "preempt"}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(2)
    seen: list[list[tuple[object, object]]] = []
    driver.watch_attempts(
        run, lambda: seen.append([(a["n"], a["state"]) for a in run.attempts])
    )
    assert run.result() == 4
    assert seen == [
        [(1, "ERROR")],
        [(1, "ERROR"), (2, None)],
        [(1, "ERROR"), (2, "COMPLETED")],
    ]


def test_a_failing_watcher_does_not_fail_the_run(
    backend: FakeBackend, nebius: Nebius
) -> None:
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(2)

    def boom() -> None:
        raise RuntimeError("watcher")

    driver.watch_attempts(run, boom)
    assert run.result() == 4


def test_a_prefect_task_run_rewrites_its_job_artifact_per_attempt(
    backend: FakeBackend, nebius: Nebius
) -> None:
    pytest.importorskip("prefect")
    from prefect import flow
    from prefect.client.orchestration import get_client
    from prefect.testing.utilities import prefect_test_harness

    nebius.plan = {1: "refuse"}
    doubled = prefect_task(ns.Task(double, image=ns.Image(IMAGE), gpu="h100"))

    @flow
    def pipeline() -> int:
        return doubled(3)

    with prefect_test_harness():
        assert pipeline() == 6
        with get_client(sync_client=True) as client:
            found = [
                item
                for item in client.read_artifacts()
                if item.key == artifacts.JOB_ARTIFACT
            ]
    assert len(found) == 1
    data = str(found[0].data)
    assert "| 1 | 2026-11-24 15:39:22 | no capacity |" in data
    assert "| 2 | 2026-11-24 15:39:22 | completed |" in data


def test_a_failed_job_with_not_enough_resources_is_retried(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "failed-refuse"}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(4)
    assert run.result() == 8
    assert [a["reason"] for a in run.attempts] == ["first", "no-capacity"]


@pytest.mark.parametrize(
    ("state", "code", "reason"),
    [
        ("ERROR", "Preempted", "preempted"),
        ("FAILED", "Preempted", "preempted"),
        ("ERROR", "NotEnoughResources", "no-capacity"),
        ("FAILED", "notenoughresources", "no-capacity"),
        ("ERROR", "ContainerFailed", None),
        ("FAILED", None, None),
        ("COMPLETED", "Preempted", None),
        ("CANCELLED", "NotEnoughResources", None),
        (None, None, None),
    ],
)
def test_one_rule_decides_a_new_attempt_and_the_artifact_label(
    state: str | None, code: str | None, reason: str | None
) -> None:
    assert attempts_module.end_reason(state, code) == reason
    record = {"status": {"state": state, "state_details": {"code": code}}}
    assert attempts_module.retry_reason(record) == reason  # type: ignore[arg-type]
    label = artifacts.state({"state": state, "code": code})
    if reason is not None:
        assert label == reason.replace("-", " ")
    else:
        assert label not in ("preempted", "no capacity")


def test_every_attempt_gets_the_bucket_paths_in_its_job_spec(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "preempt"}
    run = ns.Task(
        double, image=ns.Image(IMAGE), gpu="h100", timeout="2h"
    ).submit(21)
    run.result()
    for n in (1, 2):
        env = _env(nebius, n)
        assert env["NS_TASK_MOUNT"] == runtime.MOUNT
        # One folder for the run, shared by its attempts.
        assert env["NS_OUTPUT_DIR"] == run.output_path
        assert "NS_TASK_FOLDER" not in env  # no pipeline


def test_a_task_in_a_pipeline_gets_the_pipeline_runs_folder(
    backend: FakeBackend, nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NS_TASK_FOLDER", "flows/demo/20261222-0900-demo")
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(21)
    run.result()
    env = _env(nebius, 1)
    assert env["NS_TASK_FOLDER"] == "flows/demo/20261222-0900-demo"
    assert env["NS_OUTPUT_DIR"] == (
        f"{runtime.MOUNT}/flows/demo/20261222-0900-demo/double-{STAMP}/files"
    )
    assert env["NS_OUTPUT_DIR"] == run.output_path


def test_a_job_ended_in_error_before_it_started_gets_another_attempt(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "lost"}  # ERROR, no code, never started
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(21)
    assert run.result() == 42
    assert [a["reason"] for a in run.attempts] == ["first", "not-started"]


def test_an_error_before_start_is_tried_again_a_few_times_only(
    backend: FakeBackend, nebius: Nebius, capsys: pytest.CaptureFixture[str]
) -> None:
    nebius.every = "lost"
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(21)
    with pytest.raises(ns.TaskFailed) as caught:
        run.result()
    limit = attempts_module.NOT_STARTED_RETRIES
    assert len(nebius.bodies) == 1 + limit == 5
    assert f"{limit + 1} times" in str(caught.value)
    assert "before it started" in str(caught.value)
    # Not what happened: Nebius did not say it had no capacity.
    said = capsys.readouterr().err + str(caught.value)
    assert "NotEnoughResources" not in said


def test_the_limit_counts_only_errors_before_start(
    backend: FakeBackend, nebius: Nebius
) -> None:
    limit = attempts_module.NOT_STARTED_RETRIES
    nebius.plan = {n: "preempt" for n in range(1, 9)}
    nebius.plan |= {n: "lost" for n in range(9, 9 + limit)}
    run = ns.Task(double, image=ns.Image(IMAGE), gpu="h100").submit(21)
    assert run.result() == 42
    assert len(nebius.bodies) == 9 + limit


def test_errors_before_start_until_the_timeout_say_so(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.every = "lost"
    run = ns.Task(double, image=ns.Image(IMAGE), timeout="8m").submit(1)
    with pytest.raises(ns.TaskFailed, match="before it started") as caught:
        run.result()
    assert "timeout (8m) is used up after 2 attempts" in str(caught.value)


def test_an_error_after_the_job_started_is_not_retried(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.plan = {1: "late-error"}  # it ran: maybe the code failed
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(21)
    with pytest.raises(ns.TaskFailed):
        run.result()
    assert len(nebius.bodies) == 1


def test_a_reused_task_builds_in_the_project_in_use(
    backend: FakeBackend, nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str | None] = []

    def build(image: object, progress: object) -> str:
        built.append(session.settings().project)
        return f"registry/{built[-1]}/app:1"

    monkeypatch.setattr(task_module, "build_image", build)
    image = ns.Image(dockerfile_string="FROM python:3.12-slim\n")
    task = ns.Task(double, image=image)
    for project in ("project-a", "project-a", "project-b"):
        session.configure(project=project)  # as ns.login does
        task.submit(1)
    assert [_spec(nebius, n)["image"] for n in (1, 2, 3)] == [
        "registry/project-a/app:1",
        "registry/project-a/app:1",
        "registry/project-b/app:1",
    ]
    assert built == ["project-a", "project-b"]  # once per project


def test_a_reused_flow_builds_in_the_project_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def build(image: object, progress: object) -> str:
        return f"registry/{session.settings().project}/app:1"

    monkeypatch.setattr(submit_module, "build_image", build)
    image = ns.Image(dockerfile_string="FROM python:3.12-slim\n")

    def pipeline() -> None:
        pass

    flow = driver.Driver(
        pipeline,
        name="demo",
        run_name="demo",
        image=image,
        job_options={},
        operation="flow",
    )
    used = []
    for project in ("project-a", "project-b"):
        session.configure(project=project)
        used.append(flow._image(None))  # type: ignore[arg-type]
    assert used == ["registry/project-a/app:1", "registry/project-b/app:1"]
