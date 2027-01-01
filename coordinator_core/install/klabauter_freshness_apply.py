"""coordinator_core.install.klabauter_freshness_apply — probe, fetch, guarded fast-forward,
engine-leg deferral, mapped installer re-run and surface-once for a klabauter checkout.

Builds on the pure names in `klabauter_freshness`. Never discards, stashes, rebases or
merges non-ff: a dirty or diverged tree only surfaces. Installers run in-process.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

from coordinator_core.git.run import GitResult, run_git
from coordinator_core.install import klabauter_freshness as kf
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

UNIMATRIX_INSTALLER_RELPATH = ("coordinator", "bin", "unimatrix-install.py")
UNIMATRIX_DEST_DIRNAME = "unimatrix"
UNIMATRIX_SEND_SCRIPT = "unimatrix-send.py"
UNIMATRIX_ROUTER_SCRIPT = "unimatrix-peer-router.py"


@dataclass
class FreshnessResult:
    """Outcome of one `apply_freshness` call. `moved` is True only when a ref moved."""

    action: str = kf.ACTION_CURRENT
    reason: str = ""
    hostname: str = ""
    local_sha: str = ""
    origin_sha: str = ""
    moved: bool = False
    changed_paths: list = field(default_factory=list)
    installers_run: list = field(default_factory=list)
    installer_errors: dict = field(default_factory=dict)
    stale_installs: list = field(default_factory=list)
    router: Optional[dict] = None  # restart result {"stopped", "old_pid", "new_pid"}; None when no restart ran
    verify: Optional[dict] = None  # verify_installed_stamps() result; None when no verification ran
    surfaced: bool = False
    fetch_error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Probe:
    """One status read of a checkout. `upstream` is empty for a detached or untracked branch."""

    local_sha: str
    upstream: str
    ahead: int
    behind: int
    dirty: bool


def _git(checkout: Path, *args: str, remote: bool = False) -> GitResult:
    """A timeout or unspawnable git is a nonzero `returncode` (-1 / 127), never an exception."""
    return run_git(
        ["--no-optional-locks", *args],
        cwd=str(checkout),
        remote=remote,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def probe(checkout: Path) -> Optional[Probe]:
    """One `git status` read: HEAD sha, upstream, ahead/behind, tracked-file dirtiness.

    `None` when `checkout` is not a readable git work tree. Untracked files are not
    dirt (`-uno`): a conflicting one makes the later `--ff-only` refuse, which is
    reported as a failed move, not a moved ref.
    """
    try:
        out = _git(checkout, "status", "--porcelain=v2", "--branch", "-uno")
    except OSError:
        return None
    if out.returncode != 0:
        return None
    sha = upstream = ""
    ahead = behind = 0
    dirty = False
    for line in out.stdout.splitlines():
        if line.startswith("# branch.oid "):
            sha = line.split(" ", 2)[2]
        elif line.startswith("# branch.upstream "):
            upstream = line.split(" ", 2)[2]
        elif line.startswith("# branch.ab "):
            parts = line.split()
            ahead, behind = int(parts[2].lstrip("+")), abs(int(parts[3]))
        elif not line.startswith("#"):
            dirty = True
    if not sha or sha == "(initial)":
        return None
    return Probe(sha, upstream, ahead, behind, dirty)


def fetch(checkout: Path) -> str:
    """`git fetch` of the branch's upstream remote; returns an error line, `""` on success.

    A remote round trip: callers run this off the sync path only. Bounded by
    `run_git`'s remote lane (30s process); a call site cannot buy more.
    """
    try:
        out = _git(checkout, "fetch", "--quiet", remote=True)
    except OSError as exc:
        return f"fetch failed: {exc}"
    return "" if out.returncode == 0 else f"fetch failed: {out.stderr.strip()[:200]}"


def _rev(checkout: Path, ref: str) -> str:
    try:
        out = _git(checkout, "rev-parse", "--verify", "--quiet", ref)
    except OSError:
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def engine_leg_in_flight(
    engine_root: Path,
    *,
    sup_count: Callable[[Path], Optional[int]] | None = None,
    door_count: Callable[[Path], Optional[int]] | None = None,
    own_pid: Optional[int] = None,
) -> int:
    """1 when an engine leg other than this pass is in flight at `engine_root`, else 0.

    Staged runs between legs hold no request and never count. When this pass is served by the
    root's own supervisor (its discovery pid is this process), its own request is subtracted from
    both probes; an unanswerable probe (None) reads in flight.
    """
    from coordinator_core.warm import front_door, supervisor

    sup_count = sup_count or supervisor.in_flight_count
    door_count = door_count or front_door.in_flight_count
    sup, door = sup_count(engine_root), door_count(engine_root)
    if sup is None or door is None:
        return 1
    record = supervisor.read_discovery(engine_root)
    pid = own_pid if own_pid is not None else os.getpid()
    if isinstance(record, dict) and record.get("pid") == pid:
        sup, door = max(sup - 1, 0), max(door - 1, 0)
    return 1 if sup > 0 or door > 0 else 0


def _load_unimatrix_installer(checkout: Path):
    path = Path(checkout).joinpath(*UNIMATRIX_INSTALLER_RELPATH)
    spec = importlib.util.spec_from_file_location("_klabauter_unimatrix_install", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def unimatrix_stale(checkout: Path, settings_home: Path) -> tuple:
    """Installed unimatrix copies that differ from the checkout source (refresh-only).

    Empty when the destination dir does not exist: a box that never installed
    unimatrix is not seeded here.
    """
    dest = Path(settings_home) / UNIMATRIX_DEST_DIRNAME
    src = Path(checkout) / "coordinator" / "bin"
    if not dest.is_dir() or not src.is_dir():
        return ()
    try:
        module = _load_unimatrix_installer(checkout)
        wanted = list(module.VENDORED_SCRIPTS) + sorted(
            module.script_closure(src) - set(module.VENDORED_SCRIPTS)
        )
    except Exception:
        return ()
    send = getattr(module, "SEND_SCRIPT", UNIMATRIX_SEND_SCRIPT)
    if (dest / send).is_file() and send not in wanted:
        wanted.append(send)
    wanted += [
        p.relative_to(src).as_posix()
        for p in sorted((src / "_unimatrix").rglob("*.py"))
        if "__pycache__" not in p.parts
    ]
    wanted += [f"lib/{n}" for n in module.VENDORED_LIB if (src / "lib" / n).is_file()]
    source = {n: d for n in wanted if (d := _digest(src / n)) is not None}
    installed = {n: _digest(dest / n) for n in source}
    return kf.stale_installs(source, installed)


def _router_stale(checkout: Path, settings_home: Path) -> bool:
    """True when a live installed router runs code other than the installed closure."""
    dest = Path(settings_home) / UNIMATRIX_DEST_DIRNAME
    if not dest.is_dir():
        return False
    try:
        module = _load_unimatrix_installer(checkout)
        return bool(module.router_runs_stale_code(dest) and module.router_is_live(dest))
    except Exception:
        return False


def verify_installed_stamps(checkout: Path, settings_home: Path) -> dict:
    """Check the installed Unimatrix copies and launcher against the ROLLED `checkout`.

    Returns {"ok", "failures": [{"path", "reason"}], "skipped", "engine_stamp"}. The reference is
    `checkout`'s own `coordinator_core/_engine_stamp`, never `coordinator_engine_root()`. Installed
    scripts are compared by bytes (byte equality to a stamped checkout is their stamp identity);
    the launcher by its provenance record. `skipped` lists checks not applicable (no unimatrix
    destination dir on the box).
    """
    from coordinator_core.install import door_install

    checkout, settings_home = Path(checkout), Path(settings_home)
    failures: list = []
    skipped: list = []

    def fail(path: object, reason: str) -> None:
        failures.append({"path": str(path), "reason": reason})

    stamp_path = checkout / "coordinator_core" / "_engine_stamp"
    try:
        engine_stamp = stamp_path.read_text(encoding="utf-8").strip()
    except OSError:
        engine_stamp = ""
    if not engine_stamp:
        fail(stamp_path, "rolled checkout has no readable, non-empty engine stamp")

    dest = settings_home / UNIMATRIX_DEST_DIRNAME
    src = checkout / "coordinator" / "bin"
    if dest.is_dir():
        for name in (UNIMATRIX_SEND_SCRIPT, UNIMATRIX_ROUTER_SCRIPT):
            want, have = _digest(src / name), _digest(dest / name)
            if want is None:
                fail(src / name, "rolled checkout source script unreadable")
            elif have is None:
                fail(dest / name, "installed script absent or unreadable")
            elif have != want:
                fail(dest / name, "installed script differs from the rolled checkout")
        try:
            module = _load_unimatrix_installer(checkout)
            if module.router_is_live(dest) and module.router_runs_stale_code(dest):
                fail(dest / UNIMATRIX_ROUTER_SCRIPT, "live router runs code other than the installed closure")
        except Exception as exc:
            fail(dest, f"router state unverifiable: {type(exc).__name__}: {exc}")
    else:
        skipped.append("unimatrix")

    bin_dst = settings_home / "bin"
    record_path = door_install.installed_provenance_path(bin_dst)
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict) or not record.get("engine_stamp"):
        fail(record_path, "launcher provenance record absent, unreadable or carries no engine stamp")
    elif engine_stamp:
        drift = door_install.launcher_engine_stamp_drift(bin_dst, checkout)
        if drift is not None:
            fail(record_path, drift)

    return {"ok": not failures, "failures": failures, "skipped": skipped, "engine_stamp": engine_stamp}


def _vendored_lib(checkout: Path) -> tuple:
    try:
        return tuple(_load_unimatrix_installer(checkout).VENDORED_LIB)
    except Exception:
        return ()


def _run_unimatrix(checkout: Path, settings_home: Path, engine_root: Optional[Path]) -> dict:
    """Refresh the installed copy and restart a live router on other code: {"copied", "router"}.

    A box with no installed unimatrix dir is never seeded: returns `skipped`. The optional
    send script is copied when already installed, and a live router is restarted whenever
    anything was copied.
    """
    dest = Path(settings_home) / UNIMATRIX_DEST_DIRNAME
    if not dest.is_dir():
        return {"copied": [], "router": None, "skipped": "unimatrix not installed"}
    module = _load_unimatrix_installer(checkout)
    src = Path(checkout) / "coordinator" / "bin"
    say = lambda _line: None  # noqa: E731
    out = module.refresh_installed_copy(src, dest, say)
    send = getattr(module, "SEND_SCRIPT", UNIMATRIX_SEND_SCRIPT)
    if (dest / send).is_file() and (src / send).is_file():
        module._copy_if_changed(src / send, dest / send, out["copied"].append)
    if out["copied"] and out.get("router") is None and module.router_is_live(dest):
        out["router"] = module.restart_installed_router(dest, say) or {}
    return out


def _run_launcher(checkout: Path, settings_home: Path, engine_root: Optional[Path]) -> None:
    from coordinator_core.install import door_install

    door_install.install_door(Path(settings_home) / "bin", Path(checkout))


def refresh_unimatrix_if_stale(checkout: Path, settings_home: Path) -> Optional[dict]:
    """Refresh the installed Unimatrix copy (router and relays) when it differs from `checkout` or a live
    router runs other code; `{"copied", "router"}`, or None when nothing was stale."""
    if not (unimatrix_stale(checkout, settings_home) or _router_stale(checkout, settings_home)):
        return None
    return _run_unimatrix(checkout, settings_home, None)


#: Pauses before a router that did not say what it is gets asked again: a busy one must not fail a good install.
ROUTER_ASK_PAUSES_S = (1.0, 3.0)


def _router_holder(module, dest: Path) -> dict:
    """`installed_router_holder`, asked again after each pause while the holder does not answer."""
    holder = module.installed_router_holder(dest)
    for pause in ROUTER_ASK_PAUSES_S:
        if holder.get("program") != "unknown":
            break
        time.sleep(pause)
        holder = module.installed_router_holder(dest)
    return holder


def settle_router(checkout: Path, settings_home: Path) -> Optional[str]:
    """Who routes the box after an install, as `pid N, <program>`. A holder other than the installed router is replaced
    once, one that does not say what it is never; `error: ...` when it still is another. None on a box without Unimatrix, one where it is off or handed to the
    native engine, and one where nobody routed."""
    dest = Path(settings_home) / UNIMATRIX_DEST_DIRNAME
    if not dest.is_dir() or (dest / "DISABLED").exists():
        return None
    module = _load_unimatrix_installer(checkout)
    holder = _router_holder(module, dest)
    if not holder:
        return None
    failure = ""
    if not holder["ours"] and holder["program"] != "unknown":
        if holder["program"] is None and not (dest / "router" / "router.pid.json").is_file():
            return None
        try:
            module.restart_installed_router(dest, lambda _line: None)
        except Exception as exc:  # noqa: BLE001 -- the holder below is the verdict
            failure = f"; restart: {type(exc).__name__}: {exc}"
        holder = _router_holder(module, dest)
    said = f"pid {holder['pid']}, {holder['program']}" if holder["program"] else "nobody"
    return said if holder["ours"] else f"error: routed by {said}, not by {UNIMATRIX_ROUTER_SCRIPT}{failure}"


def ensure_link_job(checkout: Path, settings_home: Path) -> Optional[str]:
    """Load the macOS link job when it is installed but not loaded (`ensure_login_agent_loaded` of the installer)."""
    if sys.platform != "darwin" or not Path(checkout).joinpath(*UNIMATRIX_INSTALLER_RELPATH).is_file():
        return None
    dest = Path(settings_home) / UNIMATRIX_DEST_DIRNAME
    return _load_unimatrix_installer(checkout).ensure_login_agent_loaded(dest)


def refresh_installer_copies(checkout: Path, settings_home: Path) -> list:
    """Upgrade each existing copy of the Unimatrix installer (beside the vendored scripts, under the Vibe home) that is
    an unmodified shipped revision and differs from `checkout`'s; never creates one. Returns the upgraded paths."""
    src = Path(checkout) / "coordinator" / "bin"
    if not (src / UNIMATRIX_INSTALLER_RELPATH[-1]).is_file():
        return []
    module = _load_unimatrix_installer(checkout)
    return module.upgrade_installer_copies(src, Path(settings_home) / UNIMATRIX_DEST_DIRNAME)


