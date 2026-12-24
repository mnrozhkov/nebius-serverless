"""``ns.login``: who this process is, and in which project it works.

``ns.login(project=...)`` runs the process as that project's pipeline
service account, ``ns-pipeline``: its key is read from the SecretStash
secret ``sa-key-ns-pipeline`` as you (through the Nebius CLI) and checked.
A flow job it starts gets the same key version by reference and signs in
through ``sign_in_with_key``, as here.
``ns.login(project=..., use_personal_token=True)`` is you instead. The
project is always named. The account names are the same in every project
(``session.PIPELINE_ACCOUNT``, ``session.PUSHER_ACCOUNT``).

Two identities, then: jobs, secrets and the task bucket are the service
account's; image builds get ``image-pusher``'s token with your
credentials, the launcher's (``session.push_sdk``), so the service
account's token never reaches a build job.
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
    "such a job can act as you until then. For team or long runs, set "
    "the project up (examples/setup/new_project.sh) and sign in without "
    "use_personal_token."
)
# Warn when the key has fewer days left than this.
EXPIRY_WARNING_DAYS = 14


def key_secret_name(service_account: str) -> str:
    """The secret that holds a service account's key: ``sa-key-<name>``."""
    from ..core.push import key_secret

    return key_secret(service_account)


def login(
    project: str | None = None,
    *,
    profile: str | None = None,
    use_personal_token: bool = False,
    quiet: bool = False,
) -> dict[str, object]:
    """Sign in to work in a project. Returns ``ns.whoami()``.

    Name the project, the CLI profile, or both: there is no
    ``ns.login()`` without one. ``project="project-..."`` works in that
    project, signed in with the active profile of the Nebius CLI config
    file (``~/.nebius/config.yaml``). ``profile="name"`` signs in with that
    profile and works in its project (its ``parent-id``). With both, the
    project is the one you named.

    By default the process then runs as that project's pipeline service
    account, ``ns-pipeline``. You sign in first, through the profile (the
    CLI opens the browser only when the login is missing or expired, and
    only where a person can answer). The account's key is then read from
    the SecretStash secret ``sa-key-ns-pipeline`` in the project and
    checked: it must sign in as ``ns-pipeline`` (a warning when it expires
    within 14 days). From then on everything this process creates is
    created as that account, in that project. The region is always the
    project's.

    Image builds push as the service account ``image-pusher``, never as
    ``ns-pipeline``: its token is made from its key in
    ``sa-key-image-pusher``, read as you, or by impersonating it, which
    needs the admin role. The login checks this now and fails when
    ``image-pusher`` exists but gives you no token, or cannot be looked
    up.

    ``ns.login(..., use_personal_token=True)`` is you instead, for a project
    without these accounts: with one warning, builds push
    with your own token where the project has no ``image-pusher``, and a
    remote flow job gets your token (as an injected file, until it
    expires).

    The two accounts and their keys are made once for a project by
    ``examples/setup/new_project.sh``.

    ``ns.login`` can be called again, to be another account or to work in
    another project: the new login replaces the old one. The same call
    again does nothing and returns ``ns.whoami()`` (a notebook cell run
    twice). A login that fails changes nothing: the process stays as it
    was. A new login closes the connections of the old one, so let runs
    you are waiting on finish first.

    Example::

        ns.login(project="project-...")       # the active profile signs in
        ns.login(profile="work")              # the profile's project
    """
    from ..core.account import whoami

    if project is not None and (
        not isinstance(project, str) or not project.strip()
    ):
        raise ValidationError(
            "project is a project id, such as 'project-...'.",
            operation=_OP,
            recovery='Pass the id: ns.login(project="project-...").',
        )
    if profile is not None and (
        not isinstance(profile, str) or not profile.strip()
    ):
        raise ValidationError(
            "profile is the name of a Nebius CLI profile.",
            operation=_OP,
            recovery='Pass the name: ns.login(profile="name").',
        )
    if project is None and profile is None:
        raise ValidationError(
            "ns.login needs project= or profile=.",
            operation=_OP,
            recovery=(
                'Name the project: ns.login(project="project-..."), or the '
                'CLI profile whose project to use: ns.login(profile="name").'
            ),
        )
    before = session.settings()
    asked = (profile, project, bool(use_personal_token))
    if before.login == asked:
        return whoami(quiet=quiet)
    had = list(_key_folders)
    # You first: the profile, signed in when needed.
    session.configure(
        profile=profile,
        project=project,
        use_personal_token=bool(use_personal_token),
    )
    try:
        _ensure_signed_in(profile)
        if project is None:
            # The profile's project, kept for everything that follows.
            project = _profile_project(profile)
            session.update(project=project)
        if not use_personal_token:
            name = key_secret_name(session.PIPELINE_ACCOUNT)
            text, version = _read_key(name)
            sign_in_with_key(
                text,
                identity=("service_account", name),
                key_version=version,
                project=project,
                expected_name=session.PIPELINE_ACCOUNT,
                launcher=session.Launcher(profile=profile),
            )
        # Who image builds will push as, kept for whoami; raises when they
        # would be refused although the push account is set up.
        from ..core import push

        session.remember_push(push.check(project))
        found = whoami(quiet=quiet)
        if use_personal_token:
            warnings.warn(PERSONAL_WARNING, stacklevel=2)
    except BaseException:
        # A login that fails changes nothing: the session as it was, with
        # its key file, and no new key file left on disk.
        session.restore(before)
        for folder in [f for f in _key_folders if f not in had]:
            _forget_key_file(folder / "key.json")
        raise
    session.update(login=asked)
    # Only now are the old login's key files of no use.
    for folder in had:
        _forget_key_file(folder / "key.json")
    return found


def _profile_project(profile: str | None) -> str:
    """The project of the CLI profile (its ``parent-id``)."""
    from ..core.profile import resolve_location

    try:
        where, _region = resolve_location(
            profile=None, project=None, region=None
        )
    except ValidationError:
        raise ValidationError(
            f"ns.login found no project: the CLI profile {profile!r} "
            "names none.",
            operation=_OP,
            recovery=(
                'Pass it: ns.login(project="project-...", profile=...), or '
                "set the profile's: nebius config set parent-id project-..."
            ),
        ) from None
    return where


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
                f"Rename the account to {expected_name} (nebius iam "
                f"service-account update --id {account_id} --name "
                f"{expected_name}), or store the key of the account that "
                f"has that name in {identity[1]}."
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
    )
    if known:
        _warn_if_expiring(kid, expires)
    else:
        warnings.warn(
            f"Could not read when the service-account key {kid} expires, so "
            "runs are not checked against it.",
            stacklevel=5,
        )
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
                "Set the project up once (examples/setup/new_project.sh "
                f"{where}), or sign in as yourself: "
                "ns.login(project=..., use_personal_token=True)."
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
