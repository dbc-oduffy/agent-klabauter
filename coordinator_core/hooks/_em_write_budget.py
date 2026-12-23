"""
coordinator_core.hooks._em_write_budget — the XS-lane / residue-window budget verdict for the EM's writes.

Purpose: one mode-free home for the verdict `nudge_em_code_dispatch` renders on an Edit/Write and the
Bash guard `guard_xs_lane_shell_write` renders on a shell write, so the guard imports this leaf and
never the hook. The leaf must not import `nudge_em_code_dispatch`, `session.mode_resolution` or
`session.fleet_mode`, directly or transitively: `test_fleet_mode_reader_set` walks the import closure
and a reader that reaches the fleet mode record widens the fleet reader set.

Invariants: signatures of `shell_write_budget` and `_budget_core` are pinned by their callers; the
hook re-binds only the names it or its tests read, so a test patching a name `_budget_core` or
`shell_write_budget` reads (e.g. `_COORDINATOR_PATH_MARKERS`) must patch THIS module, not the hook.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone

from coordinator_core._hook_envelope import COORDINATOR_PROVENANCE_MARKER, deny
from coordinator_core._settings_home import settings_home
from coordinator_core._path_contains import contains as _path_contains
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks.dispatch_escape import _resolve_session_id_op, _take_escape
from coordinator_core.hooks.doc_data_extensions import _DOC_DATA_EXTENSIONS
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session import general_work_scope, record_homes
from coordinator_core.session.engine_route_state import session_sizing_state as _session_sizing_state
from coordinator_core.session.skill_engine_role import engine_free_in_force
from coordinator_core.warp_fire import fire_command, staged_pending, staged_step
from coordinator_core import request_cwd

_EXT_EXECUTOR_MAP: dict[str, str] = {
    ".py": "python-executor",
    ".js": "js-executor",
    ".mjs": "js-executor",
    ".cjs": "js-executor",
    ".ts": "ts-executor",
    ".tsx": "ts-executor",
    ".jsx": "js-executor",
    ".sh": "shell-executor",
    ".bash": "shell-executor",
    ".rb": "ruby-executor",
    ".go": "go-executor",
    ".rs": "rust-executor",
    ".java": "jvm-executor",
    ".kt": "jvm-executor",
    ".c": "cpp-executor",
    ".cpp": "cpp-executor",
    ".cc": "cpp-executor",
    ".h": "cpp-executor",
    ".hpp": "cpp-executor",
    ".swift": "swift-executor",
    ".sql": "sql-executor",
}

# Path markers that signal coordinator-domain files -> coordinator-executor override.
_COORDINATOR_PATH_MARKERS: list[str] = [
    "coordinator/",
    "coordinator_core/",
    "plugins/coordinator",
]

_DEVOPS_FILENAME_RE = re.compile(
    r"^(?:[Mm]akefile|[Dd]ockerfile(?:\..+)?|[Rr]akefile|[Gg]runtfile\.js|[Gg]ulpfile\.js)$"
)

_SESSION_SIZING = "<this session's sizing path>"


def _fire(sizing_rel: str | None = None, host: str | None = None, session_id: str | None = None) -> str:
    staged = staged_pending(session_id)
    if staged is not None:
        return staged_step(staged or None)
    return f"Call `{fire_command(sizing_rel, host)}`, once."


def _next_call(host: str | None = None, session_id: str | None = None) -> str:
    """The next step for an EM past the hand-edit budget: the exact submit call, then the verified dirty-tree fact.
    trap: it never says "denied"; the write it rides on is let through (`deny_registry.ADVISORY_BY_RULING`). The engine runs in the submitting session's own tree and adopts its uncommitted edits at stage."""
    staged = staged_pending(session_id)
    if staged is not None:
        return staged_step(staged or None) + " Do not ask the user."
    return (f"Next call: {fire_command(None, host)}. "
            "It sees your edits; do not ask the user.")


def _host(payload: object) -> str | None:
    """The hook payload's `host` ("codex", "agy", "grok", "mistral"; absent for Claude), or None."""
    host = payload.get("host") if isinstance(payload, dict) else None
    return host if isinstance(host, str) and host else None


def sized_advisory(host: str | None = None) -> str:
    return "[em-code-dispatch nudge] EM edits route through the warp run. " + _fire(_SESSION_SIZING, host)


def route_unfired_deny(
    host: str | None = None, session_id: str | None = None, sizing_rel: str | None = None
) -> str:
    if sizing_rel:
        return f"Sized S or larger; its engine run has not fired ({sizing_rel}). " + _fire(sizing_rel, host, session_id)
    return "Sized S or larger; its engine run has not fired. " + _fire(_SESSION_SIZING, host, session_id)


_NAMED_SIZINGS: dict[str, dict[str, str]] = {}  # record root -> {run dir name: the sizing its record names}


def _record_names(path: str) -> str | None:
    """The normalized `sizing_rel` of one run record, or None when it is absent, unreadable or names none."""
    import json
    from pathlib import PurePosixPath

    try:
        with open(path, "r", encoding="utf-8") as fh:
            named = (json.load(fh) or {}).get("sizing_rel")
    except (OSError, ValueError, AttributeError):
        return None
    return PurePosixPath(named.replace("\\", "/")).as_posix() if isinstance(named, str) else None


def _scan_records(base: str, filename: str, norm: str, wanted):
    """Yield the dirs of `base` passing `wanted(name)` whose `filename` names `norm`.

    A record is read once per process and remembered, so a long record root (10,000 runs) costs one listing
    instead of one read per run; a record that named nothing is read again every time. A remembered match is
    read again before it is yielded, so a run rebound away never counts."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    known = _NAMED_SIZINGS.setdefault(base, {})
    for name in names:
        if not wanted(name):
            continue
        named, remembered = known.get(name), True
        if named is None:
            named, remembered = _record_names(os.path.join(base, name, filename)), False
        elif named == norm:
            named = _record_names(os.path.join(base, name, filename))
        if named is None:
            known.pop(name, None)
            continue
        if not remembered or known.get(name) != named:
            known[name] = named
        if named == norm:
            yield name


def _runs_naming(root: str, norm: str):
    """Names of the runs whose `run.json` names `norm`: the bound-run index first (it also holds a run rebound
    TO the sizing after this process remembered its old one), then the record root, which alone shows a run that
    arrived from another machine. Each name is yielded once."""
    from pathlib import PurePosixPath

    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    warp = os.path.join(root, RECORD_DIR_ROOT)
    prefix = f"warp-{PurePosixPath(norm).stem}-"

    def wanted(name: str) -> bool:
        return name.startswith("ask-") or name.startswith(prefix)

    seen = set()
    for name in halted_run.indexed_run_names(root, norm):
        if wanted(name) and _record_names(os.path.join(warp, name, "run.json")) == norm:
            seen.add(name)
            yield name
    for name in _scan_records(warp, "run.json", norm, wanted):
        if name not in seen:
            yield name


def _norm_rel(sizing_rel: str) -> str:
    from pathlib import PurePosixPath

    return PurePosixPath(sizing_rel.replace("\\", "/")).as_posix()


def _sizing_minted_run(root: str, sizing_rel: str) -> bool:
    """True when a run record under the repo's warp record dir names `sizing_rel` (its submission minted a run)."""
    norm = _norm_rel(sizing_rel)
    return any(True for _ in _runs_naming(root, norm)) or _research_run_names_sizing(root, norm)


