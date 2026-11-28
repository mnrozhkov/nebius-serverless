# First endpoint

Serve `Qwen/Qwen3-0.6B` with vLLM on one H100, wait until the model answers, send one chat request, and delete the endpoint.

View example files ↗: [`serve.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/inference/vllm-endpoint/serve.py) · [Related reference: Endpoints →](../reference/endpoints.md)
{ .ns-actions }

!!! warning "An endpoint bills while it runs"
    From create until it is stopped or deleted. Closing the process does neither. This script deletes the endpoint in `finally`, also when a step fails or you press ++ctrl+c++.

```python title="examples/inference/vllm-endpoint/serve.py"
--8<-- "examples/inference/vllm-endpoint/serve.py"
```

```bash
uv run python examples/inference/vllm-endpoint/serve.py
```

## What happens

1. `ns.EndpointSpec(...)` is data: what to serve. `ns.Endpoint(spec)` is the endpoint built from it. Token auth is the default. Nothing contacts Nebius yet.
2. `create()` returns once Nebius has accepted the endpoint. It generates a random bearer token, keeps it in `endpoint.token`, and prints a notice.
3. `wait(probe="/v1/models")` waits for `RUNNING` with a managed `https://` URL, then until `/v1/models` answers. `RUNNING` alone means the tunnel is up, not that vLLM has loaded the model. Pulling the image and loading the model take a few minutes.
4. The script sends one request to `/v1/chat/completions` with `Authorization: Bearer <token>`, prints the reply, and deletes the endpoint.

## Endpoint states

```mermaid
stateDiagram-v2
    %% states: endpoint
    direction LR
    state "PROVISIONING<br>IMAGE_PULLING<br>STARTING" as Starting
    [*] --> Starting: create()
    Starting --> RUNNING
    Starting --> ERROR: no capacity
    RUNNING --> STOPPING: stop()
    STOPPING --> STOPPED
    RUNNING --> STOPPED: spot preemption
    STOPPED --> Starting: start()
    RUNNING --> DELETING: delete()
    STOPPED --> DELETING: delete()
    ERROR --> DELETING: delete()
```

`RUNNING` bills for compute. A `STOPPED` endpoint is not billed for compute or its disk, though mounted volumes still bill, and it keeps its id and URL. An endpoint in `ERROR` is not billed; delete it when you are done.

On a GPU, an endpoint runs on spot by default: a preemption moves it to `STOPPED`, and `start()` runs it again. Pass `pricing="on-demand"` for an endpoint that must stay up.

## Next

[Serve a model with vLLM](../inference/vllm-endpoint.md) covers the YAML recipe, calling the endpoint yourself, reloading it by id, and stop and start.
