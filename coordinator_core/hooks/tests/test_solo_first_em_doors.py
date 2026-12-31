"""Door test: an EM main-thread session with no live engine run gets no engine-ask text, nag or deny,
except the reminder on the fifth code edit in a row and the pause from the tenth.

Ops run through `python -m coordinator_core.invoke` with COORDINATOR_WARM=0, so this tree answers.
Two controls stay green: the live-run advisory and the size-stage write judgement.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from coordinator_core import launch_records
from coordinator_core.testing import git_setup
from coordinator_core.hooks.support import turn_intent
from coordinator_core.host_hooks import session_context

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHECKOUT = Path(__file__).absolute().parents[3]
ENGINE_MARKS = ("engine-ask", "engine_ask.submit", "[em-code-dispatch nudge]", "[em-turn-budget]")
AGENT = "a1b2c3d4e5f60718"
RUN_ID = "ask-20261016T000000-abcdef"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root, check=True, capture_output=True, creationflags=_NO_WINDOW,
    )


class Door:
    """A temp git repo, a long pre-fire transcript and an isolated environment for one session."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "repo"
        self.sid = str(uuid.uuid4())
        for name in ("repo/pkg", "tmpdir", "home", "settings"):
            (base / name).mkdir(parents=True)
        for i in range(12):
            (self.root / "pkg" / f"mod{i}.py").write_text(f"VALUE_{i} = 0\n", encoding="utf-8")
        _git(self.root, "init", "-q")
        _git(self.root, "add", "pkg")
        _git(self.root, "commit", "-qm", "seed")
        self.transcript = base / f"{self.sid}.jsonl"
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in self._records()), encoding="utf-8")
        marker_dir = turn_intent.session_dir(str(self.root / ".git"), self.sid)
        assert turn_intent.write_role_marker(marker_dir, self.sid)

        keep = {"COORDINATOR_ENGINE_ROOT", "COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH"}
        self.env = {
            k: v for k, v in os.environ.items()
            if k in keep or not k.startswith(("COORDINATOR_", "CLAUDE", "CODEX"))
        }
        self.env.update(
            COORDINATOR_WARM="0",
            COORDINATOR_SETTINGS_HOME=str(base / "settings"),
            HOME=str(base / "home"),
            USERPROFILE=str(base / "home"),
            TMPDIR=str(base / "tmpdir"),
            TEMP=str(base / "tmpdir"),
            TMP=str(base / "tmpdir"),
            PYTHONPATH=str(CHECKOUT),
        )

    def _records(self):
        for turn in range(30):
            yield {"type": "user", "message": {"role": "user", "content": f"Change value {turn} in pkg."}}
            for i, name in enumerate(("Read", "Grep")):
                tool_input = {"file_path": str(self.root / "pkg" / "mod0.py")} if name == "Read" else {
                    "pattern": "VALUE", "path": str(self.root / "pkg")}
                yield {"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"toolu_{turn}_{i}", "name": name, "input": tool_input}]}}

    def python(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, *args], cwd=self.root, env=self.env, input=stdin,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            creationflags=_NO_WINDOW,
        )

    def invoke(self, op: str, payload: dict) -> dict:
        proc = self.python("-m", "coordinator_core.invoke", op, "--params-file", "-", stdin=json.dumps(payload))
        assert proc.stdout.strip(), f"{op}: no answer (exit {proc.returncode}): {proc.stderr}"
        return json.loads(proc.stdout)

    def payload(self, event: str = "PreToolUse", **extra) -> dict:
        return {
            "hook_event_name": event,
            "session_id": self.sid,
            "cwd": str(self.root),
            "transcript_path": str(self.transcript),
            **extra,
        }

    def launch_dir(self) -> Path:
        proc = self.python("-c", "from coordinator_core.temp_layout import managed_tempdir; print(managed_tempdir())")
        assert proc.returncode == 0, proc.stderr
        return Path(proc.stdout.strip())


