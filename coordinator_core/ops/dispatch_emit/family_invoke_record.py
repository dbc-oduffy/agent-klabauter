"""Contract and reader for a family stage's vendor-CLI invocation record.

The engine invoker (`INVOKE_MODULE`) spawns the vendor CLI and writes, under
`stage_family.family_scratch_dir(row, run)`: `<stage>.invocation.json`, `<stage>.raw.stdout`,
`<stage>.raw.stderr`. A path is family-authored only when the record's own pre/post fingerprints
differ and the CLI exited 0. The record also carries `pre_state`/`post_state` — per-path
`{"fingerprint", "identity"}` observations taken around the CLI process — which are the family
route's receipt for `witness`: the one deterministic predicate at the evidence boundary that
credits an in-window identical-byte rewrite of a declared path (mtime moved inside the CLI's own
window with a paired successful action, current state still matching the bound post-write
observation). The exact final family text stays bound to the invocation through the saved native
final output beside the record (`raw_stdout_path`/`raw_stderr_path`). Stdlib only; spawns nothing.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from coordinator_core.ops.dispatch_emit import stage_family
from coordinator_core.ops.dispatch_emit.write_baseline import fingerprint

INVOKE_MODULE = "coordinator_core.ops.dispatch_emit.family_invoke"
RECORD_SUFFIX = ".invocation.json"
RAW_STDOUT_SUFFIX = ".raw.stdout"
RAW_STDERR_SUFFIX = ".raw.stderr"
UNCHANGED_CAUSE = "unchanged across the CLI process"
PRE_STATE_KEY = "pre_state"
POST_STATE_KEY = "post_state"

#: Witness rejections: stable reason strings the consumers quote verbatim.
MISSING_RECEIPT = "missing receipt"
FAILED_ACTION = "failed action"
MISMATCHED_ACTION = "mismatched action"
UNPROVEN_PATH = "unproven path"
SUPERSEDED_ATTEMPT = "superseded attempt"
OUT_OF_WINDOW = "out-of-window observation"
NO_OBSERVABLE_CHANGE = "no observable change"
CURRENT_MOVED = "current state differs from the bound post-write observation"

RECORD_KEYS = (
    "family", "stage", "argv", "exit_code", "started_at", "ended_at",
    stage_family.VENDOR_MODEL_KEY, "pre", "post", PRE_STATE_KEY, POST_STATE_KEY, "error",
)

__all__ = (
    "INVOKE_MODULE", "RECORD_SUFFIX", "RAW_STDOUT_SUFFIX", "RAW_STDERR_SUFFIX", "UNCHANGED_CAUSE", "RECORD_KEYS",
    "PRE_STATE_KEY", "POST_STATE_KEY", "MISSING_RECEIPT", "FAILED_ACTION", "MISMATCHED_ACTION", "UNPROVEN_PATH",
    "SUPERSEDED_ATTEMPT", "OUT_OF_WINDOW", "NO_OBSERVABLE_CHANGE", "CURRENT_MOVED",
    "record_path", "raw_stdout_path", "raw_stderr_path", "read", "authored_paths", "fingerprint",
    "authoring_family", "identity", "observe", "receipt", "witness", "witnessed_paths",
)


def _dir(root: Path, run_id: str, row: str) -> Path:
    return Path(root) / stage_family.family_scratch_dir(row, run_id)


def record_path(root: Path, run_id: str, row: str, stage: str) -> Path:
    """Absolute path of `<stage>.invocation.json` for the row."""
    return _dir(root, run_id, row) / f"{stage}{RECORD_SUFFIX}"


def raw_stdout_path(root: Path, run_id: str, row: str, stage: str) -> Path:
    """Absolute path of the CLI's raw stdout capture for the stage."""
    return _dir(root, run_id, row) / f"{stage}{RAW_STDOUT_SUFFIX}"


def raw_stderr_path(root: Path, run_id: str, row: str, stage: str) -> Path:
    """Absolute path of the CLI's raw stderr capture for the stage."""
    return _dir(root, run_id, row) / f"{stage}{RAW_STDERR_SUFFIX}"


def _ended(rec: dict) -> str:
    v = rec.get("ended_at")
    return v if isinstance(v, str) else ""


def read(root: Path, run_id: str, row: str) -> list[dict]:
    """Every parseable `<stage>.invocation.json` in the row's dir, ordered by `ended_at`.

    A row may run more than one stage, so all records return. Unreadable or non-object files
    are skipped; an absent dir yields [].
    """
    d = _dir(root, run_id, row)
    try:
        files = sorted(d.glob(f"*{RECORD_SUFFIX}"))
    except OSError:
        return []
    out: list[dict] = []
    for f in files:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            out.append(doc)
    out.sort(key=_ended)
    return out


