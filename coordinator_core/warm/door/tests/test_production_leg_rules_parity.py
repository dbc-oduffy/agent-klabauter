"""The door's `door_leg_rules[]` equals PRODUCTION_LEG_RULES, and `door_when_applies` answers each rule case.

The C rows are read from door_core.c with a regex and compared field by field, in order. The evaluator
runs through the selftest binary's `--when-applies <legs>` mode, which feeds stdin to `door_when_applies`,
with the EM-session variables cleared so the probes see only the fixture's files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_LEDGER, PRODUCTION_LEG_RULES
from coordinator_core.warm.tests.door_test_support import DOOR_CORE_C
from coordinator_core.win_portability import no_console_creationflags

_DOOR_DIR = Path(__file__).resolve().parents[1]
_ROW = re.compile(r'\{\s*((?:"[^"]*"\s*,\s*){5}"[^"]*")\s*\}\s*,')
_STR = re.compile(r'"([^"]*)"')
_SPAWN = "guard-runaway-spawn"
_MERGE = "guard-git-merge-dirty-tree"
_EM = "em-presubmit-advisory"
_SPLIT = "postuse-split-readme-autosync"
_CLEARED_ENV = ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "GIT_DIR", "GIT_COMMON_DIR")


def _c_rows() -> list[tuple[str, ...]]:
    source = DOOR_CORE_C.read_text(encoding="utf-8")
    table = re.search(r"door_leg_rules\[\]\s*=\s*\{(.*?)\n\};", source, re.DOTALL)
    assert table, "door_leg_rules[] not found in door_core.c"
    return [tuple(_STR.findall(row)) for row in _ROW.findall(table.group(1))]


def test_the_c_rows_equal_the_python_rows_field_by_field_and_in_order():
    python_rows = [
        (r.leg, r.events, r.tools, r.field, r.needles, r.probe) for r in PRODUCTION_LEG_RULES
    ]
    assert _c_rows() == python_rows


def test_the_c_rows_cover_exactly_the_reason_only_legs():
    reason_only = {leg for leg, entry in PRODUCTION_LEG_LEDGER.items() if entry.reason is not None}
    ruled = {row[0] for row in _c_rows()}
    assert {leg for leg in PRODUCTION_LEG_LEDGER if any(fnmatchcase(leg, rule) for rule in ruled)} == reason_only
    assert not [rule for rule in ruled if not any(fnmatchcase(leg, rule) for leg in reason_only)]


@pytest.fixture(scope="module")
def applies(tmp_path_factory):
    compiler = next((shutil.which(c) for c in ("cc", "clang", "gcc") if shutil.which(c)), None)
    if compiler is None or os.name == "nt":
        pytest.skip("no POSIX C compiler")
    exe = tmp_path_factory.mktemp("selftest") / "door_core_selftest"
    subprocess.run(
        [compiler, "-O2", "-std=c11", "-o", str(exe), str(_DOOR_DIR / "door_core_selftest.c"),
         str(_DOOR_DIR / "door_core.c")],
        check=True, capture_output=True, **no_console_creationflags(),
    )
    base = {k: v for k, v in os.environ.items() if k not in _CLEARED_ENV}

    def run(legs: str, payload, env: dict | None = None) -> int:
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        proc = subprocess.run(
            [str(exe), "--when-applies", legs], input=data, capture_output=True, timeout=30,
            env={**base, **(env or {})}, **no_console_creationflags(),
        )
        assert proc.returncode == 0, proc.stderr
        return int(proc.stdout.decode().strip())

    return run


def _call(tool: str, tool_input: dict, event: str = "PreToolUse", **extra) -> dict:
    return {"hook_event_name": event, "tool_name": tool, "tool_input": tool_input, **extra}


def _bash(command: str, tool: str = "Bash") -> dict:
    return _call(tool, {"command": command})


_STATELESS = [
    (_SPAWN, _bash("ls -la"), 0),
    (_SPAWN, _bash("git status"), 0),
    (_SPAWN, _bash("python3 x.py"), 1),
    (_SPAWN, _bash("nohup ./a &"), 1),
    (_SPAWN, _bash("git gc"), 1),
    (_SPAWN, _bash('g"it" g"c"'), 1),
    (_SPAWN, _bash("bash -c 'python x.py'"), 1),
    (_SPAWN, _bash("powershell -EncodedCommand AAAA", "PowerShell"), 1),
    (_SPAWN, _bash("echo aGk= | base64 -d | sh"), 1),
    (_MERGE, _bash("git log"), 0),
    (_MERGE, _bash("git merge x"), 1),
    (_MERGE, _bash("g`it me^rge x"), 1),
    ("pretooluse-config-abs-path-guard", _call("Edit", {"file_path": "/r/a.py"}), 0),
    ("pretooluse-config-abs-path-guard", _call("Edit", {"file_path": "/r/a.local.toml"}), 1),
    ("guard-p4-no-submit-mcp", _call("mcp__example_game_repo__spawn_actor", {}), 0),
    ("guard-p4-no-submit-mcp", _call("mcp__example_game_repo__source_control_submit", {}), 1),
    ("guard-p4-no-submit-mcp", _call("mcp__p4__execute_python_code", {"code": "print(1)"}), 0),
    ("guard-p4-no-submit-mcp", _call("mcp__p4__execute_python_code", {"code": "p4 submit"}), 1),
    (_SPAWN, _call("Bash", {}), 1),
    (_SPAWN, _call("Bash", {"command": 7}), 1),
    (_SPAWN, _call("Read", {}), 0),
    (_SPAWN, _call("Bash", {"command": "ls"}, hook_event_name=None), 1),
    ("block-unharvested-canvas-dispatch", _call("Agent", {"prompt": "hello"}), 0),
    ("block-unharvested-canvas-dispatch", _call("Agent", {"prompt": "see claude.ai/artifact/x"}), 1),
    ("block-unharvested-canvas-dispatch", _call("Workflow", {"scriptPath": "a.js"}), 1),
    ("guard-loop-arming-cadence", _call("Skill", {"skill": "loop"}), 1),
    ("guard-loop-arming-cadence", _call("Skill", {"skill": "loop"}, agent_id="a1"), 0),
    ("guard-loop-arming-cadence", _call("Skill", {"skill": "commit"}), 0),
    ("guard-loop-arming-cadence", _call("CronCreate", {}), 1),
    ("guard-loop-arming-cadence", _call("CronCreate", {}, agent_id="a1"), 0),
    ("guard-corpus-first", _call("WebSearch", {}), 1),
    ("guard-corpus-first", _call("Workflow", {"topic": "research the thing"}), 1),
    ("guard-corpus-first", _call("Workflow", {"scriptPath": "a.js"}), 0),
    ("guard-corpus-first", _call("mcp__x__Project_Semantic_Search", {}), 1),
    ("guard-corpus-first", _call("websearch", {}), 0),
    ("guard-corpus-first", _call("WebSearch", {}, event="PostToolUse"), 0),
    ("example_retrieval_repo_abort_banner", _call("mcp__project-rag__project_file", {}, event="PostToolUseFailure"), 1),
    ("example_retrieval_repo_abort_banner", _call("Read", {}, event="PostToolUse"), 0),
    ("renamed_repo_abort_banner", _call("Read", {}, event="PostToolUse"), 0),
    ("postuse-sendmessage-unimatrix-route", _call("SendMessage", {}, event="PostToolUse"), 1),
    ("postuse-sendmessage-unimatrix-route", _call("SendMessage", {}, event="PostToolUse", agent_id="a1"), 0),
]


@pytest.mark.parametrize("leg,payload,want", _STATELESS, ids=range(len(_STATELESS)))
def test_each_stateless_case_gives_the_stated_answer(applies, leg, payload, want):
    payload = {k: v for k, v in payload.items() if v is not None}
    assert applies(leg, payload) == want


def test_a_duplicate_key_takes_the_last_value(applies):
    raw = b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"python x","command":"ls"}}'
    assert applies(_SPAWN, raw) == 0


@pytest.mark.parametrize(
    "payload",
    [b"", b"{", b"[]", b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls',
     b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls"}} x',
     b'"text"', b"null", b"{}"],
)
@pytest.mark.parametrize("leg", sorted({r.leg for r in PRODUCTION_LEG_RULES}))
def test_every_doubtful_payload_starts_every_leg(applies, leg, payload):
    assert applies(leg, payload) == 1


def test_an_unknown_leg_or_an_empty_name_starts_the_command(applies):
    bash_ls = _bash("ls")
    assert applies("no-such-leg", bash_ls) == 1
    assert applies(f"{_SPAWN},no-such-leg", bash_ls) == 1
    assert applies(f"{_SPAWN},,{_MERGE}", bash_ls) == 1
    assert applies(f"{_SPAWN},{_MERGE}", bash_ls) == 0
    assert applies(f"{_SPAWN},{_MERGE}", _bash("git merge x")) == 1


def test_a_payload_over_one_mebibyte_starts_the_command(applies):
    big = _bash("ls " + "a" * (1024 * 1024))
    assert applies(_SPAWN, big) == 1


def test_a_raw_escape_in_tool_input_matches_whatever_the_needle(applies):
    payload = _call("Skill", {"skill": "l\u006fop"})
    raw = json.dumps(payload).replace("loop", "l\\u006fop").encode()
    assert b"\\u006f" in raw
    assert applies("guard-loop-arming-cadence", raw) == 1


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    cwd = root / "sub"
    cwd.mkdir()
    sessions = root / ".coordinator-local" / "coordinator-sessions" / "s1"
    sessions.mkdir(parents=True)
    return root, cwd, sessions


def _em(cwd, command="ls", session="s1", **extra) -> dict:
    payload = _bash(command) | {"session_id": session, "cwd": str(cwd)}
    return payload | extra


def _state(sessions: Path, text: str) -> None:
    (sessions / "em-turn-state.json").write_text(text, encoding="utf-8")


def test_em_presubmit_has_no_turn_state(applies, repo):
    _, cwd, _ = repo
    assert applies(_EM, _em(cwd)) == 0


def test_em_presubmit_submitted_turn_by_flag_and_by_marker_file(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, '{"turn_id": "t1", "task": true, "submitted": true}')
    assert applies(_EM, _em(cwd)) == 0
    _state(sessions, '{"turn_id": "t1", "task": true}')
    assert applies(_EM, _em(cwd)) == 1
    (sessions / "em-turn-submitted-t1").write_text("", encoding="utf-8")
    assert applies(_EM, _em(cwd)) == 0


def test_em_presubmit_open_turn_with_and_without_task(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, '{"turn_id": "t1", "task": false}')
    assert applies(_EM, _em(cwd)) == 0
    _state(sessions, '{"turn_id": "t1"}')
    assert applies(_EM, _em(cwd)) == 0
    _state(sessions, '{"turn_id": "t1", "task": null}')
    assert applies(_EM, _em(cwd)) == 0
    _state(sessions, '{"turn_id": "t1", "task": true}')
    assert applies(_EM, _em(cwd)) == 1


def test_em_presubmit_coordinator_invoke_needs_only_an_open_turn(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, '{"turn_id": "t1", "task": false}')
    assert applies(_EM, _em(cwd, "coordinator-invoke workflow.fire")) == 1
    _state(sessions, '{"turn_id": "t1", "task": false, "submitted": true}')
    assert applies(_EM, _em(cwd, "coordinator-invoke workflow.fire")) == 0


def test_em_presubmit_open_task_turn_for_a_subagent_or_a_worker(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, '{"turn_id": "t1", "task": true}')
    assert applies(_EM, _em(cwd, agent_id="a1")) == 0
    assert applies(_EM, _em(cwd, agent_id="")) == 1
    assert applies(_EM, _em(cwd), {"COORDINATOR_AGENT_ROLE": "worker"}) == 0
    assert applies(_EM, _em(cwd), {"COORDINATOR_AGENT_ROLE": "em"}) == 1
    assert applies(_EM, _em(cwd), {"COORDINATOR_AGENT_WORKER": "1"}) == 0
    assert applies(_EM, _em(cwd), {"COORDINATOR_AGENT_WORKER": "0"}) == 1


def test_em_presubmit_a_state_it_cannot_read_starts_the_script(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, "{")
    assert applies(_EM, _em(cwd)) == 1
    _state(sessions, '{"turn_id": "t1", "task": true}')
    assert applies(_EM, _em(cwd, session="s1/../x")) == 1
    assert applies(_EM, _em(cwd, session="")) == 1
    payload = _em(cwd)
    del payload["cwd"]
    assert applies(_EM, payload) == 1
    assert applies(_EM, _em(cwd), {"GIT_DIR": "/nowhere"}) == 1
    assert applies(_EM, _em(cwd), {"GIT_COMMON_DIR": "/nowhere"}) == 1


def test_em_presubmit_no_git_directory_or_a_git_file_starts_the_script(applies, tmp_path):
    bare = tmp_path / "nogit" / "sub"
    bare.mkdir(parents=True)
    assert applies(_EM, _em(bare)) == 1
    linked = tmp_path / "linked"
    (linked / "sub").mkdir(parents=True)
    (linked / ".git").write_text("gitdir: /elsewhere", encoding="utf-8")
    assert applies(_EM, _em(linked / "sub")) == 1


def test_em_presubmit_workflow_and_read_tools(applies, repo):
    _, cwd, sessions = repo
    _state(sessions, '{"turn_id": "t1", "task": true}')
    workflow = _call("Workflow", {"scriptPath": "a.js"}) | {"session_id": "s1", "cwd": str(cwd)}
    assert applies(_EM, workflow) == 1
    _state(sessions, '{"turn_id": "t1", "task": true, "submitted": true}')
    assert applies(_EM, workflow) == 0
    read = _call("Read", {"file_path": "/x"}) | {"session_id": "s1", "cwd": str(cwd)}
    assert applies(_EM, read) == 0
    _state(sessions, '{"turn_id": "t1", "task": true}')
    assert applies(_EM, read) == 1


def _edit(path: str) -> dict:
    return _call("Edit", {"file_path": path}, event="PostToolUse")


def test_split_readme_autosync_plain_directory_and_split_directory(applies, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert applies(_SPLIT, _edit(str(plain / "a.md"))) == 0
    split = tmp_path / "split"
    split.mkdir()
    (split / "_preamble.md").write_text("", encoding="utf-8")
    assert applies(_SPLIT, _edit(str(split / "a.md"))) == 0
    (split / "README.md").write_text("", encoding="utf-8")
    assert applies(_SPLIT, _edit(str(split / "a.md"))) == 1


def test_split_readme_autosync_the_readme_itself_and_other_files(applies, tmp_path):
    split = tmp_path / "split"
    split.mkdir()
    (split / "_preamble.md").write_text("", encoding="utf-8")
    (split / "README.md").write_text("", encoding="utf-8")
    assert applies(_SPLIT, _edit(str(split / "README.md"))) == 0
    assert applies(_SPLIT, _edit(str(split / "_preamble.md"))) == 0
    assert applies(_SPLIT, _edit(str(split / "a.py"))) == 0


def test_split_readme_autosync_a_path_it_cannot_judge_starts_the_script(applies, tmp_path):
    assert applies(_SPLIT, _edit("a.md")) == 1
    blocker = tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")
    assert applies(_SPLIT, _edit(str(blocker / "a.md"))) == 1
    assert applies(_SPLIT, _call("Edit", {}, event="PostToolUse")) == 1
