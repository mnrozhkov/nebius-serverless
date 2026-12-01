"""A job Nebius could not schedule is created again while wait() watches."""

from pathlib import Path

import pytest
from fakes import FakeClock, FakeTransport

import nebius_serverless as ns
from nebius_serverless.jobs.job import (
    CAPACITY_PAUSE,
    NOT_ENOUGH_RESOURCES_CODE,
    PREEMPTED_CODE,
)

WHERE = {"region": "eu-north1", "project": "project-test-0001"}
REFUSED = f"ERROR:{NOT_ENOUGH_RESOURCES_CODE}"
PREEMPTED = f"ERROR:{PREEMPTED_CODE}"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", fake.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", fake.sleep)
    return fake


def _spec(**fields: object) -> ns.JobSpec:
    return ns.JobSpec(
        command=["python", "train.py"],
        image="pytorch/pytorch:2.6.0-cuda12.6-cudnn9-runtime",
        gpu="h100",
        timeout="2h",
        name="train",
        **fields,  # type: ignore[arg-type]
    )


def _create(fake: FakeTransport, **fields: object) -> ns.Job:
    return ns.Job(_spec(**fields)).create(transport=fake, quiet=True, **WHERE)


def _names(fake: FakeTransport) -> list[str]:
    return [str(body["metadata"]["name"]) for body in fake.bodies]  # type: ignore[index]


@pytest.mark.parametrize("pricing", ["on-demand", "spot"])
def test_an_unscheduled_job_is_resubmitted_after_a_pause(
    pricing: str, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeTransport()
    fake.states = [REFUSED, "RUNNING", "COMPLETED"]
    job = _create(fake, pricing=pricing, capacity_retries=2)
    before = clock.now
    record = job.wait()
    assert record["status"]["state"] == "COMPLETED"
    assert job.attempts == ["job-1", "job-2"]
    assert (job.id, job.name) == ("job-2", "train-r2")
    assert (job.capacity_refusals, job.preemptions) == (1, 0)
    assert _names(fake) == ["train", "train-r2"]
    assert fake.keys[0] != fake.keys[1]
    assert clock.now - before >= CAPACITY_PAUSE
    err = capsys.readouterr().err
    assert (
        "job-1 not enough resources to schedule it; resubmitting (1/2)" in err
    )


def test_without_capacity_retries_it_is_returned_as_data(
    clock: FakeClock,
) -> None:
    fake = FakeTransport()
    fake.states = [REFUSED]
    job = _create(fake, pricing="spot", preemption_retries=3)
    assert job.wait(quiet=True)["status"]["state"] == "ERROR"
    assert len(fake.bodies) == 1


def test_the_capacity_budget_is_enforced(clock: FakeClock) -> None:
    fake = FakeTransport()
    fake.states = [REFUSED]  # no attempt is ever scheduled
    job = _create(fake, pricing="on-demand", capacity_retries=3)
    assert job.wait(quiet=True)["status"]["state"] == "ERROR"
    assert job.capacity_refusals == 3
    assert _names(fake) == ["train", "train-r2", "train-r3", "train-r4"]


def test_the_two_budgets_are_separate(clock: FakeClock) -> None:
    fake = FakeTransport()
    fake.states = [REFUSED, PREEMPTED, REFUSED, "COMPLETED"]
    job = _create(
        fake, pricing="spot", preemption_retries=1, capacity_retries=2
    )
    assert job.wait(quiet=True)["status"]["state"] == "COMPLETED"
    assert (job.capacity_refusals, job.preemptions) == (2, 1)
    assert len(fake.bodies) == 4


def test_a_second_preemption_is_not_paid_for_by_the_capacity_budget(
    clock: FakeClock,
) -> None:
    fake = FakeTransport()
    fake.states = [PREEMPTED, PREEMPTED, "COMPLETED"]
    job = _create(
        fake, pricing="spot", preemption_retries=1, capacity_retries=5
    )
    record = job.wait(quiet=True)
    assert record["status"]["state_details"]["code"] == PREEMPTED_CODE
    assert len(fake.bodies) == 2


def test_the_pause_stays_within_the_local_deadline(clock: FakeClock) -> None:
    fake = FakeTransport()
    fake.states = [REFUSED, "RUNNING"]
    job = _create(fake, pricing="on-demand", capacity_retries=1)
    with pytest.raises(ns.WaitTimeout):
        job.wait(timeout=30, quiet=True)
    assert clock.now <= 30 + 10  # at most one poll past the deadline
    assert len(fake.bodies) == 2


@pytest.mark.parametrize("value", [-1, True, 1.5, "2"])
def test_capacity_retries_must_be_a_count(value: object) -> None:
    with pytest.raises(ns.ValidationError, match="capacity_retries"):
        _spec(capacity_retries=value)


def test_capacity_retries_round_trips_through_yaml(tmp_path: Path) -> None:
    spec = _spec(pricing="on-demand", capacity_retries=4)
    path = tmp_path / "job.yaml"
    path.write_text(spec.to_yaml())
    assert ns.JobSpec.from_yaml(path).capacity_retries == 4


def test_a_task_refuses_capacity_retries() -> None:
    # A task makes a new attempt after every lack of capacity until its
    # timeout; a retry count is for a plain job.
    def work() -> None:
        pass

    with pytest.raises(ns.ValidationError, match="capacity_retries"):
        ns.Task(
            work,
            image="python:3.12",
            gpu="h100",
            pricing="on-demand",
            capacity_retries=2,
        )
