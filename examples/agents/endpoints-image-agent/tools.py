"""The GPU tools of the image agent: a Sana endpoint that it starts and stops.

This file uses the library only, with no agent framework. ``agent.py``
turns these methods into Pydantic AI tools.

The agent decides when it needs a GPU: it starts the endpoint, generates
images, and stops it. This code decides everything that costs money or
touches credentials: the container image, the GPU, the disk, the token,
and at most one endpoint per model. Whatever happens to the agent run,
``cleanup()`` deletes every endpoint the run created.
"""

import base64
import json
import threading
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import nebius_serverless as ns

# A server for Sana 1.6B with an OpenAI-style images API on port 8000.
SANA_IMAGE = "cr.eu-north1.nebius.cloud/e00gw2b7v3pxetvpy7/sana-serve:d315ae1"


@dataclass(frozen=True)
class Model:
    """How to serve one model, and the model id its requests name."""

    spec: ns.EndpointSpec
    model_id: str


# The models the agent may start, by name. The agent sees only the name.
# Adding a model means adding one entry here, not changing the tools.
MODELS = {
    "sana": Model(
        spec=ns.EndpointSpec(
            image=SANA_IMAGE,
            port=8000,
            gpu="h100",
            # On-demand: a preempted spot endpoint would stop while the
            # agent waits on it, and the run would fail.
            pricing="on-demand",
            disk="500Gi",
            shm="16Gi",
        ),
        model_id="Efficient-Large-Model/Sana_1600M_1024px_diffusers",
    ),
}

# Every endpoint created here is named agent-<model>-<time>, so a
# leftover one is easy to find with `nebius ai endpoint list`.
NAME_PREFIX = "agent-"

# A new endpoint starts a VM, pulls the image and loads the model.
READY_TIMEOUT = "30m"


class ToolError(Exception):
    """A mistake the agent can fix, such as generating before starting.

    ``agent.py`` sends the message back to the model.
    """


def post_json(url: str, body: dict[str, Any], token: str) -> Any:
    """POST ``body`` as JSON with the bearer token; the JSON answer.

    Tests replace this function.
    """
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.loads(response.read())


class EndpointTools:
    """The endpoints of one agent run, and the tools that use them.

    ``transport`` is for tests. ``None`` uses Nebius.
    """

    def __init__(
        self, out_dir: str | Path = "out", transport: Any = None
    ) -> None:
        self.out_dir = Path(out_dir)
        self.transport = transport
        self.endpoints: dict[str, ns.Endpoint] = {}
        self.stopped: set[str] = set()
        self.created: list[ns.Endpoint] = []
        # The model may call tools in parallel; one endpoint per model.
        self._lock = threading.Lock()

    def start_endpoint(self, model: str) -> str:
        """Start a GPU endpoint for the model and wait until it answers.

        Creates it on first use, starts it again if this run stopped it,
        and reuses it while it runs.
        """
        if model not in MODELS:
            raise ToolError(
                f"Unknown model {model!r}. Use one of: {', '.join(MODELS)}."
            )
        with self._lock:
            endpoint = self.endpoints.get(model)
            if endpoint is None:
                name = f"{NAME_PREFIX}{model}-{datetime.now():%Y%m%d-%H%M%S}"
                spec = MODELS[model].spec.clone(name=name)
                endpoint = ns.Endpoint(spec).create(transport=self.transport)
                # Kept before the long wait: cleanup() deletes it even if
                # the run breaks while the model loads.
                self.endpoints[model] = endpoint
                self.created.append(endpoint)
                print(
                    f"Created endpoint {endpoint.id} ({name}). If this "
                    "process dies, delete it: "
                    f"ns.endpoints.get({endpoint.id!r}).delete()"
                )
            elif model in self.stopped:
                endpoint.start()
                self.stopped.discard(model)
        # RUNNING means the container started; the model answers later.
        endpoint.wait(READY_TIMEOUT, probe="/v1/models")
        if endpoint.status != "RUNNING":
            raise RuntimeError(
                f"The {model} endpoint {endpoint.id} is {endpoint.status}. "
                "See its logs in the console."
            )
        return f"The {model} endpoint is ready."

    def generate_image(self, prompt: str) -> str:
        """Generate one image with the sana endpoint; the PNG's path."""
        endpoint = self._running("sana")
        answer = post_json(
            f"{endpoint.url}/v1/images/generations",
            {
                "model": MODELS["sana"].model_id,
                "prompt": prompt,
                "size": "1024x1024",
                "seed": 7,
                "response_format": "b64_json",
                "num_inference_steps": 20,
            },
            str(endpoint.token),
        )
        png = base64.b64decode(answer["data"][0]["b64_json"])
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"sana-{datetime.now():%Y%m%d-%H%M%S-%f}.png"
        path.write_bytes(png)
        return str(path)

    def stop_endpoint(self, model: str) -> str:
        """Stop the model's endpoint. It can start again in this run."""
        with self._lock:
            endpoint = self.endpoints.get(model)
            if endpoint is None or model in self.stopped:
                return f"The {model} endpoint isn't running."
            endpoint.stop()
            self.stopped.add(model)
        return (
            f"The {model} endpoint is stopped. start_endpoint('{model}') "
            "starts it again."
        )

    def cleanup(self) -> list[str]:
        """Delete every endpoint this run created, stopped or not.

        ``run_agent`` calls this in its ``finally``. Returns the ids.
        """
        deleted = []
        with self._lock:
            for endpoint in self.created:
                try:
                    endpoint.delete(quiet=True)
                    deleted.append(str(endpoint.id))
                except ns.Error as exc:
                    print(
                        f"Could not delete endpoint {endpoint.id}: {exc} "
                        f"Delete it: nebius ai endpoint delete --id "
                        f"{endpoint.id}"
                    )
            self.created.clear()
            self.endpoints.clear()
            self.stopped.clear()
        return deleted

    def _running(self, model: str) -> ns.Endpoint:
        endpoint = self.endpoints.get(model)
        if endpoint is None or model in self.stopped:
            raise ToolError(
                f"The {model} endpoint isn't running. Call "
                f"start_endpoint('{model}') first."
            )
        return endpoint