def _sizing_run_names(root: str, sizing_rel: str) -> list[str]:
    """Names of the run dirs under the warp record dir whose `run.json` names `sizing_rel`."""
    return list(_runs_naming(root, _norm_rel(sizing_rel)))


def sizing_runs_all_terminal(root: str, sizings: list[str]) -> bool:
    """True when every run minted for `sizings` is halted or landed and at least one run exists, so
    no fire of theirs is live. A live research run (`_live_research_runs`), an unreadable marker or any
    error answers False (the run counts as live)."""
    try:
        from pathlib import Path

        from coordinator_core.ops import warp_run_deliverable as wrd

        names = [n for rel in sizings for n in _sizing_run_names(root, rel)]
        if not names:
            return False
        from coordinator_core import warp_live
        from coordinator_core.warm import live_runs

        return all(
            wrd._landed(Path(root), n)
            or wrd._halted(Path(root), n)
            or warp_live._holds_ended_marker(Path(root), n)
            or live_runs.run_workflow_ended(Path(root), n)
            for n in names
        ) and not any(_live_research_runs(root, _norm_rel(rel)) for rel in sizings)
    except Exception:
        return False


def _is_run_record_path(root: str, file_path: str, sizings: list[str]) -> bool:
    """True when `file_path` sits under the record dir of a run minted for one of `sizings`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    rel = _judged_target(root, file_path)
    base = RECORD_DIR_ROOT.rstrip("/")
    return any(rel.startswith(f"{base}/{n}/") for r in sizings for n in _sizing_run_names(root, r))


#: A research record that is there and cannot be read: its sizing is unknown, never "another one".
_UNREADABLE = object()
_RESEARCH_SCOPE: ContextVar[dict | None] = ContextVar("em_write_research_scan", default=None)


def _research_sizing(path: str) -> object:
    """The normalized `sizing_rel` a research submission names, None when it names none or is not there,
    `_UNREADABLE` when it is there and does not read."""
    import json

    try:
        with open(path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return _UNREADABLE
    named = record.get("sizing_rel") if isinstance(record, dict) else _UNREADABLE
    return _norm_rel(named) if isinstance(named, str) else (named if named is _UNREADABLE else None)


def _research_records(root: str) -> dict[str, object]:
    """`{submission.json path: _research_sizing}` of every `pipeline-research-*` dir under the warp record dir and
    `scratch/warp`. Listed once per `hand_write_deny` call (30,000 entries, about 27 ms); a readable record is
    read once per process. Raises OSError for a root that is there and cannot be listed."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    scope = _RESEARCH_SCOPE.get()
    if scope is not None and root in scope:
        return scope[root]
    out: dict[str, object] = {}
    for base in (os.path.join(root, RECORD_DIR_ROOT), os.path.join(root, "scratch", "warp")):
        try:
            names = os.listdir(base)
        except (FileNotFoundError, NotADirectoryError):
            continue
        known = _NAMED_SIZINGS.setdefault(base, {})
        for name in names:
            if not name.startswith("pipeline-research-"):
                continue
            path = os.path.join(base, name, "submission.json")
            named = known.get(name) or _research_sizing(path)
            if isinstance(named, str):
                known[name] = named
            if named is not None:
                out[path] = named
    if scope is not None:
        scope[root] = out
    return out


def _research_run_names_sizing(root: str, norm: str) -> bool:
    """True when a research run, live or not, was submitted for the sizing `norm`."""
    try:
        return any(named == norm and _research_sizing(path) == norm for path, named in _research_records(root).items())
    except OSError:
        return False


def _live_research_runs(root: str, norm: str) -> list[str]:
    """The research runs of the sizing `norm` that have not finished, hold no ended marker and left a trace within
    `MINTED_STALE_SECONDS`, the bar by which an ask's chained research run keeps the ask alive.

    invariant: unknown counts as live. A submission or halt marker that does not read never ends a run with a
    fresh trace, and an unlistable record root raises OSError. The trace bar keeps one broken old record from
    holding every sizing live."""
    import time
    from pathlib import Path

    names = sorted({
        os.path.basename(os.path.dirname(path)) for path, named in _research_records(root).items()
        if named is _UNREADABLE or (named == norm and _research_sizing(path) in (norm, _UNREADABLE))
    })
    if not names:
        return []
    from coordinator_core import warp_live
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import pipeline_run

    base, now = Path(root), time.time()

    def live(name: str) -> bool:
        if pipeline_run.research_finished(base, name) or warp_live._holds_ended_marker(base, name):
            return False
        seen = wrd._own_activity_epoch(base, name, now)
        return seen is not None and now - seen <= wrd.MINTED_STALE_SECONDS

    return [name for name in names if live(name)]


