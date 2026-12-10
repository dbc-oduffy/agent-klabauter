"""Agent-leg and token census of one workflow run, resolved from its run id.

Resolves the run's submitter session from `state/warp/<run>/run-stage.json`, finds the
`subagents/workflows/wf_*` directories of that session whose agent transcripts or journal name the
run id, and totals the agent legs (by `agentType` and `description` label) and their assistant
`usage` tokens. Usage lines repeating a `message.id` count once, via `ceremony_token_census`.
An unresolvable run (no run-stage record, no session dir, no wf dir naming the run, no agent legs)
is a typed refusal on stdout with exit status 2, never zeros. A run id is matched only within the
first 256 KiB of the journal or an agent transcript, so a later mention is not seen.

Prints {run_id, agent_legs, by_agent_type, by_label, total_tokens, tokens}.

    python -m coordinator_core.benchmarks.xs_run_agent_census --run-id <run>
        [--repo-root DIR] [--projects-root DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.benchmarks.ceremony_token_census import _FIELDS, _read_lines, _usage_row

_TOKEN_FIELDS = tuple(f for f in _FIELDS if f != "dispatches")
_SNIFF_BYTES = 262_144


class RunUnresolvable(Exception):
    """The run's transcript tree cannot be resolved; `reason` is the refusal code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _default_projects_root() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def _session_id(repo_root: Path, run_id: str) -> str:
    stage = repo_root / "state" / "warp" / run_id / "run-stage.json"
    if not stage.is_file():
        raise RunUnresolvable("run-record-missing", str(stage))
    try:
        data = json.loads(stage.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RunUnresolvable("run-record-unreadable", f"{stage}: {exc}") from exc
    sid = data.get("submitter_session_id") or data.get("session_id") if isinstance(data, dict) else None
    if not sid:
        raise RunUnresolvable("session-id-missing", str(stage))
    return str(sid)


def _session_dir(projects_root: Path, session_id: str) -> Path:
    for candidate in sorted(projects_root.glob(f"*/{session_id}")):
        if (candidate / "subagents").is_dir():
            return candidate
    raise RunUnresolvable("session-dir-missing", f"{projects_root}/*/{session_id}/subagents")


def _names_run(wf_dir: Path, run_id: str) -> bool:
    needle = run_id.encode("utf-8")
    for path in [wf_dir / "journal.jsonl", *sorted(wf_dir.glob("agent-*.jsonl"))]:
        try:
            with path.open("rb") as handle:
                if needle in handle.read(_SNIFF_BYTES):
                    return True
        except OSError:
            continue
    return False


def _meta(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def census(run_id: str, repo_root: Path, projects_root: Optional[Path] = None) -> dict:
    """Agent-leg and token census for `run_id`; raises RunUnresolvable when it cannot be resolved."""
    session = _session_dir(projects_root or _default_projects_root(), _session_id(repo_root, run_id))
    wf_root = session / "subagents" / "workflows"
    wf_dirs = [d for d in sorted(wf_root.glob("wf_*")) if d.is_dir() and _names_run(d, run_id)]
    if not wf_dirs:
        raise RunUnresolvable("no-workflow-dir-names-run", f"{wf_root} (run_id {run_id})")
    by_type: Counter = Counter()
    by_label: Counter = Counter()
    tokens = {f: 0 for f in _TOKEN_FIELDS}
    seen_ids: set = set()
    legs = 0
    for wf in wf_dirs:
        for meta_path in sorted(wf.glob("agent-*.meta.json")):
            meta = _meta(meta_path)
            legs += 1
            by_type[str(meta.get("agentType") or "unknown")] += 1
            by_label[str(meta.get("description") or "unknown")] += 1
            transcript = meta_path.with_name(meta_path.name[: -len(".meta.json")] + ".jsonl")
            if not transcript.is_file():
                continue
            for entry in _read_lines(transcript):
                if entry.get("type") != "assistant":
                    continue
                mid = (entry.get("message") or {}).get("id")
                if mid:
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                row = _usage_row(entry)
                for f in _TOKEN_FIELDS:
                    tokens[f] += row[f]
    if legs == 0:
        raise RunUnresolvable("no-agent-legs", ", ".join(str(d) for d in wf_dirs))
    return {
        "run_id": run_id,
        "agent_legs": legs,
        "by_agent_type": dict(sorted(by_type.items())),
        "by_label": dict(sorted(by_label.items())),
        "total_tokens": sum(tokens.values()),
        "tokens": tokens,
    }


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--projects-root", type=Path, default=None, help="defaults to <CLAUDE_CONFIG_DIR|~/.claude>/projects")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        result = census(args.run_id, args.repo_root, args.projects_root)
    except RunUnresolvable as exc:
        print(json.dumps({"refused": exc.reason, "detail": exc.detail, "run_id": args.run_id}))
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
