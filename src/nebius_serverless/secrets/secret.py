"""``ns.Secret``: an existing secret version, a file, or a value, for a
task's job.

Three constructors, one type:

- ``Secret.existing(name=... | id=... | version=...)``: a secret already
  in SecretStash (formerly MysteryBox). Nothing is stored. The job gets
  each payload key as an env var of that name, or, with ``at=``, a
  one-entry secret as a file.
- ``Secret.file(path, at=...)``: a local file. Stored as a secret; the
  job gets the file at ``at``, through the job API's file injection,
  with no env var.
- ``Secret.value(name, value)``: a value. Stored as a secret; the job
  gets the env var ``name`` by version id.

Constructing a secret contacts nothing. When a task is prepared, each
secret is resolved once per process and project to a version id, which
every job of the run uses: a stored value that did not change is
reused; a changed one becomes a new, primary version.
"""

import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..errors import ValidationError
from .stash import Entry, Stash

_OP = "Secret"

# One SecretStash payload, and the job API's limit for an injected file.
MAX_BYTES = 64 * 1024

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VERSION_PREFIX = "mbsecver-"
_SECRET_PREFIX = "mbsec-"
# Env vars the library sets itself in a task's job.
_RESERVED = ("NEBIUS_IAM_TOKEN",)
_RESERVED_PREFIX = "NS_"
# Folders of a task's job that ns owns: the task bucket and the runner.
_OWNED_PATHS = ("/ns", "/ns-task")
# The payload key of a file secret.
FILE_KEY = "content"
_NAME_MAX = 60


@dataclass(frozen=True)
class SecretFile:
    """A file a job gets: where, and which secret version holds it."""

    path: str
    secret_id: str
    version_id: str


@dataclass(frozen=True)
class Delivery:
    """What the job of a task gets: env vars by version id, and files."""

    env: dict[str, str] = field(default_factory=dict)
    files: tuple[SecretFile, ...] = ()

    def to_record(self) -> dict[str, Any]:
        """As JSON for a task record: ids and paths, never values."""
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
        )

    def merged(self, other: "Delivery") -> "Delivery":
        """Both deliveries; a repeated env var or path is refused."""
        for key in other.env:
            if key in self.env:
                raise ValidationError(
                    f"Two secrets give the env var {key}.", operation="Task"
                )
        paths = {f.path for f in self.files}
        for item in other.files:
            if item.path in paths:
                raise ValidationError(
                    f"Two secrets give the file {item.path}.", operation="Task"
                )
        return Delivery(
            env={**self.env, **other.env}, files=self.files + other.files
        )


