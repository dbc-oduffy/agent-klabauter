"""Per-box cutover of the settings home from its legacy directory name to `.agent-coordinator-settings`.

    python3 -m coordinator_core.install.settings_home_cutover check|apply|undo [--dry-run]

`check` (the default verb) is read-only: it prints every holder of the legacy path and exits 0 (moved,
clean), 1 (an owned holder, or legacy content beside the new directory, remains) or 3 (not moved).
`apply` refuses until the INSTALLED engine resolves the new name, journals byte-exact backups outside the
directory, quiesces the named agents and warm engines, renames, rewrites holders by exact path component,
re-registers, and runs `check`; any failure after the journal is written calls `undo`. `undo` restores from
the journal. No verb leaves a link, junction or alias at the legacy path.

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

from coordinator_core._settings_home import SETTINGS_DIR_NAME, home_dir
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
    ),
)

EXIT_OK, EXIT_DIRTY, EXIT_REFUSED, EXIT_UNMOVED, EXIT_UNDONE, EXIT_STUCK = 0, 1, 2, 3, 4, 5

CHECK_SPAWN_BOUND = 4
APPLY_FIXED_SPAWNS = 2 * CHECK_SPAWN_BOUND + 1

_OLD = re.compile(r"(?<![\w.\-])" + re.escape(SOURCE_DIR_NAME) + r"(?![\w.\-])")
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


def _real_run(argv, env=None, timeout=30) -> "subprocess.CompletedProcess":
    from coordinator_core.win_portability import no_console_creationflags

    return subprocess.run(
        argv, capture_output=True, text=True, env=env, timeout=timeout, **no_console_creationflags()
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


def _spawn(ctx: Ctx, argv, env=None, timeout=30) -> Any:
    ctx.spawned.append(list(argv))
    try:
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
    found += [("text", b / ".codex" / "hooks.json"), ("text", b / ".claude" / "settings.json")]
    found.append(("keys", b / ".ssh" / "authorized_keys"))
    program_data = ctx.env.get("ProgramData")
    if program_data:
        found.append(("keys", Path(program_data) / "ssh" / "administrators_authorized_keys"))
    if root.is_dir() and not os.path.islink(root):
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
            for name in filenames:
                p = Path(dirpath) / name
                if _SKIP_NAME.search(name):
                    continue
                if p.suffix.lower() not in _TEXT_SUFFIXES and not (p.suffix == "" and p.parent.name == "bin"):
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


def _scan_files(ctx: Ctx, root: Path) -> list:
    holders = []
    for kind, path in _file_candidates(ctx, root):
        data = _read_small(path)
        if data is None:
            continue
        n = _count_refs(kind, data)
        if n:
            holders.append(Holder("file", str(path), f"{n} reference(s)", True, {"fkind": kind, "path": str(path)}))
        if kind == "keys":
            skipped = _ambiguous_key_refs(data)
            if skipped:
                ctx.say(f"WARNING: {path} has {skipped} legacy reference(s) outside a relay forced command; left untouched")
                holders.append(Holder("keys-ambiguous", str(path), f"{skipped} reference(s) not rewritten", False))
    return holders


def _parse_lstart(text: str) -> Optional[float]:
    try:
        return time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def _default_processes(ctx: Ctx) -> list:
    procs: list = []
    if ctx.platform == "win32":
        ps = (
            "Get-CimInstance Win32_Process | ForEach-Object { '{0}`t{1}`t{2}' -f $_.ProcessId, "
            "([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds(), $_.CommandLine }"
        )
        r = _spawn(ctx, ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], timeout=60)
        for line in (r.stdout.splitlines() if r and r.returncode == 0 else []):
            parts = line.split("\t", 2)
            if len(parts) == 3 and parts[0].strip().isdigit():
                started = float(parts[1]) if parts[1].strip().isdigit() else None
                procs.append({"pid": int(parts[0]), "text": parts[2], "started": started, "env_readable": False})
        return procs
    flags = "-axeww" if ctx.platform == "darwin" else "-axww"
    r = _spawn(ctx, ["ps", flags, "-o", "pid=,lstart=,command="], timeout=30)
    if r is None or r.returncode != 0:
        return procs
    pat = re.compile(r"^\s*(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]{8}\s+\d{4})\s+(.*)$")
    for line in r.stdout.splitlines():
        m = pat.match(line)
        if not m:
            continue
        pid, text = int(m.group(1)), m.group(3)
        readable = ctx.platform == "darwin"
        if ctx.platform.startswith("linux"):
            try:
                env_text = Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b"\n").decode("utf-8", "replace")
                text, readable = text + "\n" + env_text, True
            except OSError:
                readable = False
        procs.append({"pid": pid, "text": text, "started": _parse_lstart(m.group(2)), "env_readable": readable})
    return procs


def _scan_processes(ctx: Ctx, moved_at: Optional[float]) -> list:
    lister = ctx.hooks.get("processes")
    procs = lister(ctx) if lister else _default_processes(ctx)
    holders = []
    for p in procs:
        if p.get("pid") == os.getpid():
            continue
        if _OLD.search(p.get("text", "")):
            holders.append(Holder("process", f"pid {p['pid']}", "legacy path in argv or env", False))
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


def scan(ctx: Ctx, state: Optional[str] = None, moved_at: Optional[float] = None) -> list:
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
    holders += _scan_processes(ctx, moved_at)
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
    if _under(p, ctx.old) and not ctx.old.exists() and ctx.new.exists():
        return ctx.new / str(p)[len(str(ctx.old)):].lstrip("\\/")
    return p


def _backup_all(ctx: Ctx, journal: dict, holders: list) -> None:
    bdir = ctx.journal_dir / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    for i, h in enumerate(h for h in holders if h.kind == "file"):
        p = Path(h.data["path"])
        data = p.read_bytes()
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


def _quiesce(ctx: Ctx, journal: dict, holders: list) -> None:
    agents = journal["agents"]
    for h in holders:
        if h.kind != "file":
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
    (ctx.hooks.get("stop_warm") or _default_stop_warm)(ctx)


def _unquiesce(ctx: Ctx, journal: dict) -> None:
    for a in journal.get("agents", []):
        if not a.get("booted_out"):
            continue
        if a["kind"] == "launchd":
            r = _spawn(ctx, ["launchctl", "bootstrap", _domain(ctx), a["plist"]])
            if not (r and r.returncode == 0):
                loaded = _spawn(ctx, ["launchctl", "print", f"{_domain(ctx)}/{a['label']}"])
                if not (loaded and loaded.returncode == 0):
                    raise CutoverError(f"could not boot {a['label']} back in")
        elif a["kind"] == "systemd":
            r = _spawn(ctx, ["systemctl", "--user", "start", a["unit"]])
            if not (r and r.returncode == 0):
                raise CutoverError(f"could not start {a['unit']}")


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
        before = live.read_bytes()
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


def _plan_lines(ctx: Ctx, st: str, holders: list) -> None:
    ctx.say(f"would {'rename' if st == 'unmoved' else 'keep'} {ctx.old} -> {ctx.new}")
    for h in holders:
        if h.owned:
            ctx.say(f"would rewrite {h.kind} {h.where}")
        else:
            ctx.say(f"reported only {h.kind} {h.where}")


def apply(ctx: Ctx, dry_run: bool = False) -> int:
    st = _state(ctx)
    if st == "neither":
        ctx.say("refused: neither directory holds content; nothing to move")
        return EXIT_REFUSED
    if st == "both":
        ctx.say("refused: both directories hold content")
        _print_holders(ctx, [h for h in scan(ctx, st) if h.kind == "legacy-file"])
        return EXIT_REFUSED
    holders = scan(ctx, st, None)
    owned = [h for h in holders if h.owned]
    if st == "moved" and not owned:
        ctx.say("already moved and clean")
        return EXIT_OK
    ok, msg = _preflight(ctx)
    if not ok:
        ctx.say(f"refused: {msg}")
        return EXIT_REFUSED
    if dry_run:
        _plan_lines(ctx, st, holders)
        return EXIT_OK
    journal = {
        "version": 1, "status": "started", "started_at": ctx.clock(), "moved_at": None,
        "old": str(ctx.old), "new": str(ctx.new), "renamed": False, "emptied_new_husk": False,
        "files": [], "values": [], "agents": [], "setaside": [],
    }
    try:
        _backup_all(ctx, journal, owned)
        _save_journal(ctx, journal)
        ctx.hook("after_journal")
        _quiesce(ctx, journal, owned)
        ctx.hook("after_quiesce")
        if st == "unmoved":
            _rename(ctx, journal)
        ctx.hook("after_rename")
        _rewrite(ctx, journal)
        ctx.hook("after_rewrite")
        names = _fleet_writers_needed(ctx, owned)
        if names:
            for note in (ctx.hooks.get("regenerate") or _default_regenerate)(ctx, names):
                ctx.say(note)
        _unquiesce(ctx, journal)
        ctx.hook("after_unquiesce")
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
        ctx.say(f"would undo journal {journal.get('status')}: set aside any recreated {ctx.old}, rename {ctx.new} back, restore {len(journal['files'])} file(s)")
        return EXIT_OK
    for a in journal.get("agents", []):
        if a.get("booted_out") and a["kind"] == "launchd":
            _spawn(ctx, ["launchctl", "bootout", f"{_domain(ctx)}/{a['label']}"])
        elif a.get("booted_out") and a["kind"] == "systemd":
            _spawn(ctx, ["systemctl", "--user", "stop", a["unit"]])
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
    for entry in journal["files"]:
        if entry.get("sha_after") is None:
            continue
        p = Path(entry["path"])
        try:
            cur = _sha(p.read_bytes())
            if cur == entry["sha_after"]:
                _write_file(p, (ctx.journal_dir / "backups" / entry["backup"]).read_bytes(), ctx.platform)
            elif cur != entry["sha_before"]:
                errors.append(f"left as is, changed since the rewrite: {p}")
        except OSError as exc:
            errors.append(f"could not restore {p}: {exc}")
    _restore_values(ctx, journal, errors)
    try:
        _unquiesce(ctx, journal)
    except CutoverError as exc:
        errors.append(str(exc))
    journal["status"] = "undone" if not errors else "undo-incomplete"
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
