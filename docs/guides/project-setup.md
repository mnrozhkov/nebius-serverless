# Set up a project

What a project needs, once, before a team runs ns in it: who may do what,
a service account for pipelines, the shared secrets, and an account for
image pushes. A tenant admin runs these steps; afterwards each developer
only needs to [install and sign in](../quickstarts/install.md).

Everything but the shared secrets (step 3, which stay yours to add) in one
script:

```bash
examples/setup/new_project.sh project-… useraccount-… useraccount-…
```

It makes a second project, `<project's name>-accounts`, that holds only the
two service accounts. People need the `admin` role to make keys of a
service account, and Nebius checks it on the project the account is in. So
the people who run pipelines are admins of that small project, and only
editors of the real one:

| Group | In | Members | Role |
| --- | --- | --- | --- |
| `ns-developers` | the project | people | `editor` on the project |
| `ns-pipeline-users` | the accounts project | the same people | `admin` on the accounts project |
| `ns-pipeline-runners` | the project | `ns-pipeline` | `editor` on the project |
| `ns-image-pushers` | the project | `image-pusher` | `registry.editor` on `generated-images` |

It is safe to run again, also on a project that is set up in part: it
keeps what exists and makes only what is missing, so run it again to add
people. It makes no keys: [`ns.login`](../reference/session.md#login) makes
temporary ones.
The names it gives are the same in every project (`ns-pipeline`,
`image-pusher`), so code changes only its project.
The steps below say what it does, one by one. The commands use the Nebius
CLI and `jq`. Set the project once:

```bash
PROJECT=project-…            # nebius iam project list
TENANT=tenant-…
ACCOUNTS=$(nebius iam v2 project create --parent-id $TENANT \
  --name my-project-accounts --region eu-north1 \
  --format json | jq -r .metadata.id)   # named after the project, in its region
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
narrower role). Skip this if they already have it.

```bash
DEVS=$(nebius iam group create --parent-id $PROJECT --name ns-developers \
  --format json | jq -r .metadata.id)
nebius iam access-permit create --parent-id $DEVS --resource-id $PROJECT --role editor
nebius iam group-membership create --parent-id $DEVS --member-id useraccount-…   # each person
```

Nothing else is needed for the task bucket: ns reads and writes it with
the signed-in identity's token, so nobody needs an Object Storage access
key.

## 2. A service account for pipelines

Remote flows, long runs and CI run as a service account. A remote flow
started as a person is refused, unless they sign in with
`ns.login(project=…, use_personal_token=True)`; its job then carries their token,
which expires about 12 hours after their sign-in.

```bash
SA=$(nebius iam service-account create --parent-id $ACCOUNTS --name ns-pipeline \
  --format json | jq -r .metadata.id)
RUNNERS=$(nebius iam group create --parent-id $PROJECT --name ns-pipeline-runners \
  --format json | jq -r .metadata.id)
nebius iam group-membership create --parent-id $RUNNERS --member-id $SA
nebius iam access-permit create --parent-id $RUNNERS --resource-id $PROJECT --role editor
```

**Who may sign in as it.** `ns.login(project=…)` makes a temporary key of
the account as the person who calls it. That needs `admin` on the accounts
project, through its own group (a group gets roles only in its own
project):

```bash
USERS=$(nebius iam group create --parent-id $ACCOUNTS --name ns-pipeline-users \
  --format json | jq -r .metadata.id)
nebius iam access-permit create --parent-id $USERS --resource-id $ACCOUNTS --role admin
nebius iam group-membership create --parent-id $USERS --member-id useraccount-…   # each person
```

Keep nothing else in the accounts project: its admins control all of it.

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
  for group in $RUNNERS $DEVS; do
    nebius iam access-permit create --parent-id $group --resource-id $secret \
      --role secretstash.payload-viewer
  done
done
```

Nebius resolves a job's secret references at start on behalf of whoever
created the job, so the account that creates jobs (a developer, or the
pipeline account) needs this right on every secret its tasks use.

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
PUSHER=$(nebius iam service-account create --parent-id $ACCOUNTS --name image-pusher \
  --format json | jq -r .metadata.id)
PUSHERS=$(nebius iam group create --parent-id $PROJECT --name ns-image-pushers \
  --format json | jq -r .metadata.id)
nebius iam group-membership create --parent-id $PUSHERS --member-id $PUSHER
nebius registry create --parent-id $PROJECT --name generated-images
REGISTRY=$(nebius registry get-by-name --parent-id $PROJECT --name generated-images \
  --format json | jq -r .metadata.id)
nebius iam access-permit create --parent-id $PUSHERS --resource-id $REGISTRY --role registry.editor
```

`ns.login(project=…)` makes a temporary key of `image-pusher` too (2 hours
by default), and builds push with a token made from it. The key stays on
the builder's machine; only the token goes to the build job. The token
lives 12 hours, whatever the key's lifetime: Nebius gives no shorter one.

## 5. Check it

```bash
nebius iam whoami -I $PUSHER        # an admin may impersonate image-pusher
```

```python
import nebius_serverless as ns

ns.whoami()                                   # you, and where jobs go
ns.login(project="project-…")                 # ns-pipeline, with new temporary keys
mlflow = ns.Secret.existing(name="mlflow")
print(mlflow.resolve())                       # {ENV: version id}, no values

hello = ns.Task(name="hello", image=ns.Image("python:3.12-slim-bookworm"),
                command='outputs[hi]="hello"', secrets=[mlflow])
print(hello.submit().result())                # a small CPU job, as the account
```

`login` prints the account and its project:

```text
Signed in as service account ns-pipeline (serviceaccount-…) via a temporary key. Jobs go to project-… in eu-north1. Images are pushed as service account image-pusher (key until 2026-12-25 15:58 UTC).
```

What each failure means:

| Error | Fix |
| --- | --- |
| `project-… is not set up for ns-pipeline` | step 2, or run the script |
| `You may not make a key for …` | step 2: add the person to `ns-pipeline-users` |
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

- **No key to rotate.** Each login has its own keys, and they end by
  themselves. To stop one early, for example when a flow job was
  cancelled for a leak, delete it: `nebius iam auth-public-key
  list-by-account --account-service-account-id $SA`, then
  `nebius iam auth-public-key delete --id publickey-…`. A token already
  made from it works until its own 12 hours end.
- **No tenant-wide roles** for service accounts, and no project-wide
  `secretstash.payload-viewer`: either lets one leaked key reach far more
  than it needs.
- **Upgrading from 0.3**: the secrets `generated-images-push`,
  `generated-tasks-credentials` and `ns-flow-token-*` are no longer
  written and can be deleted, and so can an `ns-flow-ns-service-account-key`
  or `sa-key-*` secret: revoke the key in it. `ns-flow-*` secrets for a
  Prefect login and `secrets=` values are still written and reused.

## Checklist

- [ ] Developers have `editor` on the project
- [ ] `ns-pipeline`, in the accounts project, is in `ns-pipeline-runners` (`editor` on the project)
- [ ] People who start pipelines are in `ns-pipeline-users` too (`admin` on the accounts project)
- [ ] Shared secrets as text; `payload-viewer` per secret for whoever creates jobs that use them
- [ ] `image-pusher` with `registry.editor` on `generated-images`
- [ ] `ns.login(project=…)` and a small task succeed
