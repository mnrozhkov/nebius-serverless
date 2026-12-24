"""Shared test setup."""

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "region_lookup: the test fakes the project region lookup itself",
    )


@pytest.fixture(autouse=True)
def _no_local_nebius_login(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Start every test as CI does: no CLI config, env token, or profile.

    Otherwise a test passes on a machine with ~/.nebius/config.yaml and
    fails in CI. A test that needs a CLI config says so itself.
    """
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.delenv("NEBIUS_IAM_TOKEN", raising=False)
    monkeypatch.delenv("NEBIUS_PROFILE", raising=False)


@pytest.fixture(autouse=True)
def _no_create_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same-key create retries wait seconds in real use; not in tests."""
    monkeypatch.setattr(
        "nebius_serverless.core.transport.pause", lambda _seconds: None
    )


@pytest.fixture(autouse=True)
def _projects_are_in_eu_north1(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The region is the project's: tests look it up here, not on Nebius.

    A test of the lookup itself is marked ``region_lookup``.
    """
    if request.node.get_closest_marker("region_lookup"):
        return
    monkeypatch.setattr(
        "nebius_serverless.core.sdk_transport.project_region",
        lambda profile, project_id: "eu-north1",
    )
