"""
coordinator_core.ops.plan_record_landed — JSON-RPC "plan.record_landed".

Catches up plans whose run already landed: rows the run finished are coded with the landed commit and a
plan with no open row moves to ``landed``. Lists by default; writes only with ``apply``.

Wire params:
    targets  (list, required) — each a plan path, a plan_id or a run id.
    apply    (bool)  — default false.
    offset   (int)   — default 0; pages over ``targets``.
    limit    (int)   — default 20, max 50.

Reply: ``ok``, ``applied``, ``groups`` (``mark``, ``tests_failed``, ``no_outcome``, ``halted_met``,
``not_met``, ``no_landed_commit``, ``no_run``, ``unmatched``), ``counts`` (this page only, plus
``landed_after_halt``), ``skipped`` [{plan, reason}], ``commit_sha``, ``commit_error``, ``total``,
``offset``, ``limit``, ``next_offset``.

Negative-spec:
  - Writes only the ``mark`` group, and never a sha that is not an ancestor of HEAD.
  - Never overwrites a plan whose bytes differ from HEAD, or that HEAD does not track.
  - Never runs from a hook, a timer or the plan gate.
  - Git spawns do not grow with the number of targets.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op

GENERATES: list = []

_OP = "plan.record_landed"
_PARAMS = frozenset({"targets", "apply", "offset", "limit"})
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
_GROUPS = (
    "mark", "tests_failed", "no_outcome", "halted_met", "not_met", "no_landed_commit", "no_run", "unmatched",
)
_HEX6_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{6}(?![0-9a-f])")
_RUN_STAMP_RE = re.compile(r"-(\d{8}T\d{6})-")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DELIVERABLE_RE = re.compile(r"^Deliverable-Id:[ \t]*(\S+)[ \t]*$", re.MULTILINE)
_LANDS_RE = re.compile(r"^Lands-Chunks:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_HALT_PLAN_RE = re.compile(r"^Halt-Plan:", re.MULTILINE)
_LANDING_DAYS = 3
_WINDOW_DAYS = 14


def _params(params: dict) -> tuple:
    extra = sorted(set(params) - _PARAMS)
    if extra:
        raise CallerFacingValidationError(
            f"unknown param(s): {', '.join(repr(k) for k in extra)}. Valid: apply, limit, offset, targets"
        )
    targets = params.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, str) and t for t in targets):
        raise CallerFacingValidationError("targets is required: a non-empty list of non-empty strings")
    apply = params.get("apply", False)
    if not isinstance(apply, bool):
        raise CallerFacingValidationError("apply must be a boolean when supplied")
    offset, limit = params.get("offset", 0), params.get("limit", _DEFAULT_LIMIT)
    if type(offset) is not int or offset < 0:
        raise CallerFacingValidationError("offset must be a non-negative integer")
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
        raise CallerFacingValidationError(f"limit must be an integer from 1 to {_MAX_LIMIT}")
    return targets, apply, offset, limit


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _front_field(text: str, name: str) -> Optional[str]:
    from coordinator_core.roadmap.blitz_land import _read_field

    value = _read_field(text, name)
    return value.strip("\"'") if value else None


class _Page:
    """One page's lazy reads: ``state/warp`` and the plan headers are each listed at most once."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._runs: Optional[Dict[str, List[str]]] = None
        self._plans: Optional[Dict[str, str]] = None
        self._manifests: Dict[str, Optional[dict]] = {}
        self._texts: Dict[str, Optional[str]] = {}

    def runs_by_suffix(self) -> Dict[str, List[str]]:
        """Run names under each six-hex part they carry."""
        if self._runs is None:
            from coordinator_core.session import record_homes

            try:
                names = sorted(os.listdir(record_homes.home_dir(str(self.root), "warp")))
            except OSError:
                names = []
            self._runs = {}
            for name in names:
                for part in set(_HEX6_RE.findall(name)):
                    self._runs.setdefault(part, []).append(name)
        return self._runs

    def manifest(self, run_id: str) -> Optional[dict]:
        if run_id not in self._manifests:
            from coordinator_core.ops._path_guard import safe_id
            from coordinator_core.ops.dispatch_emit import ask_contract

            data = None
            if safe_id(run_id):
                try:
                    data = ask_contract._read_json_object(ask_contract.record_dir(self.root, run_id) / "manifest.json")
                except ValueError:
                    data = None
            self._manifests[run_id] = data
        return self._manifests[run_id]

    def has_record(self, run_id: str) -> bool:
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import ask_contract

        if not safe_id(run_id):
            return False
        if self.manifest(run_id) is not None:
            return True
        try:
            directory = ask_contract.record_dir(self.root, run_id)
        except ValueError:
            return False
        return any((directory / n).is_file() for n in ("halted.json", ask_contract.RUN_OUTCOME_FILE))

    def plan_text(self, rel: str) -> Optional[str]:
        if rel not in self._texts:
            self._texts[rel] = _read_text(self.root / rel)
        return self._texts[rel]

    def plan_by_id(self, plan_id: str) -> Optional[str]:
        if self._plans is None:
            from coordinator_core.ops.plan_backfill_warp_executing import _HEAD_PLAN_ID_RE, _PLANS_DIR, _SCAN_BYTES
            from coordinator_core.session.output_tree_layout import iter_dir_entries

            self._plans = {}
            for path in iter_dir_entries(self.root / _PLANS_DIR, ".md"):
                try:
                    with open(path, "rb") as fh:
                        named = _HEAD_PLAN_ID_RE.search(fh.read(_SCAN_BYTES).decode("utf-8", "replace"))
                except OSError:
                    continue
                if named:
                    self._plans[named.group(1)] = path.relative_to(self.root).as_posix()
        return self._plans.get(plan_id)

    def plan_path(self, target: str) -> Optional[str]:
        """The repo-relative plan *target* names (a path inside the repo or a plan_id), else None."""
        from coordinator_core.ops._path_guard import contained_path

        if target.lower().endswith(".md"):
            path = contained_path(self.root / target, [self.root])
            if path is None or not path.is_file():
                return None
            return path.relative_to(self.root.resolve()).as_posix()
        return self.plan_by_id(target)

    def runs_of(self, plan_rel: str) -> List[str]:
        """Runs whose name carries the plan's or its sizing's six-hex suffix and whose manifest names its plan_id."""
        text = self.plan_text(plan_rel) or ""
        plan_id = _front_field(text, "plan_id")
        if not plan_id:
            return []
        stems = [plan_id, Path(plan_rel).stem, Path(_front_field(text, "sizing_object") or "").stem]
        suffixes = {m[-1] for m in (_HEX6_RE.findall(s) for s in stems) if m}
        named = {name for s in suffixes for name in self.runs_by_suffix().get(s, ())}
        return [name for name in sorted(named) if (self.manifest(name) or {}).get("plan_id") == plan_id]


