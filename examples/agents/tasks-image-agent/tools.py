"""The GPU tool of the image agent: keyframe options in one task (E4b).

This file uses the library only, with no agent framework. ``agent.py``
turns the methods of ``TaskTools`` into Pydantic AI tools.

The agent writes up to four prompts. One task makes all the images in
one GPU job, which stops by itself: Sana loads once for all of them.
This code decides everything that costs money: the image, the GPU, and
the number of prompts. It also keeps each call's run, so a retried tool
call in the same process returns that run instead of starting a second
job.
"""

import base64
import hashlib
import json
import threading
from pathlib import Path
from typing import Any

import nebius_serverless as ns

# The course's worker image: Sana and Wan2.2, with their code in /app.
WORKER_IMAGE = "docker.io/mnrozhkov/santa-worker:v0.1.0"

# At most this many prompts per call: one job makes them all.
MAX_PROMPTS = 4


def generate_images(prompts: list[str], preview_px: int = 512) -> dict:
    """Make one image per prompt with Sana. Runs in the GPU job.

    Loads Sana once, then writes ``image-<i>.png`` to ``$NS_OUTPUT_DIR``,
    the run's folder in the task bucket. Returns the file names, the
    model load time, each image's time, and a small JPEG preview of each
    image as base64, for the agent to look at.
    """
    import base64
    import io
    import os
    import sys
    import time

    sys.path.insert(0, "/app")  # the worker's code: common.py, models.py
    import torch
    from common import load_pipeline
    from models import SANA

    spec = SANA.with_overrides(width=1024, height=1024)
    out = os.environ["NS_OUTPUT_DIR"]
    start = time.monotonic()
    pipe = load_pipeline(spec)
    load_s = time.monotonic() - start
    print(f"Sana loaded in {load_s:.1f} s", flush=True)

    images, latency_s, previews = [], [], []
    for i, prompt in enumerate(prompts):
        start = time.monotonic()
        # A seed per image, so two similar prompts give two options.
        seed = spec.seed + i
        generator = torch.Generator(device="cuda").manual_seed(seed)
        output = pipe(prompt=prompt, **spec.params, generator=generator)
        image = output.images[0]
        latency_s.append(round(time.monotonic() - start, 2))
        name = f"image-{i}.png"
        image.save(os.path.join(out, name))  # a PNG can go to the mount
        preview = image.convert("RGB")
        preview.thumbnail((preview_px, preview_px))
        buffer = io.BytesIO()
        preview.save(buffer, format="JPEG", quality=80)
        previews.append(base64.b64encode(buffer.getvalue()).decode())
        images.append(name)
        print(f"{name} in {latency_s[-1]:.1f} s", flush=True)
    return {
        "images": images,
        "load_s": round(load_s, 1),
        "latency_s": latency_s,
        "previews": previews,
    }


# One H100 job per call, on-demand: the task default. The job stops by
# itself, or at 1 hour.
GENERATE = ns.Task(
    generate_images,
    image=ns.Image(WORKER_IMAGE),
    gpu="h100",
    timeout="1h",
    disk="500Gi",
)


class ToolError(Exception):
    """A mistake the agent can fix, such as too many prompts.

    ``agent.py`` sends the message back to the model.
    """


def prompts_key(prompts: list[str]) -> str:
    """The key of a list of prompts.

    The same prompts give the same key, so a retried tool call in the
    same process returns the run it started. A run that failed is
    returned as it is: change the prompts to try again.
    """
    text = json.dumps(prompts, separators=(",", ":"))
    return "keyframes-" + hashlib.sha256(text.encode()).hexdigest()[:16]


class TaskTools:
    """The task runs of one agent run, and the tool that starts them."""

    def __init__(
        self, task: ns.Task = GENERATE, out_dir: str | Path = "out"
    ) -> None:
        self.task = task
        self.out_dir = Path(out_dir)
        self.runs: dict[str, Any] = {}
        self.ended: set[str] = set()
        self._lock = threading.Lock()

    def generate_keyframe_options(self, prompts: list[str]) -> list[str]:
        """Make one image per prompt in one GPU job; the previews' paths.

        Waits for the job. The full PNGs stay in the run's folder in the
        bucket, at ``run.output_uri``.
        """
        key, run = self.start(prompts)
        try:
            result = run.result()
        finally:
            with self._lock:
                self.ended.add(key)
        return self._previews(key, run, result)

    def start(self, prompts: list[str]) -> tuple[str, Any]:
        """Submit the call, or return the run of the same prompts.

        Returns the prompts' key and the run.
        """
        count = len(prompts) if isinstance(prompts, list) else 0
        if not 1 <= count <= MAX_PROMPTS:
            raise ToolError(f"Send between 1 and {MAX_PROMPTS} prompts.")
        if not all(isinstance(prompt, str) for prompt in prompts):
            raise ToolError("Each prompt must be a string.")
        key = prompts_key(prompts)
        with self._lock:
            if key in self.runs:
                return key, self.runs[key]
            try:
                # Checks the arguments before it creates the job.
                run = self.task.submit(prompts)
            except ns.ValidationError as exc:
                raise ToolError(
                    f"The call was refused before any GPU started: {exc}"
                ) from None
            self.runs[key] = run
        print(f"Job {run.job.id}: {key}")
        return key, run

    def cancel_unfinished(self) -> list[str]:
        """Cancel the runs that haven't ended. Returns their keys.

        ``run_agent`` calls this when the agent run breaks. A run that
        ended is left alone.
        """
        cancelled = []
        with self._lock:
            for key, run in self.runs.items():
                if key not in self.ended:
                    run.cancel()
                    cancelled.append(key)
        return cancelled

    def _previews(
        self, key: str, run: Any, result: dict[str, Any]
    ) -> list[str]:
        """Save the JPEG previews here; their paths."""
        folder = self.out_dir / key
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, preview in enumerate(result["previews"]):
            path = folder / f"preview-{i}.jpg"
            path.write_bytes(base64.b64decode(preview))
            paths.append(str(path))
        print(f"Full images: {run.output_uri}")
        return paths