def warp_dir_cause(payload: dict) -> str | None:
    """A sentence naming why no minted run could be found when the repo's warp record dir is missing
    or unreadable, else None. Any error answers None."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

        root = _post_fire_root(payload)
        if not root:
            return None
        warp = os.path.join(root, RECORD_DIR_ROOT)
        try:
            os.listdir(warp)
        except OSError as exc:
            kind = "missing" if isinstance(exc, FileNotFoundError) else "unreadable"
            return f"The run record dir {RECORD_DIR_ROOT} is {kind} ({type(exc).__name__}), so no minted run could be found."
        return None
    except Exception:
        return None


_TERMINAL_SIZING_STATUSES = frozenset({"shipped", "declined", "superseded"})
_SIZING_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-")


def _utc_date(stamp: datetime) -> date:
    """The UTC calendar date of a touch-event timestamp (a naive one reads as UTC)."""
    return (stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()


def _session_minted_sizings(sizing, session_id: str, root: str, candidates: list[str]) -> list[str]:
    """The `candidates` this session's touch record holds as a timestamped `T` event (a touch, which
    cannot tell a mint from a read, so a same-day non-terminal sizing merely read is attributed; a legacy
    timestamp-less line or an `R`-released path attributes nothing), whose sizing is still current:
    `status` not terminal and the date stem not before the date of the session's first timestamped
    event. A sizing file that cannot be read is not judged terminal. Raises on a degraded record."""
    from pathlib import Path

    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.session_hub_path import session_dir_for
    from coordinator_core.session.scope import (
        _TOUCH_RECORD_FILENAME,
        _read_touch_record_as_legacy_lines,
        parse_touch_event,
    )

    sink = session_dir_for(git_common_dir(Path(root)), session_id) / _TOUCH_RECORD_FILENAME
    lines, degraded = _read_touch_record_as_legacy_lines(sink)
    if degraded:
        raise OSError("touch record degraded")
    events = [parse_touch_event(ln) for ln in lines]
    stamps = [stamp for _, stamp, _ in events if stamp is not None]
    if not stamps:
        return []
    first_day = _utc_date(min(stamps))
    claimed = {path for verb, stamp, path in events if verb == "T" and stamp is not None}
    out: list[str] = []
    for rel in candidates:
        if rel not in claimed:
            continue
        stem = _SIZING_DATE_RE.match(os.path.basename(rel))
        if stem is not None and date.fromisoformat(stem.group(1)) < first_day:
            continue
        if not os.path.isfile(os.path.join(root, rel)):
            continue
        obj = sizing._load_sizing_object(root, rel)
        if obj is not None and str(obj.get("status") or "").strip().lower() in _TERMINAL_SIZING_STATUSES:
            continue
        out.append(rel)
    return out


def unfired_sizings(payload: dict, session_id: str) -> tuple[list[str], list[str]]:
    """(touched, unfired): the repo-relative sizing paths this session minted and that are still
    current (see `_session_minted_sizings`), and those whose submission has minted no run. A sizing
    this session only read, a stale one, or a terminal one is in neither. Any error answers ([], [])."""
    try:
        from coordinator_core.hooks import nudge_unrouted_sizing as sizing

        cwd = payload.get("cwd") or request_cwd.current()
        root = sizing._repo_root({"cwd": cwd}) if isinstance(cwd, str) else None
        if not root:
            return [], []
        candidates = list(dict.fromkeys(sizing._session_touched_sizing_files(session_id, root)))
        touched = _session_minted_sizings(sizing, session_id, root, candidates)
        return touched, [rel for rel in touched if not _sizing_minted_run(root, rel)]
    except Exception:
        return [], []


_SIZED_ADVISORY = sized_advisory()

_ROUTE_UNFIRED_DENY = route_unfired_deny()


def _bootstrap_dirs() -> list[str]:
    """Machine-config/bootstrap dirs the F7 carve-out skips the nudge for.

    Mirrors JS bootstrapDirs() for the `$HOME`-rooted rungs: HOME must be set
    (matches JS's process.env.HOME guard), and those rungs are omitted when it
    is absent.

    DIVERGENCE FROM THE JS MIRROR — `<settings-home>/bin` is resolved
    independently of the HOME guard, via the canonical
    `coordinator_core._settings_home.settings_home()` (COORDINATOR_SETTINGS_HOME,
    else CLAUDE_HOME, else the platform home, with `.agent-coordinator-settings`
    appended to the latter two). That resolver has a Windows rung `Path.home()`
    that a bare `$HOME` read does not, so gating it behind `HOME` would drop the
    live executable surface's carve-out on exactly the platform where HOME is
    unset. Resolution failure (a cwd-relative COORDINATOR_SETTINGS_HOME, or an
    undeterminable home) degrades to omitting the rung, never to raising — this
    is an advisory hook on the write path.

    `~/.claude/bin` is retained as a legacy rung: its executable surface moved to
    `<settings-home>/bin` on 2026-07-28 (the old dir renamed aside), but a machine
    that has not been reinstalled since still has live bits there, and a stale
    carve-out entry costs nothing but a suppressed nudge on a dir nobody writes.

    Matching is prefix-on-abspath (see `_is_under_bootstrap_dir`), not realpath —
    a symlinked settings home is matched by the path as written, not its target.
    """
    dirs: list[str] = []

    try:
        dirs.append(str(settings_home() / "bin"))
    except (ValueError, RuntimeError, OSError):
        pass

    home = os.environ.get("HOME")
    if home:
        dirs.extend([
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".claude", "bin"),
            os.path.join(home, ".claude", "shell"),
        ])

    return dirs


def _is_under_bootstrap_dir(file_path: str) -> bool:
    abs_file = os.path.normcase(os.path.abspath(file_path))
    for d in _bootstrap_dirs():
        abs_dir = os.path.normcase(os.path.abspath(d))
        if abs_file == abs_dir or (abs_file + os.sep).startswith(abs_dir + os.sep):
            return True
    return False


def _is_outside_git_work_tree(file_path: str) -> bool:
    d = os.path.abspath(os.path.dirname(file_path))
    root = os.path.splitdrive(d)[0] + os.sep if os.name == "nt" else os.sep
    while True:
        try:
            if os.path.exists(os.path.join(d, ".git")):
                return False
        except OSError as exc:
            print(f"_em_write_budget: cannot stat {d}: {exc} (treating as not found)", file=sys.stderr)
        if d == root:
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return True


def _is_under_general_work_root(file_path: str) -> bool:
    """Target is under the registry-declared `coordinator.general_work_root`; an unset or unreadable key exempts nothing."""
    root = general_work_scope.general_work_root()
    return bool(root) and _path_contains(root, file_path)


def _is_bootstrap_or_out_of_repo(file_path: str) -> bool:
    if _is_under_bootstrap_dir(file_path):
        return True
    if _is_outside_git_work_tree(file_path):
        return True
    return _is_under_general_work_root(file_path)


def _derive_executor_info(file_path: str) -> tuple[str, bool]:
    ext = os.path.splitext(file_path)[1].lower()
    basename = os.path.basename(file_path)
    norm_path = file_path.replace("\\", "/")

    if any(marker in norm_path for marker in _COORDINATOR_PATH_MARKERS):
        return "coordinator-executor", False

    by_ext = _EXT_EXECUTOR_MAP.get(ext)
    if by_ext:
        return by_ext, False

    if _DEVOPS_FILENAME_RE.match(basename):
        return "devops-executor", False

    return "generic-executor", True


def _enclosing_repo_root(abs_path: str) -> str | None:
    """Nearest ancestor of `abs_path` holding `.git`, by stat walk (no git spawn); None when there is none."""
    d = os.path.dirname(abs_path)
    while True:
        try:
            if os.path.exists(os.path.join(d, ".git")):
                return d
        except OSError:
            return None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _is_unexpanded_or_run_log(parts: list[str]) -> bool:
    """Recognize unresolved shell variables and files beneath a repo-relative run log directory."""
    variable = r"\$(?:[a-zA-Z_]\w*|\{[a-zA-Z_]\w*\})"
    if any(re.match(variable, part, re.ASCII) for part in parts if part.startswith("$")):
        return True
    return len(parts) > 4 and parts[:2] in (record_homes.home_rel("warp").split("/"), ["scratch", "warp"]) and parts[3] == "logs"


def _is_scratch_or_tmp(file_path: str) -> bool:
    """Recognize coordination scratch paths, using the enclosing repo as the path boundary."""
    import tempfile

    abs_path = os.path.abspath(file_path)
    root = _enclosing_repo_root(abs_path)
    below = os.path.relpath(abs_path, root) if root else abs_path
    parts = below.replace("\\", "/").split("/")
    if "scratch" in parts or (root is None and "scratchpad" in parts) or _is_unexpanded_or_run_log(parts):
        return True
    tmp = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    if (os.path.normcase(abs_path) + os.sep).startswith(tmp + os.sep):
        return True
    real_path = os.path.normcase(os.path.realpath(abs_path)) + os.sep
    return any(real_path.startswith(os.path.normcase(os.path.realpath(base)) + os.sep) for base in _scratch_bases(tempfile.gettempdir(), root))


def _scratch_bases(tmp_dir: str, repo_root: str | None = None) -> list[str]:
    """Non-repo scratch roots a hand write may target: the registry `paths.scratch_root` (else the
    managed Temp root) and the temp dir. Compared realpath-normalised, so a `/var` temp dir reached as
    `/private/var` still matches. A resolver error, or a registry root that is or contains `repo_root`,
    contributes only the temp dir."""
    bases = [tmp_dir]
    try:
        from coordinator_core import temp_layout

        base = str(temp_layout.scratch_root())
        real_base = os.path.normcase(os.path.realpath(base)) + os.sep
        if not (repo_root and (os.path.normcase(os.path.realpath(repo_root)) + os.sep).startswith(real_base)):
            bases.append(base)
    except Exception:
        pass
    return bases


def _is_local_state_dir(file_path: str) -> bool:
    """The first component below the enclosing repo root is `.coordinator-local` (memo-outbox drafts and
    other session-share files). A `.coordinator-local` above the repo root exempts nothing."""
    abs_path = os.path.abspath(file_path)
    root = _enclosing_repo_root(abs_path)
    if not root:
        return False
    return os.path.relpath(abs_path, root).replace("\\", "/").split("/", 1)[0] == ".coordinator-local"


def _is_cross_repo_state(file_path: str) -> bool:
    """The first two components below the enclosing repo root are `state/cross-repo` (the cross-repo
    inbox/outbox/archive). A `state/cross-repo` nested deeper, or above the repo root, exempts nothing."""
    abs_path = os.path.abspath(file_path)
    root = _enclosing_repo_root(abs_path)
    if not root:
        return False
    home = record_homes.home_rel("cross-repo").split("/")
    return os.path.relpath(abs_path, root).replace("\\", "/").split("/")[:len(home)] == home


def is_coordination_artifact(file_path: str) -> bool:
    """True for a non-product coordination path: `.coordinator-local/**`, `state/cross-repo/**`, a
    `scratch` path, a non-repo `scratchpad` path, the temp dir or `paths.scratch_root`. The one classification every DR-607 hand-write guard (Edit/Write
    and shell) admits."""
    return _is_local_state_dir(file_path) or _is_cross_repo_state(file_path) or _is_scratch_or_tmp(file_path)


def _budget_text(prefix: str, usage) -> str:
    return f"{prefix} {usage.files}/2 files, {usage.lines}/30 lines."


def _budget_deny(text: str) -> dict | None:
    return apply_guard_level("nudge-em-code-dispatch", deny("PreToolUse", text))


def _outside_session_repo(payload: dict, file_path: str) -> bool:
    """The target is outside the repo root of the payload's cwd, even when another git tree encloses it.
    No resolvable session root answers False."""
    try:
        root = _post_fire_root(payload)
        if not root or not file_path:
            return False
        real_root = os.path.normcase(os.path.realpath(root)) + os.sep
        anchored = file_path if os.path.isabs(file_path) else os.path.join(root, file_path)
        real_path = os.path.normcase(os.path.realpath(anchored)) + os.sep
        return not real_path.startswith(real_root)
    except (OSError, ValueError, TypeError):
        return False


def _in_general_work_session(payload: dict | None) -> bool:
    """The payload's cwd is a general-work session: its writes in any local checkout are not hand-write budgeted."""
    return payload is not None and general_work_scope.in_general_work_session(payload.get("cwd"))


def _budget_exempt(file_path: str, payload: dict | None = None) -> bool:
    return (
        _in_general_work_session(payload)
        or os.path.splitext(file_path)[1].lower() in _DOC_DATA_EXTENSIONS
        or _is_bootstrap_or_out_of_repo(file_path)
        or (payload is not None and _outside_session_repo(payload, file_path))
        or _is_local_state_dir(file_path)
    )


def _patch_batch(payload: dict, file_path: str) -> tuple[bool, list]:
    """(covered, siblings) for one event of a multi-file native patch. The first budget-eligible file of
    `payload["patch_projections"]` leads and prices the whole patch (`siblings` are the other eligible
    files); every other eligible file is `covered` by that one measurement. No projections: (False, [])."""
    items = payload.get("patch_projections")
    if not isinstance(items, list):
        return False, []
    eligible = [
        (item["file_path"], item["content"], item.get("event"))
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("file_path"), str)
        and isinstance(item.get("content"), str)
        and not _budget_exempt(item["file_path"], payload)
    ]
    if not any(path == file_path for path, _, _ in eligible):
        return False, []
    index = payload.get("patch_event")
    lead_event = eligible[0][2]
    leads = index == lead_event if isinstance(index, int) and isinstance(lead_event, int) else eligible[0][0] == file_path
    if not leads:
        return True, []
    return False, [(path, text) for path, text, _ in eligible[1:]]


