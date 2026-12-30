"""coordinator_core.ops.review_mint.supersede -- the stranded-run superseding
review record writer (D8 of the completion-receipts plan).

``record_superseding_review`` builds the review bookkeeping record with
``bookkeep_wave`` and copies it, append-only, to the durable
``state/superseding-reviews/<YYYY-MM>/<record_stem>.md`` with the keys
``kind``, ``plan_id``, ``commit_range`` and ``supersedes`` added. The record
names its commit range explicitly, so a peer's commit inside the range never
trips a Session-Id attribution refusal; ``review_stamp.mint`` reads it.

``base`` and ``head`` are stored as full commit ids. A record is never
rewritten: a replacement is a new ``<stem>.<n>.md`` whose ``supersedes`` names
the newest earlier one. A judge ``met`` is recorded only after
``reverify_delivery``'s coverage rule has been applied to it.

Refusals: a ref that resolves to no commit, ``head`` not an ancestor of HEAD,
``base`` not an ancestor of ``head``, ``base == head``, an existing record that
``supersedes`` does not name, or a ``met`` criterion with no plan file to check
it against. At most three argv-only git spawns of its own (two without a
deliverable id), plus one when ``base`` or ``head`` is not a full id;
``bookkeep_wave``'s and the coverage rule's spawns are additional.

An applied finding is credited only when a range commit carrying the plan's
Deliverable-Id changed its file. The check is per file, not per hunk: a file
the reviewed work itself wrote credits its findings whether or not the fix is
in the range.

DR-208 five-question affirmation (MUTATING):
  1. Writes, deletes, or reorders any state file, queue, or git object?  YES.
     Creates the superseding record; bookkeep_wave also writes its record
     and stamps plan_id onto each wave sidecar.
  2. Writes into rag's relational store?                                 No.
  3. Opens any file for write (including sentinel creation)?             YES.
     Exclusive create of the superseding record.
  4. Mutates shared mutable state outside its own module?                YES.
     review_stamp.mint reads the record it writes.
  5. Persistent state changes observable across process boundaries?      YES.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.completion_receipts.verdict import _count, body_product_files
from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.git.commit_trailers import _read_deliverable_id_from_frontmatter
from coordinator_core.git.run import run_git
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.ops.review_mint.share_stages import ShareStageMissing, ShareStagesMissing, assemble_from_share
from coordinator_core.ops.review_mint.wave_bookkeeping import (
    _load_sidecar_fm,
    bookkeep_wave,
    review_wave_bookkeeping_stem,
)
from coordinator_core.session.record_homes import home_rel

# Writes per-session subagent-share sidecars, gitignored and unstamped.
GENERATES = []


_GIT_TIMEOUT_SECS = 30
_FULL_ID_RE = re.compile(r"[0-9a-fA-F]{40}")


class SupersedeRefused(ValueError):
    """The superseding record was refused; no superseding record was written."""


def _resolve_range(repo_root: Path, base: str, head: str) -> Tuple[str, str]:
    """``base`` and ``head`` as full commit ids. Two full ids spawn nothing; else one ``rev-parse``."""
    if _FULL_ID_RE.fullmatch(base) and _FULL_ID_RE.fullmatch(head):
        return base, head
    proc = run_git(
        ["rev-parse", f"{base}^{{commit}}", f"{head}^{{commit}}"],
        cwd=str(repo_root), timeout=_GIT_TIMEOUT_SECS,
    )
    ids = proc.stdout.split()
    if proc.returncode != 0 or len(ids) != 2 or not all(_FULL_ID_RE.fullmatch(i) for i in ids):
        raise SupersedeRefused(
            f"git rev-parse could not resolve base {base!r} and head {head!r} to commits: {proc.stderr.strip()}"
        )
    return ids[0], ids[1]


def _find_plan_file(repo_root: Path, plan: str, plan_id: str) -> Optional[Path]:
    """``plan`` itself when it is a path, else the file under docs/plans whose frontmatter
    ``plan_id`` is ``plan_id``; None when there is none."""
    if not plan.startswith("pln-"):
        path = Path(plan)
        return path if path.is_absolute() else repo_root / path
    for path in sorted((repo_root / "docs" / "plans").rglob("*.md")):
        try:
            text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError):
            continue
        if plan_id not in text:
            continue
        split = split_frontmatter(text)
        if split is not None and str(read_fm_field_unquoted(split.fm_text, "plan_id") or "") == plan_id:
            return path
    return None


def _existing_records(repo_root: Path, stem: str) -> List[Path]:
    """Superseding records of ``stem`` across month directories, oldest first
    (``<stem>.md``, then ``<stem>.2.md``, ...)."""
    pattern = re.compile(re.escape(stem) + r"(?:\.(\d+))?\.md")
    found = []
    for path in (repo_root / home_rel("superseding-reviews")).glob(f"*/{stem}*.md"):
        match = pattern.fullmatch(path.name)
        if match:
            found.append((int(match.group(1) or 1), path.parent.name, path))
    return [path for _n, _month, path in sorted(found)]


def _next_record(
    repo_root: Path, stem: str, plan_id: str, supersedes: Optional[str]
) -> Tuple[str, Optional[str]]:
    """``(record_stem, supersedes)`` for the record about to be written. With an
    earlier record, ``supersedes`` must name the newest one. A ``supersedes``
    ending ``.md`` must be a superseding-review record of ``plan_id`` and is
    returned repo-relative; any other value passes through."""
    from coordinator_core.ops.dispatch_emit.verdict_supersession import repo_rel

    is_path = bool(supersedes) and supersedes.endswith(".md")
    stored = repo_rel(repo_root, supersedes) if is_path else supersedes
    existing = _existing_records(repo_root, stem)
    if existing:
        newest = repo_rel(repo_root, existing[-1])
        if stored != newest:
            raise SupersedeRefused(
                f"superseding record already exists: {newest}; to replace it pass --supersedes {newest}"
            )
    if is_path:
        path = repo_root / stored
        if not path.is_file():
            raise SupersedeRefused(f"--supersedes names a missing record: {stored}")
        fm = _load_sidecar_fm(path) or {}
        if fm.get("kind") != "superseding-review":
            raise SupersedeRefused(f"--supersedes {stored} is not a superseding-review record")
        if str(fm.get("plan_id") or "") != plan_id:
            raise SupersedeRefused(
                f"--supersedes {stored} belongs to plan {fm.get('plan_id')!r}, not {plan_id!r}"
            )
    if not existing:
        return stem, stored
    last = re.search(r"\.(\d+)\.md$", existing[-1].name)
    return f"{stem}.{int(last.group(1) if last else 1) + 1}", stored


def _checked_stage_returns(
    repo_root: Path, stage_returns: Optional[Dict[str, Any]], plan_file: Optional[Path]
) -> Optional[Dict[str, Any]]:
    """``stage_returns`` with its criterion passed through the shared met/not_met rule.
    A ``met`` with no plan file to check it against is refused."""
    criterion = stage_returns.get("criterion") if isinstance(stage_returns, dict) else None
    if not isinstance(criterion, dict):
        return stage_returns
    from coordinator_core.ops.dispatch_emit.reverify_delivery import _met_over_red_coverage

    if plan_file is not None and not plan_file.is_file():
        plan_file = None
    checked = _met_over_red_coverage(criterion, str(plan_file) if plan_file else None, repo_root)
    if checked.get("status") == "met" and plan_file is None:
        raise SupersedeRefused(
            "no plan file found to check the met criterion against: pass --plan <plan file path>"
        )
    return {**stage_returns, "criterion": checked}


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    proc = run_git(
        ["merge-base", "--is-ancestor", ancestor, descendant],
        cwd=str(repo_root),
        timeout=_GIT_TIMEOUT_SECS,
    )
    if proc.returncode not in (0, 1):
        raise SupersedeRefused(
            f"git merge-base --is-ancestor {ancestor} {descendant} failed: "
            f"{proc.stderr.strip()}"
        )
    return proc.returncode == 0


def _resolve_plan_id(repo_root: Path, plan: str) -> str:
    """``plan`` as a ``pln-`` id: a ``pln-`` string passes through; anything
    else is a plan file path (repo-root-relative or absolute) whose
    frontmatter ``plan_id`` is returned. ``review_stamp.mint`` matches the
    record's ``plan_id`` against the plan's own, so a path stored verbatim
    leaves the run unstampable."""
    if plan.startswith("pln-"):
        return plan
    plan_path = Path(plan)
    if not plan_path.is_absolute():
        plan_path = repo_root / plan_path
    try:
        text = plan_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError as exc:
        raise SupersedeRefused(f"plan {plan!r} is neither a pln- id nor a readable plan file: {exc}")
    split = split_frontmatter(text)
    plan_id = read_fm_field_unquoted(split.fm_text, "plan_id") if split is not None else None
    if not plan_id or not str(plan_id).startswith("pln-"):
        raise SupersedeRefused(f"plan file {plan!r} carries no pln- plan_id in its frontmatter")
    return str(plan_id)


def _plan_deliverable_id(repo_root: Path, plan: str) -> str:
    """The ``deliverable_id`` of ``plan`` when it is a readable plan file path, else ``""``."""
    if plan.startswith("pln-"):
        return ""
    plan_path = Path(plan)
    if not plan_path.is_absolute():
        plan_path = repo_root / plan_path
    return _read_deliverable_id_from_frontmatter(plan_path)


def _owned_range_files(repo_root: Path, base: str, head: str, deliverable_id: str) -> List[str]:
    """Distinct files touched by the commits in ``base..head`` carrying a
    ``Deliverable-Id: <deliverable_id>`` trailer; peers' commits in the range
    are skipped. Empty when no commit carries it. One git spawn."""
    proc = run_git(
        ["-c", "core.quotepath=false", "log", "--name-only",
         "--format=%x01%(trailers:key=Deliverable-Id,valueonly,separator=%x2C)", f"{base}..{head}"],
        cwd=str(repo_root), timeout=_GIT_TIMEOUT_SECS,
    )
    if proc.returncode != 0:
        raise SupersedeRefused(f"git log {base}..{head} failed: {proc.stderr.strip()}")
    files: Dict[str, None] = {}
    for chunk in proc.stdout.split("\x01")[1:]:
        lines = chunk.splitlines()
        owners = [v.strip() for v in (lines[0] if lines else "").split(",")]
        if deliverable_id in owners:
            files.update((line.strip(), None) for line in lines[1:] if line.strip())
    return list(files)


def _write_range_prep(
    repo_root: Path, session_id: str, plan: str, base: str, head: str, deliverable_id: str,
    files: List[str],
) -> Path:
    """Write the prep sidecar for an ad-hoc review of ``base..head``: the
    fields ``share_stages`` reads off the emitted workflow's prep stage, with
    ``product_files`` counted over ``files``, the owned range files. No
    ``deliverable_id``, or no owned file, is refused. No git spawn."""
    if not deliverable_id:
        raise SupersedeRefused(
            f"plan {plan!r} resolves no deliverable_id: the range-prep would count peers' commits in "
            f"{base}..{head}; add deliverable_id to the plan frontmatter or pass deliverable_id explicitly"
        )
    if not files:
        raise SupersedeRefused(
            f"no commit in {base}..{head} carries Deliverable-Id {deliverable_id}: "
            "the owned review covers zero files"
        )
    share = repo_root / ".coordinator-local" / "subagent-share" / session_id
    share.mkdir(parents=True, exist_ok=True)
    target = share / f"{review_wave_bookkeeping_stem(plan, session_id)}.range-prep.md"
    fm = {
        "agent_type": "engine:range-prep",
        "plan_id": plan,
        "run_base_sha": base,
        "head_sha": head,
        "product_files": len(files),
        "whole_diff_sidecars": {},
    }
    atomic_write_bytes(
        target,
        ("---\n" + yaml.safe_dump(fm, default_flow_style=False, sort_keys=False) + "---\n").encode("utf-8"),
    )
    declare_write(str(target))
    return target


def _refuse_empty_prep(repo_root: Path, prep_sidecar: Optional[str]) -> None:
    """Refuse a readable prep sidecar that reviews zero files; ``review_stamp.mint`` would refuse it later."""
    if not prep_sidecar:
        return
    path = Path(prep_sidecar)
    if not path.is_absolute():
        path = repo_root / path
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    split = split_frontmatter(text)
    try:
        fm = (yaml.safe_load(split.fm_text) or {}) if split is not None else {}
    except yaml.YAMLError:
        fm = {}
    fm = fm if isinstance(fm, dict) else {}
    product_files = fm["product_files"] if "product_files" in fm else body_product_files(text)
    if max(_count(fm.get("slice_files")), _count(product_files)) == 0:
        raise SupersedeRefused(
            f"prep sidecar {prep_sidecar} records no product_files: the review covers zero files; "
            "restamp the prep with product_files (count or list) for the reviewed range"
        )


def record_superseding_review(
    *,
    repo_root: Path,
    plan: str,
    commit_range: Dict[str, str],
    wave_sidecar_paths: List[Path],
    prep_sidecar: Optional[str],
    stage_returns: Optional[Dict[str, Any]],
    session_id: str,
    supersedes: Optional[str] = None,
    from_share: bool = False,
    judge_result: Optional[Dict[str, Any]] = None,
    deliverable_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Write the superseding record; returns ``{record_path, record}`` with
    ``record_path`` repo-root-relative. ``plan`` is a ``pln-`` id or a plan
    file path. ``commit_range`` takes any revision. ``supersedes`` names the
    record being replaced, required once one exists. The range-prep counts only commits carrying
    ``Deliverable-Id: <deliverable_id>`` (default: the plan file's own
    ``deliverable_id``; none resolvable refuses a range-prep).
    ``from_share`` assembles ``prep_sidecar``, the wave sidecars
    and ``stage_returns`` from the session's plan-scoped sidecars
    (``share_stages``), ignoring the three hand-supplied arguments, and adds
    ``used`` (stage -> sidecar paths) to the result. Raises
    ``SupersedeRefused``."""
    plan_arg = plan
    deliverable_id = deliverable_id or _plan_deliverable_id(repo_root, plan)
    plan = _resolve_plan_id(repo_root, plan)
    plan_file = _find_plan_file(repo_root, plan_arg, plan)
    plan_stem = plan_file.stem if plan_file else None
    base = str(commit_range.get("base") or "")
    head = str(commit_range.get("head") or "")
    if not base or not head:
        raise SupersedeRefused("commit_range needs both base and head")
    base, head = _resolve_range(repo_root, base, head)
    if base == head:
        raise SupersedeRefused("commit_range base equals head: empty range")
    if not _is_ancestor(repo_root, head, "HEAD"):
        raise SupersedeRefused(f"head {head} is not an ancestor of HEAD")
    if not _is_ancestor(repo_root, base, head):
        raise SupersedeRefused(f"base {base} is not an ancestor of head {head}")
    owned = _owned_range_files(repo_root, base, head, deliverable_id) if deliverable_id else []

    used = None
    if from_share:
        def assemble() -> Dict[str, Any]:
            return assemble_from_share(
                repo_root=repo_root, session_id=session_id, plan_id=plan, plan_stem=plan_stem, head=head,
                judge_result=judge_result,
            )

        try:
            try:
                assembled = assemble()
            except ShareStageMissing as exc:
                # A post-run review has no emitted prep stage; the range itself is the prep.
                if exc.stage != "prep":
                    raise
                _write_range_prep(repo_root, session_id, plan, base, head, deliverable_id, owned)
                assembled = assemble()
        except (ShareStageMissing, ShareStagesMissing, ValueError) as exc:
            raise SupersedeRefused(str(exc))
        prep_sidecar = assembled["prep_sidecar"]
        wave_sidecar_paths = assembled["wave_sidecar_paths"]
        stage_returns = assembled["stage_returns"]
        used = assembled["used"]

    _refuse_empty_prep(repo_root, prep_sidecar)

    stage_returns = _checked_stage_returns(repo_root, stage_returns, plan_file)
    record_stem, supersedes = _next_record(
        repo_root, review_wave_bookkeeping_stem(plan, session_id) + ".superseding", plan, supersedes
    )
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    rel = Path("state") / "superseding-reviews" / month / f"{record_stem}.md"
    target = repo_root / rel

    record = bookkeep_wave(
        [Path(p) for p in wave_sidecar_paths],
        repo_root=repo_root,
        session_id=session_id,
        plan_id=plan,
        prep_sidecar=prep_sidecar,
        record_stem=record_stem,
        stage_returns=stage_returns,
        plan_stem=plan_stem,
        run_diff=owned or None,
    )
    src = Path(record["sidecar_path"])
    text = src.read_text(encoding="utf-8").replace("\r\n", "\n")
    split = split_frontmatter(text)
    fm = (yaml.safe_load(split.fm_text) or {}) if split is not None else {}
    fm = {
        "kind": "superseding-review",
        "plan_id": plan,
        "commit_range": {"base": base, "head": head},
        "supersedes": supersedes,
        **{k: v for k, v in fm.items() if k not in ("kind", "plan_id", "commit_range", "supersedes")},
    }
    body = text.split("\n---\n", 1)[1] if "\n---\n" in text else ""
    out = (
        "---\n"
        + yaml.safe_dump(fm, default_flow_style=False, sort_keys=False).strip()
        + "\n---\n"
        + body
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(out)
    except FileExistsError:
        raise SupersedeRefused(f"superseding record already exists: {rel.as_posix()}")
    declare_write(str(target))
    result = {"record_path": rel.as_posix(), "record": fm}
    if used is not None:
        result["used"] = used
    return result


@register_op("review_mint.record_superseding_review")
def _record_superseding_review_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Params: plan, commit_range {base, head}, wave_sidecar_paths,
    prep_sidecar, stage_returns, session_id, optional supersedes, optional
    from_share (assemble the three from the share dir; refused naming the
    first missing stage)."""
    root = main_worktree_root(repo_root) if repo_root else Path(params.get("repo_root") or ".")
    try:
        result = record_superseding_review(
            repo_root=root,
            plan=params["plan"],
            commit_range=params["commit_range"],
            wave_sidecar_paths=[Path(p) for p in params.get("wave_sidecar_paths") or []],
            prep_sidecar=params.get("prep_sidecar"),
            stage_returns=params.get("stage_returns"),
            session_id=params["session_id"],
            supersedes=params.get("supersedes"),
            from_share=bool(params.get("from_share")),
            judge_result=params.get("judge_result"),
            deliverable_id=params.get("deliverable_id"),
        )
    except SupersedeRefused as exc:
        return {"status": "refused", "reason": str(exc)}
    return {"status": "recorded", **result}


def _json_arg(raw: "str | None") -> Any:
    """A CLI JSON argument: inline JSON when it opens with `{`, else a file path read first; None when unset."""
    if not raw:
        return None
    if not raw.lstrip().startswith("{"):
        raw = Path(raw).read_text(encoding="utf-8")
    return json.loads(raw)


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="record-superseding-review")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--wave-sidecar", action="append", default=[])
    parser.add_argument("--prep-sidecar", default=None)
    parser.add_argument(
        "--stage-returns-json", default=None, help="the stage returns JSON (inline or a file path)"
    )
    parser.add_argument(
        "--from-share", action="store_true",
        help="assemble prep, reviewer, delivery, tests and judge returns from this session's "
        "plan-scoped sidecars; excludes --wave-sidecar, --prep-sidecar, --stage-returns-json",
    )
    parser.add_argument(
        "--judge-result", default=None,
        help="with --from-share: the exit-criterion-judge's returned terminal-judge-result JSON "
        "(inline or a file path); the judge writes no sidecar",
    )
    parser.add_argument(
        "--deliverable-id", default=None,
        help="count the range-prep over only commits carrying this Deliverable-Id "
        "(default: the plan file's deliverable_id)",
    )
    parser.add_argument(
        "--supersedes", default=None,
        help="the record this one replaces (required once one exists for the plan), or a commit id",
    )
    parser.add_argument("--repo-root", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.from_share and (args.wave_sidecar or args.prep_sidecar or args.stage_returns_json):
        print(
            "record-superseding-review: --from-share excludes --wave-sidecar, --prep-sidecar "
            "and --stage-returns-json",
            file=sys.stderr,
        )
        return 2
    try:
        stage_returns = _json_arg(args.stage_returns_json)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"record-superseding-review: --stage-returns-json unreadable: {exc}", file=sys.stderr)
        return 2
    try:
        judge_result = _json_arg(args.judge_result)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"record-superseding-review: --judge-result unreadable: {exc}", file=sys.stderr)
        return 2

    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    try:
        result = record_superseding_review(
            repo_root=repo_root,
            plan=args.plan,
            commit_range={"base": args.base, "head": args.head},
            wave_sidecar_paths=[Path(p) for p in args.wave_sidecar],
            prep_sidecar=args.prep_sidecar,
            stage_returns=stage_returns,
            session_id=args.session_id,
            supersedes=args.supersedes,
            from_share=args.from_share,
            judge_result=judge_result,
            deliverable_id=args.deliverable_id,
        )
    except SupersedeRefused as exc:
        print(f"record-superseding-review: refused: {exc}", file=sys.stderr)
        return 1
    for stage, paths in (result.get("used") or {}).items():
        print(f"record-superseding-review: used {stage}: {', '.join(paths)}", file=sys.stderr)
    criterion = result["record"].get("criterion")
    if (isinstance(criterion, dict) and criterion.get("judge_status") == "met"
            and criterion.get("status") == "not_met"):
        print(
            f"record-superseding-review: criterion recorded not_met: {criterion.get('observation')}",
            file=sys.stderr,
        )
    print(result["record_path"])
    return 0

