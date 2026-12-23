"""Who image builds push as: the push account (``image-pusher``).

The process may run as a service account (``ns.login(service_account=
...)``), but its token never reaches a build job. Builds push as the push
account that ``ns.login(image_pusher=...)`` names, ``image-pusher`` by
default. ``mint`` gives the one token a build pushes with, or refuses:

- The project has the push account: its token, so the build can touch
  only registries. Made from its key in the SecretStash secret
  ``sa-key-<name>``, read with the push credentials
  (``session.push_sdk``: you, or after ``ns.login(service_account=...)``
  the person who called it); else by impersonating it, which needs the
  admin role. Neither: refused.
- No such account: refused, unless the person signed in with
  ``ns.login(use_personal_token=True)``; then the person's own token. A
  service account is always refused.
- It cannot be looked up: refused, never a fallback.

``check`` is what ``ns.login`` runs: the same, and also refused when a
name other than the default names no account.

Tokens and keys pass through here and are never logged or put in errors.
"""

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import AccessError
from .session import DEFAULT_PUSHER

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
    """The project's push account: its id, or ``None`` and why.
    ``known`` is ``False`` when the lookup failed."""

    id: str | None
    why: str = ""
    known: bool = True


def key_secret(account: str) -> str:
    """The secret that holds a service account's key: ``sa-key-<name>``,
    the name in lower case with other characters as ``-``. The one rule,
    for ``ns.login(service_account=...)`` and the push account alike."""
    return "sa-key-" + re.sub(r"[^a-z0-9]+", "-", account.lower()).strip("-")


def pusher_name() -> str | None:
    """The push account of this process; ``None`` when builds are off."""
    from .session import settings

    return settings().image_pusher


def mint(profile: str | None, project: str) -> Minted:
    """The token a build in ``project`` pushes with. Raises
    ``AccessError`` when the build must not push."""
    from .session import push_sdk

    pusher_as = _required_name()
    secret = key_secret(pusher_as)
    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    is_service = account.get("kind") == "service_account"
    pusher = find_pusher(sdk, project, pusher_as)
    if not pusher.known:
        raise AccessError(
            f"Could not look up {pusher_as} in {project} ({pusher.why}), so "
            "the build does not push.",
            operation=_OPERATION,
            project=project,
            recovery="Retry; or check the project and your rights there.",
        )
    if pusher.id is None:
        if is_service:
            raise AccessError(
                f"Images are not pushed as a service account ({name}), and "
                f"{project} has no {pusher_as}.",
                operation=_OPERATION,
                project=project,
                recovery=f"Set up {pusher_as} and {secret} ({_SETUP}).",
            )
        if not _personal():
            raise AccessError(
                f"{project} has no {pusher_as} to push images as, and your "
                "own token is not sent to a build job by default.",
                operation=_OPERATION,
                project=project,
                recovery=f"Set up {pusher_as} and {secret} ({_SETUP})"
                + _personal_hint()
                + ".",
            )
        actor, expires = token(sdk)
        return Minted(actor, expires, f"{name} ({pusher.why}; personal token)")
    from_key, why_key = key_token(sdk, project, pusher.id, pusher_as)
    if from_key is not None:
        value, expires = from_key
        who = f"service account {pusher_as} (key in {secret})"
        return Minted(value, expires, who)
    why_admin = "a service account may not impersonate it"
    if not is_service:
        actor, _expires = token(sdk)
        minted = impersonate(sdk, pusher.id, actor)
        if minted is not None:
            value, expires = minted
            who = f"service account {pusher_as} (through {name})"
            return Minted(value, expires, who)
        why_admin = "impersonating it needs the admin role"
    raise AccessError(
        f"{name} cannot push as {pusher_as}: {why_key}, and {why_admin}. "
        f"In this project images are pushed only as {pusher_as}.",
        operation=_OPERATION,
        project=project,
        recovery=(
            f"Ask for secretstash.payload-viewer on {secret} ({_SETUP}), or "
            "build as an admin."
        ),
    )


def check(project: str) -> str:
    """Who builds in ``project`` will push as, for ``ns.login``; raises
    ``AccessError`` when they would be refused although the push account
    is set up, or when a name other than the default names no account.
    Mints a token to find out, and keeps nothing."""
    from .session import push_sdk

    pusher_as = pusher_name()
    if pusher_as is None:
        return "nobody: image builds are off (image_pusher=None)"
    pusher = find_pusher(push_sdk(None), project, pusher_as)
    if pusher.known and pusher.id is None:
        if pusher_as != DEFAULT_PUSHER:
            raise AccessError(
                f"There is no service account {pusher_as} in {project} to "
                "push images as.",
                operation="login",
                project=project,
                recovery=(
                    "Check image_pusher=, or pass image_pusher=None for a "
                    "process that builds no images."
                ),
            )
        return describe(None, project)
    return mint(None, project).who


