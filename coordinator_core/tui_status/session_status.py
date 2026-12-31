"""Versioned status published for one exact native registration."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from math import isfinite
from pathlib import Path
from uuid import UUID, uuid4

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.ops.workflow_fire.session_runs import SessionRun, scoped_session_run_status, session_run_status


def _is_native_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except (AttributeError, ValueError, TypeError):
        return False


@dataclass(frozen=True)
class SessionOwner:
    """A live native UUID, its registration generation, and its exact routing alias."""

    session_id: str
    generation: str
    alias: str | None = None
    repo_root: Path | None = None
    observed_at: float | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not _is_native_uuid(self.session_id):
            raise ValueError("session_id must be a canonical native UUID")
        if not isinstance(self.generation, str) or not self.generation:
            raise ValueError("registration generation must be a nonempty string")


@dataclass(frozen=True)
class EffectiveRates:
    """Effective USD per million tokens, with the source of the quoted rates."""

    source: str
    input_per_million: float | None = None
    output_per_million: float | None = None
    cache_read_per_million: float | None = None
    cache_write_per_million: float | None = None


@dataclass(frozen=True)
class ModelUsage:
    """Separately billed session token counts for one provider and model."""

    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    rates: EffectiveRates | None = None
    cache_write_tokens: int | None = None


@dataclass(frozen=True)
class SessionStatus:
    """All fields observed from one publication. None means an unavailable field."""

    owner: SessionOwner
    version: str
    run: SessionRun | None
    usage: tuple[ModelUsage, ...] | None


def registered_session_owner(session_id: str) -> SessionOwner | None:
    """Resolve supported owners through the native host registry's keyed live lookup."""
    from coordinator_core.session import host_session_registry

    if not _is_native_uuid(session_id):
        return None
    row = host_session_registry.lookup(session_id)
    if row is None:
        return None
    observed_at = row.get("observed_at")
    if type(observed_at) not in (int, float) or not (observed_at > 0 and isfinite(observed_at)):
        observed_at = None
    if "registration_generation" in row:
        generation = row["registration_generation"]
    else:
        # Legacy rows have no incarnation token until the registry refreshes them.
        if observed_at is None:
            return None
        generation = f'{row["pid"]}:{row["start_epoch"]}:{observed_at}'
    if not isinstance(generation, str) or not generation:
        return None
    name = row.get("name")
    alias = name if row.get("address_version") == 1 and isinstance(name, str) and name else None
    cwd = row.get("cwd")
    repo_root = Path(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else None
    return SessionOwner(session_id, generation, alias, repo_root, observed_at)


def current_pm_turn(repo_root: Path, session_id: str) -> str | None:
    """Digest the newest genuine recorded prompt using a bounded tail read."""
    from coordinator_core.git.repo_root import git_common_dir
    from coordinator_core.session_hub_path import session_dir_for

    common = git_common_dir(str(repo_root))
    if not common or not _is_native_uuid(session_id):
        return None
    try:
        path = session_dir_for(Path(common), session_id) / "pm_turns.jsonl"
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            start = max(0, size - 65536)
            stream.seek(start)
            raw = stream.read(65536)
        if not raw.endswith(b"\n"):
            return None
        lines = raw.splitlines()
        for line in reversed(lines[1:] if start else lines):
            row = json.loads(line)
            if not isinstance(row, dict) or type(row.get("turn")) is not int or not isinstance(row.get("prompt"), str):
                return None
            if not row.get("injected"):
                return sha256(line).hexdigest()
    except (OSError, ValueError, TypeError):
        pass
    return None


def admit_authenticated_request(repo_root: Path | None, session_id: str) -> str | None:
    """Issue an admission only after the submit door authenticated the native session."""
    try:
        owner = registered_session_owner(session_id)
        if owner is not None:
            root = repo_root if repo_root is not None else owner.repo_root
            if root is not None:
                return SessionStatusStore().admit_request(owner, Path(root))
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def _with_run_view(root: Path, run: SessionRun | None) -> SessionRun | None:
    """`run` with `next_action` and `freshness` filled from its fire's `run_view`; unchanged when no fire record reads.

    Applied only to a run read back through a binding that names its fire; an unbound recovery keeps no tail."""
    if run is None or not run.fire_id or (run.next_action is not None and run.freshness is not None):
        return run
    try:
        from coordinator_core.ops.workflow_fire import fire
        from coordinator_core.ops.workflow_fire.run_feed import run_view

        record = fire._read_record(fire._record_path(fire._registry_dir(str(root)), run.fire_id))
        if not isinstance(record, dict) or record.get("fire_id") != run.fire_id:
            return run
        view = run_view(root, record)
        return replace(run, next_action=run.next_action or view["next_action"], freshness=run.freshness or view["freshness"])
    except (AttributeError, ImportError, OSError, TypeError, ValueError, KeyError):  # a missing view leaves the tail off
        return run


class SessionStatusStore:
    """Publish and read whole snapshots; native adapters supply a keyed resolver when needed."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        resolve_owner: Callable[[str], SessionOwner | None] | None = None,
    ) -> None:
        self._directory = Path(directory) if directory is not None else settings_home() / "session-status"
        self._resolve_owner = resolve_owner or registered_session_owner

    def _path(self, owner: SessionOwner) -> Path:
        # A late writer from a prior registration can only replace its own file.
        generation = sha256(owner.generation.encode("utf-8")).hexdigest()
        return self._directory / owner.session_id / f"{generation}.json"

    def _request_path(self, owner: SessionOwner) -> Path:
        return self._path(owner).with_suffix(".request.json")

    def admit_request(self, owner: SessionOwner, repo_root: Path) -> str | None:
        """Publish a pending admission before emission or queueing, for an authenticated owner."""
        path = self._request_path(owner)
        try:
            turn = current_pm_turn(repo_root, owner.session_id)
            with held_lock(path, timeout=0.05):
                if self._resolve_owner(owner.session_id) != owner or current_pm_turn(repo_root, owner.session_id) != turn:
                    return None
                token = uuid4().hex
                row = {"request_generation": token, "pm_turn": turn,
                       "repo_root": str(repo_root.resolve()), "session_id": owner.session_id,
                       "registration_generation": owner.generation, "run_id": None, "fire_id": None}
                atomic_write_bytes(path, json.dumps(row).encode())
                return token
        except (OSError, ValueError, LockTimeout):
            return None

    def bind_request_run(self, owner: SessionOwner, repo_root: Path, request_generation: str,
                         run_id: str, *, fire_id: str | None = None,
                         predecessors: tuple[str, ...] = (), reserved_at: float | None = None,
                         stamp_fire: Callable[[], object] | None = None) -> bool:
        """Advance only the currently admitted request, including its own continuation."""
        path = self._request_path(owner)
        try:
            with held_lock(path, timeout=0.05):
                row = self.request_binding(owner.session_id, repo_root)
                if not row or row.get("request_generation") != request_generation:
                    return False
                if row.get("registration_generation") != owner.generation:
                    return False
                if row.get("run_id") not in (None, run_id, *predecessors):
                    return False
                if fire_id is None and row.get("run_id") == run_id:
                    return True  # replay of mint must never erase an already bound fire
                if fire_id is not None and row.get("fire_id") not in (None, fire_id):
                    previous = row.get("reserved_at")
                    if (type(reserved_at) not in (int, float) or type(previous) not in (int, float)
                            or reserved_at <= previous):
                        return False
                row.update(run_id=run_id, fire_id=fire_id, reserved_at=reserved_at)
                atomic_write_bytes(path, json.dumps(row).encode())
                if stamp_fire is not None:
                    stamp_fire()
                return True
        except (OSError, ValueError, LockTimeout):
            return False

    def request_binding(self, session_id: str, repo_root: Path) -> dict | None:
        """Read the admission for exactly the current registration, independently of TUI clears."""
        try:
            owner = self._resolve_owner(session_id) if _is_native_uuid(session_id) else None
            if owner is None or owner.session_id != session_id:
                return None
            with self._request_path(owner).open("rb") as stream:
                raw = stream.read(16385)
            if len(raw) > 16384:
                return None
            row = json.loads(raw)
            if (row.get("session_id") == session_id and row.get("registration_generation") == owner.generation
                    and Path(row["repo_root"]).resolve() == repo_root.resolve()
                    and UUID(row["request_generation"]).hex == row["request_generation"]
                    and self._resolve_owner(session_id) == owner):
                return row
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            pass
        return None

    def publish(
        self, owner: SessionOwner, *, run: SessionRun | None = None, usage: tuple[ModelUsage, ...] | None = None,
    ) -> SessionStatus:
        """Atomically replace the registration's snapshot, including cleared fields."""
        snapshot = SessionStatus(owner, uuid4().hex, run, usage)
        path = self._path(owner)
        try:
            with held_lock(path, timeout=0.05):
                usage_rows = [asdict(model) for model in usage] if usage is not None else None
                self._write(path, owner, snapshot.version, run, usage_rows)
        except LockTimeout as exc:
            raise OSError("session status publication is busy") from exc
        return snapshot

    def bind_run(self, owner: SessionOwner, repo_root: Path, run_id: str, *, fire_id: str | None = None) -> None:
        """Bind a new submission and carry forward this registration's published usage."""
        binding = {"repo_root": str(repo_root.absolute()), "run_id": run_id}
        if fire_id is not None:
            binding["fire_id"] = fire_id
        path = self._path(owner)
        try:
            with held_lock(path, timeout=0.05):
                try:
                    row = json.loads(path.read_bytes())
                    usage = row.get("usage") if self._matches(row["owner"], owner) else None
                except (OSError, ValueError, TypeError, KeyError):
                    usage = None
                self._write(path, owner, uuid4().hex, None, usage, binding)
        except LockTimeout as exc:
            raise OSError("session status publication is busy") from exc

    @staticmethod
    def _matches(row: dict, owner: SessionOwner) -> bool:
        return isinstance(row, dict) and (row.get("session_id"), row.get("generation")) == (
            owner.session_id, owner.generation
        )

    @staticmethod
    def _write(path: Path, owner: SessionOwner, version: str, run: SessionRun | None, usage: list | None,
               binding: dict[str, str] | None = None) -> None:
        row = {"owner": {"session_id": owner.session_id, "generation": owner.generation, "alias": owner.alias},
               "version": version, "run": asdict(run) if run is not None else None, "usage": usage}
        if binding is not None:
            row["binding"] = binding
        atomic_write_bytes(path, json.dumps(row, allow_nan=False).encode("utf-8"))

    def bound_run(self, session_id: str, repo_root: Path) -> tuple[SessionOwner, str, str | None] | None:
        """Read the current registration's exact run binding without a registry scan."""
        if not _is_native_uuid(session_id):
            return None
        owner = self._resolve_owner(session_id)
        if owner is None or owner.session_id != session_id:
            return None
        try:
            row = json.loads(self._path(owner).read_bytes())
            if not self._matches(row["owner"], owner):
                return None
            binding = row["binding"]
            run_id = binding["run_id"]
            fire_id = binding.get("fire_id")
            if not isinstance(run_id, str) or (fire_id is not None and not isinstance(fire_id, str)):
                return None
            if Path(binding["repo_root"]).resolve() == repo_root.resolve() and self._resolve_owner(session_id) == owner:
                return owner, run_id, fire_id
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            pass
        return None

    def read(self, session_id: str) -> SessionStatus | None:
        """Read one publication for the current registration of exactly this UUID."""
        if not _is_native_uuid(session_id):
            return None
        owner = self._resolve_owner(session_id)
        if owner is None or owner.session_id != session_id:
            return None
        path = self._path(owner)
        try:
            for _ in range(2):
                try:
                    raw = path.read_bytes()
                except FileNotFoundError:
                    if owner.repo_root is None:
                        return None
                    recovered = scoped_session_run_status(owner.repo_root, session_id, owner.generation, owner.observed_at)
                    if path.exists():
                        continue
                    if recovered is None or self._resolve_owner(session_id) != owner:
                        return None
                    version = sha256(repr((owner.session_id, owner.generation, owner.alias, recovered)).encode()).hexdigest()
                    return SessionStatus(owner, version, recovered, None)
                row = json.loads(raw)
                version = row["version"]
                published_owner = row["owner"]
                if not self._matches(published_owner, owner) or not isinstance(version, str) or not version:
                    return None
                binding = row.get("binding")
                if binding is None:
                    run = SessionRun(**row["run"]) if row["run"] is not None else None
                    break
                root = Path(binding["repo_root"])
                run = None
                if owner.repo_root is not None:
                    run = scoped_session_run_status(
                        root, session_id, owner.generation, owner.observed_at, bound_run_id=binding["run_id"],
                        bound_fire_id=binding.get("fire_id"),
                    )
                if run is None:
                    run = session_run_status(root, session_id, binding["run_id"], include_phase=True,
                                             generation=owner.generation, allow_unfired=True)
                if binding.get("fire_id"):
                    run = _with_run_view(root, run)
                # The engine record must have been read while this binding was current.
                if path.read_bytes() == raw:
                    break
            else:
                return None
            usage = row["usage"]
            if usage is not None:
                if not isinstance(usage, list):
                    return None
                for model in usage:
                    if model["rates"] is not None:
                        model["rates"] = EffectiveRates(**model["rates"])
                usage = tuple(ModelUsage(**model) for model in usage)
            if binding is not None or owner.alias != published_owner.get("alias"):
                version = sha256(repr((version, owner.alias, run)).encode("utf-8")).hexdigest()
        except (AttributeError, OSError, ValueError, TypeError, KeyError):
            return None
        if self._resolve_owner(session_id) != owner:
            return None
        return SessionStatus(owner, version, run, usage)
