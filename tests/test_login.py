"""ns.login: the pipeline service account, through your own login or with a
temporary key, or you with use_personal_token=True."""

import asyncio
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
from nebius_serverless.core import impersonation as impersonation_module
from nebius_serverless.core import keys as keys_module
from nebius_serverless.core import push as push_module
from nebius_serverless.core import session as session_module
from nebius_serverless.secrets import session as secret_session
from nebius_serverless.secrets import stash as stash_module
from nebius_serverless.tasks import driver as driver_module
from nebius_serverless.ui.loop import loop_running

SA_ID = "serviceaccount-e00pipeline"
PUSHER_ID = "serviceaccount-e00pusher"

P = "project-1"
USER = {"kind": "user", "id": "useraccount-e00me", "name": "me", "email": None}
ANONYMOUS = {"kind": "anonymous", "id": None, "name": None, "email": None}
LAUNCHER = object()  # the SDK of the person who signed in as the account
YOU = object()  # the SDK in use


def _key_text(kid: str, account_id: str) -> str:
    return json.dumps({"subject-credentials": {"kid": kid, "sub": account_id}})


def _in(**kwargs: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**kwargs)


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
        self.refuses: set[str] = set()  # accounts you may not act as
        self.no_key = False  # you may make no key
        self.bad_key = False  # a new key does not work
        self.login_ends = _in(hours=12)  # your own login
        self.tokens: list[str] = []  # accounts whose token was asked for
        self.made: list[tuple[str, str, timedelta]] = []  # id, name, lasts
        self.deleted: list[str] = []
        self.user_rejected = 0
        self.expired = False  # no token is sent: you are "anonymous"
        self.signed_in: list[str | None] = []

    def find(self, sdk: object, project: str, name: str) -> object:
        if name in self.unknown:
            return push_module.Account(None, "UNAVAILABLE", known=False)
        found = self.accounts.get(name)
        if found is None:
            return push_module.Account(None, f"no {name}")
        return push_module.Account(found)

    def token(self, sdk: object) -> tuple[str, datetime]:
        if self.login_ends <= datetime.now(timezone.utc):
            raise ns.AccessError("Could not get an access token")
        return "yours", self.login_ends

    def impersonate(
        self, sdk: object, account_id: str, actor: str
    ) -> tuple[str, datetime] | None:
        assert sdk is _push_sdk() and actor == "yours"  # as you
        if account_id in {self.accounts.get(name) for name in self.refuses}:
            return None
        self.tokens.append(account_id)
        return f"tok-{account_id}", self.login_ends

    def make_key(
        self,
        sdk: object,
        project: str,
        account_id: str,
        name: str,
        lasts: timedelta,
    ) -> keys_module.NewKey:
        assert sdk is YOU  # made as the person
        assert name == "ns-pipeline"  # the only one with a key
        if self.no_key:
            raise ns.AccessError(f"You may not make a key for {name}")
        kid = f"publickey-e00key{len(self.made)}"
        self.made.append((kid, name, lasts))
        text = _key_text(kid, account_id)
        return keys_module.NewKey(
            kid, text, datetime.now(timezone.utc) + lasts
        )

    def key_token(self, path: Path, wait: bool = False) -> tuple[str, None]:
        if self.bad_key:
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
        if self.expired:
            return dict(ANONYMOUS)
        return dict(USER)


@pytest.fixture(autouse=True)
def nebius(monkeypatch: pytest.MonkeyPatch) -> Iterator[Nebius]:
    fake = Nebius()
    session_module.configure(project="project-1")
    monkeypatch.setattr(session_module, "get_sdk", _get_sdk_checked)
    monkeypatch.setattr(session_module, "_open", lambda *a: LAUNCHER)
    monkeypatch.setattr(session_module, "push_sdk", _push_sdk)
    for module in (impersonation_module, push_module):
        monkeypatch.setattr(module, "token", fake.token)
        monkeypatch.setattr(module, "impersonate", fake.impersonate)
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


