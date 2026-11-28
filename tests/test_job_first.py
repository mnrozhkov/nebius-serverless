"""``ns.Job`` and ``ns.Endpoint`` take ``command`` by name only.

The first unnamed value can only be a spec: ``ns.Job(spec)``. A command
passed unnamed, as a list, a tuple or a string, raises ``ValidationError``
before any Nebius call.
"""

from typing import Any

import pytest

import nebius_serverless as ns

CUDA = "nvidia/cuda:13.1.1-runtime-ubuntu24.04"
VLLM = "vllm/vllm-openai:v0.19.1"
JOB: dict[str, Any] = {"image": CUDA, "gpu": "h100", "timeout": "10m"}
ENDPOINT: dict[str, Any] = {"image": VLLM, "gpu": "h100", "port": 8000}


def test_a_job_built_by_name_equals_the_spec() -> None:
    job = ns.Job(command=["nvidia-smi"], **JOB)
    assert job.spec == ns.JobSpec(command=["nvidia-smi"], **JOB)
    assert job.id is None


UNNAMED = "Pass the command by name"


@pytest.mark.parametrize(
    "command", [["nvidia-smi"], ("nvidia-smi",), "nvidia-smi"]
)
def test_an_unnamed_job_command_is_refused(command: Any) -> None:
    with pytest.raises(ns.ValidationError, match=UNNAMED) as caught:
        ns.Job(command, **JOB)
    assert caught.value.recovery is not None
    assert "ns.Job(spec)" in caught.value.recovery


def test_a_job_from_a_spec_still_works() -> None:
    spec = ns.JobSpec(command=["nvidia-smi"], **JOB)
    assert ns.Job(spec).spec == spec
    with pytest.raises(ns.ValidationError, match="not both"):
        ns.Job(spec, gpu="h100")  # type: ignore[call-overload]


def test_a_job_without_a_command_names_it() -> None:
    with pytest.raises(TypeError, match="command"):
        ns.Job(**JOB)  # type: ignore[call-overload]


def test_an_endpoint_built_by_name_equals_the_spec() -> None:
    command = ["vllm", "serve", "Qwen/Qwen3-0.6B"]
    endpoint = ns.Endpoint(command=command, **ENDPOINT)
    assert endpoint.spec == ns.EndpointSpec(command=command, **ENDPOINT)
    # Without a command, the image's entrypoint runs, as before.
    assert ns.Endpoint(**ENDPOINT).spec.command is None


@pytest.mark.parametrize("command", [["vllm"], ("vllm",), "vllm"])
def test_an_unnamed_endpoint_command_is_refused(command: Any) -> None:
    with pytest.raises(ns.ValidationError, match=UNNAMED) as caught:
        ns.Endpoint(command, **ENDPOINT)
    assert caught.value.recovery is not None
    assert "ns.Endpoint(spec)" in caught.value.recovery


def test_an_endpoint_from_a_spec_still_works() -> None:
    spec = ns.EndpointSpec(**ENDPOINT)
    assert ns.Endpoint(spec).spec == spec
    with pytest.raises(ns.ValidationError, match="not both"):
        ns.Endpoint(spec, port=9000)  # type: ignore[call-overload]
