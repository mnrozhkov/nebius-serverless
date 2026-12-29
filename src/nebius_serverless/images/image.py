"""``ns.Image``: an existing image, or a Dockerfile built on a Nebius job
and pushed to Container Registry. Constructing one does not contact
Nebius."""

import hashlib
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal, overload

from ..core.profile import resolve_location
from ..core.recipe import INJECT_FILE_MAX_BYTES, validate_image
from ..core.transport import Transport
from ..errors import AccessError, BuildFailed, ValidationError
from ..jobs.job import Job
from ..ui.output import (
    Abandoned,
    Progress,
    call_progress,
    call_progress_async,
    report,
)
from ..ui.status import Status

if TYPE_CHECKING:
    from ..jobs.spec import JobSpec
    from .registry import PushLogin, Registry, SdkImageBackend

_LOG = "nebius_serverless.image"
_OP = "Image"

# The debug tag has a shell, which the build script needs.
KANIKO = "gcr.io/kaniko-project/executor:v1.23.2-debug"

# Builds and pushes. The registry login is injected at LOGIN_PATH. RUN
# layers are cached in <repository>/cache, so a build after a small
# Dockerfile edit reruns only the changed step and the steps below it.
LOGIN_PATH = "/kaniko/.docker/config.json"
BUILD_SCRIPT = """\
set -eu
exec /kaniko/executor \\
  --context dir:///workspace \\
  --dockerfile /workspace/Dockerfile \\
  --destination "$IMAGE" \\
  --cache=true \\
  --cache-repo "${IMAGE%:*}/cache" \\
  --snapshot-mode=redo \\
  --compressed-caching=false
"""

_COMPONENT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_DEFAULT_NAME = "image"

Duration = str | int | float | timedelta


