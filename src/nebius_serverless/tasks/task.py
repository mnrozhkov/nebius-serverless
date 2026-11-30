"""``ns.Task``: run a Python function or a bash script as a Nebius job.

A ``Task`` wraps a function or a script. Calling it starts a job,
waits for it, and returns the result. Constructing a ``Task`` does not
contact Nebius.

Code and results travel through a bucket in the project:
``ns-workspace-<project id>``, which the first run creates, or a bucket
you choose with ``bucket=`` or ``ns.configure(bucket=...)``. Jobs mount
it; this machine reads and writes it with your S3 credentials.
The bucket is in ``storage``, the code that travels in ``code``, what
runs in the job in ``runtime``, and a run's handle in ``run``.
"""

import hashlib
import inspect
import json
import re
import sys
import textwrap
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..core.profile import resolve_location
from ..core.recipe import (
    INJECT_FILE_MAX_BYTES,
    validate_image,
    validate_optional_text,
)
from ..errors import Error, KeyConflict, ValidationError
from ..images.image import Image, plain_image
from ..jobs.job import Job
from ..ui.output import Progress, call_progress
from . import record, runtime, storage, submit
from .attempts import Attempts, attempt_spec
from .code import (
    archive_key,
    covered,
    function_source,
    pack_libs,
    upload_libs,
    validate_libs,
)
from .run import TaskRun
from .storage import Bucket, SdkTaskBackend, chosen_bucket
from .submit import build_image, plain_options, say, validate_options

_LOG = "nebius_serverless.task"


_OP = "Task"


_INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_NAME_MAX = 40


_KEY_MAX = 256


