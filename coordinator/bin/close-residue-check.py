"""Refuse a session close that leaves a sole EM's residue in the tree.

Default invocation: ``close-residue-check.py`` from the repo (cwd), session id from
``--session-id`` or ``CLAUDE_SESSION_ID``. Exit 0 = the close may proceed; exit 1 = the close is
refused. Stdout is one JSON object; the human reason goes to stderr.

Interim path: the tree is dirty and no other live session shares the repo -> refuse, listing the
dirty paths. Presence path: when the ``session.safe_commit_offer`` dry run answers, its groups
(the session's own ``safe_paths`` plus its ``adoption_groups``) are surfaced for the commit agent
and its ``gitignore_candidates`` are reported; paths outside every group remain residue. The
helper never commits, deletes, or ignores anything.

Offer contract consumed (presence-checked, every key optional): ``safe_paths`` is a list of path
strings; ``adoption_groups`` is a list of ``{"paths": [...], "message": "..."}``;
``gitignore_candidates`` is a list of path strings.

Stdout bound: stdout carries at most ``STDOUT_BYTE_CAP`` bytes of JSON. Over that, the full verdict is
written to a receipt file outside the repo, named by ``full_receipt_path``, and the stdout lists are
trimmed until the JSON fits; a trimmed list gains a sibling ``<key>_omitted`` count (a group's
``paths`` gains ``paths_omitted``).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LIST_CAP = 40
#: Most entries any one list in the stdout JSON carries; the omitted count is named beside it.
STDOUT_LIST_CAP = 200
#: Most bytes of JSON stdout carries; the full verdict goes to ``full_receipt_path`` beyond it.
STDOUT_BYTE_CAP = 8192
_METHOD_NOT_FOUND = -32601


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=120, creationflags=_NO_WINDOW
    )


def dirty_paths(repo: Path) -> list[str]:
    """Tracked-modified, staged and untracked (non-ignored) paths of ``repo``, sorted."""
    proc = _run(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git status failed: {proc.stderr.strip()}")
    out: set[str] = set()
    entries = proc.stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        out.add(entry[3:])
        if entry[0] in "RC":
            i += 1  # the rename/copy source follows as its own NUL field
    return sorted(out)


def _invoke(op: str, params: dict) -> dict | None:
    """Dial an engine op; ``None`` when the door is absent, the op is unregistered, or it errors."""
    door = shutil.which("coordinator-invoke")
    if door is None:
        return None
    try:
        proc = _run([door, op, json.dumps(params)])
        reply = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(reply, dict) or "error" in reply:
        return None
    result = reply.get("result")
    return result if isinstance(result, dict) else None


def engine_residue(repo: Path, session_id: str) -> dict | None:
    """The engine's residue answer, or ``None`` when no residue-bearing op is reachable."""
    offer = _invoke("session.safe_commit_offer", {"cwd": str(repo), "session_id": session_id, "dry_run": True})
    if offer is None or offer.get("error"):
        return None
    return residue_from_offer(offer)


def residue_from_offer(offer: dict) -> dict:
    """The offer's commit groups: the session's own ``safe_paths``, then its ``adoption_groups``."""
    groups = []
    own = [p for p in offer.get("safe_paths") or [] if isinstance(p, str)]
    if own:
        groups.append({"paths": own, "message": "session's own claimed paths"})
    groups.extend(g for g in offer.get("adoption_groups") or [] if isinstance(g, dict))
    out = {"groups": groups, "gitignore_candidates": list(offer.get("gitignore_candidates") or [])}
    if isinstance(offer.get("sole_em"), bool):
        out["sole_em"] = offer["sole_em"]
    return out


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").lower()


def peers_in_repo(repo: Path, session_id: str) -> list[str] | None:
    """Other live sessions whose cwd is in ``repo``; ``None`` when the roster is unreachable."""
    roster = _invoke("session.peer_roster", {"repo_root": str(repo)})
    if roster is None or not isinstance(roster.get("rows"), list):
        return None
    root = _norm(str(repo))
    peers = []
    for row in roster["rows"]:
        if row.get("is_self") or row.get("session_id") == session_id:
            continue
        cwd = _norm(str(row.get("cwd", "")))
        if cwd == root or cwd.startswith(root + "/"):
            peers.append(str(row.get("address") or row.get("session_id")))
    return peers


def _covered(path: str, group_paths: set[str]) -> bool:
    return any(path == g or path.startswith(g.rstrip("/") + "/") for g in group_paths)


