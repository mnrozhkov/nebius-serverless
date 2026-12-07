"""What a driver (flow) job authenticates with.

A service-account key, which its SDK renews tokens from, or a token.
"""

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from nebius_serverless.core import session as session_module
from nebius_serverless.tasks import driver as driver_module

KEY = (
    '{"subject-credentials": {"type": "JWT", "sub": "serviceaccount-e00test"}}'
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


def test_the_flow_job_signs_in_with_the_key_it_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _configured(monkeypatch)
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    assert (
        driver_module.job_tasks(
            {"project": "project-1", "region": "eu-north1", "tasks": {}}
        )
        == {}
    )

    path = seen.pop("credentials_file")
    assert seen == {"project": "project-1", "region": "eu-north1"}
    assert path.read_text() == KEY
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # The key leaves the environment, where the flow's own code and its
    # subprocesses would see it.
    assert driver_module.KEY_ENV not in os.environ


def test_a_flow_job_sent_a_token_only_sets_the_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _configured(monkeypatch)
    monkeypatch.delenv(driver_module.KEY_ENV, raising=False)
    driver_module.job_tasks(
        {"project": "project-1", "region": "eu-north1", "tasks": {}}
    )
    assert seen == {"project": "project-1", "region": "eu-north1"}


class _Versions:
    """Records SecretVersionServiceClient.delete. Nothing is deleted."""

    def __init__(self, fail: bool = False) -> None:
        self.deleted: list[str] = []
        self.key_there: list[bool] = []
        self.fail = fail
        self.key: Path | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nebius.api.nebius.mysterybox import v1 as mysterybox

        outer = self

        class Client:
            def __init__(self, sdk: object) -> None:
                pass

            def delete(self, request: Any) -> Any:
                outer.key_there.append(
                    outer.key is not None and outer.key.exists()
                )
                if outer.fail:
                    raise RuntimeError("no rights")
                outer.deleted.append(request.id)
                return type("Op", (), {"wait": lambda op: None})()

        monkeypatch.setattr(mysterybox, "SecretVersionServiceClient", Client)
        monkeypatch.setattr(
            session_module, "get_sdk", lambda profile: object()
        )


@pytest.mark.parametrize("fail", [False, True])
def test_the_flow_job_forgets_its_credentials_when_it_ends(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    seen = _configured(monkeypatch)
    versions = _Versions(fail=fail)
    versions.install(monkeypatch)
    monkeypatch.setenv(driver_module.KEY_ENV, KEY)
    monkeypatch.setenv(driver_module.VERSION_ENV, "mbsecver-e00test1")
    driver_module.job_tasks(
        {"project": "project-1", "region": "eu-north1", "tasks": {}}
    )
    key = seen["credentials_file"]
    versions.key = key
    driver_module.forget_credentials()  # never raises
    # The version goes first, while the key is there to sign in with.
    assert versions.key_there == [True]
    assert versions.deleted == ([] if fail else ["mbsecver-e00test1"])
    assert not key.exists() and not key.parent.exists()
    assert driver_module.VERSION_ENV not in os.environ
    # A second call has nothing left to do.
    driver_module.forget_credentials()
    assert versions.key_there == [True]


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