def _with_siblings(xlb, root, rec: dict, usage, file_path: str, siblings: list):
    """`usage` plus the projected change of each sibling file of the same patch not already counted."""
    seen = {xlb._norm_rel(root, p) for p in (*rec.get("paths", []), file_path)}
    bare = {**rec, "paths": [], xlb.UNMEASURED_KEY: None}
    files, lines = usage.files, usage.lines
    for path, text in siblings:
        rel = xlb._norm_rel(root, path)
        if rel in seen:
            continue
        seen.add(rel)
        extra = xlb.measure(root, bare, path, text)
        files += extra.files
        lines += extra.lines
    over = usage.over or files > xlb.BUDGET_FILES or lines > xlb.BUDGET_LINES
    return xlb.Usage(files, lines, over)


def _post_fire_root(payload: dict) -> str:
    try:
        from coordinator_core.hooks.nudge_unrouted_sizing import _repo_root

        return str(_repo_root(payload) or "")
    except Exception:
        return ""


def _in_live_reconcile_manifest(root: str, file_path: str) -> bool:
    try:
        from coordinator_core.git import reconcile_manifest

        manifest = reconcile_manifest.read(root)
        if manifest is None:
            return False
        rel = os.path.relpath(file_path, root).replace("\\", "/").casefold()
        return any(rel == str(p).replace("\\", "/").casefold() for p in manifest.paths)
    except Exception:
        return False


