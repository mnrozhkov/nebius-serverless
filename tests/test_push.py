"""core.push: the one token a build pushes with, or a refusal.

One row per case: who pushes (a person or a service account), whether
the project has image-pusher (found, absent, or the lookup failed), and
which way to its token works (its key in sa-key-image-pusher, or
impersonation).
"""

import json
from datetime import datetime, timezone

import pytest

import nebius_serverless as ns
from nebius_serverless.core import push
from nebius_serverless.core import session as session_module

WHEN = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
PUSHER_ID = "serviceaccount-e00pusher"
PERSON = {"kind": "user", "id": "useraccount-e00me", "name": "me"}
ROBOT = {"kind": "service_account", "id": "serviceaccount-e00ci", "name": "ci"}

FOUND = push.Pusher(PUSHER_ID)
ABSENT = push.Pusher(None, "no image-pusher service account")
UNKNOWN = push.Pusher(None, "PERMISSION_DENIED", known=False)
KEY_OK = (("key-token", WHEN), "")
KEY_NONE = (None, "you may not read sa-key-image-pusher")


class World:
    """Canned answers for core.push, and what it asked for."""

    def __init__(
        self,
        account: dict[str, str],
        pusher: push.Pusher,
        key: tuple[object, str],
        impersonates: bool,
    ) -> None:
        self.account = account
        self.pusher = pusher
        self.key = key
        self.impersonates = impersonates
        self.exchanged = 0

    def impersonate(
        self, sdk: object, service_account: str, actor: str
    ) -> tuple[str, datetime] | None:
        self.exchanged += 1
        assert (service_account, actor) == (PUSHER_ID, "own-token")
        return ("pusher-token", WHEN) if self.impersonates else None


def _world(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, str],
    pusher: push.Pusher,
    key: tuple[object, str] = KEY_NONE,
    impersonates: bool = False,
    personal: bool = False,
) -> World:
    world = World(account, pusher, key, impersonates)
    monkeypatch.setattr(push, "_personal", lambda: personal)
    monkeypatch.setattr(session_module, "push_sdk", lambda profile=None: 1)
    monkeypatch.setattr(push, "_account_of", lambda sdk: world.account)
    monkeypatch.setattr(push, "find_pusher", lambda sdk, p, n: world.pusher)
    monkeypatch.setattr(push, "key_token", lambda sdk, p, i, n: world.key)
    monkeypatch.setattr(push, "token", lambda sdk: ("own-token", WHEN))
    monkeypatch.setattr(push, "impersonate", world.impersonate)
    return world


@pytest.mark.parametrize(
    ("account", "pusher", "key", "impersonates", "token", "who"),
    [
        # image-pusher's key wins, for a person and a service account.
        (PERSON, FOUND, KEY_OK, False, "key-token", "key in sa-key"),
        (ROBOT, FOUND, KEY_OK, False, "key-token", "key in sa-key"),
        # No key to read: an admin impersonates image-pusher.
        (PERSON, FOUND, KEY_NONE, True, "pusher-token", "through me"),
    ],
)
def test_a_build_pushes_with(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, str],
    pusher: push.Pusher,
    key: tuple[object, str],
    impersonates: bool,
    token: str,
    who: str,
) -> None:
    _world(monkeypatch, account, pusher, key, impersonates)
    minted = push.mint(None, "project-1")
    assert minted.token == token
    assert who in minted.who
    assert minted.token not in repr(minted)


@pytest.mark.parametrize(
    ("account", "pusher", "impersonates", "match"),
    [
        # The lookup failed: never the person's own token.
        (PERSON, UNKNOWN, True, "Could not look up image-pusher"),
        # image-pusher exists, no key to read, impersonation refused.
        (PERSON, FOUND, False, "needs the admin role"),
        # A service account without the key: it may not impersonate.
        (ROBOT, FOUND, True, "a service account may not impersonate"),
        # A service account and no image-pusher: never its own token.
        (ROBOT, ABSENT, True, "not pushed as a service account"),
        # A person and no image-pusher: not by default.
        (PERSON, ABSENT, True, "not sent to a build job by default"),
    ],
)
def test_a_build_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, str],
    pusher: push.Pusher,
    impersonates: bool,
    match: str,
) -> None:
    world = _world(monkeypatch, account, pusher, KEY_NONE, impersonates)
    with pytest.raises(ns.AccessError, match=match):
        push.mint(None, "project-1")
    if account is ROBOT:
        assert world.exchanged == 0


