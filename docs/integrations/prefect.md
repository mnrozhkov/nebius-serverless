# Prefect

`PrefectFlow` runs a function that calls [tasks](../reference/tasks.md) as a [Prefect](https://www.prefect.io/) flow. By default the flow runs on its own small Nebius job, which starts the tasks' jobs, so it keeps going after your script ends. With `remote_job=False` it runs in your process. Either way, every task call is a Prefect task run and a Nebius job.

```python
from nebius_serverless.integrations.prefect import PrefectFlow
```

Importing `nebius_serverless` does not load this integration. Running a flow on a Nebius job needs nothing more on your machine. Running it here (`remote_job=False`) needs Prefect:

```bash
pip install "nebius-serverless[prefect]"
```

## PrefectFlow

```python
PrefectFlow(
    function,
    *,
    flow_name,
    run_name=None,
    api_url=None,
    secrets=(),
    remote_job=True,
    image=None,
    **job_options,
)
```

| Parameter | Required | Meaning |
| --- | --- | --- |
| `function` | yes | The pipeline: a plain function, not `async`. A function with Prefect's `@flow` is accepted too, and the decorator is dropped. |
| `flow_name` | yes | The flow's name in Prefect. |
| `run_name` | no | A name for the runs. Defaults to `flow_name`. Each run is named `<UTC launch time>-<run_name>`, such as `20261125-091833-mnist-baseline`, in Prefect and as the flow job. |
| `api_url` | no | The Prefect server's API address, such as `https://prefect.example.com/api`. Defaults to `PREFECT_API_URL`. One of the two is required, unless a secret in `secrets` has the key `PREFECT_API_URL`. |
| `secrets` | no | A list of [`ns.Secret`](../guides/secrets.md#tasks-nssecret) for the flow job. `PREFECT_API_URL` and `PREFECT_API_AUTH_STRING` in them are also used here, for the server's address and login ([below](#server-and-login)). |
| `remote_job` | no | `True` (default) runs the flow on a Nebius job. `False` runs it in this process. |
| `image` | no | An [`ns.Image`](../reference/images.md) or an image reference for the flow job. Defaults to a slim Python image with Prefect, built once per project. Not used with `remote_job=False`. |
| `**job_options` | no | Options of the flow job, as on [`JobSpec`](../reference/jobs.md#jobspec): `cpu`, `disk`, and the rest. There is no `timeout`: the flow job runs until its token or key ends ([below](#server-and-login)), and `cancel()` stops it sooner. Without `gpu` or `cpu` it runs on the smallest CPU machine. With `remote_job=False` only `profile` and `project` are used. |

Constructing a `PrefectFlow` does not contact Nebius. After construction these attributes are readable: `function`, `flow_name`, `run_name`, `api_url`, `remote_job`, `image`.

### What the function may use

The function's source is sent to the flow job, so it is checked when the `PrefectFlow` is made. From outside its own body it may use:

- `ns.Task` objects. Inside the flow each one is a Prefect task: `task(...)` waits for the result, `task.submit(...)` returns a Prefect future, and a future passed to another task is resolved by Prefect.
- Constants with JSON values, such as a list of learning rates.
- What it imports inside its body.

Its arguments and its return value must be JSON values.

```python
def pipeline(epochs: int = 5) -> dict:
    data = prepare.submit(dataset="mnist")
    runs = [train.submit(data=data, lr=lr, epochs=epochs) for lr in RATES]
    return pick(runs=runs)

flow = PrefectFlow(pipeline, flow_name="mnist-baseline")
run = flow.submit(epochs=5)
```

### `PrefectFlow.submit`

```python
flow.submit(*args, **kwargs) -> FlowRun
```

Start the flow and return its run at once.

1. Checks the arguments, and that the Prefect server answers and accepts the login. It stops if the server runs an older Prefect than the flow would use.
2. Creates the flow run in Prefect, and prints its link. The run stays Pending until the flow starts. When the server cannot be reached from here, there is no link, and the flow creates its run when it starts.
3. Builds the images and uploads the `local_libs` of the tasks the function uses, when they changed. This happens here, so the flow job needs none of the tasks' code.
4. With `remote_job=True`, stores the credentials and starts the flow job. If that fails, the flow run is marked Crashed. With `remote_job=False`, runs the flow in a thread; the script does not end before the flow does.

### `PrefectFlow.__call__`

```python
flow(*args, **kwargs) -> Any
```

Run the flow, wait for it, and return the function's result. Ctrl-C cancels the flow job. Task jobs it already started are not cancelled.

## FlowRun

One run of a flow, returned by `submit`.

| Member | Meaning |
| --- | --- |
| `result()` | Wait for the flow and return the function's result. Raises `TaskFailed` when the flow job failed, or what the flow raised here. |
| `cancel()` | Cancel the flow job. A flow in this process is not stopped. |
| `name` | The UTC launch time. |
| `title` | The flow run's name in Prefect. |
| `inputs` | The function's arguments by name. |
| `flow_run_id`, `flow_run_url` | The flow run in Prefect and its page in the UI, or `None` when it could not be created at submit. |
| `output_path`, `output_uri` | The run's folder in the task bucket: `flow/` for the flow job, and one folder per task job. |
| `job` | The flow job, a [`Job`](../reference/jobs.md#job), or `None` for a flow in this process. `job_run` is its [`TaskRun`](../reference/tasks.md#taskrun). |

## Task runs in Prefect

Each task call is a Prefect task run. A failure raises `TaskFailed`, so Prefect marks the task run failed. A call with `name=` (as `Task.submit` takes it), such as `generate.submit(seeds=..., name="shard0")`, names the task run `<name>` and its jobs `<name>-<UTC time>`, so runs of the same task, and their attempts (`-r2`, ...), can be told apart. Each task run gets three Markdown artifacts:

- `details`: first what every attempt asks for (the image, the machine as requested, the job type, the max price for spot, the timeout for all attempts together, the retries, the deadline, the disk and shared memory when set), with the machine Nebius gave below the one asked for once known, and where the files are, then the `NS_*` env vars its jobs get (the bucket paths and the latest attempt's number), then a table with one row per attempt: its number, when it was made (UTC), its state (`provisioning`, `running`, `completed`, `preempted`, `no capacity`, `failed`, ...) and its job's name, linked to the job's page in the Nebius console.
- `inputs`, when the job has started.
- `outputs`, when it has ended.

The same goes to the task run's log. `details` is rewritten in place, not versioned, each time an attempt is created or ends: after a preemption or a lack of capacity, the new attempt gets a row, and the old one shows how it ended. A job that ends in `ERROR` before it starts, with no reason code, is tried again up to 4 times. Each new attempt and each failure, with Nebius's code and message, is also logged.

```text
### Details of `train`

- Image: `cr.eu-north1.nebius.cloud/.../image:sha-cffee0204e6f`
- Machine: `gpu h100`
- Machine given: `gpu-h100-sxm / 1gpu-16vcpu-200gb`
- Job type: `spot`
- Max price: `market`
- Timeout: `6h`
- Retries: `until timeout`
- Deadline: `2026-11-30 21:09 UTC`
- Files: `s3://.../files/`

#### Environment

- `NS_TASK_MOUNT`: `/ns`
- `NS_OUTPUT_DIR`: `/ns/flows/mnist/20261130-150801-mnist/train-20261130-150908/files`
- `NS_TASK_FOLDER`: `flows/mnist/20261130-150801-mnist`
- `NS_TASK_ATTEMPT`: `2`

#### Attempts

| # | Created (UTC) | State | Job |
| --- | --- | --- | --- |
| 1 | 2026-11-30 15:09:08 | no capacity | [train-20261130-150908](https://console.nebius.com/.../aijob-...) |
| 2 | 2026-11-30 15:12:41 | running | [train-20261130-150908-r2](https://console.nebius.com/.../aijob-...) |
```

## Server and login

| Variable | Meaning |
| --- | --- |
| `PREFECT_API_URL` | The server's API address, when `api_url` is not passed. |
| `PREFECT_API_AUTH_STRING` | The server's login, `user:password`. Also read from your local Prefect settings, or from one line in `~/.config/prefect/auth`. |
| `PREFECT_UI_URL` | The Prefect UI's address, for links. Defaults to the API address without `/api`. |
| `NS_CONSOLE_JOB_URL` | The console address of a job, with `{project}` and `{job}` in it. Job links (the `details` artifact, the log, `console_url`) go there; without it, to the Nebius console, `https://console.nebius.com/{project}/serverless/job/{job}`. |

The server's address and login can come from SecretStash instead: `PrefectFlow(..., secrets=[ns.Secret.existing(name="prefect")])` with the keys `PREFECT_API_URL` and `PREFECT_API_AUTH_STRING`. They are used here for the checks above, and the flow job gets every key of its `secrets` as an env var, by reference, pinned to a version. Then nothing about the server is set on your machine. `ns.Secret.from_value(value, env=...)` and `ns.Secret.from_file(path, at=...)` work here too, for the flow job itself; a task's own `from_file` and `from_value` secrets reach its jobs through the flow job's injected files, never the bucket.

The flow job starts jobs as the account you signed in as ([`ns.login`](../reference/session.md#login)):

| You signed in with | The flow job gets | How long a run may last |
| --- | --- | --- |
| `ns.login(project=…)` | An access token of `ns-pipeline`, as an injected file, stored nowhere else. The job starts its tasks with it and cannot renew it. | Until your Nebius login ends, at most 12 hours after you signed in. |
| `ns.login(project=…, pipeline_key_expiry="72h")` | The temporary `ns-pipeline` key that the login made, as an injected file, stored nowhere else. The job renews its own tokens. Only an admin of the project can make the key. | Until the key ends. |
| `ns.login(project=…, use_personal_token=True)`, or no `ns.login` | Your access token, as an injected file, stored nowhere else, with a warning. The job cannot renew it. | Until that token expires. A CLI login's token lives 12 hours from when it was issued, so a run submitted late in that window has less. |
| A service-account CLI profile | Its access token, as an injected file. | Until that token expires, as above. |

The flow job stops at that time, and `submit` warns how long it is: `The flow's token is valid for 6h30m more, until 2026-12-28 21:48 UTC.` Nebius stops any job after 168 hours.

For runs of more than 12 hours, an admin of the project signs in with a key:

```python
import nebius_serverless as ns
from nebius_serverless.integrations.prefect import PrefectFlow

ns.login(project="project-…", pipeline_key_expiry="96h")
flow = PrefectFlow(
    pipeline,
    flow_name="training",
    secrets=[ns.Secret.existing(name="prefect")],
)
flow.submit()
```

The service account needs the rights the flow job uses: to create and read jobs, to read the secrets its tasks use, and to use the task bucket. The key file the job writes is removed when the flow ends.

## Files

A run keeps its files in `flows/<flow>/<run>/` in the task bucket: `flow/` for the flow job, and one folder per task job, named after the job.

See [First Prefect flow](../quickstarts/first-flow.md) for a runnable example, and [Pipeline of tasks](../training/task-pipeline.md) for a full one.
