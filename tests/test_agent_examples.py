"""E4a and E4b: the agent examples' GPU tools, with fakes only.

Each example folder stands alone with its own tools.py and agent.py, so
each is imported from its folder in turn. tools.py needs no agent
framework. The agent wiring is tested only when pydantic_ai is
installed: it is in each example's requirements.txt, not in this
package's dependencies.
"""

import base64
import importlib
import json
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fakes import FakeClock, FakeEndpointTransport
from test_task import FakeBackend, RunningTransport

import nebius_serverless as ns
from nebius_serverless.core import session as _session
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import runtime as runner_module
from nebius_serverless.tasks import storage as storage_module
from nebius_serverless.tasks import submit as submit_module

AGENTS = Path(__file__).resolve().parents[1] / "examples" / "agents"
ENDPOINTS_AGENT = AGENTS / "endpoints-image-agent"
TASKS_AGENT = AGENTS / "tasks-image-agent"
PROMPTS = ["a red lamp", "a blue lamp"]


def fake_generate(prompts, preview_px=512):
    """generate_images without a GPU: previews are short text."""
    import base64

    return {
        "images": [f"image-{i}.png" for i in range(len(prompts))],
        "load_s": 1.0,
        "latency_s": [0.1 for _ in prompts],
        "previews": [
            base64.b64encode(f"jpeg-{i}".encode()).decode()
            for i in range(len(prompts))
        ],
    }


def _load(folder: Path, name: str) -> ModuleType:
    for module in ("tools", "agent"):
        sys.modules.pop(module, None)
    sys.path.insert(0, str(folder))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(folder))


@pytest.fixture
def example() -> Iterator[None]:
    yield
    for module in ("tools", "agent"):
        sys.modules.pop(module, None)


@pytest.fixture(autouse=True)
def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _session.configure(project="project-1")
    clock = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", clock.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", clock.sleep)
    monkeypatch.chdir(tmp_path)
    yield
    _session.configure()


# --- E4a: an endpoint the agent starts and stops ---------------------------


class _Answer:
    status = 200

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, *args: object) -> None:
        return None


@pytest.fixture
def endpoint_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, example: None
) -> tuple[Any, FakeEndpointTransport, list[tuple[str, dict, str]]]:
    tools = _load(ENDPOINTS_AGENT, "tools")
    fake = FakeEndpointTransport()
    posts: list[tuple[str, dict, str]] = []

    def post_json(url: str, body: dict, token: str) -> object:
        posts.append((url, body, token))
        png = base64.b64encode(b"png-bytes").decode()
        return {"data": [{"b64_json": png}]}

    def probe(request: object, timeout: float) -> object:
        return _Answer()

    monkeypatch.setattr(tools, "post_json", post_json)
    monkeypatch.setattr("nebius_serverless.endpoints.endpoint.open_url", probe)
    return tools.EndpointTools(tmp_path / "out", transport=fake), fake, posts


def test_e4a_serves_sana_on_an_h100_with_a_token(example: None) -> None:
    tools = _load(ENDPOINTS_AGENT, "tools")
    spec = tools.MODELS["sana"].spec
    assert spec.image == tools.SANA_IMAGE
    assert (spec.gpu, spec.port, spec.disk) == ("h100", 8000, "500Gi")
    assert spec.pricing == "on-demand"
    assert "pydantic_ai" not in (ENDPOINTS_AGENT / "tools.py").read_text()


def test_e4a_start_twice_creates_one_endpoint_and_cleanup_deletes_it(
    endpoint_tools: tuple[Any, FakeEndpointTransport, list[Any]],
) -> None:
    tools, fake, posts = endpoint_tools
    assert tools.start_endpoint("sana") == "The sana endpoint is ready."
    assert tools.start_endpoint("sana") == "The sana endpoint is ready."
    assert len(fake.bodies) == 1
    metadata = fake.bodies[0]["metadata"]
    assert isinstance(metadata, dict)
    assert str(metadata["name"]).startswith("agent-sana-")
    path = Path(tools.generate_image("a desk lamp at dusk"))
    assert path.read_bytes() == b"png-bytes"
    url, body, token = posts[0]
    assert url == "https://ep.example.nebius.cloud/v1/images/generations"
    assert body["prompt"] == "a desk lamp at dusk"
    assert token == tools.endpoints["sana"].token and token
    assert "stopped" in tools.stop_endpoint("sana")
    assert fake.stops == ["endpoint-1"]
    assert tools.cleanup() == ["endpoint-1"]
    assert fake.deletes == ["endpoint-1"]


