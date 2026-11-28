<!-- --8<-- [start:intro] -->
# An image agent with an endpoint

A [Pydantic AI](https://pydantic.dev/docs/ai/) agent makes the keyframe for a video ad. It starts a Sana endpoint on an H100, generates an image, looks at it, and stops the endpoint. Our code deletes every endpoint the run created, however the run ends.

It follows lessons 2.2 and 2.3 of the course *Production AI agents for media generation*, with `ns.Endpoint` in place of the course's CLI wrappers.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:body] -->
## What this example does

- [`tools.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/agents/endpoints-image-agent/tools.py) has the GPU tools. It uses the library only, with no agent framework.
- [`agent.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/agents/endpoints-image-agent/agent.py) has the model, `view_image`, the agent, and `run_agent`.

| Tool | What it does | Library calls |
| --- | --- | --- |
| `start_endpoint(model)` | Creates the endpoint on first use, or starts it again if this run stopped it. Waits until the model answers on `/v1/models`. Reuses a running one: one endpoint per model. | `ns.Endpoint(spec).create()`, `endpoint.start()`, `endpoint.wait(probe="/v1/models")` |
| `generate_image(prompt)` | Calls the endpoint with the token held in code, saves the PNG in `out/`, and returns its path. Without a running endpoint, it tells the agent to call `start_endpoint` first. | `endpoint.url`, `endpoint.token` |
| `view_image(path)` | Sends the image to the model, so the agent checks what it generated. | none |
| `stop_endpoint(model)` | Stops the endpoint. It can start again in the same run. | `endpoint.stop()` |

**Who decides what.** The agent decides when it needs a GPU: it starts and stops the endpoint. Our code decides everything that costs money or touches credentials: the container image, the GPU, the disk, the token, and at most one endpoint per model. The agent sees only the model's name, `sana`. The models it may start are in `MODELS` in `tools.py`, as `ns.EndpointSpec` values: an allow-list is data our code fixes and the agent can't change, which is what specs are for.

**Cleanup.** `run_agent` runs the agent inside `try`/`finally`, and the `finally` deletes every endpoint the run created, stopped or not. It is around the whole run, not inside a tool: an interrupt stops the agent run, but not the thread a tool runs in. The endpoint id is printed as soon as `create()` returns it, before the long wait. If the process dies, delete it with `ns.endpoints.get("<id>").delete()`.

## Requirements

- A Nebius profile that can create endpoints: see [Install and authenticate](https://mnrozhkov.github.io/nebius-serverless/quickstarts/install/).
- H100 quota in the project's region.
- A [Nebius Token Factory](https://docs.tokenfactory.nebius.com/quickstart) API key, for the agent's model, `zai-org/GLM-5.3-Flash`. It reads images, which `view_image` needs.

## Runtime and compute

| | |
| --- | --- |
| Machine | `gpu="h100"`, on-demand, set in code: a preempted spot endpoint would stop while the agent waits on it |
| Image | `cr.eu-north1.nebius.cloud/e00gw2b7v3pxetvpy7/sana-serve:d315ae1`: Sana 1.6B behind an OpenAI-style images API |
| Model | `Efficient-Large-Model/Sana_1600M_1024px_diffusers`, 1024×1024 |
| Port | `8000`, token auth |
| Disk | `500Gi` |

An endpoint bills from create until it is stopped or deleted. Most of its life is the start: a VM, the image pull and the model load take minutes.

## Run it

In this folder, in a virtual environment:

```bash
pip install -r requirements.txt
cp .env.example .env   # then set NEBIUS_API_KEY
python agent.py "a desk lamp, a person working from home, dusk"
```

Each tool call is printed:

```text
TOOL CALL (endpoints_image_agent): start_endpoint({"model": "sana"})
TOOL CALL (endpoints_image_agent): generate_image({"prompt": "..."})
TOOL CALL (endpoints_image_agent): view_image({"path": "out/sana-....png"})
TOOL CALL (endpoints_image_agent): stop_endpoint({"model": "sana"})
```

Press Ctrl-C while the endpoint starts: the run stops, and `run_agent` deletes the endpoint.

## Check that nothing is left

```bash
nebius ai endpoint list
```

No `agent-sana-...` endpoint should be there. To delete one by hand:

```bash
nebius ai endpoint delete --id <endpoint-id>
```

## Licenses

- Sana: [license placeholder]

## Common failures

| Symptom | Cause | Fix |
| --- | --- | --- |
| `KeyError: 'NEBIUS_API_KEY'` | No Token Factory key | Set it in `.env` |
| `RuntimeError: The sana endpoint ... is ERROR` | No free GPU, or the container failed | See the endpoint's logs in the console. `run_agent` deletes it |
| `WaitTimeout` from `start_endpoint` | The model didn't answer within 30 minutes | See the endpoint's logs. `run_agent` deletes it |
| An `agent-sana-...` endpoint exists after the run | The process died, or an interrupt landed during `create()` | Delete it with `nebius ai endpoint delete --id <endpoint-id>` |
<!-- --8<-- [end:body] -->
