"""Journals what each completed codex `file_change` changed, when it completes.

codex writes through apply_patch, which no hook sees, and its event names a path and a kind, no hunks. So a leg's
tailer keeps the bytes of every file its run may write, and an event is journaled as the difference between the bytes
last seen before it and the bytes on disk, as `edit` entries (a path HEAD lacks: one whole-text `write`, when codex's
own event created it, no file was there before, or the bytes before are the run's own).

invariant: only when the writer records (``shell_edit_window.foreign_write``) name no other run, session or agent
since those bytes were seen; a missing or unreadable record counts as one. Otherwise the step stays a write print, and
a row in the run's miss log gives the reason, which the landing refusal repeats with the accept call.

Accepted limits: a line a person types in an editor between two looks at the file, up to ``SETTLE_S`` before the event,
is journaled as codex's, because no record shows it; so is a change by another session's command that does not name the
path in that time. A change codex makes with a shell command alone has no `file_change` and is not journaled.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import time
from pathlib import Path
from typing import Collection, Dict, NamedTuple, Optional, Sequence

from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints, shell_edit_window

AGENT = "codex"
#: how long a change waits for the `file_change` that explains it; past it the change is not codex's.
SETTLE_S = 1.0
#: an unseen stretch longer than this also counts another session's commands that do not name the path.
NARROW_S = 2.0


class _Seen(NamedTuple):
    stat: Optional[list]
    data: Optional[bytes]
    at: float
    moved: Optional[float] = None


def _miss(root: Path, run_id: str, rel: str, reason: str, data: Optional[bytes]) -> None:
    from coordinator_core.write_guards.record_run_own_edit import log_miss

    sha = None if data is None else shell_edit_window._store(root, data)
    log_miss(
        root, "", AGENT, rel, None, {"tool_name": "apply_patch"}, reason=reason, runs=[(run_id, "live")],
        sha=sha, blob=sha,
    )


def _credit(
    root: Path, run_id: str, rel: str, before: Optional[bytes], after: Optional[bytes], since: Optional[float],
    named_only: bool, deleted: bool, created: bool = False,
) -> str:
    """Journal the change `before` -> `after` of `rel`; the reason when it is not journaled, "" when it is.
    `before` None with `since` given means no file was there; `created` that the event itself wrote the whole file."""
    from coordinator_core.ops.dispatch_emit import hand_edit_record
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(root, run_id)
    if after is None and not deleted:
        return ""
    directory.mkdir(parents=True, exist_ok=True)
    if after is None:
        # the event itself says codex deleted the file, so no earlier state is needed.
        why = "" if since is None else shell_edit_window.foreign_write(root, run_id, rel, since, True)
        if not why and rel not in hand_edit_record.deleted_paths(directory):
            hand_edit_record.record_deletion(directory, rel, agent_id=AGENT)
        return why
    image, tracked = shell_edit_window.run_image(root, run_id, rel)
    try:
        new = shell_edit_window._lf(after.decode("utf-8"))
        old = None if before is None else shell_edit_window._lf(before.decode("utf-8"))
    except UnicodeDecodeError:
        return "not UTF-8 text"
    if image == new:
        return ""
    fresh = not tracked and (created or old is None)
    if since is None or (old is None and not fresh):
        return "no state before the change is recorded"
    if image is None and not fresh:
        return "the file held lines the run did not record, or the run's earlier journal lines do not replay"
    beside: set = set()
    why = shell_edit_window.foreign_write(root, run_id, rel, since, named_only, beside)
    if why:
        return why
    if fresh or (not tracked and image == old):
        entries: Optional[list] = [shell_edit_window._entry("write", "", after.decode("utf-8"))]
    else:
        entries = shell_edit_window.step_entries(image, old, new)
    if entries is None:
        return "the change does not apply to the lines the run recorded"
    if beside and entries:
        hand_edit_record.record_overlap(directory, rel, beside)
    for entry in entries:
        own_edit_journal.append(
            directory, rel, entry["kind"], entry["old"], entry["new"], entry["replace_all"], run_id=run_id, agent_id=AGENT,
        )
    return ""


def _locked_credit(root: Path, run_id: str, rel: str, read, deleted: bool, created: bool = False) -> None:
    """``_credit`` under the path's lock; `read()` gives `(before, after, since, named_only)`. invariant: two legs of one run
    see each other's change on disk, so each compares and appends before the other may."""
    after: Optional[bytes] = None
    try:
        folder = shell_edit_window._checkout_dir(root)
        # invariant: a missing folder is not made anew here; ``foreign_write`` then answers that a writer is unknown.
        known = folder is not None and folder.is_dir()
        lock = folder / f"step-{hashlib.sha256(rel.encode('utf-8')).hexdigest()[:24]}.lock" if known else None
        if lock is not None and not run_write_prints._take_lock(lock):
            why = "another leg held the path's lock"
        else:
            try:
                before, after, since, named_only = read()
                why = _credit(root, run_id, rel, before, after, since, named_only, deleted, created)
            finally:
                if lock is not None:
                    lock.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 -- the print stands without the journal entry
        why = f"{type(exc).__name__}: {exc}"
    if why:
        try:
            _miss(root, run_id, rel, f"not journaled: {why}", after)
        except Exception:  # noqa: BLE001 -- the refusal then names the path without the reason
            pass


