"""``ns.Secret``: a secret for a task's job or a flow.

``Secret.existing(name=... | id=... | version=...)`` names one already in
SecretStash (formerly MysteryBox). A job gets each payload key as an env
var of that name, or, with ``at=``, a one-entry secret as a file.

``Secret.from_file(path, at=...)`` and ``Secret.from_value(value,
env=...)`` take a local file or a value instead. Each reaches the job as
an injected file, read when the job is created: a value's file is under
``ENV_DIR``, and the job's runner sets it as the env var. Neither is
stored in SecretStash or the task bucket, and neither is ever recorded;
a remote flow gets them as its own injected files (``RELAY_DIR``).

Constructing a secret contacts nothing. When a task is prepared, an
existing secret is resolved once per process and project to a version
id, which every job of the run uses.

``store_values`` is for the package's own copies (a flow job's token).
"""

import hashlib
import os
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.recipe import INJECT_FILE_MAX_BYTES
from ..errors import TransportError, ValidationError
from .stash import Entry, Stash

_OP = "Secret"

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VERSION_PREFIX = "mbsecver-"
_SECRET_PREFIX = "mbsec-"
# Env vars the library sets itself in a task's job.
_RESERVED = ("NEBIUS_IAM_TOKEN",)
_RESERVED_PREFIX = "NS_"
# Where a job gets from_value secrets (one file per env var) and where a
# flow job gets its tasks' local secrets to pass on.
ENV_DIR = "/var/run/ns/env"
RELAY_DIR = "/var/run/ns/relay"
# Folders of a task's job that ns owns: the task bucket, the runner, and
# the local secrets above.
_OWNED_PATHS = ("/ns", "/ns-task", "/var/run/ns")
_NAME_MAX = 60
# Relay keys are shown in a flow job's request and the task bucket: a
# salted hash, so equal contents share a file but a key reveals nothing.
_RELAY_SALT = os.urandom(16)


@dataclass(frozen=True)
class SecretFile:
    """A file a job gets: where, and which secret version holds it."""

    path: str
    secret_id: str
    version_id: str


@dataclass(frozen=True)
class LocalFile:
    """A file a job gets from this process: a local file's content, or
    a value held in memory. Read when the job is created."""

    path: str
    source: str | None = None
    value: bytes | None = field(default=None, repr=False, compare=False)

    def read(self) -> bytes:
        if self.value is not None:
            return self.value
        assert self.source is not None
        try:
            data = Path(self.source).expanduser().read_bytes()
        except OSError:
            raise ValidationError(
                f"Cannot read the secret file {self.source}.",
                operation=_OP,
            ) from None
        if len(data) > INJECT_FILE_MAX_BYTES:
            raise ValidationError(
                f"The secret file {self.source} is over 64 KiB.",
                operation=_OP,
            )
        return data

    @property
    def env(self) -> str | None:
        """The env var a from_value secret becomes, or ``None``."""
        folder, _, name = self.path.rpartition("/")
        return name if folder == ENV_DIR else None


