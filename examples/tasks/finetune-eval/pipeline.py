"""Fine-tune, then evaluate: a pipeline of tasks on CPU and GPU machines.

Each step runs on the machine it needs, and the steps pass files to
each other through the task bucket, which every task's job mounts at
``/ns``:

1. ``prepare``: writes the training and held-out lines, on a CPU job.
2. ``finetune``: QLoRA on ``Qwen/Qwen2.5-0.5B`` with Axolotl, on a spot
   H100 job. It reads the training file ``prepare`` wrote.
3. ``evaluate``: perplexity on the held-out lines, before and after
   fine-tuning, on a GPU job.
4. ``report``: the metrics and the model's path, on a CPU job.

``prepare`` and ``evaluate`` are functions from the local package
``lib``, sent to their jobs with ``local_libs=["lib"]``. Run it from
this folder, so that ``import lib`` finds it::

    python pipeline.py                        # plain Python on this machine
    python pipeline.py --mode prefect-local   # a Prefect flow on this machine

Reading results needs Object Storage credentials: ``AWS_ACCESS_KEY_ID``
and ``AWS_SECRET_ACCESS_KEY``, or a profile in ``~/.aws/credentials``.
``prefect-local`` also needs ``pip install "nebius-serverless[prefect]"``
and ``PREFECT_API_URL``.
"""

import argparse
import os

from lib.data import prepare_wikitext
from lib.evaluation import evaluate_adapter

import nebius_serverless as ns
from nebius_serverless.integrations.prefect import PrefectFlow

EXPERIMENT = "finetune-eval"
IMAGE = "docker.io/axolotlai/axolotl:main-20260309-py3.11-cu128-2.9.1"
BASE_MODEL = "Qwen/Qwen2.5-0.5B"
MODES = ("local", "prefect-local")

# The API address of the Prefect server, read from the environment so
# that no server address is kept in this file.
PREFECT_API_URL = os.environ.get("PREFECT_API_URL")

# The Axolotl config, without its dataset: the pipeline adds the file
# that ``prepare`` wrote. The output stays on the job's own disk: Axolotl
# appends to a log file there, which the bucket mount doesn't support.
CONFIG = {
    "base_model": BASE_MODEL,
    "load_in_4bit": True,
    "adapter": "qlora",
    "sequence_len": 128,
    "micro_batch_size": 1,
    "gradient_accumulation_steps": 1,
    "learning_rate": 2e-4,
    "max_steps": 30,
    "val_set_size": 0,
    "logging_steps": 5,
    "output_dir": "/workspace/output",
    "lora_r": 8,
    "lora_alpha": 16,
    "lora_dropout": 0.05,
    "lora_target_modules": [
        "q_proj",
        "k_proj",
        "v_proj",
        "o_proj",
        "gate_proj",
        "up_proj",
        "down_proj",
    ],
}

# A function from the package ``lib``, on the smallest CPU machine. The
# Axolotl image has the ``datasets`` library it uses.
prepare = ns.Task(
    prepare_wikitext,
    name="prepare-data",
    image=IMAGE,
    local_libs=["lib"],
    timeout="30m",
)

# A bash script on a spot H100. The config arrives as JSON text, which
# Axolotl reads as YAML. Training writes to the job's disk, then the
# script copies the adapter to the run's folder in the bucket.
finetune = ns.Task(
    name="finetune",
    image=IMAGE,
    gpu="h100",  # spot: the default on a GPU machine
    disk="500Gi",
    # A preempted job is created again once. Training is short, so the
    # new attempt starts over.
    preemption_retries=1,
    timeout="2h",
    inputs=["config"],
    command="""
    printf '%s\\n' "${inputs[config]}" > /workspace/config.yaml
    axolotl train /workspace/config.yaml
    mkdir -p "$NS_OUTPUT_DIR/model"
    cp -r /workspace/output/. "$NS_OUTPUT_DIR/model"
    outputs[model]="$NS_OUTPUT_DIR/model"
    outputs[run]="$NS_TASK_RUN"
    """,
)

# A function from ``lib`` on a spot H100. A preempted evaluation runs
# again from the start.
evaluate = ns.Task(
    evaluate_adapter,
    name="evaluate",
    image=IMAGE,
    local_libs=["lib"],
    gpu="h100",
    preemption_retries=1,
    disk="500Gi",
    timeout="1h",
)


def summarize(
    data: dict[str, object], scores: dict[str, object]
) -> dict[str, object]:
    """Print the metrics; return them with the model's path."""
    base = scores["perplexity_base"]
    tuned = scores["perplexity_tuned"]
    print(f"rows: {data['train_rows']} train, {data['heldout_rows']} held out")
    print(f"perplexity: {base} before, {tuned} after")
    for sample in scores["samples"]:
        print(f"- {sample['text']!r}")
    return {
        "model": scores["model"],
        "run": scores["run"],
        "perplexity": {"base": base, "tuned": tuned},
        "train_rows": data["train_rows"],
        "heldout_rows": data["heldout_rows"],
        "samples": scores["samples"],
    }


# A self-contained function on a public image and the smallest CPU machine.
report = ns.Task(
    summarize,
    name="report",
    image="python:3.12-slim-bookworm",
    timeout="10m",
)


def pipeline() -> dict[str, object]:
    """Prepare, fine-tune, evaluate and report; return the report.

    With Prefect, this function's source is what runs as the flow. From
    outside its body it uses only tasks and constants with JSON values.
    """
    data = prepare.submit(train_rows=2000, heldout_rows=200).result()

    # Axolotl reads the training file from the bucket mount, where
    # ``prepare`` wrote it.
    trained = finetune.submit(
        config={
            **CONFIG,
            "datasets": [
                {
                    "path": data["train"],
                    "ds_type": "json",
                    "type": "completion",
                    "field": "text",
                }
            ],
        }
    )

    # Starts when the fine-tune has ended, with its result in its place.
    scores = evaluate.submit(
        trained=trained, base_model=BASE_MODEL, heldout=data["heldout"]
    )
    return report(data=data, scores=scores)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fine-tune, then evaluate, as a pipeline of tasks."
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="local",
        help=(
            "local: plain Python here; prefect-local: a Prefect flow "
            "here (default: %(default)s)"
        ),
    )
    mode = parser.parse_args().mode

    if mode == "local":
        result = pipeline()
    else:
        flow = PrefectFlow(
            pipeline,
            flow_name=EXPERIMENT,
            api_url=PREFECT_API_URL,
            remote_job=False,
        )
        run = flow.submit()
        if run.flow_run_url:
            print(f"Prefect: {run.flow_run_url}")
        result = run.result()

    # The run id leads to the run's folder in the bucket; reading it
    # creates nothing.
    folder = ns.tasks.get(result["run"]).output_uri
    print(f"model: {folder}model/")


if __name__ == "__main__":
    main()
