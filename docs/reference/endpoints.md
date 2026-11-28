---
search:
  boost: 2
---

# Endpoints

Reference for the endpoints surface of `nebius_serverless`. The jobs surface is in [Jobs](jobs.md).

An endpoint is a container that stays up and answers on a managed URL. A job runs a command and finishes. Creating an endpoint allocates the machine, and it bills while it runs, until it is stopped or deleted. Closing the process does neither.

Import the package as `ns`. Machine selection (`gpu`, `cpu`), pricing, volumes, env handling, and the error types are the same as for [JobSpec](jobs.md#jobspec).

How an endpoint moves through its states, and the calls that move it. [How jobs, endpoints and tasks work](../quickstarts/concepts.md) explains each one.

--8<-- "docs/includes/diagrams/endpoint.md"

## Contract

| Name | Role |
| --- | --- |
| `EndpointSpec` | Data: what one endpoint runs. No cloud id. |
| `Endpoint` | One Nebius endpoint built from a spec, created once with `create()`. |
| `endpoints` | Fetch an endpoint from a saved id. |

```python
spec = ns.EndpointSpec(image="vllm/vllm-openai:v0.19.1", port=8000, gpu="h100")
endpoint = ns.Endpoint(spec).create()
endpoint.wait(probe="/v1/models")
```

Constructing an `EndpointSpec` or an `Endpoint`, loading YAML, or importing the package does not authenticate, upload, or create. Only `create()` creates the endpoint, once. For another endpoint, build another: `ns.Endpoint(spec).create()`. Each one bills for compute while it runs. A stopped endpoint is not billed for compute or its disk; mounted volumes still bill ([pricing](https://docs.nebius.com/serverless/pricing-quotas)).

Synchronous methods also work inside a running event loop, such as a Jupyter cell: there they run on a worker thread and block until they end. The awaited twins (`create_async`, `get_async`, `wait_async`, `stop_async`, `start_async`, `delete_async`, `endpoints.get_async`) keep the loop responsive. Cancelling an await does not delete the endpoint. Only `delete` / `delete_async` requests deletion.

This package does not stream endpoint logs. Log access stays on the CLI and the web console.

`create`, `get`, `wait`, `delete`, and `endpoints.get`, plus their awaited twins, print progress on stderr the same way as the job calls ([Progress, logs, and diagnostics](../guides/progress.md)). `wait` ends with the URL under the `RUNNING` line. `quiet=True` is keyword-only and suppresses progress for that call only. `dry_run()` prints nothing.

### `EndpointSpec`

```python
ns.EndpointSpec(
    *,
    image,
    command=None,
    port=None,
    ports=None,
    gpu=None,
    cpu=None,
    platform=None,
    preset=None,
    pricing=None,
    auth="token",
    token=None,
    token_secret=None,
    volumes=None,
    inject_files=None,
    env=None,
    secrets=None,
    name=None,
    disk=None,
    shm=None,
    working_dir=None,
    registry_secret=None,
    spot_policy=None,
    subnet_id=None,
    profile=None,
    project=None,
)
```

| Parameter | Required | Meaning |
| --- | --- | --- |
| `command` | no | `None` keeps the image entrypoint. A nonempty list of strings overrides it. The first element is the container command. Further elements are POSIX-quoted and joined into the single `args` string. A one-element command omits `args`. A shell string is rejected. |
| `image` | yes | `name:tag` or `registry/path@sha256:<64 hex>`. Sent unchanged. The client does not resolve a tag to a digest. |
| `port` | one of | One HTTP container port, an integer from 1 to 65535. The platform serves it at a managed `https://` URL. Shortcut for `ports=[port]`. |
| `ports` | one of | Several ports, in the CLI's `--container-port` syntax: an int is an HTTP container port, and a string is `HOST[:CONTAINER][/http\|tcp\|udp]`, for example `[8000, "6379/tcp", "80:8080"]`. The protocol defaults to http and is case-insensitive. An HTTP port gets an `https://` URL, a TCP port a `tls://HOST:443` URL, and a UDP port no managed URL. Pass exactly one of `port` and `ports`. A repeated container port and protocol raises `ValidationError`. Token auth (the default) needs exactly one port, and it must be HTTP: Nebius rejects an extra TCP or UDP port behind its auth proxy (checked live). Other port sets need `auth="none"`. |
| `gpu` | no | GPU selector `MODEL[:COUNT]`, such as `"h100"`; Nebius picks the platform and preset. See [Machine selection](../guides/machines.md). |
| `cpu` | no | CPU selector `FAMILY:VCPUS`, such as `"amd:16"`. Excludes `gpu`. |
| `platform` | no | Explicit platform id. Excludes `gpu` and `cpu`. |
| `preset` | no | Explicit preset id. When omitted, the client sends the minimal preset for the chosen platform. An unknown platform id requires `preset`. |
| `pricing` | no | `"spot"` or `"on-demand"`. When omitted (`None`), a GPU machine is spot and a CPU machine is on-demand. `"spot"` is preemptible and follows the current price: a preempted endpoint goes to `STOPPED`, and `start()` runs it again. `"spot"` on CPU raises `UnsupportedFeature`. Any other value raises `ValidationError`. |
| `auth` | no | `"token"` (default) or `"none"`. With `"token"`, callers send `Authorization: Bearer <token>`. `"none"` is a public URL: anyone who has it can call the endpoint, and you pay for it. The default differs from the CLI's `--auth none` on purpose and matches Nebius's own endpoint templates. Token auth needs exactly one HTTP port, which this contract already requires. Any other value raises `ValidationError`. |
| `token` | no | Bearer token sent when `auth="token"`. Setting it with `auth="none"` raises `ValidationError`. When omitted, the client generates a random token on each create, sets `Endpoint.token`, and prints a notice. `Endpoint.reveal_token()` fetches it again later. The value is left out of `repr`, dry-run descriptions, and exception text. |
| `subnet_id` | no | Sent when set. Omit it when the project has a single subnet. |
| `volumes` | no | Mount strings, same form as `JobSpec`: an `s3://<bucket name>` is looked up and sent as the bucket's id on `create()` and `dry_run(server=True)`. The `s3://` `:profile` suffix raises `UnsupportedFeature`. |
| `inject_files` | no | `local_path:container_path` strings, same form and 64 KiB limit as `JobSpec`. Files are read on create. Not a YAML key, as for `JobSpec`. |
| `env` | no | `dict[str, str]`. Values are sent on create and left out of dry-run descriptions and exception text. Use `secrets` for tokens. |
| `name` | no | Console label (`metadata.name`), sent unchanged on every create. When omitted, each `create()` generates a new `endpoint-` plus 12 hex characters and the returned handle's `name` is the one sent, so a loop over one recipe gives distinct names. A dry run generates one too, so it cannot predict the name a later create sends. The recipe's `name` attribute stays `None`. It is not a lookup key. |
| `disk` | no | CLI size string, passed through, such as `500Gi`. When omitted, the request uses `250Gi`. |
| `profile` | no | Nebius SDK profile name. When omitted, the active profile is used. |
| `project` | no | Project id. Overrides the profile's project. |
| `token_secret` | no | MysteryBox secret id (`mbsec-…`) or version id (`mbsecver-…`) whose payload has `AUTH_TOKEN`. Sent as `auth_token_mysterybox_secret`. Requires `auth="token"` and cannot be combined with `token`; either mistake raises `ValidationError`. No token is generated, `Endpoint.token` is `None`, and the dry-run description shows `"token": "secret"` with the id. |
| `working_dir` | no | Container working directory, at most 128 characters. When omitted, the image `WORKDIR` applies. |
| `secrets` | no | `dict[str, str]` of env name to MysteryBox id: a secret id (`mbsec-…`, latest version) or a version id (`mbsecver-…`). The container gets the payload entry whose key matches the name, or the first entry. Names follow `[A-Za-z_][A-Za-z0-9_]*` and must not repeat an `env` key. Ids are shown in dry-run descriptions; values never reach the client. |
| `registry_secret` | no | MysteryBox secret version id (`mbsecver-…`) for a private image registry. The payload must have `REGISTRY_USERNAME` and `REGISTRY_PASSWORD`. A secret id (`mbsec-…`) raises `ValidationError`, unlike in `secrets`: the API field is `registry_credentials.mysterybox_secret_version`, so registry credentials are pinned to one version. The CLI resolves a secret name or id to a version for you (`--registry-secret`); this client does not yet. |
| `spot_policy` | no | Pricing policy id that caps the spot price. Requires `pricing="spot"`, otherwise `ValidationError`. Sent as `pricing_model.spot_pricing_policy` in place of `follows_spot_price`: the VM is preempted when the spot price exceeds the cap. |
| `shm` | no | `/dev/shm` size in the `disk` syntax, such as `64Gi`, or `0`. An integer is taken as bytes. When omitted, a GPU machine gets `16Gi` and a CPU machine sends none, matching the CLI's `--shm-size` default. Sent as `shm_size_bytes`. |

There is no `timeout` or `restart_attempts` parameter. An endpoint has no job deadline, and the endpoint API has no restart count. `shm` follows the job rule: `16Gi` on GPU, none on CPU, unless set.

Each argument is readable as an attribute of the same name. `port` is `None` when `ports` was used, and `ports` holds normalized strings such as `"8000/http"`. `token` is a Pydantic `SecretStr`: `spec.token.get_secret_value()` reads it, and it is `None` when it will be generated or read from `token_secret`. `command` is `None` when the image entrypoint is kept. `env` and `secrets` are dicts.

`EndpointSpec` is data, as [`JobSpec`](jobs.md#specs-are-data) is: frozen, compared by value, with `clone(**changes)`, `to_dict(redact=True)`, `to_yaml(redact=True)`, `from_yaml(path)`, `model_json_schema()` and `model_validate(data)`. `to_dict` and `to_yaml` write the token as `"<hidden>"` unless `redact=False`.

### `EndpointSpec.from_yaml`

```python
ns.EndpointSpec.from_yaml(path) -> EndpointSpec
```

Load a schema-version-1 endpoint document. Relative strings inside the document are not expanded.

Allowed keys: `schema_version`, `kind`, `image`, `command`, `port`, `ports`, `gpu`, `cpu`, `platform`, `preset`, `pricing`, `auth`, `subnet_id`, `volumes`, `env`, `name`, `disk`, `token_secret`, `working_dir`, `secrets`, `registry_secret`, `spot_policy`, `shm`.

`schema_version` must be `1` and `kind` must be `endpoint`. A `kind: job` document is rejected and points at `JobSpec.from_yaml`; `JobSpec.from_yaml` does the same for `kind: endpoint`. `command` may be omitted. When present it is a list of strings. `port` is an integer; `ports` is a list in the Python form, and only one of them may be set. `gpu` may be omitted for CPU. `gpu: cpu` is rejected. Unknown keys, duplicate keys, aliases, anchors, tags, merge keys, and a document over 1 MiB are rejected. `env` values are treated like the Python values: sent on create, omitted from dry-run descriptions and exception text. A `token` key is rejected with `ValidationError`, because YAML files are often committed: store the token in MysteryBox and set `token_secret`, or pass `token=` in Python. The error never contains the value.

### Changing a spec

Use `spec.clone(**changes)`, which checks a change like the constructor's arguments. `spec.clone()` equals `spec`.

Pydantic's `model_copy(update=...)` and `model_construct()` skip those checks. `ns.Endpoint(spec)` checks the spec it gets again and raises `ValidationError` with the constructor's message, without env values or tokens. So a spec made that way cannot be created, dry-run, or turned into a CLI command. A valid spec is kept as it is: `ns.Endpoint(spec).spec == spec`.

## Endpoint

One endpoint on Nebius: built from a spec, created once, then used.

```python
ns.Endpoint(spec)
ns.Endpoint(*, image, **fields)           # the EndpointSpec fields
ns.Endpoint(command, *, image, **fields)  # with a command
```

Building an `Endpoint` contacts nothing. `create()` sends the endpoint once and sets `id` and `token`. The other calls need a created endpoint. `ns.Endpoint(spec)` checks the spec again (see [Changing a spec](#changing-a-spec)).

[`ns.endpoints.get(id)`](#endpointsget) returns an `Endpoint` for one that already exists. Its spec is not known, so `spec`, `dry_run`, `to_cli` and `create` raise on it. Use `record`.

Property reads do not perform I/O.

| Property | Meaning |
| --- | --- |
| `spec` | The spec this endpoint was built from. Raises on one from `endpoints.get`. |
| `id` | Nebius endpoint id, or `None` before `create()`. |
| `name` | Display name: the spec's `name`, or the one `create()` generated. |
| `status` | Raw `status.state` string. Before the first successful fetch, this is the state from the create response, or `None` when create did not include one. |
| `record` | Last fetched endpoint JSON, or `None` before the first successful `get` or `wait`. `spec.auth_token` is removed from fetched JSON. |
| `url` | The first managed `https://` URL in the last fetch, or `None` when it has none. |
| `urls` | Every managed URL in the last fetch, in API order: `https://` for HTTP ports, `tls://` for TCP ports. |
| `token` | Bearer token from this create call or from `reveal_token()`. `None` when `auth="none"`, with `token_secret`, and on an endpoint from `endpoints.get` until `reveal_token()`. |

### `Endpoint.dry_run`

```python
endpoint.dry_run(*, server=False, region=None, project=None) -> dict
```

The create request as data. Creates nothing. Project and region come from `project=` / `region=` when passed, otherwise from the active SDK profile (`profile=` on the spec selects it). A missing or ambiguous project or region raises `ValidationError`.

The description includes `image`, `command` and `args` when a command was set, `ports` (normalized strings such as `["8000/http", "6379/tcp"]`), `project`, `region`, `gpu`, `cpu` or `platform` and `preset`, `pricing`, `auth`, `token` when `auth="token"`, `subnet_id` when set, `volumes` when set, `inject_files` when set, `env` (key names only), `name`, `disk`, and `shm` when sent. `token` is the word `"provided"` or `"generated"`, never the value. Env values and inject-file contents are not included.

`server=True` also sends the request to Nebius with `dry_run` set: Nebius validates it and creates nothing. Its answer is under `"server"`. A rejection raises what `create()` would raise. Bucket names in `volumes` are looked up first.

### `Endpoint.to_cli`

```python
endpoint.to_cli(*, project=None) -> str
```

The `nebius ai endpoint create` command for this spec, as for [`Job.to_cli`](jobs.md#jobto_cli): `--container-port` per port, `--auth`, and `--token-secret` by id. A `token=` value is never printed; a `#` note says to add `--token` yourself.

### `Endpoint.create`

```python
endpoint.create(*, region=None, project=None, idempotency_key=None, quiet=False) -> Endpoint
```

Creates the endpoint on Nebius, once, and returns this `Endpoint`. It blocks until Nebius has accepted the endpoint and the id is known. It does not wait until the URL is ready: acceptance is not readiness. A second `create()` on the same `Endpoint` raises `ValidationError`. Without `token` or `token_secret`, a random token is generated, kept in `endpoint.token`, and a notice is printed.

`region` and `project` work as for `dry_run`. `project` on this call overrides `EndpointSpec.project`. An optional `transport=` keyword replaces the Nebius SDK client. Tests use it. Scripts leave it unset.

`idempotency_key=` works as for jobs ([`Job.create`](jobs.md#jobcreate)). With a key you pass, token auth needs `token=` or `token_secret=`: a token generated in another process would differ, so a reconnected endpoint would not match it.

### `Endpoint.create_async`

```python
await endpoint.create_async(*, region=None, project=None, idempotency_key=None, quiet=False) -> Endpoint
```

Same call as `create`. Cancelling the await leaves the endpoint running when create was already accepted.

### `Endpoint.get`

```python
endpoint.get(*, quiet=False) -> dict
```

One `nebius ai endpoint get`. Returns the endpoint JSON. Stores that JSON on `record` and `status`, and sets `url` when `status.public_endpoints` contains an `https://` URL. Does not change `token`.

`ERROR` and `STOPPED` are data. `get` does not raise because the workload failed. A missing id raises `Error` and includes that id.

### `Endpoint.wait`

```python
endpoint.wait(timeout=3600, *, until="ready", probe=None, token=None, quiet=False) -> dict
```

Polls `get` about every 5 seconds until the endpoint reaches the target in `until`, or will not reach it, then returns that JSON.

`until="ready"` (default): ready means `status.state` is `RUNNING` and the fetched record has a managed URL for each protocol that gets one: `https://` when the endpoint exposes an HTTP port and `tls://` when it exposes a TCP port. A UDP-only endpoint is ready at `RUNNING`. `ERROR`, `STOPPED`, and `DELETING` end the wait as data. The caller reads `endpoint.status` and `endpoint.url`. `PROVISIONING`, `STARTING`, `IMAGE_PULLING`, and `STOPPING` keep the poll going, and so does `RUNNING` without a URL. After `start()` on this handle, the `STOPPED` left over from before the start keeps the poll going until another state appears.

An endpoint in `ERROR` is not billed; it keeps its id until `delete`.

`until="stopped"`: ends on `STOPPED`, or on `ERROR` or `DELETING` as data. Use it after `stop()`: a plain `wait()` right after a stop can return on the `RUNNING` that is still reported. Any other `until` raises `ValidationError`.

`endpoint.url` always reflects the latest fetch, and is `None` when that record has no URL. An `ERROR` or `DELETING` record can still list its URL.

By default the wait gives up after 3600 seconds (60 minutes) and raises `WaitTimeout`. The message names the endpoint id and its last state, says it may be billing, and names `wait()` and `delete()` as the next calls. Sixty minutes covers Nebius's capacity search (up to 30 minutes), creation, and an image pull with model load. `timeout` is seconds, a duration string such as `"45m"` or `"1h30m"`, or a `timedelta`; anything else raises `ValidationError`. `wait(timeout=None)` waits without a limit. `wait(timeout=0)` performs one fetch. `wait(timeout=seconds)` stops the local poll at that deadline. No form deletes or stops the endpoint. Job `wait` has no default limit, because the job's own `timeout` ends it on the server. An endpoint has no such deadline.

`RUNNING` with a URL means the tunnel is up, not that the server inside answers: a model can still be loading. `probe="/v1/models"` then GETs `url + probe` every 5 seconds until it answers 2xx, within the same deadline. It sends `Authorization: Bearer <token>` when the handle knows the token (from `create`, `reveal_token()`, or `token=`). A refused connection, 404, 502, 503 and other codes keep polling, with one progress line per new answer; 401 or 403 raises `AccessError` at once. Running out of time raises `WaitTimeout`. The token goes only into the request header and is never logged.

### `Endpoint.stop`

```python
endpoint.stop(*, quiet=False) -> dict
```

Requests a stop and returns `{"id": ..., "resource_id": ...}` when the request is accepted. The endpoint keeps its id and configuration; only `delete` removes it. While it is stopped, Nebius does not bill compute or the disk; mounted volumes still bill ([pricing](https://docs.nebius.com/serverless/pricing-quotas)). `start` runs it again. The state passes through `STOPPING` to `STOPPED`; `wait(until="stopped")` blocks until then.

### `Endpoint.start`

```python
endpoint.start(*, quiet=False) -> dict
```

Requests a start of a stopped endpoint and returns `{"id": ..., "resource_id": ...}` when the request is accepted. It does not wait: call `wait()` to block until the endpoint is `RUNNING` with its URL. The endpoint comes back at the same URL and IP address; the boot disk is not preserved ([stop and start](https://docs.nebius.com/serverless/maintenance/stop-start)). A preempted spot endpoint goes to `STOPPED` with code `Preempted`; `start` resumes it.

```python
endpoint.stop()
endpoint.wait(until="stopped")
endpoint.start()
endpoint.wait()            # RUNNING with the same URL
```

### `Endpoint.delete`

```python
endpoint.delete(*, quiet=False) -> dict
```

Requests deletion and returns `{"id": ..., "resource_id": ...}` when the request is accepted. The payload does not claim the machine has stopped or that billing has ended. A later `get` reports `DELETING` or a missing id once Nebius has finished.

There is no `cancel`. Cancellation is the job verb. An endpoint is removed with `delete`.

### `Endpoint.reveal_token`

```python
endpoint.reveal_token() -> str | None
await endpoint.reveal_token_async() -> str | None
```

Fetches the endpoint once and returns its bearer token, and sets `endpoint.token`. Nebius's `Get` returns `spec.auth_token` to anyone allowed to read the endpoint (checked live on 19 November 2026), so a handle loaded with `endpoints.get` can recover the token after a restart. Returns `None` for a public endpoint and for one that reads its token from MysteryBox (`token_secret`). The value is never logged, and `record` never holds it.

### `Endpoint.display`

```python
endpoint.display() -> None
```

Prints the last fetched record on stdout, including the managed URL, image, platform, and instances. Does not fetch. Before the first successful `get` or `wait`, prints the id and name.

### Awaited twins

```python
await endpoint.get_async(*, quiet=False)
await endpoint.wait_async(timeout=3600, *, until="ready", probe=None, token=None, quiet=False)
await endpoint.stop_async(*, quiet=False)
await endpoint.start_async(*, quiet=False)
await endpoint.delete_async(*, quiet=False)
```

Same calls as the synchronous methods. Cancelling `wait_async` or `get_async` does not delete the endpoint. A cancelled `wait_async` stops polling once a `get` already in flight returns.

## endpoints

Module-level collection, `ns.endpoints`. It matches the CLI noun `nebius ai endpoint`.

### `endpoints.get`

```python
ns.endpoints.get(endpoint_id, *, profile=None, project=None, quiet=False) -> Endpoint
```

One `nebius ai endpoint get`, starting from an id string. Returns an `Endpoint` whose `record` is already filled. Does not create an endpoint. `token` is `None`; call `reveal_token()` to fetch it.

`profile` and `project` select the SDK profile for this fetch. `transport=` is the same test injection as on `Endpoint.create`.

### `endpoints.get_async`

```python
await ns.endpoints.get_async(endpoint_id, *, profile=None, project=None, quiet=False) -> Endpoint
```

Same fetch as `endpoints.get`.

## Out of scope

- HTTP helpers, inference clients, and application health probes. The caller uses `endpoint.url`.
- A context manager that deletes on exit. Process death would leave the endpoint billing, and the API has no remote lifetime to enforce.
- `--public` / a public IP. The managed `https://` URL does not need it.
- `restart`, `list`, `delete` of an endpoint that was never created, `get-by-name`, and `wait(until="deleted")`. `stop` and `start` are supported.
- Secret selectors by name or `ID@VERSION`, which the CLI resolves. `secrets`, `token_secret`, and `registry_secret` take MysteryBox ids.
- Source upload and Python function serving.
- DevLabs, scaling, and extra replicas. One preset is one machine.

## Names

This surface names each type after the API. `EndpointSpec` is the spec, as in the API's `EndpointSpec`. `Endpoint` is the cloud resource with an `aiendpoint-…` id, as in the API, the CLI (`nebius ai endpoint`), the console, and the `endpoints.get` collection. Jobs follow the same rule: `JobSpec` is the spec and `Job` is the `aijob-…` resource. One spec can make many resources: each `ns.Endpoint(spec).create()` makes a new id. `create` and `delete` match `nebius ai endpoint create` and `nebius ai endpoint delete`. `auth` defaults to `"token"`, unlike the CLI's `--auth none`: a billing GPU URL is public only when the code says `auth="none"`. `pricing` defaults to spot on a GPU machine, matching `JobSpec`.
