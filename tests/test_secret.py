"""ns.Secret: existing secrets (finding, pinning), local files and values,
and what a task's job gets."""

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_task import IMAGE, FakeBackend, RunningTransport

import nebius_serverless as ns
from nebius_serverless.core import session as _session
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
    _session.configure(project="project-1")
    yield
    _session.configure()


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


def double(x):
    return 2 * x


AWS = b"[default]\naws_secret_access_key = AWS_VALUE_42\n"


# --- constructing -----------------------------------------------------------


def test_a_secret_is_made_by_its_constructors() -> None:
    with pytest.raises(TypeError, match=r"from_file.*from_value"):
        ns.Secret()
    assert not hasattr(ns.Secret, "file") and not hasattr(ns.Secret, "value")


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


@pytest.mark.parametrize(
    ("at", "match"),
    [
        ("root/.aws/credentials", "absolute"),
        ("/root/../etc/passwd", "clean absolute"),
        ("/root/.aws/", "clean absolute"),
        ("/ns/creds", "under /ns"),
        ("/ns-task/runner.py", "under /ns-task"),
    ],
)
def test_a_file_path_in_the_job_is_checked(at, match) -> None:
    with pytest.raises(ns.ValidationError, match=match):
        ns.Secret.existing(name="aws", at=at)


# --- finding and pinning ----------------------------------------------------


def test_each_payload_key_is_given_by_its_pinned_version(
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


def test_a_name_or_id_is_pinned_when_resolved(stash: FakeStash) -> None:
    sid, first = stash.existing("hf", [Entry("HF_TOKEN", "a")])
    pinned = ns.Secret.existing(id=sid)
    assert pinned.resolve() == {"HF_TOKEN": first}
    stash.add_version(sid, [Entry("HF_TOKEN", "b")])
    assert pinned.resolve() == {"HF_TOKEN": first}


def test_a_secret_resolves_once_per_process(stash: FakeStash) -> None:
    stash.existing("hf", [Entry("HF_TOKEN", "a")])
    hf = ns.Secret.existing(name="hf")
    hf.resolve()
    before = len(stash.calls)
    hf.resolve()
    assert len(stash.calls) == before


def test_problems_are_named(stash: FakeStash) -> None:
    with pytest.raises(ns.ValidationError, match="no secret nope"):
        ns.Secret.existing(name="nope").resolve()
    stash.existing("odd", [Entry("token", "a"), Entry("not-an-env", "b")])
    with pytest.raises(ns.ValidationError, match="has the key 'not-an-env'"):
        ns.Secret.existing(name="odd").resolve()
    stash.existing("aws", [Entry("credentials", AWS)])
    with pytest.raises(ns.ValidationError, match="needs a task"):
        ns.Secret.existing(name="aws", at="/root/.aws/credentials").resolve()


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
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    _sid, mlflow = stash.existing(
        "mlflow",
        [
            Entry("MLFLOW_TRACKING_URI", "u"),
            Entry("MLFLOW_TRACKING_PASSWORD", "p"),
        ],
    )
    stash.existing("aws", [Entry("credentials", AWS)])
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.existing(name="mlflow"),
            ns.Secret.existing(name="aws", at="/root/.aws/credentials"),
        ],
    )
    task.submit(2)
    (body,) = transport.bodies
    assert _env_refs(body) == {
        "MLFLOW_TRACKING_URI": {"version_id": mlflow},
        "MLFLOW_TRACKING_PASSWORD": {"version_id": mlflow},
    }
    assert _files(body)["/root/.aws/credentials"] == AWS
    plain = [e for e in body["spec"]["environment_variables"] if "value" in e]
    assert all("AWS_VALUE_42" not in e["value"] for e in plain)


