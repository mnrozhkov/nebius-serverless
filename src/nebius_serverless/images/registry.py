"""Container Registry and IAM calls for ``Image.build``.

Imported on the call that needs it. ``Image()`` does not import this
module. Tokens pass through here and are never logged or put in errors.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import (
    AccessError,
    TransportError,
    ValidationError,
    exposed_request_id,
    exposed_trace_id,
)

REGISTRY_NAME = "generated-images"
PUSHER_NAME = "image-pusher"
_TOKEN_TIMEOUT = 30.0
_OPERATION = "build"
_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
_SUBJECT_ID = "urn:nebius:params:oauth:token-type:subject_identifier"

_lock = threading.Lock()
_registries: dict[tuple[int, str, str], "Registry"] = {}


@dataclass(frozen=True)
class Registry:
    """A Container Registry: its id and the host images are pushed to."""

    id: str
    host: str

    @property
    def path(self) -> str:
        """``<host>/<id without registry->``, the prefix of every image."""
        return f"{self.host}/{self.id.removeprefix('registry-')}"


@dataclass(frozen=True)
class PushLogin:
    """Who a build pushes as, until when, and kaniko's ``config.json``."""

    who: str
    expires: datetime | None
    config: bytes = field(repr=False)


class SdkImageBackend:
    """Registry lookup and create, and the push login, via the SDK."""

    def __init__(self, profile: str | None) -> None:
        self._profile = profile

    def find_registry(self, project: str) -> Registry | None:
        """The project's ``generated-images`` registry, or ``None``."""
        key = (os.getpid(), self._profile or "", project)
        with _lock:
            found = _registries.get(key)
        if found is not None:
            return found
        found = self._get_by_name(project)
        if found is not None:
            with _lock:
                _registries[key] = found
        return found

    def ensure_registry(self, project: str) -> tuple[Registry, bool]:
        """Find the registry or create it. ``True`` when it was created."""
        found = self.find_registry(project)
        if found is not None:
            return found, False
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.common.v1 import ResourceMetadata
        from nebius.api.nebius.registry.v1 import (
            CreateRegistryRequest,
            RegistrySpec,
        )

        request = CreateRegistryRequest(
            metadata=ResourceMetadata(parent_id=project, name=REGISTRY_NAME),
            spec=RegistrySpec(
                description="Images built by nebius_serverless Image.build"
            ),
        )
        try:
            operation = self._registries().create(request).wait()
            _finish(operation, f"create registry {REGISTRY_NAME}", project)
        except RequestError as exc:
            # Another build created it first: use that one.
            if _code_of(exc) != "ALREADY_EXISTS":
                _raise(exc, f"create registry {REGISTRY_NAME}", project)
        found = self.find_registry(project)
        if found is None:
            raise TransportError(
                f"Registry {REGISTRY_NAME} was created but cannot be read.",
                operation=_OPERATION,
                project=project,
            )
        return found, True

    def has_image(self, registry: Registry, name: str, tag: str) -> bool:
        """Whether ``name:tag`` is an active image in ``registry``."""
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.registry.v1 import (
            ArtifactServiceClient,
            ListArtifactsRequest,
        )

        repository = f"{registry.id.removeprefix('registry-')}/{name}"
        client = ArtifactServiceClient(self._sdk())
        page = ""
        while True:
            try:
                response = client.list(
                    ListArtifactsRequest(
                        parent_id=registry.id, page_size=100, page_token=page
                    )
                ).wait()
            except RequestError as exc:
                _raise(exc, f"list images in {REGISTRY_NAME}", registry.id)
            for item in response.items:
                if (
                    item.name == repository
                    and tag in item.tags
                    and item.status.name == "ACTIVE"
                ):
                    return True
            page = str(response.next_page_token or "")
            if not page:
                return False

    def push_login(self, project: str, host: str) -> PushLogin:
        """A kaniko registry login for one build.

        The token is ``image-pusher``'s, minted from the credentials in
        use when the project has that service account and they may
        impersonate it, so the build can touch only registries. Otherwise
        it is the caller's own token. Either lasts as long as the
        caller's token does.
        """
        token, expires = self._token()
        pusher, why = self._pusher(project)
        who = "the account in use"
        if pusher is not None:
            minted = self._impersonate(pusher, token)
            if minted is None:
                why = f"cannot impersonate {PUSHER_NAME}"
            else:
                token, expires = minted
                who, why = f"service account {PUSHER_NAME}", ""
        return PushLogin(
            who=f"{who} ({why})" if why else who,
            expires=expires,
            config=_docker_config(host, token),
        )

    def push_as(self, project: str) -> str:
        """Who a build would push as, for a dry run. Mints nothing, so
        a refused impersonation shows only on the build."""
        pusher, why = self._pusher(project)
        if pusher is not None:
            return f"service account {PUSHER_NAME}"
        return f"the account in use ({why})"

    def _pusher(self, project: str) -> tuple[str | None, str]:
        """``image-pusher``'s id, or ``None`` and why not."""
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
                ServiceAccountServiceClient(self._sdk())
                .get_by_name(request)
                .wait()
            )
        except RequestError as exc:
            if _code_of(exc) == "NOT_FOUND":
                return None, f"no {PUSHER_NAME} service account"
            return None, f"cannot look up {PUSHER_NAME}"
        return str(found.metadata.id), ""

    def _impersonate(
        self, service_account: str, actor: str
    ) -> tuple[str, datetime | None] | None:
        """Exchange ``actor`` for the service account's token, or
        ``None`` when IAM refuses (only admins may impersonate)."""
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
                TokenExchangeServiceClient(self._sdk())
                .exchange(request, auth_options={OPTION_TYPE: Types.DISABLE})
                .wait()
            )
        except RequestError:
            return None
        token = str(response.access_token or "")
        if not token:
            return None
        seconds = int(response.expires_in or 0)
        expires = _now() + timedelta(seconds=seconds) if seconds else None
        return token, expires

    def _get_by_name(self, project: str) -> Registry | None:
        from nebius.aio.service_error import RequestError
        from nebius.api.nebius.common.v1 import GetByNameRequest

        try:
            registry = (
                self._registries()
                .get_by_name(
                    GetByNameRequest(parent_id=project, name=REGISTRY_NAME)
                )
                .wait()
            )
        except RequestError as exc:
            if _code_of(exc) == "NOT_FOUND":
                return None
            _raise(exc, f"look up registry {REGISTRY_NAME}", project)
        registry_id = str(registry.metadata.id)
        host = str(getattr(registry.status, "registry_fqdn", "") or "")
        if not registry_id or not host:
            raise TransportError(
                f"Registry {REGISTRY_NAME} has no id or host yet.",
                operation=_OPERATION,
                project=project,
                recovery="Retry in a minute.",
            )
        return Registry(id=registry_id, host=host)

    def _token(self) -> tuple[str, datetime | None]:
        sdk = self._sdk()
        try:
            token = sdk.get_token_sync(  # type: ignore[attr-defined]
                timeout=_TOKEN_TIMEOUT
            )
            value = token.token
        except Exception:
            raise AccessError(
                "Could not get an access token to push the image.",
                operation=_OPERATION,
            ) from None
        if not isinstance(value, str) or value == "":
            raise AccessError(
                "The credentials in use give no access token, so the "
                "build cannot push.",
                operation=_OPERATION,
            )
        expires = getattr(token, "expiration", None)
        return value, expires if isinstance(expires, datetime) else None

    def _sdk(self) -> Any:
        from ..core.session import get_sdk

        return get_sdk(self._profile)

    def _registries(self) -> Any:
        from nebius.api.nebius.registry.v1 import RegistryServiceClient

        return RegistryServiceClient(self._sdk())