def evaluate(
    repo: Path,
    session_id: str,
    *,
    sole_em: bool | None = None,
    get_dirty: Callable[[Path], list[str]] = dirty_paths,
    get_engine: Callable[[Path, str], dict | None] = engine_residue,
    get_peers: Callable[[Path, str], list[str] | None] = peers_in_repo,
) -> dict:
    """The refusal verdict: ``refuse`` plus the dirty paths, engine groups and residue behind it."""
    dirty = get_dirty(repo)
    verdict: dict = {
        "refuse": False,
        "reason": "clean",
        "dirty": dirty,
        "residue": [],
        "groups": [],
        "gitignore_candidates": [],
        "engine": "absent",
        "sole_em": None,
    }
    if not dirty:
        return verdict

    peers: list[str] | None = []
    if sole_em is None:
        peers = get_peers(repo, session_id)
        sole_em = None if peers is None else not peers
    verdict["sole_em"] = sole_em
    if sole_em is False:
        verdict["reason"] = "peers-live"
        verdict["peers"] = peers
        return verdict
    if sole_em is None:
        verdict["note"] = "peer roster unreachable; sole-EM status unproven, refusing"

    residue = get_engine(repo, session_id)
    if residue is None:
        verdict.update(refuse=True, reason="dirty-tree", residue=dirty)
        return verdict

    if residue.get("sole_em") is False:
        verdict.update(sole_em=False, reason="peers-live", engine="present", note="engine offer: not the sole live EM")
        return verdict

    groups = [g for g in residue.get("groups") or [] if isinstance(g, dict) and g.get("paths")]
    group_paths = {p for g in groups for p in g["paths"]}
    leftover = [p for p in dirty if not _covered(p, group_paths)]
    verdict.update(
        engine="present",
        groups=groups,
        gitignore_candidates=list(residue.get("gitignore_candidates") or []),
        residue=leftover,
    )
    if leftover:
        verdict.update(refuse=True, reason="residue-outside-groups")
    elif groups:
        verdict.update(refuse=True, reason="groups-pending-commit")
    return verdict


def bound_for_stdout(verdict: dict, cap: int = STDOUT_LIST_CAP) -> dict:
    """A copy of ``verdict`` whose lists hold at most ``cap`` entries, each trim named as ``<key>_omitted``."""
    out = dict(verdict)
    for key, value in verdict.items():
        if not isinstance(value, list):
            continue
        if key == "groups":
            kept = []
            for group in value[:cap]:
                paths = group.get("paths") if isinstance(group, dict) else None
                if isinstance(paths, list) and len(paths) > cap:
                    group = {**group, "paths": paths[:cap], "paths_omitted": len(paths) - cap}
                kept.append(group)
            out[key] = kept
        else:
            out[key] = value[:cap]
        if len(value) > cap:
            out[f"{key}_omitted"] = len(value) - cap
    return out


def _write_receipt(verdict: dict) -> str:
    """Write the full ``verdict`` JSON to a receipt file under the temp dir (never the repo); its path."""
    receipt_dir = Path(tempfile.gettempdir()) / "coordinator" / "close-residue"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="close-residue-", suffix=".json", dir=receipt_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(verdict, fh, indent=2)
    return name


def stdout_json(verdict: dict, byte_cap: int = STDOUT_BYTE_CAP) -> str:
    """The stdout JSON for ``verdict``: whole when nothing is trimmed and it fits ``byte_cap`` bytes, else a
    trimmed copy naming ``full_receipt_path`` (so an omitted entry is never lost), the list cap halved until it fits."""
    bounded = bound_for_stdout(verdict)
    whole = json.dumps(bounded, indent=2)
    if bounded == verdict and len(whole.encode("utf-8")) <= byte_cap:
        return whole
    receipt = _write_receipt(verdict)
    cap = STDOUT_LIST_CAP
    while True:
        out = {**bound_for_stdout(verdict, cap), "full_receipt_path": receipt}
        text = json.dumps(out, separators=(",", ":"))
        if len(text.encode("utf-8")) <= byte_cap or cap == 0:
            return text
        cap //= 2


def _human(verdict: dict) -> str:
    shown = verdict["residue"] or verdict["dirty"]
    lines = [f"close-residue-check: REFUSED ({verdict['reason']}), {len(shown)} path(s)"]
    lines += [f"  {p}" for p in shown[:_LIST_CAP]]
    if len(shown) > _LIST_CAP:
        lines.append(f"  ... +{len(shown) - _LIST_CAP} more")
    if verdict["groups"]:
        lines.append(f"commit the {len(verdict['groups'])} engine group(s), then re-run")
    if verdict["gitignore_candidates"]:
        lines.append("add the gitignore_candidates as ignore rules, then re-run")
    if verdict.get("note"):
        lines.append(verdict["note"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=Path.cwd())
    ap.add_argument("--session-id", default=os.environ.get("CLAUDE_SESSION_ID", ""))
    ap.add_argument(
        "--sole-em",
        choices=("auto", "yes", "no"),
        default="auto",
        help="override the live-peer roster probe",
    )
    args = ap.parse_args(argv)
    sole = {"auto": None, "yes": True, "no": False}[args.sole_em]
    try:
        verdict = evaluate(args.repo.resolve(), args.session_id, sole_em=sole)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"close-residue-check: cannot read the tree: {exc}", file=sys.stderr)
        return 1
    print(stdout_json(verdict))
    if verdict["refuse"]:
        print(_human(verdict), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
