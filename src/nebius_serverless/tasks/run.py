"""``TaskRun``: one run of a task, and the result it returns."""

import json
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..core import poll
from ..core.cli_flags import duration
from ..errors import Error, TaskFailed
from ..jobs.job import Job
from ..ui.output import Progress, call_progress, report
from ..ui.status import Status
from . import runtime
from .attempts import (
    CAPACITY_PAUSE,
    NOT_STARTED_RETRIES,
    Attempts,
    retry_reason,
)
from .storage import Bucket, SdkTaskBackend

_LOG = "nebius_serverless.task"


# The console address of a job, with {project} and {job} in it. When
# set, ``console_url`` links there instead of to the Nebius console.
CONSOLE_ENV = "NS_CONSOLE_JOB_URL"
# A job's page in the Nebius console, when NS_CONSOLE_JOB_URL is not set.
CONSOLE_JOB_URL = "https://console.nebius.com/{project}/serverless/job/{job}"


# A result can appear in the bucket a moment after the job ends.
RESULT_TRIES = 5


RESULT_PAUSE = 2.0


class TaskRun:
    """One run of a task: its job, its inputs, and where its files are.

    ``result()`` waits for the job and returns the task's result.
    ``name`` is the UTC time the task was called, such as
    ``20261124-153922``, or ``<name>-<UTC time>`` for
    ``submit(..., name=...)``. ``output_path`` is the run's file folder as jobs
    see it, and ``output_uri`` is the same folder as an ``s3://``
    address.

    A run whose task was given other runs as arguments has no job until
    those runs have finished. ``job``, ``name``, ``inputs``,
    ``output_path`` and ``output_uri`` then wait for the job to exist,
    and ``started`` tells whether it does.

    A preempted job, or one Nebius had no capacity for, is created again
    as the run's next attempt while ``result()`` waits, until the task's
    ``timeout`` (all attempts together) runs out. One that ends in
    ``ERROR`` before it starts, with no code, is created again a few
    times only. ``job`` is then the latest attempt's job, and
    ``attempts`` lists them all.
    """

    _FIELDS = (
        "_name",
        "_job",
        "_inputs",
        "_bucket",
        "_key",
        "_scripted",
        "_backend",
        "_project",
        "_output_path",
        "_output_uri",
        "_attempts",
    )
    _name: str
    _job: Job
    _inputs: dict[str, Any]
    _bucket: Bucket
    _key: str
    _scripted: bool
    _backend: SdkTaskBackend
    _project: str
    _output_path: str
    _output_uri: str
    _attempts: Attempts | None

    def __init__(
        self,
        *,
        task: str,
        name: str,
        job: Job,
        inputs: dict[str, Any],
        bucket: Bucket,
        key: str,
        scripted: bool,
        backend: SdkTaskBackend,
        project: str,
        attempts: Attempts | None = None,
    ) -> None:
        self._begin(task)
        self._name = name
        self._job = job
        self._inputs = inputs
        self._output_path = f"{runtime.MOUNT}/{key}/files"
        self._output_uri = f"s3://{bucket.name}/{key}/files/"
        self._bucket = bucket
        self._key = key
        self._scripted = scripted
        self._backend = backend
        self._project = project
        self._attempts = attempts
        self._ready.set()

    def _begin(self, task: str) -> None:
        self.task = task
        # Set once the job exists, or once it is known that it never will.
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._lock = threading.Lock()
        self._outcome: tuple[bool, Any] | None = None

    @classmethod
    def _waiting(cls, task: str) -> "TaskRun":
        """A run that has no job yet, because its inputs are not done."""
        run = cls.__new__(cls)
        run._begin(task)
        return run

    def _started(self, real: "TaskRun") -> None:
        """Become the run of the job that was started for it."""
        if self._ready.is_set():
            return
        for field in self._FIELDS:
            setattr(self, field, getattr(real, field))
        self._ready.set()

    def _not_started(self, error: BaseException) -> None:
        """Record why no job was started."""
        if self._ready.is_set():
            return
        self._error = error
        self._ready.set()

    def _settled(self) -> "TaskRun":
        """Wait until the job exists. Raise when it was never started."""
        self._ready.wait()
        error = self._error
        if isinstance(error, TaskFailed):
            reason = str(error).splitlines()[0]
            raise TaskFailed(
                f"Task {self.task} was not started, because one of its "
                f"inputs failed: {reason}",
                operation="task",
                state=error.state,
            ) from error
        if error is not None:
            raise error
        return self

    def cancel(self) -> None:
        """Request cancellation of the run's job. Never raises.

        A run still waiting for its inputs is dropped and never starts.
        """
        if not self._ready.is_set():
            self._not_started(
                TaskFailed(
                    f"Task {self.task} was dropped before it started.",
                    operation="task",
                )
            )
            return
        if self._error is not None:
            return
        try:
            self._job.cancel(quiet=True)
        except Error:
            pass

    @property
    def attempts(self) -> list[dict[str, Any]]:
        """The run's attempts, oldest first: one Nebius job each.

        Each is a dict with ``n`` (from 1), ``job_id``, ``name`` (the
        job's name), ``reason`` (``"first"``, ``"preempted"``, or
        ``"no-capacity"`` when Nebius could not schedule the attempt
        before it, or ``"not-started"`` when that one ended in ``ERROR``
        before it started, with no code), ``created_at``, ``timeout``
        (its job's, in seconds) and ``state``, and once the job has
        ended ``code`` and ``message`` (why it failed, from Nebius) and
        ``platform`` and ``preset`` (the machine it got). Every attempt
        is billed. A value is ``None`` until it is known.
        """
        settled = self._settled()
        if settled._attempts is None:
            return []
        items = [dict(item) for item in settled._attempts.items]
        latest = items[-1] if items else None
        # The latest attempt's state, until its end is kept, is the
        # handle's: once the handle follows that attempt.
        if (
            latest is not None
            and latest["state"] is None
            and settled._job.id == latest["job_id"]
        ):
            latest["state"] = settled._job.status
        return items

    def _watch(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` each time an attempt is created or ends."""
        settled = self._settled()
        if settled._attempts is not None:
            settled._attempts.watch(listener)

    def _deadline_at(self) -> datetime | None:
        """When the run's time is up, all attempts together, in UTC."""
        settled = self._settled()
        if settled._attempts is None:
            return None
        return settled._attempts.deadline_at

    def _definition(self) -> dict[str, Any]:
        """The run's image, its job options, and the bucket paths its
        jobs get as env vars. Empty for a run without attempts."""
        settled = self._settled()
        if settled._attempts is None:
            return {}
        return {
            "image": settled._attempts.image,
            "options": dict(settled._attempts.options),
            "env": dict(settled._attempts.env),
        }

    def _timeout(self) -> int | None:
        """The task's timeout in seconds: for all attempts together."""
        settled = self._settled()
        if settled._attempts is None:
            return None
        return settled._attempts.timeout

    @property
    def project(self) -> str:
        """The project the run's job is in."""
        return self._settled()._project

    @property
    def started(self) -> bool:
        """Whether the run has a job."""
        return self._ready.is_set() and self._error is None

    @property
    def name(self) -> str:
        """The run's name: the UTC time it started, such as
        ``20261124-153922``, or ``<name>-<UTC time>`` for
        ``submit(..., name=...)``."""
        return self._settled()._name

    @property
    def job(self) -> Job:
        """The run's job: its latest attempt's. Waits for it when the run
        has not started."""
        return self._settled()._job

    @property
    def inputs(self) -> dict[str, Any]:
        """The inputs by name, with other runs replaced by their results."""
        return self._settled()._inputs

    @inputs.setter
    def inputs(self, value: dict[str, Any]) -> None:
        self._inputs = value

    @property
    def output_path(self) -> str:
        """The run's file folder as jobs see it."""
        return self._settled()._output_path

    @property
    def output_uri(self) -> str:
        """The run's file folder as an ``s3://`` address."""
        return self._settled()._output_uri

    def __repr__(self) -> str:
        if not self._ready.is_set():
            return f"TaskRun({self.task!r}, waiting for its inputs)"
        if self._error is not None:
            return f"TaskRun({self.task!r}, not started)"
        return f"TaskRun({self.task!r}, {self._name!r}, job={self._job.id!r})"

    def result(self) -> Any:
        """Wait for the job, then return the task's result.

        Returns the function's return value, or the script's ``outputs``
        as a dict of strings. Raises ``TaskFailed`` when the function
        raised, the script exited with an error, the job ended without
        a result, or the run was not started because one of its inputs
        failed. Later calls return or raise the same outcome without
        waiting again.
        """
        self._settled()
        with self._lock:
            if self._outcome is None:

                def work(progress: Progress) -> tuple[bool, Any]:
                    return self._collect(progress)

                self._outcome = call_progress(
                    quiet=False, logger_name=_LOG, work=work
                )
            ok, value = self._outcome
        if ok:
            return value
        raise value

    def _collect(self, progress: Progress) -> tuple[bool, Any]:
        while True:
            record = self._job._wait(None, progress)
            attempts = self._attempts
            if attempts is None:
                break
            attempts.ended(record)
            reason = retry_reason(record)
            if reason is None:
                break
            if attempts.gives_up(reason):
                return False, self._never_started(_state(record))
            if reason != "preempted":
                poll.sleep(CAPACITY_PAUSE)
            if not attempts.may_retry():
                return False, self._out_of_time(_state(record), reason)
            what = {
                "preempted": "was preempted",
                "no-capacity": "could not be scheduled (NotEnoughResources)",
                "not-started": "ended in ERROR before it started",
            }[reason]
            _say(
                progress,
                f"Job {self._job.id} {what}; starting attempt "
                f"{attempts.latest + 1} of task {self.task}.",
            )
            self._job = attempts.next(reason, progress)
        state = _state(record)
        latest = 1 if self._attempts is None else self._attempts.latest
        item = runtime.result_item(self._scripted, latest)
        data = self._read(item, tries=RESULT_TRIES if _done(state) else 1)
        if data is None:
            reason = _reason(record)
            ended = f"{state} ({reason})" if reason else state
            return False, self._failed(
                f"ended {ended} without a result", state
            )
        if self._scripted:
            return self._script_outcome(data, state)
        return self._function_outcome(data, state)

    def _read(self, item: str, *, tries: int) -> bytes | None:
        for attempt in range(tries):
            data = self._backend.get(self._bucket, f"{self._key}/{item}")
            if data is not None:
                return data
            if attempt + 1 < tries:
                time.sleep(RESULT_PAUSE)
        return None

    def _out_of_time(self, state: str, reason: str) -> TaskFailed:
        """The last attempt was preempted or not scheduled, and too
        little of the run's time is left for another."""
        assert self._attempts is not None
        count = self._attempts.latest
        times = "1 attempt" if count == 1 else f"{count} attempts"
        why = {
            "preempted": "was preempted",
            "no-capacity": (
                "could not be scheduled: Nebius had not enough resources "
                "(NotEnoughResources)"
            ),
            "not-started": "ended in ERROR before it started",
        }[reason]
        return TaskFailed(
            f"Task {self.task} run {self.name} {why}, and its timeout "
            f"({duration(self._attempts.timeout)}) is used up after "
            f"{times} (job {self.job.id}).",
            operation="task",
            project=self._project,
            resource_id=self.job.id,
            state=state,
            recovery=(
                "Start the task again, or give it a longer timeout=: it "
                "bounds all attempts together. Files the attempts wrote "
                f"are kept in {self._output_uri}."
            ),
        )

    def _never_started(self, state: str) -> TaskFailed:
        """Every retry of a job that ended before it started is used."""
        return TaskFailed(
            f"Task {self.task} run {self.name} ended in ERROR before it "
            f"started, {NOT_STARTED_RETRIES + 1} times, and Nebius gave no "
            f"reason code (last job {self.job.id}).",
            operation="task",
            project=self._project,
            resource_id=self.job.id,
            state=state,
            recovery=(
                "Check the image reference and the machine asked for: "
                f"nebius ai job get {self.job.id}"
            ),
        )

    def _function_outcome(self, data: bytes, state: str) -> tuple[bool, Any]:
        try:
            body = json.loads(data)
            ok = body["ok"]
        except (ValueError, KeyError, TypeError):
            return False, self._failed("wrote an unreadable result", state)
        if ok and _done(state):
            return True, body.get("value")
        if ok:
            # A result counts only from a completed job: one that ended
            # otherwise may have been cut short after writing it.
            return False, self._failed(
                f"returned a value, but its job ended {state}", state
            )
        error = body.get("error") or {}
        remote = str(error.get("traceback") or "")
        message = (
            f"raised {error.get('type')}: {error.get('message')}"
            f"\n\nTraceback from the job:\n{remote}"
        )
        return False, self._failed(message, state, remote_traceback=remote)

    def _script_outcome(self, data: bytes, state: str) -> tuple[bool, Any]:
        parts = data.split(b"\0")
        try:
            code = int(parts[0])
        except ValueError:
            return False, self._failed("wrote unreadable outputs", state)
        values = [part.decode(errors="replace") for part in parts[1:-1]]
        outputs = dict(zip(values[0::2], values[1::2]))
        if code == 0 and _done(state):
            return True, outputs
        return False, self._failed(
            f"exited with code {code}",
            state,
            exit_code=code,
            outputs=outputs,
        )

    def _failed(self, what: str, state: str, **extra: Any) -> TaskFailed:
        return TaskFailed(
            f"Task {self.task} run {self.name} (job {self.job.id}) {what}.",
            operation="task",
            project=self._project,
            resource_id=self.job.id,
            state=state,
            recovery=f"See the log: nebius ai job logs {self.job.id}",
            **extra,
        )


def _state(record: dict[str, object]) -> str:
    status = record.get("status")
    state = status.get("state") if isinstance(status, dict) else None
    return state if isinstance(state, str) else "UNKNOWN"


def _reason(record: dict[str, object]) -> str | None:
    """Why the job ended, such as ``Preempted``, when Nebius says."""
    status = record.get("status")
    details = status.get("state_details") if isinstance(status, dict) else None
    code = details.get("code") if isinstance(details, dict) else None
    return code if isinstance(code, str) and code else None


def _done(state: str) -> bool:
    return state == "COMPLETED"


def console_url(project: str, job_id: str | None) -> str | None:
    """The web console address of a job.

    ``NS_CONSOLE_JOB_URL`` when it is set, with ``{project}`` and
    ``{job}`` in it, else the job's page in the Nebius console
    (``CONSOLE_JOB_URL``). ``None`` without a job.
    """
    if not job_id:
        return None
    template = os.environ.get(CONSOLE_ENV) or CONSOLE_JOB_URL
    return template.replace("{project}", project).replace("{job}", job_id)


def _say(progress: Progress, message: str) -> None:
    report(Status(kind="task", message=message), progress)
