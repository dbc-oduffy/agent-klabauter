"""``dispatch.stage_preview``: the effective per-row worker briefs of a run, rendered before any fire and writing only under ``scratch/stage-preview/<run_id>/``.

The real ``ask_stage.stage`` renders into a mirror root laid under that scratch dir (the run's record dirs, the plan, its
sizings and the repo files its rows name, copied); the run's own state is never opened for writing.

Params: ``{run_id, plan_path?, only_rows?, verify?}``. ``plan_path`` defaults to the run's recorded plan. Reply:
``{ok, run_id, rows: [{row_id, register_rows, brief_sha256, brief_path}], receipt, state_hashes}``. ``receipt`` pins the
requirement-register digest, the plan input digest, the effective row and register selection and the brief renderer
(module and source sha); ``state_hashes`` is ``{before, after, identical}`` over the resume script, the halt marker,
``kept.json``, the stage manifest, the plan and the run-token state (presence and hash, never a token value).
With ``verify: true`` the saved receipt is re-pinned against the current inputs: ``parity`` is ``"parity"`` only when every
pin is unchanged, else ``"no-parity"`` naming the changed pins. Nothing is dispatched and no agent or Workflow is launched.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path, PureWindowsPath
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id

OP_NAME = "dispatch.stage_preview"
PREVIEW_ROOT_REL = "scratch/stage-preview"
RECEIPT_FILE = "receipt.json"
PARITY = "parity"
NO_PARITY = "no-parity"
_RENDERER_MODULE = "coordinator_core.ops.dispatch_emit.ask_stage"
_MAX_COPY_BYTES = 2 * 1024 * 1024
_MAX_REPO_FILES = 600
_MAX_LINEAGE = 8
_SKIP_RECORD_FILES = frozenset({"resume-script.workflow.mjs", "resume-script.workflow.mjs.emitted.json"})


def _sha_file(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(root, run_id)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _token_state(root: Path, run_id: str) -> dict:
    """Presence and a hash of the run-token state; never a token value."""
    from coordinator_core.ops.dispatch_emit import run_token

    state = {
        "minted": run_token.minted_at(root, run_id) is not None,
        "escrowed": run_token.escrowed(root, run_id) is not None,
        "live": bool(run_token.is_live(root, run_id)),
    }
    return {"present": any(state.values()), "sha256": _sha_text(json.dumps(state, sort_keys=True))}


def protected_state(root: Path, run_id: str, plan_rel: Optional[str]) -> dict:
    """`{name: sha256|None}` over the run state the preview must leave byte-identical."""
    record = _record(root, run_id)
    out: dict[str, Any] = {
        "resume-script": _sha_file(record / "resume-script.workflow.mjs"),
        "halted.json": _sha_file(record / "halted.json"),
        "kept.json": _sha_file(record / "kept.json"),
        "manifest.json": _sha_file(record / "manifest.json"),
        "plan": _sha_file(root / plan_rel) if plan_rel else None,
    }
    out["run-token"] = _token_state(root, run_id)
    return out


def renderer_identity() -> dict:
    """`{module, source_sha256}` of the brief renderer, the module `ask_stage.stage` renders briefs in."""
    import importlib

    module = importlib.import_module(_RENDERER_MODULE)
    return {"module": _RENDERER_MODULE, "source_sha256": _sha_file(Path(module.__file__))}


def _requirements_digest(root: Path, run_id: str) -> str:
    """One digest over the run's requirement register, revise notes and accepted-partial list, with each prior run's."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    parts: list[str] = []
    cur: Optional[str] = run_id
    seen: set = set()
    for _ in range(_MAX_LINEAGE):
        if not cur or cur in seen or not safe_id(cur):
            break
        seen.add(cur)
        record = _record(root, cur)
        for name in ("requirements.md", "notes.jsonl", "accept_partial.jsonl", "parked_rows.jsonl", "order.jsonl"):
            parts.append(f"{cur}/{name}:{_sha_file(record / name)}")
        prev = (requirements_ledger.read_run(record) or {}).get(requirements_ledger.RESUMED_FROM_FIELD)
        cur = prev if isinstance(prev, str) else None
    return _sha_text("\n".join(parts))


