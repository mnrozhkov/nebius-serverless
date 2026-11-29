"""Prepare the dataset: training and held-out lines as JSON Lines files."""

import json
import os
from pathlib import Path


def prepare_wikitext(
    train_rows: int = 2000, heldout_rows: int = 200
) -> dict[str, object]:
    """Write wikitext-2 lines for training and for evaluation.

    Runs in a CPU job. Writes ``train.jsonl`` (from the train split) and
    ``heldout.jsonl`` (from the validation split) to ``$NS_OUTPUT_DIR``,
    and returns their paths. Every task's job mounts the bucket at the
    same path, so the next tasks open these paths as they are.
    """
    from datasets import load_dataset

    folder = Path(os.environ["NS_OUTPUT_DIR"])
    data = load_dataset("Salesforce/wikitext", "wikitext-2-raw-v1")
    result: dict[str, object] = {}
    for name, split, rows in (
        ("train", "train", train_rows),
        ("heldout", "validation", heldout_rows),
    ):
        lines = [text for text in data[split]["text"] if text.strip()][:rows]
        path = folder / f"{name}.jsonl"
        # One write per file: the bucket mount takes whole files.
        path.write_text(
            "".join(json.dumps({"text": line}) + "\n" for line in lines)
        )
        result[name] = str(path)
        result[f"{name}_rows"] = len(lines)
    return result