def _open_rows(text: str) -> Optional[List[str]]:
    """Ids of the open spine rows; None when the plan reads no spine."""
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    loaded = load_rows(text.replace("\r\n", "\n"))
    if loaded.status is not LocateStatus.LOCATED:
        return None
    return [str(r.get("id")) for r in loaded.rows if isinstance(r, dict) and _row_disposition(r) == "open"]


def _run_start(run_id: str) -> Optional[datetime]:
    found = _RUN_STAMP_RE.search(run_id)
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _find_own_landings(page: _Page, wanted: List[dict]) -> None:
    """Give each entry that landed itself (no recorded sha) its landing commits, from one bounded git log."""
    dated = []
    for entry in wanted:
        start = _run_start(entry["run_id"])
        deliverable = _front_field(page.plan_text(entry["plan"]) or "", "deliverable_id")
        if start is not None and deliverable:
            dated.append((start, deliverable, entry))
    if not dated:
        return
    dated.sort(key=lambda d: d[0])
    oldest = dated[0][0]
    cap = oldest + timedelta(days=_WINDOW_DAYS)
    inside = []
    for start, deliverable, entry in dated:
        if start + timedelta(days=_LANDING_DAYS) <= cap:
            inside.append((start, deliverable, entry))
        else:
            entry["next_action"] = "pass this run id on its own call"
    until = inside[-1][0] + timedelta(days=_LANDING_DAYS)

    from coordinator_core.git.run import run_git

    greps = [f"--grep=^Deliverable-Id:[ \t]*{re.escape(d)}" for d in sorted({d for _, d, _ in inside})]
    done = run_git(
        ["log", f"--since={oldest.isoformat()}", f"--until={until.isoformat()}", *greps,
         "--format=%x01%H%x02%ct%x02%B", "HEAD"],
        cwd=str(page.root),
    )
    if done.returncode != 0:
        return
    commits = []
    for record in done.stdout.split("\x01")[1:]:
        sha, _, rest = record.partition("\x02")
        epoch, _, message = rest.partition("\x02")
        if _HALT_PLAN_RE.search(message):
            continue
        named = {i for line in _LANDS_RE.findall(message) for i in re.split(r"[,\s]+", line) if i}
        commits.append((int(epoch), sha, set(_DELIVERABLE_RE.findall(message)), named))
    commits.sort()
    for start, deliverable, entry in inside:
        owed = {str(r.get("id") if isinstance(r, dict) else r) for r in (page.manifest(entry["run_id"]) or {}).get("rows") or []}
        owed &= set(_open_rows(page.plan_text(entry["plan"]) or "") or [])
        shas = []
        for epoch, sha, deliverables, named in commits:
            if not owed:
                break
            if epoch < start.timestamp() or deliverable not in deliverables or not owed & named:
                continue
            owed -= named
            shas.append(sha)
        if shas:
            entry["landed_sha"] = shas[-1]
            entry["_shas"] = shas


