"""The Prefect integration: PrefectFlow, Prefect tasks, artifacts."""

# The fixtures of test_task are imported and then named as arguments.
# ruff: noqa: F811

import dataclasses
import hashlib
import importlib
import inspect
import io
import json
import sys
import tarfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_task import (  # noqa: F401  (fixtures)
    BUCKET,
    IMAGE,
    STAMP,
    FakeBackend,
    RunningTransport,
    _setup,
    backend,
    double,
    package,
    transport,
    unpacks,
)

import nebius_serverless as ns
from nebius_serverless.core import account as account_module
from nebius_serverless.core import impersonation as impersonation_module
from nebius_serverless.core import session as session_module
from nebius_serverless.images.image import Image
from nebius_serverless.integrations.prefect import FlowRun, PrefectFlow
from nebius_serverless.integrations.prefect import (
    artifacts as artifacts_module,
)
from nebius_serverless.integrations.prefect import flow as flow_module
from nebius_serverless.integrations.prefect import login as login_module
from nebius_serverless.integrations.prefect.adapter import prefect_task
from nebius_serverless.tasks import driver as driver_module
from nebius_serverless.tasks import run as run_module
from nebius_serverless.tasks import runtime
from nebius_serverless.tasks import task as task_module
from nebius_serverless.tasks.submit import task_from_record, task_record

API = "https://prefect.test/api"
# The real check. The credentials fixture replaces it on the module.
CHECK_PREFECT = login_module.check_server
RATES = [0.1, 0.01]
NAME = "experiment"

double_task = ns.Task(double, image=ns.Image(IMAGE), timeout="10m")
hello = ns.Task(
    name="hello",
    image=ns.Image(IMAGE),
    inputs=["who"],
    command='outputs[greeting]="hello ${inputs[who]}"',
)


def pipeline(epochs=5):
    """Run the tasks."""
    runs = [double_task.submit(rate, times=epochs) for rate in RATES]
    greeting = hello(who=NAME)
    return {"runs": [run.result() for run in runs], "hi": greeting}


LOCAL_TOKEN = "hf_local_relay_77"
token_task = ns.Task(
    double,
    image=ns.Image(IMAGE),
    timeout="10m",
    secrets=[ns.Secret.from_value(LOCAL_TOKEN, env="HF_TOKEN")],
)


def token_pipeline():
    """A task with a local secret."""
    return token_task.submit(1).result()


def helper():
    return 1


def uses_a_helper():
    return helper() + len(inspect.signature(double).parameters)


