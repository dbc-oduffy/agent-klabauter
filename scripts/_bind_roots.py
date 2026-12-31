"""Cold two-root binding core for `setup.py --bind-roots`: verify, plan, apply with backup, undo.

Nothing here touches the warm engine or shared warm settings: the door is only read
(its provenance sidecar), and the only file written is `registry.local.toml` in the
machine-local registry dir.
"""
from __future__ import annotations

import datetime
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, Optional

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.atomic_replace import atomic_write_bytes  # noqa: E402
from coordinator_core.shared_read import read_bytes_shared  # noqa: E402

ENGINE_KEY = "repos.agent_klabauter"
CONTENT_KEY = "repos.content_root"
MIRROR_KEY = "publish.mirrors.agent_klabauter.path"
REGISTRY_FILE = "registry.local.toml"
BACKUP_MARK = ".bind-roots-backup-"
ABSENT_SUFFIX = ".absent"
_PLUGIN_ROOT = str(_REPO / "coordinator")
_GIT_TIMEOUT = 30


class BindRefused(Exception):
    """A bind that must not proceed; the message names why and what to fix."""


class Verdict(NamedTuple):
    """Result of verifying one root: `ok`, the resolved `origin` URL (or ""), the failing `reasons`, and `notes` for checks skipped by ruling."""

    ok: bool
    root: str
    origin: str
    reasons: tuple
    notes: tuple = ()
    door: Optional["DoorAttestation"] = None
    installed_door: str = ""


@dataclass
class BindPlan:
    """Key changes `apply_bind` will write: `changes` is [(key, old, new)] for keys whose value differs."""

    engine_root: str
    content_root: str
    engine_origin: str
    content_origin: str
    changes: list = field(default_factory=list)
    replaced_content_root: Optional[tuple] = None
    overridden: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    door: Optional["DoorAttestation"] = None
    installed_door: str = ""


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def resolve_registry_dir() -> Path:
    """First machine-local registry dir (`MACHINE_LOCAL_REGISTRY_DIR` or the settings home); typed refusal when none."""
    from coordinator_core._settings_home import read_registry_dirs

    dirs = read_registry_dirs()
    if not dirs:
        raise BindRefused(
            "no machine-local registry dir resolved: set MACHINE_LOCAL_REGISTRY_DIR or the settings home"
        )
    return dirs[0]


def _git_origin(root: Path) -> str:
    from coordinator_core.win_portability import no_console_creationflags

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT, **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


DOOR_SKIPPED_NOTE = "door attestation skipped: POSIX host (door is Windows-only)"
DOOR_MANIFEST = "door-prebuilt.json"
DOOR_IMAGES = ("door.exe", "door-w.exe")
_DOOR_REL = ("coordinator_core", "warm", "door")


class DoorAttestation(NamedTuple):
    """The door artifacts attested against the target stamp: where they came from, the `stamp`, and `artifacts` as ((path, sha256), ...)."""

    source: str
    stamp: str
    artifacts: tuple


def _door_attestation_required() -> bool:
    """Door attestation is checked only where the door is built (Windows); a seam for tests."""
    return os.name == "nt"


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _door_manifest(bundle: Path) -> "tuple[Optional[dict], Optional[str]]":
    import json

    path = bundle / DOOR_MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"unreadable {DOOR_MANIFEST} at {path}"
    if not isinstance(data, dict):
        return None, f"{path} is not a filename-to-sha256 map"
    return data, None


def _door_attestation(root: Path, door_bundle: Optional[Path]) -> "tuple[Optional[DoorAttestation], Optional[str]]":
    """Attest the doors shipped with `root` (or held in `door_bundle`) against `root`'s engine stamp.

    Every image must match its provenance `image_sha256` and `engine_stamp`; a bundle's
    `door-prebuilt.json` must also list each file's sha256. Returns (attestation, None) or (None, reason).
    """
    import json

    try:
        want = (root / "coordinator_core" / "_engine_stamp").read_text(encoding="utf-8").strip()
    except OSError:
        want = ""
    src = Path(door_bundle) if door_bundle is not None else root.joinpath(*_DOOR_REL)
    if not want:
        return None, "no door attestation: engine root carries no readable stamp"
    if not src.is_dir():
        return None, f"no door attestation: door artifact dir {src} does not exist"
    manifest = None
    if door_bundle is not None:
        manifest, why = _door_manifest(src)
        if why:
            return None, f"no door attestation: {why}"
    artifacts = []
    problems = []
    for image in DOOR_IMAGES:
        exe, prov = src / image, src / (image + ".provenance.json")
        if image != DOOR_IMAGES[0] and not exe.exists() and not prov.exists() and not (
            manifest and (image in manifest or prov.name in manifest)
        ):
            continue
        digests = {}
        for path in (exe, prov):
            try:
                digests[path] = _sha256(path)
            except OSError:
                problems.append(f"missing or unreadable {path}")
                continue
            if manifest is not None and manifest.get(path.name) != digests[path]:
                problems.append(f"{path.name} sha256 does not match {DOOR_MANIFEST}")
        if len(digests) != 2:
            continue
        try:
            record = json.loads(prov.read_text(encoding="utf-8"))
        except ValueError:
            problems.append(f"{prov.name} is not JSON")
            continue
        record = record if isinstance(record, dict) else {}
        if record.get("engine_stamp") != want:
            problems.append(f"{prov.name} engine_stamp {record.get('engine_stamp')!r} != target stamp {want!r}")
        if record.get("image_sha256") != digests[exe]:
            problems.append(f"{exe.name} sha256 does not match {prov.name} image_sha256")
        artifacts += [(str(exe), digests[exe]), (str(prov), digests[prov])]
    if problems:
        return None, f"no door attestation: {src}: " + "; ".join(problems)
    return DoorAttestation(str(src), want, tuple(artifacts)), None


