"""`backlog-grind-assemble grind-row settle-run`: finish an already-ended grind run.

Re-runs only the commit-and-settle stage of a run whose process died before its terminal commit
fired: no fix, verify or close is repeated. Rows come from the first source that exists:
`--rows-file`, the run's persisted terminal-commit params file, then reconstruction from evidence.

Reconstruction trusts a row only when its `<id>.done.md` evidence exists and its archive
destination is on disk; its paths are its triage `declared_files`, the files its fix-paths record
(`<run_dir>/fix-paths/<id>.json`) names as touched or created, and that destination; its deletions
are the source row under the named queue plus the record's removed paths. A fixer's file named by
neither is left out; `--dry-run` prints it under `unclaimed_dirty` so an operator can supply the
corrected set through `--rows-file`. Unclaimed dirt is never staged.

Exit codes: 0 ok, 1 refusal (profile, commit or malformed rows), 2 usage.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from coordinator_core.backlog_grind_assemble import grind_rows
from coordinator_core.ops.dispatch_emit import grind_profile
from coordinator_core.session.record_homes import home_dir

SOURCE_ROWS_FILE = "rows-file"
SOURCE_PARAMS_FILE = "params-file"
SOURCE_EVIDENCE = "evidence"
RECONSTRUCTED_OUTCOME = "settled"

_USAGE = (
    "usage: grind-row settle-run --profile-dir D --profile P --run-id T --queue Q [--queue Q ...] "
    "--repo-root R [--run-dir RD] [--rows-file F] [--dry-run]"
)


def _split_argv(rest: list[str]) -> Optional[tuple[dict[str, str], list[str], bool]]:
    queues: list[str] = []
    others: list[str] = []
    dry_run = False
    i = 0
    while i < len(rest):
        if rest[i] == "--dry-run":
            dry_run = True
            i += 1
        elif rest[i] == "--queue" and i + 1 < len(rest):
            queues.append(rest[i + 1])
            i += 2
        else:
            others.append(rest[i])
            i += 1
    flags = grind_rows._parse_flags(
        others,
        required=("profile-dir", "profile", "run-id", "repo-root"),
        optional=("run-dir", "rows-file"),
    )
    if flags is None or not queues:
        return None
    return flags, queues, dry_run


def _rows_from_file(path: Path) -> list:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(doc, dict):
        grind = doc.get("grind")
        doc = grind.get("rows") if isinstance(grind, dict) else doc.get("rows")
    if not isinstance(doc, list):
        raise ValueError(f"{path}: no grind rows list")
    return [
        {"paths": [], "deleted_paths": [], **row} if isinstance(row, dict) else row for row in doc
    ]


def _triage_declared_files(run_dir: Path) -> dict[str, list[str]]:
    """`row_id -> declared_files` over every `<run_dir>/records/*.json` triage record."""
    declared: dict[str, list[str]] = {}
    for record_file in sorted((run_dir / "records").glob("*.json")):
        try:
            doc = json.loads(record_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for rec in (doc.get("rows") if isinstance(doc, dict) else None) or []:
            if not isinstance(rec, dict) or not isinstance(rec.get("row"), str):
                continue
            files = [f for f in rec.get("declared_files") or [] if isinstance(f, str) and f]
            declared.setdefault(rec["row"], [])
            declared[rec["row"]] += [f for f in files if f not in declared[rec["row"]]]
    return declared


def _fix_paths(run_dir: Path, row_id: str) -> dict[str, list[str]]:
    """The row's recorded fix paths; a corrupt record reads as none so reconstruction still lands."""
    from coordinator_core.backlog_grind_assemble import grind_fix_paths

    try:
        return grind_fix_paths.read(run_dir, row_id)
    except ValueError:
        return {k: [] for k in grind_fix_paths.KEYS}


def _queue_rel(queue: str, repo_root: Path) -> Optional[str]:
    rel = os.path.relpath(os.path.join(repo_root, queue), repo_root).replace("\\", "/")
    return None if rel == ".." or rel.startswith("../") else rel.rstrip("/")


def _pending_rearchive(repo_root: Path, profile: Any, run_id: str, queues: list[str]) -> list[dict]:
    """`[{row_id, source, destination}]` for each row with done evidence whose archive destination is absent
    and whose queue source is a file: a row a failed landing reopened."""
    evidence_dir = Path(home_dir(str(repo_root), "queue-grind")) / profile.name / "evidence" / run_id
    queue_rels = [q for q in (_queue_rel(q, repo_root) for q in queues) if q is not None]
    pending: list[dict] = []
    for done in sorted(evidence_dir.glob("*.done.md")):
        row_id = done.name[: -len(".done.md")]
        destination = grind_rows.archive_destination(profile.archive_path, run_id, f"{row_id}.yaml")
        if (repo_root / destination).exists():
            continue
        source = next((f"{q}/{row_id}.yaml" for q in queue_rels if (repo_root / q / f"{row_id}.yaml").is_file()), None)
        if source is not None:
            pending.append({"row_id": row_id, "source": source, "destination": destination})
    return pending


