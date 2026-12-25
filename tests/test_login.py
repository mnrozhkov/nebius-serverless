"""ns.login: the pipeline service account, with keys made at the login, or
you with use_personal_token=True."""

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
from nebius_serverless.core import keys as keys_module
from nebius_serverless.core import push as push_module
from nebius_serverless.core import session as session_module
from nebius_serverless.secrets import session as secret_session
from nebius_serverless.secrets import stash as stash_module
from nebius_serverless.tasks import driver as driver_module

SA_ID = "serviceaccount-e00pipeline"
PUSHER_ID = "serviceaccount-e00pusher"

P = "project-1"
USER = {"kind": "user", "id": "useraccount-e00me", "name": "me", "email": None}
LAUNCHER = object()  # the SDK of the person who signed in as the account
YOU = object()  # the SDK in use


def _key_text(kid: str, account_id: str) -> str:
    return json.dumps({"subject-credentials": {"kid": kid, "sub": account_id}})


class Nebius:
    """Who Nebius says the credentials are: you, or the key's account."""

    def __init__(self) -> None:
        self.sa = {
            "kind": "service_account",
            "id": SA_ID,
            "name": "ns-pipeline",
            "email": None,
            "project": "project-sa",
        }
        self.accounts = {"ns-pipeline": SA_ID, "image-pusher": PUSHER_ID}
        self.unknown: set[str] = set()  # lookups that fail
        self.refuses: set[str] = set()  # accounts you may make no key for
        self.rejects: set[str] = set()  # accounts whose keys do not work
        self.made: list[tuple[str, str, timedelta]] = []  # id, name, lasts
        self.deleted: list[str] = []
        self.user_rejected = 0
        self.signed_in: list[str | None] = []

    def find(self, sdk: object, project: str, name: str) -> object:
        if name in self.unknown:
            return push_module.Account(None, "UNAVAILABLE", known=False)
        found = self.accounts.get(name)
        if found is None:
            return push_module.Account(None, f"no {name}")
        return push_module.Account(found, home="project-accounts")

    def make_key(
        self,
        sdk: object,
        project: str,
        account_id: str,
        name: str,
        lasts: timedelta,
    ) -> keys_module.NewKey:
        assert sdk is YOU  # made as the person
        assert project == "project-accounts"  # where the account is
        if name in self.refuses:
            raise ns.AccessError(f"You may not make a key for {name}")
        kid = f"publickey-e00key{len(self.made)}"
        self.made.append((kid, name, lasts))
        text = _key_text(kid, account_id)
        return keys_module.NewKey(
            kid, text, datetime.now(timezone.utc) + lasts
        )

    def key_token(self, path: Path, wait: bool = False) -> tuple[str, None]:
        owner = json.loads(path.read_text())["subject-credentials"]["sub"]
        if owner in {self.accounts.get(name) for name in self.rejects}:
            raise ns.AccessError("Nebius does not accept the temporary key.")
        return "tok", None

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
    monkeypatch.setattr(push_module, "find_account", fake.find)
    monkeypatch.setattr(keys_module, "make_key", fake.make_key)
    monkeypatch.setattr(keys_module, "key_token", fake.key_token)
    monkeypatch.setattr(
        keys_module, "delete_key", lambda sdk, kid: fake.deleted.append(kid)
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
    return YOU


@pytest.fixture
def stash(monkeypatch: pytest.MonkeyPatch) -> FakeStash:
    fake = FakeStash()
    monkeypatch.setattr(stash_module, "stash", lambda profile: fake)
    return fake


def _me(project: str | None = "project-1", **kwargs: object) -> dict:
    """Sign in as the person (personal token mode), without its warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ns.login(project, use_personal_token=True, quiet=True, **kwargs)  # type: ignore[arg-type]


# --- as you -----------------------------------------------------------------


def test_login_as_you_signs_in_with_the_cli_only_when_needed(
    nebius: Nebius,
) -> None:
    assert _me()["account"]["kind"] == "user"
    assert nebius.signed_in == []


def test_an_expired_cli_login_is_signed_in_again(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile_gives(monkeypatch, P)
    nebius.user_rejected = 1  # an expired login
    _me(None, profile="work")
    assert nebius.signed_in == ["work"]


# --- as a service account ---------------------------------------------------


def test_login_makes_two_keys_and_acts_as_the_pipeline_account(
    nebius: Nebius, stash: FakeStash
) -> None:
    found = ns.login(P, quiet=True)
    assert found["account"]["name"] == "ns-pipeline"
    assert found["auth"]["detail"] == "a temporary key"
    assert found["image_pusher"].startswith("service account image-pusher")
    assert [(name, lasts) for _, name, lasts in nebius.made] == [
        # An hour more, so that a 72 h flow submitted after it fits.
        ("ns-pipeline", timedelta(hours=73)),
        ("image-pusher", timedelta(hours=2)),
    ]
    current = session_module.settings()
    assert current.project == P  # the project of the login, always
    for path, owner in (
        (current.credentials_file, SA_ID),
        (current.pusher_file, PUSHER_ID),
    ):
        assert path is not None and owner in path.read_text()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stash.calls == []  # nothing goes through SecretStash


def test_the_lifetimes_can_be_chosen(nebius: Nebius) -> None:
    ns.login(P, pipeline_key_expiry="12h", pusher_key_expiry=600, quiet=True)
    assert [lasts for *_, lasts in nebius.made] == [
        timedelta(hours=13),
        timedelta(minutes=10),
    ]
    for bad in ("soon", 0, -5, None):
        with pytest.raises(ns.ValidationError, match="pusher_key_expiry is a"):
            ns.login(P, pusher_key_expiry=bad, quiet=True)  # type: ignore[arg-type]


def test_the_same_login_again_does_nothing_while_its_keys_last(
    nebius: Nebius,
) -> None:
    ns.login(P, quiet=True)
    before = session_module.settings()
    ns.login(P, quiet=True)  # a notebook cell run twice
    assert session_module.settings() == before and len(nebius.made) == 2
    now = datetime.now(timezone.utc)
    # The push key ended: the same call makes new keys.
    session_module.update(pusher_expires=now - timedelta(minutes=1))
    ns.login(P, quiet=True)
    assert len(nebius.made) == 4
    # So does a pipeline key that a 72 h flow no longer fits in.
    session_module.update(key_expires=now + timedelta(hours=71))
    ns.login(P, quiet=True)
    assert len(nebius.made) == 6


@pytest.mark.parametrize(
    ("trouble", "match", "deleted"),
    [
        ("refuses ns-pipeline", "may not make a key for ns-pipeline", 0),
        ("refuses image-pusher", "may not make a key for image-pusher", 1),
        ("rejects ns-pipeline", "does not accept the temporary key", 1),
        ("rejects image-pusher", "does not accept the temporary key", 2),
        ("unknown ns-pipeline", "Could not look up ns-pipeline", 0),
        ("unknown image-pusher", "Could not look up image-pusher", 0),
    ],
)
def test_a_login_that_fails_changes_nothing_and_leaves_no_key(
    nebius: Nebius, trouble: str, match: str, deleted: int
) -> None:
    ns.login(P, quiet=True)  # an earlier login, that must keep working
    before = session_module.settings()
    folders = list(secret_session._key_folders)
    nebius.made.clear()
    what, name = trouble.split()
    getattr(nebius, what).add(name)
    with pytest.raises(ns.AccessError, match=match):
        ns.login("project-other", quiet=True)
    assert session_module.settings() == before
    assert secret_session._key_folders == folders
    assert all(folder.exists() for folder in folders)
    assert nebius.deleted == [kid for kid, *_ in nebius.made]
    assert len(nebius.deleted) == deleted


def test_a_project_without_the_pipeline_account_says_what_to_do(
    nebius: Nebius,
) -> None:
    del nebius.accounts["ns-pipeline"]
    before = session_module.settings()
    with pytest.raises(
        ns.ValidationError, match="not set up for ns-pipeline"
    ) as got:
        ns.login(P, quiet=True)
    assert "new_project.sh" in (got.value.recovery or "")
    assert "use_personal_token=True" in (got.value.recovery or "")
    assert session_module.settings() == before and nebius.made == []


def test_without_the_push_account_only_images_are_refused(
    nebius: Nebius,
) -> None:
    del nebius.accounts["image-pusher"]
    found = ns.login(P, quiet=True)
    assert found["account"]["name"] == "ns-pipeline"
    assert found["image_pusher"].startswith("nobody: no image-pusher")
    with pytest.raises(ns.AccessError):
        push_module.mint(None, P)


def test_a_new_login_replaces_the_old_one(stash: FakeStash) -> None:
    folders = list(secret_session._key_folders)
    assert ns.login(P, quiet=True)["account"]["kind"] == "service_account"
    first = session_module.settings().credentials_file
    assert first is not None and first.exists()
    # As you now: the old login's key file is removed, and its project
    # (the service account's own) is not kept.
    assert _me()["account"]["kind"] == "user"
    current = session_module.settings()
    assert current.identity is None and current.project == P
    assert current.use_personal_token is True
    assert not first.exists()
    assert secret_session._key_folders == []
    # And the pipeline account again, with a new key file.
    found = ns.login(P, quiet=True)
    assert found["account"]["kind"] == "service_account"
    assert session_module.settings().use_personal_token is False
    mine = [f for f in secret_session._key_folders if f not in folders]
    assert len(mine) == 2 and all(f.exists() for f in mine)


def test_a_per_call_profile_is_refused_while_acting_as_a_service_account(
    stash: FakeStash,
) -> None:
    ns.login(P, quiet=True)
    with pytest.raises(ns.ValidationError, match="service account"):
        session_module.get_sdk("work")


# --- handing the identity to a flow job ------------------------------------


def _identity(timeout: float | None = None) -> tuple[ns.Secret, ...]:
    driver = SimpleNamespace(operation="PrefectFlow")
    return driver_module.Driver._identity_secrets(driver, None, timeout)  # type: ignore[arg-type]


def test_a_flow_job_gets_the_logins_key_as_a_file(stash: FakeStash) -> None:
    ns.login(P, quiet=True)
    (item,) = _identity(72 * 3600)  # the default key fits a 72 h flow
    assert (item.kind, item.env) == ("value", driver_module.KEY_ENV)
    path = session_module.settings().credentials_file
    assert path is not None
    sent = item._resolve(None, P, None)
    assert path.read_text().encode() in [f.value for f in sent.local]
    assert "publickey" not in repr(item)
    assert stash.calls == []  # never stored


def test_a_flow_job_longer_than_the_key_is_refused() -> None:
    ns.login(P, pipeline_key_expiry="12h", quiet=True)
    assert _identity(12 * 3600)
    with pytest.raises(ns.ValidationError, match="The login's key") as caught:
        _identity(24 * 3600)
    assert "pipeline_key_expiry" in (caught.value.recovery or "")


def test_with_personal_token_the_flow_job_gets_your_token_as_a_file(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    soon = datetime.now(timezone.utc) + timedelta(hours=11)
    monkeypatch.setattr(
        driver_module, "access_token_expiry", lambda profile: soon
    )
    _personal(monkeypatch)
    local = _identity(3 * 3600)
    assert [(item.kind, item.env) for item in local] == [
        ("value", "NEBIUS_IAM_TOKEN")
    ]
    assert "tok" not in repr(local)
    assert stash.calls == []
    with pytest.raises(ns.ValidationError, match="The access token"):
        _identity(24 * 3600)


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


def test_a_flow_job_started_as_you_is_refused_by_default(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    with pytest.raises(ns.ValidationError, match="off by default"):
        _identity()
    assert stash.secrets == {}


def test_a_dry_run_says_who_would_create_the_job(stash: FakeStash) -> None:
    job = ns.Job(command=["true"], image="busybox:1.37", timeout="10m")
    assert job.dry_run()["created_as"]["source"] == "profile"
    ns.login(P, quiet=True)
    assert job.dry_run()["created_as"] == {
        "source": "service_account",
        "detail": "a temporary key",
    }


# --- two identities: run as the account, push as the person ---------------


def test_images_push_with_the_push_accounts_own_key() -> None:
    found = ns.login(P, quiet=True)
    assert found["account"]["kind"] == "service_account"  # jobs
    assert found["push"]["kind"] == "user"  # who signed in
    minted = push_module.mint(None, P)
    assert (minted.token, minted.who) == (
        "tok",
        "service account image-pusher",
    )


def test_as_you_jobs_and_pushes_are_the_same_account(nebius: Nebius) -> None:
    found = _me()
    assert "push" not in found and nebius.made == []
    assert session_module.push_sdk() is not LAUNCHER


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
    assert "ns.login(project=...) before submit" in message


def test_flows_run_as_a_service_account_do_not_warn(
    stash: FakeStash,
) -> None:
    ns.login(P, quiet=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        driver_module.warn_without_service_account(None)


def test_personal_token_warns_once_at_login(stash: FakeStash) -> None:
    with pytest.warns(UserWarning, match="Personal token mode"):
        ns.login(P, use_personal_token=True, quiet=True)
    assert session_module.settings().use_personal_token is True
    # A flow run here still warns: its later tasks fail when the login ends.
    with pytest.warns(UserWarning, match="runs here as"):
        driver_module.warn_without_service_account(None)
    # The same call again: nothing, and no second warning.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ns.login(P, use_personal_token=True, quiet=True)


def test_a_forked_child_does_not_remove_its_parents_key_file(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "ns-key-x"
    folder.mkdir()
    secret_session._remove_if_mine(folder, owner=-1)  # another process
    assert folder.exists()
    secret_session._remove_if_mine(folder, owner=os.getpid())
    assert not folder.exists()


def test_login_takes_no_account_names() -> None:
    with pytest.raises(TypeError):
        ns.login(P, service_account="ns-pipeline")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ns.login(P, image_pusher="image-pusher")  # type: ignore[call-arg]


def _profile_gives(
    monkeypatch: pytest.MonkeyPatch, project: str | None
) -> list[str | None]:
    """A CLI config whose profiles all name ``project`` (or none)."""
    from nebius_serverless.core import profile as profile_module

    asked: list[str | None] = []

    def load(profile: str | None = None, **kwargs: object) -> tuple[str, str]:
        asked.append(profile)
        if project is None:
            raise ns.ValidationError("Project or region is missing.")
        return project, "eu-north1"

    monkeypatch.setattr(session_module, "has_cli_config", lambda: True)
    monkeypatch.setattr(profile_module, "load_profile", load)
    session_module.configure()  # no project in the session
    return asked


def test_login_needs_a_project_or_a_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile_gives(monkeypatch, "project-1")
    before = session_module.settings()
    for kwargs in ({}, {"use_personal_token": True}):
        with pytest.raises(
            ns.ValidationError, match="needs project= or profile="
        ) as caught:
            ns.login(quiet=True, **kwargs)  # type: ignore[arg-type]
        assert 'ns.login(profile="name")' in (caught.value.recovery or "")
    assert session_module.settings() == before
    for bad in ("", "  ", 3):
        with pytest.raises(ns.ValidationError, match="profile is the name"):
            ns.login(profile=bad)  # type: ignore[arg-type]


def test_profile_runs_as_ns_pipeline_in_the_profiles_project(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _profile_gives(monkeypatch, "project-1")
    found = ns.login(profile="work", quiet=True)
    assert found["account"]["kind"] == "service_account"
    assert session_module.settings().project == "project-1"
    assert asked[0] == "work"  # the project came from that profile


def test_profile_selects_the_cli_profile_and_its_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _profile_gives(monkeypatch, "project-work")
    _me(None, profile="work")
    current = session_module.settings()
    assert (current.profile, current.project) == ("work", "project-work")
    assert set(asked) == {"work"}


def test_project_and_profile_are_never_given_together(
    nebius: Nebius,
) -> None:
    before = session_module.settings()
    with pytest.raises(ns.ValidationError, match="one of the two"):
        ns.login(P, profile="work", quiet=True)
    assert session_module.settings() == before and nebius.made == []


def test_login_without_any_project_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile_gives(monkeypatch, None)
    before = session_module.settings()
    with pytest.raises(ns.ValidationError, match="found no project") as caught:
        ns.login(profile="work", use_personal_token=True, quiet=True)
    assert 'ns.login(project="project-..."' in (caught.value.recovery or "")
    assert "parent-id" in (caught.value.recovery or "")
    assert session_module.settings() == before
    for bad in ("", "  ", 3):
        with pytest.raises(
            ns.ValidationError, match="project is a project id"
        ):
            ns.login(bad)  # type: ignore[arg-type]