@dataclass(frozen=True)
class Delivery:
    """What the job of a task gets: env vars by version id, files of
    secret versions, and local files (``from_file``, ``from_value``)."""

    env: dict[str, str] = field(default_factory=dict)
    files: tuple[SecretFile, ...] = ()
    local: tuple[LocalFile, ...] = ()

    def to_record(self, relay: dict[str, bytes]) -> dict[str, Any]:
        """As JSON for a task record: ids and paths, never values. A
        local file is recorded as a key (a salted hash of its content),
        and the content is added to ``relay``, for the flow job to get as
        its own file."""
        local = []
        for item in self.local:
            content = item.read()
            key = hashlib.sha256(_RELAY_SALT + content).hexdigest()[:32]
            relay[key] = content
            local.append({"path": item.path, "relay": key})
        return {
            "env": dict(self.env),
            "files": [
                {
                    "path": f.path,
                    "secret": f.secret_id,
                    "version": f.version_id,
                }
                for f in self.files
            ],
            "local": local,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any] | None) -> "Delivery":
        if not record:
            return cls()
        return cls(
            env=dict(record.get("env") or {}),
            files=tuple(
                SecretFile(str(f["path"]), str(f["secret"]), str(f["version"]))
                for f in record.get("files") or ()
            ),
            local=tuple(
                LocalFile(str(f["path"]), f"{RELAY_DIR}/{f['relay']}")
                for f in record.get("local") or ()
            ),
        )

    @property
    def variables(self) -> tuple[str, ...]:
        """Every env var the job gets: by version id and from values."""
        values = (item.env for item in self.local)
        return (*self.env, *(name for name in values if name))

    def merged(self, other: "Delivery") -> "Delivery":
        """Both deliveries; a repeated env var or path is refused."""
        names = set(self.variables)
        for key in other.variables:
            if key in names:
                raise ValidationError(
                    f"Two secrets give the env var {key}.", operation="Task"
                )
        paths = {f.path for f in self.files} | {f.path for f in self.local}
        for path in [f.path for f in other.files + other.local]:
            if path in paths:
                raise ValidationError(
                    f"Two secrets give the file {path}.", operation="Task"
                )
        return Delivery(
            env={**self.env, **other.env},
            files=self.files + other.files,
            local=self.local + other.local,
        )


