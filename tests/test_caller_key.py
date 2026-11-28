"""Caller keys and Task.clone(): one key, one run, one job."""

import hashlib
import json
import threading
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fakes import FakeClock
from test_reattach import SPOT, Nebius
from test_task import BUCKET, IMAGE, FakeBackend, boom, double

import nebius_serverless as ns
from nebius_serverless.core.transport import CreateResult
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import runtime as runner_module
from nebius_serverless.tasks import storage as storage_module
from nebius_serverless.tasks import submit as submit_module
from nebius_serverless.tasks.attempts import attempt_key

KEY = "l24-keyframe"
KEYED = "k-" + hashlib.sha256(KEY.encode()).hexdigest()[:16]


@pytest.fixture(autouse=True)
def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ns.configure(project="project-1", region="eu-north1")
    monkeypatch.setattr(runner_module, "MOUNT", str(tmp_path / "bucket"))
    monkeypatch.setattr(runner_module, "LIBS_DIR", str(tmp_path / "libs"))
    monkeypatch.setattr(run_module, "RESULT_PAUSE", 0.0)
    monkeypatch.setattr(
        submit_module,
        "_now",
        lambda: datetime(2026, 11, 24, 15, 39, 22, tzinfo=timezone.utc),
    )
    clock = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", clock.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", clock.sleep)
    submit_module._stamps.clear()
    yield
    ns.configure()


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: fake)
    return fake


@pytest.fixture
def nebius(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Nebius:
    fake = Nebius(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)
    return fake


def double_edited(x, times=2):
    return x * times + 0


def lookup(key):
    return key.upper()


def test_a_keyed_run_has_a_fixed_run_id(
    backend: FakeBackend, nebius: Nebius
) -> None:
    run = ns.Task(double, image=IMAGE, key=KEY).submit(2)
    assert run.id == f"tasks/double/{KEYED}"
    assert run.name == KEYED
    assert nebius.bodies[0]["metadata"]["name"] == f"double-{KEYED}"  # type: ignore[index]
    record = json.loads(backend.get(BUCKET, f"{run.id}/run.json") or b"")
    assert record["caller_key"] == KEY
    assert record["definition"]["key"] == KEY


def test_the_same_keyed_submit_twice_creates_one_job(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE).clone(key=KEY)
    first = task.submit(2)
    again = task.submit(2)
    assert again.id == first.id
    assert len(nebius.bodies) == 1
    assert first.result() == 4
    assert again.result() == 4
    # A call returns the result too, without a job.
    assert task(2) == 4
    assert len(nebius.bodies) == 1


def test_a_keyed_submit_after_a_restart_returns_the_first_run(
    backend: FakeBackend, nebius: Nebius
) -> None:
    first = ns.Task(double, image=IMAGE, key=KEY).submit(3)
    assert first.result() == 6
    storage_module.forget_buckets()
    # A new process: a new Task object, the same bucket.
    task = ns.Task(double, image=IMAGE, key=KEY)
    again = task.submit(3)
    assert again.id == first.id
    assert again.result() == 6
    assert len(nebius.bodies) == 1


def test_the_same_key_with_other_arguments_is_a_conflict(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE, key=KEY)
    run = task.submit(2)
    with pytest.raises(ns.KeyConflict, match="different arguments") as info:
        task.submit(3)
    assert info.value.diff == ("arguments",)
    assert info.value.resource_id == run.id
    assert "new key" in str(info.value.recovery)
    assert len(nebius.bodies) == 1


def test_the_same_key_with_an_edited_function_is_a_conflict(
    backend: FakeBackend, nebius: Nebius
) -> None:
    ns.Task(double, image=IMAGE, name="double", key=KEY).submit(2)
    edited = ns.Task(double_edited, image=IMAGE, name="double", key=KEY)
    with pytest.raises(ns.KeyConflict, match="definition") as info:
        edited.submit(2)
    assert "source" in info.value.diff
    changed_options = ns.Task(double, image=IMAGE, key=KEY, gpu="h100")
    with pytest.raises(ns.KeyConflict) as info:
        changed_options.submit(2)
    assert info.value.diff == ("options",)
    assert len(nebius.bodies) == 1


class SameKeySameJob(Nebius):
    """Nebius dedupes creates by idempotency key: one key, one job."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        self.by_key: dict[str, CreateResult] = {}
        self._dedupe = threading.Lock()

    def create(
        self, body: Mapping[str, object], idempotency_key: str = ""
    ) -> CreateResult:
        with self._dedupe:
            if idempotency_key in self.by_key:
                self.bodies.append(dict(body))
                self.keys.append(idempotency_key)
                return self.by_key[idempotency_key]
            result = super().create(body, idempotency_key)
            self.by_key[idempotency_key] = result
            return result


class RacingBackend(FakeBackend):
    """Both callers miss run.json: each waits for the other first."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.barrier = threading.Barrier(2, timeout=5)
        self.raced = 0

    def get(self, bucket: object, key: str) -> bytes | None:
        found = super().get(bucket, key)  # type: ignore[arg-type]
        if key.endswith("/run.json") and self.raced < 2:
            self.raced += 1
            self.barrier.wait()
        return found


def test_two_concurrent_keyed_submits_get_one_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    racing = RacingBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: racing)
    fake = SameKeySameJob(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)
    task = ns.Task(double, image=IMAGE, key=KEY)
    runs: list[object] = []

    def call() -> None:
        runs.append(task.submit(4))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(runs) == 2
    # Both sent a create, with the same key and body: Nebius made one job.
    assert len(fake.bodies) == 2
    assert fake.keys[0] == fake.keys[1]
    assert fake.bodies[0] == fake.bodies[1]
    assert {run.job.id for run in runs} == {"aijob-job-1"}  # type: ignore[attr-defined]
    assert [run.result() for run in runs] == [8, 8]  # type: ignore[attr-defined]


