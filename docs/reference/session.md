---
search:
  boost: 2
---

# Session and auth

Calls that apply to the whole process: who it is signed in as, how it authenticates, the shared Nebius SDK, and diagnostic logs. Import the package as `ns`.

## `whoami`

```python
ns.whoami(*, profile=None, project=None, quiet=False) -> dict
await ns.whoami_async(*, profile=None, project=None, quiet=False) -> dict
```

A cheap, read-only check: one IAM `GetProfile` call through the shared SDK, then the same project and region resolution `create()` uses, so the two cannot disagree. It creates, lists and changes nothing. It prints one line on stderr, such as `Signed in as user Ada ada@example.com (useraccount-…) via the active CLI profile. Jobs go to project-… in eu-north1.`, and returns:

| Key | Meaning |
| --- | --- |
| `account` | `kind` (`user`, `service_account` or `anonymous`), `id`, and `name` / `email` when the API returns them. |
| `auth` | `source` (`profile`, `env` or `service_account`) and a `detail` that names a profile, variable or secret, never a secret's value. |
| `project`, `region` | Where `create()` would put a job. `None` when they cannot be resolved; `problem` then says why. |

Credentials that Nebius rejects raise `AccessError` with the request id and what to do next. Every `AccessError` suggests running `ns.whoami()`. `quiet=True` suppresses the line and returns the same dict.

## `login`

```python
ns.login(project=None, *, profile=None, use_personal_token=False,
         pipeline_key_expiry="72h", pusher_key_expiry="2h", quiet=False) -> dict
```

Who the process is, and in which project it works. Name the project or the CLI profile, one of the two; none or both raises `ValidationError`. `project=` works in that project and signs in with the active profile of `~/.nebius/config.yaml`; `profile="name"` signs in with that profile and works in its project (`parent-id`). Everything the process creates afterwards (jobs, endpoints, flow jobs) is created as that account, in that project. Returns `ns.whoami()` and prints its line.

| Call | Acts as |
| --- | --- |
| `ns.login(project="project-…")` | That project's pipeline service account, `ns-pipeline`. You sign in first, through the active Nebius CLI profile (the CLI opens the browser only when the login is missing or expired, and only where a person can answer); then the login makes new temporary keys, as you. |
| `ns.login(profile="ci")` | `ns-pipeline` of the project of the CLI profile `ci`; the keys are made as `ci`. A profile made for a service account (`nebius profile create ci --service-account-file …`) needs no browser. |
| `ns.login(project=…, use_personal_token=True)` | You, in that project, and your own token may leave this machine: builds push with it when you may not act as `image-pusher`, and a remote flow job gets it. One warning, no keys. For a project without the accounts below, or when you are not in the group `ns-pipeline-users`. |

The account names are the same in every project: `ns-pipeline` runs jobs, and `image-pusher` pushes images. [`examples/setup/new_project.sh`](../guides/project-setup.md) makes both, once per project, in a project of their own next to it, `<project's name>-accounts`. There is no argument for another name.

**The login makes two keys**, as you. Nebius lets only an `admin` of the project an account is in make its keys. Members of the group `ns-pipeline-users` are admins of `<project's name>-accounts`, which holds nothing but the two accounts; in the project itself they are editors. Anyone else gets an `AccessError` that says so.

| Key | Ends after | Used for | Where it is |
| --- | --- | --- | --- |
| `ns-pipeline` | `pipeline_key_expiry`, 72 hours (plus one hour, so that a flow with the same `timeout` still fits after its images are built) | everything this process creates, and the flow jobs it starts, which start their tasks with it | a private file of this process, and an injected file of each flow job |
| `image-pusher` | `pusher_key_expiry`, 2 hours | a token for each image build | a private file of this process |

The lifetimes are durations: `"12h"`, seconds, or a `timedelta`. Each login has its own keys. They are not in SecretStash, and end by themselves; nothing needs to be rotated. An access token made from a key lives 12 hours, also when the key ends sooner: Nebius gives no shorter one. The region is always the project's. In a project that is not set up the login raises, and says to run the setup script or to use `use_personal_token=True`.

**`ns.login` can be called again**, to be another account or to work in another project: the new login replaces the old one. The same call again does nothing while its keys last, and returns `ns.whoami()` (a notebook cell run twice); when the push key has ended, or a flow of `pipeline_key_expiry` no longer fits, it makes new ones. A login that fails leaves the process as it was, and deletes the keys it made. A new login closes the connections of the old one, so let runs you are waiting on finish first. There is no `ns.configure`: the project comes from `ns.login`.

