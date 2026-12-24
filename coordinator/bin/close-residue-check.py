#!/usr/bin/env python3
"""Refuse a session close that leaves residue this session owns or wrote in the tree.

Default invocation: ``close-residue-check.py`` from the repo (cwd), session id from
``--session-id`` or ``CLAUDE_SESSION_ID``. Exit 0 = the close may proceed; exit 1 = the close is
refused. Stdout is one JSON object; the human reason goes to stderr.

The native close census (``close_residue.snapshot`` and ``owned_uncommitted_payload``) decides
what the session owns. Dirt the census reports ``open`` refuses, live peers or not (paths a live
peer claims are ``contested``, never residue). A census of ``not-applicable`` or ``clean`` means
nothing owned: the close commit has released the session's claims by the time the skill runs this.
With no live peer, dirt no claim covers refuses when its mtime is at or after
``session_start_floor`` or when it is a deletion (no mtime proves its age); older dirt is listed
under ``retained`` and never refuses, never offered for adoption. An unreadable census or session
start refuses and names why. With live peers and a census that is not ``open`` the close passes.
Without a session id or an engine the dirty-tree refusal stands.

The ``session.safe_commit_offer`` dry run is optional: when it answers, its ``safe_paths`` and
``mtime_orphans`` refuse and its ``adoption_groups`` are surfaced only for the paths that refuse;
an unanswered offer is named in the verdict (``offer_unanswered``) and never decides it. The helper
never commits, deletes, or ignores anything.

Offer contract consumed (presence-checked, every key optional): ``safe_paths``, ``mtime_orphans``,
``sole_em_residue`` and ``gitignore_candidates`` are lists of path strings; ``adoption_groups`` is
a list of ``{"paths": [...], "message": "..."}``; ``sole_em`` is a bool.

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
    """Dial an engine op; the op's result dict, or ``{"error": <reason>}`` when the door is absent,
    the call times out or fails, or the op is unregistered. ``None`` only for a reply with no result."""
    door = shutil.which("coordinator-invoke")
    if door is None:
        return {"error": "coordinator-invoke is not on PATH"}
    try:
        proc = _run([door, op, json.dumps(params)])
        reply = json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        return {"error": f"{op} timed out"}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"error": f"{op} failed: {type(exc).__name__}"}
    if not isinstance(reply, dict):
        return {"error": f"{op} replied with a non-object"}
    if "error" in reply:
        return {"error": f"{op} refused: {str(reply['error'])[:200]}"}
    result = reply.get("result")
    return result if isinstance(result, dict) else None


def engine_residue(repo: Path, session_id: str) -> dict | None:
    """The engine's residue answer, or ``{"unanswered": <reason>}`` when the offer does not answer."""
    offer = _invoke("session.safe_commit_offer", {"cwd": str(repo), "session_id": session_id, "dry_run": True})
    if offer is None:
        return {"unanswered": "session.safe_commit_offer returned no result"}
    if offer.get("error"):
        return {"unanswered": str(offer["error"])}
    return residue_from_offer(offer)


def residue_from_offer(offer: dict) -> dict:
    """The offer's commit groups (the session's own ``safe_paths``, then its ``adoption_groups``) and the
    path lists the verdict reads: ``own_paths``, ``mtime_orphans``, ``sole_em_residue``."""

    def strs(key: str) -> list[str]:
        return [p for p in offer.get(key) or [] if isinstance(p, str)]

    groups = []
    own = strs("safe_paths")
    if own:
        groups.append({"paths": own, "message": "session's own claimed paths"})
    groups.extend(g for g in offer.get("adoption_groups") or [] if isinstance(g, dict))
    out = {
        "groups": groups,
        "gitignore_candidates": list(offer.get("gitignore_candidates") or []),
        "own_paths": own,
        "mtime_orphans": strs("mtime_orphans"),
        "sole_em_residue": strs("sole_em_residue"),
    }
    if isinstance(offer.get("sole_em"), bool):
        out["sole_em"] = offer["sole_em"]
    return out


def _engine_on_path() -> None:
    """Put ``coordinator_core`` on ``sys.path`` through the bin's own resolver; raises ``ImportError`` when it cannot."""
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import cc_invoke

    if cc_invoke.ensure_engine_on_path(__file__) is None:
        raise ImportError("coordinator engine root not resolvable")


def peer_claimed_paths(repo: Path, session_id: str) -> set[str]:
    """Paths a live peer touch-claims; empty when the peer read is unavailable, so an unreadable
    peer set never hides this session's own residue."""
    try:
        _engine_on_path()
        from coordinator_core.workstream_complete import directives_commit_tail

        return set(directives_commit_tail.live_peer_touch_claimed_paths(repo, session_id))
    except Exception:  # noqa: BLE001 - the peer set is advisory; any failure reads as "no peer claims"
        return set()


def engine_census(repo: Path, session_id: str, peer_claimed: set[str] | frozenset[str] = frozenset()) -> dict:
    """The native census: ``close_residue.owned_uncommitted_payload`` over ``snapshot``, or
    ``{"verdict": "unreadable", "reason": ...}`` when there is no session id or the engine cannot answer."""
    if not session_id:
        return {"verdict": "unreadable", "reason": "no session id"}
    try:
        _engine_on_path()
        from coordinator_core.workstream_complete import close_residue

        snap = close_residue.snapshot(repo, session_id)
        return close_residue.owned_uncommitted_payload(repo, snap, peer_claimed=peer_claimed)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        return {"verdict": "unreadable", "reason": f"census unavailable: {type(exc).__name__}"}


