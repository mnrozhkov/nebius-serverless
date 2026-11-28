```mermaid
stateDiagram-v2
    %% states: job
    state "PROVISIONING<br>IMAGE_PULLING<br>STARTING" as Starting
    state "COMPLETED<br>FAILED" as Ended
    [*] --> Starting: create()
    Starting --> RUNNING
    RUNNING --> Ended: exits
    RUNNING --> CANCELLING: cancel()
    CANCELLING --> CANCELLED
    Starting --> ERROR: no capacity
    RUNNING --> ERROR: timeout, preempted
    ERROR --> Starting: preempted, wait()
```
