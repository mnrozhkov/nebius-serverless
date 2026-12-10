"""Run a function that calls tasks: on a job of its own, or here.

This module is the supported interface for integrations. An
integration imports from here, from the package root, and from
``nebius_serverless.errors``, and nothing else in the package;
``tests/test_boundaries.py`` checks it. ``__all__`` lists what it may
use. It holds what any orchestrator integration needs to run a
pipeline: a plain function that calls ``Task`` objects.

- ``Driver`` checks what the function uses from outside its body:
  tasks, and constants with JSON values. Its source is sent on its own.
- ``Driver.launch`` names one run, and ``Driver.program`` describes it
  as JSON: the source, the arguments, the constants, and the run's
  folder in the bucket.
- ``Driver.submit`` builds the tasks' images, uploads their libraries,
  sends them as records, stores the credentials the job needs to start
  jobs, and starts the driver job. That job runs an entrypoint of this
  package with the program, and the entrypoint calls ``job_tasks`` and
  ``bind``.
- ``Driver.prepare_here`` gets the tasks ready to run the function in
  this process instead.

A run keeps its files in ``flows/<name>/<run>/`` in the task bucket:
``flow/`` for the driver job, and one folder per task job.
"""

import importlib
import inspect
import json
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.cli_flags import duration
from ..core.machines import resolve_machine
from ..core.profile import resolve_location
from ..core.recipe import resolved_pricing, validate_image
from ..errors import AccessError, ValidationError
from ..images.image import Image, plain_image
from ..secrets.secret import Secret
from ..ui.output import Progress, call_progress
from . import runtime, submit
from . import storage as task_storage
from .attempts import end_reason
from .code import (
    Libs,
    function_source,
    globals_used,
    pack_files,
    sendable,
    upload_libs,
)
from .run import CONSOLE_ENV, TaskRun, console_url
from .storage import Bucket
from .submit import (
    plain_options,
    prepare_task,
    say,
    start_run,
    submit_run,
    task_from_record,
    task_record,
    validate_options,
)
from .task import Task, plain_name

__all__ = [
    "Driver",
    "Image",
    "Launch",
    "Progress",
    "Secret",
    "Task",
    "TaskRun",
    "bind",
    "call_progress",
    "console_url",
    "forget_credentials",
    "end_reason",
    "job_settings",
    "job_tasks",
    "plain_name",
    "run_paths",
    "say",
    "secret_env",
    "start_run",
    "validate_image",
    "watch_attempts",
]

_OP = "Task"

# The package's own name, ``nebius_serverless``. A driver job runs an
# entrypoint of this package and is sent the whole package, wherever
# this module sits in it.
ROOT_PACKAGE = __name__.split(".")[0]

# Where pipeline runs keep their files: flows/<name>/<run>/<job name>.
RUNS_ROOT = "flows"
# The folder of the driver job itself, next to the folders of its tasks.
DRIVER_FOLDER = "flow"

# The driver job's credentials, and the secrets an integration gives it
# (an orchestrator's login), are each kept in a SecretStash secret of their
# own, ``ns-flow-<variable>``: stored once, reused while the value is the
# same, a new primary version when it changes (ns.Secret's storing). The
# job reads them as environment variables pinned to those versions.
SECRET_PREFIX = "ns-flow-"
TOKEN_ENV = "NEBIUS_IAM_TOKEN"
# A service-account key file's text, sent instead of a token when one is
# configured: the job's SDK then renews its own tokens.
KEY_ENV = "NS_SERVICE_ACCOUNT_KEY"
_TOKEN_TIMEOUT = 30.0


@dataclass(frozen=True)
class Launch:
    """One run's names and its checked arguments, before it starts."""

    parameters: dict[str, Any]
    stamp: str
    job_name: str
    title: str
    folder: str