def authored_paths(record: Optional[dict]) -> frozenset:
    """Paths whose post fingerprint differs from pre, when the record's exit_code is 0.

    A non-zero or missing exit_code, or a malformed pre/post, authors nothing.
    """
    if not isinstance(record, dict) or record.get("exit_code") != 0:
        return frozenset()
    pre, post = record.get("pre"), record.get("post")
    if not isinstance(pre, dict) or not isinstance(post, dict):
        return frozenset()
    return frozenset(p for p in post if post.get(p) != pre.get(p))


def authoring_family(root: Path, run_id: str, rows) -> str:
    """Family of the latest record, across `rows`, that authored at least one path; "" when none did.

    A record with no authored path (read-only stage, failed CLI) never names an author.
    """
    latest: Optional[dict] = None
    for row in rows:
        for rec in read(root, run_id, row):
            if authored_paths(rec) and (latest is None or _ended(rec) >= _ended(latest)):
                latest = rec
    fam = latest.get("family") if latest else None
    return fam.strip().lower() if isinstance(fam, str) else ""


def identity(root: Path, rel: str) -> Optional[dict]:
    """Native stat identity of `root/rel`: dev, ino, mtime_ns and birth (epoch seconds when the
    platform provides it — None on a platform without birth time). None when the path is absent.
    Symlinks are followed: the observed file is the one a write lands in; a link escaping the repo
    root is refused by `witness`, never by the observation."""
    try:
        st = os.stat(Path(root) / rel)
    except OSError:
        return None
    return {"dev": st.st_dev, "ino": st.st_ino, "mtime_ns": st.st_mtime_ns, "birth": getattr(st, "st_birthtime", None)}


def observe(root: Path, paths: Iterable[str]) -> dict[str, dict]:
    """`{path: {"fingerprint": fp, "identity": identity}}` for each path; an absent path carries
    None for both. One stat and (cached) one byte hash per path; spawns nothing."""
    return {p: {"fingerprint": fingerprint(root, p), "identity": identity(root, p)} for p in paths}


def _norm(path: object) -> str:
    s = str(path).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _unproven(root: Path, rel: object) -> Optional[str]:
    """None when `rel` is a repo-relative path that resolves inside `root`; else the reason. A
    symlink that escapes the root never proves a declared write."""
    if not isinstance(rel, str) or not rel.strip():
        return "empty path"
    pure = PurePosixPath(rel.replace("\\", "/"))
    if pure.is_absolute() or ".." in pure.parts or (len(rel) > 1 and rel[1] == ":"):
        return "not a repo-relative path"
    base = os.path.realpath(Path(root))
    real = os.path.realpath(Path(root) / rel)
    if real != base and not real.startswith(base + os.sep):
        return "the path escapes the repo root"
    return None


