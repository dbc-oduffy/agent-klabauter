"""Per-session XS by-hand lane / residue window: record + zero-spawn diff budget.

The record lives at `<session hub>/<sid>/xs-lane.json` (`session_hub_path.hub_for_common`) as
`{kind: xs|residue, base_sha, state: open|spent, paths: [repo-relative], denies?: int}`. `denies`
counts the projected denies the lane took; it is separate from the line budget (a denied attempt
consumes no budget) and is not spend. A present `denies` that is not a non-negative int makes the
record corrupt. `measure()` prices the
record's paths plus the triggering path as added+deleted lines (the `git diff --numstat` unit)
between the blob at the pinned `base_sha` and the working text, with the triggering edit applied in
memory. Nothing the EM declares enters the measurement.

Negative-spec:
  - No subprocess: base blobs are read in-process (`git_state.read_commit` ->
    `read_tree_spine` -> `git_objects.read_object`). A `git diff` spawn per edit is a defect.
  - `base_sha` is pinned at open and never re-read from HEAD, so a commit is not a budget refill.
  - A file whose text equals its base does not count; a revert frees its slot.
  - Line endings are priced as `git diff --numstat` prices them under autocrlf: CRLF is read as LF
    on both sides, so an EOL-only difference costs 0. LF-only files stay byte-exact.
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Callable, NamedTuple, Optional

BUDGET_FILES = 2
BUDGET_LINES = 30
GOLF_DENY_LIMIT = 2
#: The warning-bearing edit starts the count at one. The tenth qualifying edit repeats the nag and
#: restarts the count; no streak ever denies.
CONSECUTIVE_LIMIT = 10
#: A prose (.md/.txt) edit is never limited; every PROSE_NAG_EVERY-th one in a row carries a nag.
PROSE_NAG_EVERY = 10

KIND_XS = "xs"
KIND_RESIDUE = "residue"
STATE_OPEN = "open"
STATE_SPENT = "spent"

_LANE_FILENAME = "xs-lane.json"

# Optional record fields: `advised` (bool) latches a strict deny after the engine-ask step was named;
# `unmeasured` ([repo-relative]) lists writes that could not be priced and make the lane over budget.
ADVISED_KEY = "advised"
UNMEASURED_KEY = "unmeasured"


class Usage(NamedTuple):
    files: int
    lines: int
    over: bool


def lane_path(repo_root, sid: str) -> Path:
    from coordinator_core.session import core as _core

    hub = _core._sessions_dir_resolve(str(repo_root))
    if not hub:
        raise RuntimeError(f"session hub unresolvable for {repo_root!s}")
    return Path(hub) / sid / _LANE_FILENAME


def read_lane(repo_root, sid: str) -> Optional[dict]:
    """The session's lane record, or None when absent. An unreadable or malformed record reads as
    a `spent` xs record: the budget fails closed, never open."""
    try:
        path = lane_path(repo_root, sid)
    except Exception:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return _corrupt_record()
    try:
        rec = json.loads(raw)
    except ValueError:
        return _corrupt_record()
    if (
        not isinstance(rec, dict)
        or rec.get("kind") not in (KIND_XS, KIND_RESIDUE)
        or rec.get("state") not in (STATE_OPEN, STATE_SPENT)
        or not isinstance(rec.get("base_sha"), str)
        or not isinstance(rec.get("paths"), list)
    ):
        return _corrupt_record()
    if "denies" in rec:
        d = rec["denies"]
        if not isinstance(d, int) or isinstance(d, bool) or d < 0:
            return _corrupt_record()
    for key in ("code_streak", "prose_streak"):
        if key in rec:
            s = rec[key]
            if not isinstance(s, int) or isinstance(s, bool) or s < 0:
                return _corrupt_record()
    return rec


def deny_count(rec: dict) -> int:
    """Projected denies the lane took. An absent field reads 0; a corrupt record reads
    GOLF_DENY_LIMIT (fails closed)."""
    if rec.get("corrupt"):
        return GOLF_DENY_LIMIT
    return rec.get("denies", 0)


def record_deny(repo_root, sid: str, usage: Optional[Usage] = None, files: Optional[list] = None) -> int:
    """Increment the record's `denies` and return the new count. Absent record: writes nothing,
    returns 0. Corrupt record: writes nothing, returns GOLF_DENY_LIMIT. With `usage`, the latest
    measured denial is kept as `deny_usage: {files: [rel], lines: n}` for the sizing refusal."""
    rec = read_lane(repo_root, sid)
    if rec is None:
        return 0
    if rec.get("corrupt"):
        return GOLF_DENY_LIMIT
    rec["denies"] = deny_count(rec) + 1
    if usage is not None:
        rels = [_norm_rel(repo_root, p) for p in (files if files is not None else rec["paths"])]
        rec["deny_usage"] = {"files": list(dict.fromkeys(rels)), "lines": usage.lines}
    _write(repo_root, sid, rec)
    return rec["denies"]


def code_streak(rec: dict) -> int:
    """Consecutive counted code edits in the record. Absent reads 0; a corrupt record reads
    CONSECUTIVE_LIMIT (fails closed, mirroring `deny_count`)."""
    if rec.get("corrupt"):
        return CONSECUTIVE_LIMIT
    return rec.get("code_streak", 0)


def increment_code_streak(repo_root, sid: str) -> int:
    """Increment the session's consecutive-code-edit streak and return the new count.

    A lane-less session opens an XS lane at HEAD first (as `arm_advised` does) so the streak
    persists; a corrupt record writes nothing and returns CONSECUTIVE_LIMIT. Serialisation:
    hook calls for one session are serialised by the harness, so the read-modify-write needs
    no lane lock (the same assumption `record_deny` already makes). Zero spawns.
    """
    rec = _code_lane(repo_root, sid)
    if rec is None:
        return 0
    if rec.get("corrupt"):
        return CONSECUTIVE_LIMIT
    rec["code_streak"] = code_streak(rec) + 1
    _write(repo_root, sid, rec)
    return rec["code_streak"]


def _code_lane(repo_root, sid: str) -> Optional[dict]:
    rec = read_lane(repo_root, sid)
    if rec is None:
        try:
            from coordinator_core.git import git_state

            head = git_state.head_sha(repo_root)
        except Exception:
            head = None
        if not head or not open_xs_lane(repo_root, sid, head):
            return None
        rec = read_lane(repo_root, sid)
    return rec


def mark_code_nag_delivered(repo_root, sid: str) -> None:
    """Start the streak at the admitted write that carried the nag in the hook's output."""
    rec = _code_lane(repo_root, sid)
    if rec is None or rec.get("corrupt") or rec.get("code_nag_delivered") is True:
        return
    rec["code_nag_delivered"] = True
    rec["code_streak"] = 1
    _write(repo_root, sid, rec)


