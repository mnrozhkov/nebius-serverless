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
| `auth` | `source` (`profile`, `env`, `service_account` or `sdk`) and a `detail` that names a profile, variable or secret, never a secret's value. |
| `project`, `region` | Where `create()` would put a job. `None` when they cannot be resolved; `problem` then says why. |

Credentials that Nebius rejects raise `AccessError` with the request id and what to do next. Every `AccessError` suggests running `ns.whoami()`. `quiet=True` suppresses the line and returns the same dict.

## `login`

```python
ns.login(service_account=None, *, profile=None, project=None, image_pusher="image-pusher", use_personal_token=False, quiet=False) -> dict
```

Who the process is. Everything it creates afterwards (jobs, endpoints, flow jobs, image builds) is created as that account. Returns `ns.whoami()` and prints its line.

| Call | Acts as |
| --- | --- |
| `ns.login()` | You, through the active Nebius CLI profile. The CLI opens the browser only when the login is missing or expired, and only where a person can answer (a terminal or a notebook, not CI). |
| `ns.login(profile="ci")` | The CLI profile `ci`. A profile made for a service account (`nebius profile create ci --service-account-file …`) needs no browser. |
| `ns.login(service_account="perfect-pipeline")` | The service account `perfect-pipeline`. Its key is read, with the login above, from the SecretStash secret `sa-key-perfect-pipeline` in the current project. |
| `ns.login(profile="ci", service_account="perfect-pipeline")` | The key is read as profile `ci`, then the process acts as `perfect-pipeline`. |
| `ns.login(service_account="perfect-pipeline", image_pusher="team-pusher")` | As above; image builds push as the service account `team-pusher` (key in `sa-key-team-pusher`). |
| `ns.login(image_pusher=None)` | You; image builds are off in this process. |
| `ns.login(use_personal_token=True)` | You, and your own token may leave this machine: builds push with it where the project has no push account, and a remote flow job gets it. One warning. Not with `service_account`. |

With `service_account`, the key is checked before anything is created: the secret must hold one entry, a service-account key file; signing in with it must succeed, as a service account with exactly that name. A key that expires within 14 days gives a warning. The project becomes the service account's own, unless `project=` says otherwise; the region is always the project's. A key that does not check out raises, and the process stays signed in as you.

After `ns.login(service_account=…)` the process has two identities. Jobs, secrets and the task bucket are the service account's. Image builds use your credentials, the person who signed in, to get a token of the push account, so the service account's token never reaches a build job. `whoami()` then also returns `push`: your account.

`image_pusher` names the push account, `image-pusher` by default ([Push credentials](images.md#push-credentials)). `login` checks it at once: it makes a token from the account's key in `sa-key-<image_pusher>`, read as you, or by impersonating it (admins), and keeps nothing. The login **fails** when the account exists but gives you no token, when it cannot be looked up, or when a name other than the default names no account; after `service_account=`, the process then stays you. Without the default `image-pusher` in the project the login passes, but builds are refused, unless you signed in with `use_personal_token=True`: then they push with your own token. A service account's builds are always refused then. `whoami()` returns `image_pusher`: who builds push as.

The key secret is made once, for example:

```bash
nebius iam auth-public-key generate --service-account-id serviceaccount-… \
  --expires-at 2027-03-31T00:00:00Z --output key.json
nebius secretstash secret create --parent-id project-… --name sa-key-perfect-pipeline \
  --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . key.json)}]"
rm key.json
```

The key must be stored as text (`string_value`): a job gets env vars from text entries only, and a flow job gets the key as one.

A flow job started by a service account gets the same key version by reference, never a copy, and signs in with the same checks; it renews its tokens from the key. Started as you, it is refused, unless you signed in with `ns.login(use_personal_token=True)`: then it gets your access token as an injected file, stored nowhere else, which it cannot renew. A flow run in your own process (`remote_job=False`) as you warns: tasks it starts after your login ends fail. `submit` refuses a flow job that could outlive what it signs in with: a key that expires, or an access token that ends, before the flow job's `timeout`. Rotate the key, sign in as a service account for long runs, or pass a shorter `timeout`.

## `configure`

```python
ns.configure(*, project=None, sdk=None) -> None
```

The process's defaults: `project` for calls that pass none, or `sdk`, a `nebius.sdk.SDK` you built (used as-is and never closed by this package). It never changes who the process is; `ns.configure()` with no arguments restores these defaults. The region is always the project's: the profile's when it names one, otherwise looked up once per project.

## Which credentials a call uses

The first that applies:

| Source | Set by |
| --- | --- |
| A custom SDK | `ns.configure(sdk=…)` |
| A service account | `ns.login(service_account=…)` |
| `NEBIUS_IAM_TOKEN` | the environment. With no CLI config file it is the only credential; with one, it still comes before the profile's own login, as in the CLI |
| A CLI profile | `ns.login(profile=…)`, `NEBIUS_PROFILE`, or the active profile in `~/.nebius/config.yaml` |

A per-call `profile=` (on a job, task or spec) picks a CLI profile, and raises `ValidationError` while the process acts as a service account. Without a CLI config file there is no profile to read a project from, so `create()` raises `ValidationError` until `project=` or `configure(project=…)` names one. No credential value appears in errors, logs, `repr`, or `diagnostics()`. `job.dry_run()` shows the credentials a create would use, under `created_as`.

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