def test_a_dry_run_says_who_would_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, PERSON, FOUND)
    assert push.describe(None, "project-1") == (
        "service account image-pusher (key in sa-key-image-pusher, or "
        "through me)"
    )
    _world(monkeypatch, ROBOT, ABSENT)
    assert push.describe(None, "project-1").startswith("nobody")
    _world(monkeypatch, PERSON, UNKNOWN)
    assert push.describe(None, "project-1").startswith("nobody")


def _key(owner: str) -> str:
    return json.dumps({"subject-credentials": {"kid": "k", "sub": owner}})


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (_key("serviceaccount-e00other"), "is not image-pusher's"),
        ("not a key", "does not hold a service-account key"),
    ],
)
def test_a_wrong_key_is_never_used(
    monkeypatch: pytest.MonkeyPatch, text: str, match: str
) -> None:
    opened: list[object] = []
    monkeypatch.setattr(push, "_read_key", lambda sdk, p, s: (text, ""))
    monkeypatch.setattr(
        "nebius_serverless.core.sdk_transport.open_sdk",
        lambda *a, **k: opened.append(a),
    )
    found, why = push.key_token(1, "project-1", PUSHER_ID, "image-pusher")
    assert found is None and match in why
    assert opened == []  # checked before the key is used


def test_a_missing_key_secret_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        push,
        "_read_key",
        lambda sdk, p, s: (None, "there is no sa-key-image-pusher"),
    )
    assert push.key_token(1, "project-1", PUSHER_ID, "image-pusher") == (
        None,
        "there is no sa-key-image-pusher",
    )


@pytest.mark.parametrize(
    ("pusher_as", "pusher", "match"),
    [
        # The default name and no such account: no failure at login.
        ("image-pusher", ABSENT, None),
        # Another name that names no account: a typo, so the login fails.
        ("team-pusher", ABSENT, "no service account team-pusher"),
        # The lookup failed: the login fails.
        ("image-pusher", UNKNOWN, "Could not look up"),
        # The account exists but gives no token: the login fails.
        ("image-pusher", FOUND, "needs the admin role"),
    ],
)
def test_the_login_check(
    monkeypatch: pytest.MonkeyPatch,
    pusher_as: str,
    pusher: push.Pusher,
    match: str | None,
) -> None:
    _world(monkeypatch, PERSON, pusher)
    monkeypatch.setattr(push, "pusher_name", lambda: pusher_as)
    if match is None:
        assert push.check("project-1").startswith("nobody: no image-pusher")
    else:
        with pytest.raises(ns.AccessError, match=match):
            push.check("project-1")


def test_with_personal_token_a_person_pushes_where_there_is_no_pusher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, PERSON, ABSENT, personal=True)
    minted = push.mint(None, "project-1")
    assert minted.token == "own-token"
    assert minted.who == "me (no image-pusher service account; personal token)"
    # Where image-pusher exists, the personal token changes nothing.
    world = _world(monkeypatch, PERSON, FOUND, personal=True)
    with pytest.raises(ns.AccessError, match="needs the admin role"):
        push.mint(None, "project-1")
    assert world.exchanged == 1


def test_one_rule_names_every_key_secret() -> None:
    from nebius_serverless.secrets.session import key_secret_name

    assert push.key_secret("Team_Pusher") == "sa-key-team-pusher"
    assert key_secret_name("Team_Pusher") == push.key_secret("Team_Pusher")


def test_after_a_service_account_login_the_advice_is_the_pusher_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    _world(monkeypatch, PERSON, ABSENT)
    monkeypatch.setattr(
        session_module,
        "_settings",
        dataclasses.replace(session_module.settings(), key_version="v1"),
    )
    with pytest.raises(ns.AccessError) as caught:
        push.mint(None, "project-1")
    assert "use_personal_token" not in (caught.value.recovery or "")
    assert "use_personal_token" not in push.describe(None, "project-1")
