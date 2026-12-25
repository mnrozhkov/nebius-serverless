"""Who image builds push as: the push account (``image-pusher``).

The process runs as the pipeline service account after
``ns.login(project=...)``, but that account's token never reaches a build
job. Builds push as the push account, ``image-pusher`` in every project.
``mint`` gives the one token a build pushes with, or refuses:

- After ``ns.login(project=...)``: a token made from the temporary key of
  the push account that the login made (``core.keys``). When that key has
  ended: refused, sign in again.
- As a person, and the project has the push account: its token, by
  impersonating it, which needs the admin role.
- As a person otherwise: the person's own token, only after
  ``ns.login(project=..., use_personal_token=True)``.
- A service account without the push account's key: always refused.
- The push account cannot be looked up: refused, never a fallback.

Tokens and keys pass through here and are never logged or put in errors.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import AccessError
from .session import ACCOUNTS_SUFFIX, PUSHER_ACCOUNT

_OPERATION = "build"
_TOKEN_TIMEOUT = 30.0
_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
_SUBJECT_ID = "urn:nebius:params:oauth:token-type:subject_identifier"
_SETUP = "docs/guides/project-setup.md"


@dataclass(frozen=True)
class Minted:
    """A push token, until when it works, and whose it is."""

    token: str = field(repr=False)
    expires: datetime | None
    who: str


@dataclass(frozen=True)
class Account:
    """A service account that works for a project: its id, or ``None`` and
    why. ``known`` is ``False`` when the lookup failed. ``home`` is the
    project the account itself is in."""

    id: str | None
    why: str = ""
    known: bool = True
    home: str = ""


def mint(profile: str | None, project: str) -> Minted:
    """The token a build in ``project`` pushes with. Raises
    ``AccessError`` when the build must not push."""
    from .keys import key_token
    from .session import push_sdk, settings

    current = settings()
    if current.pusher_file is not None:
        if _ended(current.pusher_expires):
            raise AccessError(
                f"The login's key of {PUSHER_ACCOUNT} has expired, so the "
                "build cannot push.",
                operation=_OPERATION,
                project=project,
                recovery=(
                    "Sign in again (the same ns.login call), or make the "
                    "key last longer: ns.login(..., pusher_key_expiry=...)."
                ),
            )
        value, expires = key_token(current.pusher_file)
        return Minted(value, expires, f"service account {PUSHER_ACCOUNT}")
    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    if account.get("kind") == "service_account":
        raise AccessError(
            f"Images are not pushed as a service account ({name}).",
            operation=_OPERATION,
            project=project,
            recovery=(
                "Build before the job starts, in a process signed in with "
                "ns.login(project=...)."
            ),
        )
    pusher = find_account(sdk, project, PUSHER_ACCOUNT)
    if not pusher.known:
        raise unknown(pusher, PUSHER_ACCOUNT, project, _OPERATION)
    actor, actor_expires = token(sdk)
    if pusher.id is not None:
        minted = impersonate(sdk, pusher.id, actor)
        if minted is not None:
            value, expires = minted
            who = f"service account {PUSHER_ACCOUNT} (through {name})"
            return Minted(value, expires, who)
        why = f"you may not act as {PUSHER_ACCOUNT}"
    else:
        why = pusher.why
    if settings().use_personal_token:
        who = f"{name} ({why}; personal token)"
        return Minted(actor, actor_expires, who)
    raise AccessError(
        f"The build cannot push as {PUSHER_ACCOUNT} ({why}), and your own "
        "token is not sent to a build job by default.",
        operation=_OPERATION,
        project=project,
        recovery=(
            f"Set up {PUSHER_ACCOUNT} ({_SETUP}) and sign in with "
            "ns.login(project=...)" + _personal_hint() + "."
        ),
    )


def describe(profile: str | None, project: str) -> str:
    """Who a build would push as, for a dry run and ``whoami``. Mints
    nothing, so some refusals show only on the build."""
    from .session import push_sdk, settings

    current = settings()
    if current.pusher_file is not None:
        end = current.pusher_expires
        if _ended(end):
            return (
                f"nobody: the key of {PUSHER_ACCOUNT} expired, sign in again"
            )
        until = f" (key until {end:%Y-%m-%d %H:%M} UTC)" if end else ""
        return f"service account {PUSHER_ACCOUNT}{until}"
    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    if account.get("kind") == "service_account":
        return f"nobody: a service account does not push ({name})"
    pusher = find_account(sdk, project, PUSHER_ACCOUNT)
    if not pusher.known:
        return f"nobody: could not look up {PUSHER_ACCOUNT} ({pusher.why})"
    if pusher.id is not None:
        other = ", or your own token" if current.use_personal_token else ""
        return f"service account {PUSHER_ACCOUNT} (through {name}){other}"
    if current.use_personal_token:
        return f"{name} ({pusher.why}; personal token)"
    return f"nobody: {pusher.why}" + (
        " (ns.login(project=..., use_personal_token=True) pushes with your "
        "own token)"
        if _personal_hint()
        else ""
    )


def unknown(
    account: Account, name: str, project: str, operation: str
) -> AccessError:
    """The error for an account that could not be looked up."""
    return AccessError(
        f"Could not look up {name} in {project} ({account.why}).",
        operation=operation,
        project=project,
        recovery="Retry; or check the project and your rights there.",
    )


def _ended(expires: datetime | None) -> bool:
    return expires is not None and expires <= datetime.now(timezone.utc)


def _personal_hint() -> str:
    """``use_personal_token`` as a way out, unless the process signed in
    as a service account."""
    from .session import settings

    if settings().identity is not None:
        return ""
    return ", or sign in with ns.login(project=..., use_personal_token=True)"


def token(sdk: Any) -> tuple[str, datetime | None]:
    """The access token of ``sdk``'s account, and when it expires."""
    try:
        found = sdk.get_token_sync(timeout=_TOKEN_TIMEOUT)
        value = found.token
    except Exception:
        raise AccessError(
            "Could not get an access token to push the image.",
            operation=_OPERATION,
        ) from None
    if not isinstance(value, str) or value == "":
        raise AccessError(
            "The credentials in use give no access token, so the build "
            "cannot push.",
            operation=_OPERATION,
        )
    expires = getattr(found, "expiration", None)
    return value, expires if isinstance(expires, datetime) else None