def _contained_rel(rel: str) -> bool:
    """True when `rel` is a relative path with no `..` segment, so `root / rel` and `mirror / rel` stay under their roots."""
    path = Path(rel)
    return not path.is_absolute() and ".." not in path.parts and not PureWindowsPath(rel).drive


def _plan_rel(root: Path, run_id: str, params: dict) -> Optional[str]:
    named = params.get("plan_path")
    if isinstance(named, str) and named.strip():
        rel = named.strip().replace("\\", "/")
        return rel if _contained_rel(rel) else None
    from coordinator_core.ops.dispatch_emit.plan_bind_contract import bound_plan

    bound = bound_plan(root, run_id)
    if bound:
        return bound.plan_path
    record = _record(root, run_id)
    for name, key in (("halted.json", "plan"), ("resume.json", "resume_plan_rel")):
        value = _read_json(record / name).get(key)
        if isinstance(value, str) and value:
            return value
    manifest_plan = _read_json(record / "manifest.json").get("plan_path")
    return manifest_plan if isinstance(manifest_plan, str) and manifest_plan else None


def _copy_file(src: Path, dst: Path) -> bool:
    try:
        if not src.is_file() or src.stat().st_size > _MAX_COPY_BYTES:
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return True
    except OSError:
        return False


def _copy_record(root: Path, mirror: Path, run_id: str) -> None:
    src = _record(root, run_id)
    dst = mirror / src.relative_to(root)
    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()) if src.is_dir() else ():
        if entry.name in _SKIP_RECORD_FILES:
            continue
        if entry.is_file():
            _copy_file(entry, dst / entry.name)


def _write_mirror_git_dir(root: Path, mirror: Path) -> None:
    """Hand-write a minimal `mirror/.git` whose `objects/info/alternates` names the authoritative object store, so reads of
    run-base and HEAD blobs resolve; writes land in the mirror's own `objects/`. Spawns no git; opens nothing in the real repo for writing."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_sha

    git_dir = mirror / ".git"
    (git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (git_dir / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    try:
        real_objects = resolve_git_common_dir(root) / "objects"
        head = head_sha(root, fresh=True)
    except (OSError, ValueError):
        return
    head_line = f"{head}\n" if head else "ref: refs/heads/main\n"
    (git_dir / "HEAD").write_text(head_line, encoding="utf-8", newline="\n")
    (git_dir / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n", encoding="utf-8", newline="\n")
    if real_objects.is_dir():
        (git_dir / "objects" / "info" / "alternates").write_text(
            real_objects.resolve().as_posix() + "\n", encoding="utf-8", newline="\n"
        )


def _build_mirror(root: Path, mirror: Path, run_id: str, plan_rel: str, plan_bytes: bytes) -> None:
    """Copy into `mirror` the run's record dirs, `plan_bytes` at `plan_rel`, its sizings and the repo files its rows name; the mirror's `.git`
    carries `objects/info/alternates` (see `_write_mirror_git_dir`) so run-base blobs resolve."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo as load_rows

    cur: Optional[str] = run_id
    seen: set = set()
    sizings: list[str] = []
    for _ in range(_MAX_LINEAGE):
        if not cur or cur in seen or not safe_id(cur):
            break
        seen.add(cur)
        _copy_record(root, mirror, cur)
        run = requirements_ledger.read_run(_record(root, cur)) or {}
        for key in ("sizing_rel",):
            if isinstance(run.get(key), str):
                sizings.append(run[key])
        halted_sizing = _read_json(_record(root, cur) / "halted.json").get("sizing_rel")
        if isinstance(halted_sizing, str):
            sizings.append(halted_sizing)
        prev = run.get(requirements_ledger.RESUMED_FROM_FIELD)
        cur = prev if isinstance(prev, str) else None
    plan_path = mirror / plan_rel
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_bytes(plan_bytes)
    plan_text = plan_bytes.decode("utf-8").replace("\r\n", "\n")
    for s in dict.fromkeys(sizings):
        _copy_file(root / s, mirror / s)
    copied = 0
    for row in load_rows(plan_text).rows:
        if not isinstance(row, dict):
            continue
        for key in ("writes", "reads_at_head"):
            for rel in row.get(key) or ():
                if copied < _MAX_REPO_FILES and isinstance(rel, str) and rel and _contained_rel(rel):
                    copied += _copy_file(root / rel, mirror / rel)
    _write_mirror_git_dir(root, mirror)
    warp = mirror / "scratch" / "warp"
    warp.mkdir(parents=True, exist_ok=True)
    (warp / f"{run_id}.workflow.mjs").write_text("export const meta = { name: 'x' }\nreturn 1;\n", encoding="utf-8")