class Secret:
    """A credential for a task's job: an existing secret version, a file,
    or a value. Make one with ``Secret.existing``, ``Secret.file`` or
    ``Secret.value``, and pass it in ``ns.Task(..., secrets=[...])``.

    Example::

        import os
        import nebius_serverless as ns

        db = ns.Secret.existing(name="db")
        aws = ns.Secret.file("~/.aws/credentials", at="/root/.aws/credentials")
        hf = ns.Secret.value("HF_TOKEN", os.environ["HF_TOKEN"])
        task = ns.Task(train, image=image, secrets=[db, aws, hf])
    """

    kind: str
    name: str | None
    at: str | None
    env: str | None
    _by: str
    _ref: str | None
    _path: Path | None
    _value: str | None
    _resolved: dict[str, Delivery]
    _lock: threading.Lock

    def __init__(self) -> None:
        raise TypeError(
            "Use ns.Secret.existing(...), ns.Secret.file(...) or "
            "ns.Secret.value(...)."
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
        secret._path = None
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
    def file(
        cls, path: str | Path, *, at: str, name: str | None = None
    ) -> "Secret":
        """A local file, delivered as a file in the job.

        Args:
            path: The local file, at most 64 KiB, text or binary. ``~``
                is this machine's home. It is read again each time the
                secret is stored, so an edit is picked up.
            at: The absolute path where the job sees it, read-only.
                Paths under ``/ns`` (the task bucket) and ``/ns-task``
                are refused.
            name: The SecretStash secret's name. Defaults to ``ns-file-``
                plus ``at`` as letters, digits and dashes.
        """
        local = Path(path).expanduser()
        if not local.is_file():
            raise ValidationError(
                f"The secret file {local} does not exist.", operation=_OP
            )
        if local.stat().st_size > MAX_BYTES:
            raise ValidationError(
                f"The secret file {local} is larger than 64 KiB.",
                operation=_OP,
            )
        secret = cls._new("file")
        secret._path = local
        secret.at = _check_path(at)
        secret.name = _secret_name(name, "ns-file-" + _slug(secret.at))
        return secret

    @classmethod
    def value(
        cls, name: str, value: str, *, secret: str | None = None
    ) -> "Secret":
        """A value, delivered as the env var ``name``.

        Args:
            name: The env var in the job, such as ``"HF_TOKEN"``.
            value: The value, a non-empty string of at most 64 KiB. Read
                it from where it is kept, e.g. ``os.environ["HF_TOKEN"]``.
            secret: The SecretStash secret's name. Defaults to ``ns-``
                plus ``name`` in lowercase, ``_`` as ``-``.
        """
        _check_env_name(name)
        if not isinstance(value, str) or value == "":
            raise ValidationError(
                f"The value of {name} must be a non-empty string.",
                operation=_OP,
            )
        if len(value.encode()) > MAX_BYTES:
            raise ValidationError(
                f"The value of {name} is larger than 64 KiB.", operation=_OP
            )
        made = cls._new("value")
        made.env = name
        made._value = value
        made.name = _secret_name(secret, "ns-" + _slug(name))
        return made

    def __repr__(self) -> str:
        if self.kind == "file":
            return f"Secret.file({self.name!r}, at={self.at!r})"
        if self.kind == "value":
            return f"Secret.value({self.env!r}, secret={self.name!r})"
        at = f", at={self.at!r}" if self.at else ""
        return f"Secret.existing({self._by}={self.name!r}{at})"

    def __reduce__(self) -> Any:
        raise TypeError("A Secret is not pickled: it may hold a value.")

    def resolve(
        self, *, profile: str | None = None, project: str | None = None
    ) -> dict[str, str]:
        """Store the secret when needed and return ``{ENV: version id}``,
        the form ``JobSpec(secrets=...)`` takes. A file secret has no env
        var and is refused here: pass it to a task."""
        from ..core.profile import resolve_location
        from ..ui.output import call_progress
        from . import stash as stash_module

        if self.at is not None:
            raise ValidationError(
                "A secret delivered as a file needs a task: pass it in "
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

    def _resolve(self, store: Stash, project: str, progress: Any) -> Delivery:
        """The delivery of this secret in ``project``, once per process."""
        with self._lock:
            known = self._resolved.get(project)
            if known is None:
                known = self._deliver(store, project, progress)
                self._resolved[project] = known
            return known

    def _deliver(self, store: Stash, project: str, progress: Any) -> Delivery:
        if self.kind == "value":
            assert self.env is not None and self._value is not None
            secret_id, version = _store(
                store,
                project,
                self.name or "",
                [Entry(self.env, self._value)],
                progress,
            )
            return Delivery(env={self.env: version})
        if self.kind == "file":
            assert self._path is not None and self.at is not None
            content = self._path.read_bytes()
            if len(content) > MAX_BYTES:
                raise ValidationError(
                    f"The secret file {self._path} is larger than 64 KiB.",
                    operation=_OP,
                )
            secret_id, version = _store(
                store,
                project,
                self.name or "",
                [Entry(FILE_KEY, content)],
                progress,
            )
            return Delivery(files=(SecretFile(self.at, secret_id, version),))
        return self._existing(store, project)

    def _existing(self, store: Stash, project: str) -> Delivery:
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


def task_secrets(
    secrets: object, env: Mapping[str, str] | None
) -> tuple[Secret, ...]:
    """Check a task's ``secrets=`` list: ``ns.Secret`` objects, no env var
    or file given twice, no env var that ``env=`` sets too. Env vars of
    an existing secret are known only when it is resolved."""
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
                    "Wrap a stored secret: ns.Secret.existing(name=...); "
                    "a value: ns.Secret.value('NAME', value)."
                ),
            )
    names = [item.env for item in items if item.env is not None]
    paths = [item.at for item in items if item.at is not None]
    for label, values in (("env var", names), ("file", paths)):
        repeated = sorted({v for v in values if values.count(v) > 1})
        if repeated:
            raise ValidationError(
                f"Two secrets give the {label} {repeated[0]}.",
                operation="Task",
            )
    for name in names:
        if env and name in env:
            raise ValidationError(
                f"{name} is set in both env and secrets.", operation="Task"
            )
    return items


def _store(
    store: Stash, project: str, name: str, entries: list[Entry], progress: Any
) -> tuple[str, str]:
    """Make sure the primary version of secret ``name`` holds ``entries``.
    Returns the secret id and that version's id."""
    found = store.find(project, name)
    if found is None:
        secret_id, version = store.create(
            project, name, "Managed by nebius_serverless (ns.Secret).", entries
        )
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
) -> dict[str, str]:
    """Store each value as its own secret, ``<prefix><key as a slug>``,
    reused while the value is the same; returns ``{key: version id}``.

    For the library's own credentials (a flow job's token or key, an
    integration's login): their keys are names the library sets itself, so
    the checks of ``Secret.value`` do not apply.
    """
    refs: dict[str, str] = {}
    for key, value in values.items():
        name = _secret_name(None, prefix + _slug(key))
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
