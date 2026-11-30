```mermaid
%%{init: {"sequence": {"width": 90, "actorMargin": 30}}}%%
sequenceDiagram
    participant You
    participant Bucket
    participant Job
    Note over You: dry_run() stops here
    You->>Bucket: submit(): payload, run.json
    You->>Job: create attempt 1
    Job->>Bucket: result.json
    You->>Bucket: result() reads it
    Note over Bucket,Job: preempted: attempt 2
    Note over You,Bucket: tasks.get(run_id): no create
    Note over You,Bucket: same key: same run
```