def settle_leg(root: Path, run_id: str, rels: Sequence[str], deleted: Collection[str]) -> None:
    """Journal what the leg's tailer did not: compare each of `rels` with the run's last print of it, else with its
    state at the stage. A path the stage did not declare has neither."""
    printed = {e["path"]: e for e in run_write_prints.print_log(root, run_id) if not e["dropped"]}
    for rel in rels:
        last = printed.get(rel)
        data = shell_edit_window._read(root / rel)
        if last is not None and data is not None and last["sha"] == shell_edit_window._sha(data):
            continue

        def state(rel: str = rel, last: Optional[dict] = last) -> tuple:
            if last is None:
                before, since = _stage_state(root, run_id, rel)
            else:
                before = shell_edit_window._load(root, last["sha"])
                since = None if before is None else last["at"]
            return before, shell_edit_window._read(root / rel), since, False

        _locked_credit(root, run_id, rel, state, rel in deleted)


def _stage_state(root: Path, run_id: str, rel: str) -> tuple:
    """`(bytes, time)` of a declared path at the run's stage, bytes None for no file; `(None, None)` when no record
    shows it. trap: the snapshot lists tracked files only; the write baseline alone tells an untracked file from none."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    home = record_dir(root, run_id)
    marker = stage_dirt_snapshot.read_snapshot(home)
    if marker is None or rel not in shell_edit_window._manifest_writes(root, run_id):
        return None, None
    sha = stage_dirt_snapshot.pre_stage_blobs(home).get(rel)
    data = stage_dirt_snapshot.pre_stage_bytes(home, sha) if sha else HeadView(root, [rel]).head_bytes(rel)
    baseline = _manifest(home).get("write_baseline")
    absent = not sha and isinstance(baseline, dict) and baseline.get(rel, "") is None
    return (None, None) if data is None and not absent else (data, marker / 1e9)


def _manifest(home: Path) -> dict:
    try:
        doc = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _manifest_named(home: Path) -> set:
    """The paths the run's manifest baselines or gives to its review."""
    doc = _manifest(home)
    try:
        return {p for key in ("write_baseline", "review_code_paths") for p in doc.get(key) or () if isinstance(p, str)}
    except TypeError:
        return set()


