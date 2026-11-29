"""A fine-tuning sweep as a pipeline of tasks: train, evaluate, pick.

The Axolotl fine-tune of ``examples/training/axolotl-sweep``, as tasks
instead of jobs, with an evaluation step and a pick at the end:

1. ``train``: a bash script that runs ``axolotl train`` with one config.
   One spot H100 job per config, all at the same time.
2. ``evaluate``: the perplexity of one trained adapter on wikitext-2's
   validation split, on a GPU job. Each one starts as soon as its
   training run has ended.
3. ``pick``: the config with the lowest perplexity, on a CPU job.

Run it from this folder::

    python sweep.py                        # plain Python on this machine
    python sweep.py --mode prefect-local   # a Prefect flow on this machine

It prints the best config and the S3 address of its adapter. Reading
results needs Object Storage credentials: ``AWS_ACCESS_KEY_ID`` and
``AWS_SECRET_ACCESS_KEY``, or a profile in ``~/.aws/credentials``.
``prefect-local`` also needs ``pip install "nebius-serverless[prefect]"``
and ``PREFECT_API_URL``.
"""

import argparse
import os

import nebius_serverless as ns
from nebius_serverless.integrations.prefect import PrefectFlow

EXPERIMENT = "axolotl-sweep"
IMAGE = "docker.io/axolotlai/axolotl:main-20260309-py3.11-cu128-2.9.1"
BASE_MODEL = "Qwen/Qwen2.5-0.5B"
MODES = ("local", "prefect-local")

# The API address of the Prefect server, read from the environment so
# that no server address is kept in this file.
PREFECT_API_URL = os.environ.get("PREFECT_API_URL")

# The Axolotl config every run shares: QLoRA on 2,000 wikitext-2 lines
# for 30 steps. The output stays on the job's own disk: Axolotl appends
# to a log file there, which the bucket mount doesn't support. ``train``
# copies it to the run's folder when training ends.
BASE_CONFIG = {
    "base_model": BASE_MODEL,
    "load_in_4bit": True,
    "adapter": "qlora",
    "datasets": [
        {
            "path": "Salesforce/wikitext",
            "name": "wikitext-2-raw-v1",
            "split": "train[:2000]",
            "type": "completion",
            "field": "text",
        }
    ],
    "sequence_len": 128,
    "micro_batch_size": 1,
    "gradient_accumulation_steps": 1,
    "max_steps": 30,
    "val_set_size": 0,
    "logging_steps": 5,
    "output_dir": "/workspace/output",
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

# What each run changes. One spot H100 job per entry; ``lora_alpha`` is
# twice ``lora_r`` in each.
SWEEP = [
    {"name": "lr-2e-4-r8", "learning_rate": 2e-4, "lora_r": 8},
    {"name": "lr-1e-4-r16", "learning_rate": 1e-4, "lora_r": 16},
    {"name": "lr-5e-5-r16", "learning_rate": 5e-5, "lora_r": 16},
]

# A bash script. The config arrives as JSON text in ``inputs[config]``;
# JSON is also YAML, so Axolotl reads it as is. What the script sets in
# ``outputs`` comes back as a dict of strings.
train = ns.Task(
    name="axolotl-train",
    image=IMAGE,
    gpu="h100",  # spot: the default on a GPU machine
    disk="500Gi",
    # A preempted job is created again once. Training is short, so the
    # new attempt starts over.
    preemption_retries=1,
    timeout="2h",
    inputs=["name", "config"],
    command="""
    printf '%s\\n' "${inputs[config]}" > /workspace/config.yaml
    axolotl train /workspace/config.yaml
    mkdir -p "$NS_OUTPUT_DIR/model"
    cp -r /workspace/output/. "$NS_OUTPUT_DIR/model"
    cp /workspace/config.yaml "$NS_OUTPUT_DIR/config.yaml"
    outputs[name]="${inputs[name]}"
    outputs[model]="$NS_OUTPUT_DIR/model"
    outputs[run]="$NS_TASK_RUN"
    """,
)


def perplexity(
    trained: dict[str, str], base_model: str, rows: int = 200
) -> dict[str, object]:
    """Perplexity of one adapter on wikitext-2's validation split.

    Runs in the job, so it imports there. ``trained`` is what ``train``
    returned. Lower is better.
    """
    import math

    import torch
    from datasets import load_dataset
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForCausalLM.from_pretrained(
        base_model, torch_dtype=torch.bfloat16
    ).to("cuda")
    model = PeftModel.from_pretrained(model, trained["model"]).eval()
    split = load_dataset(
        "Salesforce/wikitext", "wikitext-2-raw-v1", split="validation"
    )
    texts = [text for text in split["text"] if text.strip()][:rows]
    loss_sum, tokens = 0.0, 0
    with torch.no_grad():
        for text in texts:
            ids = tokenizer(
                text, return_tensors="pt", truncation=True, max_length=128
            ).input_ids.to("cuda")
            if ids.shape[1] < 2:
                continue
            loss = model(input_ids=ids, labels=ids).loss.item()
            loss_sum += loss * (ids.shape[1] - 1)
            tokens += ids.shape[1] - 1
    mean = loss_sum / tokens
    return {
        **trained,
        "eval_loss": round(mean, 4),
        "perplexity": round(math.exp(mean), 2),
    }


# On a spot H100. A preempted evaluation runs again from the start.
evaluate = ns.Task(
    perplexity,
    name="evaluate",
    image=IMAGE,
    gpu="h100",
    preemption_retries=1,
    disk="500Gi",
    timeout="1h",
)


def pick_best(
    scores: list[dict[str, object]], sweep: list[dict[str, object]]
) -> dict[str, object]:
    """Print each run's perplexity; return the best run and its config."""
    for score in sorted(scores, key=lambda score: score["perplexity"]):
        print(f"{score['name']}: perplexity {score['perplexity']}")
    best = min(scores, key=lambda score: score["perplexity"])
    config = next(run for run in sweep if run["name"] == best["name"])
    return {**best, "config": config}


# A self-contained function on a public image and the smallest CPU machine.
pick = ns.Task(
    pick_best,
    name="pick-best",
    image="python:3.12-slim-bookworm",
    timeout="10m",
)


def pipeline() -> dict[str, object]:
    """Train each config, evaluate each adapter, and return the best.

    With Prefect, this function's source is what runs as the flow. From
    outside its body it uses only tasks and constants with JSON values.
    """
    # One spot H100 job per config, all at the same time.
    training = [
        train.submit(
            name=run["name"],
            config={
                **BASE_CONFIG,
                "learning_rate": run["learning_rate"],
                "lora_r": run["lora_r"],
                "lora_alpha": 2 * run["lora_r"],
            },
        )
        for run in SWEEP
    ]

    # Each evaluation starts as soon as its training run has ended.
    scores = [
        evaluate.submit(trained=run, base_model=BASE_MODEL)
        for run in training
    ]

    return pick(scores=scores, sweep=SWEEP)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the Axolotl sweep as a pipeline of tasks."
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
        best = pipeline()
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
        best = run.result()

    # The run id leads to the run's folder in the bucket; reading it
    # creates nothing.
    folder = ns.tasks.get(best["run"]).output_uri
    print(f"best: {best['name']}, perplexity {best['perplexity']}")
    print(f"config: {best['config']}")
    print(f"adapter: {folder}model/")


if __name__ == "__main__":
    main()