@pytest.fixture
def credentials(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Record what would be kept in SecretStash. Nothing is written."""
    stored: list[dict[str, str]] = []

    def store(
        project: str,
        profile: object,
        values: dict[str, str],
        progress: object = None,
        names: object = None,
    ) -> dict[str, str]:
        stored.append(dict(values))
        return {key: f"mbsecver-e00test{len(stored)}" for key in values}

    monkeypatch.setattr(driver_module, "store_credentials", store)
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    monkeypatch.setattr(session_module, "get_sdk", lambda profile=None: 1)
    monkeypatch.setattr(
        account_module,
        "_account",
        lambda sdk: {"kind": "user", "id": "useraccount-test"},
    )
    # Signed in with ns.login(use_personal_token=True): a remote flow started
    # as a person carries the token, as an injected file.
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(), use_personal_token=True
        ),
    )
    monkeypatch.setattr(login_module, "find_login", lambda: "me:pw")
    monkeypatch.setattr(login_module, "check_server", lambda url, login: None)
    monkeypatch.setattr(login_module, "create_flow_run", lambda *args: None)
    monkeypatch.setattr(
        Image,
        "_build",
        lambda self, progress, **kwargs: f"cr.test/r/{self.name}:{self.tag}",
    )
    return stored


def _payload(backend: FakeBackend, key: str) -> dict[str, object]:
    data = backend.get(BUCKET, f"{key}/payload.json")
    assert data is not None
    loaded = json.loads(data)
    assert isinstance(loaded, dict)
    return loaded


def test_it_finds_the_tasks_and_constants_a_function_uses() -> None:
    flow = PrefectFlow(pipeline, flow_name="Pipe Line", api_url=API)
    assert sorted(flow._driver.tasks) == ["double_task", "hello"]
    assert flow._driver.constants == {"NAME": NAME, "RATES": RATES}
    assert flow.flow_name == "Pipe Line"
    assert flow.run_name == "Pipe Line"
    assert flow.name == "pipe-line"
    named = PrefectFlow(
        pipeline, flow_name="pipeline", run_name="lr sweep", api_url=API
    )
    assert named.run_name == "lr sweep"
    assert str(inspect.signature(flow)) == "(epochs=5)"
    assert flow.__doc__ == "Run the tasks."
    assert "def pipeline(epochs=5):" in flow._driver.source


def test_other_names_from_the_file_are_refused() -> None:
    with pytest.raises(ns.ValidationError) as caught:
        PrefectFlow(uses_a_helper, flow_name="f", api_url=API)
    assert "double, helper, inspect" in str(caught.value)
    with pytest.raises(ns.ValidationError, match="must be a Python function"):
        PrefectFlow(len, flow_name="f", api_url=API)


def test_it_needs_a_prefect_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PREFECT_API_URL", raising=False)
    with pytest.raises(ns.ValidationError, match="api_url"):
        PrefectFlow(pipeline, flow_name="f")
    monkeypatch.setenv("PREFECT_API_URL", API)
    assert PrefectFlow(pipeline, flow_name="f").api_url == API


def test_the_flow_name_is_required() -> None:
    with pytest.raises(TypeError, match="flow_name"):
        PrefectFlow(pipeline, api_url=API)  # type: ignore[call-arg]
    with pytest.raises(ns.ValidationError, match="flow_name"):
        PrefectFlow(pipeline, flow_name=" ", api_url=API)
    with pytest.raises(ns.ValidationError, match="run_name"):
        PrefectFlow(pipeline, flow_name="f", run_name="", api_url=API)


def test_the_image_has_a_default() -> None:
    flow = PrefectFlow(pipeline, flow_name="f", api_url=API)
    assert flow.image is PrefectFlow.default_image
    assert flow.image.name == "prefect-flow"
    assert "prefect==" in flow_module.DOCKERFILE
    custom = PrefectFlow(pipeline, flow_name="f", api_url=API, image=IMAGE)
    assert custom.image == IMAGE


def test_submit_sends_the_function_the_tasks_and_the_credentials(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
) -> None:
    transport.run = False
    flow = PrefectFlow(
        pipeline,
        flow_name="My Flow",
        run_name="LR Sweep",
        api_url=API,
        env={"A": "b"},
    )
    run = flow.submit(epochs=3)
    assert run.inputs == {"epochs": 3}
    assert run.name == STAMP

    # The login is kept in SecretStash; the token is never stored: it
    # goes to the job as an injected file.
    assert credentials == [{"PREFECT_API_AUTH_STRING": "me:pw"}]
    body = transport.bodies[0]
    spec = body["spec"]
    assert isinstance(spec, dict)
    # The job is named <launch time>-<run_name>, in its plain form.
    assert body["metadata"] == {
        "parent_id": "project-1",
        "name": f"{STAMP}-lr-sweep",
    }
    image = PrefectFlow.default_image
    assert spec["image"] == f"cr.test/r/prefect-flow:{image.tag}"
    variables = {item["name"]: item for item in spec["environment_variables"]}
    assert variables["A"]["value"] == "b"
    assert variables["PREFECT_API_URL"]["value"] == API
    assert variables["PREFECT_API_AUTH_STRING"]["mysterybox_secret"] == {
        "version_id": "mbsecver-e00test1"
    }
    assert "NEBIUS_IAM_TOKEN" not in variables
    assert "me:pw" not in json.dumps(spec, default=str)

    # The runner, a pointer and the token are injected. The pointer names
    # the payload in the bucket and carries its checksum.
    injected = {
        Path(item["container_path"]).name: item["content"]
        for item in spec["injected_files"]
    }
    assert sorted(injected) == [
        "NEBIUS_IAM_TOKEN",
        "pointer.json",
        "runner.py",
    ]
    assert injected["NEBIUS_IAM_TOKEN"] == b"tok"
    pointer = json.loads(injected["pointer.json"])
    # The run's folder is flows/<pipeline>/<run>, with the flow job's
    # own files under "flow". The job tells its tasks where that is.
    folder = f"flows/my-flow/{STAMP}-lr-sweep"
    key = f"{folder}/flow"
    assert variables["NS_TASK_FOLDER"]["value"] == folder
    # No per-run credentials version to delete at the end.
    assert "NS_CREDENTIALS_VERSION" not in variables
    assert run.output_uri == f"s3://{BUCKET.name}/{folder}/"
    assert pointer["run"] == key
    raw = backend.get(BUCKET, f"{key}/payload.json")
    assert raw is not None
    assert pointer["sha256"] == hashlib.sha256(raw).hexdigest()

    # The payload runs this package's flow function with the user's
    # function, its arguments, its constants and the task records.
    payload = _payload(backend, key)
    assert (
        payload["module"] == "nebius_serverless.integrations.prefect.adapter"
    )
    assert payload["qualname"] == "run_in_job"
    sent = payload["kwargs"]["program"]  # type: ignore[index]
    assert sent["title"] == "My Flow"
    assert sent["run_title"] == f"{STAMP}-LR Sweep"
    assert sent["function"] == "pipeline"
    assert sent["kwargs"] == {"epochs": 3}
    assert sent["constants"] == {"NAME": NAME, "RATES": RATES}
    assert sent["project"] == "project-1"
    assert sent["region"] == "eu-north1"
    record = sent["tasks"]["double_task"]
    assert record["name"] == "double"
    assert record["image"] == IMAGE
    assert record["source"].startswith("def double(x, times=2):")
    assert record["options"] == {"timeout": "10m"}
    assert sent["tasks"]["hello"]["command"].startswith("outputs[greeting]")
    assert sent["tasks"]["hello"]["inputs"] == ["who"]

    # This package travels with the flow job.
    libs = backend.get(BUCKET, str(payload["libs"]))
    assert libs is not None
    names = tarfile.open(fileobj=io.BytesIO(libs)).getnames()
    assert "nebius_serverless/integrations/prefect/flow.py" in names
    assert "nebius_serverless/tasks/task.py" in names
    assert "nebius_serverless/tasks/runtime/runner.py" in names
    assert not any(name.endswith(".pyc") for name in names)


def test_a_server_without_a_login_gets_only_the_token(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport.run = False
    monkeypatch.setattr(login_module, "find_login", lambda: None)
    flow = PrefectFlow(pipeline, flow_name="pipeline", api_url=API)
    flow.submit()
    assert credentials == []
    # Without run_name, the run is named after the flow.
    name = transport.bodies[0]["metadata"]["name"]  # type: ignore[index]
    assert name == f"{STAMP}-pipeline"


def test_bad_arguments_fail_before_anything_is_sent(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
) -> None:
    flow = PrefectFlow(pipeline, flow_name="f", api_url=API)
    with pytest.raises(ns.ValidationError, match="unexpected keyword"):
        flow.submit(steps=1)
    with pytest.raises(ns.ValidationError, match="JSON"):
        flow.submit(epochs=object())
    assert credentials == []
    assert transport.bodies == []


def test_a_task_from_its_record_runs_without_its_code(
    package: Path, backend: FakeBackend, transport: RunningTransport
) -> None:
    progress = task_module.Progress(quiet=True, logger_name="test")
    original = ns.Task(unpacks, image=ns.Image(IMAGE), local_libs=["demo_pkg"])
    record = json.loads(
        json.dumps(task_record(original, progress, backend, BUCKET, {}))
    )
    assert record["libs"].startswith("libs/")
    copy = task_from_record(record)
    assert copy.name == "unpacks"
    assert str(inspect.signature(copy)) == "(x)"
    assert copy(1) == original(1) == 2
    # The copy sent no library of its own.
    assert len([key for key in backend.puts if key.startswith("libs/")]) == 1

    triple = importlib.import_module("demo_pkg.mathx").triple
    by_name = ns.Task(triple, image=ns.Image(IMAGE), local_libs=["demo_pkg"])
    again = task_from_record(
        task_record(by_name, progress, backend, BUCKET, {})
    )
    assert again(4) == 12


def test_a_record_keeps_which_arguments_are_needed() -> None:
    progress = task_module.Progress(quiet=True, logger_name="test")
    fake = FakeBackend(Path("."))
    record = task_record(double_task, progress, fake, BUCKET, {})
    copy = task_from_record(record)
    assert str(inspect.signature(copy)) == "(x, times=Ellipsis)"
    with pytest.raises(ns.ValidationError, match="missing"):
        copy._bind((), {})


def test_a_changed_payload_is_refused(
    backend: FakeBackend,
    transport: RunningTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = backend.put

    def tampering(bucket: object, key: str, data: bytes) -> None:
        if key.endswith("payload.json"):
            data = data.replace(b'"args": [21]', b'"args": [22]')
        original(bucket, key, data)  # type: ignore[arg-type]

    monkeypatch.setattr(backend, "put", tampering)
    with pytest.raises(ns.TaskFailed, match="not what was submitted"):
        ns.Task(double, image=ns.Image(IMAGE))(21)


def test_the_login_is_found_in_the_environment_or_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "prefect.settings", None)
    monkeypatch.delenv("PREFECT_API_AUTH_STRING", raising=False)
    monkeypatch.setattr(login_module, "PREFECT_AUTH_FILE", tmp_path / "auth")
    assert login_module.find_login() is None
    (tmp_path / "auth").write_text("file-user:file-pw\n")
    assert login_module.find_login() == "file-user:file-pw"
    monkeypatch.setenv("PREFECT_API_AUTH_STRING", "env-user:env-pw")
    assert login_module.find_login() == "env-user:env-pw"


class _Reply:
    def __init__(self, body: object = "3.9.5") -> None:
        self.body = json.dumps(body).encode()

    def __enter__(self) -> "_Reply":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def test_a_refused_login_fails_before_anything_is_started(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    def refuse(request: urllib.request.Request, timeout: float) -> _Reply:
        seen.append(request.get_header("Authorization"))
        raise urllib.error.HTTPError(API, 401, "Unauthorized", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    check = CHECK_PREFECT
    with pytest.raises(ns.AccessError, match="asks for a login") as caught:
        check(API, None)
    assert "~/.config/prefect/auth" in str(caught.value.recovery)
    with pytest.raises(ns.AccessError, match="refused the login"):
        check(API, "me:wrong")
    assert seen == [None, "Basic bWU6d3Jvbmc="]

    # submit makes the check first: nothing is written or started.
    monkeypatch.setattr(login_module, "check_server", check)
    with pytest.raises(ns.AccessError, match="refused the login"):
        PrefectFlow(pipeline, flow_name="f", api_url=API).submit()
    assert credentials == []
    assert transport.bodies == []


def test_an_accepted_login_or_an_unreachable_server_is_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout: _Reply()
    )
    assert CHECK_PREFECT(API, "me:pw") == "3.9.5"

    def unreachable(request: object, timeout: float) -> _Reply:
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    assert CHECK_PREFECT(API, None) is None

    def missing(request: object, timeout: float) -> _Reply:
        raise urllib.error.HTTPError(API, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", missing)
    CHECK_PREFECT(API, None)


def test_a_function_with_the_flow_decorator_is_accepted() -> None:
    prefect = pytest.importorskip("prefect")

    @prefect.flow(name="Decorated Flow")
    def decorated(epochs=1):
        return double_task(epochs)

    flow = PrefectFlow(decorated, flow_name="Other Name", api_url=API)
    assert flow.flow_name == "Other Name"
    assert flow._driver.source.startswith("def decorated(epochs=1):")


def test_the_default_image_pins_the_prefect_it_checks() -> None:
    assert flow_module._pinned_version() == "3.9.5"
    assert "prefect==3.9.5" in flow_module.DOCKERFILE


def test_an_older_prefect_server_is_refused() -> None:
    check = login_module.check_versions
    check(API, "3.9.5", "3.9.5", "here")
    check(API, "3.10.0", "3.9.5", "here")
    # Unknown versions are not checked.
    check(API, None, "3.9.5", "here")
    check(API, "3.8.8", None, "here")
    check(API, "dev", "3.9.5", "here")
    with pytest.raises(ns.ValidationError) as caught:
        check(API, "3.8.8", "3.9.5", "in the flow job's image")
    assert "runs Prefect 3.8.8, older than the Prefect 3.9.5" in str(
        caught.value
    )
    assert "Upgrade the Prefect server to 3.9.5" in str(caught.value.recovery)


def test_submit_stops_when_the_server_is_older_than_the_image(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport.run = False
    monkeypatch.setattr(login_module, "check_server", lambda *args: "3.8.8")
    with pytest.raises(ns.ValidationError, match="older than"):
        PrefectFlow(pipeline, flow_name="f", api_url=API).submit()
    assert credentials == []
    assert transport.bodies == []
    # Another image's Prefect is not known, so it is not checked.
    PrefectFlow(pipeline, flow_name="f", api_url=API, image=IMAGE).submit()
    assert len(transport.bodies) == 1


def test_the_link_goes_to_the_prefect_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PREFECT_UI_URL", raising=False)
    link = login_module.ui_url
    assert (
        link("https://prefect.test/api", "r-1")
        == "https://prefect.test/runs/flow-run/r-1"
    )
    assert (
        link("https://prefect.test/api/", "r-1")
        == "https://prefect.test/runs/flow-run/r-1"
    )
    monkeypatch.setenv("PREFECT_UI_URL", "https://ui.test/")
    assert link(API, "r-1") == "https://ui.test/runs/flow-run/r-1"


def test_the_flow_run_is_created_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, object, str | None]] = []

    def answer(request: urllib.request.Request, timeout: float) -> _Reply:
        body = json.loads(request.data)  # type: ignore[arg-type]
        sent.append(
            (request.full_url, body, request.get_header("Authorization"))
        )
        if request.full_url.endswith("/flows/"):
            return _Reply({"id": "flow-1"})
        return _Reply({"id": "run-1"})

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    run_id = login_module.create_flow_run(
        API, "me:pw", "My Flow", "20261126-x-sweep", {"epochs": 3}
    )
    assert run_id == "run-1"
    auth = "Basic bWU6cHc="
    assert sent == [
        (f"{API}/flows/", {"name": "My Flow"}, auth),
        (
            f"{API}/flow_runs/",
            {
                "flow_id": "flow-1",
                "name": "20261126-x-sweep",
                "parameters": {"epochs": 3},
                "state": {"type": "PENDING", "name": "Pending"},
            },
            auth,
        ),
    ]

    def unreachable(request: object, timeout: float) -> _Reply:
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    assert login_module.create_flow_run(API, None, "f", "r", {}) is None


def test_submit_sends_the_flow_run_and_returns_its_link(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport.run = False
    monkeypatch.delenv("PREFECT_UI_URL", raising=False)
    created: list[tuple[object, ...]] = []

    def create(*args: object) -> str:
        created.append(args)
        return "run-1"

    monkeypatch.setattr(login_module, "create_flow_run", create)
    flow = PrefectFlow(pipeline, flow_name="My Flow", api_url=API)
    run = flow.submit(3)
    assert created == [
        (API, "me:pw", "My Flow", f"{STAMP}-My Flow", {"epochs": 3})
    ]
    assert run.flow_run_id == "run-1"
    assert run.flow_run_url == "https://prefect.test/runs/flow-run/run-1"
    folder = f"flows/my-flow/{STAMP}-my-flow"
    sent = _payload(backend, f"{folder}/flow")["kwargs"]["program"]  # type: ignore[index]
    assert sent["flow_run_id"] == "run-1"
    assert sent["parameters"] == {"epochs": 3}
    assert sent["args"] == [3]
    assert sent["folder"] == folder


def test_a_flow_job_that_does_not_start_crashes_its_flow_run(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(login_module, "create_flow_run", lambda *a: "run-1")
    crashed: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        login_module, "mark_crashed", lambda *args: crashed.append(args)
    )

    def refuse(*args: object, **kwargs: object) -> object:
        raise ns.CapacityError("no room")

    monkeypatch.setattr(transport, "create", refuse)
    with pytest.raises(ns.CapacityError):
        PrefectFlow(pipeline, flow_name="f", api_url=API).submit()
    assert len(crashed) == 1
    assert crashed[0][:3] == (API, "me:pw", "run-1")
    assert "did not start" in str(crashed[0][3])


def test_a_flow_here_needs_prefect_here(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "prefect", None)
    flow = PrefectFlow(pipeline, flow_name="f", api_url=API, remote_job=False)
    assert flow.remote_job is False
    for start in (flow.submit, flow):
        with pytest.raises(ns.ValidationError, match="needs the prefect") as e:
            start()
        assert (
            e.value.recovery
            == 'Install it: pip install "nebius-serverless[prefect]"'
        )
    assert transport.bodies == []


def doubled(epochs=2):
    """Double two numbers, one of them after the other."""
    first = double_task.submit(epochs)
    return {"first": first.result(), "second": double_task(epochs + 1)}


def test_a_flow_runs_here_as_the_flow_run_made_at_submit(
    backend: FakeBackend,
    transport: RunningTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("prefect")
    from prefect.client.orchestration import get_client
    from prefect.settings import PREFECT_API_URL
    from prefect.testing.utilities import prefect_test_harness

    monkeypatch.setattr(login_module, "find_login", lambda: None)
    monkeypatch.delenv("PREFECT_UI_URL", raising=False)
    with prefect_test_harness():
        api = PREFECT_API_URL.value()
        flow = PrefectFlow(
            doubled, flow_name="Here", api_url=api, remote_job=False
        )
        run = flow.submit(epochs=3)
        assert isinstance(run, FlowRun)
        assert run.job is None
        assert run.name == STAMP
        assert run.title == f"{STAMP}-Here"
        assert run.flow_run_id is not None
        assert run.flow_run_url == (
            api[: -len("/api")] + f"/runs/flow-run/{run.flow_run_id}"
        )
        assert run.result() == {"first": 6, "second": 8}
        # Called, it runs in this thread. Without a server to create the
        # run at submit, Prefect creates it when the flow starts.
        monkeypatch.setattr(
            login_module, "create_flow_run", lambda *args: None
        )
        assert flow(epochs=1) == {"first": 2, "second": 4}

        with get_client(sync_client=True) as client:
            runs = {str(item.id): item for item in client.read_flow_runs()}
        # One flow run each: the one made at submit was used, not a new
        # one.
        assert len(runs) == 2
        made = runs[run.flow_run_id]
        assert made.name == f"{STAMP}-Here"
        assert made.state is not None and made.state.is_completed()
        assert made.parameters == {"epochs": 3}

    # Each task's job keeps its files in its flow run's folder. The
    # second run was launched in the same second, so its name has -2.
    folder = f"flows/here/{STAMP}-here"
    assert run.output_uri == f"s3://{BUCKET.name}/{folder}/"
    payloads = [key for key in backend.puts if key.endswith("payload.json")]
    assert len(payloads) == 4
    for name in (f"{STAMP}-here", f"{STAMP}-2-here"):
        prefix = f"flows/here/{name}/double-"
        assert sum(key.startswith(prefix) for key in payloads) == 2


def test_a_prefect_task_keeps_the_name_signature_and_result(
    backend: FakeBackend, transport: RunningTransport
) -> None:
    pytest.importorskip("prefect")
    wrapped = prefect_task(
        ns.Task(double, name="Double It", image=ns.Image(IMAGE)), retries=2
    )
    assert wrapped.name == "double-it"
    assert wrapped.retries == 2
    assert str(inspect.signature(wrapped.fn)) == "(x, times=2, *, name=None)"
    assert wrapped.fn(21) == 42
    assert transport.bodies[0]["metadata"] == {
        "parent_id": "project-1",
        "name": f"double-it-{STAMP}",
    }


def test_the_job_settings_show_the_job_type_and_max_price(
    backend: FakeBackend,
    transport: RunningTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = ns.Task(
        double,
        image=ns.Image(IMAGE),
        gpu="h100",
        pricing="spot",
        spot_policy="pricingpolicy-a",
    ).submit(1)
    settings = driver_module.job_settings(run)
    assert settings["Job type"] == "spot"
    # The pricing policy that caps the price, with no billing lookup.
    assert settings["Max price"] == "pricingpolicy-a"
    assert settings["Machine"] == "gpu h100"
    assert settings["Retries"] == "until timeout"
    market = ns.Task(double, image=ns.Image(IMAGE), gpu="h100", pricing="spot")
    settings = driver_module.job_settings(market.submit(1))
    assert settings["Max price"] == "market"


def named(name, x):
    return f"{name}: {x}"


def test_submit_name_names_the_run_and_its_jobs(
    backend: FakeBackend, transport: RunningTransport
) -> None:
    task = ns.Task(double, image=ns.Image(IMAGE))
    run = task.submit(4, name="Shard 0")
    assert run.name == f"shard-0-{STAMP}"
    assert transport.bodies[0]["metadata"]["name"] == f"shard-0-{STAMP}"
    assert run.result() == 8
    # The same name again in the same second gets a counter.
    assert task.submit(1, name="shard-0").name == f"shard-0-{STAMP}-2"
    assert task(2, name="shard-1") == 4
    assert transport.bodies[2]["metadata"]["name"] == f"shard-1-{STAMP}"
    # A function with its own name parameter gets name= as its argument.
    assert ns.Task(named, image=ns.Image(IMAGE))(name="a", x=1) == "a: 1"
    assert transport.bodies[-1]["metadata"]["name"] == f"named-{STAMP}"


def test_a_prefect_task_run_is_named_after_its_run_name(
    backend: FakeBackend, transport: RunningTransport
) -> None:
    pytest.importorskip("prefect")
    from prefect import flow
    from prefect.client.orchestration import get_client
    from prefect.testing.utilities import prefect_test_harness

    doubled = prefect_task(ns.Task(double, image=ns.Image(IMAGE)))

    @flow
    def pipeline() -> list[int]:
        runs = [doubled.submit(i, name=f"shard{i}") for i in range(2)]
        return [r.result() for r in runs] + [doubled(5)]

    with prefect_test_harness():
        assert pipeline() == [0, 2, 10]
        with get_client(sync_client=True) as client:
            names = sorted(item.name for item in client.read_task_runs())
    unnamed = [n for n in names if not n.startswith("shard")]
    assert sorted(set(names) - set(unnamed)) == [
        "shard0",
        "shard1",
    ]
    # A call without name= keeps Prefect's name: <task>-<3 characters>.
    assert len(unnamed) == 1 and len(unnamed[0]) == len("double-") + 3
    jobs = sorted(body["metadata"]["name"] for body in transport.bodies)
    assert jobs == [
        f"double-{STAMP}",
        f"shard0-{STAMP}",
        f"shard1-{STAMP}",
    ]


def test_a_prefect_task_run_shows_its_job_and_inputs(
    backend: FakeBackend,
    transport: RunningTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = ns.Task(double, image=ns.Image(IMAGE)).submit(4, times=5)
    monkeypatch.delenv(run_module.CONSOLE_ENV, raising=False)
    shown = artifacts_module.job_markdown(run)
    assert shown.startswith("### Details of `double`\n")
    assert "- Machine: `cpu-d3 / 2vcpu-8gb`" in shown
    assert "- Job type: `on-demand`" in shown
    assert "- Max price" not in shown
    assert f"- Files: `{run.output_uri}`" in shown
    assert "#### Environment" in shown
    assert f"- `NS_TASK_MOUNT`: `{runtime.MOUNT}`" in shown
    assert f"- `NS_OUTPUT_DIR`: `{run.output_path}`" in shown
    assert "- `NS_TASK_ATTEMPT`: `1`" in shown
    assert shown.splitlines()[-5:] == [
        "#### Attempts",
        "",
        "| # | Created (UTC) | State | Job |",
        "| --- | --- | --- | --- |",
        f"| 1 | 2026-11-24 15:39:22 | provisioning | [double-{STAMP}](https://console.nebius.com/"
        "project-1/serverless/"
        "job/job-1) |",
    ]
    inputs = artifacts_module.values_markdown("Inputs of `double`", run.inputs)
    assert inputs == "### Inputs of `double`\n\n- x: `4`\n- times: `5`"
    # Without NS_CONSOLE_JOB_URL, the job's page in the Nebius console.
    assert run_module.console_url("project-1", "job-1") == (
        "https://console.nebius.com/project-1/serverless/job/job-1"
    )
    assert run_module.console_url("project-1", None) is None

    monkeypatch.setenv(
        run_module.CONSOLE_ENV, "https://console.test/{project}/jobs/{job}"
    )
    link = "https://console.test/project-1/jobs/job-1"
    assert run_module.console_url("project-1", "job-1") == link
    assert f"[double-{STAMP}]({link})" in artifacts_module.job_markdown(run)

    assert artifacts_module.JOB_ARTIFACT == "details"
    assert artifacts_module.INPUTS_ARTIFACT == "inputs"
    assert artifacts_module.OUTPUTS_ARTIFACT == "outputs"

    shown = artifacts_module.values_markdown
    outputs = shown(
        "Outputs",
        {
            "path": "/ns/tasks/a/files/model.pt",
            "loss": 0.25,
            "ok": True,
            "tags": ["a", "b"],
            "note": "",
            "code": "a `b` c",
        },
    )
    assert outputs.splitlines()[2:] == [
        "- path: `/ns/tasks/a/files/model.pt`",
        "- loss: `0.25`",
        "- ok: `true`",
        '- tags: `["a", "b"]`',
        "- note: (empty)",
        "- code: `` a `b` c ``",
    ]
    assert shown("Outputs", 9).endswith("- Value: `9`")
    assert shown("Inputs", {}).endswith("- (none)")
    assert shown("Outputs", list(range(2000))).endswith("... (cut)`")
    # Outside a Prefect run these do nothing and do not fail.
    artifacts_module.show_started(run)
    artifacts_module.show_finished(run, {"a": 1})


def test_prefect_tasks_need_prefect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "prefect", None)
    with pytest.raises(ns.ValidationError, match="needs the prefect"):
        prefect_task(ns.Task(double, image=ns.Image(IMAGE)))


def test_secrets_give_the_address_and_login_pinned_to_the_job(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_secret import FakeStash

    from nebius_serverless.secrets import stash as stash_module
    from nebius_serverless.secrets.stash import Entry

    fake = FakeStash()
    monkeypatch.setattr(stash_module, "stash", lambda profile: fake)
    _sid, version = fake.existing(
        "prefect",
        [
            Entry("PREFECT_API_URL", API),
            Entry("PREFECT_API_AUTH_STRING", "srv:pw"),
        ],
    )
    checked: list[tuple[str, object]] = []
    monkeypatch.setattr(
        login_module,
        "check_server",
        lambda url, found: checked.append((url, found)),
    )
    transport.run = False
    flow = PrefectFlow(
        pipeline,
        flow_name="f",
        secrets=[ns.Secret.existing(name="prefect")],
    )
    run = flow.submit(epochs=1)
    # The server is checked with the secret's address and login, not a
    # local one, and the login is not copied into an ns-flow-* secret.
    assert checked == [(API, "srv:pw")]
    assert credentials == []
    assert run.flow_run_url is None or run.flow_run_url.startswith(
        "https://prefect.test"
    )
    spec = transport.bodies[0]["spec"]
    assert isinstance(spec, dict)
    variables = {item["name"]: item for item in spec["environment_variables"]}
    for name in ("PREFECT_API_URL", "PREFECT_API_AUTH_STRING"):
        assert variables[name] == {
            "name": name,
            "mysterybox_secret": {"version_id": version},
        }
    assert "srv:pw" not in json.dumps(spec, default=str)
    # An address from a secret and from api_url at once is refused.
    twice = PrefectFlow(
        pipeline,
        flow_name="f",
        api_url=API,
        secrets=[ns.Secret.existing(name="prefect")],
    )
    with pytest.raises(ns.ValidationError, match="not both"):
        twice.submit(epochs=1)


def test_flow_secrets_are_a_list_of_existing_secrets() -> None:
    for wrong in (
        "prefect",
        ns.Secret.existing(name="prefect"),
        [ns.Secret.existing(name="aws", at="/root/.aws/credentials")],
    ):
        with pytest.raises(ns.ValidationError, match="list of ns.Secret"):
            PrefectFlow(pipeline, flow_name="f", secrets=wrong)


def _injected(body: dict) -> dict[str, bytes]:
    return {
        f["container_path"]: f["content"]
        for f in body["spec"]["injected_files"]
    }


def test_local_values_give_the_address_and_login_as_files(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[tuple[str, object]] = []
    monkeypatch.setattr(
        login_module,
        "check_server",
        lambda url, found: checked.append((url, found)),
    )
    transport.run = False
    flow = PrefectFlow(
        pipeline,
        flow_name="f",
        secrets=[
            ns.Secret.from_value(API, env="PREFECT_API_URL"),
            ns.Secret.from_value("srv:pw", env="PREFECT_API_AUTH_STRING"),
        ],
    )
    flow.submit(epochs=1)
    assert checked == [(API, "srv:pw")]
    body = transport.bodies[0]
    files = _injected(body)
    assert files["/var/run/ns/env/PREFECT_API_URL"] == API.encode()
    assert files["/var/run/ns/env/PREFECT_API_AUTH_STRING"] == b"srv:pw"
    # Neither is a plain env var or copied into an ns-flow-* secret.
    names = {e["name"] for e in body["spec"]["environment_variables"]}
    assert "PREFECT_API_URL" not in names
    assert "PREFECT_API_AUTH_STRING" not in names
    assert credentials == []


def test_a_tasks_local_secret_reaches_the_flow_job_as_a_relay_file(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
) -> None:
    transport.run = False
    flow = PrefectFlow(token_pipeline, flow_name="f", api_url=API)
    flow.submit()
    files = _injected(transport.bodies[0])
    relayed = {
        path: content
        for path, content in files.items()
        if path.startswith("/var/run/ns/relay/")
    }
    assert list(relayed.values()) == [LOCAL_TOKEN.encode()]
    # The program in the bucket holds the relay key, not the value.
    stored = b"".join(
        p.read_bytes() for p in backend.root.rglob("*") if p.is_file()
    )
    assert LOCAL_TOKEN.encode() not in stored
    key = next(iter(relayed)).rsplit("/", 1)[1]
    assert key.encode() in stored


@pytest.mark.parametrize("account", [None, "serviceaccount-pipeline"])
def test_a_flow_with_a_token_may_run_until_your_login_ends(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    account: str | None,  # None: you, with use_personal_token=True
) -> None:
    ends = datetime.now(timezone.utc) + timedelta(hours=4, seconds=30)
    monkeypatch.setattr(driver_module, "access_token_expiry", lambda p: ends)
    monkeypatch.setattr(
        impersonation_module, "token_as", lambda account_id: ("tok", ends)
    )
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(),
            use_personal_token=account is None,
            acting_as=account,
            identity=account and ("service_account", "your login"),
        ),
    )
    transport.run = False
    # The time left on the login, and a warning that says it.
    flow = PrefectFlow(pipeline, flow_name="f", api_url=API)
    with pytest.warns(UserWarning, match="token is valid for 4h more"):
        flow.submit()
    spec = transport.bodies[-1]["spec"]
    assert spec["timeout_seconds"] == 240 * 60  # type: ignore[index]


def test_a_flow_takes_no_timeout() -> None:
    with pytest.raises(ns.ValidationError, match="takes no timeout") as said:
        PrefectFlow(pipeline, flow_name="f", api_url=API, timeout="3h")
    assert "Remove timeout=" in (said.value.recovery or "")


def test_a_remote_flow_without_a_login_warns_and_starts(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(), use_personal_token=False
        ),
    )
    transport.run = False
    ends = datetime.now(timezone.utc) + timedelta(hours=4, seconds=30)
    monkeypatch.setattr(driver_module, "access_token_expiry", lambda p: ends)
    flow = PrefectFlow(pipeline, flow_name="f", api_url=API)
    with pytest.warns(UserWarning, match="gets your own access token") as said:
        flow.submit()
    assert len([w for w in said if "own access" in str(w.message)]) == 1
    assert len(transport.bodies) == 1
    spec = transport.bodies[0]["spec"]
    assert spec["timeout_seconds"] == 240 * 60  # type: ignore[index]


def test_a_login_that_does_not_work_leaves_no_prefect_run(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def rejected(sdk: object) -> dict[str, object]:
        raise ns.AccessError("Nebius did not accept these credentials.")

    runs: list[object] = []
    monkeypatch.setattr(
        login_module, "create_flow_run", lambda *args: runs.append(args)
    )
    monkeypatch.setattr(account_module, "_account", rejected)
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(), use_personal_token=False
        ),
    )
    with pytest.raises(ns.AccessError):
        PrefectFlow(pipeline, flow_name="f", api_url=API).submit()
    assert (credentials, transport.bodies, runs) == ([], [], [])


@pytest.mark.parametrize("ended", ["login", "key"])
def test_a_login_that_has_ended_leaves_no_prefect_run(
    backend: FakeBackend,
    transport: RunningTransport,
    credentials: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ended: str,
) -> None:
    def no_token(account_id: str) -> object:
        raise ns.AccessError("The credentials in use give no access token.")

    runs: list[object] = []
    monkeypatch.setattr(
        login_module, "create_flow_run", lambda *args: runs.append(args)
    )
    monkeypatch.setattr(impersonation_module, "token_as", no_token)
    key = ended == "key"
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(),
            identity=("service_account", "your login"),
            acting_as=None if key else "serviceaccount-pipeline",
            credentials_file=tmp_path / "key.json" if key else None,
            key_expires=datetime.now(timezone.utc) if key else None,
        ),
    )
    with pytest.raises(ns.AccessError, match="ended" if key else "no access"):
        PrefectFlow(pipeline, flow_name="f", api_url=API).submit()
    assert (credentials, transport.bodies, runs) == ([], [], [])
