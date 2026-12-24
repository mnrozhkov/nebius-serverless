# What's new

## 0.4.0

- **`ns.login(project=…)` runs as the project's pipeline service account.** It signs you in with the Nebius CLI (the browser opens only when needed), reads the key of `ns-pipeline` from the SecretStash secret `sa-key-ns-pipeline`, checks it, and runs everything afterwards as that account. The names are the same in every project (`ns-pipeline`, `image-pusher`), so only the project changes; `examples/setup/new_project.sh` makes them. Name the project, or the CLI profile whose project (`parent-id`) to use: `ns.login(profile="name")`; `ns.login()` alone raises. `ns.login(project=…, use_personal_token=True)` is you instead. A later `ns.login(...)` replaces the earlier one (another project, or you instead of the pipeline account); a login that fails changes nothing. See [Session and auth](reference/session.md#login).
- **Flow jobs get the key by reference.** A flow started as a service account gets the key version you signed in with, not a copy, and signs in with the same checks. Credentials are no longer written as a new secret version per run and deleted at its end.
- **Secrets are secrets already in SecretStash.** `ns.Secret.existing(name= | id= | version=)`, passed as a list: `ns.Task(..., secrets=[...])`, `PrefectFlow(..., secrets=[...])`. Each payload key becomes an env var; with `at=`, a one-entry secret becomes a file.
- **`dry_run()` shows the creator,** under `created_as`.
- **No Object Storage keys on your machine.** The task bucket is read and written over S3 with the access token of the identity in use (`ns.login`): after `ns.login(project=…)`, as the pipeline account. `AWS_ACCESS_KEY_ID` and `~/.aws/credentials` are no longer read.
- **Local secrets for tasks.** `ns.Secret.from_file(path, at=...)` and `ns.Secret.from_value(value, env=...)` give a task's job a local file or a value as an injected file, stored nowhere else; the runner sets a value as its env var. A remote flow passes them on as its own injected files. `PrefectFlow(secrets=[...])` takes them too. See [Secrets](guides/secrets.md#tasks-nssecret).
- **Image builds push with a registry-only token.** The build job gets a short-lived token injected as kaniko's `config.json`, no longer a version of the `generated-images-push` secret. With an `image-pusher` service account in the project, the token is that account's (impersonated), so a build can touch only registries. A build whose `timeout` outlasts the token is refused, and Ctrl-C cancels the build job. See [Push credentials](reference/images.md#push-credentials). The `generated-images-push` secret is no longer used and can be deleted.
- **Run as the service account, push as `image-pusher`.** The process's service-account token never reaches a build job. Where the project has `image-pusher`, the push token is always its own: made from its key in `sa-key-image-pusher` (anyone with `payload-viewer` on it can build, no admin role) or by impersonation (admins). Without either, or when `image-pusher` cannot be looked up, the build is refused instead of pushing with your own token. `ns.login` checks the push account at once: the login fails when builds would be refused although `image-pusher` is set up. `whoami()` shows `account`, `push` and `image_pusher`.
- **Runs that would outlive their credentials are refused.** A flow job whose `timeout` ends after the service-account key expires, or after your access token does, is refused at `submit`.
- **Your own token stays on your machine by default.** A remote flow started as you, and an image build in a project without a push account, are refused. `ns.login(project=…, use_personal_token=True)` allows both, with one warning: a remote flow job then gets your token as an injected file (no more `ns-flow-token-<account>` secret), and builds push with it. A flow run in your own process as you warns that its later tasks fail when your login ends. The quickstarts sign in with `use_personal_token=True`.
- **CLI profiles with `federation-id`** use the token the CLI cached for them, as profiles without it do.
- **A job that ends in `ERROR` before it starts, with no code, gets another attempt**, like a lack of capacity: it ran nothing.
- **Fixes:** a failed `ns.login` changes nothing; a person's login after a service account's goes back to the person's project; a flow started inside a flow job passes the key by reference; a refused remote flow leaves no Prefect run; Ctrl-C in a notebook cancels a build; command tasks keep `from_value`'s trailing newlines; the region of a project not from the profile is its own.
- **Task jobs get their bucket paths in the job spec.** `NS_TASK_MOUNT`, `NS_OUTPUT_DIR` and, in a pipeline, `NS_TASK_FOLDER` (the pipeline run's folder) are set on the job, not only in the task's own process, and the Prefect `details` artifact lists them with `NS_TASK_ATTEMPT`.

Removed, with what to use instead:

| Removed | Use |
| --- | --- |
| `ns.configure` (the whole function) | `ns.login`. The rows below say what replaces each argument |
| `ns.configure(credentials_file=…)` | `ns.login(project=…)`: it runs as the project's `ns-pipeline` (the key in `sa-key-ns-pipeline`). A key file of an account with another name cannot be used |
| `ns.configure(profile=…)` | To pick a CLI profile and stay yourself: `ns.login(project=…, profile=…, use_personal_token=True)`, or `profile=` on a call with no `login`. The `NEBIUS_PROFILE` variable is not read. `ns.login(project=…, profile=…)` alone reads the key as that profile and runs as `ns-pipeline` |
| `ns.configure(project=…)` | `ns.login(project=…)`, or `project=` on the call |
| `ns.configure(sdk=…)` | nothing: use a CLI profile or `NEBIUS_IAM_TOKEN` |
| `region=` on `create()`, `create_async()`, `dry_run()` | nothing: the region is always the project's |
| `ns.Task(secrets={"NAME": "mbsec-…"})` | `ns.Task(secrets=[ns.Secret.existing(id="mbsec-…")])` |

## 0.3.0

- **Task attempts.** A task whose job is preempted, or that Nebius has no machine for (`NotEnoughResources`), gets a new job as the next attempt of the same run, while `result()` waits. There is no retry count: the task's `timeout` bounds the run, all attempts together. `run.attempts` lists them, `NS_TASK_ATTEMPT` tells the job its number, and files in `$NS_OUTPUT_DIR` survive between attempts. Jobs are unchanged: `ns.Job` never creates a job again. See [Pricing, restarts and preemption](reference/tasks.md#pricing-restarts-and-preemption).
- **Run names.** `task.submit(..., name="shard0")` names the run and its jobs `shard0-<UTC time>`, and a Prefect task run `shard0`.
- **Prefect `details` artifact.** What every attempt asks for (machine, job type, max price, timeout, deadline), then one row per attempt, rewritten in place as attempts are made. See [Task runs in Prefect](integrations/prefect.md#task-runs-in-prefect).
- **Service-account flows.** A flow submitted with a service-account key gives its job the key, so a run may last its whole `timeout`. The flow job deletes its credentials when the flow ends. See [Server and login](integrations/prefect.md#server-and-login).
- **Existing images.** `ns.Image("python:3.12-slim-bookworm")` names an existing image: nothing is built. A Dockerfile goes in `dockerfile=`. See [Images](reference/images.md).
- **A task's image is an `ns.Image`.** `ns.Task(..., image="python:3.12-slim")` raises `ValidationError`; write `image=ns.Image("python:3.12-slim")`. Jobs and endpoints still take a string.

## 0.2.1

Tasks return to their earlier behavior. `Job.wait()` no longer creates a preempted job again. The default task bucket keeps its 0.2.0 name, `ns-workspace-<project id>`. Some 0.2.0 calls are removed, with no aliases.

### Upgrading from 0.2.0

| 0.2.0 | 0.2.1 |
| --- | --- |
| `ns.tasks.get(run_id)` | Removed. Keep the `TaskRun` that `submit()` returns. Its files are at `run.output_uri` |
| `task.clone(key=...).submit(...)` | Removed. Every `submit()` starts a new job |
| `task.clone(gpu=...)` | Build a new `ns.Task(...)` |
| `task.dry_run(...)` | Removed |
| `ns.Task(..., bucket=...)`, `ns.configure(bucket=..., prefix=...)`, `NS_BUCKET` | Removed. Tasks use `ns-workspace-<project id>` |
| A GPU task runs on spot by default | On-demand by default. Pass `pricing="spot"` |
| `ns.Task(..., preemption_retries=N)` | Removed. A preempted task ends in `TaskFailed`. Submit it again |
| `run.id`, `run.uri`, `run.attempts`, `run.result(timeout=...)` | Removed |
| `restart_attempts` on a task raises `ValidationError` | Accepted. The container restarts after a failure, so the function runs again |
| `NS_TASK_RUN`, `NS_TASK_ATTEMPT` in the job | No longer set |
| `JobSpec(preemption_retries=N)`, `ns.Job(..., preemption_retries=N)` | Removed. Passing it raises `TypeError`, like any unknown argument |
| `job.wait()` creates a preempted spot job again (since 0.1.0) | Never. A preempted job ends in `ERROR` with code `Preempted`. Create it again: `ns.Job(job.spec).create()` |
| `restart_attempts` on spot also set a resubmit budget | Only restarts the container after a failed command, as the API does |
| `job.attempts`, `job.preemptions` | Removed. `job.id` never changes after `create()` |

Runs made by 0.2.0 stay in the bucket, and 0.2.1 can't reattach them. See [Tasks](reference/tasks.md) and [Spot preemption](reference/jobs.md#spot-preemption).

## 0.2.0

0.2.0 adds tasks, images and a Prefect integration. Jobs and endpoints are built directly with `ns.Job(...)` and `ns.Endpoint(...)`, and specs become plain data for YAML and reuse. A repeated call no longer starts a second paid job. Some 0.1.0 calls change, with no aliases.

### Breaking changes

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

### New dependency

`pydantic>=2,<3`. `JobSpec` and `EndpointSpec` are Pydantic models. The Prefect integration already brings Pydantic v2.

### Jobs and endpoints

- **Build directly.** `ns.Job(command=[...], image=..., ...)` and `ns.Endpoint(image=..., ...)` take the parameters and create once. `command` is passed by name. See [Jobs](reference/jobs.md#job).
- **Specs are data.** `JobSpec` and `EndpointSpec` are frozen and compare by value, with `clone(**changes)`, `to_dict()`, `to_yaml()` and a JSON schema (`model_json_schema()`). See [Specs are data](reference/jobs.md#specs-are-data).
- **Create once on the handle.** `create()` on a `Job` or an `Endpoint` creates it once and returns the handle. `id` is `None` before `create()`. `ns.Job(spec)` and `ns.Endpoint(spec)` check the spec they get.
- **Spot by default on a GPU.** Jobs, endpoints and tasks on a GPU machine run on spot unless `pricing="on-demand"` is set. CPU machines run on-demand. See [On-demand or spot](guides/machines.md#on-demand-or-spot).
- **Server dry run.** `dry_run(server=True)` asks Nebius to validate the request, and creates nothing.
- **Spot preemption.** `preemption_retries=N` on a spot `JobSpec` creates a preempted job again while `wait()` runs. See [Spot preemption](reference/jobs.md#spot-preemption).
- **Buckets by name.** `s3://<bucket name>:/path` volumes now work: the name is looked up and the bucket is mounted by its id. A missing bucket fails before create. See [Storage and files](guides/storage.md).
- **Sync calls in notebooks.** `create()`, `wait()` and the other sync calls work in a Jupyter cell: inside a running event loop they run on a worker thread.

### Images

- **`ns.Image`** builds a Dockerfile on a CPU job and pushes it to the project's registry. The tag is a hash of the Dockerfile, so a built image is reused. See [Images](reference/images.md).

### Tasks

- **`ns.Task`** runs a Python function or a bash script as a job and returns its result. `submit()` returns a run at once, and a run can be passed to another task. See [Tasks](reference/tasks.md).
- **The task bucket** is the project's `ns-workspace-<project id>`, created on the first run, or a bucket you choose with `bucket=`, `ns.configure(bucket=...)` or `NS_BUCKET`.
- **Reattach.** A run has a stable run id. `ns.tasks.get(run_id)` reconnects after a kernel restart or a crash, from the run id or any attempt's job id.
- **Preemption retries.** `preemption_retries=N` on a spot task creates a preempted job again, as another attempt of the same run. Only a confirmed preemption is retried, never a function that raised. Files in `$NS_OUTPUT_DIR` survive between attempts, and `NS_TASK_ATTEMPT` tells the job which attempt it is.
- **Notebook functions.** A function defined in a notebook cell is sent as its source. The job warns when its Python version differs from yours.
- **Task dry run.** `task.dry_run(*args, server=False, **kwargs)` shows the job a call would start, and creates nothing.
- **Caller keys.** `task.clone(key="...").submit(...)` makes a repeated call return the existing run and start no job, also from a new process. Other arguments, or a changed task, raise `KeyConflict`. See [Caller keys](reference/tasks.md).
- **`Task.clone(**changes)`** makes a copy with changes to any constructor argument, checked the same way.
- **Reserved variables.** A task's `env` and `secrets` can't set the variables the library sets, such as `NS_TASK_RUN` and `NS_BUCKET`.

### Integrations

- **Prefect.** `PrefectFlow` runs a pipeline of tasks as a Prefect flow. Install it with `pip install "nebius-serverless[prefect]"`. See [Prefect](integrations/prefect.md).

### Examples

- [Notebooks](quickstarts/notebooks.md): a task notebook with a dry run, a caller key and a reattach after a kernel restart.
- [Agents](examples/index.md#agents): an image agent that starts and stops its own endpoint, and one that makes keyframe options in a task.
- [Pipeline of tasks](training/task-pipeline.md): MNIST training as tasks, in plain Python or as a Prefect flow.
