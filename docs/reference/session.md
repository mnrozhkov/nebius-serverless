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
| `push` | After `ns.login()` as `ns-pipeline`: your own account, which signed in. |
| `image_pusher` | After `ns.login()`: who image builds push as. |
| `project`, `region` | Where `create()` would put a job. `None` when they cannot be resolved; `problem` then says why. |

Credentials that Nebius rejects raise `AccessError` with the request id and what to do next. Every `AccessError` suggests running `ns.whoami()`. `quiet=True` suppresses the line and returns the same dict.

## `login`

```python
ns.login(project=None, *, profile=None, use_personal_token=False,
         pipeline_key_expiry=None, quiet=False) -> dict
```

Who the process is, and in which project it works. `ns.login()` signs in with the active profile of `~/.nebius/config.yaml` and works in its project (`parent-id`); `profile="name"` does the same with that profile. `project=` works in that project, signed in with the active profile. Both together raise `ValidationError`, and so does `ns.login()` when no profile is active or the profile names no project. Everything the process creates afterwards (jobs, endpoints, flow jobs) is created as that account, in that project. Returns `ns.whoami()` and prints its line.

| Call | Acts as |
| --- | --- |
| `ns.login()` | `ns-pipeline` of the active CLI profile's project. After `nebius profile activate <name>`, the same call signs in with the new profile. In code that others run, name the project: their active profile may be another one. |
| `ns.login(project="project-…")` | That project's pipeline service account, `ns-pipeline`. You sign in first, through the active Nebius CLI profile (the CLI opens the browser only when the login is missing or expired, and only where a person can answer); then ns asks Nebius for access tokens of the account, as you. No key is made. |
| `ns.login(project=…, pipeline_key_expiry="72h")` | The same account, with a temporary key, for flows that run longer than your Nebius login lasts. Only an admin of the project can make it. |
| `ns.login(profile="ci")` | `ns-pipeline` of the project of the CLI profile `ci`, through that profile. A profile made for a service account (`nebius profile create ci --service-account-file …`) needs no browser. |
| `ns.login(project=…, use_personal_token=True)` | You, in that project, and your own token may leave this machine: builds push with it when you may not act as `image-pusher`, and a remote flow job gets it. One warning. For a project without the accounts below, or when you are not in the group `ns-pipeline-users`. |

The account names are the same in every project: `ns-pipeline` runs jobs, and `image-pusher` pushes images. [`examples/setup/new_project.sh`](../guides/project-setup.md) makes both, once per project. There is no argument for another name.

**A login makes no key.** Nebius gives an admin of a service account access tokens of that account (impersonation). Members of the group `ns-pipeline-users` are admins of the two accounts, and only of them. Anyone else gets an `AccessError` that says so.

| Token of | Used for | Where it goes |
| --- | --- | --- |
| `ns-pipeline` | everything this process creates | this process, and each flow job it starts |
| `image-pusher` | image builds | the build job |

**Such a token ends when your own Nebius login does**, at most 12 hours after you signed in; Nebius gives no longer one. On your machine ns asks for a new one while your login lasts. A flow job cannot, so your login's end is the longest `timeout` of a flow.

**For a longer flow, pass `pipeline_key_expiry="72h"`.** The login then makes a temporary key of `ns-pipeline`, and the flow job gets the key and renews its own tokens. Making a key needs `admin` on the project. The value is a duration (`"72h"`, seconds, or a `timedelta`); the key ends exactly after that time, counted from the login. Give the flow a shorter `timeout` (`"71h"` here), because its images are built first. It is kept in a private file of this process and in the flow jobs it starts, never in SecretStash, and ends by itself. A token made from it lives 12 hours, also past the key's end.

The region is always the project's. In a project that is not set up the login raises, and says to run the setup script or to use `use_personal_token=True`.

**`ns.login` can be called again**, to be another account or to work in another project: the new login replaces the old one. The same call again does nothing while your login lasts, and returns `ns.whoami()` (a notebook cell run twice); it signs you in again when your login has ended or Nebius rejects it, and with `pipeline_key_expiry` it always makes a new key. A login that fails leaves the process as it was, and deletes a key it made. A new login closes the connections of the old one, so let runs you are waiting on finish first. There is no `ns.configure`: the project comes from `ns.login`.

Image builds push as `image-pusher`, with a token of its own ([Push credentials](images.md#push-credentials)), so the credentials of `ns-pipeline` never reach a build job. When you may not act as `image-pusher`, or the project has none, the login passes and says so, and builds are refused. `whoami()` also returns `push`: your account, which signed in, and `image_pusher`: who builds push as.

A process that never calls `ns.login` runs as the active CLI profile (or `NEBIUS_IAM_TOKEN`): as you, with your token kept on your machine, in the profile's project or the `project=` of a call. It can run jobs, tasks and local flows; remote flows are refused.

A flow job gets a token of `ns-pipeline`, or the login's key, as an injected file, stored nowhere else. **Every `editor` of the project can read that file** (`nebius ai job get --view secret`, also after the run) and act as `ns-pipeline` until it ends. The same goes for your token in personal token mode. Started as you, a flow job is refused, unless you signed in with `ns.login(project=…, use_personal_token=True)`: then it gets your access token, which it cannot renew. A flow run in your own process (`remote_job=False`) needs your login for as long as it starts tasks. `submit` refuses a flow job whose `timeout` ends after what it signs in with. Pass a shorter `timeout`, or sign in with a longer `pipeline_key_expiry`. Without a `timeout`, a flow job that gets a token, of `ns-pipeline` or your own, may run until your login ends, and `submit` says how long that is.

!!! note "The `ns-pipeline` key is a temporary solution"
    The right way is a flow job that renews its own token from
    `http://metadata.nebius.internal/v1/iam/sa/token`, so that no key
    leaves your machine. That address does not work right in Nebius jobs
    yet. When it does, `pipeline_key_expiry` goes away.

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
