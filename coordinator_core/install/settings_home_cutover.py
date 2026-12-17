"""Per-box cutover of the settings home from its legacy directory name to `.agent-coordinator-settings`.

    python3 -m coordinator_core.install.settings_home_cutover check|apply|undo [--dry-run]

`check` (the default verb) is read-only: it prints every holder of the legacy path and exits 0 (moved,
clean), 1 (an owned holder, or legacy content beside the new directory, remains) or 3 (not moved).
`apply` refuses until the INSTALLED engine resolves the new name, journals byte-exact backups outside the
directory, quiesces the named agents and warm engines, renames, rewrites holders by exact path component,
re-registers, and runs `check`; any failure after the journal is written calls `undo`. `undo` restores from
the journal. No verb leaves a link, junction or alias at the legacy path.
`apply` refuses up front (`RESTART pid N ...`) for each live process whose command names the legacy path
or whose working directory lies inside it (read in process on macOS, /proc on Linux, not read on Windows);
a process that only holds it in its environment is tolerated, and what it recreates after the rename is
folded into the new directory.
A file inside a git working tree under the home is reported (`git-tree`, not owned) and never rewritten.
`apply` carries the Claude and Codex per-project folders keyed by the encoded legacy path to the new
encoding, journaled so `undo` restores them.

Exit codes: 0 ok; 1 owned holder remains (check); 2 refused, nothing changed; 3 not moved (check);
4 apply failed and was undone; 5 apply or undo left something behind (named in the output).

Stdlib plus engine helpers; the legacy spelling lives here as the migration source and in
`coordinator_core._settings_home` as the resolver's read-only fallback.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core import proc_read
from coordinator_core._settings_home import SETTINGS_DIR_NAME, home_dir
from coordinator_core.install import key_ref_report, owned_service_lifecycle, owned_services
from coordinator_core.install.write_surface import ShapedClause, WriteSurfaceDeclaration, WriteSurfaceEntry

SOURCE_DIR_NAME = ".coordinator-claude-settings"
JOURNAL_DIR_NAME = ".settings-home-cutover"

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="settings-home-cutover",
    source_module="coordinator_core.install.settings_home_cutover",
    clauses=(
        ShapedClause(
            discovered_by="_rename / undo (Ctx.old, Ctx.new)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<home>/" + SOURCE_DIR_NAME,
                reason="apply renames the legacy settings directory to the new name; undo renames it back",
            ),
        ),
        ShapedClause(
            discovered_by="_save_journal / _backup_all (Ctx.journal_dir)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<home>/" + JOURNAL_DIR_NAME,
                reason="the cutover journal, byte-exact backups and set-aside copies undo restores from",
            ),
        ),
        ShapedClause(
            discovered_by="_rewrite (journal files)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<each-holder-file-naming-the-legacy-path>",
                reason="rewrites the legacy path component to the new name in every file that holds it",
            ),
        ),
        ShapedClause(
            discovered_by="_set_value (journal values)",
            entry_template=WriteSurfaceEntry(
                kind="os-env-var",
                key="<each-env-value-naming-the-legacy-path>",
                reason="launchctl setenv (macOS) or HKCU Environment (Windows) values naming the legacy path",
            ),
        ),
        ShapedClause(
            discovered_by="_carry_projects / _restore_projects (_project_roots)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<home>/.claude/projects/<encoded-legacy-path>*",
                reason="apply renames per-project folders keyed by the encoded legacy path to the new encoding; undo renames them back",
            ),
        ),
        ShapedClause(
            discovered_by="_carry_projects / _restore_projects (_project_roots)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<home>/.codex/<encoded-legacy-path>* and <home>/.codex/projects/<encoded-legacy-path>*",
                reason="the Codex roots _project_roots scans; folders keyed by the encoded legacy path are renamed like the Claude ones",
            ),
        ),
    ),
)

EXIT_OK, EXIT_DIRTY, EXIT_REFUSED, EXIT_UNMOVED, EXIT_UNDONE, EXIT_STUCK = 0, 1, 2, 3, 4, 5

_SETTLE_ATTEMPTS = 3
_SETTLE_PAUSE = 0.25

CHECK_SPAWN_BOUND = 5
APPLY_FIXED_SPAWNS = 2 * CHECK_SPAWN_BOUND + 1

_OLD = re.compile(r"(?<![\w.\-])" + re.escape(SOURCE_DIR_NAME) + r"(?![\w.\-])")
_NEW = re.compile(r"(?<![\w.\-])" + re.escape(SETTINGS_DIR_NAME) + r"(?![\w.\-])")
_OLD_BYTES = SOURCE_DIR_NAME.encode()
_CMD_OPT = re.compile(r'command="((?:\\.|[^"\\])*)"')
_RELAY_SCRIPTS = ("unimatrix-file-relay.py", "unimatrix-relay.py")
_FLEET_TASKS = {"CoordinatorPruner", "CoordinatorHostSampler", "UnimatrixAutolink"}

_TEXT_SUFFIXES = {
    ".json", ".toml", ".yaml", ".yml", ".cfg", ".ini", ".conf", ".env", ".sh", ".zsh", ".bash",
    ".cmd", ".bat", ".ps1", ".plist", ".xml", ".txt", ".md", ".py",
}
_SKIP_DIRS = {
    "logs", "log", "backups", "backup", ".git", "node_modules", "__pycache__", ".coordinator-venv",
    "venv", ".venv", "indexes", "cache", "caches", "tmp", "scratch",
    "index-clones", "addon-build", "engine-records",
}
_SKIP_NAME = re.compile(r"\.bak|\.log$|\.jsonl$|\.sqlite|\.db$|~$")
_MAX_FILE_BYTES = 256 * 1024
_MAX_SCAN_FILES = 300_000
_MAX_SCAN_REPOS = 5_000
_RC_NAMES = (".zshrc", ".zprofile", ".zshenv", ".bashrc", ".bash_profile", ".profile")
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_ENV_KEY = "Environment"


class CutoverError(RuntimeError):
    """A step failed; the message names what and where."""


@dataclasses.dataclass
class Holder:
    kind: str
    where: str
    detail: str
    owned: bool
    data: dict = dataclasses.field(default_factory=dict)


def _real_run(argv, env=None, timeout=30, input=None) -> "subprocess.CompletedProcess":
    from coordinator_core.win_portability import no_console_creationflags

    return subprocess.run(
        argv, capture_output=True, text=True, env=env, timeout=timeout, input=input, **no_console_creationflags()
    )


@dataclasses.dataclass
class Ctx:
    """Everything the tool touches outside the directory, injectable so tests drive a scratch base."""

    base: Path
    env: dict
    platform: str
    out: Any
    run: Callable = _real_run
    winreg: Any = None
    uid: Optional[int] = None
    hooks: dict = dataclasses.field(default_factory=dict)
    spawned: list = dataclasses.field(default_factory=list)
    clock: Callable = time.time
    scan_capped: bool = False

    @property
    def old(self) -> Path:
        return self.base / SOURCE_DIR_NAME

    @property
    def new(self) -> Path:
        return self.base / SETTINGS_DIR_NAME

    @property
    def journal_dir(self) -> Path:
        return self.base / JOURNAL_DIR_NAME

    def say(self, line: str) -> None:
        self.out.write(line + "\n")

    def hook(self, name: str, *args) -> Any:
        fn = self.hooks.get(name)
        return fn(self, *args) if fn else None


def default_ctx(out=None) -> Ctx:
    winreg = None
    if sys.platform == "win32":
        import winreg as _winreg

        winreg = _winreg
    uid = os.getuid() if hasattr(os, "getuid") else None
    return Ctx(
        base=home_dir(), env=dict(os.environ), platform=sys.platform, out=out or sys.stdout,
        winreg=winreg, uid=uid,
    )


def _spawn(ctx: Ctx, argv, env=None, timeout=30, input=None) -> Any:
    ctx.spawned.append(list(argv))
    try:
        if input is not None:
            return ctx.run(argv, env=env, timeout=timeout, input=input)
        return ctx.run(argv, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _has_content(path: Path) -> bool:
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except OSError:
        return False


def _under(path: Path, root: Path) -> bool:
    try:
        Path(os.path.normcase(str(path))).relative_to(Path(os.path.normcase(str(root))))
        return True
    except ValueError:
        return False


def _swap_text(text: str) -> str:
    return _OLD.sub(SETTINGS_DIR_NAME, text)


def _walk_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return _swap_text(obj)
    if isinstance(obj, list):
        return [_walk_strings(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _walk_strings(v) for k, v in obj.items()}
    return obj


def _split_key_line(line: str) -> Optional[tuple]:
    m = _CMD_OPT.search(line)
    if not m:
        return None
    return line[: m.start(1)], m.group(1), line[m.end(1):]


def _is_relay_command(command: str) -> bool:
    return any(s in command for s in _RELAY_SCRIPTS)


def _rewrite_key_line(line: str) -> str:
    parts = _split_key_line(line)
    if parts and _is_relay_command(parts[1]) and _OLD.search(parts[1]):
        return parts[0] + _swap_text(parts[1]) + parts[2]
    return line


def _rewrite_keys(data: bytes) -> bytes:
    """Replace the legacy component only inside the forced command of a relay line; verify the rest is byte-identical."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CutoverError(f"authorized_keys is not utf-8: {exc}") from exc
    before_lines = text.splitlines(keepends=True)
    after_lines = [
        line if line.lstrip().startswith("#") else _rewrite_key_line(line) for line in before_lines
    ]
    for b, a in zip(before_lines, after_lines):
        if a == b:
            continue
        pb, pa = _split_key_line(b), _split_key_line(a)
        if not (pb and pa and pb[0] == pa[0] and pb[2] == pa[2] and pa[1] == _swap_text(pb[1])):
            raise CutoverError("authorized_keys rewrite changed more than the forced-command path")
    if len(before_lines) != len(after_lines):
        raise CutoverError("authorized_keys line count changed")
    return "".join(after_lines).encode("utf-8")


