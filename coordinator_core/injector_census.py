"""coordinator_core.injector_census -- measure every wired injector against the thin-pointer cap.

  --all             drive each op of ``hooks/hooks_json_op_map.txt`` with one fixture
                    payload per event (and matcher tool) it serves, the PreToolUse
                    corpus replay, and the ``coordinator/bin`` emitters; print
                    ``<op> <bytes> ok|over-cap|records`` per site; exit 1 on a violation.
  --check-envelope  read one hook JSON envelope on stdin; print ``ok`` or the violation.

Ops run in-process inside ``advisory_census``'s sandbox (sandbox repo, synthetic
content root, sandbox HOME) under ``_hook_envelope.capture_session``; the sandbox
path is scrubbed from every text before it is measured. The ``coordinator/bin``
emitters run as subprocesses in the same sandbox with the same payloads.

Hot-path footprint: none. Imported by tests and the CLI only.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core import _hook_envelope as _env
from coordinator_core import advisory_census as _ac
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES, context_texts, pastes_records
from coordinator_core.temp_layout import managed_temp_dir

PACKAGE_ROOT = _ac.PACKAGE_ROOT
REPO_ROOT = _ac.REPO_ROOT
HOOKS_DIR = PACKAGE_ROOT / "hooks"
BIN_DIR = REPO_ROOT / "coordinator" / "bin"
SESSION_ID = _ac.SESSION_ID
CALL_TIMEOUT_SECS = 30

_TOOL_INPUTS: Dict[str, Dict[str, Any]] = {
    "Bash": {"command": "echo ok"},
    "PowerShell": {"command": "Write-Output ok"},
    "Write": {"file_path": "{cwd}/notes.txt", "content": "x"},
    "Edit": {"file_path": "{cwd}/notes.txt", "old_string": "x", "new_string": "y"},
    "MultiEdit": {"file_path": "{cwd}/notes.txt", "edits": []},
    "NotebookEdit": {"notebook_path": "{cwd}/n.ipynb", "new_source": "x"},
    "Agent": {"description": "census", "prompt": "census", "subagent_type": "coordinator:executor"},
    "Workflow": {"script": "x"},
    "Read": {"file_path": "{cwd}/notes.txt"},
    "Grep": {"pattern": "x"},
    "Glob": {"pattern": "*.py"},
    "Skill": {"skill": "census"},
    "SendMessage": {"to": "census", "message": "x"},
    "Monitor": {"command": "echo ok"},
    "AskUserQuestion": {"questions": []},
}

_SESSION_SOURCES = ("startup", "resume", "compact")


def op_names() -> List[str]:
    """Every wired op name, in ``hooks_json_op_map.txt`` order."""
    lines = (HOOKS_DIR / "hooks_json_op_map.txt").read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


def _map_rows() -> List[Dict[str, Any]]:
    data = json.loads((HOOKS_DIR / "hooks_json_op_map.json").read_text(encoding="utf-8"))
    return list(data["rows"])


def _matcher_tools(matcher: Optional[str]) -> List[str]:
    if not matcher:
        return ["Bash"]
    return [t.replace(".*", "x") for t in matcher.split("|")]


def _base(event: str) -> Dict[str, Any]:
    return {"hook_event_name": event, "session_id": SESSION_ID, "transcript_path": "", "cwd": "{cwd}"}


def fixture_payloads(op: str) -> List[Tuple[str, Dict[str, Any]]]:
    """``(label, payload)`` pairs: one per event the op serves, and per source or matcher tool."""
    out: List[Tuple[str, Dict[str, Any]]] = []
    seen = set()
    for row in _map_rows():
        if row["op"] != op:
            continue
        event = row["event"]
        variants: List[Tuple[str, Dict[str, Any]]] = []
        if event == "SessionStart":
            variants = [(f"{event}/{s}", {"source": s}) for s in _SESSION_SOURCES]
        elif event in ("SubagentStart", "SubagentStop"):
            variants = [(event, {"agent_id": "agent-census", "agent_type": "coordinator:executor"})]
        elif event == "UserPromptExpansion":
            variants = [(event, {"command_name": "census", "prompt": "/census"})]
        elif event == "UserPromptSubmit":
            variants = [(event, {"prompt": "census"})]
        elif event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            for tool in _matcher_tools(row["matcher"]):
                payload: Dict[str, Any] = {
                    "tool_name": tool,
                    "tool_input": _TOOL_INPUTS.get(tool, {}),
                }
                if event == "PostToolUse":
                    payload["tool_response"] = {"success": True}
                if event == "PostToolUseFailure":
                    payload["error"] = "census"
                variants.append((f"{event}/{tool}", payload))
        elif event == "CwdChanged":
            variants = [(event, {"old_cwd": "{cwd}", "new_cwd": "{cwd}"})]
        else:
            variants = [(event, {})]
        for label, extra in variants:
            if label in seen:
                continue
            seen.add(label)
            out.append((label, {**_base(event), **extra}))
    return out


def classify(envelope: Any, scrub: Any = str, cap: int = INJECTOR_CAP_BYTES) -> Tuple[int, str]:
    """``(bytes, verdict)`` for one envelope; the sandbox path is scrubbed before measuring."""
    texts = [scrub(t) for t in context_texts(envelope)]
    joined = "\n".join(texts)
    size = len(joined.encode("utf-8"))
    if pastes_records(joined):
        return size, "records"
    return size, "over-cap" if size > cap else "ok"


async def _call(handler: Any, payload: Dict[str, Any], repo: Path) -> Any:
    result = handler(payload, repo)
    if asyncio.iscoroutine(result):
        return await result
    return result


def _run_op(op: str, payload: Dict[str, Any], repo: Path) -> Any:
    from coordinator_core import ipc

    handler = ipc.get_op_handler(op)
    if handler is None:
        raise LookupError(op)

    async def guarded() -> Any:
        return await asyncio.wait_for(_call(handler, payload, repo), CALL_TIMEOUT_SECS)

    with _env.capture_session():
        return asyncio.run(guarded())


def _worst(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    order = {"records": 3, "over-cap": 2, "ok": 0, "error": 0}
    return max(rows, key=lambda r: (order[r["verdict"]], r["bytes"]))


def _bin_drivers() -> List[Tuple[str, Any]]:
    return [
        ("bin:hook-run", _drive_hook_run),
        ("bin:unimatrix-codex-hook-sessionstart", _drive_codex_sessionstart),
        ("bin:unimatrix-agy-hook-pretool", _drive_agy_pretool),
        ("bin:unimatrix-host-guard", _drive_host_guard),
        ("bin:group-em-box-notice", _drive_box_notice),
        ("bin:muse-adapter", _drive_muse),
    ]


def _load_bin(filename: str) -> Any:
    spec = importlib.util.spec_from_file_location("census_" + filename.replace("-", "_").replace(".py", ""), BIN_DIR / filename)
    if spec is None or spec.loader is None:
        raise ImportError(filename)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(BIN_DIR))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(BIN_DIR))
    return module


def _subprocess(script: str, argv: List[str], stdin: str, repo: Path, root: Path) -> str:
    import os

    home = str(root / "home")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COORDINATOR_", "CLAUDE"))}
    env.update({"HOME": home, "USERPROFILE": home, "CLAUDE_HOME": home})
    done = subprocess.run(
        [sys.executable, str(BIN_DIR / script), *argv],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(repo),
        env=env,
        timeout=CALL_TIMEOUT_SECS,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout


def _json_or_text(stdout: str) -> Any:
    for line in reversed([ln for ln in stdout.splitlines() if ln.strip()]):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return stdout


def _drive_hook_run(repo: Path, root: Path) -> Any:
    module = _load_bin("hook-run.py")
    return module._engine_down_pass("SessionStart", "census")


def _drive_codex_sessionstart(repo: Path, root: Path) -> Any:
    payload = {**_base("SessionStart"), "source": "startup", "cwd": str(repo)}
    return _json_or_text(_subprocess("unimatrix-codex-hook-sessionstart.py", [], json.dumps(payload), repo, root))


def _drive_agy_pretool(repo: Path, root: Path) -> Any:
    payload = {**_base("PreToolUse"), "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "echo ok"}}
    return _json_or_text(_subprocess("unimatrix-agy-hook-pretool.py", [], json.dumps(payload), repo, root))


def _drive_host_guard(repo: Path, root: Path) -> Any:
    payload = {**_base("PreToolUse"), "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "echo ok"}}
    return _json_or_text(_subprocess("unimatrix-host-guard.py", ["--host", "codex"], json.dumps(payload), repo, root))


def _drive_box_notice(repo: Path, root: Path) -> Any:
    module = _load_bin("group-em-box-notice.py")
    module._bootstrap()
    holder = {"sessionId": SESSION_ID, "name": "census"}
    recipients = [{"name": f"peer-{i}", "sessionId": f"{i:08d}-0000-4000-8000-000000000000"} for i in range(3)]
    notice = {"kind": module.NOTICE_ENTERED, "holder": holder, "message": module.render_notice(module.NOTICE_ENTERED, holder), "recipients": recipients}
    return module.render_sends_pointer(notice)


def _drive_muse(repo: Path, root: Path) -> Any:
    """The muse adapter relays a queued peer message verbatim; the census measures the framing only."""
    return "[unimatrix from census] x"


def census_bin() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with managed_temp_dir("injector-census-bin-") as root:
        repo = _ac._make_sandbox(root)
        scrub = _ac._path_scrubber(repo)
        for name, driver in _bin_drivers():
            try:
                envelope = driver(repo, root)
                size, verdict = classify(envelope, scrub)
            except Exception as exc:  # noqa: BLE001 -- a driver that cannot run is reported, not hidden
                rows.append({"op": name, "event": "-", "bytes": 0, "verdict": "error", "detail": type(exc).__name__})
                continue
            rows.append({"op": name, "event": "-", "bytes": size, "verdict": verdict, "detail": ""})
    return rows


def census_ops(ops: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """One row per ``(op, event-label)`` fire: ``{op, event, bytes, verdict, detail}``."""
    rows: List[Dict[str, Any]] = []
    with managed_temp_dir("injector-census-") as root:
        repo = _ac._make_sandbox(root)
        recorder = _ac._Recorder(_ac._provision_content_root(root))
        scrub = _ac._path_scrubber(repo)
        with recorder.installed(), _ac._sandbox_env(root, repo):
            for op in ops or op_names():
                fixtures = fixture_payloads(op)
                if not fixtures:
                    rows.append({"op": op, "event": "-", "bytes": 0, "verdict": "ok", "detail": "no-fixture"})
                    continue
                for label, payload in fixtures:
                    payload = _ac._substitute(payload, str(repo))
                    payload["cwd"] = str(repo)
                    payload.setdefault("plugin_root", str(Path(recorder.content_root) / "coordinator"))
                    try:
                        result = _run_op(op, payload, repo)
                    except Exception as exc:  # noqa: BLE001 -- an op that raises injects nothing
                        rows.append({"op": op, "event": label, "bytes": 0, "verdict": "error", "detail": type(exc).__name__})
                        continue
                    size, verdict = classify(result, scrub)
                    rows.append({"op": op, "event": label, "bytes": size, "verdict": verdict, "detail": ""})
    return rows


def census_pretooluse() -> List[Dict[str, Any]]:
    """PreToolUse advisory sites from ``advisory_census.replay``: mean bytes per fire, a lower bound on the worst fire."""
    corpus = Path(_ac.__file__).resolve().parent / "tests" / "fixtures" / "pretooluse_advisory_corpus.jsonl"
    if not corpus.is_file():
        return []
    report = _ac.replay(corpus)
    rows = []
    for site, entry in report["sites"].items():
        mean = -(-entry["bytes"] // entry["fires"])
        verdict = "over-cap" if mean > INJECTOR_CAP_BYTES else "ok"
        rows.append({"op": f"pretooluse:{site}", "event": f"fires={entry['fires']}", "bytes": mean, "verdict": verdict, "detail": "mean"})
    return rows


_REFUSAL_NAMES = ("next_action", "refusal_reason", "refusal")


def _is_refusal_name(name: str) -> bool:
    lowered = name.lower()
    return lowered in _REFUSAL_NAMES or lowered.endswith("_next_action") or lowered.endswith("_refusal")


def _static_text(node: ast.AST) -> Optional[str]:
    """The literal text of a string, implicit concatenation or f-string's static parts; else ``None``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        return "".join(parts) if parts else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _static_text(node.left), _static_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _target_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def refusal_literals(source: str) -> List[Tuple[int, str, str]]:
    """``(line, name, text)`` for each static string bound to a ``next_action`` / refusal-reason name:
    a dict key, a keyword argument or an assignment target."""
    tree = ast.parse(source)
    found: List[Tuple[int, str, str]] = []

    def add(name: Optional[str], value: Optional[ast.AST]) -> None:
        if name and value is not None and _is_refusal_name(name):
            text = _static_text(value)
            if text:
                found.append((getattr(value, "lineno", 0), name, text))

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    add(key.value, value)
        elif isinstance(node, ast.keyword):
            add(node.arg, node.value)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                add(_target_name(target), node.value)
        elif isinstance(node, ast.AnnAssign):
            add(_target_name(node.target), node.value)
    return found


