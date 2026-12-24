"""coordinator_core.ops.fleet._memo_push_pending -- durable push-pending records.

One JSON file per delivery commit that still owes a push, under
`<sender outbox>/push-pending/<commit_sha>.json`. Pure stdlib, zero git spawns.

Negative-spec:
    - A record is removed only by `remove_pending` (a landed push, or an
      upstream tree already holding the path); a failed or rejected push goes
      through `bump_attempt`, which never deletes; the sweep never retires by
      attempt count (`is_due` only holds a record for its backoff); only the
      explicit drain op retires an exhausted record, always with a receipt.
    - `bump_attempt` never recreates a record that was removed meanwhile.
    - Unreadable or malformed files are skipped by `list_pending`, never raised.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ops.fleet._memo_anchor import PIN_REF_PREFIX
from coordinator_core.ops.fleet._outbox_enum import outbox_dir

PENDING_LEAF = "push-pending"

BACKOFF_BASE_S = 60.0
BACKOFF_CEILING_S = 3600.0
HELD_NOTICE_PERIOD_S = 3600.0

#: Keys every record carries; `attempts` and `last_error` default on write.
REQUIRED_KEYS = (
    "receiver_root",
    "remote",
    "branch",
    "path",
    "blob_sha",
    "message",
    "commit_sha",
    "parent_sha",
)

#: Set by `list_pending` on each returned row so `bump_attempt` can find its
#: file; never persisted.
RECORD_PATH_KEY = "record_path"

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def pending_dir(worktree: object) -> Path:
    """The `push-pending/` directory of the sender outbox rooted at `worktree`."""
    return outbox_dir(Path(str(worktree))) / PENDING_LEAF


def _record_file(worktree: object, commit_sha: str) -> Path:
    if not _SHA_RE.match(commit_sha or ""):
        raise ValueError(f"commit_sha {commit_sha!r} is not a lowercase hex object id")
    return pending_dir(worktree) / f"{commit_sha}.json"


def _write_atomic(target: Path, row: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.stem}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_pending(worktree: object, record: dict) -> Path:
    """Write `record` under its `commit_sha` and return the file path.

    Raises ValueError when a `REQUIRED_KEYS` key is missing or `commit_sha`
    is not a hex object id. Rewriting the same sha replaces the file.
    """
    missing = [k for k in REQUIRED_KEYS if k not in record]
    if missing:
        raise ValueError(f"push-pending record lacks {', '.join(missing)}")
    row = {k: v for k, v in record.items() if k != RECORD_PATH_KEY}
    row.setdefault("attempts", 0)
    row.setdefault("last_error", "")
    target = _record_file(worktree, row["commit_sha"])
    _write_atomic(target, row)
    return target


def list_pending(worktree: object) -> list[dict]:
    """Every readable record, oldest sha-name first, each with `RECORD_PATH_KEY` set."""
    root = pending_dir(worktree)
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for path in sorted(root.glob("*.json"), key=lambda p: p.name):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict) or any(k not in row for k in REQUIRED_KEYS):
            continue
        row[RECORD_PATH_KEY] = str(path)
        rows.append(row)
    return rows


def backoff_s(attempts: int) -> float:
    """The wait after `attempts` failed pushes: doubling, capped at `BACKOFF_CEILING_S`."""
    if attempts <= 0:
        return 0.0
    return min(BACKOFF_BASE_S * (2 ** min(attempts - 1, 30)), BACKOFF_CEILING_S)


def is_due(record: dict, now: float) -> bool:
    """True when `record` may be pushed at wall-clock `now` (epoch seconds).

    A record is never retired by its attempt count; it is only held until its
    backoff since `last_attempt_at` has elapsed. A record without a readable
    timestamp is due.
    """
    try:
        attempts = int(record.get("attempts", 0))
        last = float(record["last_attempt_at"])
    except (KeyError, TypeError, ValueError):
        return True
    return now >= last + backoff_s(attempts)


def claim_held_notice(record: dict, now: float) -> bool:
    """True once per `HELD_NOTICE_PERIOD_S` for a record backing off; persists the stamp.

    `record` must come from `list_pending`. Never raises on a vanished file.
    """
    location = record.get(RECORD_PATH_KEY)
    if not location:
        return False
    try:
        if now < float(record["held_notice_at"]) + HELD_NOTICE_PERIOD_S:
            return False
    except (KeyError, TypeError, ValueError):
        pass
    target = Path(location)
    if not target.exists():
        return False
    row = {k: v for k, v in record.items() if k != RECORD_PATH_KEY}
    row["held_notice_at"] = now
    _write_atomic(target, row)
    return True


def remove_pending(worktree: object, commit_sha: str) -> bool:
    """Delete the record for `commit_sha`; `False` when none existed."""
    try:
        _record_file(worktree, commit_sha).unlink()
    except FileNotFoundError:
        return False
    return True


def bump_attempt(record: dict, error: str) -> Optional[dict]:
    """Rewrite `record`'s file with `attempts` + 1 and `last_error` set to `error`.

    `record` must come from `list_pending`. Returns the updated row, or `None`
    when the file is gone (the record is not resurrected).
    """
    location = record.get(RECORD_PATH_KEY)
    if not location:
        raise ValueError("record has no record_path; take it from list_pending")
    target = Path(location)
    if not target.exists():
        return None
    row = {k: v for k, v in record.items() if k != RECORD_PATH_KEY}
    row["attempts"] = int(row.get("attempts", 0)) + 1
    row["last_error"] = str(error)
    row["last_attempt_at"] = time.time()
    _write_atomic(target, row)
    row[RECORD_PATH_KEY] = str(target)
    return row


STATE_DELIVERED_REMOTE = "delivered_remote_verified"
STATE_LOCAL_PINNED = "local_pinned_remote_unconfirmed"
STATE_UNDELIVERED = "undelivered"

_LEGACY_HOME_NAME = ".coordinator-claude-settings"
_PIN_REF_PREFIX = PIN_REF_PREFIX


def _norm(path: object) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def resolve_receiver_root(root: object) -> Path:
    """Map a receiver root under the retired settings home to the same path under the current home.

    Changes `root` only when it lies under `<base>/.coordinator-claude-settings`
    and the current home (`COORDINATOR_SETTINGS_HOME`, else `.agent-coordinator-settings` when present, i.e.
    `<base>/<settings_home_basename()>`) exists; otherwise returns it unchanged.
    """
    from coordinator_core._settings_home import settings_home_basename

    original = Path(str(root))
    base = os.environ.get("CLAUDE_HOME") or os.path.expanduser("~")
    legacy = _norm(os.path.join(base, _LEGACY_HOME_NAME))
    default_current = os.path.join(base, settings_home_basename())
    current = os.environ.get("COORDINATOR_SETTINGS_HOME") or default_current
    if _norm(current) == legacy:
        current = default_current
    if not os.path.isdir(current):
        return original
    norm_root = _norm(original)
    if norm_root != legacy and not norm_root.startswith(legacy + os.sep):
        return original
    rel = os.path.relpath(norm_root, legacy)
    return Path(current) if rel == "." else Path(current) / rel


def default_remote_tip_reader(receiver_root: object, remote: str, branch: str) -> Optional[str]:
    """The local `refs/remotes/<remote>/<branch>` tip at `receiver_root`; reads refs only, never fetches."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    if not branch:
        return None
    try:
        common = resolve_git_common_dir(receiver_root)
        return git_objects.read_ref_loose_or_packed(common, f"refs/remotes/{remote}/{branch}")
    except (OSError, ValueError):
        return None


