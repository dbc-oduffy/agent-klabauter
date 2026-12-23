"""
coordinator_core.hooks.example_retrieval_repo_detect — SessionStart banner: generic
Example-retrieval-repo freshness (Port of: example-retrieval-repo-detect.sh, DoE d39ab164,
2026-07-16 / example-retrieval-repo-detect.ps1, W4b bash-to-python-migration cohort).

Emits one of four banner shapes as a single string (empty string == silent
exit, no stdout):
  fresh         — graph.db mtime >= HEAD commit time
  STALE (N)     — N commits behind HEAD (escalates to a wrapped
                  <system-reminder> block when N > 50 or age > 7 days)
  UNINITIALIZED — marker present but no graph.db, or graph.db predates all
                  git history
  SKIP          — fail-open message when a required probe (stat/git) itself
                  fails
  ""            — kill-switch set, example-game-repo context detected, or no index
                  marker found walking up from cwd (see find_example_retrieval_repo_dir)

Disposition: PORT (the Staff Engineer adjudication item, W4b §2.8). Both `.ps1` and `.sh`
oracles implement IDENTICAL logic — a bounded upward directory walk for two
marker files, a single file-mtime stat, and two `git` subprocess calls. There
is no pwsh-only primitive (no registry read, no WMI query) anywhere in the
oracle pair, so this ports cleanly; nothing here falls back to stays-bash.

Kill-switch: env COORDINATOR_HOOK_PROJECT_RAG_DETECT_DISABLED=1 disables.

Example-Game-Repo dedupe: `.example-game-repo/` or `Saved/ExampleGameRepoProjectRag` found walking up
from cwd => silent exit; the example-game-repo-specific hook owns that banner.

`hooks.example_retrieval_repo_detect` serves the SessionStart entry: the banner, the
freshness-verdict line, the "not connected" line, then the tier-1 nudge. Its only
side effect is the detached refresh that `rag_freshness.freshness_precondition`
queues for a stale or absent index (advisory, fail-open). An index under the
settings home counts as indexed.

Spec backlink: C:/coordinator-content-repo/scratch/subagent-sandbox/bash-to-python-migration/W4a-sessionstart-recipe.md § 2.8
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.ipc import register_op
from coordinator_core import request_cwd

_MAX_LEVELS = 6
_FALLBACK = "use Grep/Read"
_CACHE_REL = Path(".coordinator-local") / "index-freshness-verdict.json"
_CACHE_VERSION = 1
_TIER1_TOOLS = (
    "project_symbol_brief",
    "project_lsp_definition",
    "project_lsp_hover",
    "project_code_outline",
    "project_symbol",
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


def detect_banner(cwd: str, *, verdict_fn=None, spawn_fn=None, marker_root=None) -> str:
    """Session-start banner. A stale or absent index queues example-retrieval-repo's refresh
    through ``rag_freshness.freshness_precondition`` and the banner states that
    outcome. The keyword seams pass through to the adapter."""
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

    try:
        db_mtime_epoch = Path(db_path).stat().st_mtime
    except OSError:
        return "example-retrieval-repo: SKIP — could not stat graph.db (fail open)"

    now_epoch = time.time()
    age_days = int((now_epoch - db_mtime_epoch) // 86400)

    import shutil

    if shutil.which("git") is None:
        return "example-retrieval-repo: SKIP — git not found (fail open)"

    mtime_str = datetime.fromtimestamp(db_mtime_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    built_commit = _git(repo_root, "log", "-1", f"--before={mtime_str}", "--format=%H")
    if not built_commit:
        return f"project-rag: UNINITIALIZED — graph.db predates git history; {_acted(_precondition(repo_root))}"

    delta_raw = _git(repo_root, "rev-list", f"{built_commit}..HEAD", "--count")
    if delta_raw is None:
        return "example-retrieval-repo: SKIP — git rev-list failed (fail open)"
    try:
        delta = int(delta_raw)
    except ValueError:
        return "example-retrieval-repo: SKIP — git rev-list failed (fail open)"

    if delta == 0:
        return "example-retrieval-repo: fresh (HEAD aligned)"

    acted = _acted(_precondition(repo_root))
    base_msg = (
        f"project-rag: STALE — {delta} commits behind HEAD; {acted}; "
        "example-retrieval-repo queries may miss recent changes"
    )

    if delta > 50 or age_days > 7:
        lines = ["<system-reminder>", base_msg]
        if delta > 50:
            lines.append(f"  WARNING: {delta} commits — index is significantly out of date.")
        if age_days > 7:
            lines.append(f"  WARNING: index is {age_days} days old.")
        lines.append("</system-reminder>")
        return "\n".join(lines)

    return base_msg


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def staleness_line(cwd: str, now: Optional[float] = None) -> Optional[str]:
    """One line from the freshness-verdict cache (verdict, reason, commits behind, cache age); None when absent or unreadable."""
    try:
        for candidate in (Path(cwd), *Path(cwd).parents):
            if (candidate / ".git").exists():
                break
        else:
            return None
        data = json.loads((candidate / _CACHE_REL).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("cache_version") != _CACHE_VERSION:
            return None
        verdict = data.get("verdict")
        epoch = data.get("checked_epoch")
        if not isinstance(verdict, str) or not isinstance(epoch, (int, float)):
            return None
        row = data.get("row") if isinstance(data.get("row"), dict) else {}
        parts = [f"Index freshness (example-retrieval-repo): {verdict}"]
        if data.get("reason"):
            parts[0] += f" ({data['reason']}"
            behind = row.get("index_behind_head")
            parts[0] += f", {behind} commits behind HEAD)" if isinstance(behind, int) else ")"
        parts.append(f"checked {_age((time.time() if now is None else now) - epoch)} ago")
        if verdict != "current":
            parts.append(_FALLBACK)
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
    """The SessionStart lines: banner, freshness line, "not connected", then the nudge when an index dir sits above cwd."""
    lines: list = []
    banner = None
    try:
        banner = detect_banner(cwd)
    except Exception:  # noqa: BLE001
        banner = None
    line = staleness_line(cwd)
    if banner:
        if not _refresh_queued(banner):
            lines.append(banner)
    elif line:
        lines.append(line)
    if not banner and not line and not example_retrieval_repo_present():
        lines.append("example-retrieval-repo not connected")
    try:
        if _rag_dir_present(cwd) and not (line and _FALLBACK in line):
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