def _transform(kind: str, data: bytes) -> bytes:
    if kind == "keys":
        return _rewrite_keys(data)
    if kind == "plist" and data[:8] == b"bplist00":
        obj = plistlib.loads(data)
        swapped = _walk_strings(obj)
        return data if swapped == obj else plistlib.dumps(swapped, fmt=plistlib.FMT_BINARY)
    text = data.decode("utf-8", "surrogateescape")
    return _swap_text(text).encode("utf-8", "surrogateescape")


def _walk_strings_back(obj: Any) -> Any:
    if isinstance(obj, str):
        return _NEW.sub(SOURCE_DIR_NAME, obj)
    if isinstance(obj, list):
        return [_walk_strings_back(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _walk_strings_back(v) for k, v in obj.items()}
    return obj


def _swap_back_key_line(line: str) -> str:
    parts = _split_key_line(line)
    if parts and _is_relay_command(parts[1]) and _NEW.search(parts[1]):
        return parts[0] + _NEW.sub(SOURCE_DIR_NAME, parts[1]) + parts[2]
    return line


def _swap_back(kind: str, data: bytes) -> bytes:
    """The inverse of `_transform`: the new home component becomes the legacy one, by the same kind rules."""
    if kind == "keys":
        text = data.decode("utf-8", "surrogateescape")
        return "".join(
            line if line.lstrip().startswith("#") else _swap_back_key_line(line)
            for line in text.splitlines(keepends=True)
        ).encode("utf-8", "surrogateescape")
    if kind == "plist" and data[:8] == b"bplist00":
        obj = plistlib.loads(data)
        swapped = _walk_strings_back(obj)
        return data if swapped == obj else plistlib.dumps(swapped, fmt=plistlib.FMT_BINARY)
    text = data.decode("utf-8", "surrogateescape")
    return _NEW.sub(SOURCE_DIR_NAME, text).encode("utf-8", "surrogateescape")


def _count_refs(kind: str, data: bytes) -> int:
    if _OLD_BYTES not in data and kind != "plist":
        return 0
    if kind == "plist" and data[:8] == b"bplist00":
        try:
            obj = plistlib.loads(data)
        except Exception:
            return 0
        return 0 if _walk_strings(obj) == obj else 1
    text = data.decode("utf-8", "surrogateescape")
    if kind == "keys":
        return sum(
            len(_OLD.findall(line)) - len(_OLD.findall(_rewrite_key_line(line)))
            for line in text.splitlines(keepends=True) if not line.lstrip().startswith("#")
        )
    return len(_OLD.findall(text))


def _ambiguous_key_refs(data: bytes) -> int:
    """References in authorized_keys lines the rewrite would leave as they are (not a relay forced command)."""
    text = data.decode("utf-8", "surrogateescape")
    return sum(
        len(_OLD.findall(_rewrite_key_line(line)))
        for line in text.splitlines(keepends=True) if not line.lstrip().startswith("#")
    )


def _in_git_tree(root: Path, directory: Path, cache: dict) -> bool:
    """True when `directory` or an ancestor strictly below `root` holds a `.git` entry (directory or file); never looks at or above `root`."""
    key = str(directory)
    if key in cache:
        return cache[key]
    if directory == root or directory.parent == directory:
        res = False
    else:
        res = os.path.lexists(directory / ".git") or _in_git_tree(root, directory.parent, cache)
    cache[key] = res
    return res


def _git_root(root: Path, directory: Path, cache: dict) -> Optional[Path]:
    """The nearest directory at or above `directory`, strictly below `root`, that holds a `.git` entry; None when there is none."""
    key = str(directory)
    if key in cache:
        return cache[key]
    if directory == root or directory.parent == directory:
        res = None
    elif os.path.lexists(directory / ".git"):
        res = directory
    else:
        res = _git_root(root, directory.parent, cache)
    cache[key] = res
    return res


def _file_candidates(ctx: Ctx, root: Path) -> list:
    b = ctx.base
    found: list = []
    agents = b / "Library" / "LaunchAgents"
    if agents.is_dir():
        found += [("plist", p) for p in sorted(agents.glob("*.plist"))]
    units = b / ".config" / "systemd" / "user"
    if units.is_dir():
        found += [("text", p) for p in sorted(units.iterdir()) if p.is_file() and p.suffix in (".service", ".timer")]
    found += [("text", b / n) for n in _RC_NAMES]
    found += [
        ("text", b / ".codex" / "hooks.json"), ("text", b / ".codex" / "config.toml"),
        ("text", b / ".claude" / "settings.json"), ("text", b / ".ssh" / "config"),
    ]
    found.append(("keys", b / ".ssh" / "authorized_keys"))
    program_data = ctx.env.get("ProgramData")
    if program_data:
        found.append(("keys", Path(program_data) / "ssh" / "administrators_authorized_keys"))
    if root.is_dir() and not os.path.islink(root):
        count = 0
        git_cache: dict = {}
        root_cache: dict = {}
        repo_counts: dict = {}
        pruned: set = set()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
            repo = _git_root(root, Path(dirpath), root_cache)
            if repo is not None and repo in pruned:
                dirnames[:] = []
                continue
            for name in filenames:
                p = Path(dirpath) / name
                if _SKIP_NAME.search(name):
                    continue
                if p.suffix.lower() not in _TEXT_SUFFIXES and not (p.suffix == "" and p.parent.name == "bin"):
                    continue
                if repo is not None:
                    if repo not in repo_counts and len(repo_counts) >= _MAX_SCAN_REPOS:
                        ctx.scan_capped = True
                        ctx.say(f"WARNING: scan capped at {_MAX_SCAN_REPOS} git repos under {root}; later repos are not checked")
                        return found
                    repo_counts[repo] = repo_counts.get(repo, 0) + 1
                    if repo_counts[repo] > _MAX_SCAN_FILES:
                        pruned.add(repo)
                        dirnames[:] = []
                        found.append(("git-tree-root", repo))
                        break
                    found.append(("git-tree", p))
                    continue
                count += 1
                if count > _MAX_SCAN_FILES:
                    ctx.scan_capped = True
                    ctx.say(f"WARNING: scan capped at {_MAX_SCAN_FILES} files under {root}; later files are not checked")
                    return found
                found.append(("plist" if p.suffix == ".plist" else "text", p))
    return found


def _read_small(path: Path) -> Optional[bytes]:
    try:
        limit = 4 * 1024 * 1024 if path.name.endswith("authorized_keys") else _MAX_FILE_BYTES
        if not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _blob_ids(data: bytes) -> list:
    """Git blob ids of `data` as it is and with CRLF folded to LF."""
    return [hashlib.sha1(b"blob %d\0" % len(v) + v).hexdigest() for v in (data, data.replace(b"\r\n", b"\n"))]


def _default_source_clones(ctx: Ctx) -> list:
    """The engine checkout, then the published engine mirror and the DoE content root when they resolve."""
    from coordinator_core.warm.engine_root import current_engine_clone

    clones = [current_engine_clone()]
    try:
        from coordinator_core.engine_root import published_engine_mirror_path

        published = published_engine_mirror_path()
        if published:
            clones.append(published)
    except Exception:  # noqa: BLE001 -- an optional extra source; the engine checkout still answers
        pass
    marker = ctx.new / "machine-local" / ".coordinator-content-root"
    try:
        content_root = marker.read_text(encoding="utf-8").strip()
        if content_root:
            clones.append(content_root)
    except OSError:
        pass
    return clones


def _snapshot_shipped(path: Path) -> bool:
    """A file inside a directory carrying SERVE_SNAPSHOT.json is a frozen, commit-pinned install of shipped source."""
    return any((parent / "SERVE_SNAPSHOT.json").is_file() for parent in Path(path).parents)


def _objects_dir(clone: str) -> Optional[str]:
    """The object store of a clone, a linked worktree or a bare repo; None when there is none."""
    root = Path(clone)
    dot = root / ".git"
    if dot.is_file():
        try:
            line = dot.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not line.startswith("gitdir:"):
            return None
        gitdir = (root / line[len("gitdir:"):].strip()).resolve()
        common = gitdir / "commondir"
        try:
            gitdir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve() if common.is_file() else gitdir
        except OSError:
            return None
        dot = gitdir
    elif not dot.is_dir():
        dot = root
    objects = dot / "objects"
    return str(objects) if objects.is_dir() else None


def _shipped_blobs(ctx: Ctx, files: Any) -> set:
    """The paths among `files` (a {path: bytes} map, or paths read here) that are shipped source, never a holder: bytes, raw
    or CRLF-folded, that are a git blob a source clone holds, or a file inside a serve snapshot. One `git cat-file
    --batch-check` spawn in the engine checkout, with every other source clone's object store as an alternate; any failure
    leaves only the snapshots."""
    if not isinstance(files, dict):
        files = {p: _read_small(Path(p)) for p in files}
    files = {p: d for p, d in files.items() if d is not None}
    if not files:
        return set()
    shipped = {p for p in files if _snapshot_shipped(Path(p))}
    paths = [p for p in files if p not in shipped]
    if not paths:
        return shipped
    try:
        fn = ctx.hooks.get("engine_clone")
        found = fn(ctx) if fn else _default_source_clones(ctx)
    except Exception as exc:
        ctx.say(f"shipped-source filter unavailable (no engine checkout: {exc}); every legacy reference counts as a holder")
        return shipped
    clones = list(dict.fromkeys(str(c) for c in (found if isinstance(found, (list, tuple)) else [found])))
    alternates = [d for d in (_objects_dir(c) for c in clones[1:]) if d]
    env = dict(os.environ, GIT_ALTERNATE_OBJECT_DIRECTORIES=os.pathsep.join(alternates)) if alternates else None
    ids = [i for p in paths for i in _blob_ids(files[p])]
    r = _spawn(ctx, ["git", "-C", clones[0], "cat-file", "--batch-check"], env=env, timeout=60, input="\n".join(ids) + "\n")
    lines = r.stdout.splitlines() if r is not None and r.returncode == 0 else []
    if len(lines) != len(ids):
        ctx.say(f"shipped-source filter unavailable (git cat-file answered {len(lines)} of {len(ids)} ids in {clones[0]}); every legacy reference counts as a holder")
        return shipped
    for i, p in enumerate(paths):
        if any(line.split()[1:2] == ["blob"] for line in lines[2 * i: 2 * i + 2]):
            shipped.add(p)
    return shipped


def _scan_files(ctx: Ctx, root: Path) -> list:
    holders = []
    pending: list = []
    for kind, path in _file_candidates(ctx, root):
        if kind == "git-tree-root":
            holders.append(Holder(
                "git-tree", str(path), "git working tree past the scan cap; its files are not enumerated and never rewritten",
                False, {"path": str(path)},
            ))
            continue
        data = _read_small(path)
        if data is None:
            continue
        if kind in ("text", "git-tree") and b"\0" in data:
            # trap: the compiled door under bin/ names both homes; rewriting a signed binary breaks its signature and macOS kills it.
            continue
        n = _count_refs("text" if kind == "git-tree" else kind, data)
        if n and kind == "git-tree":
            holders.append(Holder(
                "git-tree", str(path), f"{n} reference(s) in a git working tree; not rewritten", False,
                {"path": str(path)},
            ))
        elif n:
            holders.append(Holder("file", str(path), f"{n} reference(s)", True, {"fkind": kind, "path": str(path)}))
            pending.append((holders[-1], data))
        if kind == "keys":
            skipped = _ambiguous_key_refs(data)
            if skipped:
                ctx.say(f"WARNING: {path} has {skipped} legacy reference(s) outside a relay forced command; left untouched")
                for number, line in key_ref_report.key_ref_lines(data):
                    ctx.say(f"  {path}:{number}: {line}")
                ctx.say(f"  change {SOURCE_DIR_NAME} to {SETTINGS_DIR_NAME} by hand in the line(s) above")
                holders.append(Holder("keys-ambiguous", str(path), f"{skipped} reference(s) not rewritten", False))
    if pending:
        shipped = _shipped_blobs(ctx, {Path(h.data["path"]): d for h, d in pending})
        if shipped:
            ctx.say(f"{len(shipped)} shipped-source file(s) under {root} name the legacy path on purpose; not holders, never rewritten")
            dropped = {id(h) for h, d in pending if Path(h.data["path"]) in shipped}
            holders = [h for h in holders if id(h) not in dropped]
    return holders


def _parse_lstart(text: str) -> Optional[float]:
    try:
        return time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def _darwin_cwds(ctx: Ctx) -> dict:
    """pid -> cwd from an in-process read; a detached, abandoned `lsof -d cwd` only when that read is unavailable.

    Only the caller's own processes are readable unless run as root.
    """
    try:
        return proc_read.cwds(deadline_s=30)
    except proc_read.ProcReadUnavailable:
        pass
    ctx.spawned.append(["lsof", "-a", "-d", "cwd", "-Fpn"])
    stdout = proc_read.spawn_abandoned(["lsof", "-a", "-d", "cwd", "-Fpn"], 30)
    if stdout is None:
        ctx.say("lsof unavailable: working directories were not read; only a command that names the legacy path is caught")
        return {}
    cwds: dict = {}
    pid = None
    for line in stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds


def _default_processes(ctx: Ctx, with_cwd: bool = False) -> list:
    procs: list = []
    if ctx.platform == "win32":
        ps = (
            "Get-CimInstance Win32_Process | ForEach-Object { '{0}`t{1}`t{2}`t{3}' -f $_.ProcessId, "
            "$_.ParentProcessId, ([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds(), $_.CommandLine }"
        )
        r = _spawn(ctx, ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], timeout=60)
        for line in (r.stdout.splitlines() if r and r.returncode == 0 else []):
            parts = line.split("\t", 3)
            if len(parts) == 4 and parts[0].strip().isdigit():
                started = float(parts[2]) if parts[2].strip().isdigit() else None
                procs.append({
                    "pid": int(parts[0]), "text": parts[3], "started": started, "env_readable": False,
                    "argv": parts[3], "argv_exact": True,
                    "ppid": int(parts[1]) if parts[1].strip().isdigit() else None,
                })
        return procs
    flags = "-axeww" if ctx.platform == "darwin" else "-axww"
    r = _spawn(ctx, ["ps", flags, "-o", "pid=,ppid=,tty=,lstart=,command="], timeout=30)
    if r is None or r.returncode != 0:
        return procs
    argv_by_pid: dict = {}
    if ctx.platform == "darwin":
        r2 = _spawn(ctx, ["ps", "-axww", "-o", "pid=,command="], timeout=30)
        for line in (r2.stdout.splitlines() if r2 and r2.returncode == 0 else []):
            m2 = re.match(r"^\s*(\d+)\s+(.*)$", line)
            if m2:
                argv_by_pid[int(m2.group(1))] = m2.group(2)
    pat = re.compile(r"^\s*(\d+)\s+(?:(\d+)\s+)?(?:(\S+)\s+)?(\w{3}\s+\w{3}\s+\d+\s+[\d:]{8}\s+\d{4})\s+(.*)$")
    for line in r.stdout.splitlines():
        m = pat.match(line)
        if not m:
            continue
        pid, text = int(m.group(1)), m.group(5)
        readable = ctx.platform == "darwin"
        argv, exact = None, False
        if ctx.platform.startswith("linux"):
            argv, exact = text, True
            try:
                env_text = Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b"\n").decode("utf-8", "replace")
                text, readable = text + "\n" + env_text, True
            except OSError:
                readable = False
        elif pid in argv_by_pid:
            argv, exact = argv_by_pid[pid], True
        proc = {"pid": pid, "text": text, "started": _parse_lstart(m.group(4)), "env_readable": readable}
        if m.group(2):
            proc["ppid"] = int(m.group(2))
        if m.group(3) is not None:
            proc["tty"] = "" if m.group(3) in ("?", "??", "-") else m.group(3)
        if argv is not None:
            proc.update(argv=argv, argv_exact=exact)
        if with_cwd and ctx.platform.startswith("linux"):
            try:
                proc["cwd"] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                pass
        procs.append(proc)
    if with_cwd and ctx.platform == "darwin":
        cwds = _darwin_cwds(ctx)
        for proc in procs:
            if proc["pid"] in cwds:
                proc["cwd"] = cwds[proc["pid"]]
    return procs


