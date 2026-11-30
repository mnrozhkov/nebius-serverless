---
search:
  boost: 2
---

# Tasks

`ns.Task` runs a Python function or a bash script as a Nebius job. Calling the task starts the job, waits for it, and returns the result. `submit` returns a `TaskRun` at once, and a run can be passed to another task, which then starts when the run has finished.

What one task run writes and creates, in order. [How jobs, endpoints and tasks work](../quickstarts/concepts.md) explains each step.

--8<-- "docs/includes/diagrams/task.md"

## Task

```python
ns.Task(
    function=None,
    *,
    command=None,
    inputs=None,
    image,
    local_libs=(),
    name=None,
    bucket=None,
    key=None,
    **job_options,
)
```

| Parameter | Required | Meaning |
| --- | --- | --- |
| `function` | one of these two | A plain Python function, not `async`. Its arguments and return value must be JSON values. |
| `command` | one of these two | A bash script, run with `set -e`. The image needs bash 4 or newer. |
| `inputs` | no | A script's input names: letters, digits, and underscores. Not used with a function, whose inputs are its arguments. |
| `image` | yes | An [`ns.Image`](images.md), built on the first run and reused after that, or an image reference such as `python:3.12-slim-bookworm`. A function task needs `python3` in the image. |
| `local_libs` | no | Import names of local packages or modules to send with the task, such as `["mylib"]` or `["mylib.training"]`. |
| `name` | for a script | The task's name. Defaults to the function's name. Lowercased, with other characters turned into hyphens, at most 40 characters. Each run's job is named `<name>-<UTC time>`. |
| `bucket` | no | An existing bucket for the task's code, inputs and results, instead of the project's `ns-workspace-<project id>`. Never created. See [Files and the task bucket](#files-and-the-task-bucket). |
| `key` | no | A caller key: one key, one run. A repeated `submit` with the same key and arguments returns the existing run and creates no job. A non-empty string of at most 256 characters. Usually set with `task.clone(key=...)`. See [Caller keys](#caller-keys). |
| `**job_options` | no | Options of the job, as on [`JobSpec`](jobs.md#jobspec): `gpu`, `cpu`, `pricing` (spot by default on a GPU), `timeout` (default `24h`), `disk`, `volumes`, `env`, `secrets`, `profile`, `project`, and the rest. They are checked here, so a mistake fails at once. `inject_files` is not available: use `local_libs` for code and `volumes` for data. `env` and `secrets` cannot use the [names the library sets](#variables-in-a-task-job). |

Constructing a `Task` does not contact Nebius. After construction these attributes are readable: `name`, `function`, `command`, `inputs`, `image`, `local_libs`, `bucket`, `key`.

### Functions

A function is sent in one of two ways:

- **By name.** When it comes from a package in `local_libs`, the package is uploaded and the job imports the function. It must be defined at module level.
- **As source.** Otherwise its source is sent on its own. It must be self-contained: imports and helpers go inside its body, and it must not use names from the surrounding file, decorators, or variables of an enclosing function. Type annotations are dropped, so they may name anything.

**A function defined in a notebook cell** is sent as source. IPython keeps a cell's source readable, so this works in Jupyter. The same rule applies: a function that uses names from other cells is refused, with the names it uses.

The source is parsed here and run by the image's `python3`. The job compares the two versions: when they differ, it prints a warning to the job log, and when the source does not compile there, the run fails with `TaskFailed` whose `remote_traceback` names both versions. Use an image with the same Python minor version as your machine. Each run's record keeps a SHA-256 of the source it sent, as `definition.source_sha256` in `run.json`.

The function gets its arguments as JSON values and must return a JSON value.

### Scripts

A script reads its inputs from the bash array `inputs`, and returns values by setting keys in the bash array `outputs`. The call returns `outputs` as a `dict[str, str]`. An input that is not a string arrives as JSON text. Pass inputs by name.

```python
hello = ns.Task(
    name="hello",
    image="python:3.12-slim-bookworm",
    inputs=["who"],
    command='outputs[greeting]="hello ${inputs[who]}"',
)
hello(who="world")  # {"greeting": "hello world"}
```

The script, with its inputs, must be at most 64 KiB. Pass large data as files.

### Files and the task bucket

Code, arguments, and results travel through one bucket. Every task's job mounts it at the same path, `/ns`, so a path one task returns can be opened by another.

By default it is the project's bucket, `ns-workspace-<project id without "project-">`. The first run creates it with the label `managed-by: nebius-serverless`, which needs rights to manage Object Storage in the project. `ns` matches the package alias, the `/ns` mount and the `NS_*` variables; `workspace` says it is a working area a tool manages, for runs, code archives and caches.

To use a bucket you already have, choose it. The first that is set wins:

1. `bucket=` on the task: `ns.Task(generate, image=..., bucket="santa-cards-course")`.
2. `ns.configure(bucket="santa-cards-course")` for this process.
3. The `NS_BUCKET` environment variable, for CI.
4. Otherwise, the project's bucket.

A chosen bucket must exist: the package never creates it. On first use it writes and reads one small object, `ns/tasks/.access-check`, and raises `AccessError` naming the bucket and the missing right when it cannot. Tasks that pass runs to each other must use the same bucket, because their jobs pass files through one `/ns` mount; otherwise `submit` raises `ValidationError`.

The package writes only under its own folders:

```
<bucket>/
├── libs/<hash>.tar.gz           task code archives
├── tasks/<task>/<run>/          a task called on its own
└── flows/<flow>/<run>/<job>/    tasks inside a Prefect flow
```

In a chosen bucket these folders sit under `ns/`, so your own files stay apart: `santa-cards-course/ns/tasks/...`. `ns.configure(prefix="")` puts them at the bucket root, and `prefix="other"` under another folder.

Each run has its own folder, with its payload, its result, and `files/`. A job can write files to `$NS_OUTPUT_DIR`, the `files/` folder of its run. `run.output_uri` is that folder as an `s3://` address.

Reading results on your machine uses S3: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or the profile in `~/.aws/credentials` (`AWS_PROFILE`, default `default`).

### Variables in a task job

The library sets these variables in every task job. They are reserved: a task whose `env` or `secrets` names one raises `ValidationError` when it is built.

| Variable | Value |
| --- | --- |
| `NS_TASK_RUN` | The run id. `ns.tasks.get(job_id)` finds the run through it. |
| `NS_TASK_ATTEMPT` | The attempt number: `1`, then `2` after one preemption. |
| `NS_OUTPUT_DIR` | The run's `files/` folder under `/ns`, shared by its attempts. |
| `NS_TASK_MOUNT` | Where the bucket is mounted: `/ns`. |
| `NS_BUCKET`, `NS_BUCKET_PREFIX` | The chosen bucket and the library's folder in it, so tasks started inside the job use the same bucket. Set only in a chosen bucket. |
| `NS_TASK_FOLDER` | In a flow's driver job: the flow run's folder, where its tasks keep their runs. |

To choose a bucket, pass `bucket=` to the task, or use `ns.configure(bucket=..., prefix=...)`, not `NS_BUCKET` in `env`. Plain jobs (`ns.Job`, `ns.JobSpec`) are not affected: their `env` is yours.

### `Task.__call__`

```python
task(*args, **kwargs) -> Any
```

Start a job, wait for it, and return the function's return value or the script's `outputs`. A failure raises `TaskFailed`. Ctrl-C while waiting cancels the job.

### `Task.submit`

```python
task.submit(*args, **kwargs) -> TaskRun
```

Start a job and return its run at once. The first run builds the image when it is an `ns.Image`, and uploads `local_libs` when they changed.

An argument may be a `TaskRun`, or a list or dict that holds runs. `submit` still returns at once: the job starts when those runs have finished, with their results in their place. If one of them fails, this run is not started and its `result()` raises `TaskFailed`. A run still waiting for its inputs when the script ends is never started.

```python
data = prepare.submit(dataset="mnist")
runs = [train.submit(data=data, lr=lr) for lr in (0.1, 0.01)]  # start together, after prepare
best = pick.submit(runs=runs)  # starts when both have finished
print(best.result())
```

### `Task.clone`

```python
task.clone(**changes) -> Task
```

A new task with changes to the constructor's arguments. The original is unchanged.

```python
keyed = gen.clone(key="l24-keyframe")
big = gen.clone(gpu="h100:2", timeout="2h")
```

`changes` are any of the constructor's arguments: `image`, `command`, `inputs`, `local_libs`, `name`, `bucket`, `key`, and the job options. The new task is built through the constructor, so a change is checked the same way: a mistake raises `ValidationError` at once, and `restart_attempts` is still refused. `task.clone()` equals `task`. It works like [`JobSpec.clone()`](jobs.md#jobspec).

### Caller keys

Re-running a notebook cell or retrying an agent's tool call must not start a second paid job. Give the call a caller key:

```python
run = gen.clone(key="l24-keyframe").submit(prompt=p)
```

- The run id is fixed by the key: `tasks/<task>/k-<hash>`, where `<hash>` is 16 hex characters of the key's SHA-256. Inside a flow it is `<flow run folder>/<task>-k-<hash>`. `run.name` is `k-<hash>`.
- The same key with the same arguments returns the existing run, reattached as [`ns.tasks.get`](#tasksget) does. No job is created. This works from a new process too: the run is found through its `run.json`.
- The same key with other arguments, or after the task changed (its source, image, libraries, or job options), raises `KeyConflict`. Its `diff` names what differs: `("arguments",)`, or the changed fields of the task's definition. Use a new key to start a new run.
- A failed keyed run is returned as it is: `result()` raises the same `TaskFailed`. To run it again, use a new key.
- A keyed run whose latest attempt was preempted, or could not be scheduled, is returned reattached. Its `result()` starts the next attempt within the `preemption_retries` or `capacity_retries` budget, as for any reattached run.

The key is set on the task, not on `submit`, because `submit` passes every keyword to the function: a function may have its own parameter named `key`. Every `submit` of a keyed task uses that key, so a loop over different arguments with one keyed task raises `KeyConflict` on the second call: one key, one run.

Each attempt's create carries an idempotency key derived from the run's folder and the attempt number, keyed or not. When two processes start the same keyed run at once, both send the same request with the same key, and Nebius returns one job to both.

### `Task.dry_run`

```python
task.dry_run(*args, server=False, **kwargs) -> dict
```

Show the job that `submit` with these arguments would start, without paying for it. It checks the arguments as `submit` does and builds the first attempt's request with the same code. It creates nothing: no bucket, no image build, no upload, no run record, and no job.

```python
plan = generate.dry_run(prompts=["a red fox"])
plan["job"]["image"], plan["task"]["run_id"]

plan = generate.dry_run(prompts=["a red fox"], server=True)
plan["job"]["server"]  # {"accepted": True, ...}: Nebius validated it
```

Without `server`, nothing is looked up but the project and region: the bucket shows by name, as `s3://<bucket>`. With `server=True`, the bucket, the image and the libraries are looked up, never created, and the request is sent to Nebius with `dry_run` set. Nebius validates it and creates nothing. A rejection raises what `submit` would raise. When the image is not built yet, or the project's bucket does not exist yet, the request holds a placeholder: the server check is skipped and `plan["job"]["server"]["skipped"]` says why.

| Key | Meaning |
| --- | --- |
| `job` | The request, as [`Job.dry_run()`](jobs.md#job) gives it. Env values are left out. With `server=True`, Nebius's answer is under `job["server"]`. |
| `task` | `name`, `run_id` (the folder `submit` would use), and `bucket`. |
| `image` | `ref`, and `status`: `"ready"`, `"not built"`, or `"not checked"` for an `ns.Image` without `server=True`. |
| `libs` | `None` without `local_libs`. Otherwise the archive's `key`, its `modules`, and `status`: `"uploaded"`, `"not uploaded"`, or `"not checked"`. |
| `payload_bytes` | The size of the arguments as sent. |
| `key` | `None` without a caller key. Otherwise `caller_key`, `run_id`, and `exists`: whether that run exists, or `None` when it was not looked up (without `server=True`). With `server=True`, a run made by a different call raises `KeyConflict`, as `submit` would. |

A run given as an argument shows as `"<result of run <run id>>"`. `server` is the method's own option: a function parameter named `server` cannot be passed in a dry run. When it has no default, `dry_run` raises `ValidationError`.

### Preemption and checkpoints

A spot job can be preempted. With `preemption_retries=N`, a preempted run is created again, up to `N` times, while a process waits on it (`result()` or a bare call). Each new job is one more attempt of the same run, with the same run id and the same arguments. `preemption_retries` needs `pricing="spot"`.

```python
train = ns.Task(train_fn, image=IMAGE, gpu="h100", pricing="spot", preemption_retries=2)
```

Nebius can also fail to schedule a job at all: after trying to find a machine for a while, it ends the job in `ERROR` with `NotEnoughResources`. With `capacity_retries=N`, such a run gets another attempt, up to `N` times, after a 60 s pause. It works on spot and on-demand, has its own budget, and the attempt's `reason` is `"no-capacity"`. The function never ran in the refused attempt.

```python
train = ns.Task(
    train_fn, image=IMAGE, gpu="h100",
    preemption_retries=2,  # the machine was taken away
    capacity_retries=4,    # no machine was found
)
```

Only a confirmed preemption or lack of capacity starts another attempt. A function that raises, a script that fails, and a job that ends without a result are never retried. `restart_attempts` is not available on a task, because a container restart runs the function again on the same machine even after it raised; passing it raises `ValidationError`.

**What survives between attempts: only files in `$NS_OUTPUT_DIR`**, the run's shared `files/` folder. Memory, local disk, and the earlier attempt's return value do not: a preempted attempt never returns. The next attempt runs the function from the start. To continue work, save checkpoints to `$NS_OUTPUT_DIR` and load them at the start. `NS_TASK_ATTEMPT` is set in the job: `1`, then `2` after one preemption.

```python
def train(steps: int) -> dict:
    import os, shutil, torch
    ckpt = os.path.join(os.environ["NS_OUTPUT_DIR"], "checkpoint.pt")
    start = torch.load(ckpt)["step"] if os.path.exists(ckpt) else 0
    print(f"attempt {os.environ['NS_TASK_ATTEMPT']}, starting at step {start}")
    for step in range(start, steps):
        ...
        if step % 500 == 0:
            torch.save({"step": step, ...}, "/tmp/ckpt.pt")  # write locally,
            shutil.copy("/tmp/ckpt.pt", ckpt)                # then copy to the bucket mount
    return {"loss": ...}
```

Write the checkpoint locally, then copy it to the mount: the S3 mount does not support appends ([Storage and files](../guides/storage.md)). The [MNIST pipeline](../training/task-pipeline.md) resumes from `checkpoint.pt` this way.

Each result is tagged with its attempt, and `result()` accepts only the latest attempt's. A result that an earlier attempt wrote before it was preempted is never returned. When the last attempt was preempted and no retry is left, `result()` raises `TaskFailed` that names the preemptions and the run id. `run.attempts` lists every attempt with its job id, state, and times: each one is billed.

If no process is waiting when a preemption happens, nothing is resubmitted then. A later `ns.tasks.get(run_id).result()` finds the preemption and starts the next attempt, within the budget left.

## TaskRun

One run of a task, returned by `submit` and by `ns.tasks.get`. One call of a task is one run. A run has one or more attempts, one Nebius job each: the first, and one more after each preemption.

| Member | Meaning |
| --- | --- |
| `result(timeout=None)` | Wait for the job and return the result. Raises `TaskFailed` when the function raised, the script exited non-zero, the job ended without a result, or the run was not started because an input failed. Later calls return or raise the same outcome without waiting. `timeout` is a local deadline, such as `"30m"` or seconds: when it passes, `WaitTimeout` names the latest job id, and the job keeps running. |
| `cancel()` | Request cancellation of the run's job. A run still waiting for its inputs is dropped and never starts. Never raises. |
| `id` | The run id: the run's folder in the bucket, such as `tasks/train/20261127-152011`. It stays the same across attempts. Store it to reconnect. |
| `uri` | The run's folder as an `s3://` address, for other tools. |
| `job` | The latest attempt's [`Job`](jobs.md#job): `job.id`, and the rest. |
| `project` | The project the run's job is in. |
| `name` | The UTC time the run started, such as `20261124-153922`, or `k-<hash>` for a run with a caller key. |
| `task` | The task's name. |
| `inputs` | The inputs by name, with other runs replaced by their results. |
| `output_path` | The run's files folder as jobs see it, under `/ns`. |
| `output_uri` | The same folder as an `s3://` address. |
| `attempts` | The attempts, oldest first: dicts with `n`, `job_id`, `state`, `started_at`, `finished_at`, and `reason` (`"first"` or `"preempted"`). |
| `started` | Whether the run has a job. A run waiting for its inputs has none yet; `job`, `name`, `inputs`, `output_path`, and `output_uri` then wait for it. |

## `tasks.get`

```python
ns.tasks.get(run_id, *, bucket=None, profile=None, project=None) -> TaskRun
```

Reconnect to a run after a kernel restart or a crashed script, and read the result you already paid for:

```python
run = train.submit(epochs=3)
run_id = run.id  # "tasks/train/20261127-152011": store this

# later, in another process
run = ns.tasks.get(run_id)
value = run.result(timeout="30m")
```

`run_id` is a run id, or the job id (`aijob-...`) of any of the run's attempts. **Store the run id**: it is the run's identity and works without a job read. A job id identifies one attempt; it is accepted because it is what progress output and the console show.

`ns.tasks.get` never starts or resubmits a job. The run it returns follows the latest attempt. When `result()` finds that attempt was preempted and the run's `preemption_retries` budget is not used up, or could not be scheduled and its `capacity_retries` budget is not used up, it starts the next attempt.

`bucket=` is the bucket the run is in when you chose one, with the same defaults as `Task(bucket=)`. A job id finds its bucket and project from the job. Only one process should wait on a run: two processes waiting on the same preempted run can both start a new attempt.

Each run keeps a record next to its files, `<run id>/run.json`: the task's definition (image, libraries, the function's import name or source, job options), its attempts with their job ids, the caller key, and `args_sha256`, a SHA-256 of the arguments as canonical JSON. The arguments stay in `payload.json`. Runs from before run records existed cannot be reattached.

The record keeps the job options, `env` values included, because a later attempt needs them to start the job again. Every task job mounts the bucket read-write, so other jobs in the project can read them. Put tokens and keys in MysteryBox and pass them with `secrets=`: the record keeps only the secret ids, and the values never reach the client. See [Secrets and private images](../guides/secrets.md).

## Errors

`TaskFailed` is an `ns.Error`. Its `resource_id` is the job id and `state` the job's final state. A function's traceback from the job is in `remote_traceback`. For a script, `exit_code` is its exit code and `outputs` what it had set before it stopped. Its `recovery` names the logs command: `nebius ai job logs <id>`.

See [First task](../quickstarts/first-task.md) for a runnable example.
