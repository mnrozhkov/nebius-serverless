# Set up a project

What a project needs, once, before a team runs ns in it: who may do what,
a service account for pipelines, the shared secrets, and an account for
image pushes. An admin of the project runs these steps; afterwards each
developer only needs to [install and sign in](../quickstarts/install.md).
For a one-page picture of the accounts, groups and tokens, see
[How ns signs in](https://github.com/mnrozhkov/nebius-serverless/blob/main/examples/secrets/auth_overview.md).

The script makes the accounts, their groups and the registry. You add the
people (step 2) and the shared secrets (step 3) after it:

```bash
examples/setup/new_project.sh project-…
```

It makes two service accounts, `ns-pipeline` and `image-pusher`, and three
groups. People stay editors of the project, and are admins of the two
accounts only:

| Group | Members | Role |
| --- | --- | --- |
| `ns-pipeline-users` | people who run pipelines | `admin` on the two accounts |
| `ns-pipeline-runners` | `ns-pipeline` | `editor` on the project |
| `ns-image-pushers` | `image-pusher` | `registry.editor` on `generated-images` |

It is safe to run again, also on a project that is set up in part: it
keeps what exists and makes only what is missing. At the end it prints the
commands that add a person and give `ns-pipeline` a secret. It makes no keys: [`ns.login`](../reference/session.md#login) asks
for tokens of the accounts as the person who signs in.
The names it gives are the same in every project (`ns-pipeline`,
`image-pusher`), so code changes only its project.
The steps below say what it does, one by one. The commands use the Nebius
CLI and `jq`. Set the project once:

```bash
PROJECT=project-…            # nebius iam project list
```

!!! note "Why each piece"
    ns runs everything as **one identity per process**, set by `ns.login`.
    Jobs have no identity: they get only the secrets they are given. So a
    project needs an identity for pipelines (a service account), the
    secrets those pipelines use, and the rights to read them.

## Overview

| Step | What | Needed for |
| --- | --- | --- |
| 1 | Developers can create jobs | everything |
| 2 | The pipeline service account `ns-pipeline` | `ns.login(project=…)`, remote flows, CI |
| 3 | Shared secrets, readable per secret | MLflow, Prefect, tokens your tasks use |
| 4 | `image-pusher` | image builds (without it they are refused, unless `use_personal_token=True`) |
| 5 | Check it | — |

Grant everything **on the project or on one resource, never the tenant**.
Nebius grants rights to groups: an access permit is *(group, role,
resource)*.

## 1. Developers

People who run ns need `editor` on the project (Serverless AI has no
narrower role). Most have it already, for example through a tenant group
such as `editors`. If someone does not, give it the way your tenant gives
people access to projects; the script leaves that to you.

Nothing else is needed for the task bucket: ns reads and writes it with
the signed-in identity's token, so nobody needs an Object Storage access
key.

## 2. A service account for pipelines

Remote flows, long runs and CI run as a service account. A remote flow
started as a person carries their own token in its job, with a warning. That
token expires about 12 hours after their sign-in, and every editor of the
project can read it there.

```bash
SA=$(nebius iam service-account create --parent-id $PROJECT --name ns-pipeline \
  --format json | jq -r .metadata.id)
RUNNERS=$(nebius iam group create --parent-id $PROJECT --name ns-pipeline-runners \
  --format json | jq -r .metadata.id)
nebius iam group-membership create --parent-id $RUNNERS --member-id $SA
nebius iam access-permit create --parent-id $RUNNERS --resource-id $PROJECT --role editor
```

**Who may sign in as it.** `ns.login(project=…)` asks for tokens of the
account as the person who calls it. That needs `admin` on the account
itself, not on the project:

```bash
USERS=$(nebius iam group create --parent-id $PROJECT --name ns-pipeline-users \
  --format json | jq -r .metadata.id)
nebius iam access-permit create --parent-id $USERS --resource-id $SA --role admin
nebius iam group-membership create --parent-id $USERS --member-id useraccount-…   # each person
```

Such a token ends with the person's own Nebius login, at most 12 hours
after they signed in, and so does a flow started with it. For a longer
flow, an admin of the project signs in with
`ns.login(project=…, pipeline_key_expiry="72h")`, which makes a temporary
key. `admin` on the account alone is not enough for that.

## 3. Shared secrets

Keep values that a team shares, or that must be rotated, in SecretStash.
Each key becomes an env var of that name in a task's job. Store them as
text (`string_value`): a job gets env vars from text entries only.

```bash
MLFLOW=$(nebius secretstash secret create --parent-id $PROJECT --name mlflow \
  --secret-version-payload '[
    {"key": "MLFLOW_TRACKING_URI", "string_value": "https://…"},
    {"key": "MLFLOW_TRACKING_USERNAME", "string_value": "…"},
    {"key": "MLFLOW_TRACKING_PASSWORD", "string_value": "…"}]' \
  --format json | jq -r .metadata.id)
PREFECT=$(nebius secretstash secret create --parent-id $PROJECT --name prefect \
  --secret-version-payload '[
    {"key": "PREFECT_API_URL", "string_value": "https://…/api"},
    {"key": "PREFECT_API_AUTH_STRING", "string_value": "user:password"}]' \
  --format json | jq -r .metadata.id)

for secret in $MLFLOW $PREFECT; do
  nebius iam access-permit create --parent-id $RUNNERS --resource-id $secret \
    --role secretstash.payload-viewer
done
```

Nebius resolves a job's secret references at start on behalf of whoever
created the job, so the account that creates jobs needs this right on every
secret its tasks use: `ns-pipeline`, and also a person who creates such jobs
as themselves.

Personal or short-lived values do not need SecretStash at all:
`ns.Secret.from_value(...)` and `ns.Secret.from_file(...)` send them with
the job. See [Secrets](secrets.md#tasks-nssecret).

## 4. `image-pusher`

`Image.build()` runs kaniko on a job, which needs a registry login. With
the `image-pusher` service account, the build gets its
token, which can push images to `generated-images` and nothing else.
Without it, a build is refused, unless the builder signed in with
`ns.login(project=…, use_personal_token=True)`; then it pushes with their own token.

```bash
PUSHER=$(nebius iam service-account create --parent-id $PROJECT --name image-pusher \
  --format json | jq -r .metadata.id)
PUSHERS=$(nebius iam group create --parent-id $PROJECT --name ns-image-pushers \
  --format json | jq -r .metadata.id)
nebius iam group-membership create --parent-id $PUSHERS --member-id $PUSHER
nebius registry create --parent-id $PROJECT --name generated-images
REGISTRY=$(nebius registry get-by-name --parent-id $PROJECT --name generated-images \
  --format json | jq -r .metadata.id)
nebius iam access-permit create --parent-id $PUSHERS --resource-id $REGISTRY --role registry.editor
nebius iam access-permit create --parent-id $USERS --resource-id $PUSHER --role admin
```

The last line lets the people in `ns-pipeline-users` get its tokens. ns
asks for one at each build, as the person who signed in. No key is made.

## 5. Check it

```bash
nebius iam whoami -I $PUSHER        # you may act as image-pusher
```

```python
import nebius_serverless as ns

ns.whoami()                                   # you, and where jobs go
ns.login(project="project-…")                 # ns-pipeline, through your login
mlflow = ns.Secret.existing(name="mlflow")
print(mlflow.resolve())                       # {ENV: version id}, no values

hello = ns.Task(name="hello", image=ns.Image("python:3.12-slim-bookworm"),
                command='outputs[hi]="hello"', secrets=[mlflow])
print(hello.submit().result())                # a small CPU job, as the account
```

`login` prints the account and its project:

```text
Signed in as service account ns-pipeline (serviceaccount-…) via your login. Jobs go to project-… in eu-north1. Images are pushed as service account image-pusher (through you@example.com).
```

What each failure means:

| Error | Fix |
| --- | --- |
| `project-… is not set up for ns-pipeline` | step 2, or run the script |
| `You may not act as the service account …` | step 2: add the person to `ns-pipeline-users` |
| `You may not make a key for …` | leave `pipeline_key_expiry` out, or ask an admin of the project |
| `AccessError` reading a secret | step 3: `secretstash.payload-viewer` on that secret |
| `may not use the task bucket` | step 1 or 2: `editor` on the project |

## Using it

```python
import os
import nebius_serverless as ns
from nebius_serverless.integrations.prefect import PrefectFlow

ns.login(project="project-…")

train = ns.Task(train_fn, image=ns.Image(dockerfile="Dockerfile"), gpu="h100",
                secrets=[ns.Secret.existing(name="mlflow")])

flow = PrefectFlow(pipeline, flow_name="experiment",
                   secrets=[ns.Secret.existing(name="prefect")])
flow.submit()
```

## Keeping it healthy

- **No key to rotate.** A login makes none, and one made with
  `pipeline_key_expiry` ends by itself. To stop it early, for example
  when a flow job was cancelled for a leak, delete it: `nebius iam
  auth-public-key list-by-account --account-service-account-id $SA`, then
  `nebius iam auth-public-key delete --id publickey-…`. A token already
  made works until its own end.
- **No tenant-wide roles** for service accounts, and no project-wide
  `secretstash.payload-viewer`: either lets one leaked key reach far more
  than it needs.
- **Upgrading from 0.3**: the secrets `generated-images-push`,
  `generated-tasks-credentials` and `ns-flow-token-*` are no longer
  written and can be deleted, and so can an `ns-flow-ns-service-account-key`
  or `sa-key-*` secret: revoke the key in it. The `ns-flow-*`
  secret for a Prefect login set on your machine is still written and
  reused.

## Checklist

- [ ] Developers have `editor` on the project
- [ ] `ns-pipeline` is in `ns-pipeline-runners` (`editor` on the project)
- [ ] People who start pipelines are in `ns-pipeline-users` (`admin` on the two accounts)
- [ ] Shared secrets as text; `payload-viewer` per secret for whoever creates jobs that use them
- [ ] `image-pusher` with `registry.editor` on `generated-images`
- [ ] `ns.login(project=…)` and a small task succeed
