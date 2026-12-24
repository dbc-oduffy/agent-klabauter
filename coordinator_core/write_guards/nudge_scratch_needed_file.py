"""Advisory guard: a Write/Edit/MultiEdit adds a read of a needed file from a scratch folder.

The engine joins this text to the winning advisory, so the guard runs on every matching write:
keep its import light.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

CLASS = "advisory"
MATCHERS = ["Write", "Edit", "MultiEdit"]
PRIORITY = 228


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One ``[scratch-input]`` line for the scratch reads this call adds, else None."""
    try:
        tool_name = payload.get("tool_name") or ""
        tool_input = payload.get("tool_input") or {}
        if tool_name not in MATCHERS or not isinstance(tool_input, dict):
            return None
        file_path = tool_input.get("file_path") or ""
        if not file_path:
            return None
        path = Path(str(file_path))
        if not path.is_absolute():
            path = Path(payload.get("cwd") or os.getcwd()) / path

        from coordinator_core.scratch_reads import advisory_line, configured_scratch_root, scannable, scratch_reads

        if not scannable(path):
            return None

        from coordinator_core.write_guards._post_write_body import post_write_body, read_pre_image

        before = read_pre_image(path)
        # invariant: an existing file too large to read stays quiet, else every old read looks new.
        if before is None and path.exists():
            return None
        after = post_write_body(tool_name, tool_input, before)
        if after is None:
            return None

        from coordinator_core.write_guards._repo_root import resolve_repo_root

        root = resolve_repo_root(str(path.parent))
        where = {"repo_root": root, "scratch_root": configured_scratch_root() or ""}
        reads = scratch_reads(str(path), after, **where)
        if not reads:
            return None
        seen = {r.path for r in scratch_reads(str(path), before, **where)} if before else set()
        added = []
        for read in reads:
            if read.path not in seen:
                seen.add(read.path)
                added.append(read)

        name = path.as_posix()
        if root and path.is_relative_to(root):
            name = path.relative_to(root).as_posix()
        line = advisory_line([(name, read) for read in added])
        if line is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": line}}
    except Exception:
        return None