def refresh_claude_author_copies(checkout: Path, settings_home: Path) -> Optional[list]:
    """Bring each existing byte copy of `claude-author` level with `checkout`'s; never creates one. Returns the
    replaced paths, or None when the box has no byte copy. The one in `~/.local/bin` comes first on PATH, so a
    stale copy starts every session with the old plugin set. A symlink or a forwarder already runs `checkout`'s file."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    src = Path(checkout) / "coordinator" / "bin" / "claude-author.py"
    if not src.is_file():
        return None
    body = src.read_bytes()
    # invariant: `~` is the settings home's parent, so a sandboxed settings home never reaches the real one.
    home = Path(settings_home)
    copies = [
        p for p in (home.parent / ".local" / "bin" / "claude-author", home / "bin" / "claude-author")
        if p.is_file() and not p.is_symlink() and b"exec_cli(" not in p.read_bytes()
    ]
    if not copies:
        return None
    stale = [p for p in copies if p.read_bytes() != body]
    for path in stale:
        mode = path.stat().st_mode | 0o111
        atomic_write_bytes(path, body)
        os.chmod(path, mode)
    return stale


def _run_bin_shims(checkout: Path, settings_home: Path, engine_root: Optional[Path]) -> None:
    from coordinator_core.hooks.support import bin_impl_drift

    bin_impl_drift.check_and_refresh(Path(settings_home) / "bin")


def _run_currency_cache(checkout: Path, settings_home: Path, engine_root: Optional[Path]) -> None:
    from coordinator_core.warm import skew

    skew.write_currency_cache(Path(engine_root or checkout), Path(checkout))


DEFAULT_INSTALLERS: Mapping[str, Callable[[Path, Path, Optional[Path]], object]] = {
    kf.INSTALLER_UNIMATRIX: _run_unimatrix,
    kf.INSTALLER_BIN_SHIMS: _run_bin_shims,
    kf.INSTALLER_CURRENCY_CACHE: _run_currency_cache,
    kf.INSTALLER_LAUNCHER: _run_launcher,
}


def read_record(settings_home: Path) -> object:
    """The persisted surfaced record, `None` when absent or unreadable."""
    try:
        return json.loads(kf.freshness_record_path(settings_home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_record(settings_home: Path, key: kf.SurfacedKey) -> None:
    path = kf.freshness_record_path(settings_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(kf.key_to_record(key), sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _clear_record(settings_home: Path) -> None:
    try:
        kf.freshness_record_path(settings_home).unlink()
    except OSError:
        pass


def apply_freshness(
    checkout: Path,
    settings_home: Path,
    *,
    do_fetch: bool = True,
    hostname: Optional[str] = None,
    engine_root: Optional[Path] = None,
    live_runs: Optional[Callable[[], int]] = None,
    installers: Optional[Mapping[str, Callable]] = None,
) -> FreshnessResult:
    """Compare `checkout` to its upstream and act on the verdict.

    A set engine-roll hold ends the call before anything is fetched, moved or installed. Else it
    fetches (unless `do_fetch` is False), probes once, and fast-forwards only a
    behind, clean, non-diverged tree with no engine leg in flight (staged runs between legs
    do not block it). Dirty and diverged trees surface once per `SurfacedKey`. Stale
    installed unimatrix copies are
    re-installed on every verdict except `deferred_live_run`, ref moved or not; a moved ref always
    runs the unimatrix and launcher installers. Every verdict but `deferred_live_run` ends with
    `result.verify`. Installer failures are recorded, never raised.
    """
    checkout, settings_home = Path(checkout), Path(settings_home)
    installers = DEFAULT_INSTALLERS if installers is None else installers
    live_runs = live_runs or (lambda: engine_leg_in_flight(engine_root or checkout))
    result = FreshnessResult(hostname=hostname or socket.gethostname())

    from coordinator_core.warm.engine_roll import standing_hold

    held = standing_hold()
    if held is not None:
        result.reason = f"hold set: {held}"
        return result
    if do_fetch:
        result.fetch_error = fetch(checkout)
    snap = probe(checkout)
    if snap is None:
        result.reason = "not a readable git checkout"
        return result
    result.local_sha = snap.local_sha
    result.origin_sha = _rev(checkout, snap.upstream) if snap.upstream else ""
    if not result.origin_sha:
        result.origin_sha = snap.local_sha
        result.reason = "no upstream to compare"

    needs_run_check = snap.behind > 0 and snap.ahead == 0 and not snap.dirty
    verdict = kf.decide(
        snap.local_sha,
        result.origin_sha,
        snap.ahead,
        snap.behind,
        snap.dirty,
        live_runs() if needs_run_check else 0,
    )
    result.action = verdict.action
    result.reason = result.reason or verdict.reason

    to_run: list = []
    if verdict.action == kf.ACTION_FAST_FORWARD:
        merge = _git(checkout, "merge", "--ff-only", result.origin_sha)
        if merge.returncode != 0:
            result.reason = f"ff-only refused: {merge.stderr.strip()[:200]}"
            result.action = kf.ACTION_CURRENT
        else:
            new_sha = _rev(checkout, "HEAD")
            diff = _git(checkout, "diff", "--name-only", f"{snap.local_sha}..{new_sha}")
            result.changed_paths = diff.stdout.split()
            result.moved = new_sha != snap.local_sha
            result.local_sha = new_sha
            lib = (
                _vendored_lib(checkout)
                if any(p.startswith(kf.UNIMATRIX_LIB_PREFIX) for p in result.changed_paths)
                else ()
            )
            to_run = list(kf.installers_for(result.changed_paths, lib))
            if result.moved:
                forced = (kf.INSTALLER_UNIMATRIX, kf.INSTALLER_LAUNCHER)
                to_run = [n for n in forced if n not in to_run] + to_run
                to_run.sort(key=lambda n: n != kf.INSTALLER_UNIMATRIX)

    if verdict.action != kf.ACTION_DEFERRED_LIVE_RUN and kf.INSTALLER_UNIMATRIX not in to_run:
        result.stale_installs = list(unimatrix_stale(checkout, settings_home))
        if result.stale_installs or _router_stale(checkout, settings_home):
            to_run.insert(0, kf.INSTALLER_UNIMATRIX)

    for name in to_run:
        runner = installers.get(name)
        if runner is None:
            continue
        try:
            out = runner(checkout, settings_home, engine_root)
            if name == kf.INSTALLER_UNIMATRIX and isinstance(out, dict):
                result.router = out.get("router")
            result.installers_run.append(name)
        except Exception as exc:
            result.installer_errors[name] = f"{type(exc).__name__}: {exc}"
    # stale_installs reports what is still stale after this call, never the pre-install trigger
    # (installers_run carries that): a fleet reader takes a non-empty list as "this box runs old code".
    if kf.INSTALLER_UNIMATRIX in to_run:
        result.stale_installs = list(unimatrix_stale(checkout, settings_home))
    if verdict.action != kf.ACTION_DEFERRED_LIVE_RUN:
        try:
            result.verify = verify_installed_stamps(checkout, settings_home)
        except Exception as exc:
            result.verify = {
                "ok": False,
                "failures": [{"path": str(checkout), "reason": f"verify raised {type(exc).__name__}: {exc}"}],
                "skipped": [],
                "engine_stamp": "",
            }

    state = kf.surfaced_state_for(verdict.action)
    if state is None:
        _clear_record(settings_home)
    else:
        key = kf.SurfacedKey(result.hostname, snap.local_sha, result.origin_sha, state)
        if kf.is_new_surface(read_record(settings_home), key):
            _write_record(settings_home, key)
            result.surfaced = True
    return result


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="klabauter-freshness-apply",
    source_module="coordinator_core.install.klabauter_freshness_apply",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/coordinator/klabauter-freshness.json",
                    reason=(
                        "_write_record(): rewrites the freshness record via a "
                        "pid-suffixed .tmp sibling + os.replace; _clear_record() "
                        "unlinks it when the checkout vanishes. No other write."
                    ),
                ),
            ),
        ),
    ),
)
