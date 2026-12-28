"""core.keys: temporary keys, for ns.login(pipeline_key_expiry=...)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from nebius.api.nebius.iam import v1 as iam

import nebius_serverless as ns
from nebius_serverless.core import keys

SA_ID = "serviceaccount-e00pipeline"


def _iam(monkeypatch: pytest.MonkeyPatch, refuse: str = "") -> list[object]:
    """IAM's key service: records requests, or refuses with a code."""
    from nebius.aio import service_error

    class Refused(Exception):
        status = SimpleNamespace(code=SimpleNamespace(name=refuse))

    asked: list[object] = []
    made = SimpleNamespace(
        resource_id="publickey-e00new", sync_wait=lambda: None
    )

    class Keys:
        def __init__(self, sdk: object) -> None:
            pass

        def create(self, request: object) -> object:
            asked.append(request)
            return SimpleNamespace(wait=self._made)

        def _made(self) -> object:
            if refuse:
                raise Refused()
            return made

    monkeypatch.setattr(service_error, "RequestError", Refused)
    monkeypatch.setattr(iam, "AuthPublicKeyServiceClient", Keys)
    return asked


def _make() -> keys.NewKey:
    return keys.make_key(
        1, "project-1", SA_ID, "ns-pipeline", timedelta(hours=2)
    )


def test_only_the_public_half_goes_to_nebius(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _iam(monkeypatch)
    before = datetime.now(timezone.utc)
    key = _make()
    (request,) = asked
    spec = request.spec  # type: ignore[attr-defined]
    assert spec.account.service_account.id == SA_ID
    assert "BEGIN PUBLIC KEY" in spec.data and "PRIVATE" not in spec.data
    assert before <= spec.expires_at - timedelta(hours=2) <= key.expires
    found = json.loads(key.text)["subject-credentials"]
    assert found["kid"] == key.id == "publickey-e00new"
    assert found["iss"] == found["sub"] == SA_ID
    ends = json.loads(key.text)["expires-at"]
    assert datetime.fromisoformat(ends) == key.expires
    assert "PRIVATE" not in repr(key)


def test_the_key_file_is_one_the_nebius_sdk_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nebius.base.service_account.credentials_file import Reader

    _iam(monkeypatch)
    path = tmp_path / "key.json"
    path.write_text(_make().text)
    assert Reader(path).read().service_account_id == SA_ID


@pytest.mark.parametrize(
    ("code", "match", "recovery"),
    [
        ("PERMISSION_DENIED", "needs the admin role", "Leave pipeline_key"),
        ("UNAVAILABLE", "UNAVAILABLE", "Retry"),
    ],
)
def test_a_refusal_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, code: str, match: str, recovery: str
) -> None:
    _iam(monkeypatch, refuse=code)
    with pytest.raises(ns.AccessError, match=match) as caught:
        _make()
    assert recovery in (caught.value.recovery or "")


def _sdks(monkeypatch: pytest.MonkeyPatch, rejects: int) -> list[object]:
    """SDKs whose key is rejected ``rejects`` times, then works."""
    opened: list[object] = []

    def token(timeout: float) -> object:
        if len(opened) <= rejects:
            raise RuntimeError("JwtKeyNotExists")
        return SimpleNamespace(token="tok", expiration=None)

    def open_sdk(profile: object, credentials_file: object) -> object:
        opened.append(credentials_file)
        return SimpleNamespace(get_token_sync=token)

    monkeypatch.setattr(
        "nebius_serverless.core.sdk_transport.open_sdk", open_sdk
    )
    monkeypatch.setattr(keys.time, "sleep", lambda seconds: None)
    return opened


def test_a_new_key_is_tried_until_iam_knows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _sdks(monkeypatch, rejects=2)
    assert keys.key_token(Path("key.json"), wait=True) == ("tok", None)
    assert len(opened) == 3


def test_a_key_that_is_not_accepted_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _sdks(monkeypatch, rejects=99)
    with pytest.raises(ns.AccessError, match="does not accept"):
        keys.key_token(Path("key.json"))
    assert len(opened) == 1  # an old key is tried once
