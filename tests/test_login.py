"""ns.login: you, or a service account whose key is in sa-key-<name>."""

import json
import os
import stat
import warnings
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_secret import FakeStash

import nebius_serverless as ns
from nebius_serverless.core import account as account_module
from nebius_serverless.core import push as push_module
from nebius_serverless.core import session as session_module
from nebius_serverless.secrets import session as secret_session
from nebius_serverless.secrets import stash as stash_module
from nebius_serverless.secrets.stash import Entry
from nebius_serverless.tasks import driver as driver_module

REAL_KEY_EXPIRY = secret_session._key_expiry
SA_ID = "serviceaccount-e00pipeline"
KEY = json.dumps(
    {
        "subject-credentials": {
            "type": "JWT",
            "alg": "RS256",
            "private-key": "-----BEGIN PRIVATE KEY-----\n...",
            "kid": "publickey-e00key",
            "iss": SA_ID,
            "sub": SA_ID,
        }
    }
)
USER = {"kind": "user", "id": "useraccount-e00me", "name": "me", "email": None}
LAUNCHER = object()  # the SDK of the person who signed in as the account


class Nebius:
    """Who Nebius says the credentials are: you, or the key's account."""

    def __init__(self) -> None:
        self.sa = {
            "kind": "service_account",
            "id": SA_ID,
            "name": "perfect-pipeline",
            "email": None,
            "project": "project-sa",
        }
        self.user_rejected = 0
        self.signed_in: list[str | None] = []

    def account(self, sdk: object) -> dict[str, object]:
        if sdk is LAUNCHER:
            return dict(USER)
        if session_module.settings().identity is not None:
            return dict(self.sa)
        if self.user_rejected:
            self.user_rejected -= 1
            raise ns.AccessError("Nebius did not accept these credentials.")
        return dict(USER)


@pytest.fixture(autouse=True)
def nebius(monkeypatch: pytest.MonkeyPatch) -> Iterator[Nebius]:
    fake = Nebius()
    session_module.configure(project="project-1")
    monkeypatch.setattr(session_module, "get_sdk", _get_sdk_checked)
    monkeypatch.setattr(session_module, "_open", lambda *a: LAUNCHER)
    # The fakes cannot read a key: say it has no expiry.
    monkeypatch.setattr(
        secret_session, "_key_expiry", lambda kid: (None, True)
    )
    monkeypatch.setattr(
        push_module, "check", lambda project: "service account image-pusher"
    )
    monkeypatch.setattr(account_module, "_account", fake.account)
    monkeypatch.setattr(
        account_module,
        "cli_sign_in",
        lambda profile: fake.signed_in.append(profile),
    )
    yield fake
    session_module.configure()


def _get_sdk_checked(profile: str | None) -> object:
    """get_sdk's own check of a per-call profile, without opening an SDK."""
    current = session_module.settings()
    if profile is not None and current.identity is not None:
        raise ns.ValidationError("acts as a service account")
    return object()


@pytest.fixture
def stash(monkeypatch: pytest.MonkeyPatch) -> FakeStash:
    fake = FakeStash()
    monkeypatch.setattr(stash_module, "stash", lambda profile: fake)
    return fake


def _key_secret(stash: FakeStash, entries: list[Entry] | None = None) -> str:
    _sid, version = stash.existing(
        "sa-key-perfect-pipeline", entries or [Entry("key", KEY)]
    )
    return version


# --- as you -----------------------------------------------------------------


def test_login_as_you_signs_in_with_the_cli_only_when_needed(
    nebius: Nebius,
) -> None:
    assert ns.login(quiet=True)["account"]["kind"] == "user"
    assert nebius.signed_in == []
    nebius.user_rejected = 1  # an expired login
    ns.login(profile="work", quiet=True)
    assert nebius.signed_in == ["work"]


# --- as a service account ---------------------------------------------------


def test_login_reads_the_key_and_acts_as_the_service_account(
    stash: FakeStash,
) -> None:
    version = _key_secret(stash)
    found = ns.login(service_account="perfect-pipeline", quiet=True)
    assert found["account"]["kind"] == "service_account"
    assert found["auth"] == {
        "source": "service_account",
        "detail": "sa-key-perfect-pipeline",
    }
    current = session_module.settings()
    assert current.key_version == version  # pinned for flow jobs
    assert current.project == "project-sa"  # the account's own project
    assert current.credentials_file.read_text() == KEY
    assert stat.S_IMODE(current.credentials_file.stat().st_mode) == 0o600


def test_project_overrides_the_accounts_own(stash: FakeStash) -> None:
    _key_secret(stash)
    ns.login(
        service_account="perfect-pipeline", project="project-1", quiet=True
    )
    assert session_module.settings().project == "project-1"


