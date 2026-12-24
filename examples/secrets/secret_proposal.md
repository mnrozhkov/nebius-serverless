# Proposal: working with secrets and identity (ns 0.4.0)

Status: implemented on branch `ns==0.4.0`, not released. This note explains
how a program, its jobs and its flows get credentials and secrets, why it is
shaped this way, and what is still open. Reference pages:
`docs/reference/session.md` (login), `docs/guides/secrets.md` (secrets),
`docs/reference/images.md` (image pushes), `docs/integrations/prefect.md`
(flows). What each identity may do (roles, groups, least
privilege) is in [`authorization_proposal.md`](authorization_proposal.md).

## In short

```python
import os
import nebius_serverless as ns

ns.login(service_account="pipeline")          # who: everything below runs as it

mlflow = ns.Secret.existing(name="mlflow")     # in SecretStash: shared, rotated
aws = ns.Secret.from_file("~/.aws/credentials", at="/root/.aws/credentials")
hf = ns.Secret.from_value(os.environ["HF_TOKEN"], env="HF_TOKEN")

train = ns.Task(train_fn, image=image, secrets=[mlflow, aws, hf])
```

Two questions, answered separately:

1. **Who runs?** One identity per process, set by `ns.login(...)`. It creates
   every job, endpoint, flow job and image build.
2. **What does a job get?** A list of `ns.Secret`, in three forms. Jobs have
   no identity of their own; they get exactly the secrets they are given.

## Principles

1. **One identity per process.** Nothing switches accounts behind your back;
   `ns.whoami()` says who, and `dry_run()` shows it as `created_as`.
2. **Jobs have no identity.** They get secrets by reference (resolved by
   Nebius at start) or as injected files.