def test_e4a_a_stopped_endpoint_starts_again_and_generate_needs_it(
    endpoint_tools: tuple[Any, FakeEndpointTransport, list[Any]],
) -> None:
    tools, fake, _posts = endpoint_tools
    module = sys.modules["tools"]
    with pytest.raises(module.ToolError, match="start_endpoint"):
        tools.generate_image("x")
    with pytest.raises(module.ToolError, match="Unknown model"):
        tools.start_endpoint("flux")
    tools.start_endpoint("sana")
    tools.stop_endpoint("sana")
    with pytest.raises(module.ToolError, match="isn't running"):
        tools.generate_image("x")
    tools.start_endpoint("sana")
    assert fake.starts == ["endpoint-1"]
    assert len(fake.bodies) == 1
    tools.cleanup()
    assert fake.deletes == ["endpoint-1"]


def test_e4a_an_endpoint_that_fails_raises_and_is_still_cleaned_up(
    endpoint_tools: tuple[Any, FakeEndpointTransport, list[Any]],
) -> None:
    tools, fake, _posts = endpoint_tools
    fake.states = ["ERROR"]
    with pytest.raises(RuntimeError, match="ERROR"):
        tools.start_endpoint("sana")
    assert tools.cleanup() == ["endpoint-1"]


# --- E4b: keyframe options in one task --------------------------------------


@pytest.fixture
def task_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, example: None
) -> tuple[Any, RunningTransport]:
    monkeypatch.setattr(runner_module, "MOUNT", str(tmp_path / "bucket"))
    monkeypatch.setattr(run_module, "RESULT_PAUSE", 0.0)
    monkeypatch.setattr(
        submit_module,
        "_now",
        lambda: datetime(2026, 11, 24, 15, 39, 22, tzinfo=timezone.utc),
    )
    submit_module._stamps.clear()
    backend = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: backend)
    transport = RunningTransport(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: transport)
    tools = _load(TASKS_AGENT, "tools")
    # The example's task options, with a function that needs no GPU.
    task = ns.Task(
        fake_generate,
        image=ns.Image("python:3.12"),
        name=tools.GENERATE.name,
        **tools.GENERATE._options,
    )
    return tools.TaskTools(task, out_dir=tmp_path / "out"), transport


def test_e4b_runs_sana_on_an_h100_with_the_task_default(example: None) -> None:
    tools = _load(TASKS_AGENT, "tools")
    task = tools.GENERATE
    assert task.image == tools.WORKER_IMAGE
    assert task._options["gpu"] == "h100"
    assert "pricing" not in task._options
    assert "preemption_retries" not in task._options
    assert "pydantic_ai" not in (TASKS_AGENT / "tools.py").read_text()


def test_e4b_one_list_of_prompts_makes_one_job_and_a_retry_no_second(
    task_tools: tuple[Any, RunningTransport],
) -> None:
    tools, transport = task_tools
    paths = tools.generate_keyframe_options(PROMPTS)
    previews = [Path(path).read_bytes() for path in paths]
    assert previews == [b"jpeg-0", b"jpeg-1"]
    assert len(transport.bodies) == 1
    # A forced retry of the same tool call returns the same run.
    again = tools.generate_keyframe_options(PROMPTS)
    assert again == paths
    assert len(transport.bodies) == 1
    assert len(tools.runs) == 1
    assert tools.cancel_unfinished() == []


def test_e4b_a_bad_call_is_refused_before_any_job(
    task_tools: tuple[Any, RunningTransport],
) -> None:
    tools, transport = task_tools
    module = sys.modules["tools"]
    with pytest.raises(module.ToolError, match="between 1 and 4"):
        tools.generate_keyframe_options(["a"] * 5)
    with pytest.raises(module.ToolError, match="between 1 and 4"):
        tools.generate_keyframe_options([])
    with pytest.raises(module.ToolError, match="must be a string"):
        tools.generate_keyframe_options([{1, 2}])
    assert transport.bodies == []


def test_e4b_an_interrupted_run_cancels_its_job(
    task_tools: tuple[Any, RunningTransport],
) -> None:
    tools, transport = task_tools
    transport.run = False
    key, run = tools.start(PROMPTS)
    assert tools.cancel_unfinished() == [key]
    assert transport.cancels == [run.job.id]


# --- The agents, when pydantic_ai is installed ------------------------------