def classify_pending(record: dict, *, remote_tip_reader=default_remote_tip_reader) -> dict:
    """Classify `record` as `{state, receiver_root, reason, retired_receiver_root, remote_tip}`; reads local refs and objects only.

    Pinned means `refs/coordinator/inbox-pin/<commit_sha>` at the resolved root
    equals `commit_sha`. Remote-verified means the record's `path` is in the tree
    of the tip `remote_tip_reader(root, remote, branch)` returns. Pinned and
    verified is `STATE_DELIVERED_REMOTE`; pinned alone is `STATE_LOCAL_PINNED`;
    anything else is `STATE_UNDELIVERED` with the reason. Never fetches or pushes.
    """
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.fleet import _upstream_delivery

    root = resolve_receiver_root(record["receiver_root"])
    commit_sha = str(record["commit_sha"])
    stored = str(record.get("receiver_root", ""))
    out = {
        "state": STATE_UNDELIVERED,
        "receiver_root": str(root),
        "reason": "",
        "retired_receiver_root": stored if _norm(root) != _norm(stored) else None,
        "remote_tip": None,
    }
    pinned = False
    try:
        common = resolve_git_common_dir(root)
        pinned = git_objects.read_ref_loose_or_packed(common, _PIN_REF_PREFIX + commit_sha) == commit_sha
    except (OSError, ValueError):
        pass
    if not pinned:
        out["reason"] = f"no {_PIN_REF_PREFIX}{commit_sha} pin at {root}"
        return out
    out["state"] = STATE_LOCAL_PINNED
    remote, branch = str(record["remote"]), str(record["branch"])
    tip = remote_tip_reader(root, remote, branch)
    out["remote_tip"] = tip or None
    if not tip:
        out["reason"] = f"pinned locally; no refs/remotes/{remote}/{branch} tip to verify against"
        return out
    present = _upstream_delivery.path_in_tree(root, tip, str(record["path"]))
    if present is True:
        out["state"] = STATE_DELIVERED_REMOTE
        out["reason"] = f"{record['path']} is in {remote}/{branch} at {tip}"
    elif present is None:
        out["reason"] = f"pinned locally; tree of {remote}/{branch} at {tip} is unreadable"
    else:
        out["reason"] = f"pinned locally; {record['path']} is absent from {remote}/{branch} at {tip}"
    return out


