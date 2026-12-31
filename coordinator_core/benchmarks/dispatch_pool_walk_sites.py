"""Process time of each dispatch-pool lookup that was a folder walk or an unbounded git wait, old against current.

For every changed site the `before` is a frozen copy of the lookup as it stood at 74c4c30438 and the `after`
is the function now in the tree, both called on live inputs picked from the repo (newest run with a stage
receipt, newest sizing with a baton, and so on). A site with no live input prints `no live input`; a helper a
later change adds prints `pending` until it exists. Time is `time.process_time` plus the children's user and
system time from `os.times`, median of REPS calls after one warm-up call. Windows `os.times` reports no child
time, so a git child of `_dirty_journaled` is not billed there. The command is read-only: it never calls a
function that writes, and it sets `GIT_OPTIONAL_LOCKS=0` so a `git status` leaves the index alone.

Run: `python -m coordinator_core.benchmarks.dispatch_pool_walk_sites --repo .`
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

REPS = 5
RECENT_RUNS = 400
FROZEN_AT = "74c4c30438"


def cpu_seconds() -> float:
    """Process CPU of this interpreter plus its reaped children, in seconds; children read 0 on Windows."""
    t = os.times()
    return time.process_time() + t.children_user + t.children_system


def median_ms(call: Callable[[], object], reps: int = REPS) -> float:
    """Median process time of `call` in ms over `reps` calls after one warm-up call."""
    call()
    samples = []
    for _ in range(reps):
        c0 = cpu_seconds()
        call()
        samples.append((cpu_seconds() - c0) * 1000.0)
    return round(statistics.median(samples), 2)


def recent_run_dirs(root: Path, limit: int = RECENT_RUNS) -> list[Path]:
    """The `limit` most recently modified run record folders under state/warp, newest first."""
    base = root / "state" / "warp"
    try:
        with os.scandir(base) as it:
            stamped = [(e.stat().st_mtime_ns, e.path) for e in it if e.is_dir()]
    except OSError:
        return []
    stamped.sort(reverse=True)
    return [Path(p) for _m, p in stamped[:limit]]


# ---- frozen lookups (74c4c30438) -------------------------------------------------------------------


def before_expand_run_created_dirs(repo_root, dirs, existing_at_start=()) -> list:
    """ask_footprint.expand_run_created_dirs as frozen."""
    from coordinator_core.ops.dispatch_emit.ask_footprint import is_admitted_write

    root = Path(repo_root).resolve()
    start = {str(d).replace("\\", "/").strip("/") for d in existing_at_start}
    found: dict = {}
    for entry in dirs:
        rel = str(entry).replace("\\", "/").rstrip("/")
        if not is_admitted_write(rel) or rel in start:
            continue
        base = (root / rel).resolve()
        if not base.is_dir() or root not in base.parents:
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and not path.is_symlink():
                found.setdefault(path.relative_to(root).as_posix(), None)
    return list(found)


def before_baton_plan_paths(root: Path, sizing) -> list:
    """ask_gate._baton_plan_paths as frozen."""
    from coordinator_core.ops.dispatch_emit.ask_gate import _fold_rel, _plan_fm

    baton = _fold_rel(sizing.get("baton"))
    if not baton or baton.startswith("/") or ":" in baton or ".." in baton.split("/"):
        return []
    baton_id = _fold_rel(_plan_fm(root / baton, "id")) or _fold_rel(_plan_fm(root / baton, "handoff_id"))
    if not baton_id or "/" in baton_id or any(c in baton_id for c in "*?[]"):
        return []
    plans = root / "docs" / "plans"
    return sorted({*plans.glob(f"*-{baton_id}.md"), *plans.glob(f"*/*-{baton_id}.md")}, reverse=True)


def _before_archived_sizing_names(base: str) -> dict:
    found: dict = {}
    for _dir, _subdirs, files in os.walk(os.path.join(base, "archive", "sizings")):
        for name in files:
            found[name] = found.get(name, 0) + 1
    return found


def before_sizing_missing(root, sizing_rel: str) -> bool:
    """halt_pauses._sizing_missing as frozen (its archive walk, memoised per call scope)."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    base = os.fspath(root)

    def missing() -> bool:
        if call_io_scope.scope_open():
            names = call_io_scope.memo("halt-pauses-archived-sizings", base, lambda: _before_archived_sizing_names(base))
            if names.get(sizing_rel.replace("\\", "/").rsplit("/", 1)[-1]) == 1:
                return False
        return rl.sizing_is_missing(Path(root), sizing_rel)

    return call_io_scope.memo("halt-pauses-sizing-missing", f"{base}\0{sizing_rel}", missing)


