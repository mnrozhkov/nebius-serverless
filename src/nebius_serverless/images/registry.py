"""Container Registry and IAM calls for ``Image.build``.

Imported on the call that needs it. ``Image()`` does not import this
module. Tokens pass through here and are never logged or put in errors.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..core import push
from ..core.push import PUSHER_NAME
from ..errors import (
    AccessError,
    TransportError,
    ValidationError,
    exposed_request_id,
    exposed_trace_id,
)

REGISTRY_NAME = "generated-images"
_OPERATION = "build"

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

        The build pushes as a person: you, or after
        ``ns.login(service_account=...)`` the person who called it (its
        launcher), never a service account. When the project has an
        ``image-pusher`` service account, the token is its own, minted
        by impersonation, so the build can touch only registries; when
        that is refused, so is the build. Without ``image-pusher`` the
        token is the person's own. Either lasts at most as long as the
        person's token does.
        """
        person = self._person()
        token, expires = self._token()
        pusher, why = self._pusher(project)
        if pusher is None:
            return PushLogin(
                who=f"{person} ({why})",
                expires=expires,
                config=_docker_config(host, token),
            )
        minted = self._impersonate(pusher, token)
        if minted is None:
            raise AccessError(
                f"{person} may not impersonate {PUSHER_NAME}, and in this "
                f"project images are pushed only as {PUSHER_NAME}.",
                operation=_OPERATION,
                project=project,
                recovery=(
                    "Build the image as someone with the admin role on the "
                    "project or tenant, who may impersonate it: run this "
                    "as them, or ns.Image(...).build() once."
                ),
            )
        token, expires = minted
        return PushLogin(
            who=f"service account {PUSHER_NAME} (through {person})",
            expires=expires,
            config=_docker_config(host, token),
        )

    def push_as(self, project: str) -> str:
        """Who a build would push as, for a dry run. Mints nothing, so
        a refused impersonation shows only on the build."""
        try:
            person = self._person()
        except AccessError as exc:
            return f"nobody: {str(exc.args[0])}"
        pusher, why = self._pusher(project)
        if pusher is not None:
            return f"service account {PUSHER_NAME} (through {person})"
        return f"{person} ({why})"

    def _person(self) -> str:
        return push.person(self._profile)

    def _pusher(self, project: str) -> tuple[str | None, str]:
        return push.find_pusher(self._sdk(), project)

    def _impersonate(
        self, service_account: str, actor: str
    ) -> tuple[str, datetime | None] | None:
        return push.impersonate(self._sdk(), service_account, actor)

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
        return push.token(self._profile)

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
