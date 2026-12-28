"""Who image builds push as: the push account (``image-pusher``).

The process runs as the pipeline service account after
``ns.login(project=...)``, but that account's token never reaches a build
job. Builds push as the push account, ``image-pusher`` in every project.
``mint`` gives the one token a build pushes with, or refuses:

- After ``ns.login(project=...)``, or as a person: the push account's
  token, asked for as whoever signed in (``core.impersonation``), which
  needs the admin role on that account. No key is made.
- As a person who may not: their own token, only after
  ``ns.login(project=..., use_personal_token=True)``.
- A service account that nobody signed in to, such as a flow job's:
  always refused.
- The push account cannot be looked up: refused, never a fallback.

Tokens pass through here and are never logged or put in errors.
"""

from dataclasses import dataclass, field
from datetime import datetime

from ..errors import AccessError
from .impersonation import impersonate, token
from .session import PUSHER_ACCOUNT

_OPERATION = "build"
_SETUP = "docs/guides/project-setup.md"


@dataclass(frozen=True)
class Minted:
    """A push token, until when it works, and whose it is."""

    token: str = field(repr=False)
    expires: datetime | None
    who: str


@dataclass(frozen=True)
class Account:
    """A project's service account: its id, or ``None`` and why.
    ``known`` is ``False`` when the lookup failed."""

    id: str | None
    why: str = ""
    known: bool = True


def mint(profile: str | None, project: str) -> Minted:
    """The token a build in ``project`` pushes with. Raises
    ``AccessError`` when the build must not push."""
    from .session import push_sdk, settings

    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    if _never_pushes(account):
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


def describe(profile: str | None, project: str, check: bool = False) -> str:
    """Who a build would push as, for a dry run and ``whoami``. Mints
    nothing, so some refusals show only on the build; ``check`` (at the
    login) asks for a token once, to know them now."""
    from .session import push_sdk, settings

    current = settings()
    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    if _never_pushes(account):
        return f"nobody: a service account does not push ({name})"
    pusher = find_account(sdk, project, PUSHER_ACCOUNT)
    if not pusher.known:
        return f"nobody: could not look up {PUSHER_ACCOUNT} ({pusher.why})"
    why = pusher.why
    if pusher.id is not None:
        if not check or impersonate(sdk, pusher.id, token(sdk)[0]):
            other = ", or your own token" if current.use_personal_token else ""
            other = "" if check else other
            return f"service account {PUSHER_ACCOUNT} (through {name}){other}"
        why = f"you may not act as {PUSHER_ACCOUNT}"
    if current.use_personal_token:
        return f"{name} ({why}; personal token)"
    return f"nobody: {why}" + (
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


def _never_pushes(account: dict[str, object]) -> bool:
    """A service account that is in use without ``ns.login``: its own
    token never goes to a build. One that signed in (CI) only asks for the
    push account's."""
    from .session import settings

    return (
        account.get("kind") == "service_account"
        and settings().launcher is None
    )


def _personal_hint() -> str:
    """``use_personal_token`` as a way out, unless the process signed in
    as a service account."""
    from .session import settings

    if settings().identity is not None:
        return ""
    return ", or sign in with ns.login(project=..., use_personal_token=True)"


def find_account(sdk: object, project: str, name: str) -> Account:
    """The service account ``name`` of ``project``, looked up with
    ``sdk``."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.iam.v1 import (
        GetServiceAccountByNameRequest,
        ServiceAccountServiceClient,
    )

    try:
        found = (
            ServiceAccountServiceClient(sdk)  # type: ignore[arg-type]
            .get_by_name(
                GetServiceAccountByNameRequest(parent_id=project, name=name)
            )
            .wait()
        )
    except RequestError as exc:
        code = _code(exc)
        if code == "NOT_FOUND":
            return Account(None, f"no {name} service account in {project}")
        return Account(None, code or "error", known=False)
    return Account(str(found.metadata.id))


def _account_of(sdk: object) -> dict[str, object]:
    from .account import _account

    return _account(sdk)


def _name(account: dict[str, object]) -> str:
    found = account.get("name") or account.get("email") or account.get("id")
    return str(found or "you")


def _code(exc: object) -> str:
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")
