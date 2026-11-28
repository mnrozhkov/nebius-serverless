"""task.dry_run: the first attempt's request, with nothing created."""

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fakes import FakeTransport
from test_task import (
    BUCKET,
    IMAGE,
    FakeBackend,
    RunningTransport,
    double,
)

import nebius_serverless as ns
from nebius_serverless.errors import Error
from nebius_serverless.images.image import Image
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import runtime as runner_module
from nebius_serverless.tasks import storage as storage_module
from nebius_serverless.tasks import submit as submit_module
from nebius_serverless.tasks.storage import Bucket

STAMP = "20261124-153922"


class StrictBackend(FakeBackend):
    """A bucket that refuses to be created or written."""

    def __init__(self, root: Path, *, missing: bool = False) -> None:
        super().__init__(root)
        self.missing = missing
        self.lookups: list[bool] = []

    def ensure_bucket(
        self, project: str, chosen: str | None = None, **kwargs: object
    ) -> tuple[Bucket, bool]:
        find_only = bool(kwargs.get("find_only"))
        self.lookups.append(find_only)
        if not find_only:
            raise AssertionError("a dry run must not create the bucket")
        if self.missing:
            raise Error("no such bucket", status_code="NOT_FOUND")
        return super().ensure_bucket(project, chosen)

    def put(self, bucket: Bucket, key: str, data: bytes) -> None:
        raise AssertionError(f"a dry run must not write {key}")


class StrictTransport(FakeTransport):
    """Accepts dry runs only."""

    def create(self, body: object, idempotency_key: str = "") -> object:  # type: ignore[override]
        raise AssertionError("a dry run must not create a job")


@pytest.fixture(autouse=True)
def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ns.configure(project="project-1", region="eu-north1")
    monkeypatch.setattr(runner_module, "MOUNT", str(tmp_path / "bucket"))
    monkeypatch.setattr(runner_module, "LIBS_DIR", str(tmp_path / "libs"))
    monkeypatch.setattr(run_module, "RESULT_PAUSE", 0.0)
    monkeypatch.setattr(
        submit_module,
        "_now",
        lambda: datetime(2026, 11, 24, 15, 39, 22, tzinfo=timezone.utc),
    )
    submit_module._stamps.clear()
    yield
    ns.configure()


@pytest.fixture
def strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StrictBackend:
    fake = StrictBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: fake)
    return fake


@pytest.fixture
def no_create(monkeypatch: pytest.MonkeyPatch) -> StrictTransport:
    fake = StrictTransport()
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)
    return fake


