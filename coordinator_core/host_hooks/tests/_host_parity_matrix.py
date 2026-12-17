"""Host-parity matrix: six host families x seven seams, one payload builder and one driver per seam.

`cells()` answers which (seam, family) pairs must hold. Every driver builds its world in `tmp_path`
(a hand-built git repo, monkeypatched settings home and data roots) and returns an observation the test
asserts on. Non-claude families are driven through `shim.decide`; claude through the Claude write chain.
"""
from __future__ import annotations

import hashlib
import json
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

FAMILIES = ("claude", "codex", "grok", "agy", "mistral", "muse")
SEAMS = {
    "S1": "session-start-orientation",
    "S2": "guard-seam-fires",
    "S3": "native-spawn-to-assignment-advisory",
    "S4-em": "worker-vs-em-classification, EM leg",
    "S4-exec": "worker-vs-em-classification, engine-fired executor leg",
    "S4-exec-bare": "worker-vs-em-classification, muse executor with no registry row (the recorded 2026-12-08 shape)",
    "S5": "run-usage-ledger-mapping",
    "S6": "peer-messaging",
    "S7": "engine-ask-submit-admitted-from-em",
}
NUDGE = "No sizing this session."
GOAL_TURN = "/goal fix the parser"
PARENT_SID = "00000000-0000-4000-8000-0000000000aa"
#: Registry provider name per family (vibe registers as `mistral`); claude has its own registry.
_NATIVE_SID_ENV = {"codex": "CODEX_THREAD_ID", "grok": "GROK_SESSION_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID",
                   "mistral": "VIBE_SESSION_ID", "muse": "MUSE_SESSION_ID"}
HOST_ENV = (
    "COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER",
    "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
    *_NATIVE_SID_ENV.values(), "CODEX_SESSION_ID", "AGY_SESSION_ID",
)


