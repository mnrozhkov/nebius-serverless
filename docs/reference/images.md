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

A Dockerfile path given as the first argument, `ns.Image("./Dockerfile")`, still works when the file is there, with a `DeprecationWarning`. Write `ns.Image(dockerfile="./Dockerfile")`.

### `Image.build`

```python
image.build(dry_run=False, *, timeout="1h", disk=None, quiet=False) -> str
```

Make sure the image is in the registry, and return its reference: `cr.<region>.nebius.cloud/<registry>/<name>:<tag>`. An existing image returns its reference at once, and `dry_run=True` shows it as reused with no job.

1. Finds the project's `generated-images` registry, and creates it on the first build.
2. If the registry already has this tag, prints `Reusing ...` and returns. A Dockerfile is built once.
3. Otherwise stores a short-lived push token as a new version of the `generated-images-push` MysteryBox secret, runs [kaniko](https://github.com/GoogleContainerTools/kaniko) on a CPU job, waits for it, and deletes that secret version. A first build takes about two minutes. `RUN` layers are cached in the registry, so a small edit rebuilds only the changed steps.

| Parameter | Meaning |
| --- | --- |
| `dry_run` | `True` creates nothing and returns a dict: the reference (`image`), whether it would be reused (`reuse`), the registry, and the build job request (`job`, `None` on reuse). |
| `timeout` | The build job's deadline, as on `JobSpec`. Default one hour. |
| `disk` | The build job's disk, as on `JobSpec`. |
| `quiet` | `True` suppresses progress for this call. |

A build that does not end `COMPLETED` raises `BuildFailed`. Its `resource_id` is the build job: `nebius ai job logs <id>` shows why.

Jobs in the same project pull the image without credentials. Project and region come from `ns.configure` or the active CLI profile.

### `Image.build_async`

The awaited twin of `build`, with the same arguments. Cancelling the await does not cancel a running build job.

## Limits

- The build context is the Dockerfile alone. `COPY` of local files is not supported yet; `COPY --from=<image>` works.
- `RUN` steps share the build container with the push token, so build only Dockerfiles you trust.

See [First image](../quickstarts/first-image.md) for a runnable example.