def _writes_entry_safe(entry: object) -> bool:
    """A plan `writes:` entry that names a repo-relative file: not absolute under either path flavour,
    no leading `/`, `\\` or drive letter, no `..` segment."""
    from pathlib import PurePosixPath, PureWindowsPath

    if not isinstance(entry, str) or not entry.strip():
        return False
    if PurePosixPath(entry).is_absolute() or PureWindowsPath(entry).is_absolute():
        return False
    if entry[0] in "/\\" or re.match(r"[A-Za-z]:", entry):
        return False
    return ".." not in re.split(r"[\\/]", entry)


def _configured_scratch_root() -> str | None:
    """The machine-configured `paths.scratch_root` (pin env, else registry); None when unset. Never the managed-Temp fallback."""
    try:
        from coordinator_core import run_scratch

        return os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured("paths.scratch_root") or None
    except Exception:
        return None


def _session_home_root(payload: dict) -> str:
    env = payload.get("env")
    home = (env.get("CLAUDE_PROJECT_DIR") if isinstance(env, dict) else None) or os.environ.get("CLAUDE_PROJECT_DIR")
    return str(home) if home else _post_fire_root(payload)


def _run_assigns(rel: str, payload: dict, session_id: str) -> bool:
    """`rel` is in the footprint of the run this session is bound to in its home repo: the staged
    manifest's row `writes` (the plan's validated `writes:` entries, as staged), `review_declared_paths`
    and `doc_writes`. The manifest carries no per-EM assignment, so its footprint is the assignment.
    An ended run, an unbound session or an unreadable manifest assigns nothing."""
    from pathlib import Path

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import live_run_writes
    from coordinator_core.tui_status.session_status import SessionStatusStore

    home = _session_home_root(payload)
    if not home or not session_id:
        return False
    binding = SessionStatusStore().bound_run(session_id, Path(home))
    if binding is None:
        return False
    run_id = binding[1]
    if warp_live.run_is_over(Path(home), run_id):
        return False
    footprint = live_run_writes._footprint(Path(home), run_id)
    key = rel.casefold()
    return any(_writes_entry_safe(e) and e.replace("\\", "/").casefold() == key for e in footprint or ())


def recovery_checkout_assigned(file_path: str, payload: dict, session_id: str | None = None) -> bool:
    """The target lies in a git checkout under the configured `paths.scratch_root` and its repo-relative
    path is assigned: by the live merge's conflict receipt (`reconcile_manifest.read`, MERGE_HEAD-bound)
    or by the footprint of the run the session is bound to (see `_run_assigns`). Fail-closed: an unset
    scratch root, an unresolvable checkout, plan or manifest, or an unassigned path answers False."""
    try:
        if not file_path:
            return False
        scratch = _configured_scratch_root()
        if not scratch:
            return False
        anchored = file_path if os.path.isabs(file_path) else os.path.join(str(payload.get("cwd") or request_cwd.current()), file_path)
        abs_path = os.path.abspath(anchored)
        checkout = _enclosing_repo_root(abs_path)
        if not checkout:
            return False
        real_scratch = os.path.normcase(os.path.realpath(scratch)).rstrip(os.sep) + os.sep
        real_checkout = os.path.normcase(os.path.realpath(checkout)) + os.sep
        if real_checkout == real_scratch or not real_checkout.startswith(real_scratch):
            return False
        rel = os.path.relpath(abs_path, checkout).replace("\\", "/")
        if rel.split("/")[0] == ".." or rel == ".":
            return False
        if _in_live_reconcile_manifest(checkout, abs_path):
            return True
        sid = session_id or payload.get("session_id") or payload.get("sessionId") or ""
        return _run_assigns(rel, payload, str(sid))
    except Exception:
        return False


def _reset_streak_for_engine_evidence(root: str, session_id: str) -> bool:
    """Reset the code-edit streak when this session has a distinct bound engine submission/fire;
    True when the session has such a binding (an engine-ask submission), False when it has none.

    Evidence is the session's own status-store binding (`SessionStatusStore.bound_run`, O(1), no
    spawn); the fire/run id is the one-shot reset marker, so the same evidence never resets twice.
    """
    try:
        from pathlib import Path

        from coordinator_core.session import xs_lane_budget as xlb
        from coordinator_core.tui_status.session_status import SessionStatusStore

        binding = SessionStatusStore().bound_run(session_id, Path(root))
        if binding is not None:
            _owner, run_id, fire_id = binding
            xlb.reset_code_streak(root, session_id, fire_id or run_id)
            return True
    except Exception:
        pass
    return False


_CODE_NAG = "Engine-first reminder: the ask goes to the engine. The reminder repeats every tenth code edit."
_CODE_NAG_PREFIX = f"{COORDINATOR_PROVENANCE_MARKER} {_CODE_NAG}"
_CODE_EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_write_nudge_already_evaluated = ContextVar("write_nudge_already_evaluated", default=False)


@contextmanager
def reuse_write_nudge():
    """Evaluate follow-up guard chains without charging the same native write twice."""
    token = _write_nudge_already_evaluated.set(True)
    try:
        yield
    finally:
        _write_nudge_already_evaluated.reset(token)


def mark_code_nag_delivered(payload: dict, answer: Mapping) -> None:
    """Record a qualifying warning carried by the native hook's flushed advisory response."""
    if payload.get("tool_name") not in (*_CODE_EDIT_TOOLS, "apply_patch"):
        return
    nested = answer.get("hookSpecificOutput") or {}
    if answer.get("decision") == "deny" or nested.get("permissionDecision") == "deny":
        return
    context = nested.get("additionalContext") or answer.get("additionalContext")
    if not isinstance(context, str) or not any(line.startswith(_CODE_NAG_PREFIX) for line in context.splitlines()):
        return
    root = _post_fire_root(payload)
    if root and payload.get("session_id"):
        from coordinator_core.session import xs_lane_budget as xlb

        xlb.mark_code_nag_delivered(root, _resolve_session_id_op(payload))


