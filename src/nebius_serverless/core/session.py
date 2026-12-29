"""One Nebius SDK per process and auth source, opened on first use.

Each ``SDK`` owns an event-loop thread, an executor, and gRPC channels,
and the Nebius SDK rejects one that a child process inherits. So calls
share one SDK per ``(process, auth source)``: it opens on first use and
closes once at exit, or on ``close()``. A forked child opens its own.
"""

import atexit
import dataclasses
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..errors import ValidationError
from ..ui.loop import off_loop

TOKEN_ENV = "NEBIUS_IAM_TOKEN"
# The CLI profile is the one ns.login or a call names, else the active one:
# never one from the environment. The Nebius SDK would read NEBIUS_PROFILE,
# so it is given this name, which nothing sets, to look at instead.
NO_PROFILE_ENV = "NEBIUS_SERVERLESS_NO_PROFILE_ENV"
# The standard names, the same in every project (examples/setup/
# new_project.sh makes them): the service account ns.login(project=...)
# runs as, and the one image builds push as.
PIPELINE_ACCOUNT = "ns-pipeline"
PUSHER_ACCOUNT = "image-pusher"
CONFIG_FILE = Path("~/.nebius/config.yaml")

_lock = threading.Lock()
_sdks: dict[tuple[int, str], object] = {}
_regions: dict[tuple[int, str], str] = {}
_hooked = False


@dataclass(frozen=True)
class Launcher:
    """The person who called ``ns.login(project=...)``: their
    CLI profile (``None``: the active one)."""

    profile: str | None = None


@dataclass(frozen=True)
class Settings:
    """This process's session: who it is and where it works, as
    ``ns.login`` set it."""

    credentials_file: Path | None = None
    profile: str | None = None
    project: str | None = None
    region: str | None = None
    # Set by ``ns.login(project=...)``: how whoami names the
    # credentials, ("service_account", "your login").
    identity: tuple[str, str] | None = None
    # Who signed in, and the id of the service account the process acts as
    # with tokens it gets as them (impersonation).
    launcher: Launcher | None = None
    acting_as: str | None = None
    # Instead of ``acting_as``, with ``pipeline_key_expiry=``: the
    # account's temporary key is ``credentials_file``, and ends then.
    key_expires: datetime | None = None
    # Who a build pushes as, as ns.login found it.
    push_as: str | None = None
    # ns.login(project=..., use_personal_token=True): a person's own token
    # may push images (no push account in the project) and go to remote
    # flow jobs.
    use_personal_token: bool = False
    # How ns.login was called (its arguments), once it succeeded: the same
    # call again does nothing while its keys are good.
    login: tuple[object, ...] | None = None


_settings = Settings()


def configure(
    *,
    credentials_file: str | Path | None = None,
    profile: str | None = None,
    project: str | None = None,
    region: str | None = None,
    identity: tuple[str, str] | None = None,
    launcher: Launcher | None = None,
    acting_as: str | None = None,
    key_expires: datetime | None = None,
    push_as: str | None = None,
    use_personal_token: bool = False,
    login: tuple[object, ...] | None = None,
) -> None:
    """Set this process's session. Internal: users call ``ns.login``,
    the only way to say who the process is and in which project it works.

    - ``credentials_file``: the service-account key file ``ns.login``
      wrote.
    - ``profile``: the CLI profile to use when a call names none.
    - ``project`` / ``region``: defaults for calls that pass none.

    Without a login, ``NEBIUS_IAM_TOKEN`` is used when it is set, and
    otherwise the active CLI profile. Each call replaces the previous
    session, and one with no arguments restores the defaults. SDKs this
    package opened for the old session are closed.
    """
    global _settings
    path = None
    if credentials_file is not None:
        path = Path(credentials_file).expanduser()
        if not path.is_file():
            raise ValidationError(
                f"The credentials file {str(path)!r} does not exist.",
                operation="login",
            )
    close()
    _settings = Settings(
        credentials_file=path,
        profile=profile,
        project=project,
        region=region,
        identity=identity,
        launcher=launcher,
        acting_as=acting_as,
        key_expires=key_expires,
        push_as=push_as,
        use_personal_token=use_personal_token,
        login=login,
    )


