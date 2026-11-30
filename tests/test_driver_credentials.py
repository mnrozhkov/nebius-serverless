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