def find_account(sdk: object, project: str, name: str) -> Account:
    """The service account ``name`` that works for ``project``, looked up
    with ``sdk``: it is in the project ``<project's name>-accounts``."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.iam.v1 import (
        GetServiceAccountByNameRequest,
        ServiceAccountServiceClient,
    )
    from nebius.api.nebius.iam.v2 import (
        GetProjectByNameRequest,
        GetProjectRequest,
        ProjectServiceClient,
    )

    projects = ProjectServiceClient(sdk)  # type: ignore[arg-type]
    accounts = ServiceAccountServiceClient(sdk)  # type: ignore[arg-type]
    missing = ""
    try:
        own = projects.get(GetProjectRequest(id=project)).wait().metadata
        home_name = f"{own.name}{ACCOUNTS_SUFFIX}"
        missing = f"no project {home_name}"
        home = projects.get_by_name(
            GetProjectByNameRequest(parent_id=own.parent_id, name=home_name)
        ).wait()
        home_id = str(home.metadata.id)
        missing = f"no {name} service account in {home_name}"
        found = accounts.get_by_name(
            GetServiceAccountByNameRequest(parent_id=home_id, name=name)
        ).wait()
    except RequestError as exc:
        code = _code(exc)
        if code == "NOT_FOUND" and missing:
            return Account(None, missing)
        return Account(None, code or "error", known=False)
    return Account(str(found.metadata.id), home=home_id)


def impersonate(
    sdk: object, service_account: str, actor: str
) -> tuple[str, datetime | None] | None:
    """Exchange ``actor`` for the service account's token, or ``None``
    when IAM refuses (only admins may impersonate)."""
    from nebius.aio.authorization.options import OPTION_TYPE, Types
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.iam.v1 import (
        ExchangeTokenRequest,
        TokenExchangeServiceClient,
    )

    request = ExchangeTokenRequest(
        grant_type=_EXCHANGE,
        requested_token_type=_ACCESS_TOKEN,
        subject_token=service_account,
        subject_token_type=_SUBJECT_ID,
        actor_token=actor,
        actor_token_type=_ACCESS_TOKEN,
    )
    try:
        response = (
            TokenExchangeServiceClient(sdk)  # type: ignore[arg-type]
            .exchange(request, auth_options={OPTION_TYPE: Types.DISABLE})
            .wait()
        )
    except RequestError:
        return None
    value = str(response.access_token or "")
    if not value:
        return None
    seconds = int(response.expires_in or 0)
    expires = (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
        if seconds
        else None
    )
    return value, expires


def _account_of(sdk: object) -> dict[str, object]:
    from .account import _account

    return _account(sdk)


def _name(account: dict[str, object]) -> str:
    found = account.get("name") or account.get("email") or account.get("id")
    return str(found or "you")


def _code(exc: object) -> str:
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")
