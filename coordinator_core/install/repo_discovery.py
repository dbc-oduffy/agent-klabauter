"""Zero-spawn discovery of fleet clones by `origin` remote, for unset or stale registry keys.

A clone is identified by its `[remote "origin"]` url, never by its directory name; the one
exception is a general-work clone with no origin, matched by the name `_general-work`. Reads
`.git` files and the machine-local registry only: no git spawn, no network, no recursive walk
(immediate children of each scan root).
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.hooks.session_start_cloud_focus import origin_slug

GENERAL_WORK_ROOT_KEY = "coordinator.general_work_root"
GENERAL_WORK_REPOS_KEY = "repos.general_work"
GENERAL_WORK_KEYS = (GENERAL_WORK_REPOS_KEY, GENERAL_WORK_ROOT_KEY)
_REPOS_PREFIX = "repos."


def _norm_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def remote_repo_name(clone: Path) -> str | None:
    """Repo name from `clone`'s origin url, or None (no origin; `.git` is a file)."""
    slug = origin_slug(clone)
    return slug[1] if slug else None


def declared_repo_keys() -> list[str]:
    """Root-namespace `repos.*` keys declared in the shared `registry.toml` layer."""
    import tomllib

    from coordinator_core import _settings_home
    from coordinator_core._fleet_names import _flatten
    from coordinator_core.shared_read import read_bytes_shared

    try:
        data = tomllib.loads(read_bytes_shared(_settings_home.machine_local_dir() / "registry.toml").decode("utf-8"))
    except (OSError, ValueError):
        return []
    return [k for k, _ in _flatten(data) if k.startswith(_REPOS_PREFIX)]


def wanted_for_keys(keys: list[str]) -> dict[str, str]:
    """Map each registry key to the repo name it expects (`repos.project_rag` -> `example_retrieval_repo`).

    `general-work` also feeds `coordinator.general_work_root`.
    """
    wanted = {k: k[len(_REPOS_PREFIX):] for k in keys if k.startswith(_REPOS_PREFIX)}
    if "repos.general_work" in wanted:
        wanted["coordinator.general_work_root"] = wanted["repos.general_work"]
    return wanted


def _scan_root(root: Path) -> list[tuple[str, Path, str]]:
    """(identity, clone, origin repo name) for each immediate child of `root` that is a named git clone."""
    try:
        children = sorted(p for p in Path(root).iterdir() if p.is_dir())
    except OSError:
        return []
    out: list[tuple[str, Path, str]] = []
    for child in children:
        if not (child / ".git").is_dir():
            continue
        name = remote_repo_name(child)
        if name:
            out.append((os.path.normcase(str(child.resolve())), child, name))
    return out


def find_clones(
    scan_roots: list[Path],
    wanted: dict[str, str],
    root_keys: dict[Path, str] | None = None,
) -> tuple[dict[str, Path], list[str]]:
    """Return (key -> clone path, ambiguous keys).

    A key whose repo name matches two distinct clones is registered for neither and
    listed as ambiguous. Names compare lower-cased with `-` as `_`. Each scan root is
    read under the per-mount bound; a root on a stalled mount is skipped. `root_keys`
    names the registry key behind a root for the stall WARN.
    """
    from coordinator_core.install.bounded_registry_path import touch_registry_path

    by_name: dict[str, list[Path]] = {}
    seen: set[str] = set()
    for root in scan_roots:
        key = (root_keys or {}).get(root, "scan-root")
        entries = touch_registry_path(key, str(root), lambda r=root: _scan_root(r), default=[])
        for ident, child, name in entries:
            if ident in seen:
                continue
            seen.add(ident)
            by_name.setdefault(_norm_name(name), []).append(child)
    found: dict[str, Path] = {}
    ambiguous: list[str] = []
    for key, repo in wanted.items():
        clones = by_name.get(_norm_name(repo), [])
        if len(clones) == 1:
            found[key] = clones[0]
        elif len(clones) > 1:
            ambiguous.append(key)
    return found, ambiguous


