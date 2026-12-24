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
import threading
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.cli_flags import duration
from ..core.machines import resolve_machine
from ..core.poll import duration_seconds
from ..core.profile import resolve_location
from ..core.recipe import resolved_pricing, validate_image
from ..errors import AccessError, ValidationError
from ..images.image import Image, plain_image
from ..secrets.secret import RELAY_DIR, Delivery, LocalFile, Secret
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
    "job_env",
    "job_settings",
    "job_tasks",
    "local_secrets",
    "local_values",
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
# The version id of that key, so a flow the job starts hands the key on by
# reference too, never as a copy.
KEY_VERSION_ENV = "NS_SERVICE_ACCOUNT_KEY_VERSION"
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
        after another, and not by tasks that start together. A warning
        when it runs as a person, whose login ends.
        """
        warn_without_service_account(
            plain_options(self.options).get("profile")
        )
        bucket, storage = self.bucket(progress)
        for item in self.tasks.values():
            prepare_task(item, progress, storage, bucket)
        return bucket

    def check_identity(self) -> None:
        """Refuse a remote flow that could not start as the identity in
        use, before anything is made for it (an integration's run record,
        images, uploads): one started as a person without
        ``ns.login(project=..., use_personal_token=True)``."""
        profile = plain_options(self.options).get("profile")
        _refuse_a_person_without_the_flag(profile, self.operation)

    def _identity_refs(
        self,
        project: str,
        profile: str | None,
        progress: Progress,
        timeout: float | None = None,
    ) -> tuple[dict[str, str], tuple[Secret, ...]]:
        """How the driver job acts as this process's identity: secret
        references and the job's own local secrets. The service-account
        key version ``ns.login`` used, by reference; else an access token
        of the account in use, as an injected file (``from_value``), never
        stored. A person's token is sent only in personal token mode
        (``ns.login(project=..., use_personal_token=True)``); otherwise
        the flow is refused.

        Refused when what the job signs in with ends before ``timeout``
        (seconds) can: the key's expiry, or an access token's, which the
        job cannot renew."""
        from ..core.session import settings
        from ..secrets import stash as secret_stash

        version = settings().key_version
        if version:
            name = (settings().identity or ("", version))[1]
            _check_lasts(
                settings().key_expires,
                timeout,
                f"The key in {name}",
                f"Rotate it (a new version of {name}), or pass a shorter "
                "timeout.",
                self.operation,
            )
            # The job's creator must be able to read what it hands over.
            store = secret_stash.stash(profile)
            try:
                _v, entries = store.payload(store.secret_of(version), version)
            except AccessError:
                raise AccessError(
                    f"The service account cannot read its own key ({name}), "
                    "so its flow job could not sign in.",
                    operation=self.operation,
                    recovery=f"Grant it payload-viewer on {name}.",
                ) from None
            if any(isinstance(item.value, bytes) for item in entries):
                # Nebius gives a job env vars from text entries only.
                raise ValidationError(
                    f"{name} stores the key as binary, so a flow job "
                    "cannot get it as an env var.",
                    operation=self.operation,
                    recovery=(
                        f"Add a version of {name} with the key file's text "
                        "as string_value (see ns.login's docs)."
                    ),
                )
            return {KEY_ENV: version}, ()
        own = driver_credentials(profile)
        if TOKEN_ENV not in own:
            refs = store_credentials(project, profile, own, progress=progress)
            return refs, ()
        _refuse_a_person_without_the_flag(profile, self.operation)
        _check_lasts(
            access_token_expiry(profile),
            timeout,
            "The access token",
            "Run long flows as the pipeline service account "
            "(ns.login(project=...)), or pass a shorter timeout.",
            self.operation,
        )
        from ..secrets.secret import library_value

        return {}, (library_value(own[TOKEN_ENV], env=TOKEN_ENV),)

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
        local_secrets: Sequence[Secret] = (),
    ) -> TaskRun:
        """Start the driver job and return its run at once.

        The job runs ``entrypoint(program)``, a module-level function of
        this package, with the task records, the project and the region
        added to ``program``. ``env`` is added to the job's environment.
        ``secrets`` are each kept in a secret ``ns-flow-<variable>``,
        reused while unchanged, and reach the job as environment
        variables pinned to those versions. The job's own credentials
        are the service-account key by reference, or an access token as
        an injected file (``_identity_refs``). ``secret_refs`` are
        environment variables already in SecretStash, ``{name: version
        id}`` (``secret_env``), passed as they are. ``local_secrets``
        (``from_file``, ``from_value``) are the job's own.

        The tasks' local secrets are read now and become injected files
        of the driver job (``RELAY_DIR``), which passes them on to the
        task jobs: their content is never in a record or the bucket.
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
        # Credentials first: a refused flow builds and uploads nothing.
        timeout = duration_seconds(
            options.get("timeout") or submit.DEFAULT_TIMEOUT
        )
        refs, identity = self._identity_refs(
            project, profile, progress, timeout
        )
        bucket, storage = self.bucket(progress)
        relay: dict[str, bytes] = {}
        records = {
            alias: task_record(item, progress, storage, bucket, relay)
            for alias, item in self.tasks.items()
        }
        image = self._image(progress)
        package = upload_libs(
            own_package(), storage, bucket, progress, "this package"
        )
        if secrets:
            refs.update(
                store_credentials(project, profile, secrets, progress=progress)
            )
        job_secrets = dict(options.pop("secrets", None) or {})
        job_secrets.update(refs)
        job_secrets.update(secret_refs or {})
        job_env = dict(options.pop("env", None) or {})
        job_env.update(env or {})
        # The driver job tells its tasks where the run's folder is.
        job_env[runtime.FOLDER_ENV] = launch.folder
        job_env.update(identity_env())
        template = os.environ.get(CONSOLE_ENV)
        if template:
            job_env.setdefault(CONSOLE_ENV, template)
        own = Delivery(
            local=tuple(
                LocalFile(f"{RELAY_DIR}/{key}", value=content)
                for key, content in relay.items()
            )
        )
        for item in (*identity, *local_secrets):
            own = own.merged(item._resolve(None, project, progress))
        for name in own.variables:
            if name in job_env or name in job_secrets:
                raise ValidationError(
                    f"{name} is given twice to the flow job.",
                    operation=self.operation,
                )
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
            },
            own,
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