def before_dirty_journaled(root: Path, journaled: frozenset, changed: set) -> set:
    """halted_record_eviction._dirty_journaled as frozen (git status with no timeout)."""
    from coordinator_core.win_portability import no_console_creationflags

    rest = sorted(p for p in journaled if p not in changed and (root / p).is_file())
    if not rest:
        return set()
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", *rest],
            cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags(),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {e[3:] for e in out.split("\0") if len(e) > 3 and e[3:] in journaled}


def before_parked_successor(root: Path, run_id: str, run: dict) -> Optional[str]:
    """The existing-successor lookup of requirements_ledger._mint_parked_successor as frozen (read only)."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac, op
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    head = f"warp-{op._unstamped_stem(run['sizing_rel'])}-"
    for cand in sorted(rl.run_dir(root, run_id).parent.glob(f"{head}*")):
        found = rl.read_run(cand) if cand.is_dir() else None
        if (
            found is not None and found.get(rl.RESUMED_FROM_FIELD) == run_id
            and not (cand / "manifest.json").exists() and ac.stop_after_plan_live(cand)
        ):
            return cand.name
    return None


def before_note_lineage(repo_root: Path, run_id: str, target: dict) -> set:
    """The holder and view discovery of requirements_ledger._retract_everywhere as frozen (read only)."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    def file_mentions(path: Path, needle: str) -> bool:
        try:
            return needle in path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    key = (target["note"], target["at"])
    base = rl.run_dir(repo_root, run_id).parent
    holders: dict = {}
    candidates = {run_id, target["run"]} | {
        p.parent.name for p in base.glob(f"*/{rl.NOTES_FILE}") if file_mentions(p, target["at"])
    }
    for rid in sorted(candidates):
        if not safe_id(rid):
            continue
        for e in rl._note_entries(rl.run_dir(repo_root, rid), rid):
            if (e["note"], e["at"]) == key and e["retracted"] is None:
                holders[rid] = e["id"]
                break
    views = set(holders)
    for _ in range(rl.CARRIED_HOP_CAP):
        more = {
            p.parent.name for p in base.glob("*/run.json")
            if p.parent.name not in views and any(r in p.read_text(encoding="utf-8", errors="replace") for r in views)
        }
        views |= {r for r in more if safe_id(r)}
        if not more:
            break
    return views


def _before_reader_candidates(root: Path, prefix: str) -> list:
    from coordinator_core.ops.dispatch_emit import reply_sidecar
    from coordinator_core.ops.dispatch_emit.stage_ancestry_restore_op import _READER_PREFIX

    out: list = []
    folder = root / reply_sidecar.READER_ROOT
    try:
        paths = sorted(folder.glob(f"{prefix}*.js"))
    except OSError:
        return out
    for path in paths:
        try:
            script = path.read_text(encoding="ascii")
            if not script.startswith(_READER_PREFIX) or not script.rstrip().endswith(";"):
                continue
            literal = script[len(_READER_PREFIX):].rstrip()[:-1]
            out.append(json.loads(literal).encode("ascii"))
        except (OSError, ValueError, UnicodeError):
            continue
    return out


def _before_spill_candidates(root: Path, run_id: str, prefix: str) -> list:
    out: list = []
    try:
        paths = sorted((root / "scratch" / "warp").glob(f"{run_id}.staged-{prefix}*.spill.json"))
    except OSError:
        return out
    for path in paths:
        try:
            out.append(path.read_bytes())
        except OSError:
            continue
    return out


