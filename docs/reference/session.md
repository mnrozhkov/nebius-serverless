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
ns.login(project=None, *, profile=None, use_personal_token=False, quiet=False) -> dict
```

Who the process is, and in which project it works. By default the project is the one of the active Nebius CLI profile (`parent-id` in `~/.nebius/config.yaml`); `profile="name"` selects another profile, and `project=` overrides the profile's project. Without a project in either, the login raises `ValidationError`. Everything the process creates afterwards (jobs, endpoints, flow jobs) is created as that account, in that project. Returns `ns.whoami()` and prints its line.

| Call | Acts as |
| --- | --- |
| `ns.login()` | The pipeline service account `ns-pipeline` of the CLI profile's project. You sign in first, through the active Nebius CLI profile (the CLI opens the browser only when the login is missing or expired, and only where a person can answer); then its key is read from the SecretStash secret `sa-key-ns-pipeline` in the project. |
| `ns.login("project-…")` | The same, in that project. |
| `ns.login(profile="ci")` | `ns-pipeline` of the project of the CLI profile `ci`; the key is read as `ci`. A profile made for a service account (`nebius profile create ci --service-account-file …`) needs no browser. |
| `ns.login(use_personal_token=True)` | You, in the profile's project (or `project=`), and your own token may leave this machine: builds push with it where the project has no `image-pusher`, and a remote flow job gets it. One warning. For a project without the accounts below. |

The account names are the same in every project: `ns-pipeline` runs jobs, and `image-pusher` pushes images. [`examples/setup/new_project.sh`](../guides/project-setup.md) makes both, with their keys, once per project. There is no argument for another name.

The key is checked before anything is created: the secret must hold one entry, a service-account key file; signing in with it must succeed, as a service account named `ns-pipeline`. A key that expires within 14 days gives a warning. The process works in the login's project; the region is always the project's. Without `sa-key-ns-pipeline` the login raises, and says to run the setup script or to use `use_personal_token=True`. A login that fails changes nothing, and can be tried again.

**`ns.login` can be called again**, to be another account or to work in another project: the new login replaces the old one. The same call again does nothing and returns `ns.whoami()` (a notebook cell run twice). A login that fails leaves the process as it was. A new login closes the connections of the old one, so let runs you are waiting on finish first. There is no `ns.configure`: the project comes from `ns.login`.

After `ns.login(project=…)` the process has two identities. Jobs, secrets and the task bucket are the service account's. Image builds use your credentials, the person who signed in, to get a token of `image-pusher` ([Push credentials](images.md#push-credentials)), so the service account's token never reaches a build job. `whoami()` then also returns `push`: your account, and `image_pusher`: who builds push as.

`login` checks the push account at once: it makes a token from the key in `sa-key-image-pusher`, read as you, or by impersonating `image-pusher` (admins), and keeps nothing. The login **fails** when `image-pusher` exists but gives you no token, or when it cannot be looked up. Without `image-pusher` in the project the login passes, but builds are refused, unless you signed in with `use_personal_token=True`: then they push with your own token.

A process that never calls `ns.login` runs as the active CLI profile (or `NEBIUS_IAM_TOKEN`): as you, with your token kept on your machine, in the profile's project or the `project=` of a call. It can run jobs, tasks and local flows; remote flows are refused.

The key secret is made once, for example:

```bash
nebius iam auth-public-key generate --service-account-id serviceaccount-… \
  --expires-at 2027-03-31T00:00:00Z --output key.json
nebius secretstash secret create --parent-id project-… --name sa-key-ns-pipeline \
  --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . key.json)}]"
rm key.json
```

The key must be stored as text (`string_value`): a job gets env vars from text entries only, and a flow job gets the key as one.

A flow job started by a service account gets the same key version by reference, never a copy, and signs in with the same checks; it renews its tokens from the key. Started as you, it is refused, unless you signed in with `ns.login(project=…, use_personal_token=True)`: then it gets your access token as an injected file, stored nowhere else, which it cannot renew. A flow run in your own process (`remote_job=False`) as you warns: tasks it starts after your login ends fail. `submit` refuses a flow job that could outlive what it signs in with: a key that expires, or an access token that ends, before the flow job's `timeout`. Rotate the key, sign in as a service account for long runs, or pass a shorter `timeout`.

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
