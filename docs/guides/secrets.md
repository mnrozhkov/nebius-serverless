# Secrets and private images

Keep tokens in SecretStash instead of `env`. The ids below are placeholders.

```python
job = ns.Job(
    command=["python", "train.py", "--config", "config.yaml"],
    image="registry.example.com/team/trainer:1.4",
    gpu="h100",
    timeout="24h",
    pricing="spot",
    spot_policy="pricingpolicy-...",
    restart_attempts=3,
    working_dir="/workspace",
    env={"WANDB_MODE": "offline"},  # (1)!
    secrets={"HF_TOKEN": "mbsec-...", "WANDB_API_KEY": "mbsecver-..."},  # (2)!
    registry_secret="mbsecver-...",  # (3)!
    volumes=["s3://my-data:/workspace/data:ro"],
)
print(job.dry_run())  # (4)!
```

1.  Plain values. They are sent on create and left out of dry-run descriptions and exception text. Do not put tokens here.
2.  Env name to SecretStash id: a secret id (`mbsec-…`, the latest version) or a version id (`mbsecver-…`). The container gets the payload entry whose key matches the name, or the first entry. Names must not repeat an `env` key.
3.  A secret **version** id for a private image registry. Its payload must have `REGISTRY_USERNAME` and `REGISTRY_PASSWORD`. A secret id (`mbsec-…`) raises `ValidationError` here, because the API pins registry credentials to one version.
4.  The description shows secret ids, never values. Secret values never reach the client.

## Tasks: `ns.Secret`

A task takes `secrets=[...]`, a list of `ns.Secret` in three forms:

```python
import os
import nebius_serverless as ns

mlflow = ns.Secret.existing(name="mlflow")  # (1)!
aws = ns.Secret.from_file("~/.aws/credentials", at="/root/.aws/credentials")  # (2)!
hf = ns.Secret.from_value(os.environ["HF_TOKEN"], env="HF_TOKEN")  # (3)!

train = ns.Task(train_fn, image=image, secrets=[mlflow, aws, hf])
```

1.  A secret already in SecretStash, by `name`, `id` or `version`. Each payload key becomes an env var of that name, pinned to a version; with `at=`, a one-entry secret becomes a file.
2.  A local file, at most 64 KiB, becomes a read-only file at `at` in the job. It is read each time a job is created.
3.  A value becomes the env var `env`. It reaches the job as an injected file under `/var/run/ns/env/`, and the task's runner sets the env var before your code runs, so it is not in the job's env and the console does not show it.

`from_file` and `from_value` store nothing: no SecretStash secret, nothing in the task bucket or a task record, and `repr()` never shows a value. A remote flow gets its tasks' local secrets as injected files of its own (`/var/run/ns/relay/`) and passes them on. The content is part of each job's request, readable only with the job's secret view, and stays in those job records. So:

| | `from_file`, `from_value` | `existing` |
| --- | --- | --- |
| Setup | none | put the secret into SecretStash first |
| Where copies live | every job that used it | SecretStash, and the jobs that used it |
| Rotate or revoke | not in old job records | replace or delete the version |

Use `from_file` and `from_value` for your own, short-lived or development credentials; use `existing` for shared secrets you need to rotate. Two secrets giving the same env var or file are refused.

A plain job takes version ids: `ns.Secret.existing(name="mlflow").resolve()` returns `{ENV: version id}`, the form `JobSpec(secrets=...)` takes.

## Endpoints

An endpoint takes the same `working_dir`, `secrets`, `registry_secret`, and `spot_policy`. `token_secret` reads the bearer token from a secret whose payload has `AUTH_TOKEN`, so the token stays the same across creates. `Endpoint.token` is then `None`; clients read the token from SecretStash.

```python
endpoint = ns.Endpoint(
    image="vllm/vllm-openai:v0.19.1",
    port=8000,
    gpu="h100",
    token_secret="mbsec-...",
    secrets={"HF_TOKEN": "mbsec-..."},
)
```

## In YAML

The same keys work in YAML documents. A `token` key is rejected, because YAML files are often committed: use `token_secret`.

```yaml
schema_version: 1
kind: job
image: registry.example.com/team/trainer:1.4
command: ["python", "train.py"]
gpu: h100
timeout: 24h
pricing: spot
restart_attempts: 3
working_dir: /workspace
secrets:
  HF_TOKEN: mbsec-...
registry_secret: mbsecver-...
```