def describe(profile: str | None, project: str) -> str:
    """Who a build would push as, for a dry run. Reads no key and mints
    nothing, so a refusal shows only on the build."""
    from .session import push_sdk

    pusher_as = pusher_name()
    if pusher_as is None:
        return "nobody: image builds are off (image_pusher=None)"
    sdk = push_sdk(profile)
    account = _account_of(sdk)
    name = _name(account)
    pusher = find_pusher(sdk, project, pusher_as)
    if not pusher.known:
        return f"nobody: could not look up {pusher_as} ({pusher.why})"
    if pusher.id is not None:
        return (
            f"service account {pusher_as} (key in {key_secret(pusher_as)}, "
            f"or through {name})"
        )
    if account.get("kind") == "service_account":
        return f"nobody: a service account does not push ({name})"
    if not _personal():
        return f"nobody: {pusher.why}" + (
            " (ns.login(use_personal_token=True) pushes with your own token)"
            if _personal_hint()
            else ""
        )
    return f"{name} ({pusher.why}; personal token)"


def _personal_hint() -> str:
    """``use_personal_token`` as a way out, unless the process signed in
    as a service account, where ``ns.login`` refuses it."""
    from .session import settings

    if settings().key_version:
        return ""
    return ", or sign in with ns.login(use_personal_token=True)"


def _personal() -> bool:
    from .session import settings

    return settings().use_personal_token


def _required_name() -> str:
    pusher_as = pusher_name()
    if pusher_as is None:
        raise AccessError(
            "Image builds are off in this process "
            "(ns.login(image_pusher=None)).",
            operation=_OPERATION,
            recovery="Sign in with image_pusher= naming the push account.",
        )
    return pusher_as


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


def find_pusher(sdk: object, project: str, pusher_as: str) -> Pusher:
    """The project's push account ``pusher_as``, looked up with ``sdk``."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.iam.v1 import (
        GetServiceAccountByNameRequest,
        ServiceAccountServiceClient,
    )

    request = GetServiceAccountByNameRequest(parent_id=project, name=pusher_as)
    try:
        found = (
            ServiceAccountServiceClient(sdk)  # type: ignore[arg-type]
            .get_by_name(request)
            .wait()
        )
    except RequestError as exc:
        code = _code(exc)
        if code == "NOT_FOUND":
            return Pusher(None, f"no {pusher_as} service account")
        return Pusher(None, code or "error", known=False)
    return Pusher(str(found.metadata.id))


def key_token(
    sdk: object, project: str, pusher_id: str, pusher_as: str
) -> tuple[tuple[str, datetime | None] | None, str]:
    """A token of the push account made from its key in
    ``sa-key-<name>``, read with ``sdk``; or ``None`` and why not. The key
    must sign in as that account itself. It is written to a private file
    for the SDK and removed at once."""
    secret = key_secret(pusher_as)
    text, why = _read_key(sdk, project, secret)
    if text is None:
        return None, why
    try:
        owner = str(json.loads(text)["subject-credentials"]["sub"])
    except (ValueError, KeyError, TypeError):
        return None, f"{secret} does not hold a service-account key"
    if owner != pusher_id:
        return None, f"the key in {secret} is not {pusher_as}'s"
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
            return None, f"the key in {secret} is not {pusher_as}'s"
        return token(opened), ""
    except AccessError:
        return None, f"the key in {secret} was rejected (expired?)"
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


def _read_key(
    sdk: object, project: str, secret: str
) -> tuple[str | None, str]:
    """The text of ``secret``'s one entry, or ``None`` and why."""
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.mysterybox.v1 import (
        GetPayloadRequest,
        GetSecretByNameRequest,
        PayloadServiceClient,
        SecretServiceClient,
    )

    try:
        record = (
            SecretServiceClient(sdk)  # type: ignore[arg-type]
            .get_by_name(
                GetSecretByNameRequest(parent_id=project, name=secret)
            )
            .wait()
        )
        found = (
            PayloadServiceClient(sdk)  # type: ignore[arg-type]
            .get(GetPayloadRequest(secret_id=str(record.metadata.id)))
            .wait()
        )
    except RequestError as exc:
        if _code(exc) == "NOT_FOUND":
            return None, f"there is no {secret}"
        return None, f"you may not read {secret}"
    entries = list(found.data)
    if len(entries) != 1 or entries[0].which_field_in_oneof("payload") != (
        "string_value"
    ):
        return None, f"{secret} must hold one text entry, the key file"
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
