"""``ns.login``: who this process is, and in which project it works.

``ns.login(project=...)`` runs the process as that project's pipeline
service account, ``ns-pipeline``. You sign in through the Nebius CLI, and
as you it asks for access tokens of that account (``core.impersonation``):
no key is made. With ``pipeline_key_expiry=`` it makes a temporary key of
the account instead (``core.keys``), for flows longer than a token lives.
Images push as ``image-pusher``, with a token asked for in the same way.
``ns.login(project=..., use_personal_token=True)`` is you instead. The
account names are the same in every project
(``session.PIPELINE_ACCOUNT``, ``session.PUSHER_ACCOUNT``).

A flow job gets a token of ``ns-pipeline``, or its key, as an injected
file. Neither ever reaches a build job or a SecretStash secret.
"""

import atexit
import json
import os
import shutil
import tempfile
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..core import session
from ..errors import AccessError, ValidationError
from ..ui.loop import off_loop

_OP = "login"
PERSONAL_WARNING = (
    "Personal token mode: image builds push with your own token when you "
    "may not act as image-pusher, and remote flows carry your token "
    "in their job until it expires (up to 12 hours). Every editor of the "
    "project can read it there and act as you until then. For team or "
    "long runs, set the project up (examples/setup/new_project.sh) and "
    "sign in without use_personal_token."
)
# How whoami names the credentials of a service-account login.
LOGIN_LABEL = "your login"
KEY_LABEL = "a temporary key"


def login(
    project: str | None = None,
    *,
    profile: str | None = None,
    use_personal_token: bool = False,
    pipeline_key_expiry: str | int | float | timedelta | None = None,
    quiet: bool = False,
) -> dict[str, object]:
    """Sign in to work in a project. Returns ``ns.whoami()``.

    ``ns.login()`` signs in with the active profile of the Nebius CLI
    config file (``~/.nebius/config.yaml``) and works in its project (its
    ``parent-id``). ``profile="name"`` does the same with that profile.
    ``project="project-..."`` works in that project, signed in with the
    active profile. Pass one of the two at most.

    By default the process then runs as that project's pipeline service
    account, ``ns-pipeline``. You sign in first, through the profile (the
    CLI opens the browser only when the login is missing or expired, and
    only where a person can answer). As you, ns then asks Nebius for access
    tokens of the account, which needs membership of the group
    ``ns-pipeline-users``. No key is made. Images push as the service
    account ``image-pusher``, with a token asked for in the same way. The
    region is always the project's.

    A remote flow job is handed a token of ``ns-pipeline``. The token ends
    with your own Nebius login, at most 12 hours after you signed in, and
    the job cannot renew it. That is the longest ``timeout`` of the flow,
    and its default. For a longer flow, pass
    ``pipeline_key_expiry="72h"``: the login makes a temporary key of
    ``ns-pipeline``, and the flow job gets that and renews its tokens. Only
    an admin of the project may make a key. It ends exactly after that
    time, counted from the login, so give the flow a shorter ``timeout``.
    The key is stored nowhere but in a private file of this
    process and in the flow jobs it starts.

    ``ns.login(..., use_personal_token=True)`` is you instead, for a
    project without these accounts or when you are not in that group: with one
    warning, builds push with your own token when you may not act as
    ``image-pusher``, and a remote flow job gets your token (as an injected
    file, until it expires).

    The two accounts are made once for a project by
    ``examples/setup/new_project.sh``.

    ``ns.login`` can be called again, to be another account, to work in
    another project, or for a new key: the new login replaces the old one.
    The same call again does nothing while your login lasts, and
    returns ``ns.whoami()`` (a notebook cell run twice); with
    ``pipeline_key_expiry`` it makes a new key. A login that fails
    changes nothing: the process stays as it was. A new login closes the
    connections of the old one, so let runs you are waiting on finish
    first.

    Example::

        ns.login()                            # the active profile's project
        ns.login(project="project-...")       # the active profile signs in
        ns.login(profile="work")              # the profile's project
        ns.login(project="project-...", pipeline_key_expiry="72h")
    """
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
    if project is not None and profile is not None:
        raise ValidationError(
            "ns.login takes project= or profile=, not both.",
            operation=_OP,
            recovery=(
                'Name the project: ns.login(project="project-..."), or the '
                'CLI profile whose project to use: ns.login(profile="name").'
            ),
        )
    key_lasts = None
    if pipeline_key_expiry is not None:
        key_lasts = _duration("pipeline_key_expiry", pipeline_key_expiry)
    personal = bool(use_personal_token)
    if personal and key_lasts is not None:
        raise ValidationError(
            "pipeline_key_expiry is for a login as ns-pipeline, not for "
            "use_personal_token=True.",
            operation=_OP,
            recovery="Pass one of the two.",
        )
    if project is None and profile is None:
        # By name, so that the login stays with it, and the same call after
        # `nebius profile activate` is a new login.
        profile = _active_profile()
    before = session.settings()
    # In a notebook, on a worker thread: the Nebius SDK refuses blocking
    # calls inside the notebook's event loop.
    found = off_loop(
        lambda: _login(project, profile, personal, key_lasts, quiet)
    )
    if personal and session.settings() is not before:
        warnings.warn(PERSONAL_WARNING, stacklevel=2)
    return found