_ENV_TOKEN = re.compile(r"\s+[A-Za-z_][A-Za-z0-9_]*=")


def _argv_head(text: str) -> str:
    """The command part of a process line: before the first newline, and before the first `KEY=` token (darwin joins argv and env with a space)."""
    first = text.split("\n", 1)[0]
    m = _ENV_TOKEN.search(first)
    return first[: m.start()] if m else first


def _scan_processes(ctx: Ctx, moved_at: Optional[float], with_cwd: bool = False) -> list:
    lister = ctx.hooks.get("processes")
    procs = lister(ctx) if lister else _default_processes(ctx, with_cwd)
    holders = []
    for p in procs:
        if p.get("pid") == os.getpid():
            continue
        cwd = p.get("cwd")
        cwd_in = bool(cwd) and _under(Path(cwd), ctx.old)
        if _OLD.search(p.get("text", "")) or cwd_in:
            argv = p.get("argv")
            exact = argv is not None and bool(p.get("argv_exact", False))
            if argv is None:
                argv = _argv_head(p.get("text", ""))
            by_argv = bool(_OLD.search(argv))
            data = {
                "pid": p["pid"], "pinned": by_argv or cwd_in, "head": argv.strip()[:120],
                "exact": exact if by_argv else True,
            }
            if cwd_in:
                data["cwd"] = str(cwd)
            data["argv"] = argv.strip()[:2000]
            if p.get("ppid") is not None:
                data["ppid"] = p["ppid"]
            if "tty" in p:
                data["tty"] = p["tty"]
            if by_argv:
                detail = "legacy path in argv (must restart)"
            elif cwd_in:
                detail = "working directory inside the legacy home (must restart)"
            else:
                detail = "legacy path in env only (tolerated)"
            holders.append(Holder("process", f"pid {p['pid']}", detail, False, data))
        elif moved_at and not p.get("env_readable", True) and p.get("started") and p["started"] < moved_at:
            holders.append(Holder("process", f"pid {p['pid']}", "env unreadable, started before the move", False))
    return holders