def test_login_without_a_service_account_is_you_again(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    assert ns.login(quiet=True)["account"]["kind"] == "user"
    assert session_module.settings().identity is None


@pytest.mark.parametrize(
    ("entries", "match"),
    [
        (None, "no key secret sa-key-perfect-pipeline in project project-1"),
        ([Entry("a", "1"), Entry("b", "2")], "must hold one entry"),
        ([Entry("key", "not json")], "does not hold a service-account key"),
    ],
)
def test_a_missing_or_wrong_key_secret_is_named(
    stash: FakeStash, entries: list[Entry] | None, match: str
) -> None:
    if entries is not None:
        _key_secret(stash, entries)
    with pytest.raises(ns.ValidationError, match=match):
        ns.login(service_account="perfect-pipeline", quiet=True)


def test_a_key_of_another_account_or_name_is_refused(
    stash: FakeStash, nebius: Nebius
) -> None:
    _key_secret(stash)
    nebius.sa["id"] = "serviceaccount-e00other"
    with pytest.raises(ns.AccessError, match="does not sign in as"):
        ns.login(service_account="perfect-pipeline", quiet=True)
    nebius.sa["id"] = SA_ID
    nebius.sa["name"] = "renamed"
    with pytest.raises(ns.AccessError, match="belongs to the service account"):
        ns.login(service_account="perfect-pipeline", quiet=True)
    # A refused key leaves the process as you.
    assert session_module.settings().identity is None
    assert session_module.settings().project == "project-1"


def test_configure_sets_defaults_and_keeps_who_you_are(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    ns.configure(project="project-other")
    current = session_module.settings()
    assert current.project == "project-other"
    assert current.identity == ("service_account", "sa-key-perfect-pipeline")
    ns.configure()
    assert session_module.settings().identity is not None


def test_a_per_call_profile_is_refused_while_acting_as_a_service_account(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    with pytest.raises(ns.ValidationError, match="service account"):
        session_module.get_sdk("work")


def test_a_key_that_expires_soon_warns(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nebius.api.nebius.iam import v1 as iam

    soon = datetime.now(timezone.utc) + timedelta(days=5)

    class Keys:
        def __init__(self, sdk: object) -> None:
            pass

        def get(self, request: object) -> object:
            key = SimpleNamespace(spec=SimpleNamespace(expires_at=soon))
            return SimpleNamespace(wait=lambda: key)

    monkeypatch.setattr(iam, "AuthPublicKeyServiceClient", Keys)
    monkeypatch.setattr(secret_session, "_key_expiry", REAL_KEY_EXPIRY)
    _key_secret(stash)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ns.login(service_account="perfect-pipeline", quiet=True)
    assert any("rotate it" in str(item.message) for item in caught)


# --- handing the identity to a flow job ------------------------------------


def _identity(stash: FakeStash | None = None) -> tuple[dict, tuple]:
    driver = SimpleNamespace(operation="PrefectFlow")
    return driver_module.Driver._identity_refs(  # type: ignore[arg-type]
        driver, "project-1", None, None
    )


def _refs(stash: FakeStash | None = None) -> dict[str, str]:
    return _identity(stash)[0]


def _personal(monkeypatch: pytest.MonkeyPatch) -> None:
    """As after ns.login(use_personal_token=True)."""
    import dataclasses

    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(
            session_module.settings(), use_personal_token=True
        ),
    )


def test_a_flow_job_gets_the_key_version_by_reference(
    stash: FakeStash,
) -> None:
    version = _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    created = [c for c in stash.calls if c.startswith("create")]
    assert _refs() == {driver_module.KEY_ENV: version}
    # Nothing new was stored: the key is referenced, not copied.
    assert [c for c in stash.calls if c.startswith("create")] == created


def test_a_flow_job_is_refused_when_its_creator_cannot_read_the_key(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)

    def denied(secret_id: str, version_id: str | None) -> object:
        raise ns.AccessError("denied")

    monkeypatch.setattr(stash, "payload", denied)
    with pytest.raises(ns.AccessError, match="cannot read its own key"):
        _refs()


def test_a_flow_job_started_as_you_is_refused_by_default(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    with pytest.raises(ns.ValidationError, match="off by default"):
        _identity()
    assert stash.secrets == {}


def test_with_personal_token_the_flow_job_gets_your_token_as_a_file(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    _personal(monkeypatch)
    refs, local = _identity()
    assert refs == {}
    assert [(item.kind, item.env) for item in local] == [
        ("value", "NEBIUS_IAM_TOKEN")
    ]
    assert "tok" not in repr(local)
    assert stash.secrets == {}  # no ns-flow-token-* secret any more


def test_a_dry_run_says_who_would_create_the_job(stash: FakeStash) -> None:
    job = ns.Job(command=["true"], image="busybox:1.37", timeout="10m")
    assert job.dry_run()["created_as"]["source"] == "profile"
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    assert job.dry_run()["created_as"] == {
        "source": "service_account",
        "detail": "sa-key-perfect-pipeline",
    }


def test_a_key_stored_as_binary_cannot_be_handed_to_a_flow_job(
    stash: FakeStash,
) -> None:
    _key_secret(stash, [Entry("key", KEY.encode())])
    ns.login(service_account="perfect-pipeline", quiet=True)  # fine here
    with pytest.raises(ns.ValidationError, match="stores the key as binary"):
        _refs()


def test_the_key_secrets_name_is_refused_as_the_account(
    stash: FakeStash,
) -> None:
    with pytest.raises(ns.ValidationError, match="the account's name"):
        ns.login(service_account="sa-key-perfect-pipeline", quiet=True)


# --- two identities: run as the account, push as the person ---------------


def test_images_are_pushed_through_the_person_who_signed_in(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    found = ns.login(service_account="perfect-pipeline", quiet=True)
    assert found["account"]["kind"] == "service_account"  # jobs
    assert found["push"]["kind"] == "user"  # image builds
    assert session_module.push_sdk() is LAUNCHER
    assert session_module.settings().launcher == session_module.Launcher()


def test_as_you_jobs_and_pushes_are_the_same_account() -> None:
    found = ns.login(quiet=True)
    assert "push" not in found
    assert session_module.push_sdk() is not LAUNCHER


def test_login_fails_when_images_could_not_be_pushed(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(project: str) -> str:
        raise ns.AccessError("me cannot push as image-pusher")

    monkeypatch.setattr(push_module, "check", refused)
    _key_secret(stash)
    with pytest.raises(ns.AccessError, match="cannot push as image-pusher"):
        ns.login(service_account="perfect-pipeline", quiet=True)
    # The process stays you, as after a key that does not check out.
    assert session_module.settings().identity is None
    with pytest.raises(ns.AccessError, match="cannot push"):
        ns.login(quiet=True)


def test_login_names_the_push_account_and_whoami_shows_it(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str | None] = []

    def check(project: str) -> str:
        asked.append(push_module.pusher_name())
        return "service account team-pusher (key in sa-key-team-pusher)"

    monkeypatch.setattr(push_module, "check", check)
    _key_secret(stash)
    found = ns.login(
        service_account="perfect-pipeline",
        image_pusher="team-pusher",
        quiet=True,
    )
    assert asked == ["team-pusher"]
    assert found["image_pusher"].startswith("service account team-pusher")
    ns.configure(project="project-other")  # keeps it
    assert session_module.settings().image_pusher == "team-pusher"


def test_image_pusher_none_turns_builds_off() -> None:
    ns.login(image_pusher=None, quiet=True)
    assert push_module.pusher_name() is None
    with pytest.raises(ns.AccessError, match="builds are off"):
        push_module.mint(None, "project-1")


@pytest.mark.parametrize("bad", ["", "sa-key-image-pusher", 3])
def test_a_bad_image_pusher_is_refused(bad: object) -> None:
    with pytest.raises(ns.ValidationError, match="image_pusher"):
        ns.login(image_pusher=bad, quiet=True)  # type: ignore[arg-type]


def test_a_flow_job_is_refused_when_the_key_expires_before_its_timeout(
    stash: FakeStash,
) -> None:
    version = _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    soon = datetime.now(timezone.utc) + timedelta(hours=5)
    current = session_module.settings()
    session_module.configure(
        credentials_file=current.credentials_file,
        project=current.project,
        identity=current.identity,
        key_version=current.key_version,
        key_expires=soon,
    )
    driver = SimpleNamespace(operation="PrefectFlow")
    refs = driver_module.Driver._identity_refs  # type: ignore[arg-type]
    with pytest.raises(ns.ValidationError, match="The key in sa-key"):
        refs(driver, "project-1", None, None, 24 * 3600)
    assert refs(driver, "project-1", None, None, 3600) == (
        {driver_module.KEY_ENV: version},
        (),
    )


def test_a_flow_job_as_you_is_refused_when_the_token_ends_first(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    soon = datetime.now(timezone.utc) + timedelta(hours=11)
    monkeypatch.setattr(
        driver_module, "access_token_expiry", lambda profile: soon
    )
    _personal(monkeypatch)
    driver = SimpleNamespace(operation="PrefectFlow")
    refs = driver_module.Driver._identity_refs  # type: ignore[arg-type]
    with pytest.raises(ns.ValidationError, match="The access token"):
        refs(driver, "project-1", None, None, 24 * 3600)
    found, local = refs(driver, "project-1", None, None, 3 * 3600)
    assert found == {} and [item.env for item in local] == ["NEBIUS_IAM_TOKEN"]


def test_a_flow_run_here_as_you_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        driver_module, "access_token_expiry", lambda profile: None
    )
    with pytest.warns(UserWarning) as caught:
        driver_module.warn_without_service_account(None)
    message = str(caught[0].message)
    assert "runs here as me (useraccount-e00me)" in message
    assert "about 12 hours from sign-in" in message
    assert 'ns.login(service_account="<name>")' in message


def test_flows_run_as_a_service_account_do_not_warn(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        driver_module.warn_without_service_account(None)


def test_personal_token_warns_once_at_login_and_not_with_a_service_account(
    stash: FakeStash,
) -> None:
    with pytest.warns(UserWarning, match="Personal token mode"):
        ns.login(use_personal_token=True, quiet=True)
    assert session_module.settings().use_personal_token is True
    # A flow run here still warns: its later tasks fail when the login ends.
    with pytest.warns(UserWarning, match="runs here as"):
        driver_module.warn_without_service_account(None)
    with pytest.raises(ns.ValidationError, match="Pass one of them"):
        ns.login(service_account="perfect-pipeline", use_personal_token=True)
    ns.login(quiet=True)
    assert session_module.settings().use_personal_token is False


def test_the_push_check_uses_the_project_builds_would_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No project set: the check asks about the CLI profile's project,
    never an empty one."""
    from nebius_serverless.core import profile as profile_module

    asked: list[str] = []
    monkeypatch.setattr(
        push_module, "check", lambda project: asked.append(project) or "ok"
    )
    monkeypatch.setattr(
        profile_module,
        "resolve_location",
        lambda **kw: (kw["project"] or "project-from-profile", "eu-north1"),
    )
    session_module.configure()  # no project anywhere in the session
    found = ns.login(quiet=True)
    assert asked == ["project-from-profile"]
    assert session_module.settings().project is None  # not pinned
    assert found["image_pusher"] == "ok"


def test_without_any_project_the_login_skips_the_push_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nebius_serverless.core import profile as profile_module

    def no_project(**kw: object) -> tuple[str, str]:
        raise ns.ValidationError("No project: pass project=.")

    asked: list[str] = []
    monkeypatch.setattr(
        push_module, "check", lambda p: asked.append(p) or "ok"
    )
    monkeypatch.setattr(profile_module, "resolve_location", no_project)
    session_module.configure()
    found = ns.login(quiet=True)
    assert asked == []
    assert "image_pusher" not in found


def test_a_key_whose_expiry_cannot_be_read_warns(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        secret_session, "_key_expiry", lambda kid: (None, False)
    )
    _key_secret(stash)
    with pytest.warns(UserWarning, match="Could not read when"):
        ns.login(service_account="perfect-pipeline", quiet=True)


def test_a_failed_login_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(project: str) -> str:
        raise ns.AccessError("cannot push")

    monkeypatch.setattr(push_module, "check", refused)
    before = session_module.settings()
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # and no personal-token warning
        with pytest.raises(ns.AccessError, match="cannot push"):
            ns.login(use_personal_token=True, quiet=True)
    assert session_module.settings() == before
    assert session_module.settings().use_personal_token is False


def test_after_a_service_account_your_login_goes_back_to_your_project(
    stash: FakeStash,
) -> None:
    _key_secret(stash)
    assert session_module.settings().project == "project-1"
    ns.login(service_account="perfect-pipeline", quiet=True)
    assert session_module.settings().project == "project-sa"
    ns.login(quiet=True)
    assert session_module.settings().project == "project-1"


def test_key_files_do_not_pile_up_or_outlive_a_refused_key(
    stash: FakeStash, nebius: Nebius
) -> None:
    before = list(secret_session._key_folders)
    _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    ns.login(service_account="perfect-pipeline", quiet=True)
    # Only the key in use is on disk.
    mine = [f for f in secret_session._key_folders if f not in before]
    assert len(mine) == 1 and mine[0].exists()
    nebius.sa["id"] = "serviceaccount-e00other"
    with pytest.raises(ns.AccessError, match="does not sign in as"):
        ns.login(service_account="perfect-pipeline", quiet=True)
    # The refused key's file is gone; the process is you again.
    assert [f for f in secret_session._key_folders if f not in before] == mine


def test_a_forked_child_does_not_remove_its_parents_key_file(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "ns-key-x"
    folder.mkdir()
    secret_session._remove_if_mine(folder, owner=-1)  # another process
    assert folder.exists()
    secret_session._remove_if_mine(folder, owner=os.getpid())
    assert not folder.exists()


def test_a_flow_job_is_told_the_key_version_only_as_a_service_account(
    stash: FakeStash,
) -> None:
    assert driver_module.identity_env() == {}
    version = _key_secret(stash)
    ns.login(service_account="perfect-pipeline", quiet=True)
    assert driver_module.identity_env() == {
        driver_module.KEY_VERSION_ENV: version
    }