def cells() -> list:
    """Every (cell id, seam, family) the matrix pins: 8 seam legs x 6 families, plus the muse-only bare-executor leg."""
    return [(f"{seam}/{family}", seam, family) for seam in SEAMS for family in FAMILIES
            if seam != "S4-exec-bare" or family == "muse"]


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    path = git / "objects" / sha[:2] / sha[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return sha


def make_repo(root: Path, committed: bool = False) -> Path:
    """A hand-built git repo holding `pkg/parser.py`; `committed=False` leaves HEAD unborn, so no XS lane can open."""
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    text = "def parse(x):\n    return x\n"
    (root / "pkg").mkdir()
    (root / "pkg" / "parser.py").write_text(text)
    if committed:
        pkg = _obj(git, "tree", b"100644 parser.py\0" + bytes.fromhex(_obj(git, "blob", text.encode())))
        tree = _obj(git, "tree", b"40000 pkg\0" + bytes.fromhex(pkg))
        sha = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
        (git / "refs" / "heads" / "main").write_text(sha + "\n")
    return root


def _plus(text: str) -> str:
    return "\n".join("+" + line for line in text.splitlines())


def payload(family: str, kind: str, sid: str, cwd: str, *, path: str = "", command: str = "", worker: bool = False) -> dict:
    """One host-shaped hook payload. `kind`: `edit`, `bash`, `spawn`. `worker` adds the host's own subagent marker."""
    old, new = "    return x\n", "    return normalize(x).strip()\n"
    if kind == "spawn":
        name = {"claude": "Agent", "codex": "spawn_agent", "grok": "spawn_subagent", "agy": "invoke_subagent",
                "mistral": "agents.spawn", "muse": "spawn_agent"}[family]
        args = {"message": "do the thing"}
        if family == "agy":
            return {"conversationId": sid, "workspacePaths": [cwd], "toolCall": {"name": name, "args": args}}
        event = "pre_tool" if family == "mistral" else "PreToolUse"
        return {"hook_event_name": event, "session_id": sid, "cwd": cwd, "tool_name": name, "tool_input": args}
    if family == "agy":
        call = ({"name": "run_command", "args": {"CommandLine": command}} if kind == "bash" else
                {"name": "edit_file", "args": {"TargetFile": path, "Target": old, "Replacement": new}})
        out = {"conversationId": sid, "workspacePaths": [cwd], "toolCall": call}
        if worker:
            out["agentId"] = "sub-1"
        return out
    if kind == "bash":
        name = {"claude": "Bash", "codex": "exec_command", "grok": "run_command", "mistral": "bash", "muse": "bash"}[family]
        tool_input: dict[str, Any] = {"command": command}
    elif family == "codex":
        name = "apply_patch"
        tool_input = {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n-{old.rstrip(chr(10))}\n{_plus(new)}\n*** End Patch"}
    elif family == "claude":
        name, tool_input = "Edit", {"file_path": path, "old_string": old, "new_string": new}
    elif family == "grok":
        name, tool_input = "edit_file", {"file_path": path, "old_string": old, "new_string": new}
    elif family == "mistral":
        name, tool_input = "file_system.edit", {"file_path": path, "old_string": old, "new_string": new}
    else:
        name, tool_input = "edit_file", {"path": path, "find": old, "replace": new}
    out = {"hook_event_name": "pre_tool" if family == "mistral" else "PreToolUse", "session_id": sid, "cwd": cwd,
           "tool_name": name, "tool_input": tool_input}
    if worker:
        if family in ("claude", "codex"):
            out["agent_id"] = "sub-1"
        elif family == "grok":
            out["subagentType"] = "executor"
        elif family == "mistral":
            out["parent_session_id"] = "parent-1"
    return out


def drive(family: str, pay: dict) -> str:
    """The family's answer text for one PreToolUse payload: claude through its write/shell chain, the rest through `shim.decide`."""
    if family == "claude":
        from coordinator_core.bash_guards.dispatch import evaluate_payload_json
        from coordinator_core.write_guards import nudge_em_code_dispatch as write_guard

        if pay["tool_name"] == "Bash":
            return json.dumps(evaluate_payload_json(json.dumps(pay)), default=str)
        if pay["tool_name"] == "Agent":
            from coordinator_core.host_hooks import tool_policy

            return json.dumps(tool_policy.evaluate({**pay, "host": "claude"}), default=str)
        result = write_guard.check(pay)
        return json.dumps(result, default=str) if result else ""
    from coordinator_core.host_hooks import shim

    return json.dumps(shim.decide(family, pay), default=str)


def seed_goal_turn(hub: Path, sid: str) -> None:
    """Record `/goal fix the parser` as the session's only PM turn, so an unsized write is a goal session's."""
    from coordinator_core.ops import baton_pm_turns

    (hub / sid).mkdir(parents=True, exist_ok=True)
    assert baton_pm_turns.append_turn(GOAL_TURN, session_id=sid)["ok"]


def _fake_host(name: str, argv: list, pid: int) -> Any:
    return SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(argv), create_time=lambda: 1700000000.0,
                           is_running=lambda: True)


#: argv of the family's interactive EM launch and of its engine-fired headless worker, as the registry classifies them.
_LAUNCH_ARGV = {
    "grok": (["grok"], ["grok", "-p", "task"]),
    "agy": (["agy"], ["agy", "-p", "task"]),
    "mistral": (["vibe"], ["vibe", "--prompt-file", "p.txt"]),
    "muse": (["muse-bin-1.2.3", "--contributor-mode", "off"], ["muse-bin-1.2.3", "exec", "task"]),
}


def register_session(family: str, sid: str, cwd: Path, *, worker: bool, monkeypatch, parent: str = "") -> dict:
    """Write the family's SessionStart registry row through `host_session_registry.register_current` with a faked host process."""
    from coordinator_core.session import host_session_registry as registry

    env = {"COORDINATOR_PARENT_SESSION_ID": parent} if parent else {}
    start = {"session_id": sid, "cwd": str(cwd), "hook_event_name": "SessionStart", "source": "startup"}
    if family == "claude":
        return registry.register_claude_current({**start, "provider": "claude"})
    if family == "codex":
        import psutil

        argv = ["codex", "exec", "task"] if worker else ["codex"]
        host = _fake_host("codex", argv, 701)
        monkeypatch.setattr(psutil, "Process", lambda pid=None: SimpleNamespace(
            parents=lambda: [host], create_time=lambda: 1700000000.0, is_running=lambda: True))
        return registry.register_current({**start, "provider": "codex"}, env=env)
    argv = _LAUNCH_ARGV[family][1 if worker else 0]
    return registry.register_current({**start, "provider": family}, env=env,
                                     host_process=_fake_host(argv[0], argv, 702))


def usage_stream(family: str, tmp: Path) -> tuple:
    """(path, backend) of a minimal usage-bearing stdout in the family's recorded event shape."""
    sid = "00000000-0000-4000-8000-000000000002"
    fixtures = Path(__file__).resolve().parents[2] / "codex_runner" / "tests" / "fixtures"
    path = tmp / f"{family}-stdout.jsonl"
    if family == "muse":
        return fixtures / "muse-exec.jsonl", "muse"
    if family == "mistral":
        export = tmp / "vibe-export"
        export.mkdir()
        (export / "export.json").write_bytes((fixtures / "vibe-export.json").read_bytes())
        path.write_bytes((fixtures / "vibe-streaming.jsonl").read_bytes())
        return path, "mistral"
    if family == "codex":
        return fixtures / "execute_run.jsonl", "codex"
    usage = {"input_tokens": 1000, "output_tokens": 50}
    if family == "claude":
        rows = [{"type": "result", "session_id": sid, "usage": usage}]
    elif family == "grok":
        rows = [{"type": "usage", "sessionId": sid, "usage": usage}]
    else:
        rows = [{"event": "result", "conversation_id": sid, "result": {"status": "SUCCESS", "usage": usage}}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path, family


def peer_send_command() -> str:
    return "unimatrix-send --to peer-1 --message 'status check'"


def engine_ask_env(family: str, sid: str) -> dict:
    """The environment the family's EM session carries when it invokes `coordinator-invoke engine_ask.submit`."""
    if family == "claude":
        return {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": sid, "COORDINATOR_SESSION_ID": sid}
    return {_NATIVE_SID_ENV[family]: sid, "COORDINATOR_SESSION_ID": sid}


def clear_host_env(monkeypatch) -> None:
    for key in HOST_ENV:
        monkeypatch.delenv(key, raising=False)


def worker_env(family: str, monkeypatch) -> None:
    """Muse's engine-fired executor names its parent through the process env; other families mark the payload itself."""
    if family == "muse":
        monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", PARENT_SID)
        monkeypatch.setenv("MUSE_SESSION_ID", PARENT_SID)