def _scripted(calls: list[tuple[str, dict[str, object]] | str]) -> Any:
    """A FunctionModel that makes these tool calls, one per turn.

    ``"<view last>"`` views the first path the previous tool returned,
    ``("raise", {})`` fails the model call, and any other ``str`` is the
    final answer. The agents stream (they print tool calls), so the
    model answers as a stream too.
    """
    from pydantic_ai.messages import (
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    def step_for(messages: list[Any]) -> tuple[str, dict[str, object]] | str:
        turn = sum(isinstance(item, ModelResponse) for item in messages)
        step = calls[turn]
        if step == "<view last>":
            returned = [
                part.content
                for part in messages[-1].parts
                if isinstance(part, ToolReturnPart)
            ][-1]
            path = returned[0] if isinstance(returned, list) else returned
            step = ("view_image", {"path": path})
        if isinstance(step, tuple) and step[0] == "raise":
            raise RuntimeError("interrupted")
        return step

    def reply(messages: list[Any], info: Any) -> Any:
        step = step_for(messages)
        if isinstance(step, str):
            return ModelResponse(parts=[TextPart(step)])
        name, args = step
        return ModelResponse(parts=[ToolCallPart(name, json.dumps(args))])

    async def stream(messages: list[Any], info: Any) -> Any:
        step = step_for(messages)
        if isinstance(step, str):
            yield step
            return
        name, args = step
        call = DeltaToolCall(
            name=name,
            json_args=json.dumps(args),
            tool_call_id=f"call-{len(messages)}",
        )
        yield {0: call}

    return FunctionModel(reply, stream_function=stream)


def test_e4a_agent_calls_start_generate_view_stop_and_cleans_up(
    endpoint_tools: tuple[Any, FakeEndpointTransport, list[Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("pydantic_ai")
    import asyncio

    tools, fake, _posts = endpoint_tools
    agent_module = _load(ENDPOINTS_AGENT, "agent")
    model = _scripted(
        [
            ("start_endpoint", {"model": "sana"}),
            ("generate_image", {"prompt": "a lamp"}),
            "<view last>",
            ("stop_endpoint", {"model": "sana"}),
            "done",
        ]
    )
    agent = agent_module.build_agent(tools, model=model)
    result = asyncio.run(agent_module.run_agent(agent, tools, "a lamp"))
    assert result.output == "done"
    out = capsys.readouterr().out
    order = [
        line.split(": ", 1)[1].split("(", 1)[0]
        for line in out.splitlines()
        if line.startswith("TOOL CALL")
    ]
    assert order == [
        "start_endpoint",
        "generate_image",
        "view_image",
        "stop_endpoint",
    ]
    assert len(fake.bodies) == 1
    assert fake.deletes == ["endpoint-1"]


def test_e4a_an_interrupted_agent_run_leaves_no_endpoint(
    endpoint_tools: tuple[Any, FakeEndpointTransport, list[Any]],
) -> None:
    pytest.importorskip("pydantic_ai")
    import asyncio

    tools, fake, _posts = endpoint_tools
    agent_module = _load(ENDPOINTS_AGENT, "agent")
    model = _scripted([("start_endpoint", {"model": "sana"}), ("raise", {})])
    agent = agent_module.build_agent(tools, model=model)
    with pytest.raises(RuntimeError, match="interrupted"):
        asyncio.run(agent_module.run_agent(agent, tools, "a lamp"))
    assert fake.deletes == ["endpoint-1"]
    assert tools.created == []


def test_e4b_agent_views_the_previews(
    task_tools: tuple[Any, RunningTransport],
) -> None:
    pytest.importorskip("pydantic_ai")
    import asyncio

    tools, transport = task_tools
    agent_module = _load(TASKS_AGENT, "agent")
    model = _scripted(
        [
            ("generate_keyframe_options", {"prompts": PROMPTS}),
            "<view last>",
            "picked",
        ]
    )
    agent = agent_module.build_agent(tools, model=model)
    result = asyncio.run(agent_module.run_agent(agent, tools, "a lamp"))
    assert result.output == "picked"
    assert len(transport.bodies) == 1


def test_e4b_an_interrupted_agent_run_cancels_unfinished_runs(
    task_tools: tuple[Any, RunningTransport],
) -> None:
    pytest.importorskip("pydantic_ai")
    import asyncio

    tools, transport = task_tools
    agent_module = _load(TASKS_AGENT, "agent")
    transport.run = False
    tools.start(PROMPTS)
    model = _scripted([("raise", {})])
    agent = agent_module.build_agent(tools, model=model)
    with pytest.raises(RuntimeError, match="interrupted"):
        asyncio.run(agent_module.run_agent(agent, tools, "a lamp"))
    assert transport.cancels == ["job-1"]


def test_view_image_sends_the_image_to_the_model(
    tmp_path: Path, example: None
) -> None:
    pytest.importorskip("pydantic_ai")
    for folder, suffix, media in (
        (ENDPOINTS_AGENT, ".png", "image/png"),
        (TASKS_AGENT, ".jpg", "image/jpeg"),
    ):
        image = tmp_path / f"image{suffix}"
        image.write_bytes(b"bytes")
        agent_module = _load(folder, "agent")
        returned = agent_module.view_image(str(image))
        assert returned.content[0].data == b"bytes"
        assert returned.content[0].media_type == media