def _push_sdk(profile: str | None = None) -> object:
    return YOU if session_module.settings().launcher is None else LAUNCHER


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


@pytest.mark.parametrize("personal", [False, True])
def test_a_login_nebius_calls_anonymous_is_signed_in_again(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch, personal: bool
) -> None:
    def sign_in(profile: str | None) -> None:
        nebius.signed_in.append(profile)
        nebius.expired = False

    monkeypatch.setattr(account_module, "cli_sign_in", sign_in)
    nebius.expired = True
    found = _me() if personal else ns.login(P, quiet=True)
    kind = "user" if personal else "service_account"
    assert found["account"]["kind"] == kind
    assert nebius.signed_in == [None]


def test_an_expired_token_from_the_environment_says_so(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        session_module, "auth_source", lambda p=None: ("env", "a token")
    )
    nebius.expired = True
    with pytest.raises(ns.AccessError, match="missing or expired") as caught:
        ns.login(P, quiet=True)
    assert "NEBIUS_IAM_TOKEN" in (caught.value.recovery or "")
    assert nebius.signed_in == []


def test_an_expired_cli_login_is_signed_in_again(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile_gives(monkeypatch, P)
    nebius.user_rejected = 1  # an expired login
    _me(None, profile="work")
    assert nebius.signed_in == ["work"]


# --- as a service account ---------------------------------------------------


def test_login_acts_as_the_pipeline_account_and_makes_no_key(
    nebius: Nebius, stash: FakeStash
) -> None:
    found = ns.login(P, quiet=True)
    assert found["account"]["name"] == "ns-pipeline"
    assert found["auth"]["detail"] == "your login"
    assert found["image_pusher"] == "service account image-pusher (through me)"
    current = session_module.settings()
    assert (current.project, current.acting_as) == (P, SA_ID)
    assert current.credentials_file is None and nebius.made == []
    assert secret_session._key_folders == []
    # Both rights are known at the login, not at the first build.
    assert nebius.tokens == [SA_ID, PUSHER_ID]
    assert stash.calls == []  # nothing goes through SecretStash


def test_a_key_is_made_only_when_asked_for(
    nebius: Nebius, stash: FakeStash
) -> None:
    found = ns.login(P, pipeline_key_expiry="72h", quiet=True)
    assert found["auth"]["detail"] == "a temporary key"
    assert found["image_pusher"].startswith("service account image-pusher")
    ((_, name, lasts),) = nebius.made
    assert (name, lasts) == ("ns-pipeline", timedelta(hours=72))
    current = session_module.settings()
    path = current.credentials_file
    assert current.acting_as is None
    assert path is not None and SA_ID in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stash.calls == []


def test_a_keys_lifetime_is_a_duration(nebius: Nebius) -> None:
    ns.login(P, pipeline_key_expiry=600, quiet=True)
    assert nebius.made[-1][2] == timedelta(minutes=10)
    for bad in ("soon", 0, -5):
        with pytest.raises(ns.ValidationError, match="key_expiry is a"):
            ns.login(P, pipeline_key_expiry=bad, quiet=True)
    with pytest.raises(ns.ValidationError, match="use_personal_token"):
        ns.login(P, pipeline_key_expiry="2h", use_personal_token=True)


def test_the_same_login_again_does_nothing_while_it_lasts(
    nebius: Nebius,
) -> None:
    ns.login(P, quiet=True)
    before = session_module.settings()
    asked = len(nebius.tokens)
    ns.login(P, quiet=True)  # a notebook cell run twice
    assert session_module.settings() == before
    assert len(nebius.tokens) == asked and nebius.signed_in == []


def test_the_same_login_again_signs_in_when_your_login_ended(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns.login(P, quiet=True)
    nebius.login_ends = _in(minutes=-1)
    nebius.user_rejected = 1

    def sign_in(profile: str | None) -> None:
        nebius.signed_in.append(profile)
        nebius.login_ends = _in(hours=12)

    monkeypatch.setattr(account_module, "cli_sign_in", sign_in)
    ns.login(P, quiet=True)
    assert nebius.signed_in == [None]


def test_the_same_login_as_you_signs_in_when_nebius_rejects_it(
    nebius: Nebius,
) -> None:
    _me()
    before = session_module.settings()
    nebius.user_rejected = 1  # overnight, in a notebook left open
    _me()
    assert nebius.signed_in == [None]
    assert session_module.settings() is before


def test_the_same_login_signs_in_when_nebius_rejects_the_person(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns.login(P, quiet=True)
    known = account_module._account
    rejected = [LAUNCHER, YOU]  # whoami's look, then the login's own

    def account(sdk: object) -> dict[str, object]:
        if sdk in rejected and (
            sdk is LAUNCHER or session_module.settings().identity is None
        ):
            rejected.remove(sdk)
            raise ns.AccessError("Nebius did not accept these credentials.")
        return known(sdk)

    monkeypatch.setattr(account_module, "_account", account)
    found = ns.login(P, quiet=True)
    assert nebius.signed_in == [None]
    assert found["account"]["id"] == SA_ID  # type: ignore[index]


def test_the_same_login_again_with_a_key_makes_a_new_one(
    nebius: Nebius,
) -> None:
    for _ in range(2):  # so that it lasts its full time
        ns.login(P, pipeline_key_expiry="72h", quiet=True)
    assert len(nebius.made) == 2


@pytest.mark.parametrize(
    ("change", "key", "match", "deleted"),
    [
        ({"refuses": {"ns-pipeline"}}, None, "You may not act as", 0),
        ({"unknown": {"ns-pipeline"}}, None, "Could not look up", 0),
        ({"no_key": True}, "72h", "may not make a key", 0),
        ({"bad_key": True}, "72h", "does not accept", 1),
    ],
)
def test_a_login_that_fails_changes_nothing_and_leaves_no_key(
    nebius: Nebius,
    change: dict[str, object],
    key: str | None,
    match: str,
    deleted: int,
) -> None:
    # An earlier login, that must keep working.
    ns.login(P, pipeline_key_expiry="2h", quiet=True)
    before = session_module.settings()
    folders = list(secret_session._key_folders)
    nebius.made.clear()
    for name, value in change.items():
        setattr(nebius, name, value)
    with pytest.raises(ns.AccessError, match=match):
        ns.login("project-other", pipeline_key_expiry=key, quiet=True)
    assert session_module.settings() == before
    assert secret_session._key_folders == folders
    assert all(folder.exists() for folder in folders)
    assert nebius.deleted == [kid for kid, *_ in nebius.made]
    assert len(nebius.deleted) == deleted


@pytest.mark.parametrize("trouble", ["refuses", "unknown"])
def test_a_push_account_you_may_not_use_shows_at_the_login(
    nebius: Nebius, trouble: str
) -> None:
    getattr(nebius, trouble).add("image-pusher")
    found = ns.login(P, quiet=True)
    assert found["account"]["name"] == "ns-pipeline"  # jobs still work
    assert found["image_pusher"].startswith("nobody: ")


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
    ns.login(P, pipeline_key_expiry="72h", quiet=True)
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
    # And the pipeline account again.
    found = ns.login(P, quiet=True)
    assert found["account"]["kind"] == "service_account"
    assert session_module.settings().use_personal_token is False


def test_a_per_call_profile_is_refused_while_acting_as_a_service_account(
    stash: FakeStash,
) -> None:
    ns.login(P, quiet=True)
    with pytest.raises(ns.ValidationError, match="service account"):
        session_module.get_sdk("work")


def test_login_works_in_a_notebook(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Nebius SDK refuses blocking calls in a running event loop.
    account = nebius.account

    def refuses_a_loop(sdk: object) -> dict[str, object]:
        assert not loop_running()
        return account(sdk)

    monkeypatch.setattr(account_module, "_account", refuses_a_loop)

    async def cell() -> None:
        ns.login(P, quiet=True)
        assert session_module.settings().acting_as == SA_ID
        with pytest.warns(UserWarning, match="Personal token mode"):
            ns.login(P, use_personal_token=True, quiet=True)

    asyncio.run(cell())


# --- handing the identity to a flow job ------------------------------------


def _identity() -> tuple[ns.Secret, ...]:
    driver = SimpleNamespace(operation="PrefectFlow")
    found, _ = driver_module.Driver._identity_secrets(driver, None)  # type: ignore[arg-type]
    return found


def test_a_flow_job_gets_a_token_of_the_pipeline_account(
    nebius: Nebius, stash: FakeStash
) -> None:
    ns.login(P, quiet=True)
    (item,) = _identity()
    assert (item.kind, item.env) == ("value", "NEBIUS_IAM_TOKEN")
    sent = item._resolve(None, P, None)
    assert [f.value for f in sent.local] == [f"tok-{SA_ID}".encode()]
    assert "tok-" not in repr(item) and stash.calls == []
    # It ends with your login: ns says when, and never refuses.
    nebius.login_ends = _in(hours=4, seconds=9)
    with pytest.warns(UserWarning, match="token is valid for 4h more") as said:
        assert _identity()
    assert "pipeline_key_expiry" in str(said[0].message)


def test_a_flow_job_runs_until_its_token_or_key_ends() -> None:
    until = driver_module._until
    assert until(_in(hours=4, seconds=9)) == "240m"
    # Within what Nebius allows a job: 5 minutes to 168 hours.
    assert until(_in(seconds=20)) == "5m"
    assert until(_in(hours=200)) == f"{168 * 60}m"
    assert until(None) == "24h"  # the end is not known


def test_a_flow_job_gets_the_logins_key_as_a_file(stash: FakeStash) -> None:
    ns.login(P, pipeline_key_expiry="72h", quiet=True)
    (item,) = _identity()
    assert (item.kind, item.env) == ("value", driver_module.KEY_ENV)
    path = session_module.settings().credentials_file
    assert path is not None
    sent = item._resolve(None, P, None)
    assert path.read_text().encode() in [f.value for f in sent.local]
    assert "publickey" not in repr(item)
    assert stash.calls == []  # never stored


def test_a_flow_with_a_key_says_how_long_the_key_is_valid() -> None:
    ns.login(P, pipeline_key_expiry="12h", quiet=True)
    with pytest.warns(UserWarning, match="key is valid for 1[12]h") as said:
        assert _identity()
    assert "a longer pipeline_key_expiry" in str(said[0].message)


def test_a_flow_never_runs_longer_than_nebius_allows() -> None:
    with pytest.warns(UserWarning, match="stops after 168h") as said:
        driver_module._warn_how_long("key", _in(hours=240))
    assert "valid for" not in str(said[0].message)


def test_a_flow_whose_token_has_no_known_end_says_so() -> None:
    with pytest.warns(UserWarning, match="cannot tell when the flow's token"):
        driver_module._warn_how_long("token", None)


def test_with_personal_token_the_flow_job_gets_your_token_as_a_file(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    soon = datetime.now(timezone.utc) + timedelta(hours=11)
    monkeypatch.setattr(
        driver_module, "access_token_expiry", lambda profile: soon
    )
    _personal(monkeypatch)
    with pytest.warns(UserWarning, match="token is valid for 10h59m more"):
        local = _identity()
    assert [(item.kind, item.env) for item in local] == [
        ("value", "NEBIUS_IAM_TOKEN")
    ]
    assert "tok" not in repr(local)
    assert stash.calls == []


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


def test_a_flow_job_started_as_you_gets_your_token_as_a_file(
    stash: FakeStash, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    (item,) = _identity()
    assert (item.kind, item.env) == ("value", "NEBIUS_IAM_TOKEN")
    assert stash.secrets == {}


def test_only_a_remote_flow_as_you_warns_about_your_token(
    nebius: Nebius, recwarn: pytest.WarningsRecorder
) -> None:
    def warned() -> list[str]:
        driver_module._warn_that_your_token_is_sent(None)
        found = [str(item.message) for item in recwarn]
        recwarn.clear()
        return found

    (text,) = warned()  # no ns.login
    assert "runs as you (me)" in text and "ns.login()" in text
    _me()  # its login has warned
    recwarn.clear()
    assert warned() == []
    ns.login(P, quiet=True)
    assert warned() == []
    ns.login(P, pipeline_key_expiry="72h", quiet=True)
    assert warned() == []


def test_a_dry_run_says_who_would_create_the_job(stash: FakeStash) -> None:
    job = ns.Job(command=["true"], image="busybox:1.37", timeout="10m")
    assert job.dry_run()["created_as"]["source"] == "profile"
    ns.login(P, quiet=True)
    assert job.dry_run()["created_as"] == {
        "source": "service_account",
        "detail": "your login",
    }


# --- two identities: run as the account, push as the person ---------------


@pytest.mark.parametrize("key", [None, "72h"])
def test_images_push_as_the_push_account_through_you(key: str | None) -> None:
    found = ns.login(P, pipeline_key_expiry=key, quiet=True)
    assert found["account"]["kind"] == "service_account"  # jobs
    assert found["push"]["kind"] == "user"  # who signed in
    minted = push_module.mint(None, P)
    assert (minted.token, minted.who) == (
        f"tok-{PUSHER_ID}",
        "service account image-pusher (through me)",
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


def _config(monkeypatch: pytest.MonkeyPatch, path: Path, text: str) -> None:
    """A CLI config file with ``text``."""
    path.write_text(text)
    monkeypatch.setattr(session_module, "CONFIG_FILE", path)


def test_login_alone_uses_the_active_profile(
    nebius: Nebius, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked = _profile_gives(monkeypatch, "project-1")
    profiles = "profiles: {work: {}, home: {}}\n"
    _config(monkeypatch, tmp_path / "c.yaml", f"default: work\n{profiles}")
    monkeypatch.setenv("NEBIUS_PROFILE", "home")  # never read
    found = ns.login(quiet=True)
    assert found["account"]["id"] == SA_ID  # type: ignore[index]
    current = session_module.settings()
    assert current.project == "project-1" and asked[0] == "work"
    assert current.launcher == session_module.Launcher(profile="work")
    # The same as naming that profile: nothing happens again.
    times = len(nebius.tokens)
    ns.login(quiet=True)
    ns.login(profile="work", quiet=True)
    assert len(nebius.tokens) == times
    # `nebius profile activate home`, then the same call.
    _config(monkeypatch, tmp_path / "c.yaml", f"default: home\n{profiles}")
    _me(None)
    current = session_module.settings()
    assert (current.profile, current.project) == ("home", "project-1")


@pytest.mark.parametrize(
    "text", [None, "profiles: {}\n", "profiles: {a: {}, b: {}}\n", "- a\n"]
)
def test_login_alone_without_an_active_profile_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str | None
) -> None:
    monkeypatch.setattr(session_module, "CONFIG_FILE", tmp_path / "none")
    if text is not None:
        _config(monkeypatch, tmp_path / "c.yaml", text)
    before = session_module.settings()
    with pytest.raises(ns.ValidationError, match="no active") as caught:
        ns.login(quiet=True)
    recovery = caught.value.recovery or ""
    assert 'ns.login(project="project-...")' in recovery
    assert "nebius profile" in recovery
    assert session_module.settings() == before


def test_a_profile_name_is_checked() -> None:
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
    with pytest.raises(ns.ValidationError, match="not both"):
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
