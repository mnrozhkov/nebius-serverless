"""What a Prefect task run shows about its Nebius job.

Each task run gets three Markdown artifacts: ``nebius-job`` and
``inputs`` when the job has started, and ``outputs`` when it has ended.
``nebius-job`` first lists what every attempt asks for (the image, the
machine, pricing, timeout, disk, where the files are), then a table with
one row per attempt: its number, when it was made (UTC), its state
(provisioning, completed,
preempted, no capacity, failed, ...) and its job's name, linked to the
job in the console. It is rewritten in place each time an
attempt is created or ends. The same goes to the task run's log.

The link is ``NS_CONSOLE_JOB_URL`` when it is set (the console address
of a job, with ``{project}`` and ``{job}`` in it), else the Nebius
console's job page.
"""

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from ...tasks.driver import TaskRun, console_url, job_settings, watch_attempts

# The names of the artifacts a Prefect task run gets.
JOB_ARTIFACT = "nebius-job"


INPUTS_ARTIFACT = "inputs"


OUTPUTS_ARTIFACT = "outputs"


# How much of one input or output value is shown in Prefect.
_SHOWN_MAX = 500

# A job's page in the console, when NS_CONSOLE_JOB_URL is not set.
CONSOLE_JOB_URL = "https://console.nebius.com/{project}/serverless/job/{job}"

# How much of a failure cause the log shows.
_CAUSE_MAX = 300

# Job states that end an attempt without a failure, and with one.
_DONE = frozenset({"COMPLETED"})
_FAILED = frozenset({"FAILED", "ERROR", "CANCELLED"})


def _shown(value: object) -> str:
    """One value as inline code for Markdown, cut when it is long.

    A string is shown as it is; any other value as JSON.
    """
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, default=str)
        except (TypeError, ValueError):
            text = repr(value)
    text = " ".join(text.split())
    if len(text) > _SHOWN_MAX:
        text = text[:_SHOWN_MAX] + " ... (cut)"
    if text == "":
        return "(empty)"
    fence = "``" if "`" in text else "`"
    pad = " " if "`" in text else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def values_markdown(title: str, value: object) -> str:
    """Inputs or outputs as a Markdown list, one line per name.

    A dict gives one line per key. Any other value gives one line.
    """
    if isinstance(value, dict):
        lines = [f"- {key}: {_shown(item)}" for key, item in value.items()]
        if not lines:
            lines = ["- (none)"]
    else:
        lines = [f"- Value: {_shown(value)}"]
    return "\n".join([f"### {title}", "", *lines])


def _attempts(run: TaskRun) -> list[dict[str, Any]]:
    """The run's attempts, or its one job for a run without a record."""
    attempts = run.attempts
    if attempts:
        return attempts
    return [
        {
            "n": 1,
            "job_id": run.job.id,
            "name": run.job.name,
            "state": run.job.status,
            "reason": "first",
        }
    ]


def cause(attempt: Mapping[str, Any]) -> str:
    """Why an attempt failed, from Nebius: ``code: message``, cut when
    long. Empty while it runs and after it completed."""
    if attempt.get("state") in _DONE:
        return ""
    parts = [
        str(attempt[field])
        for field in ("code", "message")
        if attempt.get(field)
    ]
    text = " ".join(": ".join(parts).split())
    if len(text) > _CAUSE_MAX:
        text = text[:_CAUSE_MAX] + " ... (cut)"
    return text


def state(attempt: Mapping[str, Any]) -> str:
    """An attempt's state in a word or two: the job's state in lower
    case (``provisioning``, ``running``, ``completed``, ...), with
    ``preempted`` and ``no capacity`` for those codes (the job ends
    ``ERROR`` or ``FAILED`` with them), and
    ``running`` when the record has no state yet."""
    raw = attempt.get("state")
    if not raw:
        return "running"
    code = str(attempt.get("code") or "").lower()
    if raw in ("ERROR", "FAILED") and code == "preempted":
        return "preempted"
    if raw in ("ERROR", "FAILED") and code == "notenoughresources":
        return "no capacity"
    return str(raw).lower().replace("_", " ")


def _created(attempt: Mapping[str, Any]) -> str:
    """When an attempt was made, as ``YYYY-MM-DD HH:MM:SS`` in UTC."""
    text = attempt.get("created_at")
    if not text:
        return ""
    try:
        when = datetime.fromisoformat(str(text))
    except ValueError:
        return str(text)
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _job_url(project: str, job_id: str) -> str:
    return console_url(project, job_id) or CONSOLE_JOB_URL.replace(
        "{project}", project
    ).replace("{job}", job_id)


