"""ns.Secret: the three kinds, storing and reuse, and what a job gets."""

import json
import pickle
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_task import IMAGE, FakeBackend, RunningTransport

import nebius_serverless as ns
from nebius_serverless.core.transport import _secret_values
from nebius_serverless.secrets import stash as stash_module
from nebius_serverless.secrets.stash import Entry
from nebius_serverless.tasks.task import Task

TOKEN = "hf_live_value_123"


class FakeStash:
    """SecretStash in memory. Counts calls, so reuse can be checked."""

    def __init__(self) -> None:
        # secret id -> name, project, versions {id: entries}, primary id
        self.secrets: dict[str, dict] = {}
        self.calls: list[str] = []
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n:03d}"

    def find(self, project: str, name: str) -> tuple[str, str] | None:
        self.calls.append(f"find {name}")
        for sid, item in self.secrets.items():
            if item["name"] == name and item["project"] == project:
                return sid, item["primary"]
        return None

    def create(self, project, name, description, entries):
        self.calls.append(f"create {name}")
        sid, vid = self._id("mbsec-"), self._id("mbsecver-")
        self.secrets[sid] = {
            "name": name,
            "project": project,
            "versions": {vid: list(entries)},
            "primary": vid,
        }
        return sid, vid

    def add_version(self, secret_id, entries):
        self.calls.append(f"add {secret_id}")
        vid = self._id("mbsecver-")
        self.secrets[secret_id]["versions"][vid] = list(entries)
        self.secrets[secret_id]["primary"] = vid
        return vid

    def payload(self, secret_id, version_id):
        self.calls.append(f"payload {secret_id} {version_id}")
        item = self.secrets[secret_id]
        vid = version_id or item["primary"]
        return vid, list(item["versions"][vid])

    def secret_of(self, version_id):
        for sid, item in self.secrets.items():
            if version_id in item["versions"]:
                return sid
        raise ns.ValidationError(f"no version {version_id}")

    def existing(self, name: str, entries: list[Entry]) -> tuple[str, str]:
        """A secret made by hand, before ns."""
        return self.create("project-1", name, "", entries)


@pytest.fixture(autouse=True)
def _project() -> Iterator[None]:
    ns.configure(project="project-1", region="eu-north1")
    yield
    ns.configure()


@pytest.fixture
def stash(monkeypatch: pytest.MonkeyPatch) -> FakeStash:
    fake = FakeStash()
    monkeypatch.setattr(stash_module, "stash", lambda profile: fake)
    return fake


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    from nebius_serverless.tasks import storage as storage_module

    fake = FakeBackend(tmp_path / "bucket")
    monkeypatch.setattr(storage_module, "backend", lambda profile: fake)
    return fake


@pytest.fixture
def transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> RunningTransport:
    from nebius_serverless.tasks import submit as submit_module

    fake = RunningTransport(tmp_path / "containers")
    fake.run = False
    monkeypatch.setattr(submit_module, "job_transport", lambda: fake)
    return fake


@pytest.fixture
def creds(tmp_path: Path) -> Path:
    path = tmp_path / "credentials"
    path.write_text("[default]\naws_secret_access_key = AWS_VALUE_42\n")
    return path


def double(x):
    return 2 * x


# --- constructing -----------------------------------------------------------


def test_secret_is_made_by_its_three_constructors_only() -> None:
    with pytest.raises(TypeError, match=r"ns.Secret.existing"):
        ns.Secret()


def test_value_names_its_secret_and_hides_the_value() -> None:
    hf = ns.Secret.value("HF_TOKEN", TOKEN)
    assert (hf.kind, hf.env, hf.name) == ("value", "HF_TOKEN", "ns-hf-token")
    assert TOKEN not in repr(hf)
    with pytest.raises(TypeError, match="not pickled"):
        pickle.dumps(hf)
    assert (
        ns.Secret.value("HF_TOKEN", TOKEN, secret="team-hf").name == "team-hf"
    )


@pytest.mark.parametrize(
    ("name", "value", "match"),
    [
        ("HF-TOKEN", TOKEN, "not an env var name"),
        ("NS_BUCKET", TOKEN, "library sets itself"),
        ("NEBIUS_IAM_TOKEN", TOKEN, "library sets itself"),
        ("HF_TOKEN", "", "non-empty string"),
        ("HF_TOKEN", None, "non-empty string"),
        ("HF_TOKEN", "x" * (64 * 1024 + 1), "larger than 64 KiB"),
    ],
)
def test_value_is_checked_at_once(name, value, match) -> None:
    with pytest.raises(ns.ValidationError, match=match):
        ns.Secret.value(name, value)