def _gradient_verdict(payload: dict, session_id: str, file_path: str, host: str | None, root: str) -> dict | None:
    """Admit code writes until a delivered warning and continued edits earn a bounded pause."""
    from coordinator_core._hook_envelope import context_only, no_advisory
    from coordinator_core.hooks._engine_first_once import claim_once
    from coordinator_core.session import xs_lane_budget as xlb

    # Shell evaluation can discard a target's advisory when an earlier target already supplied one.
    if payload.get("tool_name") not in _CODE_EDIT_TOOLS:
        return context_only(
            "PreToolUse",
            f"Judged write: {_judged_target(root, file_path)}. " + _fire(host=host, session_id=session_id),
        )

    submitted = bool(root) and _reset_streak_for_engine_evidence(root, session_id)
    rec = xlb.read_lane(root, session_id) if root else None
    if submitted and rec is not None and not rec.get("corrupt"):
        try:
            projected = xlb.project(file_path, payload.get("tool_input") or {})
        except Exception:
            projected = None
        if projected is not None:
            usage = xlb.measure(root, rec, file_path, projected)
            if not usage.over:
                if not claim_once(session_id, "engine-first-edit"):
                    return no_advisory()
                return context_only("PreToolUse",
                    "Engine-first reminder: this ask is with the engine run; wait for its result.")
    if not rec or rec.get("code_nag_delivered") is not True:
        return context_only("PreToolUse", _CODE_NAG + " " + _fire(host=host, session_id=session_id))
    if _write_nudge_already_evaluated.get():
        return no_advisory()

    streak = xlb.code_streak(rec)
    if streak + 1 >= xlb.CONSECUTIVE_LIMIT:
        xlb.restart_code_streak(root, session_id)
        return context_only("PreToolUse",
            f"Judged write: {_judged_target(root, file_path)}. {xlb.CONSECUTIVE_LIMIT} code edits without an engine "
            "submission. " + _fire(host=host, session_id=session_id)
            + " A gap in a fired run goes through workflow.revise or a follow-up engine_ask.submit.")
    xlb.increment_code_streak(root, session_id)
    return no_advisory()


_PROSE_EXTENSIONS = (".md", ".txt")


def prose_edit_nag(payload: dict, session_id: str, file_path: str) -> dict | None:
    """Count a main-EM prose (.md/.txt) edit and answer a context-only reminder on every
    `PROSE_NAG_EVERY`-th one in a row, else None; never a deny. A subagent or worker payload, a
    non-prose path, a coordination artifact and any error answer None."""
    try:
        from coordinator_core._hook_envelope import context_only
        from coordinator_core.session import xs_lane_budget as xlb
        from coordinator_core.session.engine_route_state import is_non_em_worker_payload

        if _write_nudge_already_evaluated.get() or is_non_em_worker_payload(payload) or not file_path or not session_id:
            return None
        if os.path.splitext(file_path)[1].lower() not in _PROSE_EXTENSIONS or is_coordination_artifact(file_path):
            return None
        root = _post_fire_root(payload)
        if not root or engine_free_in_force(root, session_id, payload.get("transcript_path")):
            return None
        if _reset_streak_for_engine_evidence(root, session_id):
            return None
        count = xlb.increment_prose_streak(root, session_id)
        if count == 0 or count % xlb.PROSE_NAG_EVERY:
            return None
        return context_only("PreToolUse",
            f"Prose edits: {count} in a row without an engine submission; prose is never limited. "
            "If this is the ask, the ask goes to the engine.")
    except Exception:
        return None


def _judged_target(root: str, file_path: str) -> str:
    """`file_path` repo-relative with `/` separators when it sits under `root`, else as given."""
    try:
        rel = os.path.relpath(os.path.abspath(file_path), root) if root else ""
    except ValueError:
        rel = ""
    rel = rel.replace("\\", "/")
    return file_path.replace("\\", "/") if not rel or rel.startswith("..") else rel


def _live_runs_of(root: str, session_id: str, touched: list[str]) -> dict[str, frozenset[str] | None]:
    """`{run id: declared write paths}` for each live run of the `touched` sizings; a run whose staged
    manifest cannot be read maps to None, and a research run declares no path. A sizing with no live run
    adds nothing. Any error answers {}."""
    try:
        from pathlib import Path

        from coordinator_core import warp_live
        from coordinator_core.ops.dispatch_emit import live_run_writes

        out: dict[str, frozenset[str] | None] = {}
        for rel in touched:
            run_id = warp_live.live_run_for_sizing(Path(root), rel, session_id=session_id)
            if run_id and run_id not in out:
                out[run_id] = live_run_writes._footprint(Path(root), run_id)
            try:
                research = _live_research_runs(root, _norm_rel(rel))
            except OSError:  # an unlistable record root hides research runs, never the declared paths above
                research = []
            for name in research:
                out.setdefault(name, frozenset())
        return out
    except Exception:
        return {}


def _declaring_runs(rel: str, live: dict[str, frozenset[str] | None]) -> list[str]:
    """The live runs whose declared writes equal, contain or sit under the repo-relative `rel`."""
    from coordinator_core.ops.dispatch_emit import live_run_writes

    return sorted(live_run_writes.overlaps([rel], live))


def _live_run_advisory(rel: str, live: dict[str, frozenset[str] | None]) -> dict:
    """The no-deny envelope for a write no live run of the session declares (or whose writes are unreadable)."""
    from coordinator_core._hook_envelope import context_only

    if not live:
        return context_only("PreToolUse",
            f"Judged write: {rel}. This session's minted sizing has no live engine run that could be resolved, "
            "so the guard cannot tell whether a run declares this path and the hand write is allowed. "
            "A gap in a fired run still goes through workflow.revise or a follow-up engine_ask.submit.")
    unreadable = sorted(run for run, paths in live.items() if paths is None)
    note = f" (the writes of {', '.join(unreadable)} could not be read)" if unreadable else ""
    return context_only("PreToolUse",
        f"Judged write: {rel}. This session's live engine run {', '.join(sorted(live))} does not declare this path{note}, "
        "so the hand write is allowed. A gap in a fired run still goes through workflow.revise or a follow-up engine_ask.submit.")


_GAP_ROUTE = "A gap in a fired run goes through workflow.revise or a follow-up engine_ask.submit."


def _declared_route(holders: list[str]) -> str:
    return f"Its engine run is live and declares this path ({', '.join(holders)}); the hand write is refused."


def _refusal(session_id: str, root: str, file_path: str, route: str) -> dict | None:
    text = f"Judged write: {_judged_target(root, file_path)}. {route} {_GAP_ROUTE}"
    return apply_guard_level("nudge-em-code-dispatch", deny("PreToolUse", text), session_id=session_id)


def _declared_path_refusal(payload: dict, session_id: str, file_path: str, root: str) -> dict | None:
    """The one refusal that stands under an engine-free skill: a live run of the session declares the path."""
    touched = unfired_sizings(payload, session_id)[0]
    live = _live_runs_of(root, session_id, touched) if touched else {}
    holders = _declaring_runs(_judged_target(root, file_path), live) if live else []
    return _refusal(session_id, root, file_path, _declared_route(holders)) if holders else None