def _reachable(root: Path, entries: List[dict]) -> None:
    """Resolve each entry's recorded sha and drop the ``_shas`` of one that is not an ancestor of HEAD."""
    recorded = [e for e in entries if e["landed_sha"] and "_shas" not in e]
    if not recorded:
        return
    from coordinator_core import git_ancestry
    from coordinator_core.git.git_state import head_sha

    short = [e["landed_sha"] for e in recorded if not _FULL_SHA_RE.fullmatch(e["landed_sha"])]
    resolved: dict = {}
    if short:
        resolved, problem = git_ancestry.resolve_commit_prefixes(short, cwd=str(root))
        resolved = {} if problem else resolved
    full = {e["run_id"]: resolved.get(e["landed_sha"], e["landed_sha"]) for e in recorded}
    shas = sorted({s for s in full.values() if _FULL_SHA_RE.fullmatch(s)})
    head = head_sha(root)
    read_ok, reached = git_ancestry.ancestors_of(shas, head, cwd=str(root)) if head and shas else (False, set())
    for entry in recorded:
        sha = full[entry["run_id"]]
        if read_ok and sha in reached:
            entry["_shas"] = [sha]
        else:
            entry["_unreachable"] = True


def _credit(page: _Page, entries: List[dict]) -> None:
    """Fill each ``mark`` entry's ``rows`` with what ``finished_rows`` credits, from one batched changed-path read."""
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _changed_by_sha
    from coordinator_core.ops.dispatch_emit.landed_run_rows import finished_rows

    shas = sorted({s for e in entries for s in e.get("_shas", ())})
    changed = _changed_by_sha(page.root, shas) if shas else {}
    for entry in entries:
        own = entry.get("_shas")
        if not own or not entry["plan"]:
            continue
        text = page.plan_text(entry["plan"])
        if text is None:
            continue
        paths = set().union(*(changed.get(s, set()) for s in own))
        credited = finished_rows(page.root, entry["run_id"], text, paths, own)
        entry["_credited"] = credited
        entry["_changed"] = {s: changed.get(s, set()) for s in own}
        entry["rows"] = sorted(credited)


