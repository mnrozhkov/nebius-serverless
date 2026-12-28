# Pipeline of tasks

Train a small image classifier on MNIST with four learning rates at once, evaluate each result, and pick the best one. Every step is an [`ns.Task`](../reference/tasks.md), and the same pipeline runs as plain Python or as a [Prefect flow](../integrations/prefect.md).

[View example files ↗](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/tasks/mnist) · [Related reference: Tasks →](../reference/tasks.md)
{ .ns-actions }

```mermaid
flowchart LR
    prepare["prepare<br>CPU"] --> t1["train lr=0.3<br>spot H100"] & t2["train lr=0.1"] & t3["train lr=0.03"] & t4["train lr=0.01"]
    t1 --> e1["evaluate"]
    t2 --> e2["evaluate"]
    t3 --> e3["evaluate"]
    t4 --> e4["evaluate"]
    e1 & e2 & e3 & e4 --> aggregate["aggregate<br>CPU"]
```

The code is in [`examples/tasks/mnist/`](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/tasks/mnist):

| File | What it holds |
| --- | --- |
| `tasks.py` | The image and the five tasks. |
| `train.py` | The pipeline and the command line: plain Python, or a Prefect flow. |
| `lib/` | An ordinary Python package: data loading, the model, training, evaluation. Tasks send it to their jobs with `local_libs=["lib"]`. |

## Run it

You need a project that is [set up](../guides/project-setup.md) (the script signs in as its `ns-pipeline`), and in it the SecretStash secret `mlflow`, which the training and evaluation tasks read ([Shared secrets](../guides/project-setup.md#3-shared-secrets)). No Object Storage access key is needed.

Run it from `examples/tasks/mnist/`. Name the project first: `export NEBIUS_PROJECT=$(nebius config get parent-id)`.

=== "Plain Python"

    ```bash
    python train.py
    ```

    The script starts every job, waits, and prints the best run. No orchestrator is needed.

=== "Prefect, flow here"

    ```bash
    export PREFECT_API_URL=https://prefect.example.com/api
    python train.py --mode prefect-local
    ```

    `pipeline` runs as the Prefect flow `mnist-baseline` in this process. Needs `pip install "nebius-serverless[prefect]"`.

=== "Prefect, flow on a job"

    ```bash
    export PREFECT_API_URL=https://prefect.example.com/api
    python train.py --mode prefect-remote
    ```

    `pipeline` runs as a Prefect flow on a small CPU job. The script prints the link to the flow run and ends once the flow job has started. Prefect is not needed here.

## How it fits together

**One image.** `tasks.py` builds the training image from an inline Dockerfile with `ns.Image(dockerfile_string=...)`. It is built on the first run and reused after that. `aggregate` needs only Python and uses `python:3.12-slim-bookworm`.

**Three kinds of task.**

- `gpu_check` is a bash script. It reads `${inputs[fields]}` and sets `outputs[gpu_name]` and others.
- `prepare` wraps `prepare_data` from the `lib` package. The job imports it by name.
- `train` and `evaluate` wrap small functions defined in `tasks.py` that import from `lib` inside their bodies. `aggregate` is a self-contained function.

**Runs as arguments.** `train.submit(...)` returns at once, so the four training jobs start together. Each run is passed to `evaluate.submit(trained=run, ...)`, whose job starts as soon as that training run has finished. `aggregate` gets all runs and all scores.

**Files.** A task writes checkpoints to `$NS_OUTPUT_DIR` and returns the path. Every task's job sees the task bucket at the same path, so `evaluate` opens the checkpoint that `train` wrote.

**Spot and preemption.** `train` runs on spot H100 (`pricing="spot"`). A preempted training job is created again as the next attempt of the same run, until the task's `timeout` runs out. See [Pricing, restarts and preemption](../reference/tasks.md#pricing-restarts-and-preemption).

**Prefect.** In the Prefect modes, `train.py` passes the same `pipeline` to `PrefectFlow`, which turns each task call into a Prefect task run with a link to its job. A run's files go to `flows/mnist-baseline/<run>/` in the bucket, one folder per task job.

## Source

??? example "tasks.py"

    ```python
    --8<-- "examples/tasks/mnist/tasks.py"
    ```

??? example "train.py"

    ```python
    --8<-- "examples/tasks/mnist/train.py"
    ```