def test_a_task_record_holds_ids_and_a_flow_job_reads_the_files_itself(
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    from nebius_serverless.ui.output import call_progress

    stash.existing("hf", [Entry("HF_TOKEN", "hf_live")])
    stash.existing("aws", [Entry("credentials", AWS)])
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.existing(name="hf"),
            ns.Secret.existing(name="aws", at="/root/.aws/credentials"),
        ],
    )
    record = call_progress(
        quiet=True,
        logger_name="test",
        work=lambda p: task._record(
            p, backend, backend.ensure_bucket("p")[0], {}
        ),
    )
    text = json.dumps(record)
    assert "hf_live" not in text and "AWS_VALUE_42" not in text
    assert record["secrets"]["files"][0]["path"] == "/root/.aws/credentials"

    remote = Task._from_record(json.loads(text))
    remote.submit(3)
    (body,) = transport.bodies
    assert _files(body)["/root/.aws/credentials"] == AWS
    assert set(_env_refs(body)) == {"HF_TOKEN"}


def test_every_attempt_reads_the_same_pinned_file(
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    sid, _v = stash.existing("aws", [Entry("credentials", AWS)])
    secret = ns.Secret.existing(name="aws", at="/run/secrets/aws")
    task = ns.Task(double, image=ns.Image(IMAGE), secrets=[secret])
    task.submit(1)
    stash.add_version(sid, [Entry("credentials", b"[default]\nchanged\n")])
    task.submit(2)
    first, second = (_files(b)["/run/secrets/aws"] for b in transport.bodies)
    assert first == second == AWS  # this process keeps the version it pinned


@pytest.mark.parametrize(
    ("secrets", "match"),
    [
        (["mbsec-1"], "ns.Secret objects"),
        ("mbsec-1", "list of ns.Secret"),
        ({"HF_TOKEN": "mbsecver-9"}, "not a dict of ids"),
    ],
)
def test_a_task_checks_its_secrets_at_once(secrets, match) -> None:
    with pytest.raises(ns.ValidationError, match=match):
        ns.Task(double, image=ns.Image(IMAGE), secrets=secrets)


def test_two_files_at_one_path_are_refused() -> None:
    one = ns.Secret.existing(name="a", at="/run/secrets/a")
    two = ns.Secret.existing(name="b", at="/run/secrets/a")
    with pytest.raises(ns.ValidationError, match="Two secrets give the file"):
        ns.Task(double, image=ns.Image(IMAGE), secrets=[one, two])


def test_clashing_env_vars_are_refused_when_resolved(
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    stash.existing("one", [Entry("HF_TOKEN", "a")])
    stash.existing("two", [Entry("HF_TOKEN", "b")])
    both = [ns.Secret.existing(name="one"), ns.Secret.existing(name="two")]
    with pytest.raises(ns.ValidationError, match="Two secrets give the env"):
        ns.Task(double, image=ns.Image(IMAGE), secrets=both).submit(1)
    with pytest.raises(ns.ValidationError, match="both env and secrets"):
        ns.Task(
            double,
            image=ns.Image(IMAGE),
            secrets=[ns.Secret.existing(name="one")],
            env={"HF_TOKEN": "x"},
        ).submit(1)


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


def test_a_binary_entry_cannot_be_an_env_var(stash: FakeStash) -> None:
    stash.existing("blob", [Entry("BLOB", b"\x00\x01")])
    with pytest.raises(ns.ValidationError, match="as binary"):
        ns.Secret.existing(name="blob").resolve()


# --- local files and values (from_file, from_value) -------------------------

HF_ENV = "/var/run/ns/env/HF_TOKEN"


@pytest.fixture
def aws_file(tmp_path: Path) -> Path:
    path = tmp_path / "credentials"
    path.write_bytes(AWS)
    return path


def test_from_file_and_from_value_are_checked_at_once(
    tmp_path: Path, aws_file: Path
) -> None:
    with pytest.raises(ns.ValidationError, match="does not exist"):
        ns.Secret.from_file(tmp_path / "missing", at="/root/creds")
    with pytest.raises(ns.ValidationError, match="absolute path"):
        ns.Secret.from_file(aws_file, at="root/creds")
    with pytest.raises(ns.ValidationError, match="under /var/run/ns"):
        ns.Secret.from_file(aws_file, at="/var/run/ns/env/X")
    with pytest.raises(ns.ValidationError, match="nonempty text"):
        ns.Secret.from_value("", env="HF_TOKEN")
    with pytest.raises(ns.ValidationError, match="not an env var name"):
        ns.Secret.from_value(TOKEN, env="hf-token")
    with pytest.raises(ns.ValidationError, match="sets itself"):
        ns.Secret.from_value(TOKEN, env="NS_TASK_ATTEMPT")
    with pytest.raises(ns.ValidationError, match="64 KiB"):
        ns.Secret.from_value("x" * (64 * 1024 + 1), env="BIG")


def test_a_value_is_never_shown(aws_file: Path) -> None:
    secret = ns.Secret.from_value(TOKEN, env="HF_TOKEN")
    assert repr(secret) == "Secret.from_value(env='HF_TOKEN')"
    assert TOKEN not in repr(secret._resolve(None, "p", None))
    with pytest.raises(ns.ValidationError, match="needs a task"):
        secret.resolve()
    shown = repr(ns.Secret.from_file(aws_file, at="/root/.aws/credentials"))
    assert shown == (
        f"Secret.from_file({str(aws_file)!r}, at='/root/.aws/credentials')"
    )


def test_a_task_job_gets_local_secrets_as_injected_files(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    aws_file: Path,
) -> None:
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.from_file(aws_file, at="/root/.aws/credentials"),
            ns.Secret.from_value(TOKEN, env="HF_TOKEN"),
        ],
    )
    task.submit(2)
    (body,) = transport.bodies
    files = _files(body)
    assert files["/root/.aws/credentials"] == AWS
    assert files[HF_ENV] == TOKEN.encode()
    # Nothing in SecretStash, nothing in the job's env or the bucket.
    assert stash.calls == []
    assert _env_refs(body) == {}
    assert TOKEN not in json.dumps(body["spec"].get("environment_variables"))
    stored = b"".join(p.read_bytes() for p in backend.root.rglob("*.json"))
    assert TOKEN.encode() not in stored and b"AWS_VALUE_42" not in stored


