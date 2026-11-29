--8<-- "examples/tasks/finetune-eval/README.md:intro"

[View example files ↗](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/tasks/finetune-eval) · [Related reference: Tasks →](../reference/tasks.md)
{ .ns-actions }

```mermaid
flowchart LR
    prepare["prepare<br>CPU"] -- "train.jsonl in /ns" --> finetune["finetune<br>spot H100"]
    finetune -- "adapter in /ns" --> evaluate["evaluate<br>spot H100"]
    prepare -- "heldout.jsonl in /ns" --> evaluate
    evaluate --> report["report<br>CPU"]
```

--8<-- "examples/tasks/finetune-eval/README.md:body"

## Source

```python title="pipeline.py"
--8<-- "examples/tasks/finetune-eval/pipeline.py"
```

??? example "lib/data.py"

    ```python
    --8<-- "examples/tasks/finetune-eval/lib/data.py"
    ```

??? example "lib/evaluation.py"

    ```python
    --8<-- "examples/tasks/finetune-eval/lib/evaluation.py"
    ```