def _epoch(value: object) -> Optional[float]:
    """Epoch seconds of an ISO-8601 instant (Z or explicit offset) or an epoch number; None when
    unparseable. Both `started_at`/`ended_at` spellings the recorders write are accepted."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.replace(".", "", 1).isdigit():
        try:
            return float(text)
        except ValueError:
            return None
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    for parse in (lambda: datetime.fromisoformat(iso), lambda: datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ"),
                  lambda: datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")):
        try:
            return parse().timestamp()
        except (ValueError, OverflowError):
            continue
    return None


def receipt(record: object, path: str) -> dict:
    """The witness receipt for `path` from one invocation record's own capture: the attempt is the
    record's stage, the action the vendor CLI process itself (exit_code), and the pre/post
    observations the record's `pre_state`/`post_state`. A record without state observations (a
    pre-change record) yields a receipt `witness` refuses — never a credit."""
    rec = record if isinstance(record, dict) else {}
    pre = rec.get(PRE_STATE_KEY)
    post = rec.get(POST_STATE_KEY)
    pre_obs = pre.get(path) if isinstance(pre, dict) else None
    post_obs = post.get(path) if isinstance(post, dict) else None
    return {
        "attempt": rec.get("stage"),
        "path": path,
        "action": {"exit_code": rec.get("exit_code")},
        "started_at": rec.get("started_at"),
        "ended_at": rec.get("ended_at"),
        "pre": pre_obs if isinstance(pre_obs, dict) else None,
        "post": post_obs if isinstance(post_obs, dict) else None,
    }


def witness(
    root: Path, run_id: str, row: str, receipt: object, *, active_attempt: object = None
) -> tuple[Optional[dict], str]:
    """The one deterministic witness predicate at the evidence boundary, shared by the explicit
    family consumer and the ordinary digest consumer: `(witness, "")` when the receipt proves this
    row's attempt rewrote the declared path inside its work window — identical bytes included — and
    the file on disk still matches the bound post-write observation; else `(None, reason)`.

    A receipt is `{attempt, path, action, started_at, ended_at, pre, post}`. The action pairs the
    host attempt to a successful write: the family form is the vendor CLI process
    (`{"exit_code": 0}`); the ordinary form is the native write-tool request
    (`{"tool": "<write tool>", "path": <repo-relative path>}`, a `ok: False`/`error` entry is a
    failed action). Refused, in order: a missing or malformed receipt; an unproven path (not
    repo-relative, or a symlink escaping the root); a failed action; a tool action naming a
    different path; a superseded attempt (`active_attempt` names the row's live attempt); an
    out-of-window post observation (the post mtime must fall inside the attempt's interval — an
    untouched path keeps its old mtime and never passes); no observable change (identical bytes
    with an unchanged inode and mtime: touch-only evidence, including a coarse clock that cannot
    separate the rewrite from the prior write, credits nothing); and a current state that moved
    off the bound post-write observation (a later replacement, even with the same bytes).

    Native high-resolution mtime is used where available; birth time is optional evidence, never
    required. The witness is stored nowhere by this predicate and never touches a byte baseline;
    callers keep it beside the attempt it names. Stdlib only; spawns nothing."""
    if not isinstance(receipt, dict):
        return None, MISSING_RECEIPT
    for key in ("attempt", "path", "action", "started_at", "ended_at", "pre", "post"):
        if receipt.get(key) is None:
            return None, f"{MISSING_RECEIPT}: {key}"
    path = receipt.get("path")
    bad = _unproven(root, path)
    if bad:
        return None, f"{UNPROVEN_PATH}: {bad}"
    action = receipt.get("action")
    if not isinstance(action, dict):
        return None, f"{MISSING_RECEIPT}: action"
    tool = action.get("tool") or action.get("toolName")
    if "exit_code" in action:
        if action.get("exit_code") != 0:
            return None, FAILED_ACTION
    elif isinstance(tool, str) and tool:
        if action.get("ok") is False or isinstance(action.get("error"), str):
            return None, FAILED_ACTION
        if _norm(action.get("path")) != _norm(path):
            return None, MISMATCHED_ACTION
    else:
        return None, f"{MISSING_RECEIPT}: action carries neither an exit_code nor a named write tool"
    if active_attempt is not None and str(receipt.get("attempt")) != str(active_attempt):
        return None, f"{SUPERSEDED_ATTEMPT}: {receipt.get('attempt')!r} is not the active attempt {active_attempt!r}"
    post = receipt.get("post")
    post_id = post.get("identity") if isinstance(post, dict) else None
    if not isinstance(post, dict) or not isinstance(post_id, dict):
        return None, f"{MISSING_RECEIPT}: post observation"
    started, ended = _epoch(receipt.get("started_at")), _epoch(receipt.get("ended_at"))
    if started is None or ended is None or ended < started:
        return None, f"{MISSING_RECEIPT}: work interval"
    mtime_ns = post_id.get("mtime_ns")
    mtime_s = mtime_ns / 1e9 if isinstance(mtime_ns, int) else _epoch(mtime_ns)
    if not isinstance(mtime_s, float) or not started <= mtime_s <= ended:
        return None, OUT_OF_WINDOW
    pre = receipt.get("pre")
    pre = pre if isinstance(pre, dict) else {}
    if post.get("fingerprint") == pre.get("fingerprint") and pre.get("fingerprint") is not None:
        pre_id = pre.get("identity")
        if not isinstance(pre_id, dict):
            return None, f"{MISSING_RECEIPT}: pre identity"
        if pre_id.get("ino") == post_id.get("ino") and pre_id.get("mtime_ns") == post_id.get("mtime_ns"):
            return None, NO_OBSERVABLE_CHANGE
    if fingerprint(root, path) != post.get("fingerprint"):
        return None, CURRENT_MOVED
    cur = identity(root, path)
    if not isinstance(cur, dict) or cur.get("ino") != post_id.get("ino") or cur.get("mtime_ns") != post_id.get("mtime_ns"):
        return None, CURRENT_MOVED
    return {
        "run_id": run_id, "row": row, "attempt": receipt.get("attempt"), "path": path,
        "fingerprint": post.get("fingerprint"), "identity": dict(post_id), "action": dict(action),
        "started_at": receipt.get("started_at"), "ended_at": receipt.get("ended_at"),
    }, ""


def witnessed_paths(root: Path, run_id: str, row: str, record: object, paths: Optional[Iterable[str]] = None) -> frozenset[str]:
    """The paths whose receipt from this one invocation record verifies: the record's own
    `pre_state`/`post_state` capture is the receipt, the record's stage is the active attempt.
    `paths` bounds the check (the declared writes); default: every path the record's `post_state`
    observed. A record without state observations verifies nothing."""
    rec = record if isinstance(record, dict) else {}
    post = rec.get(POST_STATE_KEY)
    if not isinstance(post, dict):
        return frozenset()
    wanted = list(post) if paths is None else [p for p in paths if p in post]
    stage = rec.get("stage")
    out: set[str] = set()
    for p in wanted:
        wit, _ = witness(root, run_id, row, receipt(rec, p), active_attempt=stage)
        if wit is not None:
            out.add(p)
    return frozenset(out)