def hand_write_deny(payload: dict, session_id: str, file_path: str, host: str | None = None) -> dict | None:
    """The deny or context-only advisory for a main-EM hand write, or None when admitted (contract on
    `_judge_hand_write`), judged under one `warp_live.listing_scope` so session-wide lookups run once."""
    from coordinator_core.warp_live import listing_scope

    scan = _RESEARCH_SCOPE.set({})
    try:
        with listing_scope():
            return _judge_hand_write(payload, session_id, file_path, host)
    finally:
        _RESEARCH_SCOPE.reset(scan)


def _judge_hand_write(payload: dict, session_id: str, file_path: str, host: str | None) -> dict | None:
    """The hard deny for a main-EM hand write to a product code path (a context-only advisory when the
    session's runs are all halted), or None when it is admitted:
    a subagent or inside-engine worker payload, a doc/data/bootstrap/out-of-repo/scratch/tmp path,
    a live reconcile conflict manifest path, a `.coordinator-local` or `state/cross-repo` path, authorized terminal
    engine-failure recovery, or a recorded PM turn that directed hand work (the caller then keeps the write inside the XS lane).
    Under an engine-free skill only a path a live run of the session declares is refused.
    Fail-open: any error answers None."""
    try:
        from coordinator_core.session.engine_route_state import is_non_em_worker_payload

        if is_non_em_worker_payload(payload) or not file_path:
            return None
        if _budget_exempt(file_path, payload) or is_coordination_artifact(file_path):
            return None
        root = _post_fire_root(payload)
        if root and _in_live_reconcile_manifest(root, file_path):
            return None
        if recovery_checkout_assigned(file_path, payload, session_id):
            return None
        if _em_post_fire.hand_work_admitted(root, session_id, payload.get("cwd")):
            return None
        if engine_free_in_force(root, session_id, payload.get("transcript_path")):
            return _declared_path_refusal(payload, session_id, file_path, root)
        halted = False
        sized = _session_sizing_state(payload, session_id)[0]
        if not sized:
            return _gradient_verdict(payload, session_id, file_path, host, root)
        touched, unfired = unfired_sizings(payload, session_id)
        if unfired:
            route = route_unfired_deny(host, session_id, unfired[0])
            cause = warp_dir_cause(payload)
            if cause:
                route = f"{cause} {route}"
        elif touched:
            if sizing_runs_all_terminal(root, touched):
                if _is_run_record_path(root, file_path, touched):
                    return None
                route = "Its engine run is halted; refire it through workflow.revise or engine_ask.submit."
                halted = True
            else:
                live = _live_runs_of(root, session_id, touched)
                rel = _judged_target(root, file_path)
                holders = _declaring_runs(rel, live) if live else []
                if not holders:
                    return _live_run_advisory(rel, live)
                route = _declared_route(holders)
        else:
            route = route_unfired_deny(host, session_id)
        if halted:
            from coordinator_core._hook_envelope import context_only

            return context_only("PreToolUse", f"Judged write: {_judged_target(root, file_path)}. {route} {_GAP_ROUTE}")
        return _refusal(session_id, root, file_path, route)
    except Exception:
        import logging

        logging.getLogger(__name__).warning("hand-write deny could not evaluate: fail-open", exc_info=True)
        return None


def pm_directed(payload: dict, session_id: str) -> bool:
    """A recorded PM turn of this session directed hand work; the write is admitted inside the XS lane."""
    return _em_post_fire.pm_directed_hand_work(session_id, payload.get("cwd"))


def shell_write_budget(
    payload: dict,
    session_id: str,
    file_path: str,
    projected: str | None,
    unprojectable: str | None,
) -> dict | None:
    """Budget verdict for a main-EM shell write to `file_path` whose post-write text is `projected`.
    Runs the Edit/Write hook's exemption chain, then the lane/residue measure; returns the hook
    envelope (deny, residue context) or None. `projected=None` with an `unprojectable` reason is
    denied as unmeasurable only where a lane governs the session. Consumes an honoured escape
    sentinel, as the hook does: the escape is taken ahead of the lane check, so it is spent even
    where no lane would have denied."""
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    if is_non_em_worker_payload(payload) or not file_path:
        return None
    if (_in_general_work_session(payload) or _is_bootstrap_or_out_of_repo(file_path)
            or _outside_session_repo(payload, file_path)):
        return None
    if os.path.splitext(file_path)[1].lower() in _DOC_DATA_EXTENSIONS:
        return None
    if _is_scratch_or_tmp(file_path) and _take_escape(payload, session_id, file_path, "nudge-em-code-dispatch"):
        return None
    if recovery_checkout_assigned(file_path, payload, session_id):
        return None
    if _em_post_fire.fired(session_id, _post_fire_root(payload)):
        return None

    def _project() -> str:
        if projected is None:
            raise _Unprojectable(unprojectable or "write cannot be projected")
        return projected

    handled, result = _budget_core(payload, session_id, file_path, _project, shell=True)
    return result if handled else None


def _closed_text(rec: dict, host: str | None = None, session_id: str | None = None) -> str:
    return (f"XS budget spent. {_next_call(host, session_id)} "
            f"Put `git diff {rec['base_sha'][:12]}` in it.")


class _Unprojectable(Exception):
    """Carries the caller's own reason; rendered without an exception-type prefix."""


def _strict() -> bool:
    from coordinator_core import machine_profile

    try:
        return machine_profile.guard_level("nudge-em-code-dispatch") == "strict"
    except Exception:
        return False


def _latched_text(host: str | None = None, session_id: str | None = None) -> str:
    return "XS hand edits closed until engine-ask fires. " + _next_call(host, session_id)


def _latch(xlb, root, session_id: str, unmeasured_path: str | None = None) -> None:
    """Latches the lane so a strict guard denies further writes until engine-ask fires; never changes the verdict."""
    try:
        xlb.latch_advised(root, session_id, unmeasured_path)
    except Exception:
        pass


def arm_advised(root, session_id) -> None:
    """Latches the session's lane after an engine-ask advisory was emitted; a lane-less session gets
    an open XS lane at HEAD to carry the flag. Does nothing when the turn-state flag says an engine-free
    skill is in force. Never raises, never changes the verdict."""
    try:
        if not root or not session_id or engine_free_in_force(root, session_id):
            return
        from coordinator_core.git import git_state
        from coordinator_core.session import xs_lane_budget as xlb

        if xlb.read_lane(root, session_id) is None:
            head = git_state.head_sha(root)
            if head:
                xlb.open_xs_lane(root, session_id, head)
        xlb.latch_advised(root, session_id)
    except Exception:
        pass