class StepJournal:
    """The bytes of the run's files as one codex leg last saw them, and the journaling of its steps. Never raises."""

    def __init__(self, root: Path, run_id: str, leg: str) -> None:
        self.root, self.run_id, self.leg = Path(root), run_id, leg
        self.seen: Dict[str, _Seen] = {}
        self._looked = time.time()
        self._absent: Dict[str, float] = {}
        self._command = ""
        try:
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            home = record_dir(self.root, run_id)
            known = shell_edit_window._manifest_writes(self.root, run_id) | _manifest_named(home)
            known |= set(own_edit_journal.entries(home))
            known |= {e["path"] for e in run_write_prints.print_log(self.root, run_id)}
            for rel in sorted(known):
                self._see(rel)
            # invariant: the writer records exist from the leg's start, so a missing folder later means they were lost.
            folder = shell_edit_window._checkout_dir(self.root)
            if folder is not None:
                folder.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001 -- a path not seen before its change is printed, not journaled
            pass

    def _see(self, rel: str) -> None:
        at, target = time.time(), self.root / rel
        stat = shell_edit_window._stat(target)
        if stat is not None and (stat[1] > shell_edit_window.NAMED_BYTES_MAX or not target.is_file()):
            self.seen.pop(rel, None)
            return
        last = self.seen.get(rel)
        if last is not None and last.stat is None and stat is not None:
            self._absent[rel] = last.at
        self.seen[rel] = _Seen(stat, None if stat is None else shell_edit_window._read(target), at)

    def look(self) -> None:
        """Confirm each unchanged file, and give up waiting for the event of a change older than ``SETTLE_S``."""
        self._looked = time.time()
        for rel, seen in list(self.seen.items()):
            now = time.time()
            if shell_edit_window._stat(self.root / rel) == seen.stat:
                self.seen[rel] = seen._replace(at=now, moved=None)
            elif seen.moved is None:
                self.seen[rel] = seen._replace(moved=now)
            elif now - seen.moved > SETTLE_S:
                self._see(rel)

    def step(self, rel: str, kind: str) -> None:
        """Journal one completed change of `rel`."""
        def state() -> tuple:
            seen, looked = self.seen.get(rel), self._looked
            # invariant: the bytes compared now are the next change's before image, so none falls between two steps.
            self._see(rel)
            now = self.seen.get(rel)
            after = now.data if now is not None else None
            born = self._absent.pop(rel, None)
            if kind == "add":
                # invariant: a late event may follow a look that already read the new file, so others are asked about
                # from when it was last seen absent, or, on a path not seen before, from its last write.
                since = min(looked if seen is None else seen.at, born or looked)
                if seen is None and now is not None and now.stat is not None:
                    since = min(since, now.stat[0] / 1e9)
                return None if seen is None else seen.data, after, since, time.time() - since <= NARROW_S
            if seen is None or (seen.stat is not None and seen.data is None):
                return None, after, None, False
            return seen.data, after, seen.at, time.time() - seen.at <= NARROW_S

        _locked_credit(self.root, self.run_id, rel, state, kind == "delete", kind == "add")

    def note_command(self, line: str) -> None:
        """Log a codex shell command as a call that may write, so no other run's window claims its change."""
        if '"command_execution"' not in line:
            return
        try:
            event = json.loads(line)
            item = event["item"]
            who, call = f"codex {self.run_id}", str(item["id"])
            if event.get("type") == "item.started":
                self._command = call
                shell_edit_window.note_writer(
                    self.root, who, self.leg, call, self.run_id, command=_script_of(str(item["command"])), cwd=str(self.root),
                )
            elif event.get("type") == "item.completed":
                shell_edit_window.end_writer(self.root, who, self.leg, call)
        except Exception:  # noqa: BLE001 -- a recorder defect never reaches the leg
            return

    def close(self) -> None:
        """The leg has ended, so its last command has too."""
        if self._command:
            shell_edit_window.end_writer(self.root, f"codex {self.run_id}", self.leg, self._command)


def _script_of(command: str) -> str:
    """The script of a `<shell> -lc '<script>'` command; `command` itself for any other form."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    return argv[-1] if len(argv) == 3 and argv[1].lower() in ("-lc", "-c", "-command") else command