def test_a_preempted_keyed_run_is_returned_and_resubmitted_once(
    backend: FakeBackend, nebius: Nebius
) -> None:
    nebius.preempt = {1}
    task = ns.Task(double, image=IMAGE, key=KEY, **SPOT)
    first = task.submit(5)
    again = task.submit(5)
    assert again.id == first.id
    assert len(nebius.bodies) == 1
    assert again.result() == 10
    assert len(nebius.bodies) == 2
    assert [item["reason"] for item in again.attempts] == [
        "first",
        "preempted",
    ]
    assert nebius.keys == [
        attempt_key(BUCKET, first.id, 1),
        attempt_key(BUCKET, first.id, 2),
    ]


def test_a_failed_keyed_run_is_returned_as_it_is(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(boom, image=IMAGE, key=KEY)
    with pytest.raises(ns.TaskFailed, match="bad 1"):
        task(1)
    with pytest.raises(ns.TaskFailed, match="bad 1"):
        task.submit(1).result()
    assert len(nebius.bodies) == 1


def test_a_keyed_run_without_a_job_creates_its_first_attempt(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE, key=KEY)
    nebius.failure = "transport"
    with pytest.raises(ns.Error):
        task.submit(2)
    nebius.failure = None
    run = task.submit(2)
    assert run.id == f"tasks/double/{KEYED}"
    assert run.result() == 4
    assert len(run.attempts) == 1


def test_every_attempt_carries_a_derived_idempotency_key(
    backend: FakeBackend, nebius: Nebius
) -> None:
    run = ns.Task(double, image=IMAGE).submit(1)
    assert nebius.keys == [attempt_key(BUCKET, run.id, 1)]
    assert attempt_key(BUCKET, run.id, 1) != attempt_key(BUCKET, run.id, 2)


def test_clone_returns_a_new_task_and_leaves_the_original(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE, timeout="10m")
    assert task.clone() == task
    assert task.clone() is not task
    big = task.clone(gpu="h100", timeout="2h")
    assert big != task
    assert task._options == {"timeout": "10m"}
    assert big._options == {"timeout": "2h", "gpu": "h100"}
    keyed = task.clone(key=KEY)
    assert keyed.key == KEY and task.key is None
    assert keyed.clone(key=None) == task
    assert task.clone(name="other").name == "other"
    script = ns.Task(command="true", name="s", inputs=["a"], image=IMAGE)
    assert script.clone() == script
    assert script.clone(inputs=["a", "b"]).inputs == ("a", "b")


def test_clone_checks_changes_like_the_constructor() -> None:
    task = ns.Task(double, image=IMAGE)
    with pytest.raises(ns.ValidationError, match="restart_attempts"):
        task.clone(restart_attempts=1)
    with pytest.raises(ns.ValidationError, match="inject_files"):
        task.clone(inject_files=["a:/b"])
    with pytest.raises(ns.ValidationError):
        task.clone(gpus="h100")
    with pytest.raises(ns.ValidationError, match="key"):
        task.clone(key="")
    with pytest.raises(ns.ValidationError, match="key"):
        task.clone(key="x" * 257)


def test_a_parameter_named_key_still_reaches_the_function(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(lookup, image=IMAGE).clone(key=KEY)
    assert task.submit(key="abc").result() == "ABC"


def test_a_dry_run_shows_the_key_and_its_run(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE, key=KEY)
    offline = task.dry_run(2)
    assert offline["key"] == {
        "caller_key": KEY,
        "run_id": f"tasks/double/{KEYED}",
        "exists": None,
    }
    assert task.dry_run(2, server=True)["key"]["exists"] is False
    task.submit(2)
    assert task.dry_run(2, server=True)["key"]["exists"] is True
    with pytest.raises(ns.KeyConflict):
        task.dry_run(3, server=True)


def test_in_a_flow_a_keyed_run_is_kept_in_the_flow_run_folder(
    backend: FakeBackend, nebius: Nebius
) -> None:
    task = ns.Task(double, image=IMAGE, key=KEY)
    folder = "flows/demo/20261124-153922-demo"
    run = submit_module.start_run(task, (2,), folder=folder)
    assert run.id == f"{folder}/double-{KEYED}"
    again = submit_module.start_run(task, (2,), folder=folder)
    assert again.id == run.id
    assert len(nebius.bodies) == 1


def test_the_key_travels_in_the_task_record() -> None:
    task = ns.Task(double, image=IMAGE, key=KEY)
    copy = submit_module.task_from_record(task._definition(IMAGE, None))
    assert copy.key == KEY
