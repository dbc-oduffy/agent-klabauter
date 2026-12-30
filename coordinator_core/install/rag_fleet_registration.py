"""Disk-only detector and plan for registering the fleet's repos with example-retrieval-repo.

Registration and indexing run through example-retrieval-repo's own CLI under its pinned
interpreter. The extractor install targets that interpreter and `coordinator.python`.
This module only reads (machine-local keys, example-retrieval-repo's `projects.json`, a
depth-capped extension census) and starts no process; it never writes rag's store.
`detect_example_retrieval_repo()` returning None means the caller stays silent.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from coordinator_core._settings_home import settings_home
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

#: Structural producers needing no SCIP build and no embed model.
LITE_PRODUCERS = (
    "structural_index_lite_python,structural_index_treesitter,structural_index_typescript,"
    "doc_links_producer"
)
INDEX_HOST_ROLE_KEY = "remote_serving.role"
RUNNER_LOCK_NAME = "runner.lock"
_BIRTH_TOLERANCE_S = 2.0
_GUARD_WAIT_S = 10.0
EXTRACTOR_PACKAGE_REL = Path("packaging") / "symbol-extract"
_CENSUS_MAX_DEPTH = 4
_CENSUS_MAX_FILES = 4000
_SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "Saved", "Intermediate", "scratch",
     ".project-rag", "dist", "build", ".pytest_cache"}
)
#: Extension -> language for languages the tree-sitter extractor serves (Python is native to rag).
_EXTRACTOR_LANGUAGES = {
    ".ts": "typescript", ".tsx": "typescript", ".js": "javascript", ".jsx": "javascript",
    ".cpp": "cpp", ".cc": "cpp", ".h": "cpp", ".hpp": "cpp", ".c": "c", ".cs": "csharp",
    ".rs": "rust", ".go": "go", ".java": "java", ".ps1": "powershell", ".psm1": "powershell",
}
_NATIVE_LANGUAGES = {".py": "python"}


@dataclass(frozen=True)
class RagInstall:
    """A usable example-retrieval-repo: its checkout root and pinned interpreter."""

    root: Path
    interpreter: str


def detect_example_retrieval_repo() -> RagInstall | None:
    """The example-retrieval-repo on this box, or None when `repos.project_rag` is unset, its root
    is missing, or no pinned interpreter resolves."""
    try:
        from coordinator_core.install.provisioned_interpreter import resolve_provisioned_interpreter

        resolved = resolve_provisioned_interpreter()
    except Exception:  # noqa: BLE001 -- detection never raises; absence is silent
        return None
    if not resolved.path or not resolved.example_retrieval_repo_root:
        return None
    root = Path(resolved.example_retrieval_repo_root)
    if not root.is_dir():
        return None
    return RagInstall(root=root, interpreter=resolved.path)


def _canon(path: str | Path) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except OSError:
        return Path(path).expanduser()


def fleet_repo_roots() -> dict[str, Path]:
    """Slug -> root for every existing machine-local `repos.*` checkout, one entry per
    distinct directory (first key wins), example-retrieval-repo's own repo included."""
    try:
        from coordinator_core import machine_resolver

        flat = machine_resolver.merged_flat_registry()
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, Path] = {}
    seen: set[Path] = set()
    for key, value in flat.items():
        if not key.startswith("repos.") or "." in key[6:] or not isinstance(value, str) or not value.strip():
            continue
        root = _canon(value.strip())
        if root in seen or not root.is_dir():
            continue
        seen.add(root)
        out[key[6:]] = root
    return out


def _registry_path() -> Path:
    override = os.environ.get("PROJECT_RAG_REGISTRY_PATH")
    if override:
        return Path(override).expanduser()
    data_home = os.environ.get("PROJECT_RAG_DATA_HOME", "").strip()
    base = Path(data_home) if data_home else settings_home() / "project-rag"
    return base / "projects.json"