def test_a_local_file_is_read_when_each_job_is_created(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    aws_file: Path,
) -> None:
    secret = ns.Secret.from_file(aws_file, at="/run/secrets/aws")
    task = ns.Task(double, image=ns.Image(IMAGE), secrets=[secret])
    task.submit(1)
    aws_file.write_bytes(b"[default]\nrotated\n")
    task.submit(2)
    first, second = (_files(b)["/run/secrets/aws"] for b in transport.bodies)
    assert (first, second) == (AWS, b"[default]\nrotated\n")


def test_a_value_clashing_with_another_secret_is_refused(
    stash: FakeStash, backend: FakeBackend, transport: RunningTransport
) -> None:
    with pytest.raises(ns.ValidationError, match="env var HF_TOKEN"):
        ns.Task(
            double,
            image=ns.Image(IMAGE),
            secrets=[
                ns.Secret.from_value("a", env="HF_TOKEN"),
                ns.Secret.from_value("b", env="HF_TOKEN"),
            ],
        )
    stash.existing("hf", [Entry("HF_TOKEN", "stored")])
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.existing(name="hf"),
            ns.Secret.from_value(TOKEN, env="HF_TOKEN"),
        ],
    )
    with pytest.raises(ns.ValidationError, match="env var HF_TOKEN"):
        task.submit(1)
    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        env={"HF_TOKEN": "plain"},
        secrets=[ns.Secret.from_value(TOKEN, env="HF_TOKEN")],
    )
    with pytest.raises(ns.ValidationError, match="both env and secrets"):
        task.submit(1)


