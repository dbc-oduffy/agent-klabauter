"""Before and after images of one shell call: which files it changed and whether the change is its run's.

``open_window`` records what the candidate files hold before the call, ``close_window`` and ``settle_windows``
say what changed and decide credit. Neither journals anything; the caller appends ``Outcome.entries``.
Window records sit under the engine record dir, one file per call. Spawns no process and never raises.

A change is proven for a call when the after bytes equal the literal body the call was given, or when a
``files`` window is closed by that call's own ``close_window``; naming a file proves nothing. An unproven
change that an overlapping, writing window of another run may have made is credited to neither run, and one
that an edit or shell call of any other session or agent may have made (``note_writer``) is not credited.

Accepted limits: (a) an opaque write to a file the command does not name, outside the swept directories,
(b) a background command that writes after its agent has stopped, and (c) a writer that sends no hook call: a
person's editor, a session without these hooks, a background command after its agent's next call. (a) and (b)
stay unrecorded and landing names them; (c) cannot be told from the run's own write inside an open window, so
such a later write is credited to the run whose window sees it. (d) is at ``_ruled_out``.
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import struct
import time
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional

from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

DEFAULT_TIMEOUT_MS = 120_000
EXPIRY_SLACK_S = 30.0
#: the longest a window waits for its agent's next call, and a closed one kept so a later close can see the overlap.
BACKGROUND_TTL_S = 3600.0
CLOSED_TTL_S = 900.0
#: how long a writer log answers for its agent's past calls; a window older than that credits nothing.
WRITER_KEEP_S = 2 * BACKGROUND_TTL_S
WRITER_LOG_MAX = 64 * 1024
WRITER_PREFIX = "writer-"
STATS_SUFFIX = ".stats"
#: CPU seconds one tree sweep may take; open and close each run one.
SWEEP_BUDGET_S = 0.045
NAMED_BYTES_MAX = 4 * 1024 * 1024
_EXCLUDED_TOP = frozenset({"state", "archive", "docs", "scratch"})
_SKIPPED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".pytest_cache", ".venv"})
_TRANSPARENT = frozenset(
    "cat echo printf tee sed rm touch mkdir grep rg ls head tail wc cd pwd sort uniq true false test [ sleep".split()
)
_TRANSPARENT_GIT = frozenset({"status", "diff", "log", "show", "ls-files", "rev-parse"})
#: transparent programs that write or delete the paths they are given.
_NAMED_WRITERS = frozenset({"tee", "rm", "touch"})
_READERS = frozenset("cat echo printf grep rg ls head tail wc cd pwd true false test [ sleep".split())
_LITERAL_RE = re.compile(r"[A-Za-z0-9_.\-/\\:]*[A-Za-z0-9_\-]\.[A-Za-z0-9]{1,8}")
_RUN_RE = re.compile(r"[A-Za-z0-9_.\-/\\:]+")
_SCRIPT_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ps1", ".rb", ".pl")
_SEGMENT_RE = re.compile(r"&&|\|\||[;|\n]|(?<![<>&|])&(?![&>])")
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"$]*\"")
#: a shell word the command text does not spell out: a glob, a brace list or a variable.
_EXPANDS_RE = re.compile(r"[*?{$]")
_REDIRECT_EXPANDS_RE = re.compile(r">\s*[\"']?\$|>\s*[^\s;|&\"']*[*?{]")
#: a terminated heredoc; group 3 is the rest of its opening line, which the shell still runs.
_HEREDOC_RE = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(?:.*?\n)??[ \t]*\2[ \t]*$", re.S | re.M)


class Outcome(NamedTuple):
    """One changed path. ``entries`` are ``{kind, old, new, replace_all}`` for ``own_edit_journal.append``;
    empty for a deletion, a binary file, a change already journaled, or an uncredited one (``reason``).
    ``contender`` is the other run that may own an uncredited change and is owed a miss too, else "";
    ``contender_owed`` says its own windows will not report the path, so the caller writes that miss.
    ``beside`` names the runs whose overlapping opaque call was ruled out only because they do not declare the path."""

    path: str
    credited: bool
    before_sha: Optional[str]
    after_sha: Optional[str]
    entries: list
    reason: str
    contender_owed: bool = False
    contender: str = ""
    beside: tuple = ()


def _checkout_dir(root: Path) -> Optional[Path]:
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    base = engine_record_dir(root)
    if base is None:
        return None
    checkout = os.path.normcase(str(root.resolve()))
    return base / f"windows-{hashlib.sha256(checkout.encode('utf-8')).hexdigest()[:16]}"


def _record_name(agent_id: str, tool_use_id: str) -> str:
    return hashlib.sha256(f"{agent_id}\0{tool_use_id}".encode("utf-8")).hexdigest()[:24] + ".json"


def _common_dir(root: Path) -> Path:
    from coordinator_core.git.git_dir import resolve_git_common_dir

    return Path(resolve_git_common_dir(root))


def _sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _store(root: Path, data: bytes) -> str:
    from coordinator_core.git import git_objects

    return git_objects.write_object(_common_dir(root), b"blob", data)


def _load(root: Path, sha: str) -> Optional[bytes]:
    from coordinator_core.git import git_objects

    found = git_objects.read_object(_common_dir(root), sha)
    return found[1] if found else None


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _stat(path: Path) -> Optional[list]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _write_record(target: Path, record: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    atomic_write_bytes(target, json.dumps(record).encode("utf-8"))


def _write_stats(target: Path, stats: Optional[dict]) -> None:
    """Keep the sweep of the window `target` beside it, None to drop it: large, and read by its own settle only."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    beside = target.with_suffix(STATS_SUFFIX)
    if stats is not None:
        atomic_write_bytes(beside, json.dumps(stats).encode("utf-8"))
    else:
        beside.unlink(missing_ok=True)


