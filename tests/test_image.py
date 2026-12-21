"""ns.Image: inputs, the build job request, reuse, and the push token."""

import asyncio
import hashlib
import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fakes import FakeTransport

import nebius_serverless as ns
from nebius_serverless.images.image import (
    BUILD_SCRIPT,
    KANIKO,
    LOGIN_PATH,
    default_name,
)
from nebius_serverless.images.registry import (
    PushLogin,
    Registry,
    SdkImageBackend,
)

DOCKERFILE = "FROM python:3.12-slim\nRUN pip install requests\n"
EDITED = DOCKERFILE + "RUN true\n"
HOST = "cr.eu-north1.nebius.cloud"
REGISTRY = Registry(id="registry-e00abc", host=HOST)
LOGIN = b'{"auths": {"cr": {"username": "iam", "password": "pusher-token"}}}'


def _tag(text: str = DOCKERFILE) -> str:
    return "sha-" + hashlib.sha256(text.encode()).hexdigest()[:12]


class FakeBackend:
    """Registry, image and login calls, recorded."""

    def __init__(self) -> None:
        self.registry: Registry | None = REGISTRY
        self.images: set[tuple[str, str]] = set()
        self.created: list[str] = []
        self.logins: list[tuple[str, str]] = []
        self.expires: datetime | None = datetime.now(timezone.utc) + timedelta(
            hours=10
        )

    def find_registry(self, project: str) -> Registry | None:
        return self.registry

    def ensure_registry(self, project: str) -> tuple[Registry, bool]:
        if self.registry is not None:
            return self.registry, False
        self.created.append(project)
        self.registry = REGISTRY
        return self.registry, True

    def has_image(self, registry: Registry, name: str, tag: str) -> bool:
        return (name, tag) in self.images

    def push_login(self, project: str, host: str) -> PushLogin:
        self.logins.append((project, host))
        return PushLogin(
            who="service account image-pusher",
            expires=self.expires,
            config=LOGIN,
        )

    def push_as(self, project: str) -> str:
        return "service account image-pusher"


@pytest.fixture(autouse=True)
def _location() -> Iterator[None]:
    ns.configure(project="project-1")
    yield
    ns.configure()


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend()
    monkeypatch.setattr(
        "nebius_serverless.images.image._backend", lambda: fake
    )
    return fake


@pytest.fixture
def transport() -> FakeTransport:
    fake = FakeTransport()
    fake.states = ["COMPLETED"]
    return fake


def _dockerfile(tmp_path: Path, text: str = DOCKERFILE) -> Path:
    folder = tmp_path / "Torch_Images"
    folder.mkdir(exist_ok=True)
    path = folder / "Dockerfile"
    path.write_text(text)
    return path


def test_a_path_names_the_repository_after_its_folder(
    tmp_path: Path,
) -> None:
    path = _dockerfile(tmp_path)
    image = ns.Image(dockerfile=path)
    assert image.name == "torch_images"
    assert image.tag == _tag()
    path.write_text(EDITED)
    assert image.tag == _tag(EDITED)


def test_a_string_is_named_image_and_tagged_by_content() -> None:
    image = ns.Image(dockerfile_string=DOCKERFILE)
    assert image.name == "image"
    assert image.tag == _tag()
    assert ns.Image(dockerfile_string=DOCKERFILE).tag == image.tag


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("My Images", "my-images"),
        ("--weird..name__", "weird.name"),
        ("...", "image"),
    ],
)
def test_default_name_is_a_valid_repository(
    folder: str, expected: str
) -> None:
    assert default_name(Path("/x") / folder / "Dockerfile") == expected


def test_a_dockerfile_at_the_root_is_named_image() -> None:
    assert default_name(Path("/Dockerfile")) == "image"


