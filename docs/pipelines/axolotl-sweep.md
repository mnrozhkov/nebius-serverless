--8<-- "examples/tasks/axolotl-sweep/README.md:intro"

[View example files ↗](https://github.com/mnrozhkov/nebius-serverless/tree/main/examples/tasks/axolotl-sweep) · [Related reference: Tasks →](../reference/tasks.md)
{ .ns-actions }

```mermaid
flowchart LR
    t1["train lr-2e-4-r8<br>spot H100"] --> e1["evaluate<br>spot H100"]
    t2["train lr-1e-4-r16<br>spot H100"] --> e2["evaluate<br>spot H100"]
    t3["train lr-5e-5-r16<br>spot H100"] --> e3["evaluate<br>spot H100"]
    e1 & e2 & e3 --> pick["pick<br>CPU"]
```

--8<-- "examples/tasks/axolotl-sweep/README.md:body"

## Source

```python title="sweep.py"
--8<-- "examples/tasks/axolotl-sweep/sweep.py"
```