def restart_code_streak(repo_root, sid: str) -> None:
    """Restart the count after the threshold nag; the warning stays delivered, so the next ten
    edits are silent again."""
    rec = read_lane(repo_root, sid)
    if rec is None or rec.get("corrupt"):
        return
    rec["code_streak"] = 0
    _write(repo_root, sid, rec)


def increment_prose_streak(repo_root, sid: str) -> int:
    """Count one prose edit and return the new count. Absent lane: opens an XS lane at HEAD first,
    as `increment_code_streak` does. A corrupt record writes nothing and returns 0, so a prose edit
    never nags off a record it cannot trust."""
    rec = _code_lane(repo_root, sid)
    if rec is None or rec.get("corrupt"):
        return 0
    rec["prose_streak"] = rec.get("prose_streak", 0) + 1
    _write(repo_root, sid, rec)
    return rec["prose_streak"]


def reset_code_streak(repo_root, sid: str, reset_id: Optional[str] = None) -> bool:
    """Clear the code and prose streaks after a distinct engine submission/fire. The same `reset_id`
    never resets twice; a distinct one does. Returns False when nothing was reset."""
    rec = read_lane(repo_root, sid)
    if rec is None or rec.get("corrupt"):
        return False
    if reset_id is not None and rec.get("code_streak_reset_id") == reset_id:
        return False
    if (
        reset_id is None
        and not code_streak(rec)
        and not rec.get("prose_streak")
        and "code_nag_delivered" not in rec
        and "code_pause_started" not in rec
    ):
        return False
    rec["code_streak"] = 0
    rec["prose_streak"] = 0
    rec.pop("code_nag_delivered", None)
    rec.pop("code_pause_started", None)
    if reset_id is not None:
        rec["code_streak_reset_id"] = reset_id
    _write(repo_root, sid, rec)
    return True


