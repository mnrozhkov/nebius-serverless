"""The SecretStash (formerly MysteryBox) calls that ``ns.Secret`` needs.

One class, ``SdkStash``, so tests can put a fake in its place through
``stash(profile)``. No method logs or returns a value in an error.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..errors import AccessError, TransportError, ValidationError

_OP = "Secret"


@dataclass(frozen=True)
class Entry:
    """One payload entry: a key and a text or binary value."""

    key: str
    value: str | bytes

    def __repr__(self) -> str:
        return f"Entry({self.key!r}, <hidden>)"


class Stash(Protocol):
    """What ``ns.Secret`` does in SecretStash."""

    def find(self, project: str, name: str) -> tuple[str, str] | None:
        """The secret id and primary version id of ``name``, or None."""
        ...

    def create(
        self,
        project: str,
        name: str,
        description: str,
        entries: Sequence[Entry],
    ) -> tuple[str, str]:
        """Create ``name`` with ``entries`` as its first, primary
        version. Returns the secret id and the version id."""
        ...

    def add_version(self, secret_id: str, entries: Sequence[Entry]) -> str:
        """Add a version with ``entries`` and make it primary."""
        ...

    def payload(
        self, secret_id: str, version_id: str | None
    ) -> tuple[str, list[Entry]]:
        """A version's id and entries; the primary one without an id."""
        ...

    def secret_of(self, version_id: str) -> str:
        """The id of the secret that a version belongs to."""
        ...


def stash(profile: str | None) -> Stash:
    """The SecretStash of the account in use."""
    return SdkStash(profile)


def _code(exc: object) -> str:
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")


class SdkStash:
    """SecretStash through the Nebius SDK (still the ``mysterybox``
    module in the SDK)."""

    def __init__(self, profile: str | None) -> None:
        from ..core.session import get_sdk

        self._sdk: Any = get_sdk(profile)

    def find(self, project: str, name: str) -> tuple[str, str] | None:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.mysterybox.v1 import (
            GetSecretByNameRequest,
            SecretServiceClient,
        )

        request = GetSecretByNameRequest(parent_id=project, name=name)
        try:
            secret = SecretServiceClient(self._sdk).get_by_name(request).wait()
        except RequestError as exc:
            if _code(exc) == "NOT_FOUND":
                return None
            _raise(exc, f"find the secret {name}", project)
        return (
            str(secret.metadata.id),
            str(secret.spec.primary_version_id or ""),
        )

    def create(
        self,
        project: str,
        name: str,
        description: str,
        entries: Sequence[Entry],
    ) -> tuple[str, str]:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.common.v1 import ResourceMetadata
        from nebius.api.nebius.mysterybox.v1 import (
            CreateSecretRequest,
            GetSecretRequest,
            SecretServiceClient,
            SecretSpec,
            SecretVersionSpec,
        )

        client = SecretServiceClient(self._sdk)
        try:
            operation = client.create(
                CreateSecretRequest(
                    metadata=ResourceMetadata(parent_id=project, name=name),
                    spec=SecretSpec(
                        description=description,
                        secret_version=SecretVersionSpec(
                            payload=_payload(entries)
                        ),
                    ),
                )
            ).wait()
            operation.sync_wait()
            secret = client.get(
                GetSecretRequest(id=operation.resource_id)
            ).wait()
        except RequestError as exc:
            _raise(exc, f"create the secret {name}", project)
        version = str(secret.spec.primary_version_id or "")
        if not version:
            raise TransportError(
                f"The new secret {name} has no version.", operation=_OP
            )
        return str(secret.metadata.id), version

    def add_version(self, secret_id: str, entries: Sequence[Entry]) -> str:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.common.v1 import ResourceMetadata
        from nebius.api.nebius.mysterybox.v1 import (
            CreateSecretVersionRequest,
            SecretVersionServiceClient,
            SecretVersionSpec,
        )

        try:
            operation = (
                SecretVersionServiceClient(self._sdk)
                .create(
                    CreateSecretVersionRequest(
                        metadata=ResourceMetadata(parent_id=secret_id),
                        spec=SecretVersionSpec(
                            payload=_payload(entries), set_primary=True
                        ),
                    )
                )
                .wait()
            )
            operation.sync_wait()
        except RequestError as exc:
            _raise(exc, f"add a version to the secret {secret_id}", None)
        version = str(getattr(operation, "resource_id", "") or "")
        if not version:
            raise TransportError(
                f"The new version of {secret_id} has no id.", operation=_OP
            )
        return version

    def payload(
        self, secret_id: str, version_id: str | None
    ) -> tuple[str, list[Entry]]:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.mysterybox.v1 import (
            GetPayloadRequest,
            PayloadServiceClient,
        )

        request = GetPayloadRequest(
            secret_id=secret_id, version_id=version_id or ""
        )
        try:
            found = PayloadServiceClient(self._sdk).get(request).wait()
        except RequestError as exc:
            _raise(exc, f"read the secret {secret_id}", None)
        entries = []
        for item in found.data:
            kind = item.which_field_in_oneof("payload")
            value = (
                item.binary_value
                if kind == "binary_value"
                else item.string_value
            )
            entries.append(
                Entry(str(item.key), value if value is not None else "")
            )
        return str(found.version_id or version_id or ""), entries

    def secret_of(self, version_id: str) -> str:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.mysterybox.v1 import (
            GetSecretVersionRequest,
            SecretVersionServiceClient,
        )

        try:
            version = (
                SecretVersionServiceClient(self._sdk)
                .get(GetSecretVersionRequest(id=version_id))
                .wait()
            )
        except RequestError as exc:
            _raise(exc, f"find the secret version {version_id}", None)
        return str(version.metadata.parent_id)


def _payload(entries: Sequence[Entry]) -> list[Any]:
    from nebius.api.nebius.mysterybox.v1 import Payload

    return [
        Payload(key=item.key, binary_value=item.value)
        if isinstance(item.value, bytes)
        else Payload(key=item.key, string_value=item.value)
        for item in entries
    ]


def _raise(exc: object, action: str, project: str | None) -> Any:
    code = _code(exc) or None
    if code == "NOT_FOUND":
        raise ValidationError(
            f"Could not {action}: not found.",
            operation=_OP,
            project=project,
            status_code=code,
        ) from None
    if code in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
        raise AccessError(
            f"Not allowed to {action}.",
            operation=_OP,
            project=project,
            recovery=(
                "Storing a secret needs the SecretStash editor role on the "
                "project; reading one, or giving it to a job, the "
                "payload-viewer role (mysterybox.* in the current SDK, "
                "secretstash.* after the rename). Run ns.whoami() to see "
                "the account in use."
            ),
            status_code=code,
        ) from None
    raise TransportError(
        f"Could not {action} ({code or 'unknown'}).",
        operation=_OP,
        project=project,
        recovery="Try again.",
        status_code=code,
    ) from None
