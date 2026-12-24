"""The task bucket over S3 from this machine: the identity's access token
as a bearer token, no Object Storage access key."""

import io
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Any

import pytest

import nebius_serverless as ns
from nebius_serverless.tasks import storage
from nebius_serverless.tasks.storage import Bucket

BUCKET = Bucket(
    id="storagebucket-1",
    name="ns-workspace-1",
    endpoint="https://storage.test",
    region="eu-north1",
)


class _Sdk:
    def __init__(self, token: str) -> None:
        self.token = token

    def get_token_sync(self, timeout: float) -> Any:
        return SimpleNamespace(token=self.token)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[urllib.request.Request]:
    requests: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        requests.append(request)
        if request.full_url.endswith("/missing"):
            raise urllib.error.HTTPError(
                request.full_url,
                404,
                "Not Found",
                {},
                None,  # type: ignore[arg-type]
            )
        if request.full_url.endswith("/denied"):
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "Forbidden",
                {},
                None,  # type: ignore[arg-type]
            )
        return io.BytesIO(b"data")

    monkeypatch.setattr(storage.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        "nebius_serverless.core.session.get_sdk",
        lambda profile: _Sdk(f"token-of-{profile or 'default'}"),
    )
    # A key on this machine is ignored.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_IGNORED")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ignored")
    return requests


def test_objects_are_read_and_written_with_the_identitys_token(
    sent: list[urllib.request.Request],
) -> None:
    backend = storage.SdkTaskBackend("ci")
    backend.put(BUCKET, "runs/a b/payload.json", b"{}")
    assert backend.get(BUCKET, "runs/x/result.json") == b"data"
    assert backend.exists(BUCKET, "runs/x/result.json")
    assert backend.get(BUCKET, "missing") is None
    put, get, head, _missing = sent
    assert (put.get_method(), get.get_method(), head.get_method()) == (
        "PUT",
        "GET",
        "HEAD",
    )
    assert put.full_url == (
        "https://storage.test/ns-workspace-1/runs/a%20b/payload.json"
    )
    assert put.data == b"{}"
    for request in sent:
        assert request.get_header("Authorization") == "Bearer token-of-ci"
        assert "AKIA" not in str(request.header_items())


def test_a_refused_request_names_the_rights_needed(
    sent: list[urllib.request.Request],
) -> None:
    with pytest.raises(
        ns.AccessError, match="may not use the task bucket"
    ) as e:
        storage.SdkTaskBackend(None).get(BUCKET, "denied")
    assert "storage.object-editor" in (e.value.recovery or "")
    assert "token-of" not in str(e.value)
