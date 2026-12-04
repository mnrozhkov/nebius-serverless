```mermaid
%%{init: {"sequence": {"width": 90, "actorMargin": 30}}}%%
sequenceDiagram
    participant You
    participant Bucket
    participant Job
    You->>Bucket: submit(): code, payload
    You->>Job: create the job
    Job->>Bucket: result.json, files/
    You->>Bucket: result() reads it
    Note over You,Job: preempted or no capacity: a new job, the next attempt, until the timeout
```
