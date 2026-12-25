# Proposal: signing in and service accounts, stage by stage

Status: implemented on `ns==0.4.0` (`ns.login`, `use_personal_token=`,
`examples/setup/new_project.sh`). Companion to
`secret_proposal.md` and `authorization_proposal.md`.

## Rules

1. One identity per process, set by `ns.login`. Task jobs get no IAM token;
   they use the `/ns` mount and the secrets they are given.
2. A service account's token never reaches a build job. Builds push as the
   push account (`image-pusher`), never as the account that runs the jobs.
3. A person's own token stays on their machine, unless they sign in with
   `ns.login(project=…, use_personal_token=True)`.
4. The account names are the same in every project: `ns-pipeline` runs
   jobs, `image-pusher` pushes images. `ns.login` takes no account name,
   so code changes only its project.
5. Each login makes its own temporary keys: `ns-pipeline` (72 hours,
   `pipeline_key_expiry=`) and `image-pusher` (2 hours,
   `pusher_key_expiry=`). They are not in SecretStash and end by
   themselves. Making a key needs `admin` on the project the
   account is in, so the accounts live in `<project's name>-accounts`.

## Stages

| Stage | Who | Call | Jobs run as | Builds push as | Remote flows |
| --- | --- | --- | --- | --- | --- |
| 1. Try it | New user, own project, no setup | `ns.login(project=…, use_personal_token=True)` | You | `image-pusher` if you are in `ns-pipeline-users`, else your token | Your token as an injected file, 12 h at most |
| 2. Set up a project | Admin, once | `examples/setup/new_project.sh <project> <people>` | — | — | — |
| 3. Work in the project | Member of `ns-pipeline-users` | `ns.login(project=…)` | `ns-pipeline` | `image-pusher`, at submit | The login's key as an injected file; until it ends |
| 4. CI | CI system | `ns.login(profile="ci")` | `ns-pipeline` | `image-pusher` | As stage 3 |
| 5. Offboard | Admin | CLI | — | — | — |

### 1. Try it

One line, no setup, one warning at login. Builds and remote flows carry the
person's token (12 hours at most). Good for a first look, not for a team.

### 2. Set up a project

`new_project.sh` makes, without any key:

- `ns-developers`: `editor` on the project.
- `<project's name>-accounts`, a project with only the two accounts, and
  its group `ns-pipeline-users`: `admin` there.
- The pipeline account `ns-pipeline`, group `ns-pipeline-runners`:
  `editor`. Add `payload-viewer` on each shared secret its tasks use
  (`mlflow`, `prefect`).
- `image-pusher`, group `ns-image-pushers`: `registry.editor` on
  `generated-images` only.

### 3. Work in the project

`ns.login(project=…)` signs you in and makes the two keys as you. Tasks,
local flows and remote flows are all created as `ns-pipeline`. Images are
built at submit with a token made from the `image-pusher` key. A flow job
gets the `ns-pipeline` key, renews its own tokens, and is refused at
submit when the key would end before the flow's `timeout`. An editor who
is not in `ns-pipeline-users` works as in stage 1.

A process that never calls `ns.login` runs as you, with your token kept
on your machine: jobs, tasks and local flows work, remote flows are
refused.

### 4. CI

Give CI its own account with a CLI profile, in `ns-developers` and
`ns-pipeline-users`.
`ns.login(profile="ci")` then makes the keys as that account and runs as
`ns-pipeline`. Without that, CI runs as its own account: prebuilt
images, and remote flows of 12 hours at most.

### 5. Offboard

- Someone leaves: remove them from both groups. Keys they made end within
  their lifetime; delete them to stop them sooner.
- Never keep static registry keys, or a service account in the
  tenant-wide `editors` group.

## Open questions

1. Jobs that renew their own identity's token, so that no key is sent to
   the flow job.
2. An `editor` can read a job's `SECRET` view: the flow job's key, injected
   push tokens, personal tokens, `from_value` values (tested). Whether a
   `viewer` can is not tested.
3. Federated (OIDC) credentials for CI, to avoid a stored CI key.
4. Task bucket: isolation between runs and a retention rule.