def _login(
    project: str | None,
    profile: str | None,
    personal: bool,
    key_lasts: timedelta | None,
    quiet: bool,
) -> dict[str, object]:
    """``login`` with checked arguments."""
    from ..core.account import whoami

    before = session.settings()
    asked = (profile, project, personal, key_lasts)
    if before.login == asked and personal:
        _ensure_signed_in(profile)
        return whoami(quiet=quiet)
    if before.login == asked and _still_good(key_lasts):
        try:
            return whoami(quiet=quiet)
        except AccessError:
            pass  # Nebius rejects a login that has not ended: sign in again
    had = list(_key_folders)
    made: list[str] = []
    # You first: the profile, signed in when needed.
    session.configure(
        profile=profile, project=project, use_personal_token=personal
    )
    try:
        _ensure_signed_in(profile)
        if project is None:
            # The profile's project, kept for everything that follows.
            project = _profile_project(profile)
            session.update(project=project)
        if not personal:
            _act_as_the_pipeline_account(project, profile, key_lasts, made)
        # Who image builds will push as, kept for whoami.
        from ..core import push

        session.remember_push(push.describe(None, project, check=True))
        found = whoami(quiet=quiet)
    except BaseException:
        # A login that fails changes nothing: the session as it was, with
        # its key files, and no new key left on disk or in Nebius.
        session.restore(before)
        for folder in [f for f in _key_folders if f not in had]:
            _forget_key_file(folder / "key.json")
        _delete_keys(profile, made)
        raise
    session.update(login=asked)
    # Only now are the old login's key files of no use.
    for folder in had:
        _forget_key_file(folder / "key.json")
    return found


def _duration(name: str, value: object) -> timedelta:
    """A key's lifetime, from ``"2h"``, seconds or a ``timedelta``."""
    from ..core.poll import duration_seconds

    seconds = duration_seconds(value)
    if seconds is None or seconds <= 0:
        raise ValidationError(
            f'{name} is a duration, such as "2h", not {value!r}.',
            operation=_OP,
        )
    return timedelta(seconds=seconds)


def _still_good(key_lasts: timedelta | None) -> bool:
    """The same login again can do nothing: you are still signed in. One
    with a key always makes a new key, which lasts its full time."""
    from ..core import impersonation

    if key_lasts is not None:
        return False
    try:
        _, until = impersonation.token(session.push_sdk())
    except AccessError:
        return False
    return until is None or until > datetime.now(timezone.utc)


