# Proposal: `ns.Secret`

Status: prototype on branch `ns==0.4.0` (`src/nebius_serverless/secrets/`,
`Task(secrets=[...])`, `tests/test_secret.py`), tested with a fake
SecretStash only; not yet run against a real project. Target: 0.4.0.
Companion to `examples/images/image_proposal.md`; `ns.Secret` is to
credentials what `ns.Image` is to images.

## Summary

Three kinds of secret, one type. Each constructor returns an
`ns.Secret`; a task takes any mix of them.

```python
import os
import nebius_serverless as ns

db  = ns.Secret.existing(name="db")                                 # 1. an existing SecretStash secret
aws = ns.Secret.file("~/.aws/credentials", at="/root/.aws/credentials")  # 2. a local file, as a file in the job
hf  = ns.Secret.value("HF_TOKEN", os.environ["HF_TOKEN"])           # 3. a value, as an env var in the job

task = ns.Task(train, image=ns.Image("python:3.12-slim"), secrets=[db, aws, hf])
```

| Kind | Where the value comes from | What the job gets | Stored by ns |
|---|---|---|---|
| `existing` | a secret already in SecretStash (formerly MysteryBox) | one env var per payload key | no |
| `file` | a local file | that file at `at`, read-only | yes, as a SecretStash secret |
| `value` | a value the code passes | an env var | yes, as a SecretStash secret |

SecretStash is the only place a value is kept. A task record, a flow
job and the task bucket only ever see a secret's version id.

## Why

Today a task's job gets a secret only through the `JobSpec` option
`secrets={"HF_TOKEN": "mbsec-..."}`:

- The user creates the secret by hand, pastes its id into code, and
  updates it by hand when the token changes.
- Many tools read credentials only from a file: AWS profiles, gcloud and
  other service-account JSON keys, `~/.netrc`, kubeconfig. A task cannot
  give them one: `inject_files` is refused on a task, and a file in the
  task bucket (mounted read-write at `/ns` in every task job) is readable
  by every job and by everyone with S3 access to the bucket.
- `env=` works but puts the value into the job request, the task record
  and the flow job's request.

## 1. `ns.Secret.existing`: an existing secret

```python
ns.Secret.existing(name="hf-token")          # by name in the project: its primary version
ns.Secret.existing(id="mbsec-e00...")         # by secret id: its primary version
ns.Secret.existing(version="mbsecver-e00...") # exactly this version
ns.Secret.existing(name="gcp-key", at="/run/secrets/sa.json")  # a one-entry secret, as a file
```

- Exactly one of `name`, `id` and `version`. Separate keywords, so
  nothing is guessed from the string: a name is looked up, an id or a
  version is used as given.

- Nothing is stored. When the task is first prepared, a secret id or a
  name is resolved to the secret's primary version, and the run is
  pinned to it.
- The job gets every payload key as an env var of the same name. The
  keys are read when the task is prepared, so no name is guessed: the
  API would otherwise give an unmatched name the first entry, silently.
- With `at=`, the secret must have exactly one entry; the job gets it as
  a file instead (as with `Secret.file`, below).

## 2. `ns.Secret.file`: a file

```python
aws = ns.Secret.file("~/.aws/credentials", at="/root/.aws/credentials")
gcp = ns.Secret.file("~/keys/gcp.json", at="/run/secrets/gcp.json")
task = ns.Task(fn, image=image, secrets=[gcp],
               env={"GOOGLE_APPLICATION_CREDENTIALS": "/run/secrets/gcp.json"})
```

```python
ns.Secret.file(
    path,           # the local file; ~ is this machine's home
    *,
    at,             # where the job sees it: an absolute path
    name=None,      # the SecretStash secret's name
)
```

