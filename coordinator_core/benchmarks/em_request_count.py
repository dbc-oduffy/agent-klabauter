"""EM main-thread request count of one Claude transcript, with the provoker of each request.

A request is one distinct assistant `message.id` on the main thread (sidechain and synthetic
assistant lines excluded; lines repeating an id count once). Each request is attributed, by tag, to
the input that arrived between the previous request and it: an `em-turn-budget` nag, a
`poll-advisory`, a `postuse-advisory` (any other PostToolUse hook context), a `halt-resume`
prompt, a `relay-argv` mismatch, a `stage-pending` or `chain` hand-off, a `workflow-notification`,
a `commit-gate` halt, a typed `user` turn, else a bare `tool-result`. The first matching tag in
that order wins; a text marker is a substring, so a tag is a lower bound on what the input named.

Prints `requests=<N>` then one `provoker=<tag> count=<k>` line per attributed tag. `--run-id`
resolves the submitter session's transcript the way `xs_run_agent_census` does; an unresolvable
run is a typed refusal on stdout with exit status 2, never zeros.

    python coordinator_core/benchmarks/em_request_count.py --transcript <session.jsonl>
    python coordinator_core/benchmarks/em_request_count.py --run-id <run>
        [--repo-root DIR] [--projects-root DIR]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, Iterator, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks.xs_run_agent_census import (  # noqa: E402
    RunUnresolvable,
    _default_projects_root,
    _session_dir,
    _session_id,
)

TAGS = (
    "em-turn-budget",
    "poll-advisory",
    "relay-argv",
    "commit-gate",
    "chain",
    "stage-pending",
    "halt-resume",
    "workflow-notification",
    "postuse-advisory",
    "user",
    "tool-result",
)

#: invariant: order is attribution priority; the first tag with a marker in the window wins.
_MARKERS = (
    ("em-turn-budget", ("[em-turn-budget]",)),
    ("poll-advisory", ("em poll while workflow runs",)),
    ("relay-argv", ("relay-argv-mismatch",)),
    ("commit-gate", ('"halted": "commit_stage"', '"halted":"commit_stage"', "run-ended-unrecorded", "own-hunk-stage-refused")),
    ("chain", ("chained child", "chain hand-off", "_chain_stage_pending_loop")),
    ("stage-pending", ("stage_pending",)),
    ("halt-resume", ("resume_run_id", "halt_refire", "halted.json")),
    ("workflow-notification", ("<task-notification>",)),
)


def _stream(path: Path) -> Iterator[dict]:
    with path.open("r", encoding="utf-8") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                yield parsed


def _flatten(content: object) -> str:
    """Every text in a message `content` or tool_result `content`, joined."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            if block.get("type") == "tool_result":
                parts.append(_flatten(block.get("content")))
            elif isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(parts)


def _input_of(entry: dict) -> Optional[tuple]:
    """(kind, text) for a main-thread input line, else None. kind: user, tool-result, hook, post-hook, queued."""
    if entry.get("isSidechain") is True:
        return None
    kind = entry.get("type")
    if kind == "user":
        content = (entry.get("message") or {}).get("content")
        text = _flatten(content)
        is_result = isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )
        if is_result:
            return "tool-result", text
        return "user", text
    if kind == "attachment":
        att = entry.get("attachment")
        if not isinstance(att, dict):
            return None
        if att.get("type") == "hook_additional_context":
            text = _flatten(att.get("content"))
            return ("post-hook" if att.get("hookEvent") == "PostToolUse" else "hook"), text
        if att.get("type") == "queued_command":
            return "queued", str(att.get("prompt") or "")
    return None


def _attribute(window: list) -> str:
    lowered = [(kind, text.lower()) for kind, text in window]
    for tag, needles in _MARKERS:
        if any(n in text for _, text in lowered for n in needles):
            return tag
    if any(kind == "post-hook" and text.strip() for kind, text in lowered):
        return "postuse-advisory"
    if any(kind == "user" and text.strip() and not text.lstrip().startswith("<") for kind, text in lowered):
        return "user"
    if any(kind == "queued" and text.strip() for kind, text in lowered):
        return "workflow-notification"
    return "tool-result"


def count(transcript: Path) -> dict:
    """{requests, provokers}: distinct main-thread assistant message ids and the per-tag attribution."""
    seen: set = set()
    window: list = []
    provokers: Counter = Counter()
    requests = 0
    for entry in _stream(transcript):
        if entry.get("type") == "assistant":
            if entry.get("isSidechain") is True:
                continue
            message = entry.get("message") or {}
            if message.get("model") == "<synthetic>":
                continue
            mid = message.get("id")
            if mid:
                if mid in seen:
                    continue
                seen.add(mid)
            requests += 1
            provokers[_attribute(window) if window else "user"] += 1
            window = []
            continue
        found = _input_of(entry)
        if found is not None:
            window.append(found)
    return {"requests": requests, "provokers": {t: provokers[t] for t in TAGS if provokers[t]}}


def transcript_for_run(run_id: str, repo_root: Path, projects_root: Optional[Path] = None) -> Path:
    """The submitter EM transcript of `run_id`; raises RunUnresolvable when it cannot be resolved."""
    sid = _session_id(repo_root, run_id)
    session = _session_dir(projects_root or _default_projects_root(), sid)
    path = session.parent / f"{sid}.jsonl"
    if not path.is_file():
        raise RunUnresolvable("transcript-missing", str(path))
    return path


def render(result: dict) -> str:
    lines = [f"requests={result['requests']}"]
    lines += [f"provoker={tag} count={n}" for tag, n in result["provokers"].items()]
    return "\n".join(lines)


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("transcript_path", nargs="?", type=Path, help="EM session transcript JSONL (same as --transcript)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--transcript", type=Path, help="EM session transcript JSONL")
    source.add_argument("--run-id", help="workflow run id; resolves the submitter session transcript")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--projects-root", type=Path, default=None, help="defaults to <CLAUDE_CONFIG_DIR|~/.claude>/projects")
    args = parser.parse_args(list(argv) if argv is not None else None)
    given = [s for s in (args.transcript_path, args.transcript, args.run_id) if s]
    if len(given) != 1:
        parser.error("give exactly one of <transcript>, --transcript, --run-id")
    try:
        path = args.transcript_path or args.transcript or transcript_for_run(args.run_id, args.repo_root, args.projects_root)
    except RunUnresolvable as exc:
        print(json.dumps({"refused": exc.reason, "detail": exc.detail, "run_id": args.run_id}))
        return 2
    if not path.is_file():
        print(f"transcript not found: {path}", file=sys.stderr)
        return 2
    print(render(count(path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