def set_state(record: dict, state: str, reason: str, receiver_root: object) -> Optional[dict]:
    """Rewrite `record`'s file with `state`, `state_reason` and `receiver_root`; atomic.

    `record` must come from `list_pending`. When `receiver_root` differs from the
    stored one, the stored one is kept as `retired_receiver_root`. Writes nothing
    and returns the row as given when all three already match. Returns the
    updated row, or `None` when the file is gone (never resurrected).
    """
    location = record.get(RECORD_PATH_KEY)
    if not location:
        raise ValueError("record has no record_path; take it from list_pending")
    target = Path(location)
    if not target.exists():
        return None
    row = {k: v for k, v in record.items() if k != RECORD_PATH_KEY}
    new_root = str(receiver_root)
    if (
        row.get("state") == state
        and row.get("state_reason") == str(reason)
        and _norm(new_root) == _norm(row.get("receiver_root", ""))
    ):
        return dict(record)
    if _norm(new_root) != _norm(row.get("receiver_root", "")):
        row.setdefault("retired_receiver_root", row.get("receiver_root"))
    row["receiver_root"] = new_root
    row["state"] = state
    row["state_reason"] = str(reason)
    _write_atomic(target, row)
    row[RECORD_PATH_KEY] = str(target)
    return row


RETIRED_LEAF = "push-retired"


def retired_dir(worktree: object) -> Path:
    """The `push-retired/` receipt directory of the sender outbox rooted at `worktree`."""
    return outbox_dir(Path(str(worktree))) / RETIRED_LEAF


def _pinned_blob(receiver_root: object, commit_sha: str, rel_path: str) -> Optional[str]:
    """The blob sha of `rel_path` in `commit_sha`'s tree at `receiver_root`; `None` when unreadable."""
    from coordinator_core.git import git_state

    try:
        info = git_state.read_commit(Path(str(receiver_root)), commit_sha)
        if info is None:
            return None
        normalized = rel_path.replace("\\", "/").strip("/")
        spine = git_state.read_tree_spine(Path(str(receiver_root)), [normalized], root_tree_sha=info.tree)
        if spine is None:
            return None
        parent_dir, _, leaf = normalized.rpartition("/")
        entry = spine.get(parent_dir, {}).get(leaf)
        return entry[1] if entry else None
    except (OSError, ValueError):
        return None


