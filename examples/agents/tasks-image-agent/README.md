<!-- --8<-- [start:intro] -->
# An image agent with a task

A [Pydantic AI](https://pydantic.dev/docs/ai/) agent picks the keyframe for a video ad. It writes up to four prompts, and one task makes all the images in one GPU job on a spot H100. The job stops by itself. The agent looks at small previews and picks one.

It follows lessons 2.2 and 2.3 of the course *Production AI agents for media generation* ("keyframe options in one Job"), with `ns.Task` in place of the course's CLI wrappers.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:body] -->
## What this example does

- [`tools.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/agents/tasks-image-agent/tools.py) has the task and the GPU tool. It uses the library only, with no agent framework.
- [`agent.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/agents/tasks-image-agent/agent.py) has the model, `view_image`, the agent, and `run_agent`.

**The task.** `generate_images(prompts)` runs in the job on the course's worker image, which has Sana. It loads Sana once, writes `image-<i>.png` to `$NS_OUTPUT_DIR`, and returns the file names, the model load time, the time of each image, and a JPEG preview of each image, at most 512 px. The full PNGs stay in the run's folder in the task bucket, at `run.output_uri`.

| Tool | What it does | Library calls |
| --- | --- | --- |
| `generate_keyframe_options(prompts)` | At most 4 prompts, capped in code. A dry run checks the call first, so a bad call returns an error to the agent and starts nothing. A caller key derived from the prompts makes a retried tool call reattach to its run instead of starting a second job. Waits for the job and returns the previews' paths. | `generate.dry_run(prompts)`, `generate.clone(key=...).submit(prompts).result()` |
| `view_image(path)` | Sends a preview to the model. | none |

**Who decides what.** The agent decides what to generate and when. Our code decides everything that costs money: the image, the GPU, at most four prompts per job, and the caller key.

**Retries.** The same prompts give the same caller key, and so the same run: a retried tool call, or the same prompts in a later run, returns that run's images and starts no job. A run that failed is returned as it is, so the agent gets the same error: change the prompts to try again. A spot job that is preempted, or that Nebius has no capacity for, is created again as the next attempt of the same run, until the task's `timeout` runs out.

**Cleanup.** When the agent run breaks, `run_agent` cancels the task runs that haven't ended. A run that ended is left alone. The run id is printed at submit. After a crash, `ns.tasks.get("<run id>")` reconnects to it.

## Requirements

- A Nebius profile that can create jobs: see [Install and authenticate](https://mnrozhkov.github.io/nebius-serverless/quickstarts/install/).
- Spot H100 quota in the project's region.
- Object Storage credentials, to read results: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or a profile in `~/.aws/credentials`. The first task run creates the project's task bucket, `ns-workspace-<project id>`.
- A [Nebius Token Factory](https://docs.tokenfactory.nebius.com/quickstart) API key, for the agent's model, `zai-org/GLM-5.3-Flash`. It reads images, which `view_image` needs.

## Runtime and compute

| | |
| --- | --- |
| Machine | `gpu="h100"`, spot, one preemption retry |
| Image | `docker.io/mnrozhkov/santa-worker:v0.1.0`: the course's worker, with Sana and Wan2.2 in `/app` |
| Timeout | 1 hour |
| Disk | `500Gi` |

A job bills only while it runs. Most of it is the start and the model load, paid once for all the prompts in the call.

## Run it

In this folder, in a virtual environment:

```bash
pip install -r requirements.txt
cp .env.example .env   # then set NEBIUS_API_KEY
python agent.py "a desk lamp, a person working from home, dusk"
```

Each tool call is printed:

```text
TOOL CALL (tasks_image_agent): generate_keyframe_options({"prompts": ["...", "...", "...", "..."]})
TOOL CALL (tasks_image_agent): view_image({"path": "out/k-.../preview-0.jpg"})
TOOL CALL (tasks_image_agent): view_image({"path": "out/k-.../preview-1.jpg"})
```

Press Ctrl-C while the job runs: the run stops, and `run_agent` cancels the job.

## Check that nothing is left

```bash
nebius ai job list
```

No job of the run should be `RUNNING`. The run folders stay in the task bucket, under `tasks/generate-images/`. Delete the ones you no longer need with an S3 client.

## Licenses

- Sana: [license placeholder]
- Wan2.2, also in the worker image and not used here: [license placeholder]

## Common failures

| Symptom | Cause | Fix |
| --- | --- | --- |
| `KeyError: 'NEBIUS_API_KEY'` | No Token Factory key | Set it in `.env` |
| `AccessError` about S3 credentials | No Object Storage key on this machine | Set `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` |
| `TaskFailed` with a traceback from the job | The function failed in the job | Read `remote_traceback`, or `nebius ai job logs <job-id>` |
| `TaskFailed`: preempted, budget used up | The spot GPU was taken back twice | Call again with other prompts, or later |
<!-- --8<-- [end:body] -->
