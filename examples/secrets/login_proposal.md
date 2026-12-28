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
5. No keys by default. `ns.login` asks for access tokens of the two accounts
   as the person who signs in (impersonation), which needs `admin` on the
   accounts only. Such a token ends with the person's own Nebius login, at
   most 12 hours after they signed in.
6. For longer flows, `pipeline_key_expiry="72h"` makes a temporary key of
   `ns-pipeline`. It needs `admin` on the project, is not in SecretStash
   and ends by itself.

## Stages

| Stage | Who | Call | Jobs run as | Builds push as | Remote flows |
| --- | --- | --- | --- | --- | --- |
| 1. Try it | New user, own project, no setup | `ns.login(project=…, use_personal_token=True)` | You | `image-pusher` if you are in `ns-pipeline-users`, else your token | Your token as an injected file, 12 h at most |
| 2. Set up a project | Admin, once | `examples/setup/new_project.sh <project> <people>` | — | — | — |
| 3. Work in the project | Member of `ns-pipeline-users` | `ns.login(project=…)` | `ns-pipeline` | `image-pusher`, at submit | A token of `ns-pipeline` as an injected file, until your login ends; or the login's key |
| 4. CI | CI system | `ns.login(profile="ci")` | `ns-pipeline` | `image-pusher` | As stage 3 |
| 5. Offboard | Admin | CLI | — | — | — |

### 1. Try it

One line, no setup, one warning at login. Builds and remote flows carry the
person's token (12 hours at most). Good for a first look, not for a team.

### 2. Set up a project

`new_project.sh` makes, without any key:

- `ns-pipeline-users`, the people's group: `admin` on the two accounts only.
- The pipeline account `ns-pipeline`, group `ns-pipeline-runners`:
  `editor`. Add `payload-viewer` on each shared secret its tasks use
  (`mlflow`, `prefect`).
- `image-pusher`, group `ns-image-pushers`: `registry.editor` on
  `generated-images` only.

### 3. Work in the project

`ns.login(project=…)` signs you in and acts as `ns-pipeline` through your
login. Tasks, local flows and remote flows are all created as
`ns-pipeline`. Images are built at submit with a token of `image-pusher`. A
flow job gets a token of `ns-pipeline` and is refused at submit when the
token would end before the flow's `timeout`; with `pipeline_key_expiry` it
gets a key and renews its own tokens. An editor who is not in
`ns-pipeline-users` works as in stage 1.

A process that never calls `ns.login` runs as you, with your token kept
on your machine: jobs, tasks and local flows work, remote flows are
refused.

### 4. CI

Give CI its own account with a CLI profile, in `ns-pipeline-users` and
with `editor` on the project.
`ns.login(profile="ci")` then runs as `ns-pipeline` through that account
(not tested yet: one service account that acts as another). Without that, CI runs as its own account: prebuilt
images, and remote flows of 12 hours at most.

### 5. Offboard

- Someone leaves: remove them from `ns-pipeline-users`. Their tokens end
  with their login. A key an admin made ends within its lifetime; delete
  it to stop it sooner.
- Never keep static registry keys, or a service account in the
  tenant-wide `editors` group.

## Next: no key at all

The `ns-pipeline` key is a temporary solution. The right way: a flow job
runs as `ns-pipeline` and renews its own token from
`http://metadata.nebius.internal/v1/iam/sa/token`. Then `pipeline_key_expiry`
and the injected token or key go away.

- Needed from Nebius: a job that runs as a chosen service account, and a
  working metadata address in it. Getting a token there does not work right
  now, so nothing is built on it yet.
- The Nebius SDK can already read that address
  (`nebius.aio.token.imds.Bearer`, not tried in a job). The change in ns is
  in `job_tasks` (`tasks/driver.py`), where the flow job signs in.

## Open questions

1. Jobs that renew their own identity's token, so that no key is sent to
   the flow job.
2. An `editor` can read a job's `SECRET` view: the flow job's token or key, injected
   push tokens, personal tokens, `from_value` values (tested). Whether a
   `viewer` can is not tested.
3. Federated (OIDC) credentials for CI, to avoid a stored CI key.
4. Task bucket: isolation between runs and a retention rule.