def _row_sha(row: dict, entry: dict) -> str:
    """The first of the entry's commits that changed one of the row's paths, else its last."""
    def _norm(value: Any) -> list:
        items = [value] if isinstance(value, str) else value or []
        return [str(p).replace("\\", "/").rstrip("/").casefold() for p in items]

    files, dirs = set(_norm(row.get("writes"))), tuple(d + "/" for d in _norm(row.get("writes_under")))
    for sha in entry["_shas"]:
        if any(p in files or p.startswith(dirs) for p in entry["_changed"][sha]):
            return sha
    return entry["_shas"][-1]


def _written(text: str, entries: List[dict], root: Path) -> str:
    """*text* with every entry's credited rows coded and the status advanced when no row is left open."""
    from coordinator_core.ops.dispatch_emit import plan_row_coding as prc
    from coordinator_core.ops.dispatch_emit.landed_run_rows import land_if_rows_closed
    from coordinator_core.ops.plan_tasks_render import load_rows

    rows = {str(r.get("id")): r for r in load_rows(text.replace("\r\n", "\n")).rows or [] if isinstance(r, dict)}
    for entry in entries:
        by_stamp: dict = {}
        for rid, kind in (entry.get("_credited") or {}).items():
            if rid not in rows:
                continue
            noop = kind == "noop"
            sha = entry["_shas"][-1] if noop else _row_sha(rows[rid], entry)
            by_stamp.setdefault((sha, noop), set()).add(rid)
        for (sha, noop), ids in sorted(by_stamp.items()):
            details = {r: prc.NOOP_DETAIL for r in ids} if noop else None
            text, _ = prc.flip_rows_coded(text, ids, sha, details)
    return land_if_rows_closed(text, root)


def _write_plan(root: Path, rel: str, entries: List[dict]) -> tuple:
    """``(wrote, skip reason or None)`` for one plan, recomputed from the bytes under ``locked_rmw``."""
    from coordinator_core.frontmatter.schema_validate import check_plan_tasks_source
    from coordinator_core.locked_write import MutateAbort, locked_rmw
    from coordinator_core.ops.spine_dump import SpineWriteRefused

    target = root / rel
    crlf = b"\r\n" in target.read_bytes()
    outcome = {"wrote": False}

    def _stamp(old: str) -> str:
        lf = old.replace("\r\n", "\n")
        new = _written(lf, entries, root)
        if new == lf:
            return old
        invalid = check_plan_tasks_source(new)
        if invalid is not None and check_plan_tasks_source(lf) is None:
            raise MutateAbort(f"stamped spine fails schema: {invalid}")
        outcome["wrote"] = True
        return new.replace("\n", "\r\n") if crlf else new

    try:
        locked_rmw(target, _stamp, repo_root=root)
    except (MutateAbort, SpineWriteRefused) as exc:
        return False, str(exc)
    return outcome["wrote"], None


def _commit(root: Path, rels: List[str]) -> Dict[str, Any]:
    from coordinator_core.roadmap.blitz_stage import _commit_paths

    noun = "plan" if len(rels) == 1 else "plans"
    try:
        reply = _commit_paths(root, rels, f"{_OP}: write {len(rels)} landed {noun} back")
    except Exception as exc:  # noqa: BLE001 -- the writes stand on disk; the failure is reported
        return {"commit_sha": None, "commit_error": f"{type(exc).__name__}: {exc}"}
    if reply.get("committed"):
        return {"commit_sha": reply.get("sha"), "commit_error": None}
    return {"commit_sha": None, "commit_error": str(reply.get("error") or reply)}


def _entry(page: _Page, run_id: str, plan_rel: Optional[str]) -> dict:
    from coordinator_core.ops.dispatch_emit.landed_run_rows import classify_run

    found = classify_run(page.root, run_id, plan_rel)
    plan = found["plan"]
    if plan is None or page.plan_text(plan) is None:
        plan_id = (page.manifest(run_id) or {}).get("plan_id")
        plan = page.plan_by_id(plan_id) if isinstance(plan_id, str) else None
    return {"run_id": run_id, **found, "plan": plan, "rows": []}