def retire_with_receipt(worktree: object, record: dict, verdict: dict, *, now: Optional[float] = None) -> Optional[Path]:
    """Retire a row addressed to a retired root whose commit is pinned at the current home.

    Writes `push-retired/<commit_sha>.json` naming the local pin (commit and
    blob), the open remote item (remote, branch, tip, reason), the retired root
    and the current `receiver_root`, then removes the row. Returns the receipt path; `None` unless `verdict` is
    `STATE_LOCAL_PINNED` for a row whose root moved. Never pushes or fetches.
    """
    if verdict.get("state") != STATE_LOCAL_PINNED or not verdict.get("retired_receiver_root"):
        return None
    sha = str(record["commit_sha"])
    receipt = {
        "disposition": "retired_not_retried",
        "commit_sha": sha,
        "path": record["path"],
        "retired_receiver_root": verdict["retired_receiver_root"],
        "receiver_root": verdict["receiver_root"],
        "local_pin": {
            "receiver_root": verdict["receiver_root"],
            "ref": _PIN_REF_PREFIX + sha,
            "commit_sha": sha,
            "blob_sha": record.get("blob_sha") or _pinned_blob(verdict["receiver_root"], sha, str(record["path"])),
        },
        "remote_open_item": {
            "status": "open",
            "remote": record["remote"],
            "branch": record["branch"],
            "tip": verdict.get("remote_tip"),
            "reason": verdict.get("reason", ""),
        },
        "attempts": int(record.get("attempts", 0)),
        "retired_at": time.time() if now is None else now,
    }
    target = retired_dir(worktree) / f"{sha}.json"
    _record_file(worktree, sha)
    _write_atomic(target, receipt)
    remove_pending(worktree, sha)
    return target


#: A record at or past this many failed pushes is classified by `exhausted_disposition`.
EXHAUSTED_ATTEMPTS = 20

#: Lowercased `last_error` fragments: a reject a rebuild onto the remote tip can heal.
REBASE_ERROR_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "[rejected]",
    "parent diverged",
)

#: Lowercased `last_error` fragments no retry can heal: unreadable blob, bad object, auth failure.
RETIRE_ERROR_MARKERS = (
    "anchored blob",
    "bad object",
    "authentication failed",
    "could not read username",
    "returned error: 401",
    "returned error: 403",
)

DISPOSITION_REBASE = "rebase"
DISPOSITION_RETIRE = "retire"
DISPOSITION_KEEP = "keep"


def exhausted_disposition(record: dict) -> Optional[str]:
    """`None` below `EXHAUSTED_ATTEMPTS`; else `rebase`, `retire` or `keep` from `last_error`.

    `retire` markers win over `rebase` ones. Matching is case-insensitive;
    an unmatched error (for example "is not pushable") is `keep`.
    """
    try:
        attempts = int(record.get("attempts", 0))
    except (TypeError, ValueError):
        return None
    if attempts < EXHAUSTED_ATTEMPTS:
        return None
    error = str(record.get("last_error", "")).lower()
    if any(marker in error for marker in RETIRE_ERROR_MARKERS):
        return DISPOSITION_RETIRE
    if any(marker in error for marker in REBASE_ERROR_MARKERS):
        return DISPOSITION_REBASE
    return DISPOSITION_KEEP


def retire_exhausted_with_receipt(
    worktree: object, record: dict, *, reason_class: str, now: Optional[float] = None
) -> Path:
    """Write `push-retired/<commit_sha>.json` (`disposition: retired_exhausted`), then remove the record.

    The receipt lands before the removal, so a crash leaves a record, never
    none. Returns the receipt path. Never pushes or fetches.
    """
    sha = str(record["commit_sha"])
    _record_file(worktree, sha)
    receipt = {
        "disposition": "retired_exhausted",
        "commit_sha": sha,
        "path": record["path"],
        "receiver_root": record["receiver_root"],
        "remote": record["remote"],
        "branch": record["branch"],
        "attempts": int(record.get("attempts", 0)),
        "last_error": str(record.get("last_error", "")),
        "reason_class": reason_class,
        "retired_at": time.time() if now is None else now,
    }
    target = retired_dir(worktree) / f"{sha}.json"
    _write_atomic(target, receipt)
    remove_pending(worktree, sha)
    return target


def retarget_pending(worktree: object, old_commit_sha: str, new_record: dict) -> Path:
    """Write `new_record`, then remove the record keyed by `old_commit_sha`.

    A rebuild changes the commit sha, so it is a new file; the new one lands
    first so a crash between the two leaves a record, never none.
    """
    written = write_pending(worktree, new_record)
    if old_commit_sha != new_record["commit_sha"]:
        remove_pending(worktree, old_commit_sha)
    return written
