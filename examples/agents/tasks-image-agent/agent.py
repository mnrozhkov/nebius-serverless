"""An image agent that makes keyframe options in one GPU task (example E4b).

Run it from this folder:

    python agent.py "a desk lamp, a person working from home, dusk"

The agent calls generate_keyframe_options once with up to four prompts,
then view_image on each preview. When the run breaks, run_agent cancels
the task runs that haven't ended. A run that ended is left alone.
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
from tools import TaskTools, ToolError

INSTRUCTIONS = """
You pick the keyframe for a video advertisement, from the idea the user gives
you.

Write 4 different prompts for the idea and generate them with one call to
generate_keyframe_options. Every call runs a GPU job that takes several minutes
and costs money. Look at each image and pick the one that fits the idea best.
If none fits, call generate_keyframe_options once more with better prompts.
Never call it more than twice.

Answer with the path of the image you picked and one sentence on why.
""".strip()

MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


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
    media_type = MEDIA_TYPES.get(Path(path).suffix.lower(), "image/png")
    return ToolReturn(
        return_value=f"Image {path} is attached",
        content=[
            BinaryContent(data=Path(path).read_bytes(), media_type=media_type)
        ],
    )


def _tool(function: Callable[..., Any], *args: Any) -> Any:
    """Call a tool; a mistake the agent can fix goes back to the model."""
    try:
        return function(*args)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


def build_agent(tools: TaskTools, model: Model | None = None) -> Agent:
    """The agent, with the tools of one run."""

    def generate_keyframe_options(prompts: list[str]) -> list[str]:
        """Generate one image per prompt with sana, all in one GPU job.

        Send 2 to 4 different prompts for the same idea, then look at the
        images and pick one. Returns the paths of small previews. It takes
        several minutes.
        """
        return _tool(tools.generate_keyframe_options, prompts)

    return Agent(
        name="tasks_image_agent",
        model=model or nebius_model(),
        tools=[generate_keyframe_options, view_image],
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


async def run_agent(agent: Agent, tools: TaskTools, prompt: str) -> Any:
    """Run the agent. When the run breaks, cancel the unfinished runs.

    A run that ended normally is left alone. The handler is around the
    whole run, not inside the tool: an interrupt stops the run, but not
    the thread the tool runs in.
    """
    try:
        return await agent.run(
            prompt, event_stream_handler=NamedCallback(agent)
        )
    except BaseException:
        cancelled = tools.cancel_unfinished()
        if cancelled:
            print(f"Cancelled runs: {', '.join(cancelled)}")
        raise


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    prompt = " ".join(sys.argv[1:]) or (
        "a desk lamp, a person working from home, dusk"
    )
    tools = TaskTools()
    result = asyncio.run(run_agent(build_agent(tools), tools, prompt))
    print(result.output)


if __name__ == "__main__":
    main()