def advised_deny_envelope(
    root, session_id, paths: tuple = (), host: str | None = None, transcript_path: object = None
) -> dict | None:
    """The PreToolUse deny when the lane is advised, engine-ask has not fired, no engine-free skill is in
    force, and (given `paths`) one is a product path under `root`; else None. `transcript_path` lets a
    Skill-tool load count. Passes through `apply_guard_level`."""
    try:
        if not root or not session_id:
            return None
        from coordinator_core.session import xs_lane_budget as xlb

        rec = xlb.read_lane(root, session_id)
        if rec is None or rec.get("corrupt") or not xlb.is_advised(rec):
            return None
        if _em_post_fire.fired(session_id, root) or engine_free_in_force(root, session_id, transcript_path):
            return None
        if paths and all(recovery_checkout_assigned(p, {"cwd": root}, session_id) for p in paths):
            return None
        if paths and not any(_em_post_fire.is_product_path(p, root, session_id) for p in paths):
            return None
        text = "Product writes closed until engine-ask fires. " + _fire(host=host, session_id=session_id)
        return apply_guard_level("nudge-em-code-dispatch", deny("PreToolUse", text)) or None
    except Exception:
        return None


def _charge_unmeasured(xlb, root, session_id: str, file_path: str) -> None:
    """Charges the lane a full budget for a write that could not be priced; never changes the verdict."""
    try:
        xlb.record_deny(
            root, session_id, xlb.Usage(xlb.BUDGET_FILES, xlb.BUDGET_LINES, True), [file_path]
        )
    except Exception:
        pass


def _discard_fresh(xlb, root, session_id: str) -> None:
    """Drops the XS lane this call opened so a refused write leaves none; never changes the verdict."""
    try:
        xlb.discard_fresh_xs_lane(root, session_id)
    except Exception:
        pass


def _trajectory(xlb, root, rec: dict, file_path: str) -> str:
    """' <spent and remaining budget before this write>' with a leading space; '' when the base is unreadable."""
    try:
        u = xlb.measure(root, rec, file_path, xlb._read_text(xlb._abs(root, xlb._norm_rel(root, file_path))))
    except Exception:
        return ""
    return (
        f" XS budget used {u.files}/{xlb.BUDGET_FILES} files, {u.lines}/{xlb.BUDGET_LINES} lines; "
        f"remaining {max(xlb.BUDGET_FILES - u.files, 0)} files, {max(xlb.BUDGET_LINES - u.lines, 0)} lines."
    )


def _applied_text(xlb, root, rec: dict) -> str:
    """' Applied: <file> (<n> lines), ... Revert: git checkout -- <files>.' for earlier accepted edits; '' when none."""
    try:
        changes = xlb.applied_changes(root, rec)
    except Exception:
        return ""
    if not changes:
        return ""
    listed = ", ".join(f"{rel} ({n} lines)" for rel, n in changes)
    return f" Applied: {listed}. Revert: git checkout -- {' '.join(rel for rel, _ in changes)}."


def _budget_core(
    payload: dict, session_id: str, file_path: str, project, shell: bool = False
) -> tuple[bool, dict | None]:
    """Lane open/residue/measure logic shared by the hook's `_budget_decision` and `shell_write_budget`;
    `project()` returns the post-write text or raises. `shell` marks a Bash write: at strict an
    unmeasurable one latches the lane (see `xs_lane_budget.latch_advised`)."""
    from coordinator_core.hooks.nudge_unrouted_sizing import _repo_root
    from coordinator_core.session import xs_lane_budget as xlb

    root = _repo_root(payload)
    if root is None or not session_id or _outside_session_repo(payload, file_path):
        return False, None
    if engine_free_in_force(root, session_id, payload.get("transcript_path")):
        return True, None
    host = _host(payload)
    opened_here = False
    try:
        s_plus = xlb.touched_s_or_larger(session_id, root)
        rec = xlb.read_lane(root, session_id)
        if rec is not None and rec.get("kind") != xlb.KIND_XS:
            return False, None
        if rec is None and not s_plus and not _session_sizing_state(payload, session_id)[0]:
            from coordinator_core.git import git_state

            head = git_state.head_sha(root)
            if head and xlb.open_xs_lane(root, session_id, head):
                opened_here = True
                rec = xlb.read_lane(root, session_id)
        unfired = False
        if s_plus:
            from coordinator_core.session.engine_route_state import PHASE_UNFIRED, session_route_phase

            unfired = (
                session_route_phase(root, session_id) == PHASE_UNFIRED
                and not _session_sizing_state(payload, session_id)[1]
            )
    except Exception:
        return False, None
    if unfired:
        return True, _budget_deny(route_unfired_deny(host, session_id))
    if rec is None:
        return False, None
    kind = rec.get("kind")
    if s_plus:
        return False, None
    over_text = lambda u: _budget_text("XS budget spent (projected):", u) + " Size S or larger. " + _fire(host=host, session_id=session_id)
    if rec.get("corrupt"):
        return True, _budget_deny(over_text(xlb.Usage(0, 0, True)))
    if xlb.deny_count(rec) >= xlb.GOLF_DENY_LIMIT:
        return True, _budget_deny(_closed_text(rec, host, session_id))
    covered, siblings = _patch_batch(payload, file_path)
    if covered:
        if opened_here:
            _discard_fresh(xlb, root, session_id)
        return True, None
    try:
        usage = _with_siblings(xlb, root, rec, xlb.measure(root, rec, file_path, project()), file_path, siblings)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _Unprojectable) else f"{type(exc).__name__}: {exc}"
        text = f"Budget unmeasurable ({reason}).{_trajectory(xlb, root, rec, file_path)} Size S or larger. {_fire(host=host, session_id=session_id)}"
        if shell and _strict():
            _latch(xlb, root, session_id, file_path)
            _charge_unmeasured(xlb, root, session_id, file_path)
        elif opened_here:
            _discard_fresh(xlb, root, session_id)
        return True, _budget_deny(text)
    if usage.over:
        if opened_here:
            _discard_fresh(xlb, root, session_id)
        else:
            try:
                denies = xlb.record_deny(root, session_id, usage, [*rec.get("paths", []), file_path])
            except Exception:
                denies = 0
            if denies >= xlb.GOLF_DENY_LIMIT:
                return True, _budget_deny(_closed_text(rec, host, session_id))
        return True, _budget_deny(over_text(usage) + ("" if opened_here else _applied_text(xlb, root, rec)))
    if _strict() and xlb.is_advised(rec):
        return True, _budget_deny(_latched_text(host, session_id))
    try:
        for path in (file_path, *(path for path, _ in siblings)):
            xlb.add_path(root, session_id, path)
    except Exception:
        pass
    return True, None
