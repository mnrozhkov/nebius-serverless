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
from .secret import Secret

_OP = "login"
PERSONAL_WARNING = (
    "Personal token mode: image builds in a project without a push "
    "account push with your own token, and remote flows carry your token "
    "in their job until it expires (up to 12 hours). Anyone who can read "
    "such a job can act as you until then. For team or long runs, use a "
    "service account and image-pusher (examples/setup/new_project.sh)."
)
# Warn when the key has fewer days left than this.
EXPIRY_WARNING_DAYS = 14


# The secret that holds a service account's key: sa-key-<name>.
KEY_PREFIX = "sa-key-"


def key_secret_name(service_account: str) -> str:
    """The secret that holds a service account's key: ``sa-key-<name>``."""
    from ..core.push import key_secret

    return key_secret(service_account)


def login(
    service_account: str | None = None,
    *,
    profile: str | None = None,
    project: str | None = None,
    image_pusher: str | None = session.DEFAULT_PUSHER,
    use_personal_token: bool = False,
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
    project's.

    ``image_pusher`` names the service account image builds push as
    (``image-pusher`` by default), never the account the process runs
    as. Its token is made from its key in ``sa-key-<image_pusher>``, read
    as you, or by impersonating it, which needs the admin role. The login
    checks this now and fails when the account exists but gives you no
    token, cannot be looked up, or (named other than the default) does
    not exist; a process signed in as a service account then stays you.
    Without the default account in the project the login passes, but
    builds are refused (with ``use_personal_token=True`` a person's push
    with their own token).
    ``image_pusher=None`` turns builds off.

    By default your own token never leaves this machine: without a push
    account, builds are refused, and so are remote flows started as you.
    ``use_personal_token=True`` allows both, with one warning: builds push
    with your token where the project has no push account, and a remote
    flow job gets your token (as an injected file, until it expires).
    Not with ``service_account``.

    Example::

        ns.login(service_account="perfect-pipeline")
    """
    if image_pusher is not None and (
        not isinstance(image_pusher, str)
        or not image_pusher.strip()
        or image_pusher.startswith(KEY_PREFIX)
    ):
        raise ValidationError(
            "image_pusher is a service account's name, such as "
            "'image-pusher', or None.",
            operation=_OP,
        )
    if use_personal_token and service_account is not None:
        raise ValidationError(
            "use_personal_token is for signing in as you; a service account "
            "renews its own tokens. Pass one of them.",
            operation=_OP,
        )
    before = session.settings()
    # As a service account the project is the account's: go back to yours.
    base = before.person_project if before.identity else before.project
    kept = project if project is not None else base
    # You first: the profile, signed in when needed.
    session.configure(
        profile=profile,
        project=kept,
        image_pusher=image_pusher,
        use_personal_token=bool(use_personal_token),
    )
    try:
        _ensure_signed_in(profile)
        if service_account is None:
            _check_push()
    except BaseException:
        # A login that fails changes nothing.
        session.restore(before)
        raise
    if service_account is None:
        if use_personal_token:
            warnings.warn(PERSONAL_WARNING, stacklevel=2)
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
        _check_push()
    except BaseException:
        # A key or a push account that does not check out leaves the
        # process as you.
        session.restore(you)
        raise
    session.update(person_project=kept)
    from ..core.account import whoami

    return whoami(quiet=quiet)


def _check_push() -> None:
    """Who image builds will push as, kept for whoami; raises when they
    would be refused although the push account is set up. The project is
    found as builds find it (the CLI profile when none is set); without
    one there is nothing to check, and whoami says so."""
    from ..core import push
    from ..core.profile import resolve_location

    try:
        project, _region = resolve_location(
            profile=None, project=None, region=None
        )
    except ValidationError:
        return
    session.remember_push(push.check(project))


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
        image_pusher=current.image_pusher,
        push_as=current.push_as,
        use_personal_token=current.use_personal_token,
        person_project=current.person_project,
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

    kid, account_id = _key_ids(text, identity[1])
    path = _key_file(text)
    try:
        return _sign_in(
            text,
            path,
            kid,
            account_id,
            identity,
            key_version,
            project,
            expected_name,
            launcher,
        )
    except BaseException:
        _forget_key_file(path)
        raise


def _sign_in(
    text: str,
    path: Path,
    kid: str,
    account_id: str,
    identity: tuple[str, str],
    key_version: str | None,
    project: str | None,
    expected_name: str | None,
    launcher: "session.Launcher | None",
) -> dict[str, object]:
    from ..core.account import _account
    from ..core.session import get_sdk

    pusher = session.settings().image_pusher
    session.configure(
        credentials_file=path,
        project=project,
        identity=identity,
        key_version=key_version,
        image_pusher=pusher,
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
    expires, known = _key_expiry(kid)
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
        image_pusher=pusher,
    )
    if known:
        _warn_if_expiring(kid, expires)
    else:
        warnings.warn(
            f"Could not read when the service-account key {kid} expires, so "
            "runs are not checked against it.",
            stacklevel=5,
        )
    _forget_other_key_files(path)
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
                "--output key.json, then nebius secretstash secret create "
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


def _key_expiry(kid: str) -> tuple[datetime | None, bool]:
    """When the key expires (``None``: never), and whether that could be
    read at all."""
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
        return None, False
    if not isinstance(expires, datetime) or expires.year < 2000:
        return None, True  # no expiry
    return expires, True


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


def _forget_key_file(path: Path) -> None:
    """Remove one key file and its folder now."""
    folder = path.parent
    if folder in _key_folders:
        _key_folders.remove(folder)
    shutil.rmtree(folder, ignore_errors=True)


def _forget_other_key_files(path: Path) -> None:
    """Remove the key files of earlier sign-ins: only ``path`` is in use."""
    for folder in [f for f in _key_folders if f != path.parent]:
        _key_folders.remove(folder)
        shutil.rmtree(folder, ignore_errors=True)


def _remove_if_mine(folder: Path, owner: int) -> None:
    """At exit, remove the folder in the process that wrote it, not in a
    forked child that inherited the exit hook."""
    if os.getpid() == owner:
        shutil.rmtree(folder, ignore_errors=True)


def _key_file(text: str) -> Path:
    """The key in a file only this user can read, removed when the
    process ends: the SDK reads a key from a file."""
    folder = Path(tempfile.mkdtemp(prefix="ns-key-"))
    _key_folders.append(folder)
    atexit.register(_remove_if_mine, folder, os.getpid())
    path = folder / "key.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    return path
