"""``ns.login``: who this process is. ``ns.configure``: its defaults.

``ns.login()`` is you, through the Nebius CLI. ``ns.login(service_account=
"name")`` reads that service account's key from the SecretStash secret
``sa-key-<name>`` (as you), checks it, and from then on the process acts
as the service account. A flow job it starts gets the same key version
by reference and signs in through ``sign_in_with_key``, as here.

Two identities, then: jobs, secrets and the task bucket are the service
account's; image builds push as you, the launcher (``session.push_sdk``),
so the service account's token never reaches a build job.
"""

import atexit
import json
import os
import shutil
import tempfile
import warnings
from datetime import datetime, timezone
from pathlib import Path

from ..core import session
from ..errors import AccessError, ValidationError
from .secret import Secret, _slug

_OP = "login"
# Warn when the key has fewer days left than this.
EXPIRY_WARNING_DAYS = 14


# The secret that holds a service account's key: sa-key-<name>.
KEY_PREFIX = "sa-key-"


def key_secret_name(service_account: str) -> str:
    """The secret that holds a service account's key: ``sa-key-<name>``."""
    return KEY_PREFIX + _slug(service_account)


def login(
    service_account: str | None = None,
    *,
    profile: str | None = None,
    project: str | None = None,
    quiet: bool = False,
) -> dict[str, object]:
    """Sign in: as you, or as a service account. Returns ``ns.whoami()``.

    ``ns.login()`` is you, through the active Nebius CLI profile (or
    ``profile``); the CLI opens the browser only when the login is
    missing or expired, and only where a person can answer. A profile
    made for a service account works the same way, with no browser.

    ``ns.login(service_account="name")`` reads the service account's key
    from the SecretStash secret ``sa-key-<name>`` with that login, checks
    it (it must sign in as a service account of that name; a warning
    when it expires within 14 days), and from then on everything this
    process creates is created as the service account, in its own
    project unless ``project`` says otherwise. The region is always the
    project's. Images are still built as you: a build pushes as the
    project's ``image-pusher``, through you, never as the service
    account (a warning when you may not).

    Example::

        ns.login(service_account="perfect-pipeline")
    """
    current = session.settings()
    kept = project if project is not None else current.project
    # You first: the profile, signed in when needed.
    session.configure(profile=profile, project=kept)
    _ensure_signed_in(profile)
    if service_account is None:
        from ..core.account import whoami

        return whoami(quiet=quiet)
    if not isinstance(service_account, str) or not service_account.strip():
        raise ValidationError(
            "service_account is a service account's name.", operation=_OP
        )
    if service_account.startswith(KEY_PREFIX):
        raise ValidationError(
            "service_account is the account's name, such as "
            f"'{service_account[len(KEY_PREFIX) :]}'; '{service_account}' "
            "is the name of its key secret.",
            operation=_OP,
        )
    name = key_secret_name(service_account)
    text, version = _read_key(name)
    you = session.settings()
    try:
        sign_in_with_key(
            text,
            identity=("service_account", name),
            key_version=version,
            project=project,
            expected_name=service_account,
            launcher=session.Launcher(profile=profile),
        )
    except BaseException:
        # A key that does not check out leaves the process as you.
        session.configure(
            profile=you.profile, project=you.project, region=you.region
        )
        raise
    _warn_if_you_cannot_push()
    from ..core.account import whoami

    return whoami(quiet=quiet)


def _warn_if_you_cannot_push() -> None:
    """Warn now when your image builds would be refused. Quiet when it
    cannot be checked: the build says why."""
    from ..core import push

    try:
        problem = push.problem(str(session.settings().project or ""))
    except Exception:
        return
    if problem:
        warnings.warn(f"Image builds will be refused: {problem}", stacklevel=3)


def configure(
    *, project: str | None = None, sdk: object | None = None
) -> None:
    """Set this process's defaults: ``project`` for calls that pass none,
    or ``sdk``, a ``nebius.sdk.SDK`` you built (used as-is, never closed by
    this package). Who the process is stays as ``ns.login`` set it;
    ``configure()`` with no arguments restores these defaults."""
    current = session.settings()
    session.configure(
        sdk=sdk,
        credentials_file=current.credentials_file,
        profile=current.profile,
        project=project,
        identity=current.identity,
        key_version=current.key_version,
        key_expires=current.key_expires,
        launcher=current.launcher,
    )