class Secret:
    """A secret for ``ns.Task(..., secrets=[...])`` and an integration's
    flow (``secrets=[...]``): one already in SecretStash
    (``Secret.existing``), a local file (``Secret.from_file``), or a value
    (``Secret.from_value``).

    Example::

        import os
        import nebius_serverless as ns

        mlflow = ns.Secret.existing(name="mlflow")   # each key → an env var
        aws = ns.Secret.from_file(
            "~/.aws/credentials", at="/root/.aws/credentials"
        )
        hf = ns.Secret.from_value(os.environ["HF_TOKEN"], env="HF_TOKEN")
        task = ns.Task(train, image=image, secrets=[mlflow, aws, hf])
    """

    kind: str
    name: str | None
    at: str | None
    env: str | None
    _by: str
    _ref: str | None
    _value: bytes | None
    _resolved: dict[str, Delivery]
    _lock: threading.Lock

    def __init__(self) -> None:
        raise TypeError(
            "Use ns.Secret.existing(...), ns.Secret.from_file(...) or "
            "ns.Secret.from_value(...)."
        )

    @classmethod
    def _new(cls, kind: str) -> "Secret":
        secret = cls.__new__(cls)
        secret.kind = kind
        secret.name = None
        secret.at = None
        secret.env = None
        secret._by = ""
        secret._ref = None
        secret._value = None
        secret._resolved = {}
        secret._lock = threading.Lock()
        return secret

    @classmethod
    def existing(
        cls,
        *,
        name: str | None = None,
        id: str | None = None,
        version: str | None = None,
        at: str | None = None,
    ) -> "Secret":
        """A secret already in SecretStash. Pass exactly one of ``name``,
        ``id`` and ``version``.

        Args:
            name: The secret's name in the project. Its primary version
                is used, found when the task is prepared; the run keeps
                that version.
            id: The secret's id, ``mbsec-...``. Its primary version, as
                with ``name``.
            version: A version id, ``mbsecver-...``: exactly that version.
            at: Deliver the secret as a file at this absolute path. The
                secret must then have exactly one entry. Without it, the
                job gets every payload key as an env var of that name.
        """
        given = {
            key: value
            for key, value in (
                ("name", name),
                ("id", id),
                ("version", version),
            )
            if value is not None
        }
        if len(given) != 1:
            raise ValidationError(
                "Pass exactly one of name, id and version.", operation=_OP
            )
        ((by, ref),) = given.items()
        prefix = {"id": _SECRET_PREFIX, "version": _VERSION_PREFIX}.get(by)
        if (
            not isinstance(ref, str)
            or not ref
            or (prefix is not None and not ref.startswith(prefix))
        ):
            raise ValidationError(
                f"{by} must be "
                + (f"an id starting with {prefix}." if prefix else "a name."),
                operation=_OP,
            )
        secret = cls._new("existing")
        secret._by = by
        secret._ref = ref
        secret.name = ref
        if at is not None:
            secret.at = _check_path(at)
        return secret

    @classmethod
    def from_file(cls, path: str | Path, *, at: str) -> "Secret":
        """A local file, delivered as a file at ``at`` in the job.

        Nothing is stored: the file is read each time a job is created,
        and its content goes into the job's request (readable only with
        the job's secret view). Copies stay in those job records, so use
        ``existing`` for a secret you need to rotate.

        Args:
            path: The local file, at most 64 KiB. ``~`` is expanded.
            at: The absolute path in the job.
        """
        if not isinstance(path, (str, Path)) or not str(path):
            raise ValidationError(
                "path must be a local file path.", operation=_OP
            )
        source = Path(path).expanduser()
        if not source.is_file():
            raise ValidationError(
                f"The secret file {source} does not exist or is not a file.",
                operation=_OP,
            )
        secret = cls._new("file")
        secret.name = str(source)
        secret.at = _check_path(at)
        return secret

    @classmethod
    def from_value(cls, value: str, *, env: str) -> "Secret":
        """A value, delivered as the env var ``env`` in the job.

        Nothing is stored: the value reaches the job as an injected file
        (readable only with the job's secret view, not in its env), and
        the job's runner sets the env var before the task's code runs.
        The value is never shown or recorded.

        Args:
            value: The text, such as a token. At most 64 KiB.
            env: The env var name, such as ``HF_TOKEN``.
        """
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValidationError(
                "value must be nonempty text without NUL characters.",
                operation=_OP,
            )
        data = value.encode()
        if len(data) > INJECT_FILE_MAX_BYTES:
            raise ValidationError(
                "value must be at most 64 KiB.", operation=_OP
            )
        secret = cls._new("value")
        secret.env = _check_env_name(env)
        secret.name = secret.env
        secret._value = data
        return secret

    def __repr__(self) -> str:
        if self.kind == "file":
            return f"Secret.from_file({self.name!r}, at={self.at!r})"
        if self.kind == "value":
            return f"Secret.from_value(env={self.env!r})"
        at = f", at={self.at!r}" if self.at else ""
        return f"Secret.existing({self._by}={self.name!r}{at})"

    def resolve(
        self, *, profile: str | None = None, project: str | None = None
    ) -> dict[str, str]:
        """Find the secret's version and return ``{ENV: version id}``,
        the form ``JobSpec(secrets=...)`` takes. A secret delivered as a
        file (``at=``) has no env var and is refused here: pass it to a
        task."""
        from ..core.profile import resolve_location
        from ..ui.output import call_progress
        from . import stash as stash_module

        if self.kind != "existing" or self.at is not None:
            raise ValidationError(
                f"{self!r} has no version id; it needs a task: pass it in "
                "ns.Task(..., secrets=[...]).",
                operation=_OP,
            )
        where, _region = resolve_location(
            profile=profile, project=project, region=None
        )

        def work(progress: Any) -> dict[str, str]:
            store = stash_module.stash(profile)
            return dict(self._resolve(store, where, progress).env)

        return call_progress(
            quiet=False, logger_name="nebius_serverless.secret", work=work
        )

    def _resolve(
        self, store: Stash | None, project: str, progress: Any
    ) -> Delivery:
        """The delivery of this secret in ``project``, once per process."""
        with self._lock:
            known = self._resolved.get(project)
            if known is None:
                known = self._deliver(store, project, progress)
                self._resolved[project] = known
            return known

    def _deliver(
        self, store: Stash | None, project: str, progress: Any
    ) -> Delivery:
        if self.kind == "file":
            assert self.at is not None
            return Delivery(local=(LocalFile(self.at, source=self.name),))
        if self.kind == "value":
            path = f"{ENV_DIR}/{self.env}"
            return Delivery(local=(LocalFile(path, value=self._value),))
        assert store is not None
        return self._existing(store, project)

    @property
    def _is_local(self) -> bool:
        """Whether this is a local file or value, not in SecretStash."""
        return self.kind in ("file", "value")

    def _read(
        self, store: Stash, project: str
    ) -> tuple[str, str, list[Entry]]:
        """The secret's id, the version in use, and its entries."""
        ref = self._ref or ""
        if self._by == "version":
            secret_id, version = store.secret_of(ref), ref
        elif self._by == "id":
            secret_id, version = ref, ""
        else:
            found = store.find(project, ref)
            if found is None:
                raise ValidationError(
                    f"There is no secret {ref} in project {project}.",
                    operation=_OP,
                    project=project,
                )
            secret_id, version = found
        version, entries = store.payload(secret_id, version or None)
        return secret_id, version, entries

    def _existing(self, store: Stash, project: str) -> Delivery:
        ref = self._ref or ""
        secret_id, version, entries = self._read(store, project)
        if self.at is not None:
            if len(entries) != 1:
                raise ValidationError(
                    f"The secret {ref} has {len(entries)} entries; a file "
                    "needs exactly one.",
                    operation=_OP,
                )
            return Delivery(files=(SecretFile(self.at, secret_id, version),))
        for item in entries:
            _check_env_name(item.key, f"The secret {ref} has the key")
            if isinstance(item.value, bytes):
                # Nebius gives a job env vars from text entries only.
                raise ValidationError(
                    f"The secret {ref} stores {item.key} as binary; an env "
                    "var needs text.",
                    operation=_OP,
                    recovery=(
                        "Store it as string_value, or deliver it as a file: "
                        "ns.Secret.existing(..., at='/path')."
                    ),
                )
        return Delivery(env={item.key: version for item in entries})