def _before_twin_candidates(root: Path, run_id: str, prefix: str) -> list:
    from coordinator_core.ops.dispatch_emit import nested_run_contract
    from coordinator_core.ops.dispatch_emit.stage_ancestry_restore_op import _STAGED_INLINE

    out: list = []
    try:
        paths = sorted((root / "scratch" / "warp").glob(f"{run_id}.staged-{prefix}*.workflow.mjs"))
    except OSError:
        return out
    for path in paths:
        try:
            script = path.read_text(encoding="utf-8")
            found = _STAGED_INLINE.search(script)
            if found is None:
                continue
            payload, _ = json.JSONDecoder().raw_decode(script, found.end())
            text = payload["text"]
            pack = payload.get(nested_run_contract.STAGED_PACK_KEY)
            if pack:
                parts = text.split(pack["m"])
                for i in range(1, len(parts), 2):
                    parts[i] = pack["t"][int(parts[i], 36)]
                text = "".join(parts)
            out.append(text.encode("ascii"))
        except (OSError, ValueError, KeyError, IndexError, TypeError, UnicodeError):
            continue
    return out


def before_store_manifest(root: Path, run_id: str, prefix: str) -> tuple:
    """stage_ancestry_restore_op._store_manifest as frozen: reader, spill and twin stores globbed by prefix."""
    import hashlib

    for name, candidates in (
        ("reader", lambda: _before_reader_candidates(root, prefix)),
        ("spill", lambda: _before_spill_candidates(root, run_id, prefix)),
        ("twin", lambda: _before_twin_candidates(root, run_id, prefix)),
    ):
        for raw in candidates():
            if hashlib.sha256(raw).hexdigest().startswith(prefix):
                return raw, name
    return None, None


def before_codex_session_file(session_id: str) -> Optional[Path]:
    """stage_rag_gate_op._codex_session_file as frozen."""
    if Path(session_id).name != session_id or any(c in session_id for c in "*?[]"):
        return None
    base = os.environ.get("CODEX_HOME")
    root = (Path(base) if base else Path.home() / ".codex") / "sessions"
    try:
        hits = list(root.glob(f"*/*/*/rollout-*-{session_id}.jsonl"))
    except OSError:
        return None
    return hits[0] if len(hits) == 1 and hits[0].is_file() else None


def before_adjacent_tests(root: Path, sources: list) -> list:
    """xs_scout_values._adjacent_tests as frozen."""
    from itertools import islice

    from coordinator_core.ops.dispatch_emit import xs_scout_values

    found: list = []
    for src in sources:
        rel = Path(src)
        stem = rel.stem
        names = (f"test_{stem}*.py", f"{stem}_test.py", f"{stem}.test.*", f"{stem}.spec.*")
        scans = [(root / rel.parent, False)]
        for anc in (rel.parent, *rel.parent.parents):
            scans += [(root / anc / sub, True) for sub in ("tests", "test")]
        for base, deep in scans:
            if not base.is_dir():
                continue
            for pat in names:
                for hit in islice(base.rglob(pat) if deep else base.glob(pat), xs_scout_values.MAX_ADJACENT_SCAN):
                    if hit.is_file():
                        found.append(hit.relative_to(root).as_posix())
    return list(dict.fromkeys(found))


# ---- live inputs ----------------------------------------------------------------------------------


def input_created_dirs(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit.ask_footprint import is_admitted_write

    for rel in ("coordinator_core/ops/dispatch_emit", "docs/plans", "state/sizings"):
        if (root / rel).is_dir() and is_admitted_write(rel):
            return {"dirs": [rel]}
    return None


def input_baton_sizing(root: Path) -> Optional[dict]:
    import yaml

    from coordinator_core.ops.dispatch_emit.ask_gate import _plan_fm

    files = sorted((root / "state" / "sizings").glob("*/*.yaml"), reverse=True)
    for path in files[:300]:
        try:
            sizing = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            continue
        baton = sizing.get("baton") if isinstance(sizing, dict) else None
        if isinstance(baton, str) and baton and (_plan_fm(root / baton, "id") or _plan_fm(root / baton, "handoff_id")):
            return {"sizing": sizing, "sizing_file": path.relative_to(root).as_posix()}
    return None


def input_archived_sizing(root: Path) -> Optional[dict]:
    base = root / "archive" / "sizings"
    try:
        months = sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)
    except OSError:
        return None
    for month in months:
        names = sorted((p.name for p in month.iterdir() if p.is_file() and p.suffix == ".yaml"), reverse=True)
        for name in names[:50]:
            rel = f"state/sizings/{month.name}/{name}"
            if not (root / rel).exists():
                return {"sizing_rel": rel}
    return None


