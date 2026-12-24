"""Auth without a CLI login: env token, credentials file. There is no
ns.configure: the project comes from ns.login, a call, or the CLI profile."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import nebius_serverless as ns
from nebius_serverless.core import session
from nebius_serverless.core.sdk_transport import open_sdk

TOKEN = "iam-token-value-never-shown"


class FakeSdk:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.closed = 0

    def sync_close(self) -> None:
        self.closed += 1


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[FakeSdk]:
    """Empty HOME, fresh session state, and a recording SDK constructor."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NEBIUS_IAM_TOKEN", raising=False)
    monkeypatch.setattr(session, "_sdks", {})
    monkeypatch.setattr(session, "_regions", {})
    monkeypatch.setattr(session, "_settings", session.Settings())
    sdks: list[FakeSdk] = []

    def construct(**kwargs: object) -> FakeSdk:
        sdk = FakeSdk(**kwargs)
        sdks.append(sdk)
        return sdk

    import nebius.sdk

    monkeypatch.setattr(nebius.sdk, "SDK", construct)

    class FakeProjects:
        def __init__(self, sdk: object) -> None:
            pass

        def get(self, request: object) -> object:
            project = SimpleNamespace(spec=SimpleNamespace(region="eu-north1"))
            return SimpleNamespace(wait=lambda: project)

    import nebius.api.nebius.iam.v2 as iam

    monkeypatch.setattr(iam, "ProjectServiceClient", FakeProjects)
    return sdks


def _spec() -> ns.JobSpec:
    return ns.JobSpec(command=["true"], image="busybox:1.37", timeout="10m")


@pytest.mark.region_lookup
def test_an_env_token_works_without_a_cli_config(
    made: list[FakeSdk], monkeypatch: pytest.MonkeyPatch
) -> None:
    from nebius.aio.token.static import EnvBearer

    monkeypatch.setenv("NEBIUS_IAM_TOKEN", TOKEN)
    described = ns.Job(_spec()).dry_run(project="project-test-0001")
    assert described["region"] == "eu-north1"
    assert len(made) == 1
    assert isinstance(made[0].kwargs["credentials"], EnvBearer)
    assert "config_reader" not in made[0].kwargs
    assert session.auth_source() == ("env", "NEBIUS_IAM_TOKEN")


def test_without_a_profile_the_project_must_be_given(
    made: list[FakeSdk], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEBIUS_IAM_TOKEN", TOKEN)
    with pytest.raises(ns.ValidationError, match="No project") as caught:
        ns.Job(_spec()).dry_run()
    assert "ns.login(project=" in str(caught.value)
    assert TOKEN not in str(caught.value)
    # The region is the project's; set here as the package does.
    session.configure(project="project-test-0001", region="eu-west1")
    described = ns.Job(_spec()).dry_run()
    assert (described["project"], described["region"]) == (
        "project-test-0001",
        "eu-west1",
    )


def test_an_env_token_beats_a_federation_profile(
    made: list[FakeSdk], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / ".nebius" / "config.yaml"
    config.parent.mkdir()
    config.write_text(
        "default: fed\n"
        "profiles:\n"
        "  fed:\n"
        "    endpoint: api.eu-north1.nebius.cloud\n"
        "    auth-type: federation\n"
        "    parent-id: project-test-0001\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NEBIUS_IAM_TOKEN", TOKEN)
    open_sdk(None)
    assert "config_reader" in made[0].kwargs
    assert "credentials" not in made[0].kwargs


def test_there_is_no_ns_configure() -> None:
    assert not hasattr(ns, "configure")
    assert "configure" not in ns.__all__
    assert not hasattr(session.Settings(), "sdk")


def test_a_credentials_file(made: list[FakeSdk], tmp_path: Path) -> None:
    path = tmp_path / "sa.json"
    path.write_text('{"private": "never-shown"}', encoding="utf-8")
    session.configure(credentials_file=path, project="project-test-0001")
    session.get_sdk(None)
    assert made[0].kwargs["credentials_file_name"] == str(path)
    assert session.auth_source() == ("credentials_file", str(path))


def test_a_missing_credentials_file_names_the_path_only(
    made: list[FakeSdk], tmp_path: Path
) -> None:
    missing = tmp_path / "nope.json"
    with pytest.raises(ns.ValidationError, match="nope.json") as caught:
        session.configure(credentials_file=missing)
    assert caught.value.operation == "login"


def test_no_credential_value_leaks(
    made: list[FakeSdk], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEBIUS_IAM_TOKEN", TOKEN)
    session.configure(project="project-test-0001")
    assert TOKEN not in str(session.auth_source())
    assert TOKEN not in str(ns.diagnostics())
    assert TOKEN not in repr(session.settings())


def test_the_profile_never_comes_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NEBIUS_PROFILE is not read: the profile is the one a call or
    ns.login names, else the active one."""
    from nebius_serverless.core.profile import load_profile

    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".nebius" / "config.yaml"
    config.parent.mkdir()
    config.write_text(
        "\n".join(
            [
                "default: active",
                "profiles:",
                "  active:",
                "    parent-id: project-active",
                "    endpoint: api.eu-north1.nebius.cloud",
                "  other:",
                "    parent-id: project-other",
                "    endpoint: api.eu-west1.nebius.cloud",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NEBIUS_PROFILE", "other")
    assert load_profile() == ("project-active", "eu-north1")
    assert load_profile("other") == ("project-other", "eu-west1")
    assert session.auth_source() == ("profile", "active profile")