def registered_roots(rag: RagInstall) -> set[Path]:
    """Roots in example-retrieval-repo's `projects.json` (`sources[].path`); missing or unreadable => empty."""
    try:
        data = json.loads(_registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    sources = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(sources, list):
        return set()
    return {
        _canon(s["path"]) for s in sources if isinstance(s, dict) and isinstance(s.get("path"), str) and s["path"]
    }


def unregistered_repos(rag: RagInstall) -> list[tuple[str, Path]]:
    """Fleet repos absent from the registry: one JSON read, no subprocess."""
    registered = registered_roots(rag)
    return [(slug, root) for slug, root in fleet_repo_roots().items() if root not in registered]


def remedy_line(slug: str) -> str:
    """Runnable one-line defect report for an unregistered repo."""
    return f"unregistered with example-retrieval-repo: {slug} — fix: python scripts/setup.py"


def fleet_languages(roots) -> set[str]:
    """Languages found by a depth-capped, file-capped extension walk (no git spawn)."""
    found: set[str] = set()
    table = {**_NATIVE_LANGUAGES, **_EXTRACTOR_LANGUAGES}
    for root in roots:
        seen_files = 0
        base_depth = len(Path(root).parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base_depth >= _CENSUS_MAX_DEPTH:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                seen_files += 1
                lang = table.get(os.path.splitext(name)[1].lower())
                if lang:
                    found.add(lang)
            if seen_files >= _CENSUS_MAX_FILES:
                break
    return found


def _configured_coordinator_python() -> str | None:
    """`COORDINATOR_PYTHON`, else machine-local `coordinator.python`, read in-process."""
    try:
        from coordinator_core import pyresolve

        return pyresolve.pinned_python_bin_in_process()
    except Exception:  # noqa: BLE001 -- an unreadable registry means no configured pin
        return None


def _extractor_targets(rag: RagInstall) -> list[str]:
    """Distinct target interpreters, compared by absolute path: a venv's python is a
    symlink to its base yet holds different packages, so symlinks are not resolved."""
    targets: dict[str, str] = {}
    for pin in (rag.interpreter, _configured_coordinator_python()):
        if not pin:
            continue
        path = os.path.expanduser(pin)
        if os.path.basename(path) == path:
            path = shutil.which(path) or path
        targets.setdefault(os.path.normcase(os.path.abspath(path)), path)
    return list(targets.values())


def extractor_install_argv(rag: RagInstall, languages: set[str] | None = None) -> list[list[str]] | None:
    """One `[target, -m, pip, install, <rag>/packaging/symbol-extract[tree-sitter]]` per target
    interpreter, or None when no fleet language needs it. The worker probes each target and
    runs only the installs for those lacking `symbol_extract`."""
    langs = fleet_languages(fleet_repo_roots().values()) if languages is None else languages
    if not langs & set(_EXTRACTOR_LANGUAGES.values()):
        return None
    package = f"{rag.root / EXTRACTOR_PACKAGE_REL}[tree-sitter]"
    return [[target, "-m", "pip", "install", package] for target in _extractor_targets(rag)]


def registration_plan(rag: RagInstall) -> dict:
    """JSON-serialisable plan for the detached worker: roots, register/index argv per root,
    and the per-interpreter extractor argvs (or None)."""
    roots = fleet_repo_roots()
    cli = [rag.interpreter, str(rag.root / "project_rag_cli.py"), "index"]
    return {
        "rag_root": str(rag.root),
        "interpreter": rag.interpreter,
        "roots": {slug: str(root) for slug, root in roots.items()},
        "register_argv": {
            slug: cli + ["--register-only", "--project-root", str(root)] for slug, root in roots.items()
        },
        "index_argv": {
            slug: cli + ["--project-root", str(root), "--non-interactive", f"--producers={LITE_PRODUCERS}"]
            for slug, root in roots.items()
        },
        # `index --non-interactive` refuses without `--kind`; detecting it spawns, so the worker
        # probes `<module_prefix>_core.project_type` and appends the kind to each index_argv.
        "index_needs_kind": True,
        "index_host": is_index_host(),
        "module_prefix": "project_rag",
        "extractor_argvs": extractor_install_argv(rag, fleet_languages(roots.values())),
    }


def is_index_host(flat: dict | None = None) -> bool:
    """True only when the machine registry says `remote_serving.role` is `host`; any other
    value, a missing key or an unreadable registry is a pull-only box."""
    if flat is None:
        try:
            from coordinator_core import machine_resolver

            flat = machine_resolver.merged_flat_registry()
        except Exception:  # noqa: BLE001 -- unknown role reads as client
            return False
    value = flat.get(INDEX_HOST_ROLE_KEY)
    return isinstance(value, str) and value.strip().lower() == "host"


def _lock_path(work_dir: str | Path) -> Path:
    return Path(work_dir) / RUNNER_LOCK_NAME


def _read_lock(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
        return None
    return data


def _holder_live(holder: dict) -> bool:
    from coordinator_core.ops import engine_children

    pid = holder["pid"]
    if not engine_children._alive(pid):
        return False
    birth = holder.get("birth")
    live = engine_children.process_birth(pid)
    if isinstance(birth, (int, float)) and birth and live is not None:
        return abs(live - float(birth)) <= _BIRTH_TOLERANCE_S
    return True


def _self_record(owner: str | None) -> dict:
    from coordinator_core.ops import engine_children

    pid = os.getpid()
    birth = engine_children.process_birth(pid)
    default_owner = f"{pid}:{birth:.3f}" if birth is not None else f"{pid}:0"
    return {"pid": pid, "birth": birth, "owner": owner or default_owner}


def live_runner(work_dir: str | Path) -> int | None:
    """Pid of the registration runner holding `work_dir/runner.lock`, or None when there is
    no lock or its holder is dead (a pid-reuse birth mismatch counts as dead)."""
    holder = _read_lock(_lock_path(work_dir))
    if holder is None or not _holder_live(holder):
        return None
    return holder["pid"]


def acquire_runner_lock(work_dir: str | Path, owner: str | None = None) -> bool:
    """Take `work_dir/runner.lock` (`{pid, birth, owner}`); False while a live holder exists.

    A dead or pid-reused holder is reaped through `engine_children.reap_owner` and replaced
    atomically. Takers are serialised by an OS lock on `runner.lock.guard`, released by the
    kernel if its holder dies."""
    from coordinator_core import locked_write

    path = _lock_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    guard, state = locked_write._guard_acquire(path.with_name(f"{RUNNER_LOCK_NAME}.guard"), _GUARD_WAIT_S)
    if state == "busy":
        return False
    try:
        return _take_runner_lock(path, owner)
    finally:
        locked_write._guard_release(guard)


def _take_runner_lock(path: Path, owner: str | None) -> bool:
    record = _self_record(owner)
    payload = json.dumps(record)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        return True
    holder = _read_lock(path)
    if holder is not None and _holder_live(holder):
        return False
    if holder is not None and isinstance(holder.get("owner"), str) and holder["owner"]:
        from coordinator_core.ops import engine_children

        engine_children.reap_owner(holder["owner"])
    tmp = path.with_name(f"{RUNNER_LOCK_NAME}.{os.getpid()}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    after = _read_lock(path)
    return after is not None and after["pid"] == os.getpid()


def release_runner_lock(work_dir: str | Path) -> None:
    """Delete `work_dir/runner.lock` only when this process holds it."""
    path = _lock_path(work_dir)
    holder = _read_lock(path)
    if holder is not None and holder["pid"] == os.getpid():
        try:
            path.unlink()
        except OSError:
            pass


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="rag-fleet-registration",
    source_module="coordinator_core.install.rag_fleet_registration",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/rag-fleet-registration/runner.lock",
                    reason=(
                        "acquire_runner_lock(): with its .guard and .tmp siblings, in the caller's work_dir; "
                        "release_runner_lock() deletes it. The plan and status files belong to the callers."
                    ),
                ),
            ),
        ),
    ),
)