@pytest.fixture
def door(tmp_path: Path) -> Door:
    return Door(tmp_path)


def _assert_silent(answer: object, what: str) -> None:
    text = json.dumps(answer)
    found = [m for m in ENGINE_MARKS if m in text]
    assert not found, f"{what}: engine-first text {found}: {text}"
    assert '"permissionDecision": "deny"' not in text, f"{what}: denied: {text}"


def _result(envelope: dict, what: str) -> object:
    assert "result" in envelope, f"{what}: op did not answer: {envelope}"
    return envelope["result"]


def test_write_door_reminds_on_the_fifth_hand_edit_and_pauses_from_the_tenth(door: Door) -> None:
    for i in range(12):
        path = door.root / "pkg" / f"mod{i}.py"
        old = f"VALUE_{i} = 0\n"
        new = old + "".join(f"\n\ndef step_{i}_{n}(x):\n    return x + {n}\n" for n in range(3))
        payload = door.payload(
            tool_name="Edit", tool_use_id=f"toolu_w{i}",
            tool_input={"file_path": str(path), "old_string": old, "new_string": new},
        )
        answer = _result(door.invoke("hooks.preuse_write_dispatch", payload), "write")
        text = json.dumps(answer)
        if i >= 9:
            assert "Code edits paused: 10 in a row without an engine submission" in text, text
            assert '"permissionDecision": "deny"' in text, text
            continue
        if i == 4:
            assert "Code edits: 5 in a row without an engine submission" in text, text
            assert "permissionDecision" not in text, text
        else:
            _assert_silent(answer, f"edit {i}")
        path.write_text(new, encoding="utf-8")


def test_search_door_is_silent_past_the_exploration_bar(door: Door) -> None:
    for i in range(12):
        if i % 2:
            tool, tool_input = "Grep", {"pattern": f"VALUE_{i}", "path": str(door.root / "pkg")}
        else:
            tool, tool_input = "Read", {"file_path": str(door.root / "pkg" / f"mod{i}.py")}
        payload = door.payload(tool_name=tool, tool_input=tool_input, tool_use_id=f"toolu_s{i}")
        _assert_silent(_result(door.invoke("hooks.preuse_search_dispatch", payload), "search"), f"{tool} {i}")


def test_shell_door_is_silent_for_heredoc_product_writes(door: Door) -> None:
    body = "".join(f"V{n} = {n}\n" for n in range(20))
    for i in range(3):
        command = f"cat > pkg/mod{i}.py <<'EOF'\n{body}EOF"
        payload = door.payload(tool_name="Bash", tool_input={"command": command}, tool_use_id=f"toolu_b{i}")
        _assert_silent(_result(door.invoke("hooks.preuse_bash_dispatch", payload), "shell"), f"heredoc {i}")


@pytest.mark.parametrize("reviewer", ["coordinator:code-reviewer", "coordinator:staff-eng"])
def test_a_reviewer_started_by_hand_after_solo_edits_is_not_refused(door: Door, reviewer: str) -> None:
    (door.root / "pkg" / "mod0.py").write_text("VALUE_0 = 1\n", encoding="utf-8")
    start = door.payload(tool_name="Agent", tool_use_id="toolu_r0", tool_input={
        "subagent_type": reviewer, "description": "Review the pkg change",
        "prompt": "Review the uncommitted change to pkg/mod0.py. Report each finding with its file and line."})
    _assert_silent(_result(door.invoke("hooks.preuse_agent_dispatch", start), "agent"), f"start {reviewer}")
    own = {"agent_id": AGENT, "agent_type": reviewer}
    diff = door.payload(tool_name="Bash", tool_use_id="toolu_r1", tool_input={"command": "git diff -- pkg/mod0.py"}, **own)
    _assert_silent(_result(door.invoke("hooks.preuse_bash_dispatch", diff), "shell"), f"{reviewer} git diff")
    read = door.payload(tool_name="Read", tool_use_id="toolu_r2",
                        tool_input={"file_path": str(door.root / "pkg" / "mod0.py")}, **own)
    _assert_silent(_result(door.invoke("hooks.preuse_search_dispatch", read), "search"), f"{reviewer} Read")