class Task:
    """A function or a bash script that runs as a Nebius job.

    Pass a function, or ``command=`` with a bash script. Calling the
    task starts a job, waits for it, and returns the result. ``submit``
    starts the job and returns a ``TaskRun`` at once.

    A function gets its arguments as JSON values and must return a JSON
    value. If it comes from a package listed in ``local_libs``, the
    job imports it by name. Otherwise its source is sent, so it must be
    self-contained: imports go inside the body, and it must not use
    names from the surrounding file. The image needs ``python3``.

    A script reads its inputs from the bash array ``inputs`` and returns
    values by setting keys in the array ``outputs``. The call returns
    ``outputs`` as a dict of strings. The script stops at the first
    failing command. The image needs bash 4 or newer.

    A task can be given the run of another task as an argument. Its job
    then starts when that run has finished, and gets the run's result.

    Both kinds can write files to ``$NS_OUTPUT_DIR``. That folder is in
    the task bucket, which every task's job mounts at the same path, so
    a path one task returns can be opened by another. The bucket is the
    project's ``ns-workspace-<project id>``, created on the first run,
    unless you choose one. Tasks that pass runs to each other must use
    the same bucket.

    Reading results on this machine uses your S3 credentials:
    ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY``, or the profile
    in ``~/.aws/credentials``.

    Args:
        function: The function to run.
        command: A bash script to run instead of a function.
        inputs: The names of a script's inputs.
        image: An ``ns.Image``, built on the first run, or an image
            reference.
        local_libs: Import names of local packages or modules to send
            with the task, such as ``"tasks"`` or ``"tasks.training"``.
        name: The task's name. Defaults to the function's name. Required
            for a script. Each run's job is named ``<name>-<UTC time>``.
        bucket: An existing bucket for the task's code, inputs and
            results. It is never created, and is checked for reading and
            writing on first use. The library's files go under ``ns/``
            in it. Defaults to ``ns.configure(bucket=...)``, then the
            ``NS_BUCKET`` variable, then the project's bucket.
        key: A caller key: one key, one run. A repeated ``submit`` with
            the same key and arguments returns the existing run and
            creates no job, even from a new process. Different arguments
            or a changed task raise ``KeyConflict``. Usually set with
            ``task.clone(key=...)``. At most 256 characters.
        **job_options: Options for the job, as on ``JobSpec``: ``gpu``,
            ``cpu``, ``pricing``, ``timeout`` (default 24h), ``disk``,
            ``volumes``, ``env``, ``secrets`` and the rest.

    Example::

        import nebius_serverless as ns

        def double(x):
            return 2 * x

        task = ns.Task(double, image="python:3.12-slim", timeout="10m")
        task(x=21)  # 42

        hello = ns.Task(
            name="hello",
            image="python:3.12-slim",
            inputs=["who"],
            command='outputs[greeting]="hello ${inputs[who]}"',
        )
        hello(who="world")  # {"greeting": "hello world"}
    """

    __signature__: inspect.Signature

    def __init__(
        self,
        function: Callable[..., Any] | None = None,
        *,
        command: str | None = None,
        inputs: Sequence[str] | None = None,
        image: Image | str,
        local_libs: Sequence[str] = (),
        name: str | None = None,
        bucket: str | None = None,
        key: str | None = None,
        **job_options: Any,
    ) -> None:
        if (function is None) == (command is None):
            raise ValidationError(
                "Pass exactly one of a function or command.",
                operation=_OP,
            )
        # An existing image is kept as its reference: nothing to build.
        self.image: Image | str = (
            plain_image(image)
            if isinstance(image, Image)
            else validate_image(image)
        )
        self.local_libs = validate_libs(local_libs)
        self.bucket = validate_optional_text(bucket, "bucket", operation=_OP)
        self.key = validate_key(key)
        self._options = validate_options(job_options)
        # The constructor's arguments, for clone().
        self._given_name = name
        self.function = function
        self.command: str | None = None
        self.inputs: tuple[str, ...] = ()
        self._module: str | None = None
        self._qualname = ""
        self._source: str | None = None
        # Set on a task made from a record: its image is built and its
        # libraries are uploaded already.
        self._fixed = False
        self._libs_key: str | None = None
        if function is not None:
            if inputs is not None:
                raise ValidationError(
                    "inputs is for a command. A function's inputs are "
                    "its arguments.",
                    operation=_OP,
                )
            self._init_function(function)
            default_name = function.__name__
            self.__signature__ = inspect.signature(function)
            self.__doc__ = function.__doc__
        else:
            assert command is not None
            self._init_command(command, inputs)
            if name is None:
                raise ValidationError(
                    "A command task needs a name.", operation=_OP
                )
            default_name = name
            self.__signature__ = _keyword_signature(self.inputs)
        self._given_inputs = None if inputs is None else self.inputs
        self.name = plain_name(name if name is not None else default_name)
        self.__name__ = self.name
        self._built: tuple[str, str] | None = None
        self._build_lock = threading.Lock()

    def __repr__(self) -> str:
        kind = "command" if self.command is not None else "function"
        keyed = "" if self.key is None else f", key={self.key!r}"
        return f"Task({self.name!r}, {kind}{keyed})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Task):
            return NotImplemented
        return self._arguments() == other._arguments()

    def __hash__(self) -> int:
        return hash((self.name, self.key))

    def clone(self, **changes: Any) -> "Task":
        """A new task with ``changes`` to the constructor's arguments.

        The original is unchanged. ``changes`` are any of the
        constructor's arguments: ``image``, ``command``, ``inputs``,
        ``local_libs``, ``name``, ``bucket``, ``key`` and the job
        options. The new task is built through the constructor, so a
        change is checked the same way. ``task.clone()`` equals
        ``task``.

        Example::

            run = gen.clone(key="l24-keyframe").submit(prompt=p)
            big = gen.clone(gpu="h100:2", timeout="2h")
        """
        if self._fixed:
            raise ValidationError(
                f"Task {self.name} was loaded from a run record, so its "
                "constructor's arguments are not known.",
                operation="clone",
                recovery="Build the task with ns.Task(...) to change it.",
            )
        arguments = {**self._arguments(), **changes}
        function = arguments.pop("function")
        return Task(function, **arguments)

    def _arguments(self) -> dict[str, Any]:
        """The constructor's arguments, as checked."""
        return {
            "function": self.function,
            "command": self.command,
            "inputs": self._given_inputs,
            "image": self.image,
            "local_libs": self.local_libs,
            "name": self._given_name,
            "bucket": self.bucket,
            "key": self.key,
            **self._options,
        }

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Run the task and return its result.

        Starts a job, waits for it, and returns the function's return
        value or the script's ``outputs``. A failure raises
        ``TaskFailed``. Interrupting the wait with Ctrl-C cancels the
        job.
        """
        run = self.submit(*args, **kwargs)
        try:
            return run.result()
        except KeyboardInterrupt:
            run.cancel()
            raise

    def submit(self, *args: Any, **kwargs: Any) -> "TaskRun":
        """Start a job for this task and return its run at once.

        The first run builds the image when it is an ``ns.Image`` that
        has not been built, and uploads ``local_libs`` when they
        changed. It does not wait for the job. Call ``result()`` on the
        run for that.

        An argument may be a run of another task, or a list or dict
        that holds runs. ``submit`` still returns at once. The job
        starts when those runs have finished, with their results in
        their place. If one of them fails, this run is not started and
        its ``result()`` raises ``TaskFailed``. A run that is still
        waiting for its inputs when the script ends is not started.

        ``name="shard-0"`` names the run, to tell it from other runs of
        the task: the run and its jobs are ``<name>-<UTC time>``
        (``-r2`` and on for later attempts), in place of
        ``<task>-<UTC time>``; an orchestrator integration may name its
        own run ``<name>`` too.
        ``name`` is this method's own option unless the function has a
        parameter named ``name``: then it goes to the function.
        """
        return self._start(args, kwargs, folder=None)

    def dry_run(
        self, *args: Any, server: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """The job that ``submit`` with these arguments would start.

        Creates nothing: no bucket, no image build, no upload, no run
        record and no job. It checks the arguments as ``submit`` does,
        resolves the project and region, and builds the first attempt's
        request with the same code as ``submit``.

        ``server=True`` also sends that request to Nebius with
        ``dry_run`` set, after looking up the bucket, the image and the
        libraries (reads only). Nebius validates it and creates nothing.
        When the image is not built yet, or the project's bucket does
        not exist yet, the request holds a placeholder: the server
        check is skipped, and ``job["server"]["skipped"]`` says why.

        ``server`` is this method's own option. A function parameter
        named ``server`` cannot be passed here. ``name`` names the run as
        on ``submit``.

        Returns a dict:

        - ``job``: the request, as ``Job.dry_run()`` gives it. With
          ``server=True``, Nebius's answer is under ``job["server"]``.
        - ``task``: ``name``, ``run_id`` (the folder ``submit`` would
          use) and ``bucket``.
        - ``image``: ``ref``, and ``status``: ``"ready"``, ``"not
          built"``, or ``"not checked"`` for an ``ns.Image`` without
          ``server=True``.
        - ``libs``: ``None`` without ``local_libs``. Otherwise the
          archive's ``key``, its ``modules``, and ``status``:
          ``"uploaded"``, ``"not uploaded"`` or ``"not checked"``.
        - ``payload_bytes``: the size of the arguments as sent.
        - ``key``: the caller key and its run id, or ``None``.

        A run given as an argument shows as ``"<result of run <id>>"``.
        """

        def work(progress: Progress) -> dict[str, Any]:
            return self._dry_run(args, kwargs, progress, server=server)

        return call_progress(quiet=True, logger_name=_LOG, work=work)

    def _start(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        folder: str | None,
    ) -> "TaskRun":
        """``submit``, with the pipeline run's folder when there is one."""
        kwargs = dict(kwargs)
        run_name = self._take_name(kwargs, reserve=True)
        if _has_runs((args, kwargs)):
            return self._submit_later(
                args,
                kwargs,
                folder=folder,
                run_name=run_name,
                job_name=run_name,
            )

        def work(progress: Progress) -> "TaskRun":
            return self._submit(
                args,
                kwargs,
                progress,
                folder=folder,
                run_name=run_name,
                job_name=run_name,
            )

        return call_progress(quiet=False, logger_name=_LOG, work=work)

    def _submit_later(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        folder: str | None = None,
        run_name: str | None = None,
        job_name: str | None = None,
    ) -> "TaskRun":
        """Return a run now, and start its job when its inputs are done."""
        self._check_names(args, kwargs)
        self._check_buckets((args, kwargs))
        run = TaskRun._waiting(self.name, chosen_bucket(self.bucket))

        def start() -> None:
            try:
                ready_args = tuple(_resolved(args))
                ready_kwargs = _resolved(kwargs)
                if run._ready.is_set():
                    return

                def work(progress: Progress) -> "TaskRun":
                    return self._submit(
                        ready_args,
                        ready_kwargs,
                        progress,
                        folder=folder,
                        run_name=run_name,
                        job_name=job_name,
                    )

                run._started(
                    call_progress(quiet=False, logger_name=_LOG, work=work)
                )
            except BaseException as exc:
                run._not_started(exc)

        # A daemon thread: after Ctrl-C, or when the script ends, a run
        # that is still waiting must not start a job.
        threading.Thread(
            target=start, name=f"ns-task-{self.name}", daemon=True
        ).start()
        return run

    def _init_function(self, function: Callable[..., Any]) -> None:
        if not inspect.isfunction(function):
            raise ValidationError(
                "The task's function must be a plain Python function.",
                operation=_OP,
            )
        if inspect.iscoroutinefunction(function):
            raise ValidationError(
                "An async function cannot be a task.", operation=_OP
            )
        module = function.__module__ or ""
        self._qualname = function.__qualname__
        if covered(module, self.local_libs):
            if "<locals>" in self._qualname:
                raise ValidationError(
                    f"{function.__name__} is defined inside another "
                    "function, so the job cannot import it.",
                    operation=_OP,
                )
            self._module = module
            return
        self._qualname = function.__name__
        self._source = function_source(function)

    def _init_command(
        self, command: object, inputs: Sequence[str] | None
    ) -> None:
        if not isinstance(command, str) or command.strip() == "":
            raise ValidationError(
                "command must be a nonempty bash script.", operation=_OP
            )
        self.command = textwrap.dedent(command).strip("\n")
        if inputs is None:
            return
        if isinstance(inputs, str) or not isinstance(inputs, Sequence):
            raise ValidationError(
                "inputs must be a list of names.", operation=_OP
            )
        names: list[object] = list(inputs)
        for item in names:
            if not isinstance(item, str) or not _INPUT_NAME.fullmatch(item):
                raise ValidationError(
                    f"The input name {item!r} must be letters, digits "
                    "and underscores, not starting with a digit.",
                    operation=_OP,
                )
        if len(set(inputs)) != len(inputs):
            raise ValidationError(
                "inputs must not repeat a name.", operation=_OP
            )
        self.inputs = tuple(inputs)

    def _submit(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        progress: Progress,
        *,
        run_name: str | None = None,
        job_name: str | None = None,
        run_id: str | None = None,
        folder: str | None = None,
    ) -> "TaskRun":
        """Start one run. ``run_name``, ``job_name`` and ``run_id``
        replace the run's time stamp, the job's ``<task>-<time>`` name,
        and the run's folder in the bucket. ``folder`` is the pipeline
        run's folder that the run's own folder goes in.

        A task with a caller key first looks for its run. When it
        exists with the same arguments and definition, that run is
        returned and no job is created.
        """
        bound = self._bind(args, kwargs)
        options = self._options
        project, region = resolve_location(
            profile=options.get("profile"),
            project=options.get("project"),
            region=None,
        )
        backend = storage.backend(options.get("profile"))
        bucket, created = backend.ensure_bucket(
            project, chosen_bucket(self.bucket)
        )
        if created:
            say(progress, f"Created bucket {bucket.name} ({bucket.id}).")
        if self.key is not None and run_id is None:
            # The keyed run's names do not depend on the time.
            run_name, job_name, run_id = self._names(
                run_name, job_name, None, folder, reserve=True
            )
            found = record.find(backend, bucket, run_id)
            if found is not None:
                self._check_same(found, bound)
                if found.get("attempts"):
                    say(
                        progress,
                        f"Task {self.name} already has a run for key "
                        f"{self.key!r}: {run_id}. No new job.",
                    )
                    return self._reattach(found, backend, bucket, project)
        image, libs_key = self._prepare(progress, backend, bucket)
        run_name, job_name, key = self._names(
            run_name, job_name, run_id, folder, reserve=True
        )
        payload = self._payload(bound, libs_key and bucket.key(libs_key))
        backend.put(bucket, f"{key}/payload.json", payload)
        run = self._new_record(
            key,
            run_name,
            project,
            bucket,
            image,
            libs_key,
            args_sha256=record.args_sha256(bound.inputs),
        )
        attempts = Attempts(
            task=self,
            run=run,
            backend=backend,
            bucket=bucket,
            payload=payload,
            region=region,
        )
        attempts.start_clock()
        # The record exists before the first job does.
        record.write(backend, bucket, run)
        job = attempts.first(job_name, progress)
        return TaskRun(
            task=self.name,
            name=run_name,
            job=job,
            inputs=bound.inputs,
            bucket=bucket,
            key=key,
            scripted=self.command is not None,
            backend=backend,
            project=project,
            bucket_choice=chosen_bucket(self.bucket),
            attempts=attempts,
        )

    def _take_name(
        self, kwargs: dict[str, Any], *, reserve: bool
    ) -> str | None:
        """The run's name, and its jobs' name, from ``name=`` in
        ``kwargs``, which it takes out: ``<name>-<UTC time>``, or
        ``<name>-k-<hash>`` with a caller key. ``None`` without it, or
        when the function has a parameter named ``name`` (then ``name``
        stays its argument)."""
        if "name" in self.__signature__.parameters:
            return None
        given = kwargs.pop("name", None)
        if given is None:
            return None
        label = plain_name(given)
        if self.key is not None:
            return f"{label}-{keyed_name(self.key)}"
        stamp = submit.run_name(f"{self.name}/{label}", reserve=reserve)
        return f"{label}-{stamp}"

    def _names(
        self,
        run_name: str | None,
        job_name: str | None,
        run_id: str | None,
        folder: str | None,
        *,
        reserve: bool,
    ) -> tuple[str, str, str]:
        """The run's name, its job's name, and its run id.

        The name is the UTC time, or ``k-<hash>`` of the caller key, so
        a keyed run's names are the same in every process.
        ``reserve=False`` (a dry run) leaves the time to the next
        ``submit``.
        """
        if run_name is None:
            if self.key is not None:
                run_name = keyed_name(self.key)
            else:
                run_name = submit.run_name(self.name, reserve=reserve)
        job_name = job_name or f"{self.name}-{run_name}"
        if run_id is None:
            run_id = submit.run_key(self.name, run_name, job_name, folder)
        return run_name, job_name, run_id

    def _new_record(
        self,
        run_id: str,
        run_name: str,
        project: str,
        bucket: Bucket,
        image: str,
        libs_key: str | None,
        *,
        args_sha256: str | None = None,
    ) -> dict[str, Any]:
        """The run record, before its first attempt."""
        return record.new(
            run_id=run_id,
            task=self.name,
            name=run_name,
            project=project,
            bucket=bucket,
            scripted=self.command is not None,
            definition=self._definition(image, libs_key),
            caller_key=self.key,
            args_sha256=args_sha256,
        )

    def _check_same(self, found: Mapping[str, Any], bound: "_Bound") -> None:
        """Raise ``KeyConflict`` when a keyed run was made by a different
        call: other arguments, or a changed task."""
        run_id = str(found.get("id"))
        changed = self._changes(found.get("definition") or {})
        recovery = (
            "Use a new key, such as task.clone(key=...), to start a new "
            f"run. The existing run is kept: ns.tasks.get({run_id!r})."
        )
        if changed:
            raise KeyConflict(
                f"Task {self.name} already has a run for key "
                f"{self.key!r} ({run_id}), made by a different "
                f"definition of the task. Changed: {', '.join(changed)}.",
                operation="submit",
                key=self.key,
                resource_id=run_id,
                diff=changed,
                recovery=recovery,
            )
        if found.get("args_sha256") != record.args_sha256(bound.inputs):
            raise KeyConflict(
                f"Task {self.name} already has a run for key "
                f"{self.key!r} ({run_id}), with different arguments. One "
                "key is one run.",
                operation="submit",
                key=self.key,
                resource_id=run_id,
                diff=["arguments"],
                recovery=recovery,
            )

    def _changes(self, stored: Mapping[str, Any]) -> list[str]:
        """The fields of a stored definition that this task differs in.

        Prepares nothing: the libraries are packed here and the image is
        compared by its reference, or by its Dockerfile's tag.
        """
        if self._fixed:
            libs_key = self._libs_key
        else:
            libs = pack_libs(self.local_libs)
            libs_key = None if libs is None else archive_key(libs)
        image = stored.get("image")
        current = json.loads(
            json.dumps(self._definition(str(image), libs_key))
        )
        changed = [
            field
            for field in sorted(set(stored) | set(current))
            if field != "image" and stored.get(field) != current.get(field)
        ]
        if not self._same_image(image):
            changed.insert(0, "image")
        return changed

    def _same_image(self, stored: object) -> bool:
        if isinstance(self.image, str):
            return stored == self.image
        tag = self.image.tag
        if self._built is not None and self._built[0] == tag:
            return stored == self._built[1]
        return isinstance(stored, str) and stored.endswith(
            f"/{self.image.name}:{tag}"
        )

    def _reattach(
        self,
        found: dict[str, Any],
        backend: SdkTaskBackend,
        bucket: Bucket,
        project: str,
    ) -> "TaskRun":
        """The existing keyed run, as ``ns.tasks.get`` returns it."""
        from . import _sdk_transport, reattached

        profile = self._options.get("profile")
        transport = submit.job_transport() or _sdk_transport(
            profile, project
        )
        return reattached(found, backend, bucket, transport)

    def _dry_run(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        progress: Progress,
        *,
        server: bool,
    ) -> dict[str, Any]:
        """``dry_run``: plan the first attempt, and create nothing."""
        self._check_server_name(kwargs)
        kwargs = dict(kwargs)
        named = self._take_name(kwargs, reserve=False)
        self._check_buckets((args, kwargs))
        bound = self._bind(
            tuple(_placeholders(list(args))), _placeholders(kwargs)
        )
        options = self._options
        project, region = resolve_location(
            profile=options.get("profile"),
            project=options.get("project"),
            region=None,
        )
        backend = storage.backend(options.get("profile"))
        skipped: list[str] = []
        bucket, found = self._planned_bucket(
            backend, project, server=server, skipped=skipped
        )
        image, image_info = self._planned_image(
            progress, server=server, skipped=skipped
        )
        libs_key, libs_info = self._planned_libs(
            backend, bucket, server=server, found=found
        )
        run_name, job_name, run_id = self._names(
            named, named, None, None, reserve=False
        )
        key_info = self._planned_key(
            backend, bucket, run_id, bound, found=found
        )
        payload = self._payload(bound, libs_key and bucket.key(libs_key))
        run = self._new_record(
            run_id,
            run_name,
            project,
            bucket,
            image,
            libs_key,
            args_sha256=record.args_sha256(bound.inputs),
        )
        with attempt_spec(
            self, run, bucket, payload, attempt=1, name=job_name
        ) as spec:
            job = Job(spec).dry_run(
                server=server and not skipped,
                region=region,
                project=project,
                transport=submit.job_transport(),
            )
        if server and skipped:
            job["server"] = {"skipped": " ".join(skipped)}
        return {
            "job": job,
            "task": {
                "name": self.name,
                "run_id": run_id,
                "bucket": bucket.name,
            },
            "image": image_info,
            "libs": libs_info,
            "payload_bytes": len(payload),
            "key": key_info,
        }

    def _planned_key(
        self,
        backend: SdkTaskBackend,
        bucket: Bucket,
        run_id: str,
        bound: "_Bound",
        *,
        found: bool,
    ) -> dict[str, Any] | None:
        """The caller key, its run id, and whether that run exists.

        ``exists`` is ``None`` when it was not looked up: without
        ``server``, or when the bucket does not exist yet. A run made
        by a different call raises ``KeyConflict``, as ``submit`` would.
        """
        if self.key is None:
            return None
        exists: bool | None = None
        if found:
            existing = record.find(backend, bucket, run_id)
            if existing is not None:
                self._check_same(existing, bound)
            exists = existing is not None and bool(existing.get("attempts"))
        return {"caller_key": self.key, "run_id": run_id, "exists": exists}

    def _check_server_name(self, kwargs: Mapping[str, Any]) -> None:
        """A required input named ``server`` cannot reach a dry run."""
        if self.command is not None:
            required = "server" in self.inputs
        else:
            parameter = self.__signature__.parameters.get("server")
            required = (
                parameter is not None
                and parameter.default is inspect.Parameter.empty
                and parameter.kind
                not in (
                    inspect.Parameter.VAR_POSITIONAL,
                    inspect.Parameter.VAR_KEYWORD,
                )
            )
        if required and "server" not in kwargs:
            raise ValidationError(
                f"{self.name} needs an input named server, but server= "
                "is dry_run's own option, so a dry run cannot pass it.",
                operation=_OP,
                recovery=(
                    "Rename the parameter, or give it a default, to "
                    "dry-run the task."
                ),
            )

    def _planned_bucket(
        self,
        backend: SdkTaskBackend,
        project: str,
        *,
        server: bool,
        skipped: list[str],
    ) -> tuple[Bucket, bool]:
        """The bucket a run would use, and whether it was found.

        Without ``server``, only its name is worked out: no storage
        call. With it, the bucket is looked up and never created. A
        chosen bucket that is missing raises, as ``submit`` would.
        """
        chosen = chosen_bucket(self.bucket)
        named = Bucket(
            id="",
            name=chosen or storage.bucket_name(project),
            endpoint="",
            region="",
            root="" if chosen is None else storage.chosen_root(),
            chosen=chosen is not None,
        )
        if not server:
            return named, False
        try:
            bucket, _created = backend.ensure_bucket(
                project, chosen, find_only=True
            )
        except Error as exc:
            if chosen is not None or exc.status_code != "NOT_FOUND":
                raise
            skipped.append(
                f"The project's bucket {named.name} does not exist yet; "
                "the first submit creates it."
            )
            return named, False
        return bucket, True

    def _planned_image(
        self, progress: Progress, *, server: bool, skipped: list[str]
    ) -> tuple[str, dict[str, Any]]:
        """The image reference a run would use. Builds nothing.

        An ``ns.Image`` not built in this process is looked up in the
        registry with ``server``. Otherwise, or when it is not there,
        the request gets a placeholder reference.
        """
        if isinstance(self.image, str):
            return self.image, {"ref": self.image, "status": "ready"}
        image = self.image
        tag = image.tag
        described = repr(image)
        if self._built is not None and self._built[0] == tag:
            ref = self._built[1]
            return ref, {"ref": ref, "status": "ready", "image": described}
        status = "not checked"
        if server:
            found = image._build(
                progress,
                dry_run=True,
                timeout="1h",
                disk=None,
                transport=submit.job_transport(),
            )
            assert isinstance(found, dict)
            if found["reuse"]:
                ref = str(found["image"])
                return ref, {"ref": ref, "status": "ready", "image": described}
            status = "not built"
            skipped.append(
                "The image is not built yet, so the request has a "
                "placeholder image; submit builds it first."
            )
        info = {"ref": None, "status": status, "image": described}
        return f"not-built/{image.name}:{tag}", info

    def _planned_libs(
        self,
        backend: SdkTaskBackend,
        bucket: Bucket,
        *,
        server: bool,
        found: bool,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """The libraries' archive key, packed here and not uploaded."""
        if self._fixed:
            if self._libs_key is None:
                return None, None
            info = {
                "key": bucket.key(self._libs_key),
                "modules": [],
                "status": "uploaded",
            }
            return self._libs_key, info
        libs = pack_libs(self.local_libs)
        if libs is None:
            return None, None
        key = archive_key(libs)
        if not server:
            status = "not checked"
        elif found and backend.exists(bucket, key):
            status = "uploaded"
        else:
            status = "not uploaded"
        info = {
            "key": bucket.key(key),
            "modules": list(self.local_libs),
            "status": status,
        }
        return key, info

    def _prepare(
        self, progress: Progress, backend: SdkTaskBackend, bucket: Bucket
    ) -> tuple[str, str | None]:
        """Build the image and upload the libraries, when they are needed.

        Returns the image reference and the key of the library archive.
        """
        if self._fixed:
            assert isinstance(self.image, str)
            return self.image, self._libs_key
        libs = pack_libs(self.local_libs)
        image = self._image(progress)
        return image, upload_libs(libs, backend, bucket, progress)

    def _record(
        self, progress: Progress, backend: SdkTaskBackend, bucket: Bucket
    ) -> dict[str, Any]:
        """Prepare the task and describe it as JSON.

        The record holds the built image's reference, the key of the
        uploaded libraries, the function's source or import name, and
        the job options: enough to start the task's job where its code
        and Dockerfile are not present. ``_from_record`` reverses it.
        """
        image, libs_key = self._prepare(progress, backend, bucket)
        return self._definition(image, libs_key)

    def _definition(self, image: str, libs_key: str | None) -> dict[str, Any]:
        """The task as JSON, once its image and libraries are ready."""
        return {
            "name": self.name,
            "doc": self.__doc__,
            "image": image,
            "libs": libs_key,
            "module": self._module,
            "qualname": self._qualname,
            "source": self._source,
            "source_sha256": (
                None
                if self._source is None
                else hashlib.sha256(self._source.encode()).hexdigest()
            ),
            "command": self.command,
            "inputs": list(self.inputs),
            "parameters": _describe_signature(self.__signature__),
            "options": plain_options(self._options),
            "bucket": self.bucket,
            "key": self.key,
        }

    @classmethod
    def _from_record(cls, record: Mapping[str, Any]) -> "Task":
        """A task made from a record. It needs no local code to submit."""
        task = cls.__new__(cls)
        task.image = str(record["image"])
        task.local_libs = ()
        task._options = dict(record["options"])
        task.function = None
        task.command = record.get("command")
        task.inputs = tuple(record.get("inputs") or ())
        task._module = record.get("module")
        task._qualname = str(record.get("qualname") or "")
        task._source = record.get("source")
        task._fixed = True
        task._libs_key = record.get("libs")
        task.bucket = record.get("bucket")
        task.key = record.get("key")
        task._given_name = None
        task._given_inputs = None
        task.name = str(record["name"])
        task.__name__ = task.name
        task.__doc__ = record.get("doc")
        task.__signature__ = _signature_from(record.get("parameters"))
        task._built = None
        task._build_lock = threading.Lock()
        return task

    def _check_buckets(self, value: object) -> None:
        """Runs given as arguments must be in this task's bucket: their
        jobs pass files through one ``/ns`` mount."""
        mine = chosen_bucket(self.bucket)
        for run in _runs_in(value):
            if run._bucket_choice != mine:
                raise ValidationError(
                    f"Task {self.name} uses "
                    f"{_bucket_label(mine)}, but its input from task "
                    f"{run.task} is in {_bucket_label(run._bucket_choice)}. "
                    "Tasks that pass runs to each other share one bucket, "
                    "because their jobs pass files through one /ns mount.",
                    operation=_OP,
                    recovery=(
                        "Give every task the same bucket=, or set it once "
                        "with ns.configure(bucket=...)."
                    ),
                )

    def _check_names(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        """Check that the arguments fit, whatever their values are."""
        if self.command is not None:
            if args:
                raise ValidationError(
                    f"Pass {self.name}'s inputs by name.", operation=_OP
                )
            missing = [item for item in self.inputs if item not in kwargs]
            extra = [item for item in kwargs if item not in self.inputs]
            if missing or extra:
                problems = [
                    f"{label}: {', '.join(names)}"
                    for label, names in (
                        ("missing", missing),
                        ("unknown", extra),
                    )
                    if names
                ]
                raise ValidationError(
                    f"{self.name} takes the inputs "
                    f"{', '.join(self.inputs) or '(none)'}. "
                    f"{'; '.join(problems).capitalize()}.",
                    operation=_OP,
                )
            return
        try:
            self.__signature__.bind(*args, **kwargs)
        except TypeError as exc:
            raise ValidationError(
                f"{self.name}: {exc}.", operation=_OP
            ) from None

    def _bind(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> "_Bound":
        self._check_names(args, kwargs)
        if self.command is not None:
            return _Bound((), {}, {item: kwargs[item] for item in self.inputs})
        bound = self.__signature__.bind(*args, **kwargs)
        try:
            json.dumps([args, kwargs], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"{self.name}'s arguments must be JSON values: {exc}.",
                operation=_OP,
            ) from None
        return _Bound(list(args), dict(kwargs), dict(bound.arguments))

    def _image(self, progress: Progress) -> str:
        if isinstance(self.image, str):
            return self.image
        with self._build_lock:
            tag = self.image.tag
            if self._built is not None and self._built[0] == tag:
                return self._built[1]
            ref = build_image(self.image, progress)
            self._built = (tag, ref)
            return ref

    def _payload(self, bound: "_Bound", libs_key: str | None) -> bytes:
        """What one call runs with, for ``payload.json``.

        A function's code pointer, arguments and libraries, or a
        script's inputs. ``libs_key`` is the archive's full key. The
        payload goes to the bucket, so its size is not limited.
        """
        if self.command is not None:
            return json.dumps({"inputs": bound.inputs}).encode()
        return json.dumps(
            {
                "libs": libs_key,
                "libs_dir": runtime.LIBS_DIR,
                "module": self._module,
                "qualname": self._qualname,
                "source": self._source,
                # The job compares it with its own python3.
                "python": "%d.%d" % sys.version_info[:2],
                "args": bound.args,
                "kwargs": bound.kwargs,
            }
        ).encode()

    def _inputs_of(self, payload: bytes) -> dict[str, Any]:
        """A run's inputs by name, read back from its payload."""
        body = json.loads(payload)
        if self.command is not None:
            return dict(body["inputs"])
        try:
            bound = self.__signature__.bind(*body["args"], **body["kwargs"])
        except TypeError:
            return {"args": body["args"], "kwargs": body["kwargs"]}
        return dict(bound.arguments)

    def _attempt_files(
        self,
        payload: bytes,
        key: str,
        libs_key: str | None,
        attempt: int = 1,
    ) -> tuple[list[str], dict[str, bytes]]:
        """One attempt's command and injected files. ``key`` and
        ``libs_key`` are full keys in the bucket.

        A function's job is given a pointer to its payload with its
        checksum, and refuses a payload that does not match. A script
        gets its inputs in the script itself.
        """
        if self.command is not None:
            inputs = json.loads(payload)["inputs"]
            script = runtime.bash_script(
                self.command, inputs, key, libs_key, attempt
            )
            if len(script.encode()) > INJECT_FILE_MAX_BYTES:
                raise ValidationError(
                    f"{self.name}'s script and inputs are too large to "
                    "send (over 64 KiB). Pass large data as files.",
                    operation=_OP,
                )
            return (
                ["bash", f"{runtime.JOB_DIR}/run.sh"],
                {"run.sh": script.encode()},
            )
        pointer = {
            "root": runtime.MOUNT,
            "run": key,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "attempt": attempt,
        }
        files = {
            "runner.py": runtime.RUNNER.encode(),
            "pointer.json": json.dumps(pointer).encode(),
        }
        return ["python3", f"{runtime.JOB_DIR}/runner.py"], files


@dataclass(frozen=True)
class _Bound:
    """One call's inputs: as sent to the job, and by name."""

    args: Sequence[Any]
    kwargs: Mapping[str, Any]
    inputs: dict[str, Any]


def _runs_in(value: object) -> list[TaskRun]:
    """Every run among the arguments, at any depth."""
    if isinstance(value, TaskRun):
        return [value]
    if isinstance(value, (list, tuple)):
        return [run for item in value for run in _runs_in(item)]
    if isinstance(value, dict):
        return [run for item in value.values() for run in _runs_in(item)]
    return []


def _bucket_label(choice: str | None) -> str:
    if choice is None:
        return "the project's default bucket"
    return f"the bucket {choice}"


def _has_runs(value: object) -> bool:
    """Whether a run is among the arguments, at any depth."""
    if isinstance(value, TaskRun):
        return True
    if isinstance(value, (list, tuple)):
        return any(_has_runs(item) for item in value)
    if isinstance(value, dict):
        return any(_has_runs(item) for item in value.values())
    return False


def _placeholders(value: Any) -> Any:
    """The value with each run shown as text, for a dry run. Never waits."""
    if isinstance(value, TaskRun):
        if value.started:
            return f"<result of run {value._key}>"
        return f"<result of a run of task {value.task}>"
    if isinstance(value, (list, tuple)):
        return [_placeholders(item) for item in value]
    if isinstance(value, dict):
        return {key: _placeholders(item) for key, item in value.items()}
    return value


def _resolved(value: Any) -> Any:
    """The value with each run replaced by its result. Waits for them.

    A failed run raises here, which is how a task given that run learns
    that it cannot start.
    """
    if isinstance(value, TaskRun):
        return value.result()
    if isinstance(value, (list, tuple)):
        return [_resolved(item) for item in value]
    if isinstance(value, dict):
        return {key: _resolved(item) for key, item in value.items()}
    return value


def _keyword_signature(names: Sequence[str]) -> inspect.Signature:
    """A signature that takes each name as a keyword argument."""
    kind = inspect.Parameter.KEYWORD_ONLY
    return inspect.Signature([inspect.Parameter(name, kind) for name in names])


def _describe_signature(signature: inspect.Signature) -> list[dict[str, Any]]:
    """A signature as JSON: each parameter's name, kind, and need."""
    return [
        {
            "name": parameter.name,
            "kind": parameter.kind.name,
            "required": parameter.default is inspect.Parameter.empty,
        }
        for parameter in signature.parameters.values()
    ]


def _signature_from(parameters: object) -> inspect.Signature:
    """The signature a record describes, without the default values.

    A parameter that had a default shows ``...``. The real default is
    applied by the function in the job. No description means any
    arguments are taken.
    """
    if not isinstance(parameters, list):
        return inspect.Signature(
            [
                inspect.Parameter("args", inspect.Parameter.VAR_POSITIONAL),
                inspect.Parameter("kwargs", inspect.Parameter.VAR_KEYWORD),
            ]
        )
    built = []
    for item in parameters:
        kind = getattr(inspect.Parameter, item["kind"])
        plain = kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
        default = inspect.Parameter.empty if item["required"] or plain else ...
        built.append(inspect.Parameter(item["name"], kind, default=default))
    return inspect.Signature(built)


def keyed_name(key: str) -> str:
    """A keyed run's name: ``k-`` and 16 hex characters of the key's
    SHA-256."""
    return "k-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def validate_key(key: object) -> str | None:
    """A caller key: a nonempty string of at most 256 characters."""
    if key is None:
        return None
    if not isinstance(key, str) or key.strip() == "" or len(key) > _KEY_MAX:
        raise ValidationError(
            f"key must be a nonempty string of at most {_KEY_MAX} "
            "characters.",
            operation=_OP,
        )
    return key


def plain_name(text: object) -> str:
    """Lowercase letters, digits and hyphens, at most 40 characters."""
    if not isinstance(text, str):
        raise ValidationError("name must be text.", operation=_OP)
    plain = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    plain = plain[:_NAME_MAX].strip("-")
    if plain == "":
        raise ValidationError(
            f"The name {text!r} has no letters or digits.", operation=_OP
        )
    return plain