@register_op("plan.record_landed")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "plan.record_landed" handler: targets (plan paths, plan_ids or run ids), apply, offset, limit."""
    if repo_root is None:
        raise CallerFacingValidationError(f"{_OP} requires a resolved repo_root")
    targets, apply, offset, limit = _params(params)

    from coordinator_core.lifecycle import main_worktree_root

    root = Path(main_worktree_root(repo_root))
    page = _Page(root)
    groups: Dict[str, List[dict]] = {g: [] for g in _GROUPS}
    entries: Dict[str, dict] = {}
    for target in targets[offset:offset + limit]:
        plan_rel = page.plan_path(target)
        if plan_rel is not None:
            runs = page.runs_of(plan_rel)
            if not runs:
                groups["no_run"].append({"plan": plan_rel, "next_action": "pass the run id"})
        elif page.has_record(target):
            runs = [target]
        else:
            runs = []
            groups["unmatched"].append({"target": target})
        for run_id in runs:
            if run_id not in entries:
                entries[run_id] = _entry(page, run_id, plan_rel)

    lookup: List[dict] = []
    for entry in entries.values():
        unrecorded = (
            entry["landed_sha"] is None and entry["criterion"] == "met" and entry["tests"] == "pass"
            and entry["marker_status"] in (None, "resumed") and entry["plan"]
        )
        if not unrecorded:
            continue
        open_rows = _open_rows(page.plan_text(entry["plan"]) or "")
        if open_rows == []:
            entry["group"] = "mark"
        elif open_rows:
            lookup.append(entry)
    _find_own_landings(page, lookup)
    for entry in lookup:
        if entry["landed_sha"]:
            entry["group"] = "mark"

    marked = [e for e in entries.values() if e["group"] == "mark"]
    _reachable(root, marked)
    _credit(page, marked)

    for entry in entries.values():
        if entry["group"] == "halted_met":
            entry["next_action"] = (
                f"coordinator-invoke dispatch.record_halted_run_landed "
                f"{json.dumps({'run_id': entry['run_id'], 'sha': '<landing commit>'})!r}"
            )
        groups[entry["group"]].append(entry)

    reply: Dict[str, Any] = {
        "ok": True, "applied": apply, "groups": groups, "skipped": [], "commit_sha": None, "commit_error": None,
        "total": len(targets), "offset": offset, "limit": limit,
        "next_offset": offset + limit if offset + limit < len(targets) else None,
        "counts_scope": "this page",
    }
    reply["counts"] = {
        **{g: len(v) for g, v in groups.items()},
        "landed_after_halt": sum(1 for e in marked if e["was_halted"]),
    }

    by_plan: Dict[str, List[dict]] = {}
    for entry in marked:
        if entry.pop("_unreachable", False):
            reply["skipped"].append({"plan": entry["plan"], "reason": f"{entry['landed_sha']} is not an ancestor of HEAD"})
        elif not entry["plan"]:
            reply["skipped"].append({"plan": None, "reason": f"{entry['run_id']} names no plan"})
        else:
            by_plan.setdefault(entry["plan"], []).append(entry)

    if apply and by_plan:
        from coordinator_core.ops.plan_backfill_warp_executing import _clean_against_head

        rels = sorted(r for r in by_plan if page.plan_text(r) is not None)
        verdicts = _clean_against_head(root, rels) if rels else {}
        written: List[str] = []
        for rel in rels:
            reason = verdicts[rel]
            wrote = False
            if reason is None:
                wrote, reason = _write_plan(root, rel, by_plan[rel])
            if reason:
                reply["skipped"].append({"plan": rel, "reason": reason})
            elif wrote:
                written.append(rel)
        if written:
            reply.update(_commit(root, written))

    for entry in entries.values():
        for key in ("group", "plan_id", "_shas", "_credited", "_changed", "_unreachable"):
            entry.pop(key, None)
    return reply
