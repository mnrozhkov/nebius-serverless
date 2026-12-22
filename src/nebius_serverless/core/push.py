"""Who image builds push as: the ``image-pusher`` service account.

The process may run as a service account (``ns.login(service_account=
...)``), but its token never reaches a build job. ``mint`` gives the one
token a build pushes with, or refuses:

- The project has a service account named ``image-pusher``: its token,
  so the build can touch only registries. Made from its key in the
  SecretStash secret ``sa-key-image-pusher``, read with the push
  credentials (``session.push_sdk``: you, or after ``ns.login(
  service_account=...)`` the person who called it); else by
  impersonating it, which needs the admin role. Neither: refused.
- No ``image-pusher``: the person's own token. A service account is
  refused.
- ``image-pusher`` cannot be looked up: refused, never a fallback.

Tokens and keys pass through here and are never logged or put in errors.
"""

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import AccessError

PUSHER_NAME = "image-pusher"
KEY_SECRET = f"sa-key-{PUSHER_NAME}"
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
class Pusher:
    """The project's ``image-pusher``: its id, or ``None`` and why.
    ``known`` is ``False`` when the lookup failed."""

    id: str | None
    why: str = ""
    known: bool = True


def mint(profile: str | None, project: str) -> Minted:
    """The token a build in ``project`` pushes with. Raises
    ``AccessError`` when the build must not push."""
    from .session import push_sdk

    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    is_service = account.get("kind") == "service_account"
    pusher = find_pusher(sdk, project)
    if not pusher.known:
        raise AccessError(
            f"Could not look up {PUSHER_NAME} in {project} ({pusher.why}), "
            "so the build does not push.",
            operation=_OPERATION,
            project=project,
            recovery="Retry; or check the project and your rights there.",
        )
    if pusher.id is None:
        if is_service:
            raise AccessError(
                f"Images are not pushed as a service account ({name}), and "
                f"{project} has no {PUSHER_NAME}.",
                operation=_OPERATION,
                project=project,
                recovery=f"Set up {PUSHER_NAME} and {KEY_SECRET} ({_SETUP}).",
            )
        actor, expires = token(sdk)
        return Minted(actor, expires, f"{name} ({pusher.why})")
    from_key, why_key = key_token(sdk, project, pusher.id)
    if from_key is not None:
        value, expires = from_key
        who = f"service account {PUSHER_NAME} (key in {KEY_SECRET})"
        return Minted(value, expires, who)
    why_admin = "a service account may not impersonate it"
    if not is_service:
        actor, _expires = token(sdk)
        minted = impersonate(sdk, pusher.id, actor)
        if minted is not None:
            value, expires = minted
            who = f"service account {PUSHER_NAME} (through {name})"
            return Minted(value, expires, who)
        why_admin = "impersonating it needs the admin role"
    raise AccessError(
        f"{name} cannot push as {PUSHER_NAME}: {why_key}, and {why_admin}. "
        f"In this project images are pushed only as {PUSHER_NAME}.",
        operation=_OPERATION,
        project=project,
        recovery=(
            f"Ask for mysterybox.payload-viewer on {KEY_SECRET} ({_SETUP}), "
            "or build as an admin."
        ),
    )


def describe(profile: str | None, project: str) -> str:
    """Who a build would push as, for a dry run. Reads no key and mints
    nothing, so a refusal shows only on the build."""
    from .session import push_sdk

    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    pusher = find_pusher(sdk, project)
    if not pusher.known:
        return f"nobody: could not look up {PUSHER_NAME} ({pusher.why})"
    if pusher.id is not None:
        return (
            f"service account {PUSHER_NAME} (key in {KEY_SECRET}, or "
            f"through {name})"
        )
    if account.get("kind") == "service_account":
        return f"nobody: a service account does not push ({name})"
    return f"{name} ({pusher.why})"


def problem(project: str) -> str | None:
    """Why a build in ``project`` would be refused now, or ``None``.
    Mints a token to find out, and keeps nothing."""
    try:
        mint(None, project)
    except AccessError as exc:
        return str(exc.args[0])
    return None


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


def find_pusher(sdk: object, project: str) -> Pusher:
    """The project's ``image-pusher``, looked up with ``sdk``."""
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
        code = _code(exc)
        if code == "NOT_FOUND":
            return Pusher(None, f"no {PUSHER_NAME} service account")
        return Pusher(None, code or "error", known=False)
    return Pusher(str(found.metadata.id))


def key_token(
    sdk: object, project: str, pusher_id: str
) -> tuple[tuple[str, datetime | None] | None, str]:
    """A token of ``image-pusher`` made from its key in ``KEY_SECRET``,
    read with ``sdk``; or ``None`` and why not. The key must sign in as
    ``image-pusher`` itself. It is written to a private file for the SDK
    and removed at once."""
    text, why = _read_key(sdk, project)
    if text is None:
        return None, why
    try:
        owner = str(json.loads(text)["subject-credentials"]["sub"])
    except (ValueError, KeyError, TypeError):
        return None, f"{KEY_SECRET} does not hold a service-account key"
    if owner != pusher_id:
        return None, f"the key in {KEY_SECRET} is not {PUSHER_NAME}'s"
    from .sdk_transport import open_sdk

    folder = tempfile.mkdtemp(prefix="ns-pusher-")
    opened: Any = None
    try:
        path = os.path.join(folder, "key.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        opened = open_sdk(None, credentials_file=path)
        account = _account_of(opened)
        if account.get("id") != pusher_id:
            return None, f"the key in {KEY_SECRET} is not {PUSHER_NAME}'s"
        return token(opened), ""
    except AccessError:
        return None, f"the key in {KEY_SECRET} was rejected (expired?)"
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        _close(opened)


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


def _read_key(sdk: object, project: str) -> tuple[str | None, str]:
    """The text of ``KEY_SECRET``'s one entry, or ``None`` and why."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.mysterybox.v1 import (
        GetPayloadRequest,
        GetSecretByNameRequest,
        PayloadServiceClient,
        SecretServiceClient,
    )

    try:
        secret = (
            SecretServiceClient(sdk)  # type: ignore[arg-type]
            .get_by_name(
                GetSecretByNameRequest(parent_id=project, name=KEY_SECRET)
            )
            .wait()
        )
        found = (
            PayloadServiceClient(sdk)  # type: ignore[arg-type]
            .get(GetPayloadRequest(secret_id=str(secret.metadata.id)))
            .wait()
        )
    except RequestError as exc:
        if _code(exc) == "NOT_FOUND":
            return None, f"there is no {KEY_SECRET}"
        return None, f"you may not read {KEY_SECRET}"
    entries = list(found.data)
    if len(entries) != 1 or entries[0].which_field_in_oneof("payload") != (
        "string_value"
    ):
        return None, f"{KEY_SECRET} must hold one text entry, the key file"
    return str(entries[0].string_value), ""


def _account_of(sdk: object) -> dict[str, object]:
    from .account import _account

    return _account(sdk)


def _name(account: dict[str, object]) -> str:
    found = account.get("name") or account.get("email") or account.get("id")
    return str(found or "you")


def _code(exc: object) -> str:
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")


def _close(sdk: Any) -> None:
    closer = getattr(sdk, "sync_close", None)
    if callable(closer):
        from ..ui.loop import off_loop

        try:
            off_loop(closer)
        except Exception:  # closing must not hide the result
            pass
