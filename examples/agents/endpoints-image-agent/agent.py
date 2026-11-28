"""An image agent that starts and stops its own Sana endpoint (example E4a).

Run it from this folder:

    python agent.py "a desk lamp, a person working from home, dusk"

The agent calls start_endpoint, generate_image, view_image and
stop_endpoint. run_agent deletes every endpoint the run created, however
the run ends, including Ctrl-C.
"""

import asyncio
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, BinaryContent, ModelRetry, ToolReturn
from pydantic_ai.messages import FunctionToolCallEvent
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from tools import EndpointTools, ToolError

INSTRUCTIONS = """
You make the keyframe for a video advertisement, from the idea the user gives
you.

You run the image model on a GPU endpoint. It costs money while it runs. Start
the sana endpoint, generate the image, and stop the endpoint as soon as the
image is good.

Look at every image before you accept it. If it doesn't show what you expect,
generate it again with a better prompt.

Answer with the path of the keyframe.
""".strip()


def nebius_model() -> OpenAIChatModel:
    """GLM-5.3-Flash on Nebius Token Factory. It reads images too."""
    return OpenAIChatModel(
        model_name="zai-org/GLM-5.3-Flash",
        provider=OpenAIProvider(
            base_url="https://api.tokenfactory.nebius.com/v1/",
            api_key=os.environ["NEBIUS_API_KEY"],
        ),
    )


def view_image(path: str) -> ToolReturn:
    """Look at an image. Use it to check a generated image."""
    return ToolReturn(
        return_value=f"Image {path} is attached",
        content=[
            BinaryContent(data=Path(path).read_bytes(), media_type="image/png")
        ],
    )


def _tool(function: Callable[..., str], *args: Any) -> str:
    """Call a tool; a mistake the agent can fix goes back to the model."""
    try:
        return function(*args)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


def build_agent(tools: EndpointTools, model: Model | None = None) -> Agent:
    """The agent, with the tools of one run."""

    def start_endpoint(model: str) -> str:
        """Start a GPU endpoint for the model and wait until it's ready.

        sana generates images. The first start takes several minutes. A
        running endpoint is reused.
        """
        return _tool(tools.start_endpoint, model)

    def generate_image(prompt: str) -> str:
        """Generate an image with the sana endpoint; return its path."""
        return _tool(tools.generate_image, prompt)

    def stop_endpoint(model: str) -> str:
        """Stop the model's GPU endpoint. Call it as soon as you are done."""
        return _tool(tools.stop_endpoint, model)

    return Agent(
        name="endpoints_image_agent",
        model=model or nebius_model(),
        tools=[start_endpoint, generate_image, view_image, stop_endpoint],
        instructions=INSTRUCTIONS,
    )


class NamedCallback:
    """Prints every tool call the agent makes (course lesson 2.2)."""

    def __init__(self, agent: Agent) -> None:
        self.agent_name = agent.name

    async def print_function_calls(self, ctx: Any, event: Any) -> None:
        if hasattr(event, "__aiter__"):
            async for sub in event:
                await self.print_function_calls(ctx, sub)
            return
        if isinstance(event, FunctionToolCallEvent):
            tool_name = event.part.tool_name
            args = event.part.args
            print(f"TOOL CALL ({self.agent_name}): {tool_name}({args})")

    async def __call__(self, ctx: Any, event: Any) -> None:
        await self.print_function_calls(ctx, event)


async def run_agent(agent: Agent, tools: EndpointTools, prompt: str) -> Any:
    """Run the agent. However the run ends, delete its endpoints.

    The ``finally`` is around the whole run, not inside a tool: an
    interrupt stops the run, but not the thread a tool runs in.
    """
    try:
        return await agent.run(
            prompt, event_stream_handler=NamedCallback(agent)
        )
    finally:
        deleted = tools.cleanup()
        if deleted:
            print(f"Deleted endpoints: {', '.join(deleted)}")


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    prompt = " ".join(sys.argv[1:]) or (
        "a desk lamp, a person working from home, dusk"
    )
    tools = EndpointTools()
    result = asyncio.run(run_agent(build_agent(tools), tools, prompt))
    print(result.output)


if __name__ == "__main__":
    main()