def test_user_prompt_has_no_submit_op_and_no_engine_text(door: Door) -> None:
    prompt = door.payload("UserPromptSubmit", prompt="Change the value in pkg/mod0.py.")
    gone = door.invoke("hooks.em_submit_injection", prompt)
    assert "error" in gone, f"hooks.em_submit_injection is still a registered op: {gone}"
    _assert_silent(_result(door.invoke("hooks.dispatch_event", prompt), "prompt"), "UserPromptSubmit")


_ADAPTER_STUB = "def is_unreal(payload):\n    return False\n\n\ndef render_context(payload, role, route):\n    return 'stub'\n"


@pytest.mark.parametrize("family", [None, "codex", "agy"])
def test_session_start_names_no_engine_route(tmp_path: Path, family) -> None:
    adapter = tmp_path / "plugin" / "hooks" / "scripts" / "codex-session-context.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text(_ADAPTER_STUB, encoding="utf-8")
    payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": str(uuid.uuid4())}
    out = session_context.context(
        payload, {}, plugin_root=tmp_path / "plugin", observed={"native_main": True}, family=family,
    )
    assert "stub" in out["hookSpecificOutput"]["additionalContext"]
    _assert_silent(out, f"SessionStart {family}")


def _record_launch(door: Door, **record) -> Path:
    path = Path(launch_records.record_path(str(door.launch_dir()), door.sid, "task1"))
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_control_a_path_a_live_run_declares_is_still_advised(door: Door) -> None:
    run_dir = door.root / "state" / "warp" / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": ["pkg/mod0.py"]}], "doc_writes": []}), encoding="utf-8")
    _record_launch(door, run_id="wf_live", scriptPath=str(run_dir.parent / f"{RUN_ID}.workflow.mjs"))
    payload = door.payload(
        tool_name="Edit",
        tool_input={"file_path": str(door.root / "pkg" / "mod0.py"),
                    "old_string": "VALUE_0 = 0\n", "new_string": "VALUE_0 = int('1')\n"},
    )
    answer = json.dumps(_result(door.invoke("hooks.preuse_write_dispatch", payload), "live run"))
    assert "A live run owns this path" in answer, answer


def test_control_a_size_stage_spawn_write_is_still_judged(door: Door) -> None:
    script = door.root / "scratch" / f"{RUN_ID}.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("export const meta = {}\n", encoding="utf-8")
    mint = (
        "import sys; from pathlib import Path; from coordinator_core.ops.dispatch_emit import run_token; "
        "run_token.mint(Path.cwd(), sys.argv[1], sys.argv[2], session_id=sys.argv[3])"
    )
    minted = door.python("-c", mint, RUN_ID, str(script), door.sid)
    assert minted.returncode == 0, minted.stderr
    spawns = door.base / door.sid / "subagents" / "workflows" / "wf_run"
    spawns.mkdir(parents=True)
    (spawns / f"agent-{AGENT}.jsonl").write_text("", encoding="utf-8")
    _record_launch(door, scriptPath=str(script), transcript_dir=str(spawns), fired_at=1.0)
    payload = door.payload(
        tool_name="Edit", agent_id=AGENT, transcript_path=str(door.base / f"{door.sid}.jsonl"),
        tool_input={"file_path": str(door.root / "pkg" / "mod0.py"),
                    "old_string": "VALUE_0 = 0\n", "new_string": "VALUE_0 = int('1')\n"},
    )
    answer = json.dumps(_result(door.invoke("hooks.preuse_write_dispatch", payload), "size stage"))
    assert "Size stage: change no file but the sizing" in answer, answer