- The file's bytes are stored as a SecretStash secret with one binary
  entry. Any content works, text or binary, up to 64 KiB (one secret
  payload, and the API's limit for an injected file).
- The job gets the file through the job API's own file injection: when a
  job is created, ns reads the pinned version's payload and sends it as
  the injected file at `at`. So the value goes from SecretStash straight
  into the job request, never into a record. A remote flow job does the
  same with its own credentials.
- The job gets **no** env var for it: the file is the only place the
  value appears in the container.
- `at` is an absolute path, because the API takes only clean absolute
  paths. The job's `$HOME` is not known when the job is created: in an
  image whose user is not root, give its home (the Isaac Sim image:
  `/isaac-sim/.aws/credentials`) or point the tool at the file with a
  plain env var (`AWS_SHARED_CREDENTIALS_FILE`).
- Paths under the task bucket (`/ns`, so `$NS_OUTPUT_DIR` too) and the
  runner's folder (`/ns-task`) are refused.
- Default name: `ns-file-` plus `at` with `/` and `.` as `-`:
  `/root/.aws/credentials` gives `ns-file-root-aws-credentials`.

Seen in the smoke test (below): missing parent folders are created
(755, root); the file is a read-only bind mount, mode 644, owned by
root, so a non-root image user can read it; a plain read of the job
returns the path with empty content.

## 3. `ns.Secret.value`: a value as an env var

```python
hf = ns.Secret.value("HF_TOKEN", os.environ["HF_TOKEN"])
wb = ns.Secret.value("WANDB_API_KEY", Path("~/.wandb_key").expanduser().read_text().strip())
```

```python
ns.Secret.value(
    name,           # the env var in the job, e.g. "HF_TOKEN"
    value,          # the value: a non-empty string, at most 64 KiB
    *,
    secret=None,    # the SecretStash secret's name
)
```

- The code passes the value; ns reads nothing from the local
  environment itself. Where it comes from (an env var, a file, a vault,
  a prompt) is the caller's choice, and a missing one fails in the
  caller's own line, before ns is involved.
- Stored as a SecretStash secret with one entry whose key is `name`; the
  job gets the env var by version id, as `JobSpec(secrets=)` does today.
- Default secret name: `ns-` plus `name` lowercased with `_` as `-`:
  `HF_TOKEN` gives `ns-hf-token`.
- `name` must be an env var name, and not one the library sets
  (`NEBIUS_IAM_TOKEN`, anything starting with `NS_`).
- The object holds the value in memory (it was handed over), never shows
  it, and does not put it into a record. A literal in source is
  documented as the last resort.

## What all three share

### The object

- Constructing a secret contacts nothing. For `file`, the local file
  must exist then, and it is read again when it is stored, so a changed
  file is picked up by the next run. `value` keeps the string it was
  given; a new value needs a new `Secret.value`.
- `repr` shows the kind, the secret's name and the env var or path:
  `Secret.file('ns-file-root-aws-credentials', at='/root/.aws/credentials')`.
  Never a value.

### Storing and reuse (`file`, `value`)

When the task is first prepared, on the machine that starts it:

1. Read the value.
2. Find the secret by name in the project. When it is missing, create
   it with the value as its first version.
3. When it exists, read its primary version. When the value is the
   same, use that version: nothing is written.
4. Otherwise add a new version, make it primary, and use it.

One line of progress per secret: `Stored secret ns-hf-token.`,
`Reusing secret ns-hf-token.`, or `Stored a new version of ns-hf-token.`
Each secret resolves once per process, under a lock. Versions are kept:
a run that is still going may be pinned to an older one.

### Pinned to a version

Every kind is resolved to a version id when the task is prepared. Every
attempt of a run (a preempted spot task tries again) and every task of
one flow run sees the same value, even if the secret changes meanwhile.

### Passing to a task

- `ns.Task(..., secrets=[...])` takes a sequence of `ns.Secret`.
- Two secrets that give the same env var, an env var also set in
  `env=`, or two files at one `at` fail at construction.
- The record holds, per secret, its kind, version id and env var or
  path. The job request gets env vars by version id, and files with the
  content read from SecretStash at create.

### Who needs which role

- Storing (`file`, `value`): the SecretStash editor role on the project.
- Giving a secret to a job, reading a payload to compare it, and
  injecting a file: the payload-viewer role, for the account that
  creates the jobs; in a remote flow, the flow's service account.
- The roles are `mysterybox.*` in the SDK installed now and
  `secretstash.*` after the rename; errors name both.

## Errors

| Case | Error | When |
|---|---|---|
| Empty or non-string value, value or local file over 64 KiB, local file missing | `ValidationError` naming the env var or path | construction (file size also when stored) |
| Bad or reserved env var name, `at` not absolute or under `/ns` or `/ns-task` | `ValidationError` | construction |
| Duplicate env var, env var also in `env=`, two files at one path | `ValidationError` | construction of the `Task` |
| `version` not found, or `at=` on a secret with more than one entry | `ValidationError` naming the secret | first run |
| Not allowed to store, read or give the secret | `AccessError` naming the role | first run, or a job create in a flow |

No error, progress line, record, dry-run output or Prefect artifact
contains a value. The task's details artifact lists each secret with
its kind, name, version and env var or path.

## Outside tasks

`JobSpec` and `EndpointSpec` keep taking `secrets={"NAME": "mbsec..."}`
and image strings, as decided in the review of PR #40. Whether they
should also take `ns.Secret`, which `file` needs to work there, is open.

## Smoke tests (2026-12-10, the demo project)

**File injection** (job `aijob-…1`, CPU,
`python:3.12-slim-bookworm`, dummy content `DUMMY_NOT_A_SECRET` at
`/root/.aws/credentials` and `/run/secrets/a/b/c.json`):

- Missing parents (`/root/.aws`, `/run/secrets/a/b`) were created, 755
  `root:root`.
- Each file: 644 `root:root`, a read-only bind mount from the VM disk
  (`/dev/vda1 ... ext4 (ro)`, not tmpfs). Writing it failed with
  "Read-only file system"; its folder stayed writable.
- No env var held the content.
- `GetJob` with the default view returned the paths with empty content;
  with view `SECRET` it returned the content (to the project's owner;
  which role grants that view is still not documented).

**The prototype, end to end** (jobs `aijob-…2`,
`aijob-…3`): a command task with
`Secret.value("HF_TOKEN", <dummy>)` and `Secret.file(<dummy>,
at="/root/.aws/credentials")`, run twice with new `Secret` objects.
Run 1 stored both secrets, run 2 reused them. Both jobs got `$HF_TOKEN`
with the right value and the file at its path (read-only, 644), and no
env var held the file's content.

## Proposed next

- **A read-only secrets bucket** for what one payload cannot carry:
  files over 64 KiB, whole folders (`~/.aws`, kube configs, cert
  bundles). Mounted only into the tasks that ask for it, with its
  S3 credentials from SecretStash.
- **Ask Nebius** for `FileInjection` with a SecretStash reference, as env
  vars have. Then no value would leave SecretStash at all, and ns would
  not read payloads at create.
- **Credentials for S3 volumes.** A volume's `s3_config` takes a
  SecretStash reference: a bucket in another region could be mounted,
  which ns cannot express today.
- **The flow job's own secrets**, `PrefectFlow(secrets=[...])`.
- **List and prune** the `ns-` secrets and their old versions.

Left out on purpose: reading local env vars, `.env` files and AWS
profiles inside ns. `Secret.value(name, os.environ[name])`, or
python-dotenv's `dotenv_values()`, does it in the caller's code.

## Open questions

1. **The dict form on `Task`.** Refuse `secrets={"HF_TOKEN":
   "mbsec-..."}` on a task, with the recovery
   `ns.Secret.existing(id="mbsec-...")`? 0.4.0 is the moment to do it.
2. **One name, different values.** Two people with `Secret.value("HF_TOKEN", ...)`
   in one project share `ns-hf-token`; each run makes its own value
   primary. Every run is correct (pinned), but the history alternates. A
   per-user default name avoids it.
3. **Comparing by reading the payload** (proposed) or by a hash kept in
   the version's description (no read, but a short password could be
   brute-forced).

## Order of work

1. `ns.Secret.existing`, `.value`, `.file`; storing and reuse; tests with
   a fake SecretStash.
2. `Task(secrets=[...])`: resolve when the task is prepared, records
   with version ids, payload read and file injection at job create, the
   details artifact.
3. Docs: reference page, a quickstart line, the roles.
4. Real project: a value secret in a function task, a file in a script
   task, both in a remote `PrefectFlow` with a service account, a rotated
   token picked up by the next run.
5. Then the proposed-next items.
