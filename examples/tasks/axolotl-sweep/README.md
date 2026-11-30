<!-- --8<-- [start:intro] -->
# Fine-tuning sweep with tasks

Fine-tunes `Qwen/Qwen2.5-0.5B` with three Axolotl configs at once, measures each adapter's perplexity, and picks the best. Every step is an `ns.Task`, and the pipeline runs as plain Python or as a Prefect flow.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:body] -->
## What this example does

[`sweep.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/tasks/axolotl-sweep/sweep.py) holds the tasks, the pipeline and the command line. It is the [Jobs version of the sweep](https://mnrozhkov.github.io/nebius-serverless/training/axolotl-sweep/) as tasks, with an evaluation and a pick added:

| Step | Kind | Machine | What it does |
| --- | --- | --- | --- |
| `train` | bash script | spot H100, one per config | Runs `axolotl train` with one config, then copies the adapter to the run's folder. Returns its name, the adapter's path and the run id. |
| `evaluate` | function | spot H100, one per adapter | The adapter's perplexity on 200 lines of wikitext-2's validation split. Starts as soon as its training has ended. |
| `pick` | function | the smallest CPU machine | Prints every run's perplexity and returns the best run with its config. |

The configs are data in the script: `BASE_CONFIG`, and the learning rate and LoRA rank of each run in `SWEEP`. Each one reaches its job as an argument, so nothing is uploaded by hand. A path one task returns is opened by the next as it is: every task's job mounts the task bucket at `/ns`.

## Requirements

- A Nebius profile that can create jobs: see [Install and authenticate](https://mnrozhkov.github.io/nebius-serverless/quickstarts/install/).
- Spot quota for three H100 jobs at the same time.
- Object Storage credentials to read the results: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or a profile in `~/.aws/credentials`.
- For `--mode prefect-local`: `pip install "nebius-serverless[prefect]"`, and `PREFECT_API_URL` set to the Prefect server's API address.

## Runtime and compute

| | |
| --- | --- |
| Jobs | 3 training, 3 evaluation, 1 pick |
| Machine | `gpu="h100"` for training and evaluation, spot (the default on a GPU). The pick runs on CPU |
| Image | `docker.io/axolotlai/axolotl:main-20260309-py3.11-cu128-2.9.1`; the pick uses `python:3.12-slim-bookworm` |
| Disk | `500Gi` for the GPU jobs |
| Timeout | `2h` per training job, `1h` per evaluation |

## Run it

From this folder:

```bash
python sweep.py                        # plain Python on this machine
python sweep.py --mode prefect-local   # a Prefect flow on this machine
```

## Expected output

Each task prints its job id and states as it runs. At the end, the perplexity of each run, best first, then:

```text
best: lr-1e-4-r16, perplexity …
config: {'name': 'lr-1e-4-r16', 'learning_rate': 0.0001, 'lora_r': 16}
adapter: s3://ns-workspace-<project id>/tasks/axolotl-train/<time>/files/model/
```

In Prefect mode the link to the flow run comes first, and the runs' folders are under `flows/axolotl-sweep/`.

## How to adapt it

- Add a run: add an entry to `SWEEP`. Each entry is one training job and one evaluation job.
- Change what every run shares in `BASE_CONFIG`, such as `max_steps` or the dataset.
- Use another base model: change `BASE_MODEL`. The evaluation loads the same model under the adapter.

## Troubleshooting

- **Axolotl fails writing `debug.log`.** Keep `output_dir: /workspace/output` on the job's disk: Axolotl appends to its log, which the bucket mount doesn't support. `train` copies the output to the bucket when training ends.
- **A training job ends in `ERROR` with `Preempted` or `NotEnoughResources`.** It is created again as the next attempt, until the task's `timeout` (all attempts together) runs out, and training starts over. Raise `timeout` for longer runs.
- **A run waits in `PROVISIONING`.** The project may not have spot capacity or quota for three H100s at once.
<!-- --8<-- [end:body] -->
