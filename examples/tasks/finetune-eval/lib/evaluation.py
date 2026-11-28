"""Evaluate a trained adapter against its base model."""

import json
import math
from pathlib import Path


def evaluate_adapter(
    trained: dict[str, str],
    base_model: str,
    heldout: str,
    samples: int = 3,
) -> dict[str, object]:
    """Perplexity on the held-out lines, before and after fine-tuning.

    Runs in a GPU job. ``trained`` is what the fine-tune returned, and
    ``heldout`` the file ``prepare_wikitext`` wrote. Also returns a few
    continuations from the fine-tuned model, to read next to the numbers.
    """
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    texts = [
        json.loads(line)["text"]
        for line in Path(heldout).read_text().splitlines()
    ]
    tokenizer = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForCausalLM.from_pretrained(
        base_model, torch_dtype=torch.bfloat16
    ).to("cuda")
    model = PeftModel.from_pretrained(model, trained["model"]).eval()

    def mean_loss() -> float:
        loss_sum, tokens = 0.0, 0
        for text in texts:
            ids = tokenizer(
                text, return_tensors="pt", truncation=True, max_length=128
            ).input_ids.to("cuda")
            if ids.shape[1] < 2:
                continue
            loss = model(input_ids=ids, labels=ids).loss.item()
            loss_sum += loss * (ids.shape[1] - 1)
            tokens += ids.shape[1] - 1
        return loss_sum / tokens

    with torch.no_grad():
        with model.disable_adapter():
            base = mean_loss()
        tuned = mean_loss()
        continuations = []
        for text in texts[:samples]:
            prompt = " ".join(text.split()[:8])
            ids = tokenizer(prompt, return_tensors="pt").input_ids.to("cuda")
            out = model.generate(
                input_ids=ids, max_new_tokens=30, do_sample=False
            )
            continuations.append(
                {"prompt": prompt, "text": tokenizer.decode(out[0])}
            )
    return {
        "model": trained["model"],
        "run": trained["run"],
        "perplexity_base": round(math.exp(base), 2),
        "perplexity_tuned": round(math.exp(tuned), 2),
        "samples": continuations,
    }
