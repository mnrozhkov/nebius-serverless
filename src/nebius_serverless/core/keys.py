"""Temporary service-account keys, for ``ns.login(pipeline_key_expiry=)``.

Without that argument a login makes no key (``core.impersonation``). A key
is for a flow job that runs longer than the person's own Nebius login lasts,
at most 12 hours.

A key is an RSA pair made on this machine: the public half goes to
Nebius IAM with an expiry, the private half stays with this process (and
the flow job it is handed to). Nothing is kept in SecretStash. Making a
key for an account needs the admin role on the project the account is in.

The expiry is the key's. An access token made from it lives its own 12
hours, also past the key's end: IAM takes no shorter lifetime.

Handing a key to the flow job is a temporary solution. The right way is a
flow job that renews its own token, from
http://metadata.nebius.internal/v1/iam/sa/token, with no key at all. That
address does not work right in jobs yet; when it does, drop the key.

Keys pass through here and are never logged or put in errors.
"""

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..errors import AccessError

_OP = "login"
_DESCRIPTION = "Temporary key made by nebius_serverless ns.login"
_TOKEN_TIMEOUT = 30.0
# IAM accepts a new key a moment after it is made.
_ACCEPTED_WITHIN = 30.0


@dataclass(frozen=True)
class NewKey:
    """A key just made: its id, its key file's text, and its end."""

    id: str
    text: str = field(repr=False)
    expires: datetime


def make_key(
    sdk: object, project: str, account_id: str, name: str, lasts: timedelta
) -> NewKey:
    """A new key of the service account ``account_id`` that ends after
    ``lasts``, made with ``sdk``, an admin's."""
    # The Nebius SDK depends on cryptography: it signs with these keys.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.common.v1 import ResourceMetadata
    from nebius.api.nebius.iam.v1 import (
        Account,
        AuthPublicKeyServiceClient,
        AuthPublicKeySpec,
        CreateAuthPublicKeyRequest,
    )

    pair = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    public = pair.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private = pair.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    expires = datetime.now(timezone.utc) + lasts
    owner = Account(service_account=Account.ServiceAccount(id=account_id))
    request = CreateAuthPublicKeyRequest(
        metadata=ResourceMetadata(parent_id=project),
        spec=AuthPublicKeySpec(
            account=owner,
            data=public.decode(),
            expires_at=expires,
            description=_DESCRIPTION,
        ),
    )
    try:
        operation: Any = (
            AuthPublicKeyServiceClient(sdk)  # type: ignore[arg-type]
            .create(request)
            .wait()
        )
        operation.sync_wait()
    except RequestError as exc:
        code = _code(exc)
        if code == "PERMISSION_DENIED":
            raise AccessError(
                f"You may not make a key for {name}: that needs the admin "
                f"role on the project it is in ({project}).",
                operation=_OP,
                project=project,
                recovery=(
                    "Leave pipeline_key_expiry out: a flow that ends before "
                    "your Nebius login does needs no key. Or ask an admin of "
                    "the project to start the longer flow."
                ),
            ) from None
        raise AccessError(
            f"Could not make a key for {name} ({code or 'error'}).",
            operation=_OP,
            project=project,
            recovery="Retry; or check the project and your rights there.",
        ) from None
    kid = str(operation.resource_id)
    text = json.dumps(
        {
            "subject-credentials": {
                "type": "JWT",
                "alg": "RS256",
                "private-key": private.decode(),
                "kid": kid,
                "iss": account_id,
                "sub": account_id,
            },
            # Ours: a flow job may not look its own key up.
            "expires-at": expires.isoformat(),
        }
    )
    return NewKey(kid, text, expires)


def delete_key(sdk: object, kid: str) -> None:
    """Delete a key that a failed login made. Best effort: never raises,
    since the key ends by itself."""
    from nebius.api.nebius.iam.v1 import (
        AuthPublicKeyServiceClient,
        DeleteAuthPublicKeyRequest,
    )

    try:
        operation: Any = (
            AuthPublicKeyServiceClient(sdk)  # type: ignore[arg-type]
            .delete(DeleteAuthPublicKeyRequest(id=kid))
            .wait()
        )
        operation.sync_wait()
    except Exception:
        pass


def key_token(path: Path, wait: bool = False) -> tuple[str, datetime | None]:
    """An access token made from the key file ``path``, and its end.
    ``wait``: the key is new, so try until IAM accepts it."""
    from .sdk_transport import open_sdk

    deadline = time.monotonic() + (_ACCEPTED_WITHIN if wait else 0)
    while True:
        sdk: Any = open_sdk(None, credentials_file=path)
        try:
            with _quiet():
                found = sdk.get_token_sync(timeout=_TOKEN_TIMEOUT)
            if found.token:
                return str(found.token), found.expiration
        except Exception:
            pass  # not accepted (yet)
        finally:
            _close(sdk)
        if time.monotonic() >= deadline:
            raise AccessError(
                "Nebius does not accept the temporary key.",
                operation=_OP,
                recovery="Sign in again: ns.login(...).",
            )
        time.sleep(1)


@contextmanager
def _quiet() -> Iterator[None]:
    """The SDK logs a traceback for each try with a key that IAM does not
    know yet."""
    logger = logging.getLogger("nebius")
    level = logger.level
    logger.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        logger.setLevel(level)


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