def test_exactly_one_source(tmp_path: Path) -> None:
    with pytest.raises(ns.ValidationError, match="exactly one"):
        ns.Image()
    with pytest.raises(ns.ValidationError, match="exactly one"):
        ns.Image(
            dockerfile=_dockerfile(tmp_path), dockerfile_string=DOCKERFILE
        )


def test_construction_rejects_bad_input(tmp_path: Path) -> None:
    with pytest.raises(ns.ValidationError, match="does not exist"):
        ns.Image(dockerfile=tmp_path / "missing")
    with pytest.raises(ns.ValidationError, match="nonempty"):
        ns.Image(dockerfile_string="  \n")
    with pytest.raises(ns.ValidationError, match="64 KiB"):
        ns.Image(dockerfile_string="#" * (64 * 1024 + 1))
    with pytest.raises(ns.ValidationError, match="64 KiB"):
        ns.Image(dockerfile=_dockerfile(tmp_path, "#" * (64 * 1024 + 1)))


def test_build_runs_kaniko_and_returns_the_reference(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    ref = ns.Image(dockerfile_string=DOCKERFILE).build(
        transport=transport, quiet=True
    )
    assert ref == f"{HOST}/e00abc/image:{_tag()}"
    body = transport.bodies[0]
    spec = body["spec"]
    assert isinstance(spec, dict)
    assert spec["image"] == KANIKO
    assert spec["container_command"] == "/busybox/sh"
    assert "--destination" in BUILD_SCRIPT
    assert '--cache-repo "${IMAGE%:*}/cache"' in BUILD_SCRIPT
    assert "gpu" not in spec
    assert spec["timeout_seconds"] == 3600
    env = {item["name"]: item for item in spec["environment_variables"]}
    assert set(env) == {"IMAGE"}
    assert env["IMAGE"]["value"] == ref
    assert body["metadata"] == {
        "parent_id": "project-1",
        "name": f"build-image-{_tag()}",
    }
    assert backend.logins == [("project-1", HOST)]


def test_the_build_injects_the_dockerfile_and_the_login(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    ns.Image(dockerfile_string=DOCKERFILE).build(
        transport=transport, quiet=True
    )
    spec = transport.bodies[0]["spec"]
    assert isinstance(spec, dict)
    assert spec["injected_files"] == [
        {
            "container_path": "/workspace/Dockerfile",
            "content": DOCKERFILE.encode(),
        },
        {"container_path": LOGIN_PATH, "content": LOGIN},
    ]
    # kaniko reads the injected login; the script never sees a token.
    assert LOGIN_PATH == "/kaniko/.docker/config.json"
    assert "password" not in BUILD_SCRIPT


def test_an_image_built_once_is_reused(
    tmp_path: Path,
    backend: FakeBackend,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backend.images.add(("torch_images", _tag()))
    ref = ns.Image(dockerfile=_dockerfile(tmp_path)).build(transport=transport)
    assert ref == f"{HOST}/e00abc/torch_images:{_tag()}"
    assert transport.bodies == []
    assert backend.logins == []
    assert f"Reusing {ref}." in capsys.readouterr().err


def test_the_job_name_is_plain_and_bounded(
    tmp_path: Path, backend: FakeBackend, transport: FakeTransport
) -> None:
    folder = tmp_path / ("My_Long.Folder-" + "x" * 80)
    folder.mkdir()
    (folder / "Dockerfile").write_text(DOCKERFILE)
    ns.Image(dockerfile=folder / "Dockerfile").build(
        transport=transport, quiet=True
    )
    metadata = transport.bodies[0]["metadata"]
    assert isinstance(metadata, dict)
    name = str(metadata["name"])
    assert name.startswith("build-my-long-folder-x")
    assert name.endswith(f"-{_tag()}")
    assert len(name) <= len("build-") + 40 + 1 + len(_tag())


def test_an_edited_dockerfile_is_built_again(
    tmp_path: Path, backend: FakeBackend, transport: FakeTransport
) -> None:
    backend.images.add(("torch_images", _tag()))
    path = _dockerfile(tmp_path)
    image = ns.Image(dockerfile=path)
    path.write_text(EDITED)
    ref = image.build(transport=transport, quiet=True)
    assert ref.endswith(_tag(EDITED))
    assert len(transport.bodies) == 1


def test_first_build_creates_the_registry(
    backend: FakeBackend,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backend.registry = None
    ns.Image(dockerfile_string=DOCKERFILE).build(transport=transport)
    assert backend.created == ["project-1"]
    err = capsys.readouterr().err
    assert "Created registry generated-images (registry-e00abc)." in err
    assert "as service account image-pusher." in err
    assert "Pushed " in err
    assert "pusher-token" not in err


def test_failed_build_raises_with_the_job(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    transport.states = ["FAILED"]
    with pytest.raises(ns.BuildFailed) as info:
        ns.Image(dockerfile_string=DOCKERFILE).build(
            transport=transport, quiet=True
        )
    assert info.value.resource_id == "job-1"
    assert info.value.state == "FAILED"
    assert "nebius ai job logs job-1" in (info.value.recovery or "")


def test_a_token_that_expires_before_the_timeout_is_refused(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    backend.expires = datetime.now(timezone.utc) + timedelta(minutes=30)
    with pytest.raises(ns.AccessError, match="expires in") as info:
        ns.Image(dockerfile_string=DOCKERFILE).build(
            transport=transport, quiet=True
        )
    assert "60 min timeout" in str(info.value)
    assert "shorter timeout=" in (info.value.recovery or "")
    assert transport.bodies == []
    # A shorter build fits.
    ns.Image(dockerfile_string=DOCKERFILE).build(
        timeout="20m", transport=transport, quiet=True
    )
    assert len(transport.bodies) == 1


def test_a_token_without_an_expiry_is_not_checked(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    backend.expires = None
    ns.Image(dockerfile_string=DOCKERFILE).build(
        transport=transport, quiet=True
    )
    assert len(transport.bodies) == 1


class _Interrupted(FakeTransport):
    def get(self, job_id: str) -> dict[str, object]:
        raise KeyboardInterrupt


def test_ctrl_c_while_waiting_cancels_the_build(backend: FakeBackend) -> None:
    transport = _Interrupted()
    with pytest.raises(KeyboardInterrupt):
        ns.Image(dockerfile_string=DOCKERFILE).build(
            transport=transport, quiet=True
        )
    assert transport.cancels == ["job-1"]


def test_build_options_reach_the_job(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    ns.Image(dockerfile_string=DOCKERFILE).build(
        timeout="2h", disk="500Gi", transport=transport, quiet=True
    )
    spec = transport.bodies[0]["spec"]
    assert isinstance(spec, dict)
    assert spec["timeout_seconds"] == 7200
    assert spec["disk"] == "500Gi"


def test_dry_run_creates_nothing(backend: FakeBackend) -> None:
    backend.registry = None
    described = ns.Image(dockerfile_string=DOCKERFILE).build(dry_run=True)
    assert described["image"] == f"<generated-images>/image:{_tag()}"
    assert described["reuse"] is False
    assert described["registry"] == {
        "name": "generated-images",
        "id": None,
        "created_on_build": True,
    }
    assert described["push_as"] == "service account image-pusher"
    assert isinstance(described["job"], dict)
    assert "pusher-token" not in str(described)
    assert backend.created == []
    assert backend.logins == []


def test_dry_run_reports_reuse(backend: FakeBackend) -> None:
    backend.images.add(("image", _tag()))
    described = ns.Image(dockerfile_string=DOCKERFILE).build(dry_run=True)
    assert described["reuse"] is True
    assert described["job"] is None


def test_build_async(backend: FakeBackend, transport: FakeTransport) -> None:
    image = ns.Image(dockerfile_string=DOCKERFILE)
    ref = asyncio.run(image.build_async(transport=transport, quiet=True))
    assert ref == f"{HOST}/e00abc/image:{_tag()}"


def test_sync_build_works_inside_a_running_loop(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    image = ns.Image(dockerfile_string=DOCKERFILE)

    async def main() -> str:
        return image.build(transport=transport, quiet=True)

    ref = asyncio.run(main())
    assert ref == f"{HOST}/e00abc/image:{_tag()}"
    assert len(transport.bodies) == 1


PUBLIC = "python:3.12-slim-bookworm"
DIGEST = "cr.test/r/torch@sha256:" + "a" * 64


def test_a_reference_is_an_existing_image() -> None:
    image = ns.Image(PUBLIC)
    assert image.ref == PUBLIC
    assert image.dockerfile is None and image.dockerfile_string is None
    assert image.name == "python"
    assert image.tag == "3.12-slim-bookworm"
    assert repr(image) == "Image('python:3.12-slim-bookworm')"
    pinned = ns.Image(DIGEST)
    assert pinned.name == "torch"
    assert pinned.tag == "sha256:" + "a" * 64
    nested = ns.Image("cr.test/team/app:v1")
    assert (nested.name, nested.tag) == ("app", "v1")


def test_a_reference_is_never_built(
    backend: FakeBackend, transport: FakeTransport
) -> None:
    backend.registry = None
    image = ns.Image(PUBLIC)
    assert image.build(transport=transport) == PUBLIC
    assert asyncio.run(image.build_async(transport=transport)) == PUBLIC
    assert image.build(dry_run=True) == {
        "image": PUBLIC,
        "reuse": True,
        "registry": None,
        "push_as": None,
        "job": None,
    }
    # No registry, login or job was touched.
    assert backend.created == []
    assert backend.logins == []
    assert transport.bodies == []


def test_a_bad_reference_says_what_is_expected(tmp_path: Path) -> None:
    for bad in ("Python:3.12", "./missing/Dockerfile", "python"):
        with pytest.raises(ns.ValidationError, match="not an image") as e:
            ns.Image(bad)
        assert "dockerfile=<path>" in str(e.value.recovery)
    with pytest.raises(ns.ValidationError, match="exactly one"):
        ns.Image(PUBLIC, dockerfile_string=DOCKERFILE)
    with pytest.raises(ns.ValidationError, match="exactly one"):
        ns.Image(PUBLIC, dockerfile=_dockerfile(tmp_path))


def test_a_positional_dockerfile_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 0.2 took ns.Image(<path>); 0.3 refuses it, with no deprecation.
    path = _dockerfile(tmp_path)
    monkeypatch.chdir(path.parent)
    for given in (str(path), path, "Dockerfile"):
        with pytest.raises(
            ns.ValidationError, match="not a Dockerfile path"
        ) as e:
            ns.Image(given)
        assert e.value.recovery == "Pass ns.Image(dockerfile=<path>)."
    assert ns.Image(dockerfile=path).dockerfile == path.resolve()


def test_a_job_takes_an_image_string_from_build() -> None:
    # Jobs take a string; build() gives an existing image's reference.
    spec = ns.JobSpec(
        command=["true"], image=ns.Image(PUBLIC).build(), timeout="1h"
    )
    assert spec.image == PUBLIC
    job = ns.Job(
        command=["true"], image=ns.Image(DIGEST).build(), timeout="1h"
    )
    assert job._spec is not None and job._spec.image == DIGEST


@pytest.mark.parametrize(
    "image",
    [ns.Image(PUBLIC), ns.Image(dockerfile_string=DOCKERFILE)],
    ids=["reference", "dockerfile"],
)
def test_a_job_refuses_an_image_object(image: ns.Image) -> None:
    with pytest.raises(ns.ValidationError, match="image must be"):
        ns.JobSpec(command=["true"], image=image, timeout="1h")  # type: ignore[arg-type]


def test_a_task_and_a_flow_keep_a_reference_as_a_string() -> None:
    from nebius_serverless.tasks.driver import Driver

    def work(x: int) -> int:
        return x

    task = ns.Task(work, image=ns.Image(PUBLIC), timeout="10m")
    assert task.image == PUBLIC
    built = ns.Image(dockerfile_string=DOCKERFILE)
    assert ns.Task(work, image=built, timeout="10m").image is built

    driver = Driver(
        work,
        name="flow",
        run_name="flow",
        image=ns.Image(PUBLIC),
        job_options={},
        operation="test",
    )
    assert driver.image == PUBLIC


def test_a_task_takes_only_an_image_not_a_string() -> None:
    def work(x: int) -> int:
        return x

    with pytest.raises(ns.ValidationError, match="ns.Image") as caught:
        ns.Task(work, image="python:3.12-slim-bookworm", timeout="10m")
    assert "image=ns.Image('python:3.12-slim-bookworm')" in str(
        caught.value.recovery
    )
    task = ns.Task(work, image=ns.Image("python:3.12-slim-bookworm"))
    assert task.image == "python:3.12-slim-bookworm"


class _Backend(SdkImageBackend):
    """The real push_login over canned IAM answers."""

    def __init__(self, pusher: str | None, impersonates: bool) -> None:
        super().__init__(None)
        self.pusher = pusher
        self.impersonates = impersonates
        self.exchanged: list[tuple[str, str]] = []

    def _person(self) -> str:
        return "me"

    def _token(self) -> tuple[str, datetime | None]:
        return "own-token", datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    def _pusher(self, project: str) -> tuple[str | None, str]:
        if self.pusher is None:
            return None, "no image-pusher service account"
        return self.pusher, ""

    def _impersonate(
        self, service_account: str, actor: str
    ) -> tuple[str, datetime | None] | None:
        self.exchanged.append((service_account, actor))
        if not self.impersonates:
            return None
        return "pusher-token", datetime(2026, 1, 1, 11, tzinfo=timezone.utc)


def _password(login: PushLogin) -> str:
    auths = json.loads(login.config)["auths"]
    assert list(auths) == [HOST]
    assert auths[HOST]["username"] == "iam"
    return str(auths[HOST]["password"])


def test_push_login_impersonates_image_pusher() -> None:
    backend = _Backend("serviceaccount-pusher", impersonates=True)
    login = backend.push_login("project-1", HOST)
    assert backend.exchanged == [("serviceaccount-pusher", "own-token")]
    assert login.who == "service account image-pusher (through me)"
    assert _password(login) == "pusher-token"
    assert login.expires == datetime(2026, 1, 1, 11, tzinfo=timezone.utc)
    assert "pusher-token" not in repr(login)


def test_push_login_is_refused_when_impersonation_is_refused() -> None:
    # Never the person's own token where the project has image-pusher.
    backend = _Backend("serviceaccount-pusher", impersonates=False)
    with pytest.raises(ns.AccessError, match="may not impersonate"):
        backend.push_login("project-1", HOST)


def test_push_login_without_image_pusher_uses_the_callers_token() -> None:
    backend = _Backend(None, impersonates=True)
    login = backend.push_login("project-1", HOST)
    assert backend.exchanged == []
    assert login.who == "me (no image-pusher service account)"
    assert _password(login) == "own-token"
    assert backend.push_as("project-1") == login.who


def test_a_service_account_never_pushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nebius_serverless.core import account as account_module
    from nebius_serverless.core import push
    from nebius_serverless.core import session as session_module

    monkeypatch.setattr(session_module, "push_sdk", lambda profile=None: 1)
    monkeypatch.setattr(
        account_module,
        "_account",
        lambda sdk: {"kind": "service_account", "name": "ns-pipeline"},
    )
    with pytest.raises(ns.AccessError, match="not pushed as a service"):
        push.person(None)
    assert SdkImageBackend(None).push_as("project-1").startswith("nobody")
