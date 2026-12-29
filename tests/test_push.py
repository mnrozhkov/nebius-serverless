"""core.push: the one token a build pushes with, or a refusal.

One row per case: who pushes (a person or a service account), whether
the project has image-pusher (found, absent, or the lookup failed), and
whether they may impersonate it.
"""

import dataclasses
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import nebius_serverless as ns
from nebius_serverless.core import push
from nebius_serverless.core import session as session_module

WHEN = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
PUSHER_ID = "serviceaccount-e00pusher"
PERSON = {"kind": "user", "id": "useraccount-e00me", "name": "me"}
ROBOT = {"kind": "service_account", "id": "serviceaccount-e00ci", "name": "ci"}

FOUND = push.Account(PUSHER_ID)
ABSENT = push.Account(None, "no image-pusher service account")
UNKNOWN = push.Account(None, "PERMISSION_DENIED", known=False)


class World:
    """Canned answers for core.push, and what it asked for."""

    def __init__(
        self,
        account: dict[str, str],
        pusher: push.Account,
        impersonates: bool,
    ) -> None:
        self.account = account
        self.pusher = pusher
        self.impersonates = impersonates
        self.exchanged = 0

    def impersonate(
        self, sdk: object, service_account: str, actor: str
    ) -> tuple[str, datetime] | None:
        self.exchanged += 1
        assert (service_account, actor) == (PUSHER_ID, "own-token")
        return ("pusher-token", WHEN) if self.impersonates else None


def _session(monkeypatch: pytest.MonkeyPatch, **changes: object) -> None:
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(session_module.Settings(), **changes),  # type: ignore[arg-type]
    )


def _world(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, str],
    pusher: push.Account,
    impersonates: bool = False,
    personal: bool = False,
) -> World:
    world = World(account, pusher, impersonates)
    _session(monkeypatch, use_personal_token=personal)
    monkeypatch.setattr(session_module, "push_sdk", lambda profile=None: 1)
    monkeypatch.setattr(push, "_account_of", lambda sdk: world.account)
    monkeypatch.setattr(push, "find_account", lambda sdk, p, n: world.pusher)
    monkeypatch.setattr(push, "token", lambda sdk: ("own-token", WHEN))
    monkeypatch.setattr(push, "impersonate", world.impersonate)
    return world


def test_an_admin_pushes_as_image_pusher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Also in personal token mode: the own token only where it must.
    for personal in (False, True):
        _world(monkeypatch, PERSON, FOUND, True, personal)
        minted = push.mint(None, "project-1")
        assert minted.token == "pusher-token"
        assert "through me" in minted.who
        assert minted.token not in repr(minted)


@pytest.mark.parametrize(
    ("account", "pusher", "impersonates", "match"),
    [
        # The lookup failed: never the person's own token.
        (PERSON, UNKNOWN, True, "Could not look up image-pusher"),
        # image-pusher exists, impersonation refused: not by default.
        (PERSON, FOUND, False, "you may not act as image-pusher"),
        # A service account, such as a flow job: never.
        (ROBOT, FOUND, True, "not pushed as a service account"),
        # A service account and no image-pusher: never its own token.
        (ROBOT, ABSENT, True, "not pushed as a service account"),
        # A person and no image-pusher: not by default.
        (PERSON, ABSENT, True, "not sent to a build job by default"),
    ],
)
def test_a_build_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, str],
    pusher: push.Account,
    impersonates: bool,
    match: str,
) -> None:
    world = _world(monkeypatch, account, pusher, impersonates)
    with pytest.raises(ns.AccessError, match=match):
        push.mint(None, "project-1")
    if account is ROBOT:
        assert world.exchanged == 0


def test_a_dry_run_says_who_would_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, PERSON, FOUND)
    assert push.describe(None, "project-1") == (
        "service account image-pusher (through me)"
    )
    _world(monkeypatch, ROBOT, ABSENT)
    assert push.describe(None, "project-1").startswith("nobody")
    _world(monkeypatch, PERSON, UNKNOWN)
    assert push.describe(None, "project-1").startswith("nobody")


def test_a_service_account_that_signed_in_asks_for_the_push_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CI: ns.login(profile="ci"), where the profile is a service account's.
    world = _world(monkeypatch, ROBOT, FOUND, True)
    _session(monkeypatch, launcher=session_module.Launcher(profile="ci"))
    assert push.mint(None, "project-1").token == "pusher-token"
    # Refused: never its own token.
    world.impersonates = False
    with pytest.raises(ns.AccessError, match="you may not act as"):
        push.mint(None, "project-1")


def test_the_login_finds_out_whether_you_may_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _world(monkeypatch, PERSON, FOUND, False)
    assert push.describe(None, "project-1").startswith("service account")
    assert world.exchanged == 0  # a dry run asks for no token
    said = push.describe(None, "project-1", check=True)
    assert said.startswith("nobody: you may not act as image-pusher")
    world.impersonates = True
    said = push.describe(None, "project-1", check=True)
    assert said == "service account image-pusher (through me)"


def test_the_push_account_has_one_name() -> None:
    assert session_module.PUSHER_ACCOUNT == "image-pusher"
    assert session_module.PIPELINE_ACCOUNT == "ns-pipeline"


def test_with_personal_token_a_person_pushes_with_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, PERSON, ABSENT, personal=True)
    minted = push.mint(None, "project-1")
    assert minted.token == "own-token"
    assert minted.who == "me (no image-pusher service account; personal token)"
    # image-pusher exists, but the person is not an admin.
    world = _world(monkeypatch, PERSON, FOUND, personal=True)
    minted = push.mint(None, "project-1")
    assert minted.token == "own-token" and world.exchanged == 1
    assert "you may not act as image-pusher" in minted.who


def test_after_a_service_account_login_the_advice_is_the_pusher_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, PERSON, ABSENT)
    _session(monkeypatch, identity=("service_account", "your login"))
    with pytest.raises(ns.AccessError) as caught:
        push.mint(None, "project-1")
    assert "use_personal_token" not in (caught.value.recovery or "")
    assert "use_personal_token" not in push.describe(None, "project-1")


class Refused(Exception):
    def __init__(self, code: str) -> None:
        self.status = SimpleNamespace(code=SimpleNamespace(name=code))


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("", push.Account(PUSHER_ID)),
        (
            "NOT_FOUND",
            push.Account(None, "no image-pusher service account in project-1"),
        ),
        # No answer: not known, never "absent".
        ("INTERNAL", push.Account(None, "INTERNAL", known=False)),
    ],
)
def test_the_accounts_are_in_the_project(
    monkeypatch: pytest.MonkeyPatch, code: str, expected: push.Account
) -> None:
    from nebius.aio import service_error
    from nebius.api.nebius.iam import v1

    class Accounts:
        def __init__(self, sdk: object) -> None:
            pass

        def get_by_name(
            self, request: v1.GetServiceAccountByNameRequest
        ) -> object:
            asked = (request.parent_id, request.name)
            assert asked == ("project-1", "image-pusher")
            return SimpleNamespace(wait=self._answer)

        def _answer(self) -> object:
            if code:
                raise Refused(code)
            return SimpleNamespace(metadata=SimpleNamespace(id=PUSHER_ID))

    monkeypatch.setattr(service_error, "RequestError", Refused)
    monkeypatch.setattr(v1, "ServiceAccountServiceClient", Accounts)
    assert push.find_account(1, "project-1", "image-pusher") == expected