def _win_values(ctx: Ctx, subkey: str, names: Optional[list] = None) -> list:
    wr = ctx.winreg
    out = []
    if wr is None:
        return out
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, subkey, 0, wr.KEY_READ) as key:
            i = 0
            while True:
                try:
                    name, value, typ = wr.EnumValue(key, i)
                except OSError:
                    break
                i += 1
                if isinstance(value, str) and (names is None or name in names):
                    out.append((name, value, typ))
    except OSError:
        pass
    return out


def _scan_registry(ctx: Ctx) -> list:
    holders = []
    for name, value, typ in _win_values(ctx, _ENV_KEY, ["COORDINATOR_SETTINGS_HOME", "PATH"]):
        if _OLD.search(value):
            holders.append(Holder(
                "winenv", f"HKCU\\{_ENV_KEY}\\{name}", "legacy path in user env", True,
                {"subkey": _ENV_KEY, "name": name, "type": typ, "value": value},
            ))
    for name, value, typ in _win_values(ctx, _RUN_KEY):
        if _OLD.search(value):
            holders.append(Holder(
                "winrun", f"HKCU\\{_RUN_KEY}\\{name}", "legacy path in Run value", True,
                {"subkey": _RUN_KEY, "name": name, "type": typ, "value": value},
            ))
    return holders


def _scan_tasks(ctx: Ctx) -> list:
    r = _spawn(ctx, ["schtasks.exe", "/Query", "/XML", "ONE"], timeout=60)
    if r is None or r.returncode != 0:
        return []
    holders = []
    for chunk in re.split(r"(?=<\?xml)", r.stdout):
        if not _OLD.search(chunk):
            continue
        m = re.search(r"<URI>\\?([^<]+)</URI>", chunk)
        name = m.group(1) if m else "(unnamed task)"
        holders.append(Holder("task", name, "legacy path in task action", name in _FLEET_TASKS, {"task": name}))
    return holders


