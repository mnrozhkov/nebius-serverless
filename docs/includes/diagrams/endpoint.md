```mermaid
stateDiagram-v2
    %% states: endpoint
    state "PROVISIONING<br>IMAGE_PULLING<br>STARTING" as Starting
    [*] --> Starting: create()
    Starting --> RUNNING
    Starting --> ERROR: no capacity
    RUNNING --> STOPPING: stop()
    STOPPING --> STOPPED
    RUNNING --> STOPPED: preempted
    STOPPED --> Starting: start()
    RUNNING --> DELETING: delete()
    STOPPED --> DELETING: delete()
    ERROR --> DELETING: delete()
    DELETING --> [*]
```