def _rearchive(repo_root: Path, pending: list[dict], rows: list) -> list[dict]:
    """Move each pending row's queue source onto its archive destination (the move `grind-row close` makes)
    so the deletion and the archive are visible to git; only rows the landing names are moved, and the
    moved row's source and destination join its deleted and declared paths. Returns the moves made."""
    named = {r.get("row_id"): r for r in rows if isinstance(r, dict)}
    moved: list[dict] = []
    for item in pending:
        row = named.get(item["row_id"])
        if row is None:
            continue
        src, dest = repo_root / item["source"], repo_root / item["destination"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        grind_rows._declare_before_unlink(src, repo_root)
        os.replace(src, dest)
        grind_rows._declare_under_repo_root(dest, repo_root)
        grind_rows._release_row_claim(src, repo_root)
        row["paths"] = list(dict.fromkeys([*(row.get("paths") or []), item["destination"]]))
        row["deleted_paths"] = list(dict.fromkeys([*(row.get("deleted_paths") or []), item["source"]]))
        moved.append(item)
    return moved


def _product_dirty(main_root: Path, rows: list, archive_path: str) -> list[str]:
    """Declared product paths of `rows` still changed in the worktree: row paths minus ledger-root and archive paths."""
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import LEDGER_ROOT
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import worktree_snapshot

    archive_prefix = archive_path.rstrip("/") + "/"
    declared = sorted({
        p for row in rows if isinstance(row, dict) for p in row.get("paths") or []
        if isinstance(p, str) and not p.startswith(LEDGER_ROOT) and not p.startswith(archive_prefix)
    })
    if not declared:
        return []
    snapshot = worktree_snapshot(main_root, declared, [], [])
    return [] if snapshot is None else [p for p in declared if p in snapshot.changed]


def reconstruct_rows(
    repo_root: Path, profile: Any, run_id: str, queues: list[str], run_dir: Path
) -> list[dict]:
    """Rows of `run_id` that reached their done evidence and whose archive destination is on disk
    or whose reopened queue source can be re-archived."""
    evidence_dir = Path(home_dir(str(repo_root), "queue-grind")) / profile.name / "evidence" / run_id
    declared = _triage_declared_files(run_dir)
    queue_rels = [q for q in (_queue_rel(q, repo_root) for q in queues) if q is not None]
    reopened = {p["row_id"] for p in _pending_rearchive(repo_root, profile, run_id, queues)}
    rows: list[dict] = []
    for done in sorted(evidence_dir.glob("*.done.md")):
        row_id = done.name[: -len(".done.md")]
        archived = grind_rows.archive_destination(profile.archive_path, run_id, f"{row_id}.yaml")
        if not (repo_root / archived).is_file() and row_id not in reopened:
            continue
        fix = _fix_paths(run_dir, row_id)
        removed = fix["removed"]
        paths = [*declared.get(row_id, []), *fix["touched"], *fix["created"], archived]
        rows.append(
            {
                "row_id": row_id,
                "outcome": RECONSTRUCTED_OUTCOME,
                "paths": [p for p in dict.fromkeys(paths) if p not in removed],
                "deleted_paths": list(
                    dict.fromkeys([*(f"{q}/{row_id}.yaml" for q in queue_rels), *removed])
                ),
            }
        )
    return rows


def _load_rows(
    flags: dict[str, str], queues: list[str], repo_root: Path, profile: Any, run_dir: Path
) -> tuple[str, list]:
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path

    run_id = flags["run-id"]
    if "rows-file" in flags:
        return SOURCE_ROWS_FILE, _rows_from_file(Path(flags["rows-file"]))
    persisted = params_path(repo_root, run_id)
    if persisted is not None and persisted.is_file():
        return SOURCE_PARAMS_FILE, _rows_from_file(persisted)
    return SOURCE_EVIDENCE, reconstruct_rows(repo_root, profile, run_id, queues, run_dir)


def _unclaimed_dirty(main_root: Path, rows: list) -> list[str]:
    """Dirty paths no row names, from the one status read; ledger-root dirt is not reported."""
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import LEDGER_ROOT
    from coordinator_core.ops.dispatch_emit.worktree_snapshot import worktree_snapshot

    snapshot = worktree_snapshot(main_root, [], [], [":/"])
    if snapshot is None:
        return []
    named = {p for row in rows if isinstance(row, dict) for p in (row.get("paths") or []) + (row.get("deleted_paths") or [])}
    return sorted(p for p in snapshot.changed if p not in named and not p.startswith(LEDGER_ROOT))


def _manifest_ledger_paths(run_dir: Path) -> list[str]:
    """Ledger-root paths the run's own `minted.jsonl` names; other runs' ledger dirt is never read."""
    from coordinator_core.ops.dispatch_emit import minted_records
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import LEDGER_ROOT

    return [e["path"] for e in minted_records.read(run_dir) if e["path"].startswith(LEDGER_ROOT)]


def record_run_ledgers(main_root: Path, profile: str, run_id: str, run_dir: Path) -> list[str]:
    """Record into the run's `minted.jsonl` every `<profile>` ledger file with a line citing this run's evidence dir,
    plus every file under that evidence dir itself, so both ride the terminal commit instead of stranding.

    `grind-row append` writes ledgers without a manifest, so the run's ledgers are found by the
    `/evidence/<run_id>/` path each line carries; another run's ledger is never named. Recorded
    `created: False`, so a refused commit never deletes one. Returns the repo-relative paths."""
    from coordinator_core.ops.dispatch_emit import minted_records
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import LEDGER_ROOT

    marker = f"/evidence/{run_id}/"
    ledger_dir = main_root / LEDGER_ROOT / profile
    found: list[str] = []
    for ledger in sorted(ledger_dir.glob("*.jsonl")):
        try:
            cites = marker in ledger.read_text(encoding="utf-8").replace("\\\\", "/")
        except OSError:
            continue
        if cites:
            found.append(f"{LEDGER_ROOT}{profile}/{ledger.name}")
    evidence_dir = ledger_dir / "evidence" / run_id
    if evidence_dir.is_dir():
        found += [
            f"{LEDGER_ROOT}{profile}/evidence/{run_id}/{f.relative_to(evidence_dir).as_posix()}"
            for f in sorted(evidence_dir.rglob("*")) if f.is_file()
        ]
    if found:
        minted_records.record(run_dir, [{"path": p, "created": False} for p in found])
    return found


def cmd_settle_run(rest: list[str]) -> int:
    parsed = _split_argv(rest)
    if parsed is None:
        return grind_rows._usage(_USAGE)
    flags, queues, dry_run = parsed
    repo_root = Path(flags["repo-root"])
    run_id = flags["run-id"]
    try:
        profile = grind_profile.load_profile(flags["profile"], Path(flags["profile-dir"]))
    except Exception as exc:  # noqa: BLE001 -- surfaced as a refusal, never swallowed
        print(f"grind-row settle-run: profile refused: {exc}", file=sys.stderr)
        return grind_rows.EXIT_REFUSAL
    from coordinator_core import lifecycle
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    run_dir = Path(flags["run-dir"]) if "run-dir" in flags else repo_root / RUN_DIR_ROOT / run_id
    try:
        source, rows = _load_rows(flags, queues, repo_root, profile, run_dir)
    except (OSError, ValueError) as exc:
        print(f"grind-row settle-run: rows refused: {exc}", file=sys.stderr)
        return grind_rows.EXIT_REFUSAL
    main_root = lifecycle.main_worktree_root(lifecycle.git_common_dir(repo_root))

    pending = _pending_rearchive(repo_root, profile, run_id, queues)
    if dry_run:
        named = {r.get("row_id") for r in rows if isinstance(r, dict)}
        print(
            json.dumps(
                {
                    "rows": rows, "unclaimed_dirty": _unclaimed_dirty(main_root, rows), "source": source,
                    "would_rearchive": [p for p in pending if p["row_id"] in named],
                },
                sort_keys=True,
            )
        )
        return grind_rows.EXIT_OK
    _rearchive(repo_root, pending, rows)

    from coordinator_core.ops.dispatch_emit.land_run_grind import commit_grind_rows

    params = {
        "run_id": run_id,
        "grind": {"profile": profile.name, "rows": rows, "halted": f"settled-after-run {run_id}"},
    }
    record_run_ledgers(main_root, profile.name, run_id, run_dir)
    reply = commit_grind_rows(main_root, repo_root, params, _manifest_ledger_paths(run_dir))
    dirty = [] if reply.get("committed") else _product_dirty(main_root, rows, profile.archive_path)
    if dirty:
        reply = {**reply, "nothing_to_commit": False, "product_dirty": dirty}
    print(json.dumps({**reply, "source": source}, sort_keys=True, default=str))
    refused = reply.get("refused") or reply.get("error") or dirty
    return grind_rows.EXIT_REFUSAL if refused else grind_rows.EXIT_OK
