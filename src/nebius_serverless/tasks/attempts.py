"""A run's attempts: its first job, then one more after each preemption
or each time Nebius had no capacity for it.

There is no limit on the number of these attempts. The task's ``timeout``
bounds the run instead, all attempts together: each attempt's job gets
the time left until the run's deadline, and no attempt starts with less
than ``MIN_ATTEMPT_SECONDS`` left.

A job that ended in ``ERROR`` before it started, with no code, ran
nothing either, so it is tried again too. Nebius does not say why it
ended, and the cause may be permanent, so this happens at most
``NOT_STARTED_RETRIES`` times in a run. A job that ended for any other
reason, or a function that raised, is never retried.

The attempts live in the process that submitted the run.
"""

import math
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core import poll
from ..core.poll import state_of
from ..jobs.job import Job
from ..ui.output import Progress

# The shortest job timeout Nebius takes: an attempt starts only with at
# least this much of the run's time left.
MIN_ATTEMPT_SECONDS = 300

# Seconds to wait before an attempt after Nebius had no capacity. Nebius
# has already tried to place the job for a while by then.
CAPACITY_PAUSE = 60.0

# How many times a run is tried again after a job that ended in ERROR
# before it started, with no code.
NOT_STARTED_RETRIES = 4

# state_details.code of a preempted job, and of a job Nebius could not
# schedule: it retried provisioning for a while, then gave up before
# the job started.
PREEMPTED_CODE = "Preempted"
NOT_ENOUGH_RESOURCES_CODE = "NotEnoughResources"

# How much of a failed attempt's state_details.message is kept.
MESSAGE_MAX = 500

# Creates one attempt's job: (attempt number, job name, job timeout in
# seconds, progress) -> the created job.
MakeJob = Callable[[int, str, int, Progress], Job]


def end_reason(state: object, code: object) -> str | None:
    """``"preempted"`` or ``"no-capacity"`` when a job that ended in
    ``state`` with ``state_details.code`` ``code`` can be fixed by
    another attempt, else ``None``. The one place that decides it.

    Nebius ends such a job in ``ERROR`` or ``FAILED``, with code
    ``Preempted`` (the machine was taken back) or ``NotEnoughResources``
    (no machine was found).
    """
    if state not in ("ERROR", "FAILED"):
        return None
    code = str(code or "").lower()
    if code == PREEMPTED_CODE.lower():
        return "preempted"
    if code == NOT_ENOUGH_RESOURCES_CODE.lower():
        return "no-capacity"
    return None


def retry_reason(record: dict[str, object]) -> str | None:
    """``end_reason`` of a job record, or ``"not-started"`` for a job
    that Nebius ended in ``ERROR`` before it started, with no code: it
    ran nothing, so another attempt is safe."""
    state = state_of(record)
    code = _details(record).get("code")
    reason = end_reason(state, code)
    if reason is None and state == "ERROR" and not code:
        status = record.get("status")
        started = (
            status.get("started_at") if isinstance(status, dict) else None
        )
        if not started:
            return "not-started"
    return reason


class Attempts:
    """The attempts of one run, oldest first, and its deadline."""

    def __init__(
        self,
        make_job: MakeJob,
        *,
        name: str,
        timeout: int,
        image: str = "",
        options: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._make_job = make_job
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.name = name
        self.timeout = timeout
        # What every attempt asks for, to show.
        self.image = image
        self.options = dict(options or {})
        # The bucket paths every attempt's job gets as env vars.
        self.env = dict(env or {})
        # Monotonic, so a clock change does not move it; and in UTC, to
        # show.
        self.deadline = poll.monotonic() + timeout
        self.deadline_at = self._now() + timedelta(seconds=timeout)
        self.items: list[dict[str, Any]] = []
        self._listeners: list[Callable[[], None]] = []

    @property
    def latest(self) -> int:
        """The latest attempt's number, from 1."""
        return len(self.items)

    def first(self, progress: Progress) -> Job:
        """Create the first attempt, with the whole timeout."""
        return self._create(progress, "first", self.timeout)

    def next(self, reason: str, progress: Progress) -> Job:
        """Create the next attempt, with the time left."""
        left = math.ceil(self.time_left())
        timeout = max(MIN_ATTEMPT_SECONDS, min(self.timeout, left))
        return self._create(progress, reason, timeout)

    def time_left(self) -> float:
        """Seconds until the run's deadline; negative after it."""
        return self.deadline - poll.monotonic()

    def gives_up(self, reason: str) -> bool:
        """Whether ``reason`` has used up its retries. Only
        ``"not-started"`` has a limit."""
        used = sum(item["reason"] == reason for item in self.items)
        return reason == "not-started" and used >= NOT_STARTED_RETRIES

    def may_retry(self) -> bool:
        """Whether enough of the run's time is left for an attempt."""
        return self.time_left() >= MIN_ATTEMPT_SECONDS

    def ended(self, record: dict[str, object]) -> None:
        """Keep how the latest attempt ended: its state, why it failed,
        and the machine it got."""
        item = self.items[-1]
        status = record.get("status")
        status = status if isinstance(status, dict) else {}
        item["state"] = status.get("state")
        details = _details(record)
        if details.get("code"):
            item["code"] = details["code"]
        message = details.get("message")
        if isinstance(message, str) and message.strip():
            item["message"] = " ".join(message.split())[:MESSAGE_MAX]
        for field in ("started_at", "finished_at"):
            if status.get(field):
                item[field] = status[field]
        spec = record.get("spec")
        if isinstance(spec, dict):
            for field in ("platform", "preset"):
                if isinstance(spec.get(field), str) and spec[field]:
                    item[field] = spec[field]
        self._changed()

    def watch(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` each time an attempt is created or ends.

        It runs in the thread that waits on the run. What it raises is
        ignored.
        """
        self._listeners.append(listener)

    def _create(self, progress: Progress, reason: str, timeout: int) -> Job:
        attempt = self.latest + 1
        name = self.name if attempt == 1 else f"{self.name}-r{attempt}"
        job = self._make_job(attempt, name, timeout, progress)
        self.items.append(
            {
                "n": attempt,
                "job_id": job.id,
                "name": name,
                "reason": reason,
                "created_at": self._now().isoformat(timespec="seconds"),
                "timeout": timeout,
                "state": None,
            }
        )
        self._changed()
        return job

    def _changed(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                pass


def _details(record: dict[str, object]) -> dict[str, Any]:
    status = record.get("status")
    details = status.get("state_details") if isinstance(status, dict) else None
    return details if isinstance(details, dict) else {}