def installed_door_report(root: Path, door_bin: Optional[Path]) -> str:
    """Whether the installed door is current for `root`'s stamp, stale, or absent. Informational; never blocks a bind."""
    import json

    from coordinator_core._settings_home import settings_home
    from coordinator_core.install import door_install

    try:
        bin_dst = Path(door_bin) if door_bin is not None else settings_home() / "bin"
        record = json.loads(door_install.installed_provenance_path(bin_dst).read_text(encoding="utf-8"))
        want = (root / "coordinator_core" / "_engine_stamp").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return "absent or unreadable"
    have = record.get("engine_stamp") if isinstance(record, dict) else None
    where = f"{bin_dst}"
    if have and have == want:
        return f"current ({where}, stamp {have})"
    return f"stale ({where}, stamp {have or '<none>'}; target {want})"


def verify_engine_root(path, *, door_bin: Optional[Path] = None, door_bundle: Optional[Path] = None) -> Verdict:
    """Is `path` a real engine: stamped build, door attestation of its own shipped doors, readable git origin. Read-only.

    `door_bin` only feeds the installed-door report on `Verdict.installed_door`; it never refuses.
    """
    from coordinator_core.warm.skew import UnstampedEngineRootError, compute_client_token

    root = Path(path)
    reasons = []
    notes = []
    door = None
    installed = ""
    if not root.is_dir():
        return Verdict(False, str(root), "", (f"not a directory: {root}",))
    try:
        compute_client_token(root)
    except UnstampedEngineRootError as exc:
        reasons.append(f"no stamp: {exc}")
    else:
        if _door_attestation_required():
            door, why = _door_attestation(root, door_bundle)
            if why:
                reasons.append(why)
            installed = installed_door_report(root, door_bin)
        else:
            notes.append(DOOR_SKIPPED_NOTE)
    origin = _git_origin(root)
    if not origin:
        reasons.append(f"no readable git origin: git -C {root} remote get-url origin")
    return Verdict(not reasons, str(root), origin, tuple(reasons), tuple(notes), door, installed)


def verify_content_root(path) -> Verdict:
    """Is `path` an existing content checkout with a readable git origin. Read-only."""
    root = Path(path)
    if not root.is_dir():
        return Verdict(False, str(root), "", (f"not a directory: {root}",))
    origin = _git_origin(root)
    reasons = () if origin else (f"no readable git origin: git -C {root} remote get-url origin",)
    return Verdict(not reasons, str(root), origin, reasons)


def _registry_file(registry_dir) -> Path:
    return Path(registry_dir) / REGISTRY_FILE


def _local_value(registry_dir, key: str) -> str:
    """The value `registry.local.toml` holds for a dotted key, even when the path it names is dead; "" when unset.

    invariant: `ml_get` hides a value whose path no longer exists, which is exactly the stale
    content_root this mode must see and replace, so the file this mode writes is read directly.
    """
    import tomllib

    try:
        node = tomllib.loads(read_bytes_shared(_registry_file(registry_dir)).decode("utf-8"))
    except (OSError, ValueError):
        return ""
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    return node if isinstance(node, str) else ""