3. **The package stores no user value.** It refers to secrets that exist in
   SecretStash, or passes a local file or value straight into the job's
   request. Its own SecretStash copies are limited to one case: a flow
   started with a personal token (see [Flows](#flows)).
4. **Short-lived and narrow beats long-lived and broad.** Tokens handed to
   jobs expire within hours; image pushes use a registry-only account.
5. **The region is the project's**, never passed.
6. **Examples stay simple**: one line for who runs, one list of secrets.

## 1. Identity: `ns.login`

```python
ns.login()                                       # you, through the Nebius CLI
ns.login(profile="ci")                           # a CLI profile
ns.login(service_account="pipeline")             # you → the service account
ns.login(profile="ci", service_account="pipeline")  # read the key as "ci"
ns.whoami()                                      # read-only: who, via what, where
ns.configure(project=..., sdk=...)               # defaults; never changes who
```

Which credentials a call uses, first match wins:

| Source | Set by |
| --- | --- |
| an SDK object | `ns.configure(sdk=...)` |
| a service account | `ns.login(service_account=...)` |
| `NEBIUS_IAM_TOKEN` | the environment (a job, CI) |
| a CLI profile | `ns.login(profile=...)` or the active profile |

While acting as a service account, a per-call `profile=` raises: one process,
one identity.

### `ns.login(service_account="name")`

1. Make sure the current credentials work. An expired CLI login is renewed
   through `nebius iam whoami` (a browser opens only where a person can
   answer; never in CI).
2. Read the key from the SecretStash secret `sa-key-<name>` in the current
   project: one text entry holding the key file.
3. Sign in with it. Nebius must report a service account with that name and
   the id the key names; otherwise it raises and the process stays as you.
4. Warn when the key expires within 14 days.
5. Use the account's own project, unless `project=` is given.

Why a name convention: your login cannot read a service account's record, so
the package cannot look up where its key is. The name only finds the secret;
the key proves itself in step 3.

## 2. Secrets for jobs: three forms

| | `existing(name= \| id= \| version=)` | `from_file(path, at=)` | `from_value(value, env=)` |
| --- | --- | --- | --- |
| Source | SecretStash | a local file | a value in memory |
| In the job | each key → env var; with `at=`, a file | a file at `at` | the env var `env` |
| Stored by ns | nothing (refers to it) | nothing | nothing |
| Copies live | SecretStash + jobs that used it | jobs that used it | jobs that used it |
| Rotate / revoke | replace or delete the version | not in old job records | not in old job records |
| Setup | create the secret first | none | none |

**Choosing:**

- Shared, long-lived, or must be rotatable (MLflow, Prefect, cloud keys
  used by a team) → `existing`.
- Your own or development credential, a short-lived token → `from_value`
  or `from_file`.
- Never put a secret in `env=`: plain env values are shown in the job's
  normal view.

### How each reaches the job

- **`existing`**: resolved once per process to a pinned version id; every
  job of the run uses that version. Env vars are references
  (`mysterybox_secret.version_id`), filled in by Nebius at container start.
  With `at=`, the version's single entry is read when the job is created and
  injected as a file.
- **`from_file`**: read each time a job is created (at most 64 KiB) and
  injected at `at`.
- **`from_value`**: injected as `/var/run/ns/env/<ENV>`. The task's runner
  (or `run.sh` for command tasks) sets it as the env var before your code
  runs, so it is not a plain env var in the job's view.

Injected files are read-only bind mounts (mode 644, root), parent folders
are created, and `GetJob` returns their content only with the `SECRET` view.

**Rules:** two secrets giving the same env var or file are refused, as is a
clash with `env=`; `at=` may not be under `/ns`, `/ns-task` or
`/var/run/ns`; `NS_*` and `NEBIUS_IAM_TOKEN` are reserved; an `existing`
secret used as env vars must store text (`string_value`), not binary.

## 3. Flows

A remote flow runs in a flow job, which starts the task jobs. It needs an
identity of its own and the tasks' secrets.

| Signed in as | The flow job gets | Lasts |
| --- | --- | --- |
| a service account | `NS_SERVICE_ACCOUNT_KEY` → the `sa-key-<name>` version `login` used (a reference, no copy) | the run's whole `timeout`: tokens are minted from the key |
| you | your access token, kept in `ns-flow-token-<account>`; `submit` warns | until that token expires (≤ 12 h from sign-in) |

- Before creating the flow job, `submit` checks that the creator can read
  the key it hands over. In the job, the key is taken out of the
  environment and signed in with by the same code as `login`. Retries use
  the same version, so rotating the key mid-run does not affect a run.
- **Tasks' `existing` secrets** travel as version ids in the task records.
- **Tasks' `from_file`/`from_value` secrets** are read at submit and become
  injected files of the flow job (`/var/run/ns/relay/<key>`); records and
  the bucket hold only the key, a salted hash that reveals nothing about the
  content. The flow job passes them on to the task jobs.
- `PrefectFlow(secrets=[...])` takes all three forms for the flow job itself.
  `PREFECT_API_URL` and `PREFECT_API_AUTH_STRING` among them are also used on
  your machine for the server check, so nothing about the server is set
  locally.

## 4. Image builds

A build runs kaniko on a CPU job, which needs a registry credential:

- **The token is injected** as `/kaniko/.docker/config.json`. Nothing is
  stored in SecretStash, so nothing needs deleting after the build.
- **It is `image-pusher`'s when possible.** If the project has a service
  account named `image-pusher` and your credentials may impersonate it
  (admins only), your token is exchanged for its token, so the build can
  touch only registries. Otherwise it is your own token. The build line says
  which: `Building <ref> as service account image-pusher.`
- **Lifetime check.** An impersonated token ends when yours does, and kaniko
  pushes last, so a build whose `timeout` outlasts the token is refused
  before it starts.
- **Ctrl-C** while waiting cancels the build job.

## 5. Tokens and their lifetimes

| Token | Lifetime | Renewable |
| --- | --- | --- |
| your CLI login | about 12 h from browser sign-in | no: sign in again |
| a service account's, from its key | 12 h | yes: the SDK mints a new one |
| impersonated (`image-pusher`) | until your own token expires | no |
| a static key (Container Registry) | months to years | n/a: long-lived, avoid |

`sdk.get_token_sync()` as you returns the cached CLI token, whatever is left
of it; as a service account it returns a fresh one.

## 6. Where a secret can be seen

| Place | `existing` | `from_file` / `from_value` |
| --- | --- | --- |
| SecretStash payload | payload viewers of the project | — |
| job, normal view (console, `nebius ai job get`) | the version id only | the file path only |
| job, `SECRET` view | the injected file's content (`at=`) | the content |
| task bucket, task records | version ids | relay keys only |
| `repr()`, progress lines, errors | never the value | never the value |

The transport also hides any injected file's content, and each of its lines,
if a server echoes it in an error.

## 7. SecretStash facts that matter

- **Versions never expire.** There is no TTL. A version stays readable by its
  id until it is deleted, whether or not it is primary.
- **Deleting is immediate and reversible for 30 days.** A deleted version
  answers `NotFound` at once; it is purged 30 days later and can be undeleted
  until then. To make a leaked credential useless, revoke it at its source
  (the IAM key), not only the secret.
- **Primary.** A lookup by name or id uses the primary version; ns pins that
  version for a run.
- **Text, not binary,** for anything a job gets as an env var.

## 8. One-time setup

A service account's key, in `sa-key-<name>`:

```bash
nebius iam auth-public-key generate --service-account-id serviceaccount-… \
  --expires-at 2027-03-31T00:00:00Z --output key.json
nebius secretstash secret create --parent-id project-… --name sa-key-pipeline \
  --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . key.json)}]"
rm key.json
```

The account needs `secretstash.payload-viewer` on the project to read its own
key and the secrets its tasks use.

The push-only account for image builds:

```bash
nebius iam service-account create --parent-id project-… --name image-pusher
nebius iam group create --parent-id project-… --name image-pushers
nebius iam group-membership create --parent-id group-… --member-id serviceaccount-…
nebius iam access-permit create --parent-id group-… --resource-id project-… --role registry.editor
```

Shared secrets, for example `mlflow` (`MLFLOW_TRACKING_URI`,
`MLFLOW_TRACKING_USERNAME`, `MLFLOW_TRACKING_PASSWORD`) and `prefect`
(`PREFECT_API_URL`, `PREFECT_API_AUTH_STRING`), as text entries.

## 9. Decisions and the alternatives we dropped

| Decision | Instead of | Why |
| --- | --- | --- |
| `existing` / `from_file` / `from_value` as one list | `Secret.file` / `Secret.value` stored as SecretStash copies | no hidden copies; the target (`at=`, `env=`) reads the same in every form |
| local secrets as injected files | plain env values | plain values show in the job's normal view |
| flow job gets the key by reference | a new secret version per run, deleted at the end | nothing to clean up; a crash leaves nothing behind |
| `sa-key-<name>` convention | looking the key up from the account | your login cannot read the account's record |
| `image-pusher` via impersonation, injected | your token as a `generated-images-push` version | registry-only, short-lived, nothing stored |
| no `region=` | a region argument everywhere | the region is always the project's |
| no deprecations | aliases for removed calls | 0.4.0 is a clean break |

Removed in 0.4.0: `configure(credentials_file=, profile=, region=)`,
`region=` on `create`/`create_async`/`dry_run`, and a task's
`secrets={NAME: id}` dict. `JobSpec`/`EndpointSpec` keep `secrets={NAME:
id}`, which their YAML form needs.

## 10. Housekeeping for existing projects

Secrets earlier versions wrote and 0.4.0 no longer uses:
`generated-images-push`, `generated-tasks-credentials` (it may hold
service-account key copies: revoke those keys in IAM), and `ns-flow-*`
secrets of runs started with a personal token. Static registry keys created
for manual kaniko builds are long-lived: revoke them when unused.

A pipeline's service account should hold only what flows need (create jobs,
read the project's secrets, the task bucket), granted on the project, not a
tenant-wide role.

## 11. Open questions

1. **Require a service account for remote flows?** That removes the
   personal-token path and `ns-flow-token-<account>` entirely.
2. **A command to create and rotate `sa-key-<name>`**, instead of the two CLI
   commands above.
3. **`Task(run_as="caller")`**: a task that starts jobs itself, with the
   caller's identity handed over like a flow job's.
4. **The creator in the create/submit progress line** (today only in
   `dry_run()` as `created_as`).

## Appendix: checks behind this

- Injected files: parent folders created (755, root), read-only bind mount
  (644, root), content returned by `GetJob` only with the `SECRET` view.
- A remote MNIST pipeline (Prefect, MLflow) ran end to end as a service
  account with secrets passed by reference; no `ns-flow-*` secret was
  written.
- `from_value` and `from_file` reached a task's code (env var and file
  matched their sources by hash), directly and relayed through a remote flow
  to a command task; the value never appeared in either job's normal view.
- An image build pushed as `image-pusher`; its token was denied jobs,
  secrets, buckets, service accounts and compute.
- An impersonated token expired at the same second as the caller's.
- SecretStash: a deleted version answers `NotFound` at once; `purge_at` is
  `deleted_at` + 30 days.