def read_files(
    store: Stash, files: Sequence[SecretFile]
) -> list[dict[str, object]]:
    """The injected files of a job: each secret file's content, read
    from its pinned version now, in memory only."""
    loaded: list[dict[str, object]] = []
    for item in files:
        _version, entries = store.payload(item.secret_id, item.version_id)
        if len(entries) != 1:
            raise ValidationError(
                f"The secret behind {item.path} must have exactly one entry.",
                operation=_OP,
            )
        value = entries[0].value
        loaded.append(
            {
                "container_path": item.path,
                "content": value
                if isinstance(value, bytes)
                else value.encode(),
            }
        )
    return loaded


def local_files(files: Sequence[LocalFile]) -> list[dict[str, object]]:
    """The injected files of a job from local secrets, read now."""
    return [{"container_path": f.path, "content": f.read()} for f in files]


def task_secrets(secrets: object) -> tuple[Secret, ...]:
    """Check a task's ``secrets=`` list: ``ns.Secret`` objects, no file
    or value env var given twice. Env vars of an existing secret are known
    only when it is resolved, and checked then (``Delivery.merged``,
    ``Task``)."""
    if isinstance(secrets, (str, bytes)) or not isinstance(secrets, Sequence):
        raise ValidationError(
            "secrets must be a list of ns.Secret.", operation="Task"
        )
    items = tuple(secrets)
    for item in items:
        if not isinstance(item, Secret):
            raise ValidationError(
                "secrets must be ns.Secret objects, not "
                f"{type(item).__name__}.",
                operation="Task",
                recovery=(
                    "Pass ns.Secret.from_value(value, env='NAME'), or "
                    "ns.Secret.existing(name=...) for one in SecretStash."
                ),
            )
    for what, given in (
        ("file", [item.at for item in items if item.at is not None]),
        ("env var", [item.env for item in items if item.env is not None]),
    ):
        repeated = sorted({v for v in given if given.count(v) > 1})
        if repeated:
            raise ValidationError(
                f"Two secrets give the {what} {repeated[0]}.",
                operation="Task",
            )
    return items


