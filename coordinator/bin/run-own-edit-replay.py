#!/usr/bin/env python3
"""Replay past run commits and count the declared files strict landing refuses. Read-only.

Usage: run-own-edit-replay.py [--since DATE] [--repo-root PATH]

``before`` judges each declared file a run commit changed against the run's recorded own-edit journal.
``after`` judges it against edits rebuilt from the transcripts of the agents the present resolver credits to the
run, shell writes by static target and literal heredoc body only. A file whose edits cannot be rebuilt is not
reconstructable and is never counted as fixed.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterator

DEFAULT_SINCE = "2026-12-19"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_INLINE_RUN_RE = re.compile(r"applies (\S+?)\.review-wave-bookkeeping")
_LANDED_RE = re.compile(r"record_halted_run_landed: (\S+) landed at ([0-9a-f]{7,40})")
_INLINE_SCRIPT_RE = re.compile(r"\b(?:python3?|py|node|pwsh|powershell|ruby|perl)\b[^\n]*?(?:<<|\s-c\s|\s-Command\s)")
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit")
_SHELL_TOOLS = ("Bash", "PowerShell")


def _bootstrap() -> None:
    """Put the engine on sys.path and bind the landing helpers the replay judges with."""
    global SOURCE_JOURNAL, Union, UnionEntry, _fragments, _hunk_blocks, _own_line_rewords, _owners, _relative
    global inplace_edit_paths, own_edit_journal, read_run_stage, record_dir, run_write_prints, shell_writes, unheld_additions
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)

    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.dispatch_emit.land_run import _hunk_blocks
    from coordinator_core.ops.dispatch_emit.refire_own_delta_union import (
        SOURCE_JOURNAL,
        Union,
        UnionEntry,
        _own_line_rewords,
        unheld_additions,
    )
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners
    from coordinator_core.write_guards.record_run_own_edit import _fragments, _relative, inplace_edit_paths


def _git(root: Path, args: list, data: bytes | None = None) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(root), *args], input=data, capture_output=True, check=True, creationflags=_NO_WINDOW
    )
    return done.stdout


def run_commits(root: Path, since: str) -> list:
    """``[{sha, run, session, changed}]`` for the commits since `since` that a run landed; ``run`` is None for a
    commit carrying a run trailer that names no run. ``changed`` maps path to its name-status letter."""
    fmt = (
        "%x01%H%x02%s%x02%(trailers:key=Inline-Review,valueonly,separator=%x2C)"
        "%x02%(trailers:key=Lands-Chunks,valueonly,separator=%x2C)"
        "%x02%(trailers:key=Completion-Receipt,valueonly,separator=%x2C)"
        "%x02%(trailers:key=Session-Id,valueonly,separator=%x2C)%x03"
    )
    raw = _git(root, ["-c", "core.quotepath=off", "log", f"--since={since}", "--no-renames", "--name-status",
                      f"--format={fmt}"]).decode("utf-8", "replace")
    commits, landed = [], {}
    for block in raw.split("\x01")[1:]:
        head, _, files = block.partition("\x03")
        sha, subject, inline, lands, receipt, session = head.split("\x02")
        found = _LANDED_RE.search(subject)
        if found:
            landed[found.group(2)] = found.group(1)
        named = _INLINE_RUN_RE.search(inline)
        changed = {}
        for line in files.splitlines():
            status, tab, path = line.partition("\t")
            if tab:
                changed[path] = status[:1]
        commits.append({
            "sha": sha, "run": named.group(1) if named else None, "session": session.strip(),
            "changed": changed, "marked": bool(named or lands.strip() or receipt.strip()),
        })
    for commit in commits:
        for short, run in landed.items():
            if commit["sha"].startswith(short):
                commit["run"], commit["marked"] = commit["run"] or run, True
    return [c for c in reversed(commits) if c["marked"]]


def declared_writes(root: Path, run_id: str) -> set | None:
    """The paths the run's manifest rows declare, else None when the run has no readable manifest."""
    try:
        rows = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))["rows"]
        return {w.replace("\\", "/") for row in rows for w in row.get("writes") or () if isinstance(w, str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def read_blobs(root: Path, names: list) -> dict:
    """``{name: bytes | None}`` for ``<rev>:<path>`` names, through one ``cat-file --batch`` process."""
    out: dict = {}
    if not names:
        return out
    raw = _git(root, ["cat-file", "--batch"], "".join(f"{n}\n" for n in names).encode("utf-8"))
    at = 0
    for name in names:
        end = raw.index(b"\n", at)
        header = raw[at:end].split()
        at = end + 1
        if len(header) == 3 and header[2].isdigit():
            size = int(header[2])
            out[name] = raw[at:at + size] if header[1] == b"blob" else None
            at += size + 1
        else:
            out[name] = None
    return out


class _BlobFile:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read_bytes(self) -> bytes:
        return self._data


class _BlobRoot:
    """A root whose ``/ path`` reads a commit's blob, so ``unheld_additions`` judges a past commit."""

    def __init__(self, blobs: dict) -> None:
        self._blobs = blobs

    def __truediv__(self, path: str) -> _BlobFile:
        return _BlobFile(self._blobs[path])


def refused(path: str, parent: bytes | None, landed: bytes, entries: list) -> bool:
    """True when landing would refuse `landed` for `path`: the commit's change over `parent` is not exactly
    the replay of `entries`."""
    if not entries:
        return True
    image = own_edit_journal.replay(parent, entries)
    if image is None:
        return True
    base = (parent or b"").replace(b"\r\n", b"\n")
    live = landed.replace(b"\r\n", b"\n")
    lines = base.splitlines(keepends=True)
    recorded = _hunk_blocks(lines, image.splitlines(keepends=True))
    landing = _hunk_blocks(lines, live.splitlines(keepends=True))
    if recorded != landing:
        return True
    _, fitting, unfitting = _own_line_rewords(base, image, live)
    union = Union(paths={path: UnionEntry(path, image, None, SOURCE_JOURNAL, "", unheld=fitting + unfitting)})
    return bool(unheld_additions(_BlobRoot({path: live}), union, [path]))


@contextlib.contextmanager
def _resolver_read_only() -> Iterator[None]:
    """The resolver with its writes off, and no run counted terminal: the edits predate the run's end."""
    saved = (run_write_prints._bind, run_write_prints._is_terminal, run_write_prints.rebuild_binding_log)
    run_write_prints._bind = lambda *_a: None
    run_write_prints._is_terminal = lambda *_a: False
    run_write_prints.rebuild_binding_log = lambda root: run_write_prints._scan_bindings(root)[0]
    try:
        yield
    finally:
        run_write_prints._bind, run_write_prints._is_terminal, run_write_prints.rebuild_binding_log = saved


def _sessions(root: Path, commit: dict) -> set:
    found = _owners(read_run_stage(root, commit["run"]) or {})
    try:
        meta = json.loads((record_dir(root, commit["run"]) / "run.json").read_text(encoding="utf-8"))
        found.add(meta["verified_em_route"]["session_id"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    found.add(commit["session"])
    return {s for s in found if re.fullmatch(r"[A-Za-z0-9_-]+", s or "")}


def _calls(transcript: Path, needles: list) -> list:
    """``[(call id, timestamp, tool, input, cwd)]`` for the successful edit and shell calls that mention a
    needle."""
    calls, failed = [], set()
    with open(transcript, "rb") as handle:
        for raw in handle:
            is_call = b'"tool_use"' in raw and any(n in raw for n in needles)
            if not (is_call or b'"is_error":true' in raw):
                continue
            try:
                record = json.loads(raw)
                content = record["message"]["content"]
            except (ValueError, KeyError, TypeError):
                continue
            for part in content if isinstance(content, list) else ():
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_result" and part.get("is_error"):
                    failed.add(part.get("tool_use_id"))
                elif part.get("type") == "tool_use" and part.get("name") in _EDIT_TOOLS + _SHELL_TOOLS:
                    if isinstance(part.get("input"), dict):
                        calls.append((part.get("id"), str(record.get("timestamp") or ""), part["name"],
                                      part["input"], str(record.get("cwd") or "")))
    return [call for call in calls if call[0] not in failed]


def _operations(root: Path, tool: str, tool_input: dict, cwd: str, wanted: set) -> list:
    """``[(rel, op)]`` of one call on the `wanted` paths. ``op`` is ``(kind, old, new, replace_all)``; kind
    ``shell`` overwrites, ``append`` appends, ``unknown`` is a write whose text is not static."""
    if tool in _EDIT_TOOLS:
        rel = _relative(root, str(tool_input.get("file_path") or ""))
        return [(rel, op) for op in _fragments(tool, tool_input)] if rel in wanted else []
    command = tool_input.get("command")
    if not isinstance(command, str):
        return []
    where = cwd or str(root)
    out = []
    for write in shell_writes(command, where, str(root)):
        rel = _relative(root, write.abs_path)
        if rel not in wanted:
            continue
        if write.body is None:
            out.append((rel, ("unknown", "", "", False)))
        else:
            out.append((rel, ("append" if write.append else "shell", "", write.body, False)))
    for target in inplace_edit_paths(command):
        rel = _relative(root, str(Path(where) / target))
        if rel in wanted:
            out.append((rel, ("unknown", "", "", False)))
    if _INLINE_SCRIPT_RE.search(command):
        named = {rel for rel, _ in out}
        out.extend((rel, ("unknown", "", "", False)) for rel in wanted - named if rel in command)
    return out


def rebuild(root: Path, commit: dict, wanted: set) -> dict:
    """``{rel: [(timestamp, op)]}``: the `wanted` paths' writes by agents the resolver credits to the run or
    its earlier attempts, oldest first."""
    lineage = {d.name for d in own_edit_journal._lineage_dirs(record_dir(root, commit["run"]))}
    needles = sorted({Path(rel).name.encode("utf-8") for rel in wanted})
    out: dict = {rel: [] for rel in wanted}
    # trap: a forked or resumed agent's transcript repeats earlier calls under the same ids.
    seen: set = set()
    for session in sorted(_sessions(root, commit)):
        home = run_write_prints._session_workflows_dir(root, session).parent
        for transcript in sorted(home.rglob("agent-*.jsonl")):
            agent = transcript.stem[len("agent-"):]
            owned: dict = {}
            for call_id, stamp, tool, tool_input, cwd in _calls(transcript, needles):
                if call_id in seen:
                    continue
                for rel, op in _operations(root, tool, tool_input, cwd, wanted):
                    if rel not in owned:
                        owned[rel] = run_write_prints.attribute(root, session, agent, rel)[0] in lineage
                    if owned[rel]:
                        seen.add(call_id)
                        out[rel].append((stamp, op))
    for ops in out.values():
        ops.sort(key=lambda item: item[0])
    return out


def rebuilt_entries(parent: bytes | None, ops: list) -> tuple:
    """``(entries, complete)``: journal entries for `ops`, and False when a write's text was not static."""
    entries: list = []
    complete = True
    for _stamp, (kind, old, new, replace_all) in ops:
        if kind == "unknown":
            complete = False
            continue
        if kind in ("shell", "append"):
            image = own_edit_journal.replay(parent, entries)
            current = "" if image is None else image.decode("utf-8", "surrogateescape")
            if kind == "append":
                new = current + new
            kind, old = ("edit", current) if current else ("write", "")
        entries.append({"kind": kind, "old": old, "new": new, "replace_all": replace_all})
    return entries, complete


def judge_after(path: str, parent: bytes | None, landed: bytes, ops: list) -> str:
    """``accepted``, ``refused`` or ``unrebuilt`` for one file over its rebuilt writes."""
    entries, complete = rebuilt_entries(parent, ops)
    if not entries or own_edit_journal.replay(parent, entries) is None:
        return "unrebuilt"
    if not refused(path, parent, landed, entries):
        return "accepted"
    return "refused" if complete else "unrebuilt"


def replay(root: Path, since: str) -> dict:
    """The counts over the run commits since `since`; see the module docstring."""
    counts = dict.fromkeys(
        ("declared", "before", "after", "unrebuilt", "fixed", "newly_refused", "deleted"), 0
    )
    counted, unjudged = [], []
    selected = []
    for commit in run_commits(root, since):
        declared = declared_writes(root, commit["run"]) if commit["run"] else None
        if declared is None:
            unjudged.append(commit["sha"])
            continue
        selected.append((commit, sorted(declared & set(commit["changed"]))))
    names = [f"{c['sha']}{rev}:{p}" for c, paths in selected for p in paths for rev in ("", "^")]
    blobs = read_blobs(root, names)
    with _resolver_read_only():
        for commit, paths in selected:
            counted.append(commit["sha"])
            counts["declared"] += len(paths)
            judged = []
            for path in paths:
                if commit["changed"][path] == "D":
                    counts["deleted"] += 1
                    continue
                judged.append(path)
            if not judged:
                continue
            journal = own_edit_journal.entries(record_dir(root, commit["run"]))
            rebuilt = rebuild(root, commit, set(judged))
            for path in judged:
                landed = blobs[f"{commit['sha']}:{path}"]
                parent = blobs[f"{commit['sha']}^:{path}"]
                if landed is None:
                    counts["unrebuilt"] += 1
                    continue
                before = refused(path, parent, landed, journal.get(path, []))
                counts["before"] += before
                if b"\0" in landed or b"\0" in (parent or b""):
                    counts["unrebuilt"] += 1
                    continue
                after = judge_after(path, parent, landed, rebuilt[path])
                counts["unrebuilt"] += after == "unrebuilt"
                counts["after"] += after == "refused"
                counts["fixed"] += before and after == "accepted"
                counts["newly_refused"] += not before and after == "refused"
    return {**counts, "commits": counted, "unjudged": unjudged}


def render(result: dict) -> str:
    lines = [
        f"run commits: {len(result['commits'])}",
        f"declared files: {result['declared']}",
        f"refused before: {result['before']}",
        f"refused after: {result['after']}",
        f"not reconstructable: {result['unrebuilt']}",
        f"refused before, accepted after: {result['fixed']}",
        f"accepted before, refused after: {result['newly_refused']}",
        f"deleted files (not judged): {result['deleted']}",
        "commits counted: " + " ".join(s[:10] for s in result["commits"]),
        "commits with no run manifest (not counted): " + " ".join(s[:10] for s in result["unjudged"]),
    ]
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    _bootstrap()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default=DEFAULT_SINCE)
    parser.add_argument("--repo-root", default=".")
    args = parser.parse_args(argv)
    top = _git(Path(args.repo_root), ["rev-parse", "--show-toplevel"]).decode("utf-8").strip()
    print(render(replay(Path(top), args.since)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