def start_floor(repo: Path, session_id: str) -> float | None:
    """``session_start_floor`` epoch seconds, or ``None`` when unreadable."""
    if not session_id:
        return None
    try:
        _engine_on_path()
        from coordinator_core.session.scan_floor import session_start_floor

        return session_start_floor(repo, session_id)
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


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
    get_census: Callable[..., dict] = engine_census,
    get_peer_claimed: Callable[[Path, str], set[str]] = peer_claimed_paths,
    get_floor: Callable[[Path, str], float | None] = start_floor,
) -> dict:
    """The refusal verdict: ``refuse`` plus the dirty paths, census, engine groups, residue and
    ``retained`` (older unclaimed dirt that never refuses) behind it."""
    dirty = get_dirty(repo)
    verdict: dict = {
        "refuse": False,
        "reason": "clean",
        "dirty": dirty,
        "residue": [],
        "retained": [],
        "groups": [],
        "gitignore_candidates": [],
        "engine": "absent",
        "census": "not-read",
        "sole_em": None,
    }
    if not dirty:
        return verdict

    peers: list[str] | None = []
    if sole_em is None:
        peers = get_peers(repo, session_id)
        sole_em = None if peers is None else not peers
    verdict["sole_em"] = sole_em
    notes: list[str] = []
    if sole_em is None:
        notes.append("peer roster unreachable; sole-EM status unproven, refusing")

    peer_claimed = get_peer_claimed(repo, session_id) if sole_em is not True else set()
    census = get_census(repo, session_id, peer_claimed)
    census_verdict = str(census.get("verdict"))
    verdict["census"] = census_verdict
    if census.get("contested"):
        verdict["contested"] = list(census["contested"])
    if census_verdict == "open":
        verdict.update(refuse=True, reason="owned-uncommitted", residue=list(census.get("items") or []))
        if peers:
            verdict["peers"] = peers
        return _with_note(verdict, notes)

    if sole_em is False:
        verdict["reason"] = "peers-live"
        verdict["peers"] = peers
        return _with_note(verdict, notes)

    residue = get_engine(repo, session_id)
    offer_unanswered = None
    if residue is None:
        offer_unanswered = "session.safe_commit_offer returned no result"
    elif "unanswered" in residue:
        offer_unanswered = str(residue["unanswered"])
    if offer_unanswered is not None:
        verdict["offer_unanswered"] = offer_unanswered
        residue = {}
    else:
        verdict["engine"] = "present"

    census_unreadable = census_verdict not in ("not-applicable", "clean")
    if census_unreadable and offer_unanswered is not None:
        verdict.update(refuse=True, reason="dirty-tree", residue=dirty)
        notes.append(f"census unreadable ({census.get('reason')}); offer unanswered ({offer_unanswered})")
        return _with_note(verdict, notes)

    if residue.get("sole_em") is False:
        verdict.update(sole_em=False, reason="peers-live")
        notes.append("engine offer: not the sole live EM")
        return _with_note(verdict, notes)

    groups_all = [g for g in residue.get("groups") or [] if isinstance(g, dict) and g.get("paths")]
    own_paths = set(residue.get("own_paths") or [])
    orphans = set(residue.get("mtime_orphans") or [])
    verdict["gitignore_candidates"] = list(residue.get("gitignore_candidates") or [])

    if census_unreadable:
        verdict.update(refuse=True, reason="census-unreadable", residue=dirty)
        notes.append(f"close census unreadable ({census_verdict}: {census.get('reason')}); nothing can be proven old")
        verdict["groups"] = groups_all
        return _with_note(verdict, notes)

    floor = get_floor(repo, session_id)
    refusing: list[str] = []
    retained: list[str] = []
    unaged: list[str] = []
    for path in dirty:
        if path in own_paths or path in orphans:
            refusing.append(path)
        elif floor is None:
            unaged.append(path)
            refusing.append(path)
        elif _written_since(repo, path, floor):
            refusing.append(path)
        else:
            retained.append(path)
    if unaged:
        notes.append("session start unreadable; the age of unclaimed dirt cannot be proven, refusing")
    refusing_set = set(refusing)
    groups = []
    for group in groups_all:
        kept = [p for p in group["paths"] if p in refusing_set]
        if kept:
            groups.append({**group, "paths": kept})
    group_paths = {p for g in groups for p in g["paths"]}
    leftover = [p for p in refusing if not _covered(p, group_paths)]
    verdict.update(groups=groups, residue=leftover, retained=retained)
    if leftover:
        verdict.update(refuse=True, reason="residue-outside-groups")
    elif groups:
        verdict.update(refuse=True, reason="groups-pending-commit")
    elif retained:
        verdict["reason"] = "retained-only"
    return _with_note(verdict, notes)


def _written_since(repo: Path, path: str, floor: float) -> bool:
    """True when ``path`` was modified at or after ``floor``, or is gone (a deletion has no mtime to age)."""
    try:
        return os.lstat(repo / path).st_mtime >= floor
    except OSError:
        return True


def _with_note(verdict: dict, notes: list[str]) -> dict:
    if notes:
        verdict["note"] = "; ".join(notes)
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
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import cli_shared

    receipt_dir = Path(cli_shared.managed_temp_root()) / "close-residue"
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
    if verdict.get("retained"):
        lines.append(f"{len(verdict['retained'])} older path(s) retained (not this session's, never adopted)")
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
    if verdict.get("retained"):
        print(
            f"close-residue-check: ok; {len(verdict['retained'])} older path(s) retained, not this session's",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
