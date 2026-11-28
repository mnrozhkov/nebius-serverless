"""s3://<bucket name> volumes: the name is looked up and sent as the id."""

from types import SimpleNamespace

import pytest
from fakes import FakeClock, FakeEndpointTransport, FakeTransport
from grpc import StatusCode
from nebius.aio.service_error import RequestError, RequestStatusExtended

import nebius_serverless as ns
from nebius_serverless.core.buckets import find_bucket
from nebius_serverless.core.sdk_transport import SdkTransport
from nebius_serverless.jobs.job import PREEMPTED_CODE

WHERE = {"region": "eu-north1", "project": "project-test-0001"}
SECRET = "env-value-not-shown"
CUDA = "nvidia/cuda:13.1.1-runtime-ubuntu24.04"


def _job(*volumes: str, **changes: object) -> ns.Job:
    fields: dict[str, object] = {
        "command": ["true"],
        "image": CUDA,
        "timeout": "10m",
        "volumes": list(volumes),
        "env": {"K": SECRET},
    }
    fields.update(changes)
    return ns.Job(ns.JobSpec(**fields))  # type: ignore[arg-type]


def _endpoint(*volumes: str) -> ns.Endpoint:
    spec = ns.EndpointSpec(
        image="vllm/vllm-openai:v0.19.1", port=8000, volumes=list(volumes)
    )
    return ns.Endpoint(spec)


def _sources(body: dict[str, object]) -> list[tuple[str, str]]:
    spec = body["spec"]
    assert isinstance(spec, dict)
    return [(item["source"], item["mode"]) for item in spec["volumes"]]


def test_a_bucket_name_is_sent_as_its_id() -> None:
    fake = FakeTransport()
    fake.buckets = {"data": "storagebucket-1"}
    _job("s3://data:/d:ro", "s3://data:/e").create(
        transport=fake, quiet=True, **WHERE
    )
    assert _sources(fake.bodies[0]) == [
        ("storagebucket-1", "ro"),
        ("storagebucket-1", "rw"),
    ]
    # One lookup per distinct bucket, in the job's project.
    assert fake.bucket_lookups == [("data", "project-test-0001")]


def test_a_missing_bucket_fails_before_create_and_names_it() -> None:
    fake = FakeTransport()
    fake.buckets = {}
    missing = "bucket data was not found"
    with pytest.raises(ns.AccessError, match=missing) as info:
        _job("s3://data:/d:ro").create(transport=fake, quiet=True, **WHERE)
    assert fake.bodies == []
    assert SECRET not in str(info.value)
    assert "Nothing was created" in str(info.value)


def test_an_offline_dry_run_makes_no_lookup() -> None:
    fake = FakeTransport()
    plan = _job("s3://data:/d:ro").dry_run(transport=fake, **WHERE)
    assert plan["volumes"] == ["s3://data:/d:ro"]
    assert fake.bucket_lookups == [] and fake.dry_runs == []


def test_a_server_dry_run_sends_the_id() -> None:
    fake = FakeTransport()
    fake.buckets = {"data": "storagebucket-1"}
    plan = _job("s3://data:/d:ro").dry_run(
        server=True, transport=fake, **WHERE
    )
    assert plan["volumes"] == ["s3://data:/d:ro"]
    assert _sources(fake.dry_runs[0]) == [("storagebucket-1", "ro")]
    fake.buckets = {}
    with pytest.raises(ns.AccessError, match="data"):
        _job("s3://data:/d").dry_run(server=True, transport=fake, **WHERE)


def test_a_bucket_id_or_filesystem_needs_no_lookup() -> None:
    fake = FakeTransport()
    fake.buckets = {}
    _job("storagebucket-e00x:/d:ro", "computefilesystem-1:/fs").create(
        transport=fake, quiet=True, **WHERE
    )
    assert _sources(fake.bodies[0]) == [
        ("storagebucket-e00x", "ro"),
        ("computefilesystem-1", "rw"),
    ]
    assert fake.bucket_lookups == []


