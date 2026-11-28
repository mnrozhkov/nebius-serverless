"""Object Storage buckets, looked up by name. Nothing is created here.

Jobs and endpoints mount a bucket written as ``s3://<name>``. Nebius
takes the bucket's id as the mount source, so the name is looked up in
the project when the request is sent (``create()`` and
``dry_run(server=True)``). Task buckets are found the same way.
"""

from dataclasses import dataclass
from typing import Any

from ..errors import AccessError, TransportError

# What looking a bucket up by name needs, for error messages.
LOOKUP_RIGHT = (
    "Looking a bucket up by name needs the right to view Object Storage "
    "buckets in the project. Run ns.whoami() to see the account in use."
)


@dataclass(frozen=True)
class FoundBucket:
    """A bucket that exists: its id, S3 endpoint and region."""

    id: str
    endpoint: str
    region: str


def find_bucket(
    name: str, *, project: str, profile: str | None
) -> FoundBucket | None:
    """The bucket ``name`` in ``project``, or ``None`` when there is none.

    A refused lookup raises ``AccessError`` naming the bucket. Any other
    failure raises ``TransportError``.
    """
    from nebius.aio.service_error import RequestError
    from nebius.api.nebius.storage.v1 import (
        BucketServiceClient,
        GetBucketByNameRequest,
    )

    from .session import get_sdk

    sdk: Any = get_sdk(profile)
    client = BucketServiceClient(sdk)
    lookup = GetBucketByNameRequest(parent_id=project, name=name)
    try:
        record = client.get_by_name(lookup).wait()
    except RequestError as exc:
        code = status_code(exc)
        if code == "NOT_FOUND":
            return None
        if code in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
            raise AccessError(
                f"Not allowed to look up the bucket {name} in project "
                f"{project}.",
                operation="bucket",
                project=project,
                recovery=LOOKUP_RIGHT,
                status_code=code,
            ) from None
        raise TransportError(
            f"Could not look up the bucket {name} ({code or 'unknown'}).",
            operation="bucket",
            project=project,
            recovery="Try again.",
            status_code=code or None,
        ) from None
    return FoundBucket(
        id=str(record.metadata.id),
        endpoint=f"https://{record.status.domain_name}",
        region=str(record.status.region),
    )


def missing_bucket(name: str, project: str) -> AccessError:
    """The error for a volume whose bucket was not found."""
    return AccessError(
        f"The bucket {name} was not found in project {project}, so it "
        "cannot be mounted. Nothing was created.",
        operation="create",
        project=project,
        recovery=(
            "Check the bucket's name in volumes=, and that it is in this "
            f"project. {LOOKUP_RIGHT}"
        ),
        status_code="NOT_FOUND",
    )


def status_code(exc: object) -> str:
    """The gRPC status name of an SDK error, such as ``NOT_FOUND``."""
    status = getattr(exc, "status", None)
    return str(getattr(getattr(status, "code", None), "name", "") or "")