def discard_fresh_xs_lane(repo_root, sid: str) -> bool:
    """Remove an open XS lane that holds no paths. True when removed; False for an absent,
    corrupt, residue, spent or path-holding record, or on OSError."""
    rec = read_lane(repo_root, sid)
    if (
        rec is None
        or rec.get("corrupt")
        or rec.get("kind") != KIND_XS
        or rec.get("state") != STATE_OPEN
        or rec["paths"]
    ):
        return False
    try:
        os.unlink(lane_path(repo_root, sid))
    except (OSError, RuntimeError):
        return False
    return True


def _corrupt_record() -> dict:
    return {"kind": KIND_XS, "state": STATE_SPENT, "base_sha": "", "paths": [], "corrupt": True}


def _write(repo_root, sid: str, rec: dict) -> None:
    path = lane_path(repo_root, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _create_exclusive(repo_root, sid: str, rec: dict) -> bool:
    """Create the record only if none exists. Atomic: a racing opener loses."""
    path = lane_path(repo_root, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    except OSError:
        if path.exists():
            return False
        os.replace(tmp, path)
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return True


def open_xs_lane(repo_root, sid: str, base_sha: str) -> bool:
    """Open the XS lane at `base_sha`. False, writing nothing, when any record exists."""
    return _create_exclusive(
        repo_root, sid, {"kind": KIND_XS, "base_sha": base_sha, "state": STATE_OPEN, "paths": []}
    )


def open_residue_window(repo_root, sid: str, base_sha: str, *, supersede_xs: bool = False) -> bool:
    """Open the post-landing residue window. Idempotent: True when a residue record exists or was
    created; False when an xs record holds the slot. With `supersede_xs`, a non-corrupt xs record
    is replaced by a fresh residue record (no paths, no denies); a corrupt one is refused."""
    fresh = {"kind": KIND_RESIDUE, "base_sha": base_sha, "state": STATE_OPEN, "paths": []}
    created = _create_exclusive(repo_root, sid, fresh)
    if created:
        return True
    rec = read_lane(repo_root, sid)
    if supersede_xs and rec and rec.get("kind") == KIND_XS and not rec.get("corrupt"):
        _write(repo_root, sid, fresh)
        return True
    return bool(rec) and rec.get("kind") == KIND_RESIDUE and not rec.get("corrupt")


def add_path(repo_root, sid: str, rel_path: str) -> None:
    rec = read_lane(repo_root, sid)
    if rec is None or rec.get("corrupt"):
        return
    rel = _norm_rel(repo_root, rel_path)
    if rel not in rec["paths"]:
        rec["paths"].append(rel)
        _write(repo_root, sid, rec)


def latch_advised(repo_root, sid: str, unmeasured_path: Optional[str] = None) -> None:
    """Latch the lane `advised`: the engine-ask step was named to the EM, so a strict guard denies
    every further product write until engine-ask fires. With `unmeasured_path`, also record a write
    that could not be priced; `measure()` then reads the lane as over budget, never as zero.
    Absent or corrupt record: writes nothing."""
    rec = read_lane(repo_root, sid)
    if rec is None or rec.get("corrupt"):
        return
    rel = _norm_rel(repo_root, unmeasured_path) if unmeasured_path else None
    changed = rec.get(ADVISED_KEY) is not True
    rec[ADVISED_KEY] = True
    if rel is not None and rel not in rec.get(UNMEASURED_KEY, []):
        rec[UNMEASURED_KEY] = [*rec.get(UNMEASURED_KEY, []), rel]
        changed = True
    if changed:
        _write(repo_root, sid, rec)


def is_advised(rec: dict) -> bool:
    """True once `latch_advised` ran on this lane record."""
    return rec.get(ADVISED_KEY) is True


def mark_spent(repo_root, sid: str) -> None:
    rec = read_lane(repo_root, sid)
    if rec is None or rec.get("corrupt") or rec.get("state") == STATE_SPENT:
        return
    rec["state"] = STATE_SPENT
    _write(repo_root, sid, rec)


def _norm_rel(repo_root, path: str) -> str:
    p = path.replace("\\", "/")
    root = os.path.abspath(str(repo_root)).replace("\\", "/").rstrip("/")
    if os.path.isabs(path):
        ap = os.path.abspath(path).replace("\\", "/")
        if ap == root or ap.startswith(root + "/"):
            return ap[len(root) + 1 :]
        return ap
    return os.path.normpath(p).replace("\\", "/")


def _abs(repo_root, rel: str) -> str:
    return rel if os.path.isabs(rel) else os.path.join(str(repo_root), rel)


def _read_text(abs_path: str) -> Optional[str]:
    try:
        with open(abs_path, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _lf(text: Optional[str]) -> Optional[str]:
    return text.replace("\r\n", "\n") if text else text


def project(file_path: str, tool_input: dict) -> Optional[str]:
    """The file's text after this tool call, computed in memory. None when it cannot be
    projected: a MultiEdit without an `edits` list, an `old_string` that is absent, or an
    unreadable file. A CRLF file is projected in LF, so an LF `old_string` finds its text."""
    if not isinstance(tool_input, dict):
        return None
    if isinstance(tool_input.get("content"), str) and "old_string" not in tool_input:
        return tool_input["content"]
    if isinstance(tool_input.get("Content"), str) and "Target" not in tool_input:
        return project_shell_write(file_path, tool_input["Content"], bool(tool_input.get("Append")))
    try:
        text = _read_text(file_path)
    except OSError:
        return None
    if text is None:
        return None
    crlf = "\r\n" in text
    text = _lf(text)
    edits = tool_input.get("edits")
    if "old_string" in tool_input:
        edits = [tool_input]
    elif "Target" in tool_input and "Replacement" in tool_input:
        edits = [{"old_string": tool_input.get("Target"), "new_string": tool_input.get("Replacement"), "replace_all": True}]
    elif isinstance(tool_input.get("ReplacementChunks"), list):
        edits = [
            {
                "old_string": chunk.get("TargetContent"),
                "new_string": chunk.get("ReplacementContent"),
                "replace_all": bool(chunk.get("AllowMultiple")),
            }
            for chunk in tool_input["ReplacementChunks"]
            if isinstance(chunk, dict)
        ]
    if not isinstance(edits, list) or not edits:
        return None
    for ed in edits:
        if not isinstance(ed, dict):
            return None
        old, new = ed.get("old_string"), ed.get("new_string")
        if crlf:
            old, new = _lf(old), _lf(new)
        if not isinstance(old, str) or not isinstance(new, str) or not old or old not in text:
            return None
        text = text.replace(old, new) if ed.get("replace_all") else text.replace(old, new, 1)
    return text


def project_shell_write(file_path: str, body: str, append: bool) -> Optional[str]:
    """The file's text after a `>` (body replaces) or `>>` (current text + body) heredoc write,
    computed in memory in LF. An absent append target projects to the body; None when an append
    target is unreadable for any other reason."""
    if not isinstance(body, str):
        return None
    body = _lf(body)
    if not append:
        return body
    try:
        text = _read_text(file_path)
    except OSError:
        return None
    return body if text is None else _lf(text) + body


def _base_reader(repo_root, base_sha: str, rels: list) -> "Callable[[str], Optional[str]]":
    """A `rel -> base text or None when absent at base` reader over `rels`; each blob is read on its call.
    Raises, here or on a call, when the base is unreadable.

    Trap: the git imports are function-local; the host-guard nag path imports this module for
    `read_lane`/`lane_path` only and must not pay for the object reader.
    """
    from coordinator_core.git import git_objects, git_state
    from coordinator_core.lifecycle import git_common_dir

    commit = git_state.read_commit(repo_root, base_sha)
    if commit is None:
        raise RuntimeError(f"base commit unreadable: {base_sha!r}")
    spine = git_state.read_tree_spine(repo_root, rels, root_tree_sha=commit.tree)
    if spine is None:
        raise RuntimeError("base tree unreadable")
    common_dir = git_common_dir(Path(repo_root))

    def read(rel: str) -> Optional[str]:
        directory, _, name = rel.rpartition("/")
        entry = spine.get(directory, {}).get(name)
        if entry is None:
            return None
        obj = git_objects.read_object(common_dir, entry[1])
        if obj is None or obj[0] != "blob":
            raise RuntimeError(f"base blob unreadable: {rel}")
        return obj[1].decode("utf-8", errors="replace")

    return read


def _base_texts(repo_root, base_sha: str, rels: list) -> dict:
    """{rel: base text or None when absent at base}. Raises when the base is unreadable."""
    read = _base_reader(repo_root, base_sha, rels)
    return {rel: read(rel) for rel in rels}


def _changed_lines(base: Optional[str], now: Optional[str]) -> int:
    base = _lf(base) or ""
    now = _lf(now) or ""
    if base == now:
        return 0
    a, b = base.splitlines(), now.splitlines()
    if not a or not b:
        return len(a) + len(b)
    total = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            total += (i2 - i1) + (j2 - j1)
    # A trailing-newline-only or EOL-only change has no line delta but is a real change.
    return total or 1


def measure(repo_root, record: dict, triggering_path: str, projected_text: str) -> Usage:
    """Budget use if `projected_text` becomes `triggering_path`'s content. Raises on an unreadable
    base; the caller denies that edit as unmeasurable."""
    trigger = _norm_rel(repo_root, triggering_path)
    rels = list(dict.fromkeys([*(_norm_rel(repo_root, p) for p in record.get("paths", [])), trigger]))
    bases = _base_texts(repo_root, record["base_sha"], rels)
    files = lines = 0
    for rel in rels:
        now = projected_text if rel == trigger else _read_text(_abs(repo_root, rel))
        n = _changed_lines(bases[rel], now)
        if n:
            files += 1
            lines += n
    return Usage(files, lines, files > BUDGET_FILES or lines > BUDGET_LINES or bool(record.get(UNMEASURED_KEY)))


def applied_changes(repo_root, record: dict, unexamined: Optional[list] = None) -> list:
    """[(rel, changed lines)] for each recorded path whose working text differs from its base blob,
    read in-process from the lane ledger. Empty when the base is unreadable.

    Passing a list as `unexamined` stops the count once it is over `BUDGET_FILES` or `BUDGET_LINES` and
    appends the paths not read to that list."""
    rels = list(dict.fromkeys(_norm_rel(repo_root, p) for p in record.get("paths", [])))
    if not rels:
        return []
    try:
        read = _base_reader(repo_root, record["base_sha"], rels)
    except Exception:
        return []
    out: list = []
    lines = 0
    for index, rel in enumerate(rels):
        try:
            base = read(rel)
        except Exception:
            return []
        n = _changed_lines(base, _read_text(_abs(repo_root, rel)))
        if n:
            out.append((rel, n))
            lines += n
            if unexamined is not None and (len(out) > BUDGET_FILES or lines > BUDGET_LINES):
                unexamined.extend(rels[index + 1:])
                break
    return out


def touched_s_or_larger(sid: str, repo_root) -> bool:
    """True when this session touched a sizing object whose tshirt is not XS (an unreadable object
    counts as larger). The single predicate for the re-size ratchet and the guard's branch order."""
    from coordinator_core.session.record_homes import is_sizing_path
    from coordinator_core.session.scope import _TOUCH_RECORD_FILENAME, _read_touch_record_as_legacy_lines
    from coordinator_core.session.scope import parse_touch_event

    try:
        sink = lane_path(repo_root, sid).parent / _TOUCH_RECORD_FILENAME
        lines, degraded = _read_touch_record_as_legacy_lines(sink)
    except Exception:
        return False
    if degraded:
        return False
    rels = {p for p in (parse_touch_event(ln)[2] for ln in lines) if p and is_sizing_path(p)}
    if not rels:
        return False
    import yaml

    for rel in rels:
        try:
            with open(os.path.join(str(repo_root), rel), "r", encoding="utf-8") as fh:
                obj = yaml.safe_load(fh)
        except (OSError, yaml.YAMLError):
            return True
        est = obj.get("estimate") if isinstance(obj, dict) else None
        if isinstance(est, dict):
            tshirt = est.get("tshirt")
        else:
            tshirt = obj.get("tshirt") if isinstance(obj, dict) else None
        if tshirt != "XS":
            return True
    return False