def test_a_preemption_resubmit_sends_the_same_resolved_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(
        "nebius_serverless.core.poll.monotonic", clock.monotonic
    )
    monkeypatch.setattr("nebius_serverless.core.poll.sleep", clock.sleep)
    fake = FakeTransport()
    fake.buckets = {"data": "storagebucket-1"}
    fake.states = [f"ERROR:{PREEMPTED_CODE}", "COMPLETED"]
    job = _job(
        "s3://data:/d:ro", gpu="h100", pricing="spot", preemption_retries=1
    ).create(transport=fake, quiet=True, **WHERE)
    job.wait(quiet=True)
    assert len(fake.bodies) == 2
    assert _sources(fake.bodies[0]) == _sources(fake.bodies[1])


def test_endpoints_look_up_bucket_names_too() -> None:
    fake = FakeEndpointTransport()
    fake.buckets = {"models": "storagebucket-m"}
    _endpoint("s3://models:/models:ro").create(
        transport=fake, quiet=True, **WHERE
    )
    assert _sources(fake.bodies[0]) == [("storagebucket-m", "ro")]
    _endpoint("s3://models:/models:ro").dry_run(
        server=True, transport=fake, **WHERE
    )
    assert _sources(fake.dry_runs[0]) == [("storagebucket-m", "ro")]
    offline = _endpoint("s3://models:/m").dry_run(transport=fake, **WHERE)
    assert offline["volumes"] == ["s3://models:/m"]
    fake.buckets = {}
    with pytest.raises(ns.AccessError, match="bucket models was not found"):
        _endpoint("s3://models:/m").create(transport=fake, quiet=True, **WHERE)
    assert len(fake.bodies) == 1


def test_to_cli_prints_the_bucket_name() -> None:
    # The CLI takes s3://BUCKET:/path[:MODE] itself (nebius 0.12).
    text = _job("s3://data:/d:ro").to_cli(project="project-test-0001")
    assert "--volume s3://data:/d:ro" in text


def _error(code: StatusCode) -> RequestError:
    return RequestError(
        RequestStatusExtended(
            code=code,
            message="",
            details=[],
            request_id="req-1",
            trace_id="trace-1",
            service_errors=[],
        )
    )


class _Done:
    def __init__(self, value: object) -> None:
        self.value = value

    def wait(self) -> object:
        return self.value


class FakeBuckets:
    """``BucketServiceClient.get_by_name`` over a dict of names."""

    def __init__(self) -> None:
        self.existing = {"data": "storagebucket-1"}
        self.denied = False
        self.asked: list[tuple[str, str]] = []

    def get_by_name(self, request: object) -> _Done:
        name = request.name  # type: ignore[attr-defined]
        self.asked.append((request.parent_id, name))  # type: ignore[attr-defined]
        if self.denied:
            raise _error(StatusCode.PERMISSION_DENIED)
        if name not in self.existing:
            raise _error(StatusCode.NOT_FOUND)
        return _Done(
            SimpleNamespace(
                metadata=SimpleNamespace(id=self.existing[name]),
                status=SimpleNamespace(
                    domain_name="storage.test", region="eu-north1"
                ),
            )
        )


@pytest.fixture
def buckets(monkeypatch: pytest.MonkeyPatch) -> FakeBuckets:
    fake = FakeBuckets()
    monkeypatch.setattr(
        "nebius.api.nebius.storage.v1.BucketServiceClient", lambda sdk: fake
    )
    monkeypatch.setattr(
        "nebius_serverless.core.session.get_sdk", lambda profile: object()
    )
    return fake


def test_the_sdk_transport_looks_up_buckets_by_name(
    buckets: FakeBuckets,
) -> None:
    transport = SdkTransport(profile=None)
    assert transport.bucket_id("data", "project-1") == "storagebucket-1"
    assert transport.bucket_id("nope", "project-1") is None
    assert buckets.asked == [("project-1", "data"), ("project-1", "nope")]
    found = find_bucket("data", project="project-1", profile=None)
    assert found is not None
    assert (found.endpoint, found.region) == (
        "https://storage.test",
        "eu-north1",
    )


def test_a_refused_lookup_names_the_bucket_and_the_right(
    buckets: FakeBuckets,
) -> None:
    buckets.denied = True
    with pytest.raises(ns.AccessError, match="bucket data") as info:
        find_bucket("data", project="project-1", profile=None)
    assert "view Object Storage buckets" in str(info.value.recovery)