def sign_in_with_key(
    text: str,
    *,
    identity: tuple[str, str],
    key_version: str | None,
    project: str | None,
    expected_name: str | None = None,
    launcher: "session.Launcher | None" = None,
) -> dict[str, object]:
    """Act as the service account whose key ``text`` is, after checking
    it: a key, accepted by Nebius, of the account it names (and named
    ``expected_name``). The project is ``project``, else the account's
    own. ``launcher`` is who pushes images (none in a flow job, where
    nothing is built). Returns the account."""
    from ..core.account import _account
    from ..core.session import get_sdk

    kid, account_id = _key_ids(text, identity[1])
    path = _key_file(text)
    session.configure(
        credentials_file=path,
        project=project,
        identity=identity,
        key_version=key_version,
    )
    try:
        account = _account(get_sdk(None))
    except AccessError:
        raise AccessError(
            f"The key in {identity[1]} was rejected: expired, deactivated "
            "or deleted.",
            operation=_OP,
            recovery=(
                "Generate a new key (nebius iam auth-public-key generate) "
                f"and store it as a new version of {identity[1]}."
            ),
        ) from None
    if account.get("kind") != "service_account" or account.get("id") != (
        account_id
    ):
        raise AccessError(
            f"The key in {identity[1]} does not sign in as the service "
            f"account it names ({account_id}).",
            operation=_OP,
        )
    if expected_name is not None and account.get("name") != expected_name:
        raise AccessError(
            f"The key in {identity[1]} belongs to the service account "
            f"{account.get('name')!r} ({account_id}), not {expected_name!r}.",
            operation=_OP,
            recovery=(
                "If the account was renamed, store its key as "
                f"{key_secret_name(str(account.get('name')))}."
            ),
        )
    expires = _key_expiry(kid)
    own = account.get("project")
    if project is None and own:
        project = str(own)
    session.configure(
        credentials_file=path,
        project=project,
        identity=identity,
        key_version=key_version,
        key_expires=expires,
        launcher=launcher,
    )
    _warn_if_expiring(kid, expires)
    return account


def _ensure_signed_in(profile: str | None) -> None:
    """Make sure the credentials in use work; a CLI profile whose login
    expired is signed in again through the CLI."""
    from ..core.account import _account, cli_sign_in
    from ..core.session import auth_source, get_sdk

    try:
        _account(get_sdk(None))
    except AccessError:
        if auth_source(profile)[0] != "profile":
            raise
        cli_sign_in(profile)


def _read_key(name: str) -> tuple[str, str]:
    """The key's text and version, from the secret ``name`` in the
    current project, read with the credentials in use."""
    from ..core.profile import resolve_location
    from . import stash

    where, _region = resolve_location(profile=None, project=None, region=None)
    try:
        _secret_id, version, entries = Secret.existing(name=name)._read(
            stash.stash(None), where
        )
    except ValidationError as exc:
        if "There is no secret" not in str(exc):
            raise
        raise ValidationError(
            f"There is no key secret {name} in project {where}.",
            operation=_OP,
            project=where,
            recovery=(
                "Generate a key and store it there: nebius iam "
                "auth-public-key generate --service-account-id <id> "
                "--output key.json, then nebius mysterybox secret create "
                f"--name {name} with the file's text as its one entry."
            ),
        ) from None
    if len(entries) != 1:
        raise ValidationError(
            f"The secret {name} must hold one entry, the service-account "
            f"key file's text; it has {len(entries)}.",
            operation=_OP,
        )
    value = entries[0].value
    return (value.decode() if isinstance(value, bytes) else value), version


def _key_ids(text: str, where: str) -> tuple[str, str]:
    """The key's id and its service account's id, from the key's text."""
    try:
        found = json.loads(text)["subject-credentials"]
        return str(found["kid"]), str(found["sub"])
    except (ValueError, KeyError, TypeError):
        raise ValidationError(
            f"{where} does not hold a service-account key file "
            "(nebius iam auth-public-key generate).",
            operation=_OP,
        ) from None


def _key_expiry(kid: str) -> datetime | None:
    """When the key expires; ``None`` when never, or it cannot be read."""
    try:
        from nebius.api.nebius.iam.v1 import (
            AuthPublicKeyServiceClient,
            GetAuthPublicKeyRequest,
        )

        from ..core.session import get_sdk

        key = (
            AuthPublicKeyServiceClient(get_sdk(None))  # type: ignore[arg-type]
            .get(GetAuthPublicKeyRequest(id=kid))
            .wait()
        )
        expires = key.spec.expires_at
    except Exception:
        return None
    if not isinstance(expires, datetime) or expires.year < 2000:
        return None  # no expiry
    return expires


def _warn_if_expiring(kid: str, expires: datetime | None) -> None:
    """Warn when the key expires soon."""
    if expires is None:
        return
    left = expires - datetime.now(timezone.utc)
    if left.days < EXPIRY_WARNING_DAYS:
        warnings.warn(
            f"The service-account key {kid} expires on "
            f"{expires:%Y-%m-%d}, in {max(left.days, 0)} days: rotate it.",
            stacklevel=4,
        )


# Folders holding a key file, removed by forget_key_files or at exit.
_key_folders: list[Path] = []


def forget_key_files() -> None:
    """Remove the key files written so far. Best effort: never raises."""
    while _key_folders:
        shutil.rmtree(_key_folders.pop(), ignore_errors=True)


def _key_file(text: str) -> Path:
    """The key in a file only this user can read, removed when the
    process ends: the SDK reads a key from a file."""
    folder = Path(tempfile.mkdtemp(prefix="ns-key-"))
    _key_folders.append(folder)
    atexit.register(shutil.rmtree, folder, True)
    path = folder / "key.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    return path
