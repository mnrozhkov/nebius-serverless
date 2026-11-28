---
hide:
  - navigation
---

# nebius-serverless

Unofficial Python client for Nebius Serverless AI: jobs, endpoints, images and tasks. Describe a container workload in Python or YAML, create it on a Nebius GPU or CPU, and wait for it from a script, a notebook, or CI.

[Get started](quickstarts/install.md){ .md-button .md-button--primary } &nbsp; [Browse examples →](examples/index.md) · [Reference →](reference/index.md)

--8<-- "README.md:install"

## Featured examples

### Fine-tune a model with Axolotl

QLoRA on `Qwen/Qwen2.5-0.5B` on one spot H100, with the config and the results in Object Storage.

**Uses:** Jobs · **Format:** Python · YAML

[Read walkthrough →](training/axolotl-finetune.md) · [View files →](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/training/axolotl-finetune)

### Serve a model with vLLM

`Qwen/Qwen3-0.6B` behind an OpenAI-compatible API and a bearer token, on one H100 endpoint.

**Uses:** Endpoints · **Format:** Python · YAML

[Read walkthrough →](inference/vllm-endpoint.md) · [View files →](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/inference/vllm-endpoint)

### Train MNIST with a pipeline of tasks

Prepare, train with four learning rates at once, evaluate, and pick the best run, as `ns.Task` steps. Runs as plain Python or as a Prefect flow.

**Uses:** Tasks · Images · **Format:** Python

[Read walkthrough →](training/task-pipeline.md) · [View files →](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/tasks/mnist)

Every other example is in the [catalog](examples/index.md).

--8<-- "README.md:job"

--8<-- "README.md:task"

--8<-- "README.md:endpoint"
