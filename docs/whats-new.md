# What's new in 0.2.0

0.2.0 adds tasks, images and a Prefect integration. Jobs and endpoints are built directly with `ns.Job(...)` and `ns.Endpoint(...)`, and specs become plain data for YAML and reuse. A repeated call no longer starts a second paid job. Some 0.1.0 calls change, with no aliases.

## Breaking changes

| 0.1.0 | 0.2.0 |
| --- | --- |
| `ns.JobSpec(["python", "x.py"], image=...)` | `ns.Job(command=["python", "x.py"], image=...)`, or `ns.JobSpec(command=["python", "x.py"], image=...)` for a spec |
| `spec.create()` | `ns.Job(command=[...], ...).create()`, or `ns.Job(spec).create()` |
| `spec.create(dry_run=True)` | `job.dry_run()` |
| `spec.to_cli()` | `job.to_cli()` |
| one spec, many `create()` calls | one `ns.Job(...).create()` per job, or `ns.Job(spec.clone(...)).create()` |
| `ns.EndpointSpec(...).create()` | `ns.Endpoint(image=..., ...).create()`, or `ns.Endpoint(spec).create()` |
| `pricing` defaults to `"on-demand"` | On a GPU machine, `pricing` defaults to spot. Pass `pricing="on-demand"` for a machine that must not be preempted. CPU machines stay on-demand |

There are no aliases and no deprecation warnings: update the calls.

```python
# 0.1.0
job = ns.JobSpec(["nvidia-smi"], image=IMAGE, gpu="h100", timeout="10m").create()

# 0.2.0
job = ns.Job(command=["nvidia-smi"], image=IMAGE, gpu="h100", timeout="10m").create()

# 0.2.0, from a spec: for YAML and reuse
spec = ns.JobSpec(command=["nvidia-smi"], image=IMAGE, gpu="h100", timeout="10m")
job = ns.Job(spec).create()
```

## New dependency

`pydantic>=2,<3`. `JobSpec` and `EndpointSpec` are Pydantic models. The Prefect integration already brings Pydantic v2.

## Jobs and endpoints

- **Build directly.** `ns.Job(command=[...], image=..., ...)` and `ns.Endpoint(image=..., ...)` take the parameters and create once. `command` is passed by name. See [Jobs](reference/jobs.md#job).
- **Specs are data.** `JobSpec` and `EndpointSpec` are frozen and compare by value, with `clone(**changes)`, `to_dict()`, `to_yaml()` and a JSON schema (`model_json_schema()`). See [Specs are data](reference/jobs.md#specs-are-data).
- **Create once on the handle.** `create()` on a `Job` or an `Endpoint` creates it once and returns the handle. `id` is `None` before `create()`. `ns.Job(spec)` and `ns.Endpoint(spec)` check the spec they get.
- **Spot by default on a GPU.** Jobs, endpoints and tasks on a GPU machine run on spot unless `pricing="on-demand"` is set. CPU machines run on-demand. See [On-demand or spot](guides/machines.md#on-demand-or-spot).
- **Server dry run.** `dry_run(server=True)` asks Nebius to validate the request, and creates nothing.
- **Spot preemption.** `preemption_retries=N` on a spot `JobSpec` creates a preempted job again while `wait()` runs. See [Spot preemption](reference/jobs.md#spot-preemption).
- **Buckets by name.** `s3://<bucket name>:/path` volumes now work: the name is looked up and the bucket is mounted by its id. A missing bucket fails before create. See [Storage and files](guides/storage.md).
- **Sync calls in notebooks.** `create()`, `wait()` and the other sync calls work in a Jupyter cell: inside a running event loop they run on a worker thread.

## Images

- **`ns.Image`** builds a Dockerfile on a CPU job and pushes it to the project's registry. The tag is a hash of the Dockerfile, so a built image is reused. See [Images](reference/images.md).

## Tasks

- **`ns.Task`** runs a Python function or a bash script as a job and returns its result. `submit()` returns a run at once, and a run can be passed to another task. See [Tasks](reference/tasks.md).
- **The task bucket** is the project's `ns-workspace-<project id>`, created on the first run, or a bucket you choose with `bucket=`, `ns.configure(bucket=...)` or `NS_BUCKET`.
- **Reattach.** A run has a stable run id. `ns.tasks.get(run_id)` reconnects after a kernel restart or a crash, from the run id or any attempt's job id.
- **Preemption retries.** `preemption_retries=N` on a spot task creates a preempted job again, as another attempt of the same run. Only a confirmed preemption is retried, never a function that raised. Files in `$NS_OUTPUT_DIR` survive between attempts, and `NS_TASK_ATTEMPT` tells the job which attempt it is.
- **Notebook functions.** A function defined in a notebook cell is sent as its source. The job warns when its Python version differs from yours.
- **Task dry run.** `task.dry_run(*args, server=False, **kwargs)` shows the job a call would start, and creates nothing.
- **Caller keys.** `task.clone(key="...").submit(...)` makes a repeated call return the existing run and start no job, also from a new process. Other arguments, or a changed task, raise `KeyConflict`. See [Caller keys](reference/tasks.md#caller-keys).
- **`Task.clone(**changes)`** makes a copy with changes to any constructor argument, checked the same way.
- **Reserved variables.** A task's `env` and `secrets` can't set the variables the library sets, such as `NS_TASK_RUN` and `NS_BUCKET`.

## Integrations

- **Prefect.** `PrefectFlow` runs a pipeline of tasks as a Prefect flow. Install it with `pip install "nebius-serverless[prefect]"`. See [Prefect](integrations/prefect.md).

## Examples

- [Notebooks](quickstarts/notebooks.md): a task notebook with a dry run, a caller key and a reattach after a kernel restart.
- [Agents](examples/index.md#agents): an image agent that starts and stops its own endpoint, and one that makes keyframe options in a task.
- [Pipeline of tasks](training/task-pipeline.md): MNIST training as tasks, in plain Python or as a Prefect flow.