def test_file_names_its_secret_after_the_job_path(creds: Path) -> None:
    aws = ns.Secret.file(creds, at="/root/.aws/credentials")
    assert (aws.kind, aws.at) == ("file", "/root/.aws/credentials")
    assert aws.name == "ns-file-root-aws-credentials"


@pytest.mark.parametrize(
    ("at", "match"),
    [
        ("root/.aws/credentials", "absolute"),
        ("/root/../etc/passwd", "clean absolute"),
        ("/root/.aws/", "clean absolute"),
        ("/ns/creds", "under /ns"),
        ("/ns", "under /ns"),
        ("/ns-task/runner.py", "under /ns-task"),
    ],
)
def test_file_path_in_the_job_is_checked(creds: Path, at, match) -> None:
    with pytest.raises(ns.ValidationError, match=match):
        ns.Secret.file(creds, at=at)


def test_file_must_exist_and_fit(tmp_path: Path) -> None:
    with pytest.raises(ns.ValidationError, match="does not exist"):
        ns.Secret.file(tmp_path / "nope", at="/run/secrets/x")
    big = tmp_path / "big"
    big.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(ns.ValidationError, match="larger than 64 KiB"):
        ns.Secret.file(big, at="/run/secrets/x")


# --- storing and reuse ------------------------------------------------------


def test_a_value_is_stored_once_reused_and_versioned_on_change(
    stash: FakeStash,
) -> None:
    first = ns.Secret.value("HF_TOKEN", TOKEN).resolve()
    again = ns.Secret.value("HF_TOKEN", TOKEN).resolve()
    changed = ns.Secret.value("HF_TOKEN", "hf_rotated").resolve()
    assert first == again
    assert changed["HF_TOKEN"] != first["HF_TOKEN"]
    assert [c.split()[0] for c in stash.calls].count("create") == 1
    assert [c.split()[0] for c in stash.calls].count("add") == 1
    (secret,) = stash.secrets.values()
    assert secret["primary"] == changed["HF_TOKEN"]
    assert secret["versions"][first["HF_TOKEN"]] == [Entry("HF_TOKEN", TOKEN)]


def test_a_secret_resolves_once_per_process(stash: FakeStash) -> None:
    hf = ns.Secret.value("HF_TOKEN", TOKEN)
    hf.resolve()
    before = len(stash.calls)
    hf.resolve()
    assert len(stash.calls) == before


def test_a_file_is_stored_as_bytes_and_not_given_to_resolve(
    stash: FakeStash, tmp_path: Path
) -> None:
    key = tmp_path / "key.p12"
    key.write_bytes(b"\x00\x01binary")
    secret = ns.Secret.file(key, at="/run/secrets/key.p12")
    with pytest.raises(ns.ValidationError, match="needs a task"):
        secret.resolve()


# --- existing secrets -------------------------------------------------------


def test_version_gives_each_payload_key_by_its_pinned_version(
    stash: FakeStash,
) -> None:
    sid, vid = stash.existing(
        "aws",
        [Entry("AWS_ACCESS_KEY_ID", "a"), Entry("AWS_SECRET_ACCESS_KEY", "b")],
    )
    expected = {"AWS_ACCESS_KEY_ID": vid, "AWS_SECRET_ACCESS_KEY": vid}
    assert ns.Secret.existing(version=vid).resolve() == expected
    assert ns.Secret.existing(id=sid).resolve() == expected
    assert ns.Secret.existing(name="aws").resolve() == expected


def test_version_of_a_secret_id_is_pinned_when_resolved(
    stash: FakeStash,
) -> None:
    sid, first = stash.existing("hf", [Entry("HF_TOKEN", "a")])
    pinned = ns.Secret.existing(id=sid)
    assert pinned.resolve() == {"HF_TOKEN": first}
    stash.add_version(sid, [Entry("HF_TOKEN", "b")])
    assert pinned.resolve() == {"HF_TOKEN": first}


def test_version_problems_are_named(stash: FakeStash) -> None:
    with pytest.raises(ns.ValidationError, match="no secret nope"):
        ns.Secret.existing(name="nope").resolve()
    stash.existing("odd", [Entry("token", "a"), Entry("not-an-env", "b")])
    with pytest.raises(ns.ValidationError, match="has the key 'not-an-env'"):
        ns.Secret.existing(name="odd").resolve()


# --- in a task --------------------------------------------------------------


def _env_refs(body: dict) -> dict[str, dict]:
    return {
        e["name"]: e["mysterybox_secret"]
        for e in body["spec"].get("environment_variables", [])
        if "mysterybox_secret" in e
    }