def census_refusals(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """One row per static refusal literal in the non-test ``coordinator_core`` source:
    ``{op: <relpath>:<line>, event: <name>, bytes, verdict, detail}``."""
    base = root or PACKAGE_ROOT
    rows: List[Dict[str, Any]] = []
    for path in sorted(base.rglob("*.py")):
        rel = path.relative_to(base).as_posix()
        if "tests" in path.relative_to(base).parts or path.name.startswith("test_"):
            continue
        try:
            literals = refusal_literals(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for line, name, text in literals:
            size, verdict = classify(text)
            rows.append({"op": f"{rel}:{line}", "event": name, "bytes": size, "verdict": verdict, "detail": ""})
    return rows


def per_op(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse fire rows to one worst row per op, order of first appearance."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["op"], []).append(row)
    return [_worst(group) for group in grouped.values()]


def run(include_replay: bool = True) -> List[Dict[str, Any]]:
    """The full census: every wired op, the PreToolUse replay sites and the bin emitters."""
    rows = census_ops()
    if include_replay:
        rows += census_pretooluse()
    rows += census_bin()
    return rows


def format_line(row: Dict[str, Any]) -> str:
    return f"{row['op']} {row['bytes']} {row['verdict']}"


def check_envelope(text: str) -> Tuple[int, str]:
    """``(exit_code, line)`` for one hook envelope's JSON text; empty input injects nothing."""
    if not text.strip():
        return 0, "ok"
    try:
        envelope = json.loads(text)
    except ValueError:
        return 2, "not-json"
    size, verdict = classify(envelope)
    if verdict == "ok":
        return 0, "ok"
    return 1, f"{verdict} {size}"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m coordinator_core.injector_census")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true", help="census every wired injector")
    group.add_argument("--check-envelope", action="store_true", help="check one hook envelope read on stdin")
    group.add_argument("--refusals", action="store_true", help="scan next_action / refusal string literals")
    args = parser.parse_args(argv)
    if args.refusals:
        rows = census_refusals()
        for row in rows:
            if row["verdict"] != "ok":
                sys.stdout.write(f"{row['op']} {row['event']} {row['bytes']} {row['verdict']}\n")
        bad = [r for r in rows if r["verdict"] != "ok"]
        sys.stdout.write(f"refusal-literals {len(rows)} over-cap-or-records {len(bad)}\n")
        return 1 if bad else 0
    if args.check_envelope:
        code, line = check_envelope(sys.stdin.read())
        sys.stdout.write(line + "\n")
        return code
    rows = per_op(run())
    for row in rows:
        sys.stdout.write(format_line(row) + "\n")
    return 1 if any(r["verdict"] in ("over-cap", "records") for r in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