def _rows_of(manifest: dict) -> list[dict]:
    return [r for r in manifest.get("rows") or () if isinstance(r, dict)]


def _stable_listing(base: Path) -> list[str]:
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*")) if base.is_dir() else []


def _receipt_for(root: Path, run_id: str, plan_rel: str, selection: dict) -> dict:
    return {
        "run_id": run_id,
        "requirements_digest": _requirements_digest(root, run_id),
        "plan_path": plan_rel,
        "plan_digest": _sha_file(root / plan_rel),
        "selection": selection,
        "renderer": renderer_identity(),
    }


_PINS = ("requirements_digest", "plan_digest", "selection", "renderer")


def parity_of(saved: dict, current: dict) -> dict:
    """`{parity, changed}`: `"parity"` only when every pin in `saved` equals the one in `current`, else `"no-parity"` naming the changed pins."""
    changed = [k for k in _PINS if saved.get(k) != current.get(k)]
    return {"parity": NO_PARITY if changed else PARITY, "changed": changed}


def _selection_of(root: Path, mirror: Path, manifest: dict) -> dict:
    return {
        "rows": [r.get("id") for r in _rows_of(manifest)],
        "register_rows": {str(r.get("id")): list(r.get("register_rows") or ()) for r in _rows_of(manifest)},
        "only_rows": manifest.get("only_rows"),
    }


def render_view(
    root: Path, work: Path, run_id: str, plan_rel: str, plan_bytes: bytes, only_rows: Optional[list] = None,
) -> tuple[dict, list[dict]]:
    """Stage `plan_bytes` as `plan_rel` in a mirror under `work` and write each row's brief to `work/briefs`, mirror paths
    rewritten to `root`'s. Returns `(manifest, rows)`, each row `{row_id, register_rows, brief_sha256, brief_path}` with
    an absolute `brief_path`; raises `ask_stage.AskStageError` on a refused stage. `work` must be a resolved path."""
    from coordinator_core.ops.dispatch_emit import ask_stage

    mirror = work / "root"
    mirror.mkdir(parents=True)
    _build_mirror(root, mirror, run_id, plan_rel, plan_bytes)
    ask_stage.stage(
        mirror, run_id=run_id, plan_rel=plan_rel,
        only_rows=list(only_rows) if isinstance(only_rows, list) else None,
    )
    manifest = _read_json(_record(mirror, run_id) / "manifest.json")
    rows = []
    briefs_dir = work / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    for row in _rows_of(manifest):
        rid = str(row.get("id"))
        text = (mirror / str(row.get("brief_path") or "")).read_text(encoding="utf-8")
        out = briefs_dir / f"{rid}.md"
        out.write_text(text.replace(mirror.as_posix(), root.as_posix()), encoding="utf-8", newline="")
        rows.append({
            "row_id": rid,
            "register_rows": list(row.get("register_rows") or ()),
            "brief_sha256": _sha_file(out),
            "brief_path": out,
        })
    return manifest, rows