def job_env(run: TaskRun) -> dict[str, str]:
    """The ``NS_*`` env vars the run's jobs get, to show: the bucket
    paths (``NS_TASK_MOUNT``, ``NS_TASK_FOLDER`` in a pipeline,
    ``NS_OUTPUT_DIR``) and the latest attempt's ``NS_TASK_ATTEMPT``.
    Empty for a run without attempts."""
    env = dict(run._definition().get("env") or {})
    if not env:
        return {}
    env[runtime.ATTEMPT_ENV] = str(max(len(run.attempts), 1))
    return env


def run_paths(launch_folder: str, bucket: Bucket) -> tuple[str, str]:
    """A run's folder in the bucket: as jobs see it, and as ``s3://``."""
    return (
        f"{runtime.MOUNT}/{launch_folder}",
        f"s3://{bucket.name}/{launch_folder}/",
    )


def job_tasks(program: Mapping[str, Any]) -> dict[str, Task]:
    """The tasks of a submitted program, made from their records.

    Runs in the driver job. A job has no CLI profile, so the project
    and region that were sent along are configured first. A service-account
    key that was handed over is taken out of the environment, where the
    flow's own code would see it, and signed in with as ``ns.login``
    does, with the same checks.
    """
    from ..core.session import configure

    location = {"project": program["project"], "region": program["region"]}
    key = os.environ.pop(KEY_ENV, None)
    version = os.environ.pop(KEY_VERSION_ENV, None) or None
    if key:
        from ..secrets.session import sign_in_with_key

        sign_in_with_key(
            key,
            identity=("service_account", "the key handed to this job"),
            key_version=version,
            project=program["project"],
        )
    else:
        configure(**location)
    return {
        alias: task_from_record(record)
        for alias, record in program["tasks"].items()
    }


