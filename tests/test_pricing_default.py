"""Spot is the default on a GPU machine, on-demand on a CPU machine.

``pricing`` stays ``None`` on the spec when it is not given. The dry run,
the create request and ``to_cli()`` use the pricing the machine gets, so
``clone()`` from a GPU spec to a CPU spec works, and a YAML document
without ``pricing:`` reads back the same spec.
"""

from pathlib import Path
from typing import Any

import pytest
from fakes import FakeTransport

import nebius_serverless as ns
from nebius_serverless.jobs.job import resubmit_budget

CUDA = "nvidia/cuda:13.1.1-runtime-ubuntu24.04"
VLLM = "vllm/vllm-openai:v0.19.1"
WHERE: dict[str, Any] = {"region": "eu-north1", "project": "project-1"}


def _job(**fields: Any) -> ns.JobSpec:
    return ns.JobSpec(
        **{"command": ["nvidia-smi"], "image": CUDA, "timeout": "1h", **fields}
    )


def _pricing(spec: ns.JobSpec | ns.EndpointSpec) -> object:
    if isinstance(spec, ns.JobSpec):
        described = ns.Job(spec).dry_run(**WHERE)
    else:
        described = ns.Endpoint(spec).dry_run(**WHERE)
    assert isinstance(described, dict)
    return described["pricing"]


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ({"gpu": "h100"}, "spot"),
        ({"platform": "gpu-h100-sxm"}, "spot"),
        ({}, "on-demand"),
        ({"cpu": "amd:16"}, "on-demand"),
        ({"platform": "cpu-d3"}, "on-demand"),
    ],
)
def test_the_default_follows_the_machine(
    machine: dict[str, str], expected: str
) -> None:
    spec = _job(**machine)
    assert spec.pricing is None
    assert _pricing(spec) == expected


def test_an_endpoint_on_a_gpu_is_spot_by_default() -> None:
    gpu = ns.EndpointSpec(image=VLLM, port=8000, gpu="h100")
    assert gpu.pricing is None
    assert _pricing(gpu) == "spot"
    assert _pricing(ns.EndpointSpec(image=VLLM, port=8000)) == "on-demand"


def test_an_explicit_choice_is_kept() -> None:
    assert _pricing(_job(gpu="h100", pricing="on-demand")) == "on-demand"
    assert _pricing(_job(gpu="h100", pricing="spot")) == "spot"
    with pytest.raises(ns.UnsupportedFeature, match="not supported on CPU"):
        _job(cpu="amd:16", pricing="spot")


def test_clone_from_a_gpu_spec_to_a_cpu_spec_works() -> None:
    gpu = _job(gpu="h100")
    cpu = gpu.clone(gpu=None, cpu="amd:16")
    assert cpu.pricing is None
    assert _pricing(cpu) == "on-demand"
    assert gpu.clone() == gpu


def test_yaml_without_pricing_reads_back_the_same_spec(tmp_path: Path) -> None:
    spec = _job(gpu="h100")
    text = spec.to_yaml()
    assert "pricing" not in text
    path = tmp_path / "job.yaml"
    path.write_text(text)
    assert ns.JobSpec.from_yaml(path) == spec


def test_the_create_request_and_the_cli_use_the_machine_pricing() -> None:
    fake = FakeTransport()
    ns.Job(_job(gpu="h100")).create(transport=fake, quiet=True, **WHERE)
    ns.Job(_job()).create(transport=fake, quiet=True, **WHERE)
    gpu, cpu = (body["spec"] for body in fake.bodies)
    assert isinstance(gpu, dict) and isinstance(cpu, dict)
    assert gpu["preemptible"] is True and gpu["follows_spot_price"] is True
    assert "preemptible" not in cpu
    assert "--preemptible" in ns.Job(_job(gpu="h100")).to_cli()
    assert "--preemptible" not in ns.Job(_job()).to_cli()


def test_spot_only_options_follow_the_default() -> None:
    assert _job(gpu="h100", preemption_retries=2).preemption_retries == 2
    assert _job(gpu="h100", spot_policy="pricingpolicy-1").spot_policy
    with pytest.raises(ns.ValidationError, match="needs spot pricing"):
        _job(preemption_retries=2)
    with pytest.raises(ns.ValidationError, match="requires pricing='spot'"):
        _job(spot_policy="pricingpolicy-1")


def test_a_gpu_job_gets_its_preemption_retries_by_default() -> None:
    fake = FakeTransport()
    job = ns.Job(_job(gpu="h100", preemption_retries=2)).create(
        transport=fake, quiet=True, **WHERE
    )
    assert job._budget == 2
    assert resubmit_budget("on-demand", 0, None) == 0


def test_a_task_sets_preemption_retries_only_with_spot() -> None:
    """A task runs on-demand unless it asks for spot, on a GPU too."""

    def work() -> int:
        return 1

    ns.Task(
        work,
        image="python:3.12",
        gpu="h100",
        pricing="spot",
        preemption_retries=2,
    )
    for options in ({"gpu": "h100"}, {}):
        with pytest.raises(ns.ValidationError, match="needs spot pricing"):
            ns.Task(work, image="python:3.12", preemption_retries=2, **options)
