"""Create a run's jobs: the first attempt, then one per preemption or
per time Nebius had no capacity to schedule the job.

Every attempt is built from the run's record (``record.py``): the task's
definition, the run's folder, and its ``payload.json``. So a process that
reattached to a run with ``ns.tasks.get`` creates the next attempt the
same way as the process that started it, without the caller's code.
"""

import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.profile import resolve_location
from ..core.recipe import resolved_pricing
from ..core.transport import Transport
from ..jobs.job import Job, preempted, resubmit_budget
from ..jobs.spec import JobSpec
from ..ui.output import Progress
from . import record, runtime, submit
from .storage import Bucket, SdkTaskBackend, bucket_env

if TYPE_CHECKING:
    from .task import Task

# Set in each task job to its run id, so the run can be found from the
# job id.
RUN_ENV = "NS_TASK_RUN"

# How much of a failed attempt's state_details.message the record keeps.
MESSAGE_MAX = 500

# The namespace of each attempt's idempotency key (uuid5).
ATTEMPT_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL, "https://github.com/mnrozhkov/nebius-serverless/attempt"
)


class Attempts:
    """The jobs of one run, and its record in the bucket."""

    def __init__(
        self,
        *,
        task: "Task",
        run: dict[str, Any],
        backend: SdkTaskBackend,
        bucket: Bucket,
        payload: bytes | None,
        region: str | None = None,
    ) -> None:
        self.task = task
        self.run = run
        self.backend = backend
        self.bucket = bucket
        self.payload = payload
        self._region = region
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []
        options = run["definition"]["options"]
        self.budget = resubmit_budget(
            resolved_pricing(
                options.get("pricing"),
                options.get("gpu"),
                options.get("cpu"),
                options.get("platform"),
            ),
            int(options.get("restart_attempts", 0)),
            options.get("preemption_retries"),
        )
        self.capacity_budget = int(options.get("capacity_retries") or 0)

    @property
    def run_id(self) -> str:
        return str(self.run["id"])

    def first(self, name: str, progress: Progress) -> Job:
        """Create the first attempt. ``wait()`` on it resubmits."""
        return self._create(name, progress, reason="first", again=True)

    def resubmit(
        self,
        name: str,
        _key: str,
        progress: Progress,
        ended: dict[str, object] | None = None,
    ) -> tuple[str, str | None]:
        """Create the next attempt after a preemption, or after Nebius
        could not schedule the job. ``Job.wait`` calls it, up to
        ``budget`` and ``capacity_budget`` times, with the record the
        job ended with."""
        reason = "preempted"
        if ended is not None:
            self.ended(ended, write=False)
            if not preempted(ended):
                reason = "no-capacity"
        job = self._create(name, progress, reason=reason, again=False)
        assert job.id is not None
        return job.id, job.status

    @property
    def refusals(self) -> int:
        """Attempts created because the one before had no capacity."""
        attempts = self.run["attempts"]
        return sum(1 for item in attempts if item["reason"] == "no-capacity")

    @property
    def latest(self) -> int:
        """The latest attempt's number, from 1."""
        return len(self.run["attempts"])

    def watch(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` each time an attempt is created or ends.

        It runs in the thread that waits on the run. What it raises is
        ignored.
        """
        self._listeners.append(listener)

    def _changed(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                pass

    def ended(self, job: dict[str, object], *, write: bool = True) -> None:
        """Keep the state, times, failure cause and machine of the
        attempt whose job this is."""
        metadata = job.get("metadata")
        job_id = metadata.get("id") if isinstance(metadata, dict) else None
        status = job.get("status")
        status = status if isinstance(status, dict) else {}
        for item in self.run["attempts"]:
            if job_id is not None and item["job_id"] != job_id:
                continue
            item["state"] = status.get("state")
            details = status.get("state_details")
            details = details if isinstance(details, dict) else {}
            if details.get("code"):
                item["code"] = details["code"]
            message = details.get("message")
            if isinstance(message, str) and message.strip():
                item["message"] = " ".join(message.split())[:MESSAGE_MAX]
            for field in ("started_at", "finished_at"):
                if status.get(field):
                    item[field] = status[field]
            spec = job.get("spec")
            if isinstance(spec, dict):
                for field in ("platform", "preset"):
                    if isinstance(spec.get(field), str) and spec[field]:
                        item[field] = spec[field]
            break
        if write:
            record.write(self.backend, self.bucket, self.run)
            self._changed()

    def attach(self, transport: Transport) -> Job:
        """A handle to the latest attempt's job, which can resubmit."""
        attempts = self.run["attempts"]
        latest = attempts[-1]
        can_resubmit = self.payload is not None
        return Job._attach(
            str(latest["job_id"]),
            name=str(latest["name"]),
            transport=transport,
            resubmit=self.resubmit if can_resubmit else None,
            budget=self.budget,
            capacity_budget=self.capacity_budget,
            attempts=[str(item["job_id"]) for item in attempts],
            refusals=self.refusals,
            base_name=str(attempts[0]["name"]),
        )

    def _create(
        self, name: str, progress: Progress, *, reason: str, again: bool
    ) -> Job:
        assert self.payload is not None
        attempt = self.latest + 1
        with self._lock, attempt_spec(
            self.task,
            self.run,
            self.bucket,
            self.payload,
            attempt=attempt,
            name=name,
        ) as spec:
            job = Job(spec)._create(
                region=self._region_id(),
                project=str(self.run["project"]),
                transport=submit.job_transport(),
                progress=progress,
                idempotency_key=attempt_key(self.bucket, self.run_id, attempt),
                resubmit=self.resubmit if again else None,
            )
            assert job.id is not None
            record.add_attempt(
                self.run, job_id=job.id, name=name, reason=reason
            )
            record.write(self.backend, self.bucket, self.run)
        self._changed()
        return job

    def _region_id(self) -> str:
        if self._region is None:
            options = self.run["definition"]["options"]
            _project, self._region = resolve_location(
                profile=options.get("profile"),
                project=str(self.run["project"]),
                region=None,
            )
        return self._region


def attempt_key(bucket: Bucket, run_id: str, attempt: int) -> str:
    """The idempotency key of one attempt's create.

    Derived from the run's folder and the attempt number, so a create
    sent again, by this process or by another one that started the
    same keyed run, gets the job the first one made.
    """
    where = f"{bucket.name}/{bucket.key(run_id)}#{attempt}"
    return str(uuid.uuid5(ATTEMPT_NAMESPACE, where))


@contextmanager
def attempt_spec(
    task: "Task",
    run: Mapping[str, Any],
    bucket: Bucket,
    payload: bytes,
    *,
    attempt: int,
    name: str,
) -> Iterator[JobSpec]:
    """The ``JobSpec`` of one attempt of a run, with its files on disk.

    ``submit``, ``dry_run`` and a preemption resubmit all build the
    request here, so they send the same job. The injected files exist
    until the block ends: create or dry-run the spec inside it.

    A bucket without an id (a dry run that did not look it up) is
    mounted by its name, as ``s3://<name>``.
    """
    definition = run["definition"]
    options = dict(definition["options"])
    source = bucket.id or f"s3://{bucket.name}"
    volumes = [
        f"{source}:{runtime.MOUNT}:rw",
        *(options.pop("volumes", None) or ()),
    ]
    run_id = str(run["id"])
    # The job can find its run and attempt, and tasks it starts use
    # this bucket. The library's variables go last, so they win.
    env = {
        **dict(options.pop("env", None) or {}),
        **bucket_env(bucket),
        RUN_ENV: run_id,
        runtime.ATTEMPT_ENV: str(attempt),
    }
    libs = definition.get("libs")
    command, files = task._attempt_files(
        payload,
        bucket.key(run_id),
        libs and bucket.key(libs),
        attempt,
    )
    with staged(files) as folder:
        yield JobSpec(
            command=command,
            image=str(definition["image"]),
            name=name,
            volumes=volumes,
            env=env,
            inject_files=[
                f"{folder / item}:{runtime.JOB_DIR}/{item}" for item in files
            ],
            **options,
        )


@contextmanager
def staged(files: Mapping[str, bytes]) -> Iterator[Path]:
    """The generated files on disk until the create has read them."""
    with tempfile.TemporaryDirectory(prefix="ns-task-") as folder:
        root = Path(folder)
        for name, content in files.items():
            (root / name).write_bytes(content)
        yield root
