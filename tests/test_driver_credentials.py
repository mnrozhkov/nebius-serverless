"""What a driver (flow) job authenticates with.

A service-account key, which its SDK renews tokens from, or a token.
"""

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from nebius_serverless.core import session as session_module
from nebius_serverless.secrets import stash as stash_module
from nebius_serverless.tasks import driver as driver_module

KEY = (
    '{"subject-credentials": {"type": "JWT", "kid": "publickey-e00test", '
    '"sub": "serviceaccount-e00test"}}'
)


def test_a_configured_service_account_key_is_sent_instead_of_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "sa.json"
    key.write_text(KEY)
    monkeypatch.setattr(
        session_module,
        "_settings",
        session_module.Settings(credentials_file=key),
    )

    def no_token(profile: object) -> str:
        raise AssertionError("a token was taken although a key is configured")

    monkeypatch.setattr(driver_module, "access_token", no_token)
    assert driver_module.driver_credentials(None) == {
        driver_module.KEY_ENV: KEY
    }


def test_without_a_key_the_token_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "_settings", session_module.Settings())
    monkeypatch.setattr(driver_module, "access_token", lambda profile: "tok")
    assert driver_module.driver_credentials(None) == {
        "NEBIUS_IAM_TOKEN": "tok"
    }


def _configured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        session_module, "configure", lambda **kwargs: seen.update(kwargs)
    )
    return seen


def _signs_in_as(monkeypatch: pytest.MonkeyPatch, account_id: str) -> None:
    """Nebius, as the flow job's sign-in sees it: the key's account."""
    monkeypatch.setattr(session_module, "get_sdk", lambda profile: object())
    monkeypatch.setattr(
        "nebius_serverless.secrets.session._key_expiry",
        lambda kid: (None, True),
    )
    monkeypatch.setattr(
        "nebius_serverless.core.account._account",
        lambda sdk: {
            "kind": "service_account",
            "id": account_id,
            "name": "pipeline",
            "project": "project-1",
        },
    )


def test_the_flow_job_signs_in_with_the_key_it_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _configured(monkeypatch)
    _signs_in_as(monkeypatch, "serviceaccount-e00test")
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    assert (
        driver_module.job_tasks(
            {"project": "project-1", "region": "eu-north1", "tasks": {}}
        )
        == {}
    )
    path = seen.pop("credentials_file")
    assert seen["project"] == "project-1"
    assert seen["identity"][0] == "service_account"
    assert path.read_text() == KEY
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # The key leaves the environment, where the flow's own code and its
    # subprocesses would see it.
    assert driver_module.KEY_ENV not in os.environ


def test_a_key_for_another_account_is_refused_in_the_flow_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nebius_serverless as ns

    _configured(monkeypatch)
    _signs_in_as(monkeypatch, "serviceaccount-e00other")
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    with pytest.raises(ns.AccessError, match="does not sign in as"):
        driver_module.job_tasks(
            {"project": "project-1", "region": "eu-north1", "tasks": {}}
        )


def test_a_flow_job_sent_a_token_only_sets_the_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _configured(monkeypatch)
    monkeypatch.delenv(driver_module.KEY_ENV, raising=False)
    driver_module.job_tasks(
        {"project": "project-1", "region": "eu-north1", "tasks": {}}
    )
    assert seen == {"project": "project-1", "region": "eu-north1"}


def test_the_flow_job_removes_only_its_key_file_when_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _configured(monkeypatch)
    _signs_in_as(monkeypatch, "serviceaccount-e00test")

    def no_secret_calls(profile: object) -> Any:
        raise AssertionError("a flow's end must not touch SecretStash")

    monkeypatch.setattr(stash_module, "stash", no_secret_calls)
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    driver_module.job_tasks(
        {"project": "project-1", "region": "eu-north1", "tasks": {}}
    )
    key = seen["credentials_file"]
    driver_module.forget_credentials()  # never raises
    assert not key.exists() and not key.parent.exists()
    driver_module.forget_credentials()  # nothing left to do


def test_flow_credentials_are_kept_once_per_variable_and_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_secret import FakeStash

    fake = FakeStash()
    monkeypatch.setattr(stash_module, "stash", lambda profile: fake)
    values = {"NS_SERVICE_ACCOUNT_KEY": KEY, "PREFECT_API_AUTH_STRING": "u:p"}
    first = driver_module.store_credentials("project-1", None, values)
    again = driver_module.store_credentials("project-1", None, values)
    assert first == again
    assert sorted(item["name"] for item in fake.secrets.values()) == [
        "ns-flow-ns-service-account-key",
        "ns-flow-prefect-api-auth-string",
    ]
    # Only a changed value gets a new version; the other is reused.
    changed = driver_module.store_credentials(
        "project-1", None, {**values, "PREFECT_API_AUTH_STRING": "u:new"}
    )
    key, login = "NS_SERVICE_ACCOUNT_KEY", "PREFECT_API_AUTH_STRING"
    assert changed[key] == first[key]
    assert changed[login] != first[login]
    assert [c.split()[0] for c in fake.calls].count("create") == 2
    assert [c.split()[0] for c in fake.calls].count("add") == 1


def test_the_flow_entrypoint_forgets_credentials_when_the_flow_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nebius_serverless.integrations.prefect import adapter

    calls: list[str] = []

    def failing_flow(program: object, tasks: object) -> object:
        raise RuntimeError("flow failed")

    monkeypatch.setattr(adapter, "run_flow", failing_flow)
    monkeypatch.setattr(adapter, "job_tasks", lambda program: {})
    monkeypatch.setattr(
        adapter, "forget_credentials", lambda: calls.append("forget")
    )
    with pytest.raises(RuntimeError, match="flow failed"):
        adapter.run_in_job({})
    assert calls == ["forget"]


def test_the_flow_job_knows_its_keys_version_for_flows_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the version, a flow started inside the flow job hands the key
    on by reference, never as a copy in a new secret."""
    seen = _configured(monkeypatch)
    _signs_in_as(monkeypatch, "serviceaccount-e00test")
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    monkeypatch.setenv(driver_module.KEY_VERSION_ENV, "mbsecver-e00test1")
    driver_module.job_tasks(
        {"project": "project-1", "region": "eu-north1", "tasks": {}}
    )
    assert seen["key_version"] == "mbsecver-e00test1"
    assert driver_module.KEY_VERSION_ENV not in os.environ