def _act_as_the_pipeline_account(
    project: str,
    profile: str | None,
    key_lasts: timedelta | None,
    made: list[str],
) -> None:
    """Act as ``ns-pipeline``: with tokens asked for as you, or, with
    ``key_lasts``, with a new key of it, whose id goes to ``made``."""
    from ..core import impersonation, keys, push

    name = session.PIPELINE_ACCOUNT
    you = session.get_sdk(None)
    account = push.find_account(you, project, name)
    if not account.known:
        raise push.unknown(account, name, project, _OP)
    if account.id is None:
        raise ValidationError(
            f"{project} is not set up for {name}: {account.why}.",
            operation=_OP,
            project=project,
            recovery=(
                "Set the project up once (examples/setup/new_project.sh "
                f"{project}), or sign in as yourself: "
                "ns.login(project=..., use_personal_token=True)."
            ),
        )
    launcher = session.Launcher(profile=profile)
    if key_lasts is None:
        session.configure(
            project=project,
            identity=("service_account", LOGIN_LABEL),
            launcher=launcher,
            acting_as=account.id,
        )
        impersonation.token_as(account.id)  # refused here, if at all
        return
    new = keys.make_key(you, project, account.id, name, key_lasts)
    made.append(new.id)
    path = _key_file(new.text)
    keys.key_token(path, wait=True)  # IAM knows it now
    session.configure(
        credentials_file=path,
        project=project,
        identity=("service_account", KEY_LABEL),
        launcher=launcher,
        key_expires=new.expires,
    )


def _delete_keys(profile: str | None, made: list[str]) -> None:
    """Delete the keys a failed login made. Best effort."""
    if not made:
        return
    from ..core import keys

    try:
        you = session._open(profile, None)
    except Exception:
        return
    for kid in made:
        keys.delete_key(you, kid)
    keys._close(you)


def _active_profile() -> str:
    """The CLI config file's active profile."""
    from ..core.profile import active_profile

    name = active_profile()
    if name is None:
        raise ValidationError(
            f"ns.login found no active Nebius CLI profile in "
            f"{session.CONFIG_FILE}.",
            operation=_OP,
            recovery=(
                "Make or choose one (nebius profile create, nebius profile "
                'activate), or name the project: ns.login(project="project-'
                '...").'
            ),
        )
    return name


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
                "Set the profile's (nebius config set parent-id "
                'project-...), or name it: ns.login(project="project-...").'
            ),
        ) from None
    return where


def sign_in_with_key(text: str, *, project: str) -> None:
    """In a flow job: act as the service account whose key ``text`` is,
    after checking that Nebius accepts it as the account it names."""
    from ..core.account import _account
    from ..core.session import get_sdk

    account_id, expires = _key_facts(text)
    path = _key_file(text)
    identity = ("service_account", KEY_LABEL)
    try:
        session.configure(
            credentials_file=path,
            project=project,
            identity=identity,
            key_expires=expires,
        )
        try:
            account = _account(get_sdk(None))
        except AccessError:
            raise AccessError(
                "The key handed to this job was rejected: expired, "
                "deactivated or deleted.",
                operation=_OP,
                recovery="Sign in again (ns.login) and submit the flow again.",
            ) from None
        if (account.get("kind"), account.get("id")) != (
            "service_account",
            account_id,
        ):
            raise AccessError(
                "The key handed to this job does not sign in as the service "
                f"account it names ({account_id}).",
                operation=_OP,
                recovery="Sign in again (ns.login) and submit the flow again.",
            )
    except BaseException:
        _forget_key_file(path)
        raise


def _ensure_signed_in(profile: str | None) -> None:
    """Make sure the credentials in use work; a CLI profile whose login
    is missing or expired is signed in again through the CLI."""
    from ..core.account import _account, cli_sign_in
    from ..core.session import auth_source, get_sdk

    from_profile = auth_source(profile)[0] == "profile"
    try:
        # The SDK sends no token once it has expired, and Nebius then
        # answers "anonymous", not an error.
        if _account(get_sdk(None))["kind"] != "anonymous":
            return
    except AccessError:
        if not from_profile:
            raise
    if not from_profile:
        raise AccessError(
            "The credentials in use are missing or expired.",
            operation=_OP,
            recovery="Set a new NEBIUS_IAM_TOKEN, or use a CLI profile.",
        )
    cli_sign_in(profile)


def _key_facts(text: str) -> tuple[str, datetime]:
    """The key's service account and its end, from the key's text as
    ``core.keys.make_key`` wrote it."""
    try:
        found = json.loads(text)
        return (
            str(found["subject-credentials"]["sub"]),
            datetime.fromisoformat(found["expires-at"]),
        )
    except (ValueError, KeyError, TypeError):
        raise ValidationError(
            "This job was handed something that is not a login's key.",
            operation=_OP,
            recovery="Sign in again (ns.login) and submit the flow again.",
        ) from None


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