@pytest.fixture
def no_build(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Image lookups; a real build fails the test."""
    looked: list[bool] = []

    def build(self: Image, progress: object, **kwargs: object) -> object:
        if not kwargs.get("dry_run"):
            raise AssertionError("a dry run must not build the image")
        looked.append(True)
        return {"image": f"cr.test/r/image:{self.tag}", "reuse": False}

    monkeypatch.setattr(Image, "_build", build)
    return looked


def test_a_function_dry_run_returns_the_request(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    plan = ns.Task(double, image=IMAGE, timeout="10m").dry_run(4, times=5)
    assert set(plan) == {
        "job",
        "task",
        "image",
        "libs",
        "payload_bytes",
        "key",
    }
    job = plan["job"]
    assert job["image"] == IMAGE
    assert job["command"] == ["python3", "/ns-task/runner.py"]
    assert job["name"] == f"double-{STAMP}"
    assert job["volumes"] == [f"s3://ns-workspace-1:{runner_module.MOUNT}:rw"]
    assert sorted(job["env"]) == ["NS_TASK_ATTEMPT", "NS_TASK_RUN"]
    assert "server" not in job
    assert plan["task"] == {
        "name": "double",
        "run_id": f"tasks/double/{STAMP}",
        "bucket": "ns-workspace-1",
    }
    assert plan["image"] == {"ref": IMAGE, "status": "ready"}
    assert plan["libs"] is None
    assert plan["payload_bytes"] > 0
    assert plan["key"] is None
    # Offline: no bucket lookup, nothing written, no job.
    assert strict.lookups == []
    assert no_create.dry_runs == []


def test_a_script_dry_run_returns_the_request(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    hello = ns.Task(
        name="hello",
        image=IMAGE,
        inputs=["who"],
        command='outputs[greeting]="hello ${inputs[who]}"',
    )
    plan = hello.dry_run(who="world")
    assert plan["job"]["command"] == ["bash", "/ns-task/run.sh"]
    assert plan["task"]["run_id"] == f"tasks/hello/{STAMP}"
    assert plan["payload_bytes"] == len(b'{"inputs": {"who": "world"}}')


def test_a_server_dry_run_sends_one_request_and_creates_nothing(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    plan = ns.Task(double, image=IMAGE).dry_run(1, server=True)
    assert plan["job"]["server"] == {"accepted": True, "request_id": None}
    assert len(no_create.dry_runs) == 1
    assert no_create.bodies == []
    spec = no_create.dry_runs[0]["spec"]
    assert isinstance(spec, dict)
    # The bucket was looked up, never created, and mounted by its id.
    assert strict.lookups == [True]
    assert spec["volumes"][0]["source"] == BUCKET.id


def test_the_dry_run_request_is_the_one_submit_sends(
    backend_and_transport: tuple[FakeBackend, RunningTransport],
) -> None:
    _backend, transport = backend_and_transport
    task = ns.Task(double, image=IMAGE, gpu="h100", env={"MY_VAR": "1"})
    plan = task.dry_run(3, server=True)
    run = task.submit(3)
    assert run.id == plan["task"]["run_id"]
    assert len(transport.dry_runs) == 1 and len(transport.bodies) == 1
    planned, sent = transport.dry_runs[0], transport.bodies[0]
    # The same body, the generated name included: the time is fixed here.
    assert planned == sent


def test_a_dry_run_does_not_take_the_next_run_name(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    task = ns.Task(double, image=IMAGE)
    first = task.dry_run(1)["task"]["run_id"]
    assert task.dry_run(1)["task"]["run_id"] == first


def test_an_unbuilt_image_gives_placeholders_and_skips_the_server_check(
    strict: StrictBackend,
    no_create: StrictTransport,
    no_build: list[bool],
) -> None:
    image = ns.Image(dockerfile_string="FROM python:3.12-slim\n")
    task = ns.Task(double, image=image)
    offline = task.dry_run(1)
    assert offline["image"]["status"] == "not checked"
    assert offline["job"]["image"] == f"not-built/image:{image.tag}"
    assert no_build == []

    plan = task.dry_run(1, server=True)
    assert plan["image"]["status"] == "not built"
    assert plan["image"]["ref"] is None
    assert "not built" in plan["job"]["server"]["skipped"]
    assert no_build == [True]
    assert no_create.dry_runs == []


def test_an_image_in_the_registry_is_checked_by_the_server(
    strict: StrictBackend,
    no_create: StrictTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def found(self: Image, progress: object, **kwargs: object) -> object:
        assert kwargs.get("dry_run")
        return {"image": f"cr.test/r/image:{self.tag}", "reuse": True}

    monkeypatch.setattr(Image, "_build", found)
    image = ns.Image(dockerfile_string="FROM python:3.12-slim\n")
    plan = ns.Task(double, image=image).dry_run(1, server=True)
    assert plan["image"]["status"] == "ready"
    assert plan["job"]["image"] == f"cr.test/r/image:{image.tag}"
    assert plan["job"]["server"]["accepted"] is True


def test_a_missing_project_bucket_skips_the_server_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_create: StrictTransport,
) -> None:
    fake = StrictBackend(tmp_path / "bucket", missing=True)
    monkeypatch.setattr(storage_module, "backend", lambda profile: fake)
    plan = ns.Task(double, image=IMAGE).dry_run(1, server=True)
    assert "ns-workspace-1 does not exist yet" in plan["job"]["server"][
        "skipped"
    ]
    assert no_create.dry_runs == []


def test_a_missing_chosen_bucket_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_create: StrictTransport,
) -> None:
    fake = StrictBackend(tmp_path / "bucket", missing=True)
    monkeypatch.setattr(storage_module, "backend", lambda profile: fake)
    with pytest.raises(Error, match="no such bucket"):
        ns.Task(double, image=IMAGE, bucket="mine").dry_run(1, server=True)


def test_local_libs_are_packed_and_not_uploaded(
    strict: StrictBackend,
    no_create: StrictTransport,
    package: Path,
) -> None:
    from demo_pkg.mathx import triple

    task = ns.Task(triple, image=IMAGE, local_libs=["demo_pkg"])
    offline = task.dry_run(2)
    assert offline["libs"]["status"] == "not checked"
    assert offline["libs"]["modules"] == ["demo_pkg"]
    assert offline["libs"]["key"].startswith("libs/")
    online = task.dry_run(2, server=True)
    assert online["libs"]["status"] == "not uploaded"
    assert online["libs"]["key"] == offline["libs"]["key"]
    # The request carries only the key, so the server still checks it.
    assert online["job"]["server"]["accepted"] is True


def test_a_missing_argument_fails_before_anything_is_planned(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    with pytest.raises(ns.ValidationError, match="missing a required"):
        ns.Task(double, image=IMAGE).dry_run(server=True)
    assert strict.lookups == []
    assert no_create.dry_runs == []


def test_a_run_argument_shows_as_a_placeholder(
    backend_and_transport: tuple[FakeBackend, RunningTransport],
) -> None:
    first = ns.Task(double, image=IMAGE).submit(2)
    first.result()
    again = ns.Task(double, image=IMAGE, name="again")
    plan = again.dry_run(first)
    shown = again.dry_run(f"<result of run {first.id}>")
    assert plan["payload_bytes"] == shown["payload_bytes"]
    assert plan["job"]["name"] == f"again-{STAMP}"


def test_a_parameter_named_server_cannot_be_dry_run(
    strict: StrictBackend, no_create: StrictTransport
) -> None:
    def serve(server):
        return server

    def serve_default(server="a"):
        return server

    with pytest.raises(ns.ValidationError, match="dry_run's own option"):
        ns.Task(serve, image=IMAGE).dry_run()
    plan = ns.Task(serve_default, image=IMAGE).dry_run(server=False)
    assert plan["task"]["name"] == "serve-default"


@pytest.fixture
def backend_and_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeBackend, RunningTransport]:
    backend = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: backend)
    transport = RunningTransport(tmp_path / "containers")
    monkeypatch.setattr(submit_module, "job_transport", lambda: transport)
    return backend, transport


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    import importlib
    import sys

    root = tmp_path / "src" / "demo_pkg"
    root.mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "mathx.py").write_text("def triple(x):\n    return 3 * x\n")
    monkeypatch.syspath_prepend(str(root.parent))
    importlib.invalidate_caches()
    yield root
    for name in [key for key in sys.modules if key.startswith("demo_pkg")]:
        del sys.modules[name]