def _store(
    store: Stash, project: str, name: str, entries: list[Entry], progress: Any
) -> tuple[str, str]:
    """Make sure the primary version of secret ``name`` holds ``entries``.
    Returns the secret id and that version's id."""
    found = store.find(project, name)
    if found is None:
        try:
            secret_id, version = store.create(
                project,
                name,
                "Managed by nebius_serverless (ns.Secret).",
                entries,
            )
        except TransportError as exc:
            # Another submit created it first: use that one, as below.
            found = store.find(project, name)
            if exc.status_code != "ALREADY_EXISTS" or found is None:
                raise
        else:
            say(progress, f"Stored secret {name}.")
            return secret_id, version
    secret_id, primary = found
    if primary:
        primary, current = store.payload(secret_id, primary)
        if _same(current, entries):
            say(progress, f"Reusing secret {name}.")
            return secret_id, primary
    version = store.add_version(secret_id, entries)
    say(progress, f"Stored a new version of {name}.")
    return secret_id, version


def store_values(
    store: Stash,
    project: str,
    values: Mapping[str, str],
    progress: Any,
    prefix: str,
    names: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Store each value as its own secret, ``<prefix><key as a slug>`` or
    the name ``names`` gives it, reused while the value is the same;
    returns ``{key: version id}``. For the library's own copies (a flow
    job's token, an integration's login), never a user's value.
    """
    refs: dict[str, str] = {}
    for key, value in values.items():
        given = (names or {}).get(key)
        name = _secret_name(None, given or prefix + _slug(key))
        _secret_id, version = _store(
            store, project, name, [Entry(key, value)], progress
        )
        refs[key] = version
    return refs


def say(progress: Any, message: str) -> None:
    """One progress line, as tasks and images print them; nothing
    without a progress handle."""
    if progress is None:
        return
    from ..ui.output import report
    from ..ui.status import Status

    report(Status(kind="task", message=message), progress)


def library_value(value: str, *, env: str) -> Secret:
    """A value the library itself delivers as one of its own env vars,
    such as a flow job's ``NEBIUS_IAM_TOKEN``: ``Secret.from_value``
    without the check that keeps users off those names."""
    secret = Secret.from_value(value, env="LIBRARY_VALUE")
    secret.env = secret.name = env
    return secret


def _same(current: Sequence[Entry], wanted: Sequence[Entry]) -> bool:
    def plain(entries: Sequence[Entry]) -> dict[str, bytes]:
        return {
            e.key: e.value if isinstance(e.value, bytes) else e.value.encode()
            for e in entries
        }

    return plain(current) == plain(wanted)


def _check_env_name(name: object, what: str = "The env var") -> str:
    if not isinstance(name, str) or _ENV_NAME.fullmatch(name) is None:
        raise ValidationError(
            f"{what} {name!r}, which is not an env var name such as HF_TOKEN.",
            operation=_OP,
        )
    if name in _RESERVED or name.startswith(_RESERVED_PREFIX):
        raise ValidationError(
            f"{what} {name}, which the library sets itself.", operation=_OP
        )
    return name


def _check_path(at: object) -> str:
    if not isinstance(at, str) or not at.startswith("/"):
        raise ValidationError(
            f"at must be an absolute path in the job, not {at!r}.",
            operation=_OP,
        )
    parts = at.split("/")[1:]
    if at == "/" or any(p in ("", ".", "..") for p in parts):
        raise ValidationError(
            f"at must be a clean absolute path, not {at!r}: no trailing "
            "slash, empty part, '.' or '..'.",
            operation=_OP,
        )
    clean = PurePosixPath(at)
    for owned in _OWNED_PATHS:
        if (
            clean == PurePosixPath(owned)
            or PurePosixPath(owned) in clean.parents
        ):
            raise ValidationError(
                f"at {at!r} is under {owned}, which ns uses in every task "
                "job (the task bucket, or the runner).",
                operation=_OP,
            )
    return at


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _secret_name(given: str | None, default: str) -> str:
    name = default if given is None else given
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]*", name
    ):
        raise ValidationError(
            f"The secret name {name!r} must be lowercase letters, digits "
            "and dashes.",
            operation=_OP,
        )
    return name[:_NAME_MAX].rstrip("-")