def input_journaled(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    for rd in recent_run_dirs(root):
        if not (rd / own_edit_journal.JOURNAL_FILE).is_file():
            continue
        paths = [p for p in own_edit_journal.entries(rd) if (root / p).is_file()]
        if paths:
            return {"journaled": frozenset(paths[:20]), "run": rd.name}
    return None


def input_staged_run_with_sizing(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    for rd in recent_run_dirs(root):
        run = rl.read_run(rd)
        if isinstance(run, dict) and isinstance(run.get("sizing_rel"), str) and run["sizing_rel"]:
            return {"run_id": rd.name, "run": run}
    return None


def input_note_target(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    for rd in recent_run_dirs(root):
        if not (rd / rl.NOTES_FILE).is_file():
            continue
        for e in rl._note_entries(rd, rd.name):
            if e["retracted"] is None:
                return {"run_id": rd.name, "target": dict(e)}
    return None


def input_receipt_pin(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt

    for rd in recent_run_dirs(root):
        data = ask_stage_receipt._read_receipt(rd)
        pin = str(data["manifest_handle"].get("sha256") or "") if data else ""
        if len(pin) == 64:
            return {"run_id": rd.name, "sha": pin}
    return None


def input_codex_session(root: Path) -> Optional[dict]:
    base = os.environ.get("CODEX_HOME")
    sessions = (Path(base) if base else Path.home() / ".codex") / "sessions"

    def newest(folder: Path) -> list:
        try:
            return sorted((p for p in folder.iterdir()), reverse=True)
        except OSError:
            return []

    for year in newest(sessions):
        for month in newest(year):
            for day in newest(month):
                for f in newest(day):
                    if f.name.startswith("rollout-") and f.name.endswith(".jsonl") and len(f.name) > 42:
                        return {"session_id": f.name[-6 - 36:-6]}
    return None


def input_adjacent_sources(root: Path) -> Optional[dict]:
    folder = root / "coordinator_core" / "ops" / "dispatch_emit"
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".py") and not n.startswith(("test_", "__")))
    except OSError:
        return None
    sources = [f"coordinator_core/ops/dispatch_emit/{n}" for n in names[:5]]
    return {"sources": sources} if sources else None


# ---- sites ----------------------------------------------------------------------------------------


def _scoped(fn: Callable[[], object]) -> Callable[[], object]:
    from coordinator_core.git import call_io_scope

    def run() -> object:
        with call_io_scope.call_io_scope():
            return fn()

    return run


def build_sites(root: Path) -> list[dict]:
    """One dict per site: name, live `input` (None when absent), `before` and `after` thunks (after None: pending or deleted)."""
    from coordinator_core.ops.dispatch_emit import (
        ask_footprint, ask_gate, halt_pauses, halted_record_eviction, requirements_ledger as rl,
        stage_ancestry_restore_op as restore, stage_rag_gate_op, xs_scout_values,
    )

    sites: list[dict] = []

    def add(name, inp, before, after, absent="pending") -> None:
        sites.append({"name": name, "input": inp, "before": before, "after": after, "absent": absent})

    i = input_created_dirs(root)
    add("ask_footprint.expand_run_created_dirs", i,
        (lambda i=i:before_expand_run_created_dirs(root, i["dirs"])) if i else None,
        (lambda i=i:ask_footprint.expand_run_created_dirs(root, i["dirs"]))
        if i and hasattr(ask_footprint, "expand_run_created_dirs") else None, absent="deleted")

    i = input_baton_sizing(root)
    add("ask_gate._baton_plan_paths", i,
        (lambda i=i:before_baton_plan_paths(root, i["sizing"])) if i else None,
        (lambda i=i:ask_gate._baton_plan_paths(root, i["sizing"], i["sizing_file"])) if i else None)

    i = input_archived_sizing(root)
    add("halt_pauses._sizing_missing (archived sizing)", i,
        _scoped(lambda i=i:before_sizing_missing(root, i["sizing_rel"])) if i else None,
        _scoped(lambda i=i:halt_pauses._sizing_missing(root, i["sizing_rel"])) if i else None)

    i = input_journaled(root)
    add("halted_record_eviction._dirty_journaled", i,
        (lambda i=i:before_dirty_journaled(root, i["journaled"], set())) if i else None,
        (lambda i=i:halted_record_eviction._dirty_journaled(root, i["journaled"], set())) if i else None)

    i = input_staged_run_with_sizing(root)
    parked = getattr(rl, "_parked_successor_of", None)
    add("requirements_ledger._mint_parked_successor lookup", i,
        (lambda i=i:before_parked_successor(root, i["run_id"], i["run"])) if i else None,
        (lambda i=i:parked(root, i["run_id"], i["run"])) if i and parked else None)

    i = input_note_target(root)
    lineage = getattr(rl, "_note_lineage", None)
    add("requirements_ledger._retract_everywhere lineage", i,
        (lambda i=i:before_note_lineage(root, i["run_id"], i["target"])) if i else None,
        (lambda i=i:lineage(root, i["run_id"], i["target"])) if i and lineage else None)

    i = input_receipt_pin(root)
    add("stage_ancestry_restore_op._store_manifest (reader, spill, twin)", i,
        (lambda i=i:before_store_manifest(root, i["run_id"], i["sha"])) if i else None,
        (lambda i=i:restore._store_manifest(root, i["run_id"], i["sha"])) if i else None)

    i = input_codex_session(root)
    add("stage_rag_gate_op._codex_session_file", i,
        (lambda i=i:before_codex_session_file(i["session_id"])) if i else None,
        (lambda i=i:stage_rag_gate_op._codex_session_file(i["session_id"])) if i else None)

    i = input_adjacent_sources(root)
    add("xs_scout_values._adjacent_tests", i,
        (lambda i=i:before_adjacent_tests(root, i["sources"])) if i else None,
        (lambda i=i:xs_scout_values._adjacent_tests(root, i["sources"])) if i else None)
    return sites


def measure(site: dict) -> dict:
    """`{name, before_ms, after_ms}` for one site; a value is a number or one of `no live input`, `pending`, `deleted`, `error: ...`."""
    out = {"name": site["name"], "before_ms": "no live input", "after_ms": "no live input"}
    if site["input"] is None or site["before"] is None:
        return out
    try:
        out["before_ms"] = median_ms(site["before"])
    except Exception as exc:  # noqa: BLE001 -- one failing site never hides the others
        out["before_ms"] = f"error: {type(exc).__name__}: {exc}"
    if site["after"] is None:
        out["after_ms"] = site["absent"]
        return out
    try:
        out["after_ms"] = median_ms(site["after"])
    except Exception as exc:  # noqa: BLE001
        out["after_ms"] = f"error: {type(exc).__name__}: {exc}"
    return out


def main(argv: Optional[list] = None) -> int:
    """Print one line per site with before_ms and after_ms; exit 0 whatever the figures are."""
    parser = argparse.ArgumentParser(prog="python -m coordinator_core.benchmarks.dispatch_pool_walk_sites",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=".", help="repository root to measure on")
    parser.add_argument("--json", action="store_true", help="print one JSON document instead of lines")
    args = parser.parse_args(argv)
    root = Path(args.repo).resolve()
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    results = [measure(s) for s in build_sites(root)]
    if args.json:
        print(json.dumps({"before_at": FROZEN_AT, "reps": REPS, "sites": results}, indent=2))
        return 0
    note = "children time is not billed on Windows (os.times reports none)" if sys.platform == "win32" else "children time billed"
    print(f"# process ms, median of {REPS} after one warm-up; before = frozen lookup at {FROZEN_AT}; {note}")
    for r in results:
        print(f"{r['name']}: before_ms={r['before_ms']} after_ms={r['after_ms']}")
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
