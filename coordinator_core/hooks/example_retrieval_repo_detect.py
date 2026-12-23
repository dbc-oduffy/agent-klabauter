"""
coordinator_core.hooks.example_retrieval_repo_detect — SessionStart banner: generic
Example-retrieval-repo freshness (Port of: example-retrieval-repo-detect.sh, DoE d39ab164,
2026-07-16 / example-retrieval-repo-detect.ps1, W4b bash-to-python-migration cohort).

Emits one banner as a single string (empty string == silent exit, no stdout):
  fresh         — HEAD holds nothing past the recorded indexed commit
  STALE (N)     — N commits behind HEAD (escalates to a wrapped
                  <system-reminder> block when N > 50), or a stale index whose
                  distance cannot be measured (no number stated)
  unknown       — no recorded indexed commit git can measure from
  UNINITIALIZED — no index, or marker present but no graph.db
  SKIP          — fail-open message when git is not found
  ""            — kill-switch set, example-game-repo context detected, or no index
                  marker found walking up from cwd (see find_example_retrieval_repo_dir)

Both the banner and the freshness line take the distance from `_index_record`:
the recorded `indexed_commit` of the more recently checked verdict record,
counted against the current HEAD. No index file time or cached count is used.

Kill-switch: env COORDINATOR_HOOK_PROJECT_RAG_DETECT_DISABLED=1 disables.

Example-Game-Repo dedupe: `.example-game-repo/` or `Saved/ExampleGameRepoProjectRag` found walking up
from cwd => silent exit; the example-game-repo-specific hook owns that banner.

`hooks.example_retrieval_repo_detect` serves the SessionStart entry: the banner or the
freshness-verdict line, the "not connected" line, then the tier-1 nudge. Its only
side effect is the detached refresh that `rag_freshness.freshness_precondition`
queues for a stale or absent index (advisory, fail-open). An index under the
settings home counts as indexed.

Spec backlink: C:/coordinator-content-repo/scratch/subagent-sandbox/bash-to-python-migration/W4a-sessionstart-recipe.md § 2.8
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.ipc import register_op
from coordinator_core import request_cwd

_MAX_LEVELS = 6
_CACHE_REL = Path(".coordinator-local") / "index-freshness-verdict.json"
_CACHE_VERSION = 1
_COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
_TIER1_TOOLS = (
    "project_symbol_brief",
    "project_lsp_definition",
    "project_lsp_hover",
    "project_code_outline",
    "project_symbol",
)
_STALE_INSTRUCTION = (
    f'load project-rag (ToolSearch("select:mcp__project-rag__{_TIER1_TOOLS[0]}")) and query it first; '
    "Grep/Read only for what it cannot answer, such as files changed since the indexed commit"
)


def _find_marker_upward(start_dir: str, marker: str, max_levels: int = _MAX_LEVELS) -> str | None:
    d = start_dir
    for _ in range(max_levels):
        candidate = os.path.join(d, marker)
        if os.path.exists(candidate):
            return candidate
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


_INDEX_MARKERS = ("graph.db", "state.json")


def find_example_retrieval_repo_dir(start_dir: str, max_levels: int = _MAX_LEVELS) -> str | None:
    d = start_dir
    for _ in range(max_levels):
        rag_dir = os.path.join(d, ".project-rag")
        if any(os.path.isfile(os.path.join(rag_dir, m)) for m in _INDEX_MARKERS):
            return rag_dir
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


def _git(repo_root: str, *args: str) -> str | None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    try:
        result = subprocess.run(
            ["git", "-C", repo_root, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _git_root_upward(start_dir: str, max_levels: int = 8) -> str | None:
    d = start_dir
    for _ in range(max_levels):
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


def _settings_index_db(repo_root: str) -> str | None:
    """Settings-home graph.db for ``repo_root`` (`project-rag/indexes/<name, '-'->'_'>/root/`)."""
    try:
        from coordinator_core._settings_home import settings_home

        slug = os.path.basename(os.path.abspath(repo_root)).replace("-", "_")
        db = settings_home() / "project-rag" / "indexes" / slug / "root" / "graph.db"
        return str(db) if db.is_file() else None
    except Exception:  # noqa: BLE001 -- locator failure reads as no settings-home index
        return None


def _acted(pre: dict) -> str:
    """The refresh fact the adapter reports, in banner words."""
    if pre.get("refresh_queued"):
        return "refresh queued"
    if "already queued" in str(pre.get("message", "")):
        return "refresh already queued"
    return "refresh not queued"


def _refresh_queued(banner: str) -> bool:
    """True when the banner reports a refresh queued by this or an earlier session."""
    return "; refresh queued" in banner or "; refresh already queued" in banner


def _repo_record(root: str) -> Optional[dict]:
    """The verdict record example-retrieval-repo writes in the repo, or None."""
    try:
        data = json.loads((Path(root) / _CACHE_REL).read_text(encoding="utf-8"))
        if data["cache_version"] != _CACHE_VERSION or not isinstance(data["verdict"], str):
            return None
        row = data.get("row") if isinstance(data.get("row"), dict) else {}
        return {
            "checked": float(data["checked_epoch"]),
            "verdict": data["verdict"],
            "reason": data.get("reason"),
            "commit": row.get("indexed_commit"),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _settings_record(root: str, marker_root=None) -> Optional[dict]:
    """The verdict record ``rag_freshness`` caches under the settings home, or None."""
    try:
        from coordinator_core.ops import rag_freshness

        path = rag_freshness._marker_path(root, marker_root, ".verdict.json")
        blob = json.loads(path.read_text(encoding="utf-8"))
        if blob["reply"].get("schema_version") != rag_freshness.SCHEMA_VERSION:
            return None
        checked = float(blob["fetched_at"])
        slugs = rag_freshness._slugs_for(root)
        rows = [r for r in blob["reply"]["repos"] if r.get("slug") in slugs]
        if len(rows) != 1 or not isinstance(rows[0].get("verdict"), str):
            return None
        return {
            "checked": checked,
            "verdict": rows[0]["verdict"],
            "reason": rows[0].get("reason"),
            "commit": rows[0].get("indexed_commit"),
        }
    except Exception:  # noqa: BLE001 -- an unreadable cache is no record
        return None


def _index_record(root: str, marker_root=None) -> Optional[dict]:
    """The more recently checked verdict record for ``root``, with ``behind``: commits
    from its indexed commit to HEAD, None when there is no commit git can measure."""
    found = [r for r in (_repo_record(root), _settings_record(root, marker_root)) if r]
    if not found:
        return None
    record = max(found, key=lambda r: r["checked"])
    commit = record["commit"]
    record["behind"] = None
    if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit):
        raw = _git(root, "rev-list", "--count", f"{commit}..HEAD")
        if raw is not None and raw.isdigit():
            record["behind"] = int(raw)
    else:
        record["commit"] = None
    return record


def _flagged(record: dict) -> bool:
    """True when the record is stale or absent for a reason the commit distance does not measure."""
    return record["verdict"] in ("stale", "absent") and record["reason"] != "behind_head"


def detect_banner(cwd: str, *, verdict_fn=None, spawn_fn=None, marker_root=None) -> str:
    """Session-start banner. The distance behind HEAD is measured from the recorded
    indexed commit. A stale or absent index queues example-retrieval-repo's refresh through
    ``rag_freshness.freshness_precondition`` and the banner states that outcome.
    The keyword seams pass through to the adapter."""
    if os.environ.get("COORDINATOR_HOOK_PROJECT_RAG_DETECT_DISABLED") == "1":
        return ""

    if _find_marker_upward(cwd, ".holodeck") is not None:
        return ""
    if _find_marker_upward(cwd, os.path.join("Saved", "ExampleGameRepoProjectRag")) is not None:
        return ""

    from coordinator_core.ops import rag_freshness

    def _precondition(root: str) -> dict:
        return rag_freshness.freshness_precondition(
            root, verdict_fn=verdict_fn, spawn_fn=spawn_fn, marker_root=marker_root
        )

    example_retrieval_repo_dir = find_example_retrieval_repo_dir(cwd)
    if example_retrieval_repo_dir:
        repo_root = os.path.dirname(example_retrieval_repo_dir)
        db_path = os.path.join(example_retrieval_repo_dir, "graph.db")
    else:
        repo_root = _git_root_upward(cwd)
        if repo_root is None:
            return ""
        db_path = _settings_index_db(repo_root)
        if db_path is None:
            pre = _precondition(repo_root)
            if pre["state"] == "absent":
                return f"project-rag: UNINITIALIZED — no index; {_acted(pre)}"
            return ""

    if not os.path.isfile(db_path):
        return f"project-rag: UNINITIALIZED — no graph.db; {_acted(_precondition(repo_root))}"

    import shutil

    if shutil.which("git") is None:
        return "project-rag: SKIP — git not found (fail open)"

    git_root = _git_root_upward(repo_root) or repo_root
    record = _index_record(git_root, marker_root)
    behind = record["behind"] if record else None
    since = ""
    if record:
        elapsed = time.time() - record["checked"]
        if elapsed > rag_freshness.VERDICT_CACHE_TTL_SECONDS:
            since = f", index record checked {_age(elapsed)} ago"

    if behind == 0 and not _flagged(record):
        from coordinator_core.git import git_state

        try:
            head = git_state.head_sha(git_root, fresh=True)
        except Exception:  # noqa: BLE001 -- unreadable HEAD keeps the plain label
            head = None
        ahead = head and not head.startswith(record["commit"])
        label = "no HEAD commits past the indexed commit" if ahead else "HEAD aligned"
        return f"project-rag: fresh ({label}){since}"

    pre = _precondition(repo_root)

    if behind is None:
        commit = record["commit"] if record else None
        why = (
            f"git cannot measure from recorded indexed commit {commit[:12]}"
            if commit
            else "no recorded indexed commit"
        )
        stale = pre["state"] in ("stale", "absent") or (record and record["verdict"] in ("stale", "absent"))
        if not stale:
            return f"project-rag: freshness unknown — {why}{since}"
        return f"project-rag: STALE — distance from HEAD unknown ({why}{since}); {_acted(pre)}; {_STALE_INSTRUCTION}"

    reason = f" ({record['reason']})" if record["reason"] else ""
    distance = f"{behind} commits behind HEAD" if behind else f"at HEAD but recorded {record['verdict']}{reason}"
    base_msg = f"project-rag: STALE — {distance}{since}; {_acted(pre)}; {_STALE_INSTRUCTION}"

    if behind > 50:
        return "\n".join(
            [
                "<system-reminder>",
                base_msg,
                f"  WARNING: {behind} commits — index is significantly out of date.",
                "</system-reminder>",
            ]
        )

    return base_msg


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def staleness_line(cwd: str, now: Optional[float] = None) -> Optional[str]:
    """One line from the recorded verdict (state, commits behind the current HEAD, record
    age, and the stale-index instruction when stale); None when there is no record."""
    try:
        for candidate in (Path(cwd), *Path(cwd).parents):
            if (candidate / ".git").exists():
                break
        else:
            return None
        record = _index_record(str(candidate))
        if record is None:
            return None
        behind, verdict, reason = record["behind"], record["verdict"], record["reason"]
        stale = True
        if behind:
            state = f"stale, {behind} commits behind HEAD"
        elif behind == 0 and not _flagged(record):
            state, stale = "current", False
        elif verdict in ("stale", "absent"):
            state = f"{verdict} ({reason})" if reason else verdict
        else:
            state, stale = "unknown (no measurable recorded indexed commit)", False
        parts = [
            f"Index freshness (project-rag): {state}",
            f"checked {_age((time.time() if now is None else now) - record['checked'])} ago",
        ]
        if stale:
            parts.append(_STALE_INSTRUCTION)
        return "; ".join(parts) + "."
    except Exception:  # noqa: BLE001
        return None


def example_retrieval_repo_present() -> bool:
    """True when the example-retrieval-repo CLI is on PATH or `repos.project_rag` resolves; a probe failure reads as present."""
    try:
        import shutil

        if shutil.which("project-rag"):
            return True
        from coordinator_core import machine_resolver

        return bool(machine_resolver.registry_value("repos.project_rag", machine_resolver.merged_flat_registry()))
    except Exception:  # noqa: BLE001
        return True


def _rag_dir_present(cwd: str) -> bool:
    """A `.project-rag` directory at or above cwd, stopping at the git root or home."""
    try:
        here = Path(cwd)
        home = Path.home()
        for d in (here, *here.parents):
            if d == home:
                return False
            if (d / ".project-rag").is_dir():
                return True
            if (d / ".git").exists():
                return False
    except Exception:  # noqa: BLE001
        pass
    return False


def nudge_text(cwd: str, plugin_root: Optional[str] = None) -> str:
    """The tier-1 example-retrieval-repo nudge: one line naming the first tier-1 tool and how to load it."""
    return f'Use the project index before Grep/Glob for symbols: ToolSearch("select:mcp__project-rag__{_TIER1_TOOLS[0]}").'


def compose_session_context(cwd: str, plugin_root: Optional[str] = None) -> str:
    """The SessionStart lines: banner or freshness line, "not connected", then the nudge when
    an index dir sits above cwd and no line already carries the stale-index instruction."""
    lines: list = []
    banner = None
    try:
        banner = detect_banner(cwd)
    except Exception:  # noqa: BLE001
        banner = None
    line = None if banner else staleness_line(cwd)
    if banner:
        if not _refresh_queued(banner):
            lines.append(banner)
    elif line:
        lines.append(line)
    if not banner and not line and not example_retrieval_repo_present():
        lines.append("project-rag not connected")
    try:
        if _rag_dir_present(cwd) and not any(_STALE_INSTRUCTION in emitted for emitted in lines):
            lines.append(nudge_text(cwd, plugin_root))
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


@register_op("hooks.example_retrieval_repo_detect")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    cwd = payload.get("cwd")
    if not (isinstance(cwd, str) and cwd):
        cwd = request_cwd.current()
    try:
        from coordinator_core.warm.caller_context import resolve_caller_context

        plugin_root = resolve_caller_context(payload).plugin_root
    except Exception:  # noqa: BLE001
        plugin_root = None
    try:
        context = compose_session_context(cwd, plugin_root)
    except Exception:  # noqa: BLE001
        context = None
    return context_only("SessionStart", context) if context else no_advisory()