def _scan_launchctl_env(ctx: Ctx) -> list:
    holders = []
    for var in ("COORDINATOR_SETTINGS_HOME", "PATH"):
        r = _spawn(ctx, ["launchctl", "getenv", var])
        value = r.stdout.strip() if r and r.returncode == 0 else ""
        if value and _OLD.search(value):
            holders.append(Holder("launchctl-env", f"launchctl getenv {var}", "legacy path in launchd user env", True, {"name": var, "value": value}))
    return holders


def _state(ctx: Ctx) -> str:
    old_has, new_has = _has_content(ctx.old), _has_content(ctx.new)
    if os.path.islink(ctx.old):
        return "both" if new_has else "unmoved"
    if old_has and new_has:
        return "both"
    if new_has:
        return "moved"
    if old_has:
        return "unmoved"
    return "neither"


def _legacy_files(ctx: Ctx) -> list:
    out = []
    for dirpath, _dirs, files in os.walk(ctx.old):
        out += [str(Path(dirpath) / f) for f in files]
    return out


def scan(ctx: Ctx, state: Optional[str] = None, moved_at: Optional[float] = None, with_cwd: bool = False) -> list:
    st = state or _state(ctx)
    root = ctx.new if st == "moved" else ctx.old
    holders = _scan_files(ctx, root)
    if st == "both":
        for f in _legacy_files(ctx):
            holders.append(Holder("legacy-file", f, "legacy directory holds content beside the new one", True))
        if os.path.islink(ctx.old):
            holders.append(Holder("legacy-file", str(ctx.old), "legacy path is a link", True))
    if ctx.platform == "win32":
        holders += _scan_registry(ctx) + _scan_tasks(ctx)
    elif ctx.platform == "darwin":
        holders += _scan_launchctl_env(ctx)
    holders += _scan_processes(ctx, moved_at, with_cwd)
    return holders


def _journal_path(ctx: Ctx) -> Path:
    return ctx.journal_dir / "journal.json"


