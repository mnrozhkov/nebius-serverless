"""Tokens of a service account, asked for as the person who signed in.

Nebius IAM gives an admin of a service account an access token of that
account (impersonation), so no key is made. The token ends when the
person's own token does, at most 12 hours after they signed in.

Tokens pass through here and are never logged or put in errors.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import AccessError

_OPERATION = "login"
_TOKEN_TIMEOUT = 30.0
_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
_SUBJECT_ID = "urn:nebius:params:oauth:token-type:subject_identifier"


def token_as(account_id: str) -> tuple[str, datetime | None]:
    """A new access token of the service account ``account_id``, asked for
    as the person who signed in, and when it expires."""
    from .session import push_sdk

    you = push_sdk()
    actor, _ = token(you)
    found = impersonate(you, account_id, actor)
    if found is None:
        raise AccessError(
            f"You may not act as the service account {account_id}.",
            operation=_OPERATION,
            recovery=(
                "Ask to be added to the group ns-pipeline-users "
                "(examples/setup/new_project.sh), or work as yourself: "
                "ns.login(project=..., use_personal_token=True)."
            ),
        )
    return found


def token(sdk: Any) -> tuple[str, datetime | None]:
    """The access token of ``sdk``'s account, and when it expires."""
    try:
        found = sdk.get_token_sync(timeout=_TOKEN_TIMEOUT)
        value = found.token
    except Exception:
        raise AccessError(
            "Could not get an access token of the account in use.",
            operation=_OPERATION,
            recovery="Sign in again: ns.login(...).",
        ) from None
    if not isinstance(value, str) or value == "":
        raise AccessError(
            "The credentials in use give no access token.",
            operation=_OPERATION,
            recovery="Sign in again: ns.login(...).",
        )
    expires = getattr(found, "expiration", None)
    return value, expires if isinstance(expires, datetime) else None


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