def preview(root: Path, params: dict) -> dict:
    """The `dispatch.stage_preview` reply for `params` over the main worktree `root`; refusals reply `{ok: False, refusal}`."""
    from coordinator_core.ops.dispatch_emit import ask_stage
    from coordinator_core.ops.dispatch_emit.ask_contract import REGISTER_ROWS_UNCLAIMED_REFUSAL
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo as load_rows

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return {"ok": False, "refusal": "run_id must be a single safe path segment"}
    plan_rel = _plan_rel(root, run_id, params)
    if not plan_rel or not _contained_rel(plan_rel) or not (root / plan_rel).is_file():
        return {"ok": False, "run_id": run_id, "refusal": "no plan to preview: name plan_path or record one in halted.json"}
    scratch = root / PREVIEW_ROOT_REL / run_id
    receipt_path = scratch / RECEIPT_FILE
    if params.get("verify") is True:
        saved = _read_json(receipt_path).get("receipt")
        if not isinstance(saved, dict):
            return {"ok": False, "run_id": run_id, "refusal": "no saved preview receipt to verify"}
        current = {**_receipt_for(root, run_id, plan_rel, saved.get("selection") or {})}
        return {"ok": True, "run_id": run_id, **parity_of(saved, current), "receipt": saved}

    with (root / plan_rel).open("rb") as plan_file:
        head_bytes = plan_file.read(_MAX_COPY_BYTES + 1)
    if len(head_bytes) > _MAX_COPY_BYTES:
        return {"ok": False, "run_id": run_id, "refusal": f"plan exceeds the preview copy limit: {plan_rel}"}
    before = protected_state(root, run_id, plan_rel)
    plan_text = head_bytes.decode("utf-8").replace("\r\n", "\n")
    sizing_rel = ask_stage._run_sizing_rel(ask_stage._recorded_sizing_rel(root, run_id), plan_text)
    only_rows = params.get("only_rows")
    split = ask_stage.split_frontmatter(plan_text)
    if split is not None and sizing_rel:
        _, missing = ask_stage._missing_register_rows(
            split.fm_text, sizing_rel, ask_stage._run_sizing(root, sizing_rel),
        )
        if missing and isinstance(only_rows, list):
            # A scoped stage does not claim for rows outside `only_rows`, so its preview must not refuse on them.
            elsewhere = {
                str(x) for raw in load_rows(plan_text).rows
                if isinstance(raw, dict) and raw.get("id") not in only_rows
                for x in raw.get("register_rows") or ()
            }
            missing = [m for m in missing if str(m) not in elsewhere]
        if missing:
            return {
                "ok": False, "run_id": run_id,
                "refusal": f"{REGISTER_ROWS_UNCLAIMED_REFUSAL}: {plan_rel} omits register row(s) "
                           f"{', '.join(missing)} in register_claims.rows",
                "state_hashes": _state_hashes(before, protected_state(root, run_id, plan_rel)),
            }
    if scratch.exists():
        shutil.rmtree(scratch)
    try:
        manifest, rows = render_view(
            root, scratch, run_id, plan_rel, (root / plan_rel).read_bytes(), params.get("only_rows"),
        )
    except ask_stage.AskStageError as exc:
        return {"ok": False, "run_id": run_id, "refusal": str(exc), "state_hashes": _state_hashes(before, protected_state(root, run_id, plan_rel))}
    for row in rows:
        row["brief_path"] = row["brief_path"].relative_to(root).as_posix()
    receipt = _receipt_for(root, run_id, plan_rel, _selection_of(root, scratch / "root", manifest))
    receipt["selection"]["only_rows"] = list(only_rows) if isinstance(only_rows, list) else None
    receipt["briefs"] = {r["row_id"]: r["brief_sha256"] for r in rows}
    receipt_path.write_text(json.dumps({"receipt": receipt}, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    return {
        "ok": True, "run_id": run_id, "rows": rows, "receipt": receipt, "receipt_path": receipt_path.relative_to(root).as_posix(),
        "state_hashes": _state_hashes(before, protected_state(root, run_id, plan_rel)),
    }


def _state_hashes(before: dict, after: dict) -> dict:
    return {"before": before, "after": after, "identical": before == after}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.stage_preview": the effective per-row briefs of a run rendered into scratch, writing nothing else."""
    if repo_root is None:
        return {"ok": False, "refusal": f"{OP_NAME} requires repo_root"}
    try:
        return preview(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return {"ok": False, "refusal": f"{type(exc).__name__}: {exc}"}
