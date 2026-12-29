"""ns.Job(spec) and ns.Endpoint(spec) check the spec they are given."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import FakeEndpointTransport, FakeTransport
from test_task import FakeBackend, RunningTransport, double

import nebius_serverless as ns
from nebius_serverless.core import session as _session
from nebius_serverless.tasks import runtime as runner_module
from nebius_serverless.tasks import storage as storage_module
from nebius_serverless.tasks import submit as submit_module

SECRET = "env-value-not-shown"
TOKEN = "token-value-not-shown"
CUDA = "nvidia/cuda:13.1.1-runtime-ubuntu24.04"


def _job_spec(**changes: object) -> ns.JobSpec:
    fields: dict[str, object] = {
        "command": ["python", "train.py"],
        "image": CUDA,
        "timeout": "2h",
        "env": {"K": SECRET},
    }
    fields.update(changes)
    return ns.JobSpec(**fields)  # type: ignore[arg-type]


def _endpoint_spec(**changes: object) -> ns.EndpointSpec:
    fields: dict[str, object] = {
        "image": "vllm/vllm-openai:v0.19.1",
        "port": 8000,
        "token": TOKEN,
        "env": {"K": SECRET},
    }
    fields.update(changes)
    return ns.EndpointSpec(**fields)  # type: ignore[arg-type]


def _message(error: pytest.ExceptionInfo[ns.ValidationError]) -> str:
    return str(error.value)


def test_a_model_copy_that_skipped_the_checks_is_refused() -> None:
    spec = _job_spec()
    with pytest.raises(ns.ValidationError) as cloned:
        spec.clone(timeout=1)
    bad = spec.model_copy(update={"timeout": 1})
    assert bad.timeout == 1  # Pydantic copies without checking.
    with pytest.raises(ns.ValidationError) as given:
        ns.Job(bad)
    assert _message(given) == _message(cloned)
    assert "between 5 minutes and 168 hours" in _message(given)
    assert SECRET not in _message(given)


def test_a_model_construct_spec_is_refused() -> None:
    bad = ns.JobSpec.model_construct(
        command="rm -rf /", image=CUDA, timeout=1
    )
    with pytest.raises(ns.ValidationError, match="command"):
        ns.Job(bad)


def test_endpoints_refuse_unchecked_specs_too() -> None:
    spec = _endpoint_spec()
    with pytest.raises(ns.ValidationError) as cloned:
        spec.clone(port=0)
    with pytest.raises(ns.ValidationError) as given:
        ns.Endpoint(spec.model_copy(update={"port": 0}))
    assert _message(given) == _message(cloned)
    assert SECRET not in _message(given) and TOKEN not in _message(given)
    bad = ns.EndpointSpec.model_construct(
        image="not an image!", port=8000
    )
    with pytest.raises(ns.ValidationError, match="image"):
        ns.Endpoint(bad)


def test_a_valid_spec_is_kept_as_it_is_and_nothing_is_called() -> None:
    fake = FakeTransport()
    spec = _job_spec()
    job = ns.Job(spec)
    assert job.spec == spec and job.spec is spec
    assert fake.bodies == [] and fake.dry_runs == [] and fake.gets == []
    endpoint_fake = FakeEndpointTransport()
    endpoint_spec = _endpoint_spec()
    endpoint = ns.Endpoint(endpoint_spec)
    assert endpoint.spec == endpoint_spec
    assert endpoint_fake.bodies == []


def test_a_copy_with_raw_values_is_kept_as_the_checks_leave_it() -> None:
    spec = _job_spec()
    copy = spec.model_copy(update={"timeout": "10m"})
    assert copy.timeout == "10m"
    assert ns.Job(copy).spec == spec.clone(timeout="10m")


def test_a_task_run_still_creates_its_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session.configure(project="project-1")
    monkeypatch.setattr(runner_module, "MOUNT", str(tmp_path / "bucket"))
    backend = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: backend)
    transport = RunningTransport(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: transport)
    task = ns.Task(double, image=ns.Image("python:3.12-slim"), gpu="h100")
    assert task(4) == 8


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    _session.configure()