def discover_clones(scan_roots: list[Path], wanted: dict[str, str]) -> dict[str, Path]:
    """Key -> clone path for each wanted key with exactly one matching clone."""
    return find_clones(scan_roots, wanted)[0]


GENERAL_WORK_REMOTE_KEY = "coordinator.general_work_remote"
_REPO_HOME_KEY = "coordinator.repo_home"
_GENERAL_WORK_NAME = "general-work"
_GENERAL_WORK_DIRNAME = "_general-work"
_OWNER_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_SCP_REMOTE = re.compile(r"^(?:[^/@]+@)?([^/:]{2,}):(.*)$")


def is_mid_clone(clone: Path) -> bool:
    """True when `clone`'s `.git` shows a clone or checkout still in flight; reads files, spawns nothing."""
    git_dir = clone / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if next(iter((git_dir / "objects" / "pack").glob("tmp_pack_*")), None) is not None:
        return True
    if head.startswith("ref:"):
        ref = head[4:].strip()
        if not (git_dir / ref).is_file():
            try:
                packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
            except OSError:
                packed = ""
            if not any(line.rstrip().endswith(" " + ref) for line in packed.splitlines()):
                return True
    return not (git_dir / "index").is_file()


def origin_url(clone: Path) -> str | None:
    """The `[remote "origin"]` url in `clone/.git/config`, or None."""
    try:
        text = (clone / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_origin = stripped.replace(" ", "") == '[remote"origin"]'
            continue
        name, sep, value = stripped.partition("=")
        if in_origin and sep and name.strip() == "url":
            return value.strip() or None
    return None


def normalize_remote(url: str) -> str:
    """One spelling for https, ssh, scp and `owner/repo` forms: lower-case host, no trailing `/` or `.git`."""
    text = url.strip().rstrip("/")
    if text.lower().endswith(".git"):
        text = text[:-4].rstrip("/")
    if "://" in text:
        scheme, _, rest = text.partition("://")
        if scheme.lower() == "file":
            return text
        host, _, path = rest.partition("/")
        host = host.rpartition("@")[2].partition(":")[0]
        return f"{host.lower()}/{path}"
    scp = _SCP_REMOTE.match(text)
    if scp:
        return f"{scp.group(1).lower()}/{scp.group(2).lstrip('/')}"
    if _OWNER_REPO.match(text) and not text.startswith("."):
        return f"github.com/{text}"
    return text


def engine_checkout() -> Path:
    """The checkout this engine package runs from."""
    return Path(__file__).resolve().parents[2]


def _is_general_work_clone(child: Path, remote: str) -> bool:
    if not (child / ".git").is_dir():
        return False
    url = origin_url(child)
    if url is None:
        if child.name != _GENERAL_WORK_DIRNAME:
            return False
        return next(iter((child / ".git" / "objects" / "pack").glob("tmp_pack_*")), None) is None
    if remote:
        matches = normalize_remote(url) == normalize_remote(remote)
    else:
        matches = _norm_name(normalize_remote(url).rpartition("/")[2]) == _norm_name(_GENERAL_WORK_NAME)
    return matches and not is_mid_clone(child)


def _scan_general_work(root: Path, remote: str) -> list[Path]:
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    found = []
    for child in children:
        try:
            if child.is_dir() and _is_general_work_clone(child, remote):
                found.append(child)
        except OSError:
            continue
    return found


def find_general_work_checkouts(remote: str, scan_roots: list[Path]) -> list[Path]:
    """Distinct general-work clones among the immediate children of `scan_roots`."""
    from coordinator_core.install.bounded_registry_path import touch_registry_path

    seen: dict[str, Path] = {}
    for root in scan_roots:
        for child in touch_registry_path(
            "scan-root", str(root), lambda r=root: _scan_general_work(r, remote), default=[]
        ):
            seen.setdefault(os.path.normcase(str(child.resolve())), child)
    return list(seen.values())


@dataclass(frozen=True)
class GeneralWorkState:
    """Where the general-work root stands after any adoption.

    `root` is the registered checkout, None when there is none. `matches` are unregistered checkouts
    found on the box. `registrable` is False when a set key names a folder that must not be replaced
    (it exists, or its parent is missing). `adopted` is the folder newly registered by discovery.
    """

    root: Path | None
    registered: str = ""
    matches: tuple[Path, ...] = ()
    adopted: Path | None = None
    registrable: bool = True
    searched_by_name: bool = False


def _is_checkout(value: str) -> bool:
    return bool(value) and (Path(value) / ".git").exists()


def _replaceable(value: str) -> bool:
    return not value or (not Path(value).exists() and Path(value).parent.is_dir())


def unreadable_registry(*, absent_is_empty: bool = False) -> str | None:
    """Why the machine-local registry cannot be read, or None when it can.

    A settings home with no registry file is a reason unless `absent_is_empty` (setup, which may
    write the first file).
    """
    from coordinator_core import machine_resolver

    primary = machine_resolver.registry_dir()
    if not absent_is_empty and not any((primary / name).is_file() for name in machine_resolver.REGISTRY_LAYER_FILES):
        return f"no registry file in {primary}"
    concern_files = [f"{c}{suffix}" for c in ("coordinator", "repos") for suffix in (".toml", ".local.toml")]
    for directory in machine_resolver.registry_dirs_checked():
        for name in (*machine_resolver.REGISTRY_LAYER_FILES, *concern_files):
            if machine_resolver._read_registry_file_strict(directory / name) is None:
                return f"{directory / name} does not parse"
    return None


def resolve_general_work(
    registry_get: Callable[[str], str | None],
    registry_set: Callable[[str, str], None],
    merged: Mapping[str, object],
) -> GeneralWorkState:
    """Find the general-work checkout on this box and register it under both keys where allowed.

    The caller must first have established that the registry is readable. Never creates a folder.
    """
    keys = (GENERAL_WORK_ROOT_KEY, GENERAL_WORK_REPOS_KEY)
    values = {k: str(registry_get(k) or "").strip() for k in keys}

    def register(target: Path) -> bool:
        written = False
        for key, value in values.items():
            if value != str(target) and not _is_checkout(value) and _replaceable(value):
                try:
                    registry_set(key, str(target))
                except (OSError, ValueError):
                    continue
                written = True
        return written

    for key in keys:
        if _is_checkout(values[key]):
            register(Path(values[key]))
            return GeneralWorkState(Path(values[key]), registered=values[key])

    registered = values[GENERAL_WORK_ROOT_KEY] or values[GENERAL_WORK_REPOS_KEY]
    roots: list[Path] = []
    repo_home = str(registry_get(_REPO_HOME_KEY) or "").strip()
    if repo_home:
        roots.append(Path(repo_home))
    for key, value in merged.items():
        if key.startswith(_REPOS_PREFIX) and str(value or "").strip():
            checkout = Path(str(value).strip())
            if checkout.is_absolute() and checkout.parent != checkout:
                roots.append(checkout.parent)
    roots += [engine_checkout().parent, Path.home()]
    remote = str(registry_get(GENERAL_WORK_REMOTE_KEY) or "").strip()
    matches = find_general_work_checkouts(remote, list(dict.fromkeys(roots)))
    registrable = all(_replaceable(v) for v in values.values())
    if registrable and len(matches) == 1:
        adopted = matches[0] if register(matches[0]) else None
        return GeneralWorkState(matches[0], registered=str(matches[0]), adopted=adopted)
    return GeneralWorkState(
        None, registered=registered, matches=tuple(matches), registrable=registrable,
        searched_by_name=not remote,
    )
