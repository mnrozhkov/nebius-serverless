"""Tasks as Prefect tasks, and a pipeline as a Prefect flow.

Used by ``PrefectFlow``: in this process with ``remote_job=False``, and
in the flow job, where ``run_in_job`` is the entrypoint.
"""

import inspect
from collections.abc import Callable, Mapping
from typing import Any

from ...errors import ValidationError
from ...tasks.driver import (
    Task,
    bind,
    forget_credentials,
    job_tasks,
    plain_name,
    start_run,
)
from .artifacts import show_finished, show_started

_OP = "PrefectFlow"
INSTALL = 'Install it: pip install "nebius-serverless[prefect]"'


def prefect_task(
    task: Task, *, folder: str | None = None, **options: Any
) -> Any:
    """Return ``task`` as a Prefect task.

    Calling the Prefect task in a flow runs the task's job and returns
    its result. A failure raises ``TaskFailed``, so Prefect marks the
    task run failed and its retries apply. Each retry is a new run with
    a new job. ``submit`` and ``map`` on the returned object are
    Prefect's own and run the jobs at the same time.

    Each task run gets the artifacts in ``artifacts``. ``folder`` is the
    flow run's folder in the bucket, ``flows/<flow>/<run>``. Each job's
    files then go under ``<folder>/<job name>``. ``options`` go to
    ``prefect.task``, for example ``retries=2``. The Prefect task is
    named after the task unless ``name`` is given.

    A call may pass ``name=`` as ``Task.submit`` takes it: the Prefect
    task run is then ``<name>``, and the run and its jobs
    ``<name>-<UTC time>``. Without it the task run keeps Prefect's name.
    """
    try:
        from prefect import task as make_task  # type: ignore[import-not-found]
    except ImportError:
        raise ValidationError(
            "A Prefect task needs the prefect package.",
            operation=_OP,
            recovery=INSTALL,
        ) from None

    def run(*args: Any, **kwargs: Any) -> Any:
        started = start_run(task, args, kwargs, folder=folder)
        show_started(started)
        try:
            value = started.result()
        except KeyboardInterrupt:
            started.cancel()
            raise
        show_finished(started, value)
        return value

    run.__name__ = run.__qualname__ = task.name
    run.__doc__ = task.__doc__
    setattr(run, "__signature__", _with_name(task.__signature__))
    options.setdefault("name", task.name)
    options.setdefault("task_run_name", _task_run_name(task))
    return make_task(**options)(run)


def _with_name(signature: inspect.Signature) -> inspect.Signature:
    """The task's signature with a keyword-only ``name`` (the run's name,
    as ``Task.submit`` takes it), so Prefect passes it through. A
    function's own ``name`` parameter is left as it is."""
    params = list(signature.parameters.values())
    if any(p.name == "name" for p in params):
        return signature
    extra = inspect.Parameter(
        "name", inspect.Parameter.KEYWORD_ONLY, default=None
    )
    last = len(params)
    if params and params[-1].kind is inspect.Parameter.VAR_KEYWORD:
        last -= 1
    return signature.replace(
        parameters=[*params[:last], extra, *params[last:]]
    )


def _task_run_name(task: Task) -> Callable[..., str]:
    """The Prefect task run's name: ``<name>`` for a call with
    ``name=``, else the name Prefect gave it."""
    own = "name" in task.__signature__.parameters

    def name(parameters: dict[str, Any]) -> str:
        given = None if own else parameters.get("name")
        if given is None:
            from prefect.runtime import (  # type: ignore[import-not-found]
                task_run,
            )

            return str(task_run.name or task.name)
        return plain_name(given)

    return name


def run_flow(program: Mapping[str, Any], tasks: Mapping[str, Task]) -> Any:
    """Run a pipeline as a Prefect flow, here or in the flow job.

    The tasks become Prefect tasks that keep their files in the run's
    folder. When the flow run was created at submit, this run becomes
    it.
    """
    from prefect import flow  # type: ignore[import-not-found]

    folder = program.get("folder")
    function = bind(
        program,
        {
            alias: prefect_task(item, folder=folder)
            for alias, item in tasks.items()
        },
    )
    run_title = str(program["run_title"])
    # A function, so that braces in the name are not read as a template.
    # Prefect renames a run it is given after it, so it is the same.
    wrapped = flow(
        name=program["title"], flow_run_name=lambda: run_title, log_prints=True
    )(function)
    run_id = program.get("flow_run_id")
    if not run_id:
        return wrapped(*program["args"], **program["kwargs"])

    from uuid import UUID

    from prefect.client.orchestration import (  # type: ignore[import-not-found]
        get_client,
    )
    from prefect.flow_engine import (  # type: ignore[import-not-found]
        run_flow as run_prefect_flow,
    )

    with get_client(sync_client=True) as client:
        flow_run = client.read_flow_run(UUID(str(run_id)))
    return run_prefect_flow(
        wrapped, flow_run=flow_run, parameters=program["parameters"]
    )


def run_in_job(program: dict[str, Any]) -> Any:
    """The flow job's entrypoint: the tasks come back from their records.

    When the flow ends, however it ends, the key file its credentials
    left is removed (``forget_credentials``).
    """
    try:
        return run_flow(program, job_tasks(program))
    finally:
        forget_credentials()