def plan_bind(
    engine_root, content_root, registry_dir, *, door_bin: Optional[Path] = None,
    door_bundle: Optional[Path] = None,
) -> BindPlan:
    """Verify both roots (refusing with `BindRefused`, writing nothing) and list which keys change.

    Doors are attested from the target engine root (or `door_bundle`); `door_bin` is only reported.

    The explicit engine root always wins: registry/mirror/sibling discovery is only reported
    as overridden, never consulted for the engine key.
    """
    if not Path(registry_dir).is_dir():
        raise BindRefused(
            f"machine-local registry dir {registry_dir} does not exist: "
            "set MACHINE_LOCAL_REGISTRY_DIR or the settings home to an existing dir"
        )
    engine_v = verify_engine_root(engine_root, door_bin=door_bin, door_bundle=door_bundle)
    content_v = verify_content_root(content_root)
    failures = [f"engine root {engine_v.root}: {r}" for r in engine_v.reasons]
    failures += [f"content root {content_v.root}: {r}" for r in content_v.reasons]
    if failures:
        raise BindRefused("refusing to bind, nothing written:\n  " + "\n  ".join(failures))

    plan = BindPlan(
        engine_root=engine_v.root, content_root=content_v.root,
        engine_origin=engine_v.origin, content_origin=content_v.origin,
        notes=list(engine_v.notes) + list(content_v.notes),
        door=engine_v.door, installed_door=engine_v.installed_door,
    )
    old_engine = _local_value(registry_dir, ENGINE_KEY)
    old_content = _local_value(registry_dir, CONTENT_KEY)
    if not old_engine or _norm(old_engine) != _norm(engine_v.root):
        plan.changes.append((ENGINE_KEY, old_engine, engine_v.root))
    if not old_content or _norm(old_content) != _norm(content_v.root):
        plan.changes.append((CONTENT_KEY, old_content, content_v.root))
        if old_content:
            plan.replaced_content_root = (old_content, content_v.root)
    candidates = [
        (f"{ENGINE_KEY} / engine_channel.checkout", old_engine),
        (MIRROR_KEY, _local_value(registry_dir, MIRROR_KEY)),
        ("sibling ../agent-klabauter", str(_REPO.parent / "agent-klabauter")),
    ]
    for label, value in candidates:
        if value and _norm(value) != _norm(engine_v.root):
            plan.overridden.append((label, value))
    return plan


def _backup_path(registry_dir, existed: bool) -> Path:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    base = f"{REGISTRY_FILE}{BACKUP_MARK}{stamp}"
    suffix = "" if existed else ABSENT_SUFFIX
    candidate = Path(registry_dir) / (base + suffix)
    n = 0
    while candidate.exists():
        n += 1
        candidate = Path(registry_dir) / f"{base}-{n}{suffix}"
    return candidate


def apply_bind(plan: BindPlan, registry_dir) -> Path:
    """Back up `registry.local.toml` byte-for-byte, then write each planned key through `ml_set`.

    Returns the backup path. A failed key write restores the backup and raises `BindRefused`.
    """
    from coordinator_core.install._shared import ml_set_with_reason

    target = _registry_file(registry_dir)
    existed = target.is_file()
    backup = _backup_path(registry_dir, existed)
    atomic_write_bytes(backup, read_bytes_shared(target) if existed else b"")
    for key, _old, new in plan.changes:
        ok, reason = ml_set_with_reason(key, new, plugin_root=_PLUGIN_ROOT, registry_dir=str(registry_dir))
        if not ok:
            try:
                undo_bind(backup, registry_dir)
            except BindRefused as undo_exc:
                raise BindRefused(
                    f"writing {key} failed and the restore from {backup} also failed "
                    f"({undo_exc}); restore by hand: {reason}"
                ) from undo_exc
            raise BindRefused(f"writing {key} failed; registry restored from {backup}: {reason}")
    return backup


def undo_bind(backup_path, registry_dir) -> None:
    """Restore `registry.local.toml` from the backup bytes, or delete it when the backup records it absent."""
    backup = Path(backup_path)
    if not backup.is_file():
        raise BindRefused(f"backup not found: {backup}")
    target = _registry_file(registry_dir)
    if backup.name.endswith(ABSENT_SUFFIX):
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    from coordinator_core.install._shared import ml_replace_registry

    try:
        backup_text = backup.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BindRefused(f"backup {backup} unreadable: {exc}") from exc

    ok, reason = ml_replace_registry(
        lambda _old: backup_text,
        removes_fn=lambda old: _keys_absent_from(old, backup_text),
        registry_dir=str(registry_dir),
        plugin_root=_PLUGIN_ROOT,
    )
    if not ok:
        raise BindRefused(f"restoring {target} from {backup} failed: {reason}")


def _keys_absent_from(current_text: str, backup_text: str) -> list:
    """Dotted leaf keys ``current_text`` holds that ``backup_text`` lacks: a restore drops them on purpose."""
    import tomllib

    def leaves(data: dict, prefix: str = "") -> set:
        out: set = set()
        for k, v in data.items():
            if isinstance(v, dict):
                out |= leaves(v, f"{prefix}{k}.")
            else:
                out.add(f"{prefix}{k}")
        return out

    try:
        return sorted(leaves(tomllib.loads(current_text)) - leaves(tomllib.loads(backup_text)))
    except tomllib.TOMLDecodeError:
        return []


def door_install_command(engine_root, door_bin: Optional[Path] = None) -> str:
    """The PowerShell command that installs the target engine's door; apply never writes door bytes."""
    from coordinator_core._settings_home import settings_home

    bin_dst = Path(door_bin) if door_bin is not None else settings_home() / "bin"
    installer = Path(engine_root) / "coordinator_core" / "install" / "door_install.py"
    return f'python "{installer}" --bin-dst "{bin_dst}" --engine-root "{engine_root}"'


def undo_command(backup_path) -> str:
    """The exact command that reverses an apply."""
    return f'python3 scripts/setup.py --bind-roots --undo "{backup_path}"'
