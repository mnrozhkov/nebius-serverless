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
5. Keys live only in SecretStash, as `sa-key-<account>`, with an expiry.
   Read rights are given per secret (`secretstash.payload-viewer`), never
   on the whole project. Project `editor` does not include reading secret
   values.

## Stages

| Stage | Who | Call | Jobs run as | Builds push as | Remote flows |
| --- | --- | --- | --- | --- | --- |
| 1. Try it | New user, own project, no setup | `ns.login(project=…, use_personal_token=True)` | You | `image-pusher` if present, else your token | Your token as an injected file, 12 h at most |
| 2. Set up a project | Admin, once | `examples/setup/new_project.sh <project> <people>` | — | — | — |
| 3. Work in the project | Developer in `ns-developers` | `ns.login(project=…)` | `ns-pipeline` | `image-pusher`, through you, at submit | The account's key by reference; days are fine |
| 4. CI | CI system | `ns.login(project=…, profile="ci")` | `ns-pipeline` | `image-pusher`, if the CI account may read its key; else prebuilt images | As stage 3 |
| 5. Rotate, offboard | Admin | CLI | — | — | — |

### 1. Try it

One line, no setup, one warning at login. Builds and remote flows carry the
person's token (12 hours at most). Good for a first look, not for a team.

### 2. Set up a project

`new_project.sh` makes, with keys that expire in 90 days:

- `ns-developers`: `editor` on the project; reads both key secrets.
- The pipeline account `ns-pipeline`, group `ns-pipeline-runners`: `editor`; reads only
  its own key. Add `payload-viewer` on each shared secret its tasks use
  (`mlflow`, `prefect`).
- `image-pusher`, group `ns-image-pushers`: `registry.editor` on
  `generated-images` only.

### 3. Work in the project

`ns.login(project=…)` signs you in, reads the key of `ns-pipeline` as you, checks
it, and checks the push account (it fails when builds would be refused).
Tasks, local flows and remote flows are all created as `ns-pipeline`.
Images are built at submit, through you, with `image-pusher`'s key, so no
admin role is needed. A flow job gets the key version by reference,
renews its own tokens, and is refused at submit when the key would expire
before the flow's `timeout`.

A process that never calls `ns.login` runs as you, with your token kept
on your machine: jobs, tasks and local flows work, remote flows are
refused.

### 4. CI

Give CI its own small account with a CLI profile, and let it read the two
key secrets (`sa-key-ns-pipeline`, and `sa-key-image-pusher` if CI builds
images). `ns.login(project=…, profile="ci")` then runs as `ns-pipeline`, so rotating
that key needs no change in CI. Or build images in a separate step and let
CI only reuse them.

### 5. Rotate and offboard

- Rotate a key: generate a new one, store it as a new version of
  `sa-key-<account>`, revoke the old one. Nothing changes for users. ns warns
  14 days before a key expires.
- Someone leaves: remove them from `ns-developers` and rotate
  `sa-key-image-pusher` and the pipeline key: a copied key works until it
  expires or is revoked.
- Never keep keys without an expiry, static registry keys, or a service
  account in the tenant-wide `editors` group.

## Open questions

1. A right to impersonate one service account without `admin`, to drop the
   `image-pusher` key.
2. Who may read a job's `SECRET` view (injected push tokens, personal tokens,
   `from_value` values). Needs a test with a viewer-only account.
3. Federated (OIDC) credentials for CI, to avoid a stored CI key.
4. Task bucket: isolation between runs and a retention rule.
