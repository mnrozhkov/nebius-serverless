# Set up a project

What a project needs, once, before a team runs ns in it: who may do what,
a service account for pipelines, the shared secrets, and an account for
image pushes. A project admin runs these steps; afterwards each developer
only needs to [install and sign in](../quickstarts/install.md).

All of steps 1, 2 and 4 in one script, which makes the developers group,
the pipeline service account and `image-pusher` with their keys and
grants (shared secrets, step 3, stay yours to add):

```bash
examples/setup/new_project.sh project-… useraccount-… useraccount-…
```

It is safe to run again, also on a project that is set up in part: it
keeps what exists and makes only what is missing (a key secret that
exists is not replaced), so run it again to add people.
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
    secrets those pipelines use, and the rights to read them. The design is
    in `examples/secrets/secret_proposal.md` and
    `examples/secrets/authorization_proposal.md`.

## Overview

| Step | What | Needed for |
| --- | --- | --- |
| 1 | Developers can create jobs | everything |
| 2 | The pipeline service account `ns-pipeline`, its key in `sa-key-ns-pipeline` | `ns.login(project=…)`, remote flows, CI |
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
SA=$(nebius iam service-account create --parent-id $PROJECT --name ns-pipeline \
  --format json | jq -r .metadata.id)
RUNNERS=$(nebius iam group create --parent-id $PROJECT --name ns-pipeline-runners \
  --format json | jq -r .metadata.id)
nebius iam group-membership create --parent-id $RUNNERS --member-id $SA
nebius iam access-permit create --parent-id $RUNNERS --resource-id $PROJECT --role editor
```

Put its key in SecretStash as `sa-key-<name>`, as text. Give the key an
expiry; ns warns 14 days before it.

```bash
nebius iam auth-public-key generate --service-account-id $SA \
  --expires-at 2027-12-31T00:00:00Z --output key.json
KEY=$(nebius secretstash secret create --parent-id $PROJECT --name sa-key-ns-pipeline \
  --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . key.json)}]" \
  --format json | jq -r .metadata.id)
rm key.json
```

Who may read the key may act as the account, so grant it **per secret**:
the account itself (a flow job reads its own key) and the developers who
start pipelines with `ns.login(project=…)`.

```bash
for group in $RUNNERS $DEVS; do
  nebius iam access-permit create --parent-id $group --resource-id $KEY \
    --role secretstash.payload-viewer
done
```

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
an `image-pusher` service account in the project, the build gets its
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
```

Only an `admin` of the project or tenant may exchange a token for another
account's (impersonation). To let everyone else build, keep a key of
`image-pusher` in SecretStash as `sa-key-image-pusher` and grant
`secretstash.payload-viewer` on it to those who build. ns makes an
`image-pusher` token from it (12 hours) on the builder's machine; the key
never goes to a job. Give the key an expiry and rotate it when a builder
leaves: whoever copied it may push images until then.

```bash
nebius iam auth-public-key generate --service-account-id $PUSHER \
  --expires-at 2027-03-31T00:00:00Z --output key.json
PUSHKEY=$(nebius secretstash secret create --parent-id $PROJECT --name sa-key-image-pusher \
  --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . key.json)}]" \
  --format json | jq -r .metadata.id)
rm key.json
nebius iam access-permit create --parent-id $DEVS --resource-id $PUSHKEY \
  --role secretstash.payload-viewer
```

Where `image-pusher` exists, a build that gets no `image-pusher` token
(no key to read, and not an admin) is refused; it never falls back to the
builder's own token.

## 5. Check it

```bash
nebius iam whoami -I $PUSHER        # an admin may impersonate image-pusher
```

```python
import nebius_serverless as ns

ns.whoami()                                   # you, and where jobs go
ns.login(project="project-…")                 # ns-pipeline: reads sa-key-ns-pipeline, checks it
mlflow = ns.Secret.existing(name="mlflow")
print(mlflow.resolve())                       # {ENV: version id}, no values

hello = ns.Task(name="hello", image=ns.Image("python:3.12-slim-bookworm"),
                command='outputs[hi]="hello"', secrets=[mlflow])
print(hello.submit().result())                # a small CPU job, as the account
```

`login` prints the account and its project:

```text
Signed in as service account ns-pipeline (serviceaccount-…) via the key in sa-key-ns-pipeline. Jobs go to project-… in eu-north1.
```

What each failure means:

| Error | Fix |
| --- | --- |
| `There is no key secret sa-key-ns-pipeline` | step 2; the name must be `sa-key-` plus the account's name |
| `stores … as binary` | re-create the version with `string_value` |
| `AccessError` reading a secret | step 2 or 3: `secretstash.payload-viewer` on that secret |
| `may not use the task bucket` | step 1 or 2: `editor` on the project |
| `cannot read its own key` (flow submit) | step 2: the payload permit for `ns-pipeline-runners` |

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

- **Rotate the key before it expires**: generate a new one, add it as a new
  version of `sa-key-ns-pipeline` (`nebius secretstash secret-version create
  --parent-id $KEY --set-primary --payload …`), then deactivate the old key
  in IAM. Running flows keep the version they started with.
- **Revoke, then delete.** A deleted secret version is gone at once but can
  be restored for 30 days; a leaked key stays valid until it is revoked in
  IAM (`nebius iam auth-public-key`).
- **No tenant-wide roles** for service accounts, and no project-wide
  `secretstash.payload-viewer`: either lets one leaked key reach far more
  than it needs.
- **Upgrading from 0.3**: the secrets `generated-images-push`,
  `generated-tasks-credentials` and `ns-flow-token-*` are no longer
  written and can be deleted, and so can an `ns-flow-ns-service-account-key`
  secret: revoke the key copied into it. `ns-flow-*` secrets for a
  Prefect login and `secrets=` values are still written and reused.

## Checklist

- [ ] Developers have `editor` on the project
- [ ] `ns-pipeline` service account in `ns-pipeline-runners` (`editor` on the project)
- [ ] `sa-key-ns-pipeline` as text, with an expiry; `payload-viewer` on it for `ns-pipeline-runners` and the developers
- [ ] Shared secrets as text; `payload-viewer` per secret for whoever creates jobs that use them
- [ ] `image-pusher` with `registry.editor` on `generated-images`; `sa-key-image-pusher` readable by the developers
- [ ] `ns.login(project=…)` and a small task succeed