def _read_stats(target: Path) -> Optional[dict]:
    try:
        return json.loads(target.with_suffix(STATS_SUFFIX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _records(folder: Path, now: float) -> Dict[str, dict]:
    """Every readable window record by file name; expired ones are deleted. A closed record is kept while a
    window opened before its close is still open."""
    found: Dict[str, dict] = {}
    expired: dict = {}
    oldest_open = float("inf")
    try:
        names = [n for n in os.listdir(folder) if n.endswith(".json")]
    except OSError:
        return found
    for name in names:
        try:
            record = json.loads((folder / name).read_text(encoding="utf-8"))
            closed, opened = record["closed"], record["opened"]
            gone = now > (closed + CLOSED_TTL_S if closed else record["expires"] + CLOSED_TTL_S)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        found[name] = record
        if gone:
            expired[name] = closed
        elif not closed:
            oldest_open = min(oldest_open, opened)
    for name, closed in expired.items():
        # invariant: a window still open when this one closed has yet to see it as a contender.
        if closed and closed >= oldest_open:
            continue
        del found[name]
        try:
            (folder / name).unlink()
            (folder / name).with_suffix(STATS_SUFFIX).unlink(missing_ok=True)
        except OSError:
            pass
    return found


def _writer_log(folder: Path, session_id: str, agent_id: str) -> Path:
    who = hashlib.sha256(f"{session_id}\0{agent_id}".encode("utf-8")).hexdigest()[:24]
    return folder / f"{WRITER_PREFIX}{who}.jsonl"


def note_writer(
    root: Path, session_id: str, agent_id: str, tool_use_id: str, run_id: str = "",
    paths: Optional[list] = None, command: str = "", cwd: str = "", timeout_ms: Optional[int] = None,
) -> None:
    """Log that a call of this agent may write: `paths`, or what `command` names (anything, when opaque). The
    span ends at ``end_writer``, at the agent's next noted call, or at the call's timeout. `run_id` is the run
    the write is journaled to, "" for none. A command that only reads is not logged. Never raises."""
    try:
        if paths is None and _reads_only(command):
            return
        folder = _checkout_dir(Path(root))
        if folder is None:
            return
        folder.mkdir(parents=True, exist_ok=True)
        now, opaque = time.time(), paths is None and _opaque(command)
        line = {
            "open": tool_use_id, "at": now, "run": run_id, "opaque": opaque,
            "who": f"session {session_id[:8]}" + (f" agent {agent_id}" if agent_id else ""),
            "until": now + (timeout_ms / 1000.0 + EXPIRY_SLACK_S if timeout_ms else BACKGROUND_TTL_S),
            "paths": sorted(paths if paths is not None else _named(Path(root), command, cwd)),
        }
        log = _writer_log(folder, session_id, agent_id)
        stat = _stat(log)
        if stat is not None and stat[1] > WRITER_LOG_MAX:
            _trim_log(log, now)
        _append(log, line)
    except Exception:  # noqa: BLE001 -- a recorder defect never reaches the call
        return


def end_writer(root: Path, session_id: str, agent_id: str, tool_use_id: str) -> None:
    """End the span of one noted call. Never raises."""
    try:
        folder = _checkout_dir(Path(root))
        log = None if folder is None else _writer_log(folder, session_id, agent_id)
        if log is not None and log.is_file():
            _append(log, {"close": tool_use_id, "at": time.time()})
    except Exception:  # noqa: BLE001
        return


def _append(log: Path, line: dict) -> None:
    from coordinator_core.atomic_append import append_line

    append_line(log, (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))


def _log_lines(log: Path, strict: bool = False) -> list:
    out = []
    for raw in (log.read_bytes() if strict else _read(log) or b"").splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            if strict:
                raise
            continue
        if isinstance(line, dict) and isinstance(line.get("at"), (int, float)):
            out.append(line)
    return out


def _trim_log(log: Path, now: float) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    kept = [line for line in _log_lines(log) if line["at"] > now - WRITER_KEEP_S]
    atomic_write_bytes(log, "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in kept).encode("utf-8"))


def _writer_spans(folder: Path, now: float, strict: bool = False) -> list:
    """`[{"who", "run", "opened", "ended", "opaque", "paths"}]` of every agent's noted calls; a log no call has
    touched for ``WRITER_KEEP_S`` is deleted. `strict` raises on a log that cannot be read whole."""
    spans: list = []
    try:
        names = [n for n in os.listdir(folder) if n.startswith(WRITER_PREFIX)]
    except OSError:
        return spans
    for name in names:
        stat = _stat(folder / name)
        if stat is not None and stat[0] / 1e9 < now - WRITER_KEEP_S:
            try:
                (folder / name).unlink()
            except OSError:
                pass
            continue
        last: Optional[dict] = None
        for line in _log_lines(folder / name, strict):
            if "close" in line:
                if last is not None and last["call"] == line["close"]:
                    last["ended"] = min(last["ended"], line["at"])
                continue
            if last is not None:
                last["ended"] = min(last["ended"], line["at"])
            last = {
                "call": line.get("open"), "who": line.get("who"), "run": line.get("run") or "", "opened": line["at"],
                "ended": line.get("until", line["at"]), "opaque": bool(line.get("opaque")),
                "paths": line.get("paths") or [],
            }
            spans.append(last)
    return spans


def _scope_covers(entry: str, rel: str) -> bool:
    """Whether a manifest entry (a file, a folder or a glob) takes in `rel`."""
    if rel == entry or rel.startswith(entry + "/"):
        return True
    if not any(c in entry for c in "*?["):
        return False
    from coordinator_core.ops.dispatch_emit.row_build_gate import glob_regex

    return bool(glob_regex(entry).match(rel)) or fnmatch.fnmatchcase(rel, entry)


def _ruled_out(root: Path, run_id: str, rel: str, record: dict, plans: dict) -> bool:
    """Whether an opaque call that does not name `rel` is ruled out as its writer: it belongs to a run whose
    manifest does not declare the path, and the window's own run declares the path or its command may write it by
    name. A call of no run (`run_id` is "") has no manifest to rule it out, so it always counts.

    Accepted limit (d): such a run that did write the path, neither declared nor named, has its lines credited to the
    window's run. The landing reply names it (``hand_edit_record.overlap_notes``)."""
    def declares(run: str) -> Optional[bool]:
        if run not in plans:
            plans[run] = _manifest_scope(root, run)
        return None if plans[run] is None else any(_scope_covers(w, rel) for w in plans[run])

    # invariant: were neither run tied to the path, each would rule the other out and both would be credited.
    if not run_id or declares(run_id) is not False:
        return False
    return rel in record.get("targets", ()) or declares(record["run"]) is True


def _other_writer(
    root: Path, rel: str, record: dict, spans: list, now: float, named_only: bool, plans: dict, beside: set,
) -> str:
    """Why a noted call of another session or agent may own the change of `rel` inside the window; "" when none
    can. `named_only` asks only for a call that names the path."""
    if now - record["since"] > WRITER_KEEP_S:
        return "window older than the kept writer logs"
    for span in spans:
        if span["run"] == record["run"] or span["ended"] < record["since"] or span["opened"] > now:
            continue
        if rel not in span["paths"] and span["opaque"] and not named_only and _ruled_out(
            root, span["run"], rel, record, plans,
        ):
            beside.add(span["run"])
            continue
        if rel in span["paths"] or (span["opaque"] and not named_only):
            return f"overlapping {'shell command' if span['opaque'] else 'write'} of {span['who']}"
    return ""


def _rel(root: Path, token: str, cwd: str) -> Optional[str]:
    candidate = Path(token)
    if not candidate.is_absolute():
        candidate = Path(cwd or root) / candidate
    try:
        rel = candidate.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    return None if rel == "." or ".git" in rel.lower().split("/") else rel


def _listed(folder: str, listings: dict) -> Optional[frozenset]:
    """The case-folded entry names of `folder`, listed once per call; none for a missing one, None when it cannot be listed."""
    if folder not in listings:
        try:
            listings[folder] = frozenset(name.casefold() for name in os.listdir(folder))
        except (FileNotFoundError, NotADirectoryError):
            listings[folder] = frozenset()
        except OSError:
            listings[folder] = None
    return listings[folder]


def _tokens(text: str) -> set:
    """Every ``_LITERAL_RE`` match; the pattern only runs over the words that hold a dot."""
    return {token for run in set(_RUN_RE.findall(text)) if "." in run for token in _LITERAL_RE.findall(run)}


def _may_name(base: str, token: str, listings: dict) -> bool:
    """False when ``_literals`` is sure to drop `token`, read from directory listings: a script names a
    thousand dotted words, and in the busy server a stat for each took the hook's whole time limit."""
    if ".." in token or "\\" in token or ":" in token or token.startswith("/"):
        return True
    top, slash, _rest = token.partition("/")
    names = _listed(base, listings)
    if names is None:
        return True
    # trap: Windows opens `sub./x` as `sub/x`, and a case-blind disk is not only a Windows matter.
    if top != "." and not top.endswith(".") and top.casefold() not in names:
        return False
    if not slash:
        return True
    parent = os.path.dirname(os.path.join(base, token))
    key = (parent,)
    if key not in listings:
        listings[key] = os.path.isdir(parent)
    return listings[key]


def _literals(root: Path, text: str, cwd: str) -> set:
    found = set()
    base, listings = str(cwd or root), {}
    for token in _tokens(text):
        rel = _rel(root, token, cwd) if _may_name(base, token, listings) else None
        if rel is None:
            continue
        target = root / rel
        # a path not there yet counts when the command spells its directory: the call may create it.
        if target.is_file() or ("/" in token and not target.exists() and target.parent.is_dir()):
            found.add(rel)
    return found


def _named(root: Path, command: str, cwd: str) -> set:
    """Repo paths the command names: write targets, in-place edits, literal files, and those a script it runs names."""
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.write_guards.record_run_own_edit import inplace_edit_paths

    targets = [w.abs_path for w in shell_writes(command, cwd or str(root), str(root))] + inplace_edit_paths(command)
    named = {r for r in (_rel(root, t, cwd) for t in targets) if r is not None and not (root / r).is_dir()}
    literal = _literals(root, command, cwd)
    named |= literal
    for rel in literal:
        if rel.endswith(_SCRIPT_SUFFIXES):
            data = _read(root / rel)
            if data is not None and len(data) <= NAMED_BYTES_MAX:
                named |= _literals(root, data.decode("utf-8", "replace"), str(root))
    return named


def _write_named(root: Path, command: str, cwd: str) -> set:
    """The paths of ``_named`` the command may write: its write targets, and what a program that is no reader is
    given, a script it runs included. A path only printed or searched (``cat``, ``grep``) is not one."""
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.write_guards.record_run_own_edit import inplace_edit_paths

    targets = [w.abs_path for w in shell_writes(command, cwd or str(root), str(root))] + inplace_edit_paths(command)
    found = {r for r in (_rel(root, t, cwd) for t in targets) if r is not None and not (root / r).is_dir()}

    def writes(segment: str) -> bool:
        return _opaque(segment.replace("$(", "").replace("`", ""), _TRANSPARENT - _NAMED_WRITERS)

    for match in _HEREDOC_RE.finditer(command):
        opening = _SEGMENT_RE.split(command[command.rfind("\n", 0, match.start()) + 1:match.start()])[-1]
        if writes(opening):
            found |= _named(root, match.group(0), cwd)
    for segment in _SEGMENT_RE.split(_HEREDOC_RE.sub(r"\3", command)):
        if segment.strip() and writes(segment):
            found |= _named(root, segment, cwd)
    return found


def _literal_bodies(root: Path, command: str, cwd: str) -> dict:
    """``{path: blob id}`` of each file `command` overwrites with literal heredoc text."""
    from coordinator_core.bash_guards._shell_write_projection import shell_writes

    found = {}
    for write in shell_writes(command, cwd or str(root), str(root)):
        rel = None if write.body is None or write.append else _rel(root, write.abs_path, cwd)
        if rel is not None:
            found[rel] = _sha(write.body.encode("utf-8"))
    return found


def _opaque(command: str, programs: frozenset = _TRANSPARENT) -> bool:
    """True when some segment may write files the command text does not name."""
    head = _HEREDOC_RE.sub(r"\3", command)
    if "$(" in head or "`" in head or _REDIRECT_EXPANDS_RE.search(head):
        return True
    for segment in _SEGMENT_RE.split(head):
        words = [w for w in segment.split() if not re.match(r"^[A-Za-z_]\w*=", w)]
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1]
        if program == "git" and len(words) > 1 and words[1] in _TRANSPARENT_GIT:
            continue
        if program not in programs:
            return True
        if program not in _READERS and _EXPANDS_RE.search(_QUOTED_RE.sub("", " ".join(words[1:]))):
            return True
    return False


def _reads_only(command: str) -> bool:
    """True when the command cannot write a repo file: only readers, no redirect."""
    return ">" not in command and not _opaque(command, _READERS)


def _manifest_writes(root: Path, run_id: str) -> set:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rows = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))["rows"]
        return {w.replace("\\", "/") for row in rows for w in row.get("writes") or () if isinstance(w, str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def _manifest_scope(root: Path, run_id: str) -> Optional[set]:
    """Every file and folder the run's manifest declares; None when it cannot be read."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rows = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))["rows"]
        given = {w for row in rows for key in ("writes", "writes_under") for w in row.get(key) or ()}
        return {re.sub(r"^(\./)+", "", w.replace("\\", "/")).rstrip("/") for w in given} - {""}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _scan(root: Path, rel_dir: str, stats: dict) -> list:
    """Add the files directly in `rel_dir` to `stats`; return its subdirectories."""
    subdirs = []
    prefix = f"{rel_dir}/" if rel_dir else ""
    try:
        with os.scandir(root / rel_dir if rel_dir else root) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _SKIPPED_DIRS:
                        subdirs.append(prefix + entry.name)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    stats[prefix + entry.name] = [st.st_mtime_ns, st.st_size]
    except OSError:
        pass
    return subdirs


def _sweep(root: Path, first: list, budget: Optional[float]) -> tuple:
    """`(stats, dirs)`: the `first` directories always, then code directories until `budget` seconds of this
    thread's CPU time."""
    deadline = None if budget is None else time.thread_time() + budget
    stats: dict = {}
    dirs = list(dict.fromkeys(first))
    for rel_dir in dirs:
        _scan(root, rel_dir, stats)
    seen = set(dirs)
    top: dict = {}
    queue = [""]
    while queue and (deadline is None or time.thread_time() < deadline):
        rel_dir = queue.pop(0)
        subdirs = _scan(root, rel_dir, top if rel_dir in seen else stats)
        if rel_dir not in seen:
            seen.add(rel_dir)
            dirs.append(rel_dir)
        if not rel_dir:
            # dot directories last: the budget goes to source trees first.
            subdirs = sorted((d for d in subdirs if d not in _EXCLUDED_TOP), key=lambda d: (d.startswith("."), d))
        queue.extend(subdirs)
    return stats, dirs


def _rescan(root: Path, dirs: list) -> dict:
    stats: dict = {}
    for rel_dir in dirs:
        _scan(root, rel_dir, stats)
    return stats


def _journal_size(root: Path, run_id: str) -> int:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    stat = _stat(own_edit_journal.journal_path(record_dir(root, run_id)))
    return stat[1] if stat else 0


def open_window(
    root: Path, run_id: str, agent_id: str, tool_use_id: str, command: str, cwd: str,
    timeout_ms: Optional[int] = None, files: Optional[list] = None,
) -> None:
    """Record the before image of the files `command` may change. `timeout_ms` is the call's own timeout.
    `files` stands for a call that is no shell command and writes exactly those paths: no sweep, no manifest,
    and its first settle ends the window."""
    try:
        root = Path(root)
        folder = _checkout_dir(root)
        if folder is None:
            return
        folder.mkdir(parents=True, exist_ok=True)
        now = time.time()
        _records(folder, now)
        named = set(files) if files else _named(root, command, cwd)
        declared = set() if files else _manifest_writes(root, run_id)
        images = {}
        for rel in sorted(named | declared):
            stat = _stat(root / rel)
            if stat is None:
                images[rel] = {"sha": None}
            elif stat[1] <= NAMED_BYTES_MAX:
                data = _read(root / rel)
                if data is not None:
                    images[rel] = {"sha": _store(root, data), "stat": stat}
        opaque = _opaque(command)
        stats, dirs = {}, []
        if opaque:
            parents = [p.rpartition("/")[0] for p in sorted(named | declared)]
            stats, dirs = _sweep(root, [d for d in parents if (root / d).is_dir()], SWEEP_BUDGET_S)
        target = folder / _record_name(agent_id, tool_use_id)
        record = {
            "run": run_id, "agent": agent_id, "call": tool_use_id, "opened": now, "since": now,
            "expires": now + (timeout_ms or DEFAULT_TIMEOUT_MS) / 1000.0 + EXPIRY_SLACK_S,
            "closed": None, "opaque": opaque, "reads_only": not files and _reads_only(command), "once": bool(files),
            "named": sorted(named), "images": images,
            "targets": sorted(named if files else _write_named(root, command, cwd)),
            "bodies": {} if files else _literal_bodies(root, command, cwd),
            "dirs": dirs, "changed": [], "journal_at": _journal_size(root, run_id),
        }
        _write_stats(target, stats if dirs else None)
        try:
            _write_record(target, record)
        except Exception:
            _write_stats(target, None)
            raise
    except Exception:  # noqa: BLE001 -- no window: the change stays unrecorded and landing withholds it
        return


def _index_blobs(root: Path, rels: list) -> dict:
    """`{path: (mtime_ns, size, sha)}` from the index for `rels` only, without parsing the whole index."""
    found: dict = {}
    if not rels:
        return found
    raw = _read(_common_dir(root) / "index")
    if raw is None or raw[:4] != b"DIRC" or struct.unpack(">I", raw[4:8])[0] not in (2, 3):
        return found
    for rel in rels:
        name = rel.encode("utf-8")
        at = raw.find(name + b"\0")
        while at >= 0:
            for header in (62, 64):
                start = at - header
                if start >= 12 and struct.unpack(">H", raw[start + 60:start + 62])[0] & 0x0FFF == min(len(name), 0x0FFF):
                    sec, nsec = struct.unpack(">II", raw[start + 8:start + 16])
                    size = struct.unpack(">I", raw[start + 36:start + 40])[0]
                    found[rel] = (sec * 1_000_000_000 + nsec, size, raw[start + 40:start + 60].hex())
                    break
            if rel in found:
                break
            at = raw.find(name + b"\0", at + 1)
    return found


def _clean_before(root: Path, stat: list, entry: Optional[tuple]) -> Optional[bytes]:
    """The bytes a swept file held, when its stat at open matches the index (so it was clean); else None."""
    if entry is None:
        return None
    mtime_ns, size, sha = entry
    # invariant: an index written without nanoseconds compares on whole seconds.
    same_time = mtime_ns == stat[0] if mtime_ns % 1_000_000_000 else mtime_ns // 1_000_000_000 == stat[0] // 1_000_000_000
    if not same_time or size != stat[1] & 0xFFFFFFFF:
        return None
    data = _load(root, sha)
    if data is None:
        return None
    if len(data) != size:
        data = data.replace(b"\n", b"\r\n")
    return data if len(data) == size else None


def _covers(record: dict, rel: str) -> bool:
    return rel in record["images"] or rel.rpartition("/")[0] in record["dirs"]


def _may_have_written(rel: str, other: dict) -> bool:
    """Whether the window `other` may be the writer of an unproven change of `rel`."""
    if not other["closed"]:
        # invariant: a window still running may write any file it names, or any at all when opaque.
        return other["opaque"] or rel in other["named"]
    # invariant: a closed window that covered the file and saw no change did not write it.
    return rel in other["changed"] or (not _covers(other, rel) and (other["opaque"] or rel in other["named"]))


def _reports(rel: str, after_sha: Optional[str], other: dict) -> bool:
    """Whether the window `other` has logged, or will log, its own row for these bytes of `rel`."""
    held = rel in other["images"] and other["images"][rel]["sha"] == after_sha
    if other["closed"]:
        return held and rel in other["changed"]
    return not held and _covers(other, rel)


def _contender(
    root: Path, rel: str, after: Optional[bytes], record: dict, others: list, now: float, plans: dict, beside: set,
) -> tuple:
    """`(reason, run, owed)`: why another writer may own the change of `rel` inside the window, the run that is
    owed a miss with it, and whether that run's windows will not report it; `("", "", False)` when nothing does."""
    from coordinator_core.ops.dispatch_emit import run_token

    since, run_id = record["since"], record["run"]
    after_sha = None if after is None else _sha(after)
    proven = after_sha is not None and (
        record.get("proven") or record.get("bodies", {}).get(rel) == after_sha
    )
    for peer in sorted({r["run_id"] for r in run_token.live_records(root)} | {o["run"] for o in others}):
        if peer != run_id and any(
            e["path"] == rel and e["at"] is not None and e["at"] >= since
            for e in run_write_prints.print_log(root, peer)
        ):
            return f"written by run {peer}", "", False
    overlapping = [
        o for o in others
        if o["run"] != run_id and not o.get("reads_only")
        and (o["closed"] or min(now, o["expires"])) >= since and o["opened"] <= now
    ]
    for other in overlapping:
        if after_sha is not None and other.get("bodies", {}).get(rel) == after_sha:
            return f"same literal text given to run {other['run']}", "", False
    if proven:
        return "", "", False
    for other in overlapping:
        if _may_have_written(rel, other):
            peer = other["run"]
            if rel not in other["named"] and _ruled_out(root, peer, rel, record, plans):
                beside.add(peer)
                continue
            owed = not any(_reports(rel, after_sha, o) for o in overlapping if o["run"] == peer)
            return f"overlapping window of run {peer}", peer, owed
    return "", "", False


def foreign_write(
    root: Path, run_id: str, rel: str, since: float, named_only: bool, beside: Optional[set] = None,
) -> str:
    """Why a writer outside `run_id`'s own attempts may have changed `rel` since `since`; "" when the records rule
    it out. `named_only` leaves out calls that do not name the path. `beside` (out-param) receives each run whose
    opaque call was ruled out only because it does not declare the path while `run_id` does. invariant: writer records
    that are missing, unreadable or already removed count as such a writer."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import own_lineage

    try:
        now, folder, plans = time.time(), _checkout_dir(root), {}
        if folder is None:
            return "no writer records"
        beside = set() if beside is None else beside
        if now - since > CLOSED_TTL_S:
            return "its last known state is older than the kept shell windows"
        spans = [s for s in _writer_spans(folder, now, strict=True) if s["ended"] >= since and s["opened"] <= now]
        windows = []
        for name in sorted(os.listdir(folder)):
            if name.endswith(".json"):
                try:
                    windows.append(json.loads((folder / name).read_text(encoding="utf-8")))
                except FileNotFoundError:
                    continue  # settled and removed since the listing
        windows = [
            w for w in windows
            if not w.get("reads_only") and (w["closed"] or min(now, w["expires"])) >= since and w["opened"] <= now
        ]
        live = {r["run_id"] for r in run_token.live_records(root)}
        runs = {r for r in (*live, *(s["run"] for s in spans), *(w["run"] for w in windows)) if r and r != run_id}
        own = {run_id, *own_lineage(root, run_id, dict.fromkeys(runs, True))}
        for peer in sorted(live - own):
            log = run_write_prints._log_path(root, peer)
            lines = run_write_prints._parse_log(log.read_bytes()) if log.exists() else []
            if any(e["path"] == rel and (e["at"] is None or e["at"] >= since) for e in lines):
                return f"written by run {peer}"
        asked = {"run": run_id, "since": since}
        reason = _other_writer(root, rel, asked, [s for s in spans if s["run"] not in own], now, named_only, plans, beside)
        if reason:
            return reason
        for window in windows:
            if window["run"] in own:
                continue
            named = rel in window.get("targets", ())
            if not (named or not named_only) or not _may_have_written(rel, window):
                continue
            if not named and _ruled_out(root, window["run"], rel, asked, plans):
                beside.add(window["run"])
                continue
            return f"overlapping window of run {window['run']}"
        return ""
    except Exception as exc:  # noqa: BLE001 -- unknown is answered as a foreign write
        return f"writer records unreadable ({type(exc).__name__})"


def run_image(root: Path, run_id: str, rel: str) -> tuple:
    """`(image, tracked)`: the LF text the run's journal of `rel` replays to over HEAD, or over the bytes its stage
    adopted; None when it does not replay or there is neither. `tracked` is whether HEAD holds the path."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    head = HeadView(root, [rel])
    tracked = head.entry(rel) is not None
    entries, spec = _journal_entries(root, run_id, rel), hand_edit_record.adopted_blobs(root, run_id).get(rel)
    if spec is None:
        base = head.head_bytes(rel) if tracked else None
        if tracked and base is None:
            return None, tracked
    else:
        base = _load(root, spec["blob"]) if spec.get("blob") else None
        entries = entries[spec["entries"] if isinstance(spec.get("entries"), int) else 0:]
        writes = [i for i, e in enumerate(entries) if e.get("kind") == own_edit_journal.KIND_WRITE]
        entries = entries[writes[-1]:] if writes else entries
    if base is None and not entries:
        return None, tracked
    image = own_edit_journal.replay(base, entries)
    try:
        return (None if image is None else image.decode("utf-8")), tracked
    except UnicodeDecodeError:
        return None, tracked


def step_entries(image: str, before: str, after: str) -> Optional[list]:
    """The `edit` entries that add the change `before` -> `after` to a journal replaying to `image`; None when they
    do not apply there. A change the journal already holds (a second leg saw the same one) is not added again."""
    if image == after:
        return []
    entries = _edits(before, after) if before != after else []
    if image == before:
        return entries if before else None
    kept = []
    for entry in entries:
        old, new = entry["old"], entry["new"]
        if new and new in image and (old not in image or old in new):
            continue
        if not old or image.count(old) != 1:
            return None
        image = image.replace(old, new, 1)
        kept.append(entry)
    return kept


def whole_write_entries(root: Path, run_id: str, rel: str, new: str) -> Optional[list]:
    """What a Write of `new` over the present file changes, as `edit` entries: at the run's first write of a path
    whose file differs from HEAD, and at a later one when the file holds the last state the run recorded. None
    otherwise, so the caller journals the `write` itself, which replays only as the first entry of a path HEAD holds.

    invariant: a first write over a changed file is never journaled whole; the text would claim every line another
    writer left there. Edits that do not apply to HEAD make the landing refuse the path."""
    try:
        if not _journal_entries(root, run_id, rel):
            return _first_write_entries(root, run_id, rel, new)
        image, tracked = run_image(root, run_id, rel)
        data = _read(root / rel)
        if image is None or not tracked or data is None:
            return None
        before = _lf(data.decode("utf-8"))
        prints = [e for e in run_write_prints.print_log(root, run_id) if e["path"] == rel and not e["dropped"]]
        if image != before and not (prints and prints[-1]["sha"] == _sha(data)):
            return None
        return step_entries(image, before, _lf(new))
    except Exception:  # noqa: BLE001 -- the caller journals the plain write
        return None


def _first_write_entries(root: Path, run_id: str, rel: str, new: str) -> Optional[list]:
    """None when the file is absent, as HEAD holds it, or one HEAD lacks that is this run's own (`_own_new_file`). Text
    that is not UTF-8 gives one edit whose old text matches nothing in HEAD."""
    from coordinator_core.authoring_leaks import HeadView

    data, head = _read(root / rel), HeadView(root, [rel])
    if data is None:
        return None
    tracked = head.entry(rel) is not None
    if not tracked and _own_new_file(root, run_id, rel, data):
        return None
    base = head.head_bytes(rel) if tracked else None
    if base is not None and data.replace(b"\r\n", b"\n") == base.replace(b"\r\n", b"\n"):
        return None
    try:
        return _edits(_lf(data.decode("utf-8")), _lf(new))
    except UnicodeDecodeError:
        return [_entry("edit", data.decode("utf-8", "replace"), _lf(new))]


def _own_new_file(root: Path, run_id: str, rel: str, data: bytes) -> bool:
    """Whether a file HEAD lacks is this run's work so far: its chain recorded these bytes, or the stage saw no file
    there and no other run's journal or write print names the path. Without a stage record it is taken as there before."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate, stage_dirt_snapshot, write_baseline
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    home = record_dir(root, run_id)
    baseline = own_hunk_candidate._json_doc(home / "manifest.json").get("write_baseline")
    if not isinstance(baseline, dict) or rel not in baseline:
        return False
    if baseline[rel] is not None:
        sha = write_baseline.blob_sha(data)
        return baseline[rel] == sha and rel in write_baseline.chain_recorded(root, home, {rel: sha})
    staged_ns = stage_dirt_snapshot.read_snapshot(home)
    if staged_ns is None:
        return False
    named = _runs_naming_since(root, rel, staged_ns)
    return not named or not (named - own_hunk_candidate._lineage_ids(root, run_id))


def _runs_naming_since(root: Path, rel: str, since_ns: int) -> set:
    """The runs whose journal or write prints name `rel` and were written at or after `since_ns`."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    def newer(path: str) -> bool:
        try:
            return os.stat(path).st_mtime_ns >= since_ns
        except OSError:
            return False

    found, base = set(), str(root / RECORD_DIR_ROOT)
    for name in os.listdir(base):  # plain strings: thousands of record dirs
        home = f"{base}/{name}/"
        if (newer(home + own_edit_journal.JOURNAL_FILE) and rel in own_edit_journal.entries(Path(home))) or (
            newer(home + run_write_prints.PRINTS_FILE) and rel in own_hunk_candidate.printed_blobs(Path(home))
        ):
            found.add(name)
    return found


def _journaled_since(root: Path, record: dict, rel: str) -> list:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    raw = _read(own_edit_journal.journal_path(record_dir(root, record["run"])))
    found = []
    for line in (raw or b"")[record["journal_at"]:].split(b"\n"):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("path") == rel:
            found.append(item)
    return found


def _journal_entries(root: Path, run_id: str, rel: str) -> list:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return own_edit_journal.entries(record_dir(root, run_id)).get(rel, [])


def _journal_image(root: Path, sha: str, entries: list) -> Optional[str]:
    """What the journal of a path the index holds as `sha` replays to; None when it does not replay."""
    image = own_edit_journal.replay(_load(root, sha), entries)
    try:
        return None if image is None else image.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _absorb(image: Optional[str], entries: list) -> Optional[str]:
    """`image` with each already-journaled entry it does not yet hold applied."""
    for entry in entries:
        old, new = _lf(entry.get("old", "")), _lf(entry.get("new", ""))
        if entry.get("kind") == own_edit_journal.KIND_WRITE:
            image = new
        elif image is not None and old and old in image and not (old in new and new in image):
            image = image.replace(old, new) if entry.get("replace_all") else image.replace(old, new, 1)
    return image


def _entry(kind: str, old: str, new: str) -> dict:
    return {"kind": kind, "old": old, "new": new, "replace_all": False}


def _edits(before: str, after: str) -> list:
    """`edit` entries turning `before` into `after`, each old text unique where it applies; one whole-text
    edit when that cannot be built."""
    old_lines, new_lines = before.splitlines(True), after.splitlines(True)
    shorter = min(len(old_lines), len(new_lines))
    head = next((i for i in range(shorter) if old_lines[i] != new_lines[i]), shorter)
    tail = next((i for i in range(shorter - head) if old_lines[-1 - i] != new_lines[-1 - i]), shorter - head)
    changed = difflib.SequenceMatcher(
        None, old_lines[head:len(old_lines) - tail], new_lines[head:len(new_lines) - tail],
    )
    hunks: list = []
    for tag, a0, a1, b0, b1 in changed.get_opcodes():
        if tag == "equal":
            continue
        a0, a1, b0, b1 = a0 + head, a1 + head, b0 + head, b1 + head
        pad = 1
        while True:
            lo, hi = max(0, a0 - pad), min(len(old_lines), a1 + pad)
            if before.count("".join(old_lines[lo:hi])) == 1 or (lo == 0 and hi == len(old_lines)):
                break
            pad += 1
        hunk = [lo, hi, b0 - (a0 - lo), b1 + (hi - a1)]
        if hunks and lo <= hunks[-1][1]:
            hunks[-1][1], hunks[-1][3] = hi, hunk[3]
        else:
            hunks.append(hunk)
    entries = [_entry("edit", "".join(old_lines[a:b]), "".join(new_lines[c:d])) for a, b, c, d in hunks]
    if own_edit_journal.replay(before.encode("utf-8"), entries) != after.encode("utf-8"):
        return [_entry("edit", before, after)]
    return entries


def _judge(root: Path, rel: str, before: Optional[bytes], after: Optional[bytes], record: dict) -> Outcome:
    """The credited outcome of one change: the entries still owed to the journal."""
    before_sha = None if before is None else _sha(before)
    after_sha = None if after is None else _store(root, after)
    if after is None:
        return Outcome(rel, True, before_sha, None, [], "deleted")
    try:
        new = _lf(after.decode("utf-8"))
        old = None if before is None else _lf(before.decode("utf-8"))
    except UnicodeDecodeError:
        return Outcome(rel, True, before_sha, after_sha, [], "binary")
    old = _absorb(old, _journaled_since(root, record, rel))
    if old is None:
        # invariant: a `write` after other entries replays only for a path HEAD does not hold.
        entries = _journal_entries(root, record["run"], rel)
        tracked = _index_blobs(root, [rel]).get(rel) if entries else None
        if tracked is not None:
            old = _journal_image(root, tracked[2], entries)
            if not old:
                return Outcome(rel, False, before_sha, after_sha, [], "recreated, no before image")
    if old == new:
        entries, reason = [], "already journaled"
    elif old is None:
        entries, reason = [_entry("write", "", new)], "new file"
    elif not old:
        if _journal_entries(root, record["run"], rel):
            return Outcome(rel, False, before_sha, after_sha, [], "empty before image")
        entries, reason = [_entry("write", "", new)], "was empty"
    else:
        entries, reason = _edits(old, new), "changed"
    return Outcome(rel, True, before_sha, after_sha, entries, reason)


def _all_journaled(root: Path, rel: str, before: Optional[bytes], after: Optional[bytes], record: dict) -> bool:
    """True when the run's own edit calls inside the window explain the whole change."""
    try:
        old = None if before is None else _lf(before.decode("utf-8"))
        return after is not None and _absorb(old, _journaled_since(root, record, rel)) == _lf(after.decode("utf-8"))
    except UnicodeDecodeError:
        return False


def _settle(root: Path, folder: Path, name: str, records: dict, final: bool) -> List[Outcome]:
    from coordinator_core.git.ignore_match import IgnoreMatcher

    record = records[name]
    final = final or record.get("once", False)
    now = time.time()
    others = [r for n, r in records.items() if n != name]
    spans: Optional[list] = None
    ignore: Optional[IgnoreMatcher] = None
    plans: dict = {}
    images, held = record["images"], _read_stats(folder / name) if record["dirs"] else None
    # invariant: with the sweep lost no file has a before state, so none may read as new.
    stats, current = (held, _rescan(root, record["dirs"])) if held is not None else ({}, {})
    changed = []
    for rel, image in images.items():
        stat = _stat(root / rel)
        if stat != image.get("stat"):
            changed.append(rel)
    swept = [r for r, s in current.items() if r not in images and stats.get(r) != s]
    swept += [r for r in stats if r not in images and r not in current]
    index = _index_blobs(root, sorted(swept))
    outcomes: List[Outcome] = []
    # invariant: a reader changes nothing, so no change is ever its own and it claims no file against a peer.
    for rel in [] if record.get("reads_only") else sorted(changed) + sorted(swept):
        after = _read(root / rel)
        unknown = False
        if rel in images:
            sha = images[rel]["sha"]
            before = None if sha is None else _load(root, sha)
            unknown = sha is not None and before is None
        elif rel in stats:
            before = _clean_before(root, stats[rel], index.get(rel))
            unknown = before is None
        else:
            # `index` answers "tracked" for this path; a whole-index parse is over the hook budget.
            if rel not in index:
                ignore = ignore or IgnoreMatcher(root)
                if ignore.ignored(rel, False) is True:
                    continue
            before = None
            unknown = rel in index
        if not unknown and before == after:
            continue
        beside: set = set()
        reason, peer, owed = _contender(root, rel, after, record, others, now, plans, beside)
        if not reason and (after is None or record.get("bodies", {}).get(rel) != _sha(after)):
            spans = _writer_spans(folder, now) if spans is None else spans
            reason = _other_writer(root, rel, record, spans, now, bool(record.get("proven")), plans, beside)
            if reason and not unknown and _all_journaled(root, rel, before, after, record):
                reason = ""
        reason = reason or ("before image unknown" if unknown else "")
        if reason:
            after_sha = None if after is None else _store(root, after)
            before_sha = None if before is None else _sha(before)
            outcomes.append(Outcome(rel, False, before_sha, after_sha, [], reason, owed, peer))
        else:
            outcomes.append(_judge(root, rel, before, after, record)._replace(beside=tuple(sorted(beside))))
    for outcome in outcomes:
        images[outcome.path] = {"sha": outcome.after_sha, "stat": _stat(root / outcome.path)}
        record["changed"] = sorted({*record["changed"], outcome.path})
    record["since"] = now
    record["journal_at"] = _journal_size(root, record["run"])
    if final:
        record["closed"] = now
    else:
        record["expires"] = max(record["expires"], now + EXPIRY_SLACK_S)
    if record["dirs"] and held is not None:
        _write_stats(folder / name, None if final else current)
    _write_record(folder / name, record)
    return outcomes


def close_window(
    root: Path, run_id: str, agent_id: str, tool_use_id: str, still_running: bool = False
) -> List[Outcome]:
    """What the call changed. `still_running` (a background or timed-out call) leaves the window open."""
    try:
        root = Path(root)
        folder = _checkout_dir(root)
        if folder is None:
            return []
        records = _records(folder, time.time())
        name = _record_name(agent_id, tool_use_id)
        record = records.get(name)
        if record is None or record["run"] != run_id or record["closed"]:
            return []
        if record.get("once"):
            record["proven"] = True
        if still_running:
            record["expires"] = time.time() + BACKGROUND_TTL_S
        return _settle(root, folder, name, records, final=not still_running)
    except Exception:  # noqa: BLE001 -- an unsettled change stays unrecorded
        return []


def settle_windows(
    root: Path, run_id: str, agent_id: str, final: bool = False, exclude_call: Optional[str] = None
) -> List[Outcome]:
    """Credit what the agent's open windows changed so far and move their before images forward;
    `final` ends them. The window of `exclude_call` is left for its own ``close_window``."""
    try:
        root = Path(root)
        folder = _checkout_dir(root)
        if folder is None:
            return []
        records = _records(folder, time.time())
        excluded = None if exclude_call is None else _record_name(agent_id, exclude_call)
        mine = sorted(
            (r["opened"], n) for n, r in records.items()
            if r["run"] == run_id and r["agent"] == agent_id and not r["closed"] and n != excluded
        )
        outcomes: List[Outcome] = []
        for _, name in mine:
            outcomes += _settle(root, folder, name, records, final)
        return outcomes
    except Exception:  # noqa: BLE001
        return []