Image builds push as `image-pusher`, with a token made from its key ([Push credentials](images.md#push-credentials)), so the `ns-pipeline` key and its tokens never reach a build job. Without `image-pusher` the login passes, but builds are refused. `whoami()` also returns `push`: your account, which signed in, and `image_pusher`: who builds push as.

A process that never calls `ns.login` runs as the active CLI profile (or `NEBIUS_IAM_TOKEN`): as you, with your token kept on your machine, in the profile's project or the `project=` of a call. It can run jobs, tasks and local flows; remote flows are refused.

A flow job gets the login's `ns-pipeline` key as an injected file, stored nowhere else, and renews its tokens from it. **Every `editor` of the project can read that file** (`nebius ai job get --view secret`, also after the run) and act as `ns-pipeline` until the key ends. The same goes for your token in personal token mode. Started as you, it is refused, unless you signed in with `ns.login(project=…, use_personal_token=True)`: then it gets your access token as an injected file, stored nowhere else, which it cannot renew. A flow run in your own process (`remote_job=False`) as you warns: tasks it starts after your login ends fail. `submit` refuses a flow job that could outlive what it signs in with: a key or an access token that ends before the flow job's `timeout`. Pass a longer `pipeline_key_expiry`, sign in as the service account for long runs, or pass a shorter `timeout`.

!!! note "The `ns-pipeline` key is a temporary solution"
    The right way is a flow job that renews its own token from
    `http://metadata.nebius.internal/v1/iam/sa/token`, so that no key
    leaves your machine. That address does not work right in Nebius jobs
    yet. When it does, ns will stop making the key.

## Which credentials a call uses

The first that applies:

| Source | Set by |
| --- | --- |
| The pipeline service account `ns-pipeline` | `ns.login(project=…)` |
| `NEBIUS_IAM_TOKEN` | the environment. With no CLI config file it is the only credential; with one, it still comes before the profile's own login, as in the CLI |
| A CLI profile (you) | `ns.login(project=…, use_personal_token=True)`, or no `login` call: the active profile in `~/.nebius/config.yaml`. The `NEBIUS_PROFILE` variable is not read |

A per-call `profile=` (on a job, task or spec) picks a CLI profile, and raises `ValidationError` while the process acts as a service account. Without a CLI config file there is no profile to read a project from, so `create()` raises `ValidationError` until `project=` on the call, or `ns.login(project=…)`, names one. No credential value appears in errors, logs, `repr`, or `diagnostics()`. `job.dry_run()` shows the credentials a create would use, under `created_as`.

To authenticate a CI run, see [Run in CI](../guides/ci.md).

## `close`

```python
ns.close() -> None
```

All calls in one process share one Nebius SDK per profile: it opens on the first call that needs it and closes at interpreter exit. A forked child opens its own, and a project's region is looked up once per process. `close()` releases the SDK early, for example in a long-running service; the next call opens a new one.

## `configure_logging`

```python
ns.configure_logging(*, level="INFO") -> None
```

`level` is a logging name such as `"DEBUG"` or `"INFO"`, or a numeric level.

`configure_logging(level="INFO")` sets the `nebius_serverless` logger level. When the application has not already attached a handler, it adds one stderr `StreamHandler` and turns propagation off. Call it again to change the level; the helper keeps a single handler of its own. An application handler is left in place, including its level, filters, and the current propagation setting. Applications that already configure logging should set the `nebius_serverless` logger themselves.

Debug lines can append `event`, `operation_id`, `request_id`, `job_id`, `attempt`, `duration_ms`, and `status_code` when those values exist. `operation_id` identifies the local call. It is not a server request id. Records do not include environment values, credentials, headers, or request bodies.

```python
ns.configure_logging(level="DEBUG")
job.wait(quiet=True)  # no progress; DEBUG records still emit
```

## `diagnostics`

```python
ns.diagnostics() -> dict
```

`diagnostics()` returns a JSON-serializable dict and prints nothing:

| Key | Meaning |
| --- | --- |
| `version` | Package version. |
| `python` | Python version. |
| `platform` | OS platform. |
| `presentation` | `plain` or `interactive` for the current stderr. |

It does not report an ambient quiet switch. A call can still pass `quiet=True`. No profile, credentials, environment values, or job records are included.

It does not contact Nebius.
