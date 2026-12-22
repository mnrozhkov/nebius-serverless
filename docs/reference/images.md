---
search:
  boost: 2
---

# Images

`ns.Image` is an image for jobs: an existing one, such as `ns.Image("python:3.12-slim-bookworm")`, or a Dockerfile that Nebius builds for you. For a Dockerfile, `build()` runs the build on a CPU serverless job, pushes the image to a Container Registry in your project, and returns a reference for `JobSpec(image=...)`, `EndpointSpec(image=...)`, or `Task(image=...)`. There is no Docker on your machine and no registry setup.

## Image

```python
ns.Image(ref=None, *, dockerfile=None, dockerfile_string=None)
```

| Parameter | Meaning |
| --- | --- |
| `ref` | An existing image: `name:tag` or `registry/path@sha256:<digest>`, such as `python:3.12-slim-bookworm`. Nothing is built. |
| `dockerfile` | Path to a local Dockerfile, at most 64 KiB. The image's name in the registry is the Dockerfile's folder name. |
| `dockerfile_string` | The Dockerfile text, at most 64 KiB. The image's name is `image`. |

Pass exactly one of the three. Constructing an `Image` checks the reference or the Dockerfile and does not contact Nebius.

```python
base = ns.Image("python:3.12-slim-bookworm")        # existing, never built
torch = ns.Image(dockerfile_string=DOCKERFILE)       # built once, reused
custom = ns.Image(dockerfile="images/x/Dockerfile")  # built once, reused
```

Every form goes in `Task(image=...)` and the flows; a task takes only an `ns.Image`, not a string. `JobSpec(image=...)`, `ns.Job(image=...)` and `EndpointSpec(image=...)` take an image string: pass `image.build()`, which for an existing image returns its reference unchanged.

After construction these attributes are readable: `ref` (the reference, or `None` for a Dockerfile), `dockerfile` (a resolved `Path`, or `None`), `dockerfile_string`, `name`, and `tag`.

For a Dockerfile, `tag` is `sha-` plus the first 12 hex characters of its SHA-256. A path is read again each time, so an edited Dockerfile gets a new tag. For an existing image, `tag` is the reference's tag or `sha256:` digest, and `name` the last part of its repository, such as `python`.

The first argument is always an image reference. A Dockerfile path there, `ns.Image("./Dockerfile")`, raises `ValidationError`. Write `ns.Image(dockerfile="./Dockerfile")`.

### `Image.build`

```python
image.build(dry_run=False, *, timeout="1h", disk=None, quiet=False) -> str
```

Make sure the image is in the registry, and return its reference: `cr.<region>.nebius.cloud/<registry>/<name>:<tag>`. An existing image returns its reference at once, and `dry_run=True` shows it as reused with no job.

1. Finds the project's `generated-images` registry, and creates it on the first build.
2. If the registry already has this tag, prints `Reusing ...` and returns. A Dockerfile is built once.
3. Otherwise gets a short-lived push token (see [Push credentials](#push-credentials)), runs [kaniko](https://github.com/GoogleContainerTools/kaniko) on a CPU job with the token injected as `/kaniko/.docker/config.json`, and waits for it. Ctrl-C while waiting cancels the build job. A first build takes about two minutes. `RUN` layers are cached in the registry, so a small edit rebuilds only the changed steps.

| Parameter | Meaning |
| --- | --- |
| `dry_run` | `True` creates nothing and returns a dict: the reference (`image`), whether it would be reused (`reuse`), the registry, who would push (`push_as`), and the build job request (`job`, `None` on reuse). |
| `timeout` | The build job's deadline, as on `JobSpec`. Default one hour. |
| `disk` | The build job's disk, as on `JobSpec`. |
| `quiet` | `True` suppresses progress for this call. |

A build that does not end `COMPLETED` raises `BuildFailed`. Its `resource_id` is the build job: `nebius ai job logs <id>` shows why.

Jobs in the same project pull the image without credentials. Project and region come from `ns.configure` or the active CLI profile.

### `Image.build_async`

The awaited twin of `build`, with the same arguments. Cancelling the await does not cancel a running build job.

## Push credentials

The build job gets one short-lived token, injected as kaniko's `config.json`. Nothing is stored in SecretStash, so there is nothing to delete after the build.

The token of the service account the process runs as never reaches a build job. The push credentials are yours, or, after `ns.login(service_account=…)`, those of the person who called it.

- **With an `image-pusher` service account** in the project, the token is always that account's, so a build can touch only registries, not jobs, secrets or buckets. ns makes it in one of two ways, in this order:
  1. From `image-pusher`'s key in the SecretStash secret `sa-key-image-pusher`, read with the push credentials. Anyone with `secretstash.payload-viewer` on that secret can build; no admin role is needed. The key must sign in as `image-pusher` itself, and it never leaves your machine: only the token (12 hours) goes to the build job.
  2. By impersonating `image-pusher`, which needs the admin role in the project or tenant.

  When neither works, the build is refused: the person's own token is never used where `image-pusher` exists. So is a build when `image-pusher` cannot be looked up. `ns.login` checks this at once and fails ([`login`](session.md#login)); `ns.login(image_pusher="<name>")` names another push account, and `image_pusher=None` turns builds off.
- **Without one**, the build is refused, unless the person signed in with `ns.login(use_personal_token=True)`: then the token is the person's own. A process that runs as a service account cannot build then.

The build message says which: `Building <ref> as service account image-pusher (key in sa-key-image-pusher).` `dry_run()` shows who would push under `push_as`, and `ns.whoami()` after `ns.login` shows it under `image_pusher`.

A token lasts about 12 hours. kaniko pushes last, so a build whose `timeout` runs past the push token's end is refused before it starts. Pass a shorter `timeout=`, or build after signing in again.

To set up `image-pusher` once (placeholders in `<>`):

```bash
nebius iam service-account create --parent-id <project-id> --name image-pusher
nebius iam group create --parent-id <project-id> --name image-pushers
nebius iam group-membership create --parent-id <group-id> --member-id <image-pusher-id>
nebius iam access-permit create --parent-id <group-id> --resource-id <project-id> --role registry.editor
```

`registry.editor` covers the project's registries only. Check with `nebius iam whoami -I <image-pusher-id>`. To let non-admins build, store its key as `sa-key-image-pusher` and grant `secretstash.payload-viewer` on that secret to those who build ([Project setup](../guides/project-setup.md)).

## Limits

- The build context is the Dockerfile alone. `COPY` of local files is not supported yet; `COPY --from=<image>` works.
- `RUN` steps share the build container with the push token, so build only Dockerfiles you trust.

See [First image](../quickstarts/first-image.md) for a runnable example.
