# How jobs, endpoints and tasks work

The library runs three kinds of workloads on Nebius Serverless AI. This page shows what each one is for, the states it goes through, and which call moves it from one state to the next.

## Which one to use

| | Job | Endpoint | Task |
| --- | --- | --- | --- |
| Runs | one command, then stops | a server, until stopped or deleted | one Python function or script, as a job |
| Bills | while it runs | while it runs, idle or not; not while stopped | while its job runs |
| Use for | training, batch | serving, interactive use | functions with results, pipelines, notebooks, agents |

Billing follows the [Serverless pricing page](https://docs.nebius.com/serverless/pricing-quotas): a running job or endpoint is billed for its compute and storage, and a stopped endpoint is not. A mounted bucket or filesystem is billed separately, also while the endpoint is stopped.

## Job

A job runs one command in a container, then stops. `create()` sends it once. `wait()` polls until it reaches a final state.

--8<-- "docs/includes/diagrams/job.md"

- The command's exit code decides the final state: `COMPLETED` for 0, `FAILED` for any other. `wait()` returns on `COMPLETED`, `FAILED`, `CANCELLED`, `ERROR` or `DELETING`. A failed job is data, not an exception: check `job.status`.
- `ERROR` means the platform ended the job: no capacity, a startup failure, the `timeout`, or a spot preemption.
- `get()` and `ns.jobs.get(id)` read the state. They change nothing.
- A preempted spot job ends in `ERROR`. `wait()` creates a new job, with a new id, up to `preemption_retries`. `job.id` becomes the new job's id.
- Start with [First job](first-job.md). Every call is in the [Jobs reference](../reference/jobs.md).

## Endpoint

An endpoint runs a server on a URL until you stop or delete it.

--8<-- "docs/includes/diagrams/endpoint.md"

- `RUNNING` means the container started, not that the server answers. `wait(probe="/v1/models")` waits until it does.
- A spot endpoint that is preempted goes to `STOPPED`.
- A `STOPPED` endpoint keeps its id and URL. `start()` runs it again.
- Start with [First endpoint](first-endpoint.md). Every call is in the [Endpoints reference](../reference/endpoints.md).

## Task run

A task runs a Python function or a bash script as a job. The run's arguments, record and result are files in the task bucket, so another process can reattach to it.

--8<-- "docs/includes/diagrams/task.md"

- `submit()` writes the arguments (`payload.json`) and the run record (`run.json`), then creates the job for attempt 1. The job writes `result.json`, or `outputs.bin` for a script, and `result()` reads it.
- `dry_run()` stops before anything is written or created, and shows the job a submit would start.
- A preempted spot job gets attempt 2, in the same run folder, up to `preemption_retries`. A function that raises, or a missing result, is never retried.
- `ns.tasks.get(run_id)` reattaches to a run from another process. It creates nothing.
- With `clone(key=...)`, the same key and arguments return the same run instead of starting a second job.
- Start with [First task](first-task.md). Every call is in the [Tasks reference](../reference/tasks.md).
