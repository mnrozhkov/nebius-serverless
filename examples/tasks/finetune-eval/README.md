<!-- --8<-- [start:intro] -->
# Fine-tune and evaluate with tasks

Prepares data on a CPU, fine-tunes `Qwen/Qwen2.5-0.5B` on an H100, evaluates on a GPU, and reports on a CPU. The steps pass files to each other through the task bucket, and project code goes to the jobs with `local_libs`. Runs as plain Python or as a Prefect flow.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:body] -->
## What this example does

| File | What it holds |
| --- | --- |
| [`pipeline.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/tasks/finetune-eval/pipeline.py) | The tasks, the pipeline and the command line. |
| [`lib/data.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/tasks/finetune-eval/lib/data.py) | `prepare_wikitext`: writes the training and held-out lines as JSON Lines files. |
| [`lib/evaluation.py`](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/tasks/finetune-eval/lib/evaluation.py) | `evaluate_adapter`: perplexity before and after fine-tuning, and a few continuations. |

| Step | Kind | Machine | What it does |
| --- | --- | --- | --- |
| `prepare` | function from `lib` | the smallest CPU machine | Writes `train.jsonl` (2,000 lines of wikitext-2's train split) and `heldout.jsonl` (200 lines of its validation split) to `$NS_OUTPUT_DIR`, and returns their paths. |
| `finetune` | bash script | H100 | Runs `axolotl train` on `train.jsonl`, read from the bucket mount, then copies the adapter to the run's folder. |
| `evaluate` | function from `lib` | H100 | Perplexity on `heldout.jsonl` with the adapter turned off and on, and three continuations from the fine-tuned model. |
| `report` | function | the smallest CPU machine | Prints the metrics and returns them with the model's path. |

**Files through `/ns`.** Every task's job mounts the task bucket at `/ns`, so a path one task returns is opened by the next as it is. `prepare` returns `/ns/…/train.jsonl`, and the fine-tune's Axolotl config points at that path.

**Project code with `local_libs`.** `prepare` and `evaluate` are functions from the package `lib`. `local_libs=["lib"]` sends the package to their jobs, and the jobs import the functions by name. `lib` imports `datasets`, `torch` and the rest inside its functions, so `pipeline.py` loads without them.

## Requirements

- A Nebius profile that can create jobs: see [Install and authenticate](https://mnrozhkov.github.io/nebius-serverless/quickstarts/install/).
- H100 quota in the project's region.
- Object Storage credentials to read the results: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or a profile in `~/.aws/credentials`.
- For `--mode prefect-local`: `pip install "nebius-serverless[prefect]"`, and `PREFECT_API_URL` set to the Prefect server's API address.

## Runtime and compute

| | |
| --- | --- |
| Jobs | 4: `prepare` and `report` on CPU, `finetune` and `evaluate` on an H100, on-demand: the task default |
| Image | `docker.io/axolotlai/axolotl:main-20260309-py3.11-cu128-2.9.1` for the first three; `python:3.12-slim-bookworm` for `report` |
| Disk | `500Gi` for the GPU jobs |
| Timeout | `30m` prepare, `2h` fine-tune, `1h` evaluate, `10m` report |

## Run it

From this folder, so that `import lib` finds the package:

```bash
python pipeline.py                        # plain Python on this machine
python pipeline.py --mode prefect-local   # a Prefect flow on this machine
```

## Expected output

Each task prints its job id and states as it runs. At the end:

```text
rows: 2000 train, 200 held out
perplexity: … before, … after
- '…'
model: tasks/finetune/<time>/files/model/ in the task bucket
```

The task bucket is `ns-workspace-<project id>`, so the model's S3 address is `s3://ns-workspace-<project id>/` followed by that path.

## How to adapt it

- Use your own data: change `prepare_wikitext` in `lib/data.py` to write your lines. The fine-tune and the evaluation read whatever files it returns.
- Train longer: raise `max_steps` in `CONFIG`.
- Add a step: write a function in `lib`, wrap it in an `ns.Task` with `local_libs=["lib"]`, and pass it a path an earlier step returned.

## Troubleshooting

- **Axolotl fails writing `debug.log`.** Keep `output_dir: /workspace/output` on the job's disk: Axolotl appends to its log, which the bucket mount doesn't support.
- **`ModuleNotFoundError: No module named 'lib'` on this machine.** Run `pipeline.py` from its folder.
<!-- --8<-- [end:body] -->