def open_backend(profile: str | None) -> SdkImageBackend:
    """The SDK backend, or a clear error when the SDK is missing."""
    try:
        import nebius.api.nebius.registry.v1  # noqa: F401
    except ImportError:
        raise ValidationError(
            "The Nebius SDK is required to build an image.",
            operation=_OPERATION,
        ) from None
    return SdkImageBackend(profile)


def forget_registries() -> None:
    """Drop cached registry lookups (tests, or after a manual delete)."""
    with _lock:
        _registries.clear()


def _docker_config(host: str, token: str) -> bytes:
    """kaniko's registry login, one entry per line: the transport hides
    any line of an injected file that a server echoes in an error."""
    login = {"username": "iam", "password": token}
    return json.dumps({"auths": {host: login}}, indent=2).encode()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _finish(operation: object, what: str, project: str) -> None:
    """Wait for a create operation; raise when it did not succeed."""
    operation.sync_wait()  # type: ignore[attr-defined]
    successful = getattr(operation, "successful", None)
    if callable(successful) and not successful():
        raise TransportError(
            f"Could not {what}.",
            operation=_OPERATION,
            project=project,
        )


def _code_of(exc: object) -> str:
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")


def _raise(exc: object, what: str, project: str) -> None:
    code = _code_of(exc) or None
    request_id = exposed_request_id(exc)
    trace_id = exposed_trace_id(exc)
    if code in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
        raise AccessError(
            f"Not allowed to {what} in project {project}.",
            operation=_OPERATION,
            project=project,
            recovery=(
                "Image.build needs rights to manage Container Registry in "
                "this project. Run ns.whoami() to see the account in use."
            ),
            request_id=request_id,
            trace_id=trace_id,
            status_code=code,
        ) from None
    raise TransportError(
        f"Could not {what} ({code or 'unknown'}).",
        operation=_OPERATION,
        project=project,
        recovery="Retry the build.",
        request_id=request_id,
        trace_id=trace_id,
        status_code=code,
    ) from None