def test_a_record_holds_relay_keys_and_a_flow_job_reads_its_own_files(
    stash: FakeStash,
    backend: FakeBackend,
    transport: RunningTransport,
    aws_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nebius_serverless.secrets import secret as secret_module
    from nebius_serverless.ui.output import call_progress

    task = ns.Task(
        double,
        image=ns.Image(IMAGE),
        secrets=[
            ns.Secret.from_file(aws_file, at="/root/.aws/credentials"),
            ns.Secret.from_value(TOKEN, env="HF_TOKEN"),
        ],
    )
    relay: dict[str, bytes] = {}
    record = call_progress(
        quiet=True,
        logger_name="test",
        work=lambda p: task._record(
            p, backend, backend.ensure_bucket("p")[0], relay
        ),
    )
    text = json.dumps(record)
    assert TOKEN not in text and "AWS_VALUE_42" not in text
    assert str(aws_file) not in text
    assert sorted(relay.values()) == sorted([AWS, TOKEN.encode()])
    # A key is not the plain hash of the content.
    plain = {hashlib.sha256(c).hexdigest()[:32] for c in relay.values()}
    assert not plain & set(relay)
    # In the flow job, the relay keys are files of its own.
    folder = tmp_path / "relay"
    folder.mkdir()
    for key, content in relay.items():
        (folder / key).write_bytes(content)
    monkeypatch.setattr(secret_module, "RELAY_DIR", str(folder))
    remote = Task._from_record(json.loads(text))
    remote.submit(3)
    (body,) = transport.bodies
    assert _files(body)["/root/.aws/credentials"] == AWS
    assert _files(body)[HF_ENV] == TOKEN.encode()


def test_the_job_runner_and_script_set_values_as_env_vars(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    from nebius_serverless.tasks import runtime

    folder = tmp_path / "env"
    folder.mkdir()
    (folder / "HF_TOKEN").write_text(TOKEN)
    (folder / "MULTI").write_text("a b\nc")
    sys.path.insert(0, str(Path(runtime.__file__).parent))
    try:
        import runner
    finally:
        sys.path.pop(0)
    assert runner.ENV_DIR == runtime.ENV_DIR
    env = dict(os.environ)
    try:
        runner.set_secret_env(str(folder))
        assert os.environ["HF_TOKEN"] == TOKEN
        assert os.environ["MULTI"] == "a b\nc"
    finally:
        os.environ.clear()
        os.environ.update(env)
    script = runtime.bash_script('echo "$HF_TOKEN|$MULTI"', {}, "k", None)
    assert f"for __ns_f in {runtime.ENV_DIR}/*; do" in script
    start = script.index("for __ns_f")
    loop = script[start : script.index("\ndone", start) + 5]
    shown = subprocess.run(
        [
            "bash",
            "-c",
            loop.replace(runtime.ENV_DIR, str(folder))
            + '\necho "$HF_TOKEN|$MULTI"',
        ],
        capture_output=True,
        text=True,
        env={},
    )
    assert shown.stdout == f"{TOKEN}|a b\nc\n"


def test_a_token_inside_a_json_login_file_is_hidden_in_errors() -> None:
    login = {
        "auths": {"cr.test": {"username": "iam", "password": "TOK-123456"}}
    }
    body = {
        "spec": {
            "injected_files": [
                {
                    "container_path": "/kaniko/.docker/config.json",
                    "content": json.dumps(login, indent=2).encode(),
                }
            ]
        }
    }
    assert "TOK-123456" in _secret_values(body)


def test_a_secret_another_submit_created_first_is_reused() -> None:
    from nebius_serverless.errors import TransportError
    from nebius_serverless.secrets.secret import _store

    stash = FakeStash()
    created = stash.create

    def racing(project, name, description, entries):  # type: ignore[no-untyped-def]
        created(project, name, description, entries)  # the other submit
        raise TransportError("exists", status_code="ALREADY_EXISTS")

    stash.create = racing  # type: ignore[method-assign]
    secret_id, version = _store(
        stash, "project-1", "ns-flow-x", [Entry("X", "1")], None
    )
    assert stash.secrets[secret_id]["primary"] == version  # the same value


def test_command_tasks_get_a_value_byte_for_byte(tmp_path: Path) -> None:
    """Like the Python runner: trailing newlines are kept."""
    import subprocess

    from nebius_serverless.tasks.runtime import env_load_lines

    (tmp_path / "MY_VALUE").write_bytes(b"a\nb\n\n")
    script = "\n".join(
        ["set -e", *env_load_lines(str(tmp_path)), 'printf "%s" "$MY_VALUE"']
    )
    done = subprocess.run(
        ["bash", "-c", script], capture_output=True, check=True
    )
    assert done.stdout == b"a\nb\n\n"