def job_markdown(run: TaskRun) -> str:
    """A run's Nebius job, for the Prefect artifact ``nebius-job``.

    What every attempt asks for, then a table with one row per attempt:
    its number, state and job name, linked to the job in the console.
    """
    attempts = _attempts(run)
    lines = [f"### Nebius job of `{run.task}`", ""]
    for label, value in job_settings(run).items():
        shown = f"`{value}`" if label == "Image" else value
        lines.append(f"- {label}: {shown}")
    given = [a for a in attempts if a.get("platform")]
    if given:
        latest = given[-1]
        machine = f"{latest['platform']} / {latest.get('preset') or '?'}"
        lines.append(f"- Machine given: {machine}")
    lines.append(f"- Files: `{run.output_uri}`")
    lines += [
        "",
        "#### Attempts",
        "",
        "| # | Created (UTC) | State | Job |",
        "| --- | --- | --- | --- |",
    ]
    for item in attempts:
        job_id = item.get("job_id")
        text = item.get("name") or job_id
        job = f"[{text}]({_job_url(run.project, job_id)})" if job_id else ""
        created = _created(item)
        lines.append(
            f"| {item.get('n')} | {created} | {state(item)} | {job} |"
        )
    return "\n".join(lines)


def _description(run: TaskRun) -> str:
    attempts = _attempts(run)
    latest = attempts[-1]
    text = f"Nebius job {latest.get('job_id')} of {run.task}"
    if len(attempts) > 1:
        text += f", attempt {latest.get('n')}"
    return text


def show_started(run: TaskRun) -> None:
    """Show a run's job and inputs in the Prefect task run.

    Writes the Markdown artifacts ``nebius-job`` and ``inputs``, and
    the same to the log. Each later attempt, and each attempt's end,
    rewrites ``nebius-job`` and is logged. Does nothing outside a
    Prefect run, and never fails the task.
    """
    try:
        from prefect import (  # type: ignore[import-not-found]
            get_run_logger,
        )
        from prefect.artifacts import (  # type: ignore[import-not-found]
            create_markdown_artifact,
        )

        logger = get_run_logger()
        url = console_url(run.project, run.job.id)
        where = f" {url}" if url else ""
        logger.info("Nebius job %s%s", run.job.id, where)
        logger.info("Inputs: %s", json.dumps(run.inputs, default=str))
        artifact_id = create_markdown_artifact(
            markdown=job_markdown(run),
            key=JOB_ARTIFACT,
            description=_description(run),
        )
        create_markdown_artifact(
            markdown=values_markdown(f"Inputs of `{run.task}`", run.inputs),
            key=INPUTS_ARTIFACT,
            description=f"Inputs of {run.task}",
        )
        watch_attempts(run, _Follower(run, artifact_id, logger))
    except Exception:
        pass


class _Follower:
    """Rewrites ``nebius-job`` and logs each change to the attempts."""

    def __init__(self, run: TaskRun, artifact_id: Any, logger: Any) -> None:
        self.run = run
        self.artifact_id = artifact_id
        self.logger = logger
        # The attempts announced, and those whose failure was logged.
        self.announced = {item.get("n") for item in _attempts(run)}
        self.failed: set[object] = set()

    def __call__(self) -> None:
        self.log()
        self.update()

    def log(self) -> None:
        for item in _attempts(self.run):
            n, job_id = item.get("n"), item.get("job_id")
            if n not in self.announced:
                self.announced.add(n)
                url = console_url(self.run.project, job_id)
                self.logger.info(
                    "Nebius job %s, attempt %s (%s)%s",
                    job_id,
                    n,
                    item.get("reason"),
                    f" {url}" if url else "",
                )
            failure = cause(item)
            if item.get("state") in _FAILED and n not in self.failed:
                self.failed.add(n)
                self.logger.warning(
                    "Nebius job %s, attempt %s, ended %s: %s",
                    job_id,
                    n,
                    item.get("state"),
                    failure or "no cause given",
                )

    def update(self) -> None:
        from prefect.client.orchestration import (  # type: ignore[import-not-found]
            get_client,
        )
        from prefect.client.schemas.actions import (  # type: ignore[import-not-found]
            ArtifactUpdate,
        )

        with get_client(sync_client=True) as client:
            client.update_artifact(
                self.artifact_id,
                ArtifactUpdate(
                    data=job_markdown(self.run),
                    description=_description(self.run),
                ),
            )


def show_finished(run: TaskRun, value: object) -> None:
    """Show a run's outputs in the Prefect task run. Never fails.

    Writes the Markdown artifact ``outputs``, and the same to the log.
    """
    try:
        from prefect import (  # type: ignore[import-not-found]
            get_run_logger,
        )
        from prefect.artifacts import (  # type: ignore[import-not-found]
            create_markdown_artifact,
        )

        get_run_logger().info("Outputs: %s", json.dumps(value, default=str))
        create_markdown_artifact(
            markdown=values_markdown(f"Outputs of `{run.task}`", value),
            key=OUTPUTS_ARTIFACT,
            description=f"Outputs of {run.task}",
        )
    except Exception:
        pass
