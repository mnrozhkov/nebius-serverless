"""Who image builds push as: a person, through ``image-pusher``.

The process may run as a service account (``ns.login(service_account=
...)``), but a build pushes as a person: you, or the person who signed
in as the service account (``session.push_sdk``). When the project has a
service account named ``image-pusher``, the person's token is exchanged
for its token (impersonation), so the build can touch only registries.
Tokens pass through here and are never logged or put in errors.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import AccessError

PUSHER_NAME = "image-pusher"
_OPERATION = "build"
_TOKEN_TIMEOUT = 30.0
_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
_SUBJECT_ID = "urn:nebius:params:oauth:token-type:subject_identifier"


def person(profile: str | None) -> str:
    """The name of the person a build pushes as. Refused when the push
    credentials are a service account's."""
    from .account import _account
    from .session import push_sdk

    account = _account(push_sdk(profile))
    name = account.get("name") or account.get("email") or account.get("id")
    if account.get("kind") == "service_account":
        raise AccessError(
            f"Images are not pushed as a service account ({name}).",
            operation=_OPERATION,
            recovery=(
                "Build as a person: call ns.login(service_account=...) from "
                "your own login, or build the image first with "
                "ns.Image(...).build() as you."
            ),
        )
    return str(name or "you")


def token(profile: str | None) -> tuple[str, datetime | None]:
    """The person's access token and when it expires."""
    from .session import push_sdk

    sdk: Any = push_sdk(profile)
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


def find_pusher(sdk: object, project: str) -> tuple[str | None, str]:
    """``image-pusher``'s id in ``project``, or ``None`` and why not."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.iam.v1 import (
        GetServiceAccountByNameRequest,
        ServiceAccountServiceClient,
    )

    request = GetServiceAccountByNameRequest(
        parent_id=project, name=PUSHER_NAME
    )
    try:
        found = (
            ServiceAccountServiceClient(sdk)  # type: ignore[arg-type]
            .get_by_name(request)
            .wait()
        )
    except RequestError as exc:
        status = getattr(exc, "status", None)
        code = getattr(getattr(status, "code", None), "name", None)
        if code == "NOT_FOUND":
            return None, f"no {PUSHER_NAME} service account"
        return None, f"cannot look up {PUSHER_NAME}"
    return str(found.metadata.id), ""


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


def problem(project: str) -> str | None:
    """Why a build in ``project`` would be refused now, or ``None``.
    Mints a token to find out, and keeps nothing."""
    from .session import get_sdk

    try:
        person(None)
        actor, _expires = token(None)
        sdk = get_sdk(None)
        pusher, _why = find_pusher(sdk, project)
        if pusher is not None and impersonate(sdk, pusher, actor) is None:
            return (
                f"you may not impersonate {PUSHER_NAME} (that needs the "
                "admin role on the project or tenant)."
            )
    except AccessError as exc:
        return str(exc.args[0])
    return None