def _load_journal(ctx: Ctx) -> Optional[dict]:
    try:
        return json.loads(_journal_path(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_journal(ctx: Ctx, data: dict) -> None:
    ctx.journal_dir.mkdir(parents=True, exist_ok=True)
    tmp = _journal_path(ctx).with_name("journal.json.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, _journal_path(ctx))


def _print_holders(ctx: Ctx, holders: list) -> None:
    for h in holders:
        tag = "owned" if h.owned else "reported"
        ctx.say(f"HOLDER {tag} {h.kind} {h.where}: {h.detail}")


def check(ctx: Ctx, quiet: bool = False) -> int:
    st = _state(ctx)
    data = _load_journal(ctx)
    moved_at = data.get("moved_at") if data and data.get("status") in ("applied", "renamed") else None
    holders = scan(ctx, st, moved_at)
    if not quiet:
        ctx.say(f"state: {st}")
        _print_holders(ctx, holders)
        if st == "moved" and not holders and not ctx.scan_capped:
            ctx.say("clean")
        elif ctx.scan_capped:
            ctx.say("incomplete: the file scan hit its cap")
    if st in ("unmoved", "neither"):
        return EXIT_UNMOVED
    if ctx.scan_capped:
        return EXIT_DIRTY
    return EXIT_DIRTY if any(h.owned for h in holders) else EXIT_OK


def _forwarder(ctx: Ctx, home: Path, name: str) -> Optional[Path]:
    for ext in ("", ".cmd", ".exe"):
        p = home / "bin" / (name + ext)
        if p.is_file():
            return p
    return None


def _default_preflight(ctx: Ctx) -> tuple:
    home = ctx.old if _has_content(ctx.old) else ctx.new
    fwd = _forwarder(ctx, home, "coordinator-settings-home")
    if fwd is None:
        return False, f"no installed coordinator-settings-home under {home / 'bin'}"
    with tempfile.TemporaryDirectory(prefix="cutover-preflight-") as scratch:
        expect = Path(scratch) / SETTINGS_DIR_NAME
        expect.mkdir()
        env = {k: v for k, v in ctx.env.items() if k != "COORDINATOR_SETTINGS_HOME"}
        env.update(CLAUDE_HOME=scratch, HOME=scratch, USERPROFILE=scratch)
        r = _spawn(ctx, [str(fwd)], env=env)
        got = r.stdout.strip() if r and r.returncode == 0 else ""
        if os.path.normcase(os.path.realpath(got)) != os.path.normcase(os.path.realpath(str(expect))) or not got:
            return False, f"installed engine does not resolve {SETTINGS_DIR_NAME} (printed {got!r})"
    door = _forwarder(ctx, home, "coordinator-invoke")
    if door is None:
        return False, "no installed door binary (coordinator-invoke)"
    blob = door.read_bytes()
    if SETTINGS_DIR_NAME.encode() not in blob and SETTINGS_DIR_NAME.encode("utf-16-le") not in blob:
        return False, f"installed door binary does not contain {SETTINGS_DIR_NAME}"
    return True, "installed engine resolves the new name"


def _preflight(ctx: Ctx) -> tuple:
    fn = ctx.hooks.get("preflight")
    return fn(ctx) if fn else _default_preflight(ctx)


def _live_path(ctx: Ctx, p: Path) -> Path:
    if _under(p, ctx.old) and ctx.new.exists():
        moved = ctx.new / str(p)[len(str(ctx.old)):].lstrip("\\/")
        if not ctx.old.exists() or moved.exists():
            return moved
    return p


def _backup_all(ctx: Ctx, journal: dict, holders: list) -> None:
    bdir = ctx.journal_dir / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    for i, h in enumerate(h for h in holders if h.kind == "file"):
        p = Path(h.data["path"])
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            continue
        rel = f"{i:04d}-{p.name}"
        (bdir / rel).write_bytes(data)
        journal["files"].append({
            "path": str(p), "fkind": h.data["fkind"], "backup": rel, "sha_before": _sha(data),
            "sha_after": None,
        })
    for h in holders:
        if h.kind in ("winenv", "winrun", "launchctl-env"):
            journal["values"].append({"kind": h.kind, "where": h.where, "after": None, **h.data})


def _launchd_label(path: Path) -> Optional[str]:
    try:
        return plistlib.loads(path.read_bytes()).get("Label")
    except Exception:
        return None


def _domain(ctx: Ctx) -> str:
    return f"gui/{ctx.uid if ctx.uid is not None else 0}"


def _default_stop_warm(ctx: Ctx) -> None:
    from coordinator_core.warm import pair_stop
    from coordinator_core.warm.engine_root import current_engine_clone

    result = pair_stop.stop_warm_pair(current_engine_clone(), keep_pids=frozenset({os.getpid()}))
    if not result.ok():
        raise CutoverError(f"warm engine survived the stop: {[p.pid for p in result.survivors]}")


def _quiesce(ctx: Ctx, journal: dict, holders: list, services: tuple = ()) -> None:
    agents = journal["agents"]
    owned_defs = {s.launch_definition for s in services if s.kind != "process"}
    for h in holders:
        if h.kind != "file" or h.data["path"] in owned_defs:
            continue
        path = Path(h.data["path"])
        if ctx.platform == "darwin" and h.data["fkind"] == "plist" and path.parent.name == "LaunchAgents":
            label = _launchd_label(path)
            if label:
                r = _spawn(ctx, ["launchctl", "bootout", f"{_domain(ctx)}/{label}"])
                agents.append({"kind": "launchd", "label": label, "plist": str(path), "booted_out": bool(r and r.returncode == 0)})
        elif ctx.platform.startswith("linux") and path.suffix in (".service", ".timer") and path.parent.name == "user":
            r = _spawn(ctx, ["systemctl", "--user", "stop", path.name])
            agents.append({"kind": "systemd", "unit": path.name, "booted_out": bool(r and r.returncode == 0)})
    _save_journal(ctx, journal)
    if services:
        owned_service_lifecycle.stop_owned(ctx, journal, list(services))
    (ctx.hooks.get("stop_warm") or _default_stop_warm)(ctx)


def _unquiesce(ctx: Ctx, journal: dict, restoring: bool = False) -> None:
    """Boot journaled agents back in; owned services start from their rewritten definitions, or from the restored ones when `restoring`."""
    failed: list = []
    for a in journal.get("agents", []):
        if not a.get("booted_out") or a.get("owned"):
            continue
        if a["kind"] == "launchd":
            r = _spawn(ctx, ["launchctl", "bootstrap", _domain(ctx), a["plist"]])
            if not (r and r.returncode == 0):
                loaded = _spawn(ctx, ["launchctl", "print", f"{_domain(ctx)}/{a['label']}"])
                if not (loaded and loaded.returncode == 0):
                    failed.append(f"could not boot {a['label']} back in")
        elif a["kind"] == "systemd":
            r = _spawn(ctx, ["systemctl", "--user", "start", a["unit"]])
            if not (r and r.returncode == 0):
                failed.append(f"could not start {a['unit']}")
    try:
        if restoring:
            owned_service_lifecycle.undo_owned_start(ctx, journal)
        else:
            owned_service_lifecycle.start_owned(ctx, journal)
    except Exception as exc:
        failed.append(str(exc))
    if failed:
        raise CutoverError("; ".join(failed))


def _rename(ctx: Ctx, journal: dict) -> None:
    if os.path.islink(ctx.old):
        raise CutoverError(f"{ctx.old} is a link; remove it by hand")
    if ctx.new.exists() and not _has_content(ctx.new):
        os.rmdir(ctx.new)
        journal["emptied_new_husk"] = True
    try:
        os.rename(ctx.old, ctx.new)
    except OSError as exc:
        names = [f"{h.where} {h.detail}" for h in _scan_processes(ctx, None)]
        raise CutoverError(f"rename failed, nothing moved: {exc}; holders: {names or 'none readable'}") from exc
    journal["renamed"] = True
    journal["moved_at"] = ctx.clock()
    journal["status"] = "renamed"
    _save_journal(ctx, journal)


def _encode_project_path(text: str) -> str:
    """Claude's per-project folder key: every non-alphanumeric character of the path becomes `-`."""
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def _project_roots(ctx: Ctx) -> list:
    return [ctx.base / ".claude" / "projects", ctx.base / ".codex" / "projects", ctx.base / ".codex"]


def _project_carries(ctx: Ctx) -> list:
    """(source, destination) folder pairs keyed by the encoded legacy path: the exact name or a `-` boundary, never a bare prefix."""
    enc_old, enc_new = _encode_project_path(str(ctx.old)), _encode_project_path(str(ctx.new))
    pairs: list = []
    for root in _project_roots(ctx):
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            if (name == enc_old or name.startswith(enc_old + "-")) and (root / name).is_dir() and not os.path.islink(root / name):
                pairs.append((root / name, root / (enc_new + name[len(enc_old):])))
    return pairs


def _carry_projects(ctx: Ctx, journal: dict) -> None:
    """Rename each per-project folder keyed by the legacy path to the new encoding, journaled for undo; an existing destination is reported, not clobbered."""
    for src, dest in _project_carries(ctx):
        if os.path.lexists(dest):
            ctx.say(f"project folder not carried, destination exists: {src} -> {dest}")
            continue
        os.rename(src, dest)
        journal.setdefault("projects", []).append({"from": str(src), "to": str(dest)})
        _save_journal(ctx, journal)
        ctx.say(f"carried project folder {src} -> {dest}")


def _fold_projects(ctx: Ctx, journal: dict) -> None:
    """Merge a carried project folder a live session recreated under its old name into the carried one."""
    for entry in journal.get("projects", []):
        src, dest = Path(entry["from"]), Path(entry["to"])
        if src.is_dir() and not os.path.islink(src) and dest.is_dir():
            left, moved = _fold_dir(ctx, journal, src, dest, None)
            if moved:
                ctx.say(f"folded {moved} file(s) recreated at {src} into {dest}")
            for path in left:
                ctx.say(f"project folder file left, differs from the carried one: {path}")


def _fold_legacy(ctx: Ctx, journal: dict) -> list:
    """Move whatever a live process recreated under the legacy path into the new directory without clobbering; returns the paths left behind."""
    if os.path.islink(ctx.old) or not ctx.old.is_dir():
        return []
    left, moved = _fold_dir(ctx, journal, ctx.old, ctx.new, "folded")
    if moved:
        ctx.say(f"folded {moved} file(s) recreated at {ctx.old} into {ctx.new}")
        _save_journal(ctx, journal)
    return left


def _fold_dir(ctx: Ctx, journal: dict, root: Path, target: Path, record: Optional[str]) -> tuple:
    """Move files under `root` into `target` without clobbering, drop emptied directories; returns (paths left behind, count moved)."""
    left: list = []
    moved = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            src = Path(dirpath) / name
            dest = target / src.relative_to(root)
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(dest):
                    if not os.path.islink(src) and not os.path.islink(dest) and src.read_bytes() == dest.read_bytes():
                        src.unlink()
                    else:
                        left.append(str(src))
                    continue
                os.rename(src, dest)
                if record:
                    journal.setdefault(record, []).append(str(dest))
                moved += 1
            except OSError:
                left.append(str(src))
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    return left, moved


def _settle(ctx: Ctx, journal: dict, watchers: list) -> None:
    """Fold content a tolerated (env-only) holder recreated at the legacy path; refuse, via the caller's undo, when it keeps coming back."""
    pause = ctx.hooks.get("sleep") or time.sleep
    attempts = _SETTLE_ATTEMPTS if watchers else 1
    left: list = []
    for _ in range(attempts):
        left = _fold_legacy(ctx, journal)
        if watchers:
            pause(_SETTLE_PAUSE)
        _fold_projects(ctx, journal)
        if not os.path.lexists(ctx.old):
            return
    if not os.path.lexists(ctx.old):
        return
    who = f"pid(s) {', '.join(str(p) for p in watchers)}" if watchers else "an unknown process"
    detail = f"; conflicting files: {left[:5]}" if left else ""
    raise CutoverError(f"{ctx.old} keeps being recreated by {who}; restart them{detail}")


def _write_file(path: Path, data: bytes, platform: str) -> None:
    if platform == "win32" and path.name.endswith("authorized_keys"):
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(data)
            fh.truncate()
        return
    from coordinator_core.atomic_replace import atomic_write_bytes

    atomic_write_bytes(path, data)


def _rewrite(ctx: Ctx, journal: dict) -> None:
    for entry in journal["files"]:
        live = _live_path(ctx, Path(entry["path"]))
        try:
            before = live.read_bytes()
        except FileNotFoundError:
            entry["gone"] = True
            ctx.say(f"gone before rewrite, skipped: {live}")
            _save_journal(ctx, journal)
            continue
        after = _transform(entry["fkind"], before)
        if after != before:
            _write_file(live, after, ctx.platform)
        entry["sha_after"] = _sha(after)
        _save_journal(ctx, journal)
    for v in journal["values"]:
        new_value = _swap_text(v["value"])
        _set_value(ctx, v, new_value)
        v["after"] = new_value
        _save_journal(ctx, journal)


def _set_value(ctx: Ctx, v: dict, value: str) -> None:
    if v["kind"] == "launchctl-env":
        r = _spawn(ctx, ["launchctl", "setenv", v["name"], value])
        if not (r and r.returncode == 0):
            raise CutoverError(f"launchctl setenv {v['name']} failed")
        return
    wr = ctx.winreg
    with wr.OpenKey(wr.HKEY_CURRENT_USER, v["subkey"], 0, wr.KEY_SET_VALUE) as key:
        wr.SetValueEx(key, v["name"], 0, v["type"], value)


def _fleet_writers_needed(ctx: Ctx, holders: list) -> set:
    need = set()
    for h in holders:
        text = h.where
        if h.kind == "task" and h.data.get("task") in _FLEET_TASKS:
            need.add(h.data["task"])
        if h.kind == "file" and "com.unimatrix.autolink" in text:
            need.add("UnimatrixAutolink")
        if h.kind == "winrun" and h.data.get("name") == "UnimatrixAutolink":
            need.add("UnimatrixAutolink")
    return need


def _default_regenerate(ctx: Ctx, names: set) -> list:
    """Re-register through the installers' own writers; returns advisory lines for any that failed."""
    notes = []
    from coordinator_core.warm.engine_root import current_engine_clone

    engine = current_engine_clone()
    try:
        if "CoordinatorPruner" in names and ctx.platform == "win32":
            from coordinator_core.install import pruner_scheduler

            pruner_scheduler.register_pruner_task(engine)
        if "CoordinatorHostSampler" in names and ctx.platform == "win32":
            from coordinator_core.install import host_sampler_scheduler

            host_sampler_scheduler.register_host_sampler_task(engine)
        if "UnimatrixAutolink" in names:
            import importlib.util

            spec = importlib.util.spec_from_file_location("_cutover_unimatrix_install", engine / "coordinator" / "bin" / "unimatrix-install.py")
            mod = importlib.util.module_from_spec(spec)
            sys.path.insert(0, str(engine / "coordinator" / "bin"))
            spec.loader.exec_module(mod)
            state, where = mod.register_login_agent(ctx.new / "unimatrix")
            notes.append(f"unimatrix login agent {state}: {where}")
    except Exception as exc:
        notes.append(f"regeneration advisory: {exc}")
    return notes


def _plan_lines(ctx: Ctx, st: str, holders: list, services: tuple = ()) -> None:
    ctx.say(f"would {'rename' if st == 'unmoved' else 'keep'} {ctx.old} -> {ctx.new}")
    for line in owned_service_lifecycle.plan_owned(list(services)):
        ctx.say(line)
    for h in holders:
        if h.owned:
            ctx.say(f"would rewrite {h.kind} {h.where}")
        else:
            ctx.say(f"reported only {h.kind} {h.where}")
    if st == "unmoved":
        for src, dest in _project_carries(ctx):
            if os.path.lexists(dest):
                ctx.say(f"would not carry project folder, destination exists: {src} -> {dest}")
            else:
                ctx.say(f"would carry project folder {src} -> {dest}")


def _print_restarts(ctx: Ctx, pinned: list) -> None:
    ctx.say(f"refused: {len(pinned)} process(es) run a command that names {ctx.old}; restart exactly these, then re-run apply (every other session stays up; nothing was changed)")
    for h in pinned:
        cwd = f" (working directory {h.data['cwd']})" if h.data.get("cwd") else ""
        ctx.say(f"RESTART pid {h.data['pid']} {h.data['head']}{cwd}")
    if ctx.platform == "win32":
        ctx.say("note: working directories are not read on this platform; only a command that names the legacy path is caught")
    elif ctx.platform == "darwin" and os.getuid() != 0:
        ctx.say("note: working directories are read in process, which lists only this user's processes")
    if not all(h.data.get("exact") for h in pinned):
        ctx.say("note: the argv/env split of this process listing is a heuristic (legacy path before the first KEY= token); a RESTART verdict may be wrong for a command with a KEY=value argument")


def _archive_journal(ctx: Ctx) -> Path:
    dest = ctx.journal_dir / "archive" / f"{int(ctx.clock())}-undo-incomplete"
    dest.mkdir(parents=True, exist_ok=False)
    for name in ("journal.json", "backups"):
        src = ctx.journal_dir / name
        if os.path.lexists(src):
            os.replace(src, dest / name)
    return dest


def _settle_leftover_journal(ctx: Ctx, dry_run: bool) -> bool:
    """Re-run undo on a journal an earlier undo left incomplete, then archive it; False (after saying why) when it is still incomplete."""
    leftover = _load_journal(ctx)
    if not leftover or leftover.get("status") != "undo-incomplete":
        return True
    if dry_run:
        try:
            blockers = [r["error"] for r in _classify_undo_files(ctx, leftover, _live_path) if r["action"] == "error"]
        except Exception as exc:
            blockers = [f"could not read the leftover journal's file list: {exc!r}"]
        if blockers:
            ctx.say("would refuse: re-running undo on the leftover undo-incomplete journal would still leave it incomplete")
            for line in blockers:
                ctx.say(f"  {line}")
            return False
        ctx.say("would re-run undo on the leftover undo-incomplete journal, then archive it, before applying")
        return True
    ctx.say("a leftover undo-incomplete journal is present; re-running undo on it")
    if undo(ctx) != EXIT_OK:
        refreshed = _load_journal(ctx) or leftover
        ctx.say("refused: the leftover undo-incomplete journal is still incomplete; apply stopped before changing anything further")
        for line in refreshed.get("errors") or []:
            ctx.say(f"  {line}")
        return False
    try:
        ctx.say(f"archived the completed journal and backups under {_archive_journal(ctx)}")
    except OSError as exc:
        ctx.say(f"refused: could not archive the completed journal: {exc}")
        return False
    return True


def apply(ctx: Ctx, dry_run: bool = False) -> int:
    if not _settle_leftover_journal(ctx, dry_run):
        return EXIT_REFUSED
    st = _state(ctx)
    if st == "neither":
        ctx.say("refused: neither directory holds content; nothing to move")
        return EXIT_REFUSED
    if st == "both":
        ctx.say("refused: both directories hold content")
        _print_holders(ctx, [h for h in scan(ctx, st) if h.kind == "legacy-file"])
        return EXIT_REFUSED
    holders = scan(ctx, st, None, with_cwd=True)
    owned = [h for h in holders if h.owned]
    if st == "moved" and not owned:
        ctx.say("already moved and clean")
        return EXIT_OK
    ok, msg = _preflight(ctx)
    if not ok:
        ctx.say(f"refused: {msg}")
        return EXIT_REFUSED
    services, foreign = owned_services.recognise_owned(
        ctx, [h for h in holders if not (h.kind == "task" and not h.owned)]
    )
    pinned = [h for h in foreign if h.kind == "process" and h.data.get("pinned")]
    if st == "unmoved" and pinned:
        _print_restarts(ctx, pinned)
        return EXIT_REFUSED
    owned_pids = {pid for s in services for pid in s.pids}
    watchers = [
        h.data["pid"] for h in holders
        if h.kind == "process" and "pid" in h.data and h.data["pid"] not in owned_pids
    ]
    if dry_run:
        _plan_lines(ctx, st, holders, tuple(services))
        return EXIT_OK
    journal = {
        "version": 1, "status": "started", "started_at": ctx.clock(), "moved_at": None,
        "old": str(ctx.old), "new": str(ctx.new), "renamed": False, "emptied_new_husk": False,
        "files": [], "values": [], "agents": [], "setaside": [], "projects": [],
    }
    try:
        _backup_all(ctx, journal, owned)
        _save_journal(ctx, journal)
        ctx.hook("after_journal")
        _quiesce(ctx, journal, owned, tuple(services))
        ctx.hook("after_quiesce")
        if st == "unmoved":
            _rename(ctx, journal)
            _carry_projects(ctx, journal)
        ctx.hook("after_rename")
        _rewrite(ctx, journal)
        _settle(ctx, journal, watchers)
        ctx.hook("after_rewrite")
        names = _fleet_writers_needed(ctx, owned)
        if names:
            for note in (ctx.hooks.get("regenerate") or _default_regenerate)(ctx, names):
                ctx.say(note)
        _unquiesce(ctx, journal)
        ctx.hook("after_unquiesce")
        _settle(ctx, journal, [])
        journal["status"] = "applied"
        _save_journal(ctx, journal)
        rc = check(ctx)
        if rc != EXIT_OK:
            raise CutoverError(f"post-move check exited {rc}")
    except Exception as exc:
        ctx.say(f"apply failed: {exc}; undoing")
        return EXIT_UNDONE if undo(ctx) == EXIT_OK else EXIT_STUCK
    return EXIT_OK


def _restore_values(ctx: Ctx, journal: dict, errors: list) -> None:
    for v in journal.get("values", []):
        if v.get("after") is None:
            continue
        try:
            _set_value(ctx, v, v["value"])
        except Exception as exc:
            errors.append(f"could not restore {v['where']}: {exc}")


def _restore_projects(ctx: Ctx, journal: dict, errors: list) -> None:
    for entry in reversed(journal.get("projects", [])):
        src, dest = Path(entry["to"]), Path(entry["from"])
        try:
            if not src.is_dir():
                continue
            if not os.path.lexists(dest):
                os.rename(src, dest)
                continue
            left, _moved = _fold_dir(ctx, journal, src, dest, None)
            errors += [f"project folder file left at {p}, differs from {dest}" for p in left]
        except OSError as exc:
            errors.append(f"could not restore project folder {dest}: {exc}")


def _classify_undo_files(ctx: Ctx, journal: dict, resolve: Any = lambda ctx, p: p) -> list:
    """Read-only rows (restore, shipped, swap, settle, error) for each journaled file; `undo` and the dry run share it."""
    rows: list = []
    changed: list = []
    for entry in journal["files"]:
        if entry.get("sha_after") is None:
            continue
        p = resolve(ctx, Path(entry["path"]))
        try:
            data = p.read_bytes()
            cur = _sha(data)
            if cur == entry["sha_after"]:
                backup = (ctx.journal_dir / "backups" / entry["backup"]).read_bytes()
                rows.append({"action": "restore", "entry": entry, "path": p, "data": backup})
            elif cur != entry["sha_before"]:
                changed.append((entry, p, data))
        except OSError as exc:
            rows.append({"action": "error", "entry": entry, "path": p, "error": f"could not restore {p}: {exc}"})
    shipped = _shipped_blobs(ctx, {p: data for _e, p, data in changed}) if changed else set()
    for entry, p, data in changed:
        if p in shipped:
            rows.append({"action": "shipped", "entry": entry, "path": p})
            continue
        try:
            swapped = _swap_back(entry["fkind"], data)
        except Exception as exc:
            rows.append({"action": "error", "entry": entry, "path": p, "error": f"could not restore {p}: {exc}"})
            continue
        if swapped == data:
            rows.append({"action": "settle", "entry": entry, "path": p})
        else:
            rows.append({"action": "swap", "entry": entry, "path": p, "data": swapped})
    return rows


def _undo_files(ctx: Ctx, journal: dict, errors: list) -> None:
    for row in _classify_undo_files(ctx, journal):
        p, entry, action = row["path"], row["entry"], row["action"]
        if action == "error":
            errors.append(row["error"])
        elif action == "shipped":
            ctx.say(f"left as is, shipped source reinstalled since the rewrite: {p}")
        elif action == "settle":
            entry["settled"] = "rewritten since by its own writer; no new-home reference to swap back"
            ctx.say(f"settled, rewritten since by its own writer and nothing to swap back: {p}")
        else:
            try:
                _write_file(p, row["data"], ctx.platform)
            except Exception as exc:
                errors.append(f"could not restore {p}: {exc}")
                continue
            if action == "swap":
                ctx.say(f"swapped {SETTINGS_DIR_NAME} back to {SOURCE_DIR_NAME} in a file changed since the rewrite: {p}")


def undo(ctx: Ctx, dry_run: bool = False) -> int:
    journal = _load_journal(ctx)
    if not journal:
        ctx.say("nothing to undo: no journal")
        return EXIT_REFUSED
    if journal.get("status") == "undone":
        ctx.say("already undone")
        return EXIT_OK
    errors: list = []
    if dry_run:
        ctx.say(f"would undo journal {journal.get('status')}: set aside any recreated {ctx.old}, rename {ctx.new} back, restore {len(journal['files'])} file(s) and {len(journal.get('projects', []))} project folder(s)")
        return EXIT_OK
    for a in journal.get("agents", []):
        if a.get("owned"):
            continue
        if a.get("booted_out") and a["kind"] == "launchd":
            _spawn(ctx, ["launchctl", "bootout", f"{_domain(ctx)}/{a['label']}"])
        elif a.get("booted_out") and a["kind"] == "systemd":
            _spawn(ctx, ["systemctl", "--user", "stop", a["unit"]])
    try:
        owned_service_lifecycle.undo_owned_stop(ctx, journal)
    except Exception as exc:
        errors.append(f"could not stop owned services: {exc}")
    try:
        if journal.get("renamed") and ctx.new.exists() and (ctx.old.exists() or os.path.islink(ctx.old)):
            if os.path.islink(ctx.old) or not _has_content(ctx.old):
                (os.unlink if os.path.islink(ctx.old) else os.rmdir)(ctx.old)
            else:
                dest = ctx.journal_dir / "setaside" / f"{int(ctx.clock())}-{SOURCE_DIR_NAME}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.rename(ctx.old, dest)
                journal["setaside"].append(str(dest))
                ctx.say(f"set aside recreated legacy directory: {dest}")
        if journal.get("renamed") and ctx.new.exists() and not ctx.old.exists():
            os.rename(ctx.new, ctx.old)
            if journal.get("emptied_new_husk"):
                ctx.new.mkdir(exist_ok=True)
    except OSError as exc:
        errors.append(f"rename back failed: {exc}")
    _restore_projects(ctx, journal, errors)
    try:
        _undo_files(ctx, journal, errors)
        _restore_values(ctx, journal, errors)
    except Exception as exc:
        errors.append(f"undo step failed: {exc}")
    try:
        _unquiesce(ctx, journal, restoring=True)
    except Exception as exc:
        errors.append(str(exc))
    journal["status"] = "undone" if not errors else "undo-incomplete"
    journal["errors"] = errors
    _save_journal(ctx, journal)
    for e in errors:
        ctx.say(f"undo: {e}")
    ctx.say("undone" if not errors else "undo incomplete")
    return EXIT_OK if not errors else EXIT_STUCK


def main(argv=None, ctx: Optional[Ctx] = None) -> int:
    parser = argparse.ArgumentParser(prog="settings_home_cutover", description=__doc__.split("\n\n")[0])
    parser.add_argument("verb", nargs="?", default="check", choices=("check", "apply", "undo"))
    parser.add_argument("--dry-run", action="store_true", help="print what the verb would do; change nothing")
    args = parser.parse_args(argv)
    ctx = ctx or default_ctx()
    if args.verb == "check":
        return check(ctx)
    if args.verb == "apply":
        return apply(ctx, args.dry_run)
    return undo(ctx, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