def update(**changes: object) -> None:
    """Change fields that do not decide who the process is (what
    ``ns.login`` found), without reopening the SDKs."""
    global _settings
    _settings = dataclasses.replace(_settings, **changes)  # type: ignore[arg-type]


def remember_push(push_as: str | None) -> None:
    """Keep who image builds push as, as ``ns.login`` found it."""
    update(push_as=push_as)


def restore(saved: Settings) -> None:
    """Put back settings taken with ``settings()`` before a change that
    failed. SDKs opened since are closed."""
    global _settings
    close()
    _settings = saved


def settings() -> Settings:
    """The current session."""
    return _settings


def auth_source(profile: str | None = None) -> tuple[str, str]:
    """``(kind, label)`` for the credentials the next call will use.

    ``kind`` is ``service_account``, ``credentials_file``, ``env`` or
    ``profile``.
    The label names a file, a variable or a profile, never a secret.
    """
    current = _settings
    if current.identity is not None:
        return current.identity
    if current.credentials_file is not None:
        return "credentials_file", str(current.credentials_file)
    if os.environ.get(TOKEN_ENV):
        return "env", TOKEN_ENV
    chosen = profile or current.profile
    return "profile", chosen or "active profile"


def has_cli_config() -> bool:
    """Whether the Nebius CLI config file exists."""
    return CONFIG_FILE.expanduser().is_file()


def get_sdk(profile: str | None) -> object:
    """The shared SDK for ``profile`` (``None``: the session's)."""
    current = _settings
    if profile is not None and current.identity is not None:
        raise ValidationError(
            f"This names the CLI profile {profile!r}, but the process acts "
            f"as a service account ({current.identity[1]}).",
            operation="login",
            recovery=(
                f"Drop profile=, or sign in with it: "
                f"ns.login(profile={profile!r})."
            ),
        )
    chosen = profile if profile is not None else current.profile
    kind, label = auth_source(chosen)
    key = (os.getpid(), f"{kind}:{label}:{chosen or ''}")
    with _lock:
        sdk = _sdks.get(key)
        if sdk is None:
            if current.acting_as is not None:
                sdk = _open_acting(current.acting_as)
            else:
                sdk = _open(chosen, current.credentials_file)
            _sdks[key] = sdk
            _hook()
        return sdk


def push_sdk(profile: str | None = None) -> object:
    """The SDK image builds push with: the launcher's after
    ``ns.login(project=...)``, else the one in use.

    So the service account the process runs as never pushes. The tokens
    of an account the process acts as are asked for with it too."""
    launcher = _settings.launcher
    if launcher is None:
        return get_sdk(profile)
    key = (os.getpid(), f"launcher:{launcher.profile or ''}")
    with _lock:
        sdk = _sdks.get(key)
        if sdk is None:
            sdk = _open(launcher.profile, None)
            _sdks[key] = sdk
            _hook()
        return sdk


def project_region(project_id: str, lookup: Callable[[], str]) -> str:
    """``lookup()`` once per project per process, then the cached value."""
    key = (os.getpid(), project_id)
    with _lock:
        found = _regions.get(key)
    if found is not None:
        return found
    region = lookup()
    with _lock:
        _regions[key] = region
    return region


def close() -> None:
    """Close every SDK this process opened. The next call reopens one.

    Long-running services can call it to release connections early.
    It is also registered once to run at interpreter exit.
    """
    pid = os.getpid()
    with _lock:
        mine = [key for key in _sdks if key[0] == pid]
        opened = [_sdks.pop(key) for key in mine]
        for key in [key for key in _regions if key[0] == pid]:
            del _regions[key]
    for sdk in opened:
        closer = getattr(sdk, "sync_close", None)
        if callable(closer):
            try:
                # In a running event loop (Jupyter), on a worker thread.
                off_loop(closer)
            except Exception:  # closing at exit must not raise
                pass


def _open(profile: str | None, credentials_file: Path | None) -> object:
    from .sdk_transport import open_sdk

    return open_sdk(profile, credentials_file=credentials_file)


def _open_acting(account_id: str) -> object:
    from .impersonation import token_as
    from .sdk_transport import open_sdk_with

    launcher = _settings.launcher or Launcher()
    return open_sdk_with(lambda: token_as(account_id), launcher.profile)


def _hook() -> None:
    global _hooked
    if not _hooked:
        atexit.register(close)
        _hooked = True