class Driver:
    """A function that calls tasks, ready to run as a pipeline.

    ``operation`` names the caller in errors: the integration's class.
    ``name`` names the runs' folder, ``flows/<name>``, and ``run_name``
    each run: ``<UTC launch time>-<run_name>``.
    """

    def __init__(
        self,
        function: Callable[..., Any],
        *,
        name: str,
        run_name: str,
        image: Image | str,
        job_options: Mapping[str, Any],
        operation: str,
    ) -> None:
        if not inspect.isfunction(function):
            raise ValidationError(
                "The pipeline must be a Python function.", operation=operation
            )
        if inspect.iscoroutinefunction(function):
            raise ValidationError(
                "An async function cannot be a pipeline.", operation=operation
            )
        self.function = function
        self.operation = operation
        self.name = plain_name(name)
        self.run_name = run_name
        plain_name(run_name)
        # An existing image is kept as its reference: nothing to build.
        self.image = plain_image(image)
        self.options = validate_options(dict(job_options))
        self.tasks, self.constants = used_names(function, operation)
        self.source = function_source(
            function,
            allowed=[*self.tasks, *self.constants],
            strip_decorators=True,
        )
        self.signature = inspect.signature(function)
        self._built: tuple[str, str] | None = None
        self._build_lock = threading.Lock()

    def launch(
        self, args: tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Launch:
        """Check the arguments and name the run. Fails before anything
        is built or started."""
        try:
            bound = self.signature.bind(*args, **kwargs)
        except TypeError as exc:
            raise ValidationError(
                f"{self.function.__name__}: {exc}.", operation=self.operation
            ) from None
        try:
            json.dumps([args, kwargs], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"{self.function.__name__}'s arguments must be JSON "
                f"values: {exc}.",
                operation=self.operation,
            ) from None
        # One launch time names the run everywhere: its folder in the
        # bucket, the driver job, and the run in the orchestrator.
        stamp = submit.run_name(self.name)
        job_name = f"{stamp}-{plain_name(self.run_name)}"
        return Launch(
            parameters=dict(bound.arguments),
            stamp=stamp,
            job_name=job_name,
            title=f"{stamp}-{self.run_name}",
            folder=f"{RUNS_ROOT}/{self.name}/{job_name}",
        )

    def program(
        self,
        launch: Launch,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        **extra: Any,
    ) -> dict[str, Any]:
        """What runs the function, as JSON. ``extra`` is the caller's."""
        return {
            "function": self.function.__name__,
            "source": self.source,
            "args": list(args),
            "kwargs": dict(kwargs),
            "parameters": launch.parameters,
            "constants": self.constants,
            "folder": launch.folder,
            **extra,
        }

    def location(self) -> tuple[str, str]:
        """The project and the region the jobs go to."""
        return resolve_location(
            profile=self.options.get("profile"),
            project=self.options.get("project"),
            region=None,
        )

    def bucket(self, progress: Progress) -> tuple[Bucket, Any]:
        """The task bucket, and the storage that reads it."""
        project, _ = self.location()
        storage = task_storage.backend(self.options.get("profile"))
        bucket, created = storage.ensure_bucket(project)
        if created:
            say(progress, f"Created bucket {bucket.name} ({bucket.id}).")
        return bucket, storage

    def prepare_here(self, progress: Progress) -> Bucket:
        """Get the tasks ready to run the function in this process.

        The images are built and the libraries uploaded now, one task
        after another, and not by tasks that start together.
        """
        bucket, storage = self.bucket(progress)
        for item in self.tasks.values():
            prepare_task(item, progress, storage, bucket)
        return bucket

    def submit(
        self,
        launch: Launch,
        program: Mapping[str, Any],
        progress: Progress,
        *,
        entrypoint: Callable[[dict[str, Any]], Any],
        env: Mapping[str, str] | None = None,
        secrets: Mapping[str, str] | None = None,
        secret_refs: Mapping[str, str] | None = None,
    ) -> TaskRun:
        """Start the driver job and return its run at once.

        The job runs ``entrypoint(program)``, a module-level function of
        this package, with the task records, the project and the region
        added to ``program``. ``env`` is added to the job's environment.
        ``secrets`` and the job's own credentials (``driver_credentials``)
        are each kept in a secret ``ns-flow-<variable>``, reused while
        unchanged, and reach the job as environment variables pinned to
        those versions. ``secret_refs`` are environment variables already
        in SecretStash, ``{name: version id}`` (``secret_env``), passed
        as they are.
        """
        module = getattr(entrypoint, "__module__", "") or ""
        if not module.startswith(f"{ROOT_PACKAGE}."):
            raise ValidationError(
                "The entrypoint must be a function of this package.",
                operation=self.operation,
            )
        options = plain_options(self.options)
        profile = options.get("profile")
        project, region = self.location()
        bucket, storage = self.bucket(progress)
        records = {
            alias: task_record(item, progress, storage, bucket)
            for alias, item in self.tasks.items()
        }
        image = self._image(progress)
        package = upload_libs(
            own_package(), storage, bucket, progress, "this package"
        )
        values = {**driver_credentials(profile), **dict(secrets or {})}
        refs = store_credentials(project, profile, values, progress=progress)
        job_secrets = dict(options.pop("secrets", None) or {})
        job_secrets.update(refs)
        job_secrets.update(secret_refs or {})
        job_env = dict(options.pop("env", None) or {})
        job_env.update(env or {})
        # The driver job tells its tasks where the run's folder is.
        job_env[runtime.FOLDER_ENV] = launch.folder
        template = os.environ.get(CONSOLE_ENV)
        if template:
            job_env.setdefault(CONSOLE_ENV, template)
        runner = task_from_record(
            {
                "name": self.name,
                "doc": self.function.__doc__,
                "image": image,
                "libs": package,
                "module": module,
                "qualname": entrypoint.__qualname__,
                "source": None,
                "command": None,
                "inputs": [],
                "parameters": None,
                "options": {**options, "env": job_env, "secrets": job_secrets},
            }
        )
        full = {
            **program,
            "tasks": records,
            "project": project,
            "region": region,
        }
        run = submit_run(
            runner,
            (),
            {"program": full},
            progress,
            run_name=launch.stamp,
            job_name=launch.job_name,
            key=f"{launch.folder}/{DRIVER_FOLDER}",
        )
        run.inputs = launch.parameters
        return run

    def _image(self, progress: Progress) -> str:
        if isinstance(self.image, str):
            return self.image
        with self._build_lock:
            tag = self.image.tag
            if self._built is not None and self._built[0] == tag:
                return self._built[1]
            ref = submit.build_image(self.image, progress)
            self._built = (tag, ref)
            return ref


def watch_attempts(run: TaskRun, listener: Callable[[], None]) -> None:
    """Call ``listener`` each time one of the run's attempts is created
    or ends, in the thread that waits on the run. ``run.attempts`` then
    holds the change. What it raises is ignored."""
    run._watch(listener)


def job_settings(run: TaskRun) -> dict[str, str]:
    """What every attempt of a run asks Nebius for, as display text.

    Keys, in order: ``Image``, ``Machine`` (as requested), ``Job type``
    (``spot`` or ``on-demand``), ``Max price`` for spot (``market
    price``, or the pricing policy that caps it), ``Timeout`` (all
    attempts together), ``Retries``
    (until the timeout, without retry counts), ``Deadline`` (when the
    run's time is up, in UTC), then ``Disk`` and ``Shared memory`` when
    set. Empty for a run without attempts.
    """
    definition = run._definition()
    if not definition:
        return {}
    options = definition.get("options") or {}
    gpu, cpu = options.get("gpu"), options.get("cpu")
    platform, preset = options.get("platform"), options.get("preset")
    machine = resolve_machine(gpu, cpu, platform, preset)
    if machine.platform is not None:
        asked = f"{machine.platform} / {machine.preset}"
    elif gpu is not None:
        asked = f"gpu {gpu} (Nebius picks the platform and preset)"
    else:
        asked = f"cpu {cpu} (Nebius picks the platform and preset)"
    pricing = resolved_pricing(options.get("pricing"), gpu, cpu, platform)
    settings = {
        "Image": str(definition.get("image")),
        "Machine": asked,
        "Job type": pricing,
    }
    if pricing == "spot":
        policy = options.get("spot_policy")
        settings["Max price"] = (
            f"set by pricing policy {policy}" if policy else "market price"
        )
    timeout = run._timeout()
    if timeout is not None:
        settings["Timeout"] = f"{duration(timeout)} for all attempts together"
    settings["Retries"] = (
        "after every preemption or lack of capacity, until the timeout "
        "(no retry count)"
    )
    deadline = run._deadline_at()
    if deadline is not None:
        settings["Deadline"] = deadline.strftime("%Y-%m-%d %H:%M UTC")
    if options.get("disk"):
        settings["Disk"] = str(options["disk"])
    if options.get("shm"):
        settings["Shared memory"] = str(options["shm"])
    return settings


def run_paths(launch_folder: str, bucket: Bucket) -> tuple[str, str]:
    """A run's folder in the bucket: as jobs see it, and as ``s3://``."""
    return (
        f"{runtime.MOUNT}/{launch_folder}",
        f"s3://{bucket.name}/{launch_folder}/",
    )


def job_tasks(program: Mapping[str, Any]) -> dict[str, Task]:
    """The tasks of a submitted program, made from their records.

    Runs in the driver job. A job has no CLI profile, so the project
    and region that were sent along are configured first, with the
    service-account key when one was sent (``driver_credentials``).
    """
    from ..core.session import configure

    location = {"project": program["project"], "region": program["region"]}
    key = os.environ.pop(KEY_ENV, None)
    if key:
        folder = Path(tempfile.mkdtemp(prefix="ns-key-"))  # only this user
        _key_folders.append(folder)
        path = folder / "service-account.json"
        path.touch(mode=0o600)
        path.write_text(key)
        configure(credentials_file=path, **location)
    else:
        configure(**location)
    return {
        alias: task_from_record(record)
        for alias, record in program["tasks"].items()
    }


# Folders job_tasks wrote a service-account key to.
_key_folders: list[Path] = []


def forget_credentials() -> None:
    """Remove what the driver job's credentials left behind, when its
    flow ends: the key file ``job_tasks`` wrote. Best effort: never
    raises. The secrets stay: they are reused by the next run.
    """
    while _key_folders:
        shutil.rmtree(_key_folders.pop(), ignore_errors=True)


def bind(
    program: Mapping[str, Any], tasks: Mapping[str, Any]
) -> Callable[..., Any]:
    """The program's function, with ``tasks`` and its constants bound
    to the names it uses. ``tasks`` may be the tasks themselves, or
    what an orchestrator wraps them in."""
    scope: dict[str, Any] = {
        "__name__": "__ns_driver__",
        **program["constants"],
        **tasks,
    }
    exec(compile(program["source"], "<ns pipeline source>", "exec"), scope)
    function = scope[program["function"]]
    assert callable(function)
    return function


def used_names(
    function: Callable[..., Any], operation: str
) -> tuple[dict[str, Task], dict[str, Any]]:
    """The tasks and the constants a function takes from its file."""
    import builtins

    scope = getattr(function, "__globals__", {})
    tasks: dict[str, Task] = {}
    constants: dict[str, Any] = {}
    unknown: list[str] = []
    code = getattr(function, "__code__", None)
    names = globals_used(code) if code is not None else set()
    for item in sorted(names):
        if item == function.__name__:
            continue
        if item in scope:
            value = scope[item]
            if isinstance(value, Task):
                tasks[item] = value
            elif _is_json(value):
                constants[item] = value
            else:
                unknown.append(item)
        elif not hasattr(builtins, item):
            unknown.append(item)
    if unknown:
        raise ValidationError(
            f"{function.__name__} uses names that cannot be sent with "
            f"it: {', '.join(unknown)}. A pipeline function may use "
            "ns.Task objects, constants with JSON values, and what it "
            "imports inside its body.",
            operation=operation,
        )
    return tasks, constants


def _is_json(value: object) -> bool:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def own_package() -> Libs:
    """This package's own files, to send with the driver job."""
    package = importlib.import_module(ROOT_PACKAGE)
    root = Path(package.__file__ or "").resolve().parent
    files = {
        f"{root.name}/{path.relative_to(root).as_posix()}": path
        for path in sorted(root.rglob("*"))
        if path.is_file() and sendable(path.relative_to(root))
    }
    return pack_files(files)


def driver_credentials(profile: str | None) -> dict[str, str]:
    """What the driver job authenticates with, as secret values.

    With ``ns.configure(credentials_file=...)``, the service-account
    key itself: the job's SDK renews its tokens, so a run may last as
    long as its timeout. Otherwise an access token of the account in
    use, which the job cannot renew: a run must end before it expires.
    """
    from ..core.session import settings

    path = settings().credentials_file
    if path is not None:
        return {KEY_ENV: path.read_text()}
    return {TOKEN_ENV: access_token(profile)}


def access_token(profile: str | None) -> str:
    """A fresh access token of the account in use. Never logged."""
    from ..core.session import get_sdk

    sdk: Any = get_sdk(profile)
    try:
        value = sdk.get_token_sync(timeout=_TOKEN_TIMEOUT).token
    except Exception:
        raise AccessError(
            "Could not get an access token for the driver job.",
            operation=_OP,
        ) from None
    if not isinstance(value, str) or value == "":
        raise AccessError(
            "The credentials in use give no access token, so the driver "
            "job could not start jobs.",
            operation=_OP,
        )
    return value


def secret_env(
    secret: Secret,
    *,
    profile: str | None = None,
    project: str | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """An existing secret's values and references, for an integration
    that needs them both: the values to talk to its server from here,
    the references (``{name: version id}``, for ``Driver.submit``'s
    ``secret_refs``) for the driver job. Both are of the same version.
    Never logs a value.
    """
    from ..core.profile import resolve_location
    from ..secrets import stash as secret_stash

    if (
        not isinstance(secret, Secret)
        or secret.kind != "existing"
        or secret.at is not None
    ):
        raise ValidationError(
            "Pass an existing secret given as env vars: "
            "ns.Secret.existing(...) without at=.",
            operation=_OP,
        )
    where, _region = resolve_location(
        profile=profile, project=project, region=None
    )
    store = secret_stash.stash(profile)
    delivery = secret._resolve(store, where, None)
    refs = dict(delivery.env)
    if not refs:
        return {}, {}
    version = next(iter(refs.values()))
    _version, entries = store.payload(store.secret_of(version), version)
    values = {
        item.key: item.value.decode()
        if isinstance(item.value, bytes)
        else item.value
        for item in entries
    }
    return values, refs


def store_credentials(
    project: str,
    profile: str | None,
    values: Mapping[str, str],
    progress: Progress | None = None,
) -> dict[str, str]:
    """Keep each value in its own secret ``ns-flow-<variable>`` and
    return ``{variable: version id}``.

    A value that is already the secret's primary version is reused; a
    changed one becomes a new primary version (``ns.Secret``'s storing).
    A service-account key and an integration's login are therefore stored
    once; an access token, which changes, gets a version when it does.
    Nothing is deleted when the run ends.
    """
    from ..secrets import stash as secret_stash
    from ..secrets.secret import store_values

    return store_values(
        secret_stash.stash(profile), project, values, progress, SECRET_PREFIX
    )