def forget_credentials() -> None:
    """Remove what the driver job's credentials left behind, when its
    flow ends: the key file the sign-in wrote. Best effort: never raises.
    The secrets stay: they are reused by the next run.
    """
    from ..secrets.session import forget_key_files

    forget_key_files()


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

    With a service-account key file in the session, the key itself: the
    job's SDK renews its tokens, so a run may last as long as its timeout.
    Otherwise an access token of the account in use, which the job cannot
    renew: a run must end before it expires.
    """
    from ..core.session import settings

    path = settings().credentials_file
    if path is not None:
        return {KEY_ENV: path.read_text()}
    return {TOKEN_ENV: access_token(profile)}


def access_token_expiry(profile: str | None) -> datetime | None:
    """When the access token of the account in use expires; ``None``
    when it cannot be told."""
    from ..core.session import get_sdk

    try:
        sdk: Any = get_sdk(profile)
        expires = sdk.get_token_sync(timeout=_TOKEN_TIMEOUT).expiration
    except Exception:
        return None
    return expires if isinstance(expires, datetime) else None


def identity_env() -> dict[str, str]:
    """Plain env vars a flow job gets about its identity: the key's
    version id after ``ns.login(project=...)`` (not a secret)."""
    from ..core.session import settings

    version = settings().key_version
    return {KEY_VERSION_ENV: version} if version else {}


def _refuse_a_person_without_the_flag(
    profile: str | None, operation: str
) -> None:
    """A remote flow started as a person would carry their token: only
    after ``ns.login(project=..., use_personal_token=True)``. A service
    account (by key or by CLI profile) passes."""
    from ..core.account import _account
    from ..core.session import get_sdk, settings

    current = settings()
    if current.key_version or current.credentials_file:
        return
    if current.use_personal_token:
        return
    if _account(get_sdk(profile)).get("kind") == "service_account":
        return
    raise ValidationError(
        "A remote flow started as you would carry your own token in its "
        "job, which is off by default.",
        operation=operation,
        recovery=(
            "Sign in as the pipeline service account "
            "(ns.login(project=...)), or allow it with "
            "ns.login(project=..., use_personal_token=True), or run the flow "
            "here with remote_job=False."
        ),
    )


def warn_without_service_account(profile: str | None) -> None:
    """Warn that a flow run here runs as a person, whose login ends: when,
    and what to do. Quiet after ``ns.login(project=...)`` and for
    a service account (its tokens renew)."""
    from ..core.account import _account
    from ..core.session import get_sdk, settings

    if settings().key_version:
        return
    try:
        account = _account(get_sdk(profile))
    except Exception:
        return
    if account.get("kind") == "service_account":
        return
    who = account.get("email") or account.get("name") or "you"
    ident = account.get("id") or ""
    expires = access_token_expiry(profile)
    when = "about 12 hours from sign-in"
    if expires is not None:
        left = (expires - datetime.now(timezone.utc)).total_seconds()
        minutes = max(int(left // 60), 0) * 60
        when = f"in {duration(minutes)}, at {expires:%Y-%m-%d %H:%M} UTC"
    warnings.warn(
        f"This flow runs here as {who} ({ident}). Tasks it starts after "
        f"your login ends fail: {when}. Run long flows as the pipeline "
        "service account: ns.login(project=...) before submit "
        "(docs/guides/project-setup.md).",
        stacklevel=4,
    )


def _check_lasts(
    expires: datetime | None,
    timeout: float | None,
    what: str,
    recovery: str,
    operation: str,
) -> None:
    """Refuse a run whose credentials end before its timeout can."""
    if expires is None or timeout is None:
        return
    left = expires - datetime.now(timezone.utc)
    if left >= timedelta(seconds=timeout):
        return
    raise ValidationError(
        f"{what} expires in {duration(max(left.total_seconds(), 0))}, "
        f"before the flow job's {duration(timeout)} timeout ends.",
        operation=operation,
        recovery=recovery,
    )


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


def local_secrets(secrets: Sequence[Secret]) -> tuple[Secret, ...]:
    """The secrets that are local files or values, not in SecretStash
    (``from_file``, ``from_value``), for ``Driver.submit``'s
    ``local_secrets``."""
    return tuple(item for item in secrets if item._is_local)


def local_values(secrets: Sequence[Secret]) -> dict[str, str]:
    """``{env var: value}`` of the ``from_value`` secrets, for an
    integration that needs them here too (a server's address). Never
    logs a value."""
    values: dict[str, str] = {}
    for item in secrets:
        if item.kind != "value":
            continue
        assert item.env is not None and item._value is not None
        if item.env in values:
            raise ValidationError(
                f"Two secrets give the env var {item.env}.",
                operation=_OP,
            )
        values[item.env] = item._value.decode()
    return values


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
    names: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Keep each value in its own secret ``ns-flow-<variable>`` (or the
    name ``names`` gives it) and return ``{variable: version id}``.

    A value that is already the secret's primary version is reused; a
    changed one becomes a new primary version (``ns.Secret``'s storing).
    A service-account key and an integration's login are therefore stored
    once; an access token, which changes, gets a version when it does.
    Nothing is deleted when the run ends.
    """
    from ..secrets import stash as secret_stash
    from ..secrets.secret import store_values

    return store_values(
        secret_stash.stash(profile),
        project,
        values,
        progress,
        SECRET_PREFIX,
        names=names,
    )