def _files(body: dict) -> dict[str, bytes]:
    return {
        f["container_path"]: f["content"]
        for f in body["spec"]["injected_files"]
    }


def test_a_task_job_gets_env_vars_by_version_and_files_by_injection(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    creds: Path,
) -> None:
    _sid, db_version = stash.existing("db", [Entry("DB_PASSWORD", "pw")])
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.value("HF_TOKEN", TOKEN),
            ns.Secret.file(creds, at="/root/.aws/credentials"),
            ns.Secret.existing(name="db"),
        ],
    )
    task.submit(2)
    (body,) = transport.bodies
    refs = _env_refs(body)
    assert refs["DB_PASSWORD"] == {"version_id": db_version}
    assert refs["HF_TOKEN"]["version_id"].startswith("mbsecver-")
    assert "AWS_VALUE_42" in _files(body)["/root/.aws/credentials"].decode()
    # No secret value in plain env vars.
    plain = [e for e in body["spec"]["environment_variables"] if "value" in e]
    assert all(TOKEN not in e["value"] for e in plain)


def test_a_task_record_holds_ids_and_a_flow_job_reads_the_files_itself(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    creds: Path,
) -> None:
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.value("HF_TOKEN", TOKEN),
            ns.Secret.file(creds, at="/root/.aws/credentials"),
        ],
    )
    from nebius_serverless.ui.output import call_progress

    record = call_progress(
        quiet=True,
        logger_name="test",
        work=lambda p: task._record(p, backend, backend.ensure_bucket("p")[0]),
    )
    text = json.dumps(record)
    assert TOKEN not in text and "AWS_VALUE_42" not in text
    assert record["secrets"]["files"][0]["path"] == "/root/.aws/credentials"

    remote = Task._from_record(json.loads(text))
    remote.submit(3)
    (body,) = transport.bodies
    assert "AWS_VALUE_42" in _files(body)["/root/.aws/credentials"].decode()
    assert set(_env_refs(body)) == {"HF_TOKEN"}


def test_every_attempt_reads_the_same_pinned_file(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    creds: Path,
) -> None:
    secret = ns.Secret.file(creds, at="/run/secrets/aws")
    task = ns.Task(double, image=ns.Image(IMAGE), secrets=[secret])
    task.submit(1)
    creds.write_text("[default]\nchanged = yes\n")
    task.submit(2)
    first, second = (_files(b)["/run/secrets/aws"] for b in transport.bodies)
    assert first == second  # this process keeps the version it resolved


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"secrets": ["mbsec-1"]}, "ns.Secret objects"),
        ({"secrets": "mbsec-1"}, "list of ns.Secret"),
        (
            {
                "secrets": [
                    ns.Secret.value("HF_TOKEN", "a"),
                    ns.Secret.value("HF_TOKEN", "b"),
                ]
            },
            "Two secrets give the env var HF_TOKEN",
        ),
        (
            {
                "secrets": [ns.Secret.value("HF_TOKEN", "a")],
                "env": {"HF_TOKEN": "x"},
            },
            "set in both env and secrets",
        ),
    ],
)
def test_a_task_checks_its_secrets_at_once(kwargs, match) -> None:
    with pytest.raises(ns.ValidationError, match=match):
        ns.Task(double, image=ns.Image(IMAGE), **kwargs)


def test_two_files_at_one_path_are_refused(creds: Path) -> None:
    one = ns.Secret.file(creds, at="/run/secrets/a")
    two = ns.Secret.file(creds, at="/run/secrets/a", name="other")
    with pytest.raises(ns.ValidationError, match="Two secrets give the file"):
        ns.Task(double, image=ns.Image(IMAGE), secrets=[one, two])


def test_the_dict_form_still_passes_ids_through(
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    ns.Task(
        double, image=ns.Image(IMAGE), secrets={"HF_TOKEN": "mbsecver-9"}
    ).submit(1)
    assert _env_refs(transport.bodies[0])["HF_TOKEN"] == {
        "version_id": "mbsecver-9"
    }
    assert stash.calls == []


def test_an_echoed_file_line_is_hidden_in_errors() -> None:
    body = {
        "spec": {
            "injected_files": [
                {
                    "container_path": "/x",
                    "content": b"[default]\nkey = SECRETKEY99\n",
                }
            ]
        }
    }
    assert "key = SECRETKEY99" in _secret_values(body)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"name": "a", "id": "mbsec-1"},
        {"id": "mbsecver-1"},
        {"version": "mbsec-1"},
        {"name": ""},
    ],
)
def test_existing_takes_exactly_one_well_formed_reference(kwargs) -> None:
    with pytest.raises(ns.ValidationError):
        ns.Secret.existing(**kwargs)
