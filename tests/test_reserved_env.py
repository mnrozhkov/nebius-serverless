"""Task env and secrets cannot name the variables the library sets."""

from collections.abc import Iterator

import pytest
from test_task import BUCKET, IMAGE, double

import nebius_serverless as ns
from nebius_serverless.tasks import attempts, runtime, storage
from nebius_serverless.tasks.attempts import attempt_spec
from nebius_serverless.tasks.task import Task


@pytest.fixture(autouse=True)
def _location() -> Iterator[None]:
    ns.configure(project="project-1", region="eu-north1")
    yield
    ns.configure()


def test_the_reserved_names_are_the_ones_the_library_sets() -> None:
    assert attempts.RUN_ENV in runtime.RESERVED_ENV
    assert storage.BUCKET_ENV in runtime.RESERVED_ENV
    assert storage.ROOT_ENV in runtime.RESERVED_ENV
    assert set(runtime.RESERVED_ENV) == {
        "NS_TASK_RUN",
        "NS_TASK_ATTEMPT",
        "NS_TASK_MOUNT",
        "NS_TASK_FOLDER",
        "NS_BUCKET",
        "NS_BUCKET_PREFIX",
        "NS_OUTPUT_DIR",
    }


@pytest.mark.parametrize("name", runtime.RESERVED_ENV)
def test_a_reserved_name_in_env_is_refused(name: str) -> None:
    with pytest.raises(ns.ValidationError, match=name) as info:
        ns.Task(double, image=IMAGE, env={name: "x"})
    assert "the library sets it" in str(info.value)


def test_a_reserved_name_in_secrets_is_refused_and_points_to_bucket() -> None:
    with pytest.raises(ns.ValidationError, match="NS_BUCKET") as info:
        ns.Task(double, image=IMAGE, secrets={"NS_BUCKET": "mbsec-1"})
    assert "bucket=" in str(info.value.recovery)
    with pytest.raises(ns.ValidationError, match="NS_TASK_RUN") as info:
        ns.Task(double, image=IMAGE, secrets={"NS_TASK_RUN": "mbsec-1"})
    assert "Remove NS_TASK_RUN from secrets" in str(info.value.recovery)


def test_clone_refuses_a_reserved_name_too() -> None:
    task = ns.Task(double, image=IMAGE)
    with pytest.raises(ns.ValidationError, match="NS_TASK_ATTEMPT"):
        task.clone(env={"NS_TASK_ATTEMPT": "1"})


def test_other_names_still_reach_the_job() -> None:
    task = ns.Task(double, image=IMAGE, env={"MY_VAR": "1", "NS_MINE": "2"})
    plan = task.dry_run(1)
    assert set(plan["job"]["env"]) >= {"MY_VAR", "NS_MINE", "NS_TASK_RUN"}


def test_the_library_variables_win_in_the_job() -> None:
    # A task from a record skips the constructor's checks: the second
    # guard is the merge order.
    task = Task._from_record(
        {
            "name": "double",
            "image": IMAGE,
            "options": {
                "timeout": "10m",
                "env": {"NS_TASK_RUN": "wrong", "NS_TASK_ATTEMPT": "9"},
            },
            "source": "def double(x):\n    return 2 * x\n",
            "qualname": "double",
        }
    )
    run = {
        "id": "tasks/double/1",
        "definition": {
            "image": IMAGE,
            "libs": None,
            "options": task._options,
        },
    }
    with attempt_spec(
        task, run, BUCKET, b"{}", attempt=2, name="double-1"
    ) as spec:
        assert spec.env["NS_TASK_RUN"] == "tasks/double/1"
        assert spec.env["NS_TASK_ATTEMPT"] == "2"


def test_plain_jobs_keep_their_env() -> None:
    spec = ns.JobSpec(
        command=["true"],
        image=IMAGE,
        timeout="10m",
        env={"NS_TASK_RUN": "mine", "NS_BUCKET": "mine"},
    )
    assert spec.env["NS_TASK_RUN"] == "mine"