class Image:
    """An image for jobs: an existing one, or a Dockerfile built once.

    Pass exactly one of an image reference, ``dockerfile`` (a path) or
    ``dockerfile_string`` (the Dockerfile text). Constructing an
    ``Image`` does not contact Nebius.

    ``ns.Image("python:3.12-slim-bookworm")`` is an image that already
    exists. Nothing is built: ``build()`` returns the reference as is.
    ``ns.Task`` and flows take it, as they take a Dockerfile ``Image``.
    ``ns.Job``, ``JobSpec`` and endpoints take an image string: pass
    ``image.build()``, or the reference itself.

    ``build()`` runs kaniko on a CPU serverless job and pushes to the
    project's ``generated-images`` Container Registry, which the first
    build creates. The tag is a hash of the Dockerfile, so a Dockerfile
    that was built once is reused instead of built again. Jobs in the
    same project pull the image without credentials.

    The push uses a short-lived token injected into the build job as
    kaniko's ``config.json``; nothing is stored in SecretStash. It is a token
    of the project's ``image-pusher`` service account, asked for as you, so
    the build can touch only registries. When you may not act as that
    account, or the project has none, the build is refused, unless you
    signed in with ``ns.login(use_personal_token=True)``: then the token
    is your own. Either ends when your own login does, so a build is
    refused when that comes before its ``timeout``. ``RUN`` steps share
    the build container, so build only Dockerfiles you trust.

    The build context is the Dockerfile alone. ``COPY`` of local files is
    not supported yet; ``COPY --from=<image>`` works. Project and region
    come from ``ns.login`` or the active CLI profile.

    Args:
        ref: An existing image: ``name:tag`` or
            ``registry/path@sha256:<digest>``, such as
            ``python:3.12-slim-bookworm``. A ``Path``, or a path to a
            file that exists, raises ``ValidationError``: pass a
            Dockerfile as ``dockerfile=``.
        dockerfile: Path to a local Dockerfile, at most 64 KiB. The
            repository name is the Dockerfile's folder name.
        dockerfile_string: The Dockerfile text, at most 64 KiB. The
            repository name is ``image``.

    Example::

        import nebius_serverless as ns

        image = ns.Image(dockerfile_string=\"\"\"
        FROM python:3.12-slim
        RUN pip install requests
        \"\"\")
        ref = image.build()  # builds once; later calls reuse the image
        job = ns.Job(
            command=[
                "python",
                "-c",
                "import requests; print(requests.__version__)",
            ],
            image=ref,
            timeout="10m",
        ).create()
    """

    def __init__(
        self,
        ref: str | None = None,
        *,
        dockerfile: str | Path | None = None,
        dockerfile_string: str | None = None,
    ) -> None:
        given = [ref, dockerfile, dockerfile_string]
        if sum(item is not None for item in given) != 1:
            raise ValidationError(
                "Pass exactly one of an image reference, dockerfile or "
                "dockerfile_string.",
                operation=_OP,
            )
        self.ref: str | None = None
        self.dockerfile: Path | None = None
        self.dockerfile_string: str | None = None
        if ref is not None:
            if _is_dockerfile(ref):
                raise ValidationError(
                    "A positional argument to ns.Image is an image "
                    "reference, such as python:3.12-slim-bookworm, not a "
                    "Dockerfile path.",
                    operation=_OP,
                    recovery="Pass ns.Image(dockerfile=<path>).",
                )
            self.ref = _reference(ref)
            self.name = _repository(self.ref)
            return
        if dockerfile_string is not None:
            if not isinstance(dockerfile_string, str) or (
                dockerfile_string.strip() == ""
            ):
                raise ValidationError(
                    "dockerfile_string must be nonempty Dockerfile text.",
                    operation=_OP,
                )
            self.dockerfile_string = dockerfile_string
            self.name = _DEFAULT_NAME
        else:
            if not isinstance(dockerfile, (str, Path)) or str(dockerfile) in (
                "",
                ".",
            ):
                raise ValidationError(
                    "dockerfile must be a path to a local Dockerfile.",
                    operation=_OP,
                )
            path = Path(dockerfile).expanduser().resolve()
            if not path.is_file():
                raise ValidationError(
                    f"The Dockerfile {str(path)!r} does not exist or is "
                    "not a file.",
                    operation=_OP,
                )
            self.dockerfile = path
            self.name = default_name(path)
        self._content()

    def __repr__(self) -> str:
        if self.ref is not None:
            return f"Image({self.ref!r})"
        source = (
            f"dockerfile={str(self.dockerfile)!r}"
            if self.dockerfile is not None
            else "dockerfile_string=..."
        )
        return f"Image({source}, tag={self.tag!r})"

    @property
    def tag(self) -> str:
        """``sha-`` plus 12 hex chars of the Dockerfile's SHA-256.

        Read from the file each time, so an edited Dockerfile gets a new
        tag and is built again. For an existing image, the tag or the
        ``sha256:`` digest of its reference.
        """
        if self.ref is not None:
            if "@" in self.ref:
                return self.ref.split("@", 1)[1]
            return self.ref.rsplit(":", 1)[1]
        digest = hashlib.sha256(self._content()).hexdigest()
        return f"sha-{digest[:12]}"

    @overload
    def build(
        self,
        dry_run: Literal[False] = False,
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> str: ...

    @overload
    def build(
        self,
        dry_run: Literal[True],
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> dict[str, object]: ...

    def build(
        self,
        dry_run: bool = False,
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> str | dict[str, object]:
        """Make sure the image is in the registry; return its reference.

        An existing image (``ns.Image("python:3.12-slim")``) is returned
        as is: nothing is looked up or built.

        The reference is ``<registry host>/<registry>/<name>:<tag>``, for
        ``ns.Job(image=...)``. When the registry already has this tag,
        nothing is built. Otherwise this creates the ``generated-images``
        registry if needed, gets a push token, runs the build job, and
        waits for it. Ctrl-C while waiting cancels the build job. A build
        that does not end ``COMPLETED`` raises ``BuildFailed`` with the
        job id.

        ``timeout`` and ``disk`` are the build job's, as on ``JobSpec``.
        ``dry_run=True`` creates nothing and returns the reference, whether
        it would be reused, and the build job request. ``quiet=True``
        suppresses progress.
        """

        def work(progress: Progress) -> str | dict[str, object]:
            return self._build(
                progress,
                dry_run=dry_run,
                timeout=timeout,
                disk=disk,
                transport=transport,
            )

        return call_progress(quiet=quiet, logger_name=_LOG, work=work)

    @overload
    async def build_async(
        self,
        dry_run: Literal[False] = False,
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> str: ...

    @overload
    async def build_async(
        self,
        dry_run: Literal[True],
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> dict[str, object]: ...

    async def build_async(
        self,
        dry_run: bool = False,
        *,
        timeout: Duration = "1h",
        disk: str | None = None,
        quiet: bool = False,
        transport: Transport | None = None,
    ) -> str | dict[str, object]:
        """Await the same build as ``build``.

        Cancelling this await does not cancel a running build job.
        """

        def work(progress: Progress) -> str | dict[str, object]:
            return self._build(
                progress,
                dry_run=dry_run,
                timeout=timeout,
                disk=disk,
                transport=transport,
            )

        return await call_progress_async(
            quiet=quiet, logger_name=_LOG, work=work
        )

    def _build(
        self,
        progress: Progress,
        *,
        dry_run: bool,
        timeout: Duration,
        disk: str | None,
        transport: Transport | None,
    ) -> str | dict[str, object]:
        if self.ref is not None:
            if dry_run:
                return {
                    "image": self.ref,
                    "reuse": True,
                    "registry": None,
                    "push_as": None,
                    "job": None,
                }
            return self.ref
        from .registry import REGISTRY_NAME

        content = self._content()
        tag = _tag(content)
        project_id, region_id = resolve_location(
            profile=None, project=None, region=None
        )
        backend = _backend()
        if dry_run:
            found = backend.find_registry(project_id)
            built = found is not None and backend.has_image(
                found, self.name, tag
            )
            if found is None:
                ref = f"<{REGISTRY_NAME}>/{self.name}:{tag}"
            else:
                ref = self._ref(found, tag)
            with _staged(content) as path:
                spec = self._spec(path, ref, tag, timeout, disk)
                request = Job(spec).dry_run(project=project_id)
            return {
                "image": ref,
                "reuse": built,
                "registry": {
                    "name": REGISTRY_NAME,
                    "id": found.id if found else None,
                    "created_on_build": found is None,
                },
                "push_as": backend.push_as(project_id),
                "job": None if built else request,
            }
        registry, created = backend.ensure_registry(project_id)
        if created:
            _say(
                progress,
                f"Created registry {REGISTRY_NAME} ({registry.id}).",
            )
        ref = self._ref(registry, tag)
        if not created and backend.has_image(registry, self.name, tag):
            _say(progress, f"Reusing {ref}.")
            return ref
        login = backend.push_login(project_id, registry.host)
        with _staged(content) as path:
            spec = self._spec(path, ref, tag, timeout, disk)
            _check_lifetime(login, spec.timeout, project_id)
            _say(progress, f"Building {ref} as {login.who}.")
            job = Job(spec)._create(
                region=region_id,
                project=project_id,
                transport=transport,
                progress=progress,
                idempotency_key=None,
                files=[
                    {"container_path": LOGIN_PATH, "content": login.config}
                ],
            )
        try:
            record = job._wait(None, progress)
        except (KeyboardInterrupt, Abandoned):
            # Abandoned: Ctrl-C in a notebook, where the build waits on a
            # worker thread.
            _cancel_quietly(job)
            raise
        state = _state(record)
        if state != "COMPLETED":
            raise BuildFailed(
                f"Build job {job.id} for {ref} ended {state}.",
                operation="build",
                project=project_id,
                resource_id=job.id,
                state=state,
                recovery=f"See the build log: nebius ai job logs {job.id}",
            )
        _say(progress, f"Pushed {ref}.")
        return ref

    def _ref(self, registry: "Registry", tag: str) -> str:
        return f"{registry.path}/{self.name}:{tag}"

    def _spec(
        self,
        dockerfile: Path,
        ref: str,
        tag: str,
        timeout: Duration,
        disk: str | None,
    ) -> "JobSpec":
        from ..jobs.spec import JobSpec

        return JobSpec(
            command=["/busybox/sh", "-c", BUILD_SCRIPT],
            image=KANIKO,
            timeout=timeout,
            disk=disk,
            inject_files=[f"{dockerfile}:/workspace/Dockerfile"],
            env={"IMAGE": ref},
            name=_job_name(self.name, tag),
        )

    def _content(self) -> bytes:
        if self.dockerfile_string is not None:
            data = self.dockerfile_string.encode()
        else:
            assert self.dockerfile is not None
            try:
                data = self.dockerfile.read_bytes()
            except OSError:
                raise ValidationError(
                    f"The Dockerfile {str(self.dockerfile)!r} cannot be read.",
                    operation=_OP,
                ) from None
        if len(data) > INJECT_FILE_MAX_BYTES:
            raise ValidationError(
                "The Dockerfile must be at most 64 KiB.",
                operation=_OP,
            )
        return data


@contextmanager
def _staged(content: bytes) -> Iterator[Path]:
    """The exact bytes that were hashed, as a file the build job injects.

    A Dockerfile on disk could change between hashing and the create, so
    it is copied to a temporary file that lives until the create returns.
    """
    with tempfile.TemporaryDirectory(prefix="ns-image-") as folder:
        path = Path(folder) / "Dockerfile"
        path.write_bytes(content)
        yield path


def plain_image(image: "Image | str") -> "Image | str":
    """An existing image as its reference string; others as they are.

    What is stored for a task or a flow: a reference needs no build,
    and is compared and shown as the string it is.
    """
    if isinstance(image, Image) and image.ref is not None:
        return image.ref
    return image


def _is_dockerfile(value: object) -> bool:
    """Whether a positional argument is a Dockerfile path, as 0.2 took
    it. It is refused, so a file there does not change its meaning."""
    if isinstance(value, Path):
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        return Path(value).expanduser().is_file()
    except OSError:
        return False


def _reference(value: object) -> str:
    """Check an existing image's reference."""
    try:
        return validate_image(value, operation=_OP)
    except ValidationError:
        raise ValidationError(
            f"{value!r} is not an image reference, such as "
            "python:3.12-slim-bookworm.",
            operation=_OP,
            recovery=(
                "Pass name:tag or registry/path@sha256:<digest>. To build "
                "a Dockerfile, pass dockerfile=<path>."
            ),
        ) from None


def _repository(ref: str) -> str:
    """The last part of a reference's repository, such as ``python``."""
    path = ref.split("@", 1)[0]
    last = path.rsplit("/", 1)[-1]
    return last.split(":", 1)[0] or _DEFAULT_NAME


def default_name(dockerfile: Path) -> str:
    """The Dockerfile's folder name as a registry repository name."""
    text = dockerfile.parent.name.lower()
    text = re.sub(r"[^a-z0-9._-]+", "-", text)
    text = re.sub(r"[._-]*([._-])[._-]*", r"\1", text).strip("._-")
    return text if _COMPONENT.fullmatch(text) else _DEFAULT_NAME


def _job_name(name: str, tag: str) -> str:
    """``build-<name>-<tag>`` with a plain, bounded name part."""
    plain = re.sub(r"[^a-z0-9]+", "-", name).strip("-")[:40].strip("-")
    return f"build-{plain or _DEFAULT_NAME}-{tag}"


def _tag(content: bytes) -> str:
    return f"sha-{hashlib.sha256(content).hexdigest()[:12]}"


def _state(record: dict[str, object]) -> str:
    status = record.get("status")
    state = status.get("state") if isinstance(status, dict) else None
    return state if isinstance(state, str) else "UNKNOWN"


def _check_lifetime(login: "PushLogin", timeout: int, project: str) -> None:
    """Refuse a build whose push token may expire before it ends: kaniko
    pushes last, so a late expiry wastes the whole build."""
    if login.expires is None:
        return
    left = login.expires - datetime.now(timezone.utc)
    if left >= timedelta(seconds=timeout):
        return
    minutes = max(int(left.total_seconds() // 60), 0)
    raise AccessError(
        f"The push token expires in {minutes} min, before the build's "
        f"{timeout // 60} min timeout ends.",
        operation="build",
        project=project,
        recovery=(
            "Pass a shorter timeout=, or build after signing in again: "
            "the CLI token lasts about 12 hours from sign-in."
        ),
    )


def _cancel_quietly(job: Job) -> None:
    """Cancel a build left behind by Ctrl-C. Best effort."""
    try:
        job._cancel()
    except Exception:  # the interrupt is what the caller should see
        pass


def _say(progress: Progress, message: str) -> None:
    report(Status(kind="image", message=message), progress)


def _backend() -> "SdkImageBackend":
    from .registry import open_backend

    return open_backend(None)
