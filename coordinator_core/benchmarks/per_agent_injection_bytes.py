"""Per-agent injected-context counter for headless claude workers.

For each agent artifact dir (one holding ``stdout.jsonl``, or a run dir whose
descendants do) it reports the MCP servers a worker loaded, the bytes of MCP
server instructions and of hook-injected context it received, and how often the
Example-retrieval-repo nag reached it. The worker's ``claude -p --output-format json``
envelope names a session id; the injected blocks are read from that session's
transcript (``mcp_instructions_delta`` and ``hook_*`` attachments), the spawn
prompt from ``prompt.txt``.

Usage: python per_agent_injection_bytes.py --artifact-dir DIR [--transcript-root DIR] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

RAG_NAG_MARKERS: tuple[str, ...] = ("EXAMPLE-RETRIEVAL-REPO-FIRST", "Code lookup: example-retrieval-repo first.")
_MCP_TOOL_PREFIX = re.compile(r"^mcp__(.+?)__")


@dataclass
class AgentInjection:
    """One agent's injected-context measurement; ``error`` is set when the transcript is unreadable."""

    agent: str
    session_id: str | None = None
    mcp_servers: list[str] = field(default_factory=list)
    mcp_instruction_bytes: int = 0
    hook_context_bytes: int = 0
    rag_nag_count: int = 0
    error: str | None = None


def _nag_count(text: str) -> int:
    return sum(text.count(marker) for marker in RAG_NAG_MARKERS)


def _as_texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def read_envelope(stdout_path: Path) -> tuple[str | None, list[str]]:
    """Return (session_id, mcp server names from any init event) of a worker's stdout.jsonl."""
    session_id: str | None = None
    servers: list[str] = []
    try:
        text = stdout_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, []
    candidates: list[object] = []
    try:
        candidates.append(json.loads(text))
    except ValueError:
        for line in text.splitlines():
            try:
                candidates.append(json.loads(line))
            except ValueError:
                continue
    for record in candidates:
        if not isinstance(record, dict):
            continue
        if session_id is None and isinstance(record.get("session_id"), str):
            session_id = record["session_id"]
        if record.get("type") == "system" and record.get("subtype") == "init":
            for server in record.get("mcp_servers") or []:
                name = server.get("name") if isinstance(server, dict) else server
                if isinstance(name, str) and name not in servers:
                    servers.append(name)
    return session_id, servers


def find_transcript(session_id: str, transcript_root: Path) -> Path | None:
    """The ``<session_id>.jsonl`` under any project folder of the transcript root, else None."""
    return next(iter(sorted(Path(transcript_root).glob(f"*/{session_id}.jsonl"))), None)


def measure_transcript(lines: Iterable[str]) -> tuple[list[str], int, int, int]:
    """(mcp servers, mcp instruction bytes, hook context bytes, nag count) of transcript lines."""
    servers: list[str] = []
    mcp_bytes = hook_bytes = nags = 0

    def add_server(name: str) -> None:
        if name not in servers:
            servers.append(name)

    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        attachment = record.get("attachment") if isinstance(record, dict) else None
        if not isinstance(attachment, dict):
            continue
        kind = attachment.get("type")
        if kind == "mcp_instructions_delta":
            for name in attachment.get("addedNames") or []:
                add_server(name)
            for block in _as_texts(attachment.get("addedBlocks")):
                mcp_bytes += len(block.encode("utf-8"))
                nags += _nag_count(block)
        elif kind == "deferred_tools_delta":
            for name in attachment.get("addedNames") or []:
                match = _MCP_TOOL_PREFIX.match(name) if isinstance(name, str) else None
                if match:
                    add_server(match.group(1))
        elif kind in ("hook_additional_context", "hook_success"):
            for text in _as_texts(attachment.get("content")):
                hook_bytes += len(text.encode("utf-8"))
                nags += _nag_count(text)
    return servers, mcp_bytes, hook_bytes, nags


def default_transcript_root() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def measure_agent(agent_dir: Path, transcript_root: Path) -> AgentInjection:
    """Measure one agent artifact dir; the spawn prompt's nag lines count with the hook-borne ones."""
    agent_dir = Path(agent_dir)
    row = AgentInjection(agent=agent_dir.name)
    session_id, init_servers = read_envelope(agent_dir / "stdout.jsonl")
    row.session_id = session_id
    try:
        row.rag_nag_count = _nag_count((agent_dir / "prompt.txt").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    if session_id is None:
        row.error = "no session_id in stdout.jsonl"
        return row
    transcript = find_transcript(session_id, transcript_root)
    if transcript is None:
        row.error = f"no transcript for session {session_id} under {transcript_root}"
        return row
    with transcript.open(encoding="utf-8", errors="replace") as handle:
        servers, mcp_bytes, hook_bytes, nags = measure_transcript(handle)
    row.mcp_servers = sorted(set(servers) | set(init_servers))
    row.mcp_instruction_bytes = mcp_bytes
    row.hook_context_bytes = hook_bytes
    row.rag_nag_count += nags
    return row


def agent_dirs(artifact_dir: Path) -> Iterator[Path]:
    """The dir itself when it holds stdout.jsonl, else every descendant that does, in name order."""
    artifact_dir = Path(artifact_dir)
    if (artifact_dir / "stdout.jsonl").is_file():
        yield artifact_dir
        return
    for stdout in sorted(artifact_dir.rglob("stdout.jsonl")):
        yield stdout.parent


def render(rows: list[AgentInjection]) -> str:
    header = ("agent", "mcp_servers", "mcp_instruction_bytes", "hook_context_bytes", "rag_nag_count")
    lines = ["\t".join(header)]
    for row in rows:
        lines.append("\t".join((
            row.agent, "[" + ",".join(row.mcp_servers) + "]", str(row.mcp_instruction_bytes),
            str(row.hook_context_bytes), str(row.rag_nag_count),
        )) + (f"\terror={row.error}" if row.error else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument("--transcript-root", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    root = args.transcript_root or default_transcript_root()
    rows = [measure_agent(path, root) for path in agent_dirs(args.artifact_dir)]
    if not rows:
        print(f"no agent stdout.jsonl under {args.artifact_dir}", file=sys.stderr)
        return 2
    print(json.dumps([asdict(row) for row in rows], indent=2) if args.as_json else render(rows))
    return 1 if any(row.error for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
