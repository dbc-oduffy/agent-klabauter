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
from coordinator_core.hooks.tests.test_runaway_probe_covers_guard import MENTIONS, REFUSED, TABLE, door_starts
from coordinator_core.warm.tests.door_test_support import DOOR_CORE_C
from coordinator_core.win_portability import no_console_creationflags

_DOOR_DIR = Path(__file__).resolve().parents[1]
_ROW = re.compile(r'\{\s*((?:"[^"]*"\s*,\s*){5}"[^"]*")\s*\}\s*,')
_STR = re.compile(r'"([^"]*)"')
_SPAWN = "guard-runaway-spawn"
_FAMILY = "guard-family-stage-prompt-preamble"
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
    # each applies to every payload of its registration: no rule, so the door always starts it
    reason_only -= {"claude_external_registry", "guard-home-root-write", "hook-launch-select"}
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
    base["COORDINATOR_SETTINGS_HOME"] = str(tmp_path_factory.mktemp("no-registry"))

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
    ("guard-home-root-write", _call("Write", {"file_path": "/r/a.py"}), 1),
    ("guard-home-root-write", _bash("ls -la"), 1),
    (_SPAWN, _bash("ls -la"), 0),
    (_SPAWN, _bash("git status"), 0),
    (_SPAWN, _bash("python3 x.py"), 1),
    (_SPAWN, _bash("nohup ./a &"), 1),
    (_SPAWN, _bash("git gc"), 1),
    (_SPAWN, _bash('g"it" g"c"'), 1),
    (_SPAWN, _bash("bash -c 'python x.py'"), 1),
    (_SPAWN, _bash("powershell -EncodedCommand AAAA", "PowerShell"), 1),
    (_SPAWN, _bash("echo aGk= | base64 -d | sh"), 1),
    (_SPAWN, _bash("python -m pytest x"), 0),
    (_SPAWN, _bash('python -c "print(1)"'), 0),
    (_SPAWN, _bash('python "x.py"'), 1),
    (_FAMILY, _bash("ls -la"), 0),
    (_FAMILY, _bash("git status"), 0),
    (_FAMILY, _bash("python x.py"), 0),
    *[
        (_FAMILY, _bash(f"{name} -p hi", tool), 1)
        for name in ("codex", "AGY", "Grok", "vibe", "muse")
        for tool in ("Bash", "PowerShell")
    ],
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
    ("guard-p4-no-submit-mcp", _call("MCP__X__SUBMIT", {}), 1),
    ("guard-loop-arming-cadence", _call("croncreate", {}), 0),
    ("guard-loop-arming-cadence", _call("CronCreate", {}, event="PostToolUse"), 0),
    ("postuse-sendmessage-unimatrix-route", _call("SendMessage", {}, event="PostToolUse"), 1),
    ("postuse-sendmessage-unimatrix-route", _call("SendMessage", {}, event="PostToolUse", agent_id="a1"), 0),
]


@pytest.mark.parametrize("leg,payload,want", _STATELESS, ids=range(len(_STATELESS)))
def test_each_stateless_case_gives_the_stated_answer(applies, leg, payload, want):
    payload = {k: v for k, v in payload.items() if v is not None}
    assert applies(leg, payload) == want


def test_the_c_probe_answers_the_runaway_table_as_the_python_copy_does(applies):
    wrong = [(t, c) for t, c in TABLE if applies(_SPAWN, _bash(c, t)) != int(door_starts(c))]
    assert not wrong
    assert [applies(_SPAWN, _bash(c, t)) for t, c in MENTIONS] == [0] * len(MENTIONS)
    assert [applies(_SPAWN, _bash(c, t)) for t, c in REFUSED] == [1] * len(REFUSED)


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
    assert applies(f"{_SPAWN},,{_FAMILY}", bash_ls) == 1
    assert applies(f"{_SPAWN},{_FAMILY}", bash_ls) == 0
    assert applies(f"{_SPAWN},{_FAMILY}", _bash("codex x")) == 1


def test_retired_legs_are_dropped_unless_the_payload_is_a_submission(applies):
    retired = "guard-corpus-first,em-presubmit-advisory"
    assert applies(retired, _bash("ls")) == 0
    assert applies(f"{retired},{_FAMILY}", _bash("codex x")) == 1
    assert applies(retired, _call("Workflow", {"name": "engine-ask"})) == 1


def test_a_payload_over_one_mebibyte_starts_the_command(applies):
    big = _bash("ls " + "a" * (1024 * 1024))
    assert applies(_SPAWN, big) == 1


def test_a_raw_escape_in_tool_input_matches_whatever_the_needle(applies):
    payload = _call("Skill", {"skill": "l\u006fop"})
    raw = json.dumps(payload).replace("loop", "l\\u006fop").encode()
    assert b"\\u006f" in raw
    assert applies("guard-loop-arming-cadence", raw) == 1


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


_WRITE = "preuse-write-dispatch"

#: One in-scope path per filtered guard row, in row order.
_IN_SCOPE = (
    "/r/coordinator/a.py",
    "/r/coordinator/lib/a.md",
    "/r/docs/plans/x.md",
    "/r/coordinator/pipelines/x.md",
    "/r/coordinator.local.md",
    "/r/AGENTS.md",
    "/r/tests/test_a.py",
    "/r/coordinator/docs/wiki/x.md",
    "/r/coordinator/skills/s/run.sh",
    "/r/state/handoffs/2026/h.md",
    "/tmp/autonomous-run-abc",
    "/r/agent-x/src/a.txt",
    "/r/docs/plans/2026/y.md",
    "/r/docs/research/a.txt",
    "/r/docs/decisions/a.txt",
    "/r/state/blob.bin",
)


def _write(path: str, tool: str = "Edit") -> dict:
    return _call(tool, {"file_path": path})


def test_there_is_one_in_scope_path_per_filtered_write_row():
    assert len([r for r in PRODUCTION_LEG_RULES if r.leg == _WRITE and r.field]) == len(_IN_SCOPE)


@pytest.mark.parametrize("path", _IN_SCOPE)
def test_an_in_scope_write_starts_the_script_in_every_separator_spelling(applies, path):
    for spelled in (path, path.replace("/", "\\"), path.replace("/", "//"), path.replace("/", "/./")):
        assert applies(_WRITE, _write("C:" + spelled)) == 1, spelled


@pytest.mark.parametrize("path", ["C:/r/src/x.txt", "C:\\r\\src\\x.py", "/r/src/x.txt"])
def test_a_write_outside_every_scope_starts_nothing(applies, path):
    for tool in ("Write", "Edit", "MultiEdit"):
        assert applies(_WRITE, _write(path, tool)) == 0


def test_a_notebook_edit_starts_the_script(applies):
    assert applies(_WRITE, _call("NotebookEdit", {"notebook_path": "/r/src/x.ipynb"})) == 1


def _settings(tmp_path: Path, registry: str | bytes | None) -> dict:
    home = tmp_path / "settings"
    (home / "machine-local").mkdir(parents=True, exist_ok=True)
    if registry is not None:
        data = registry if isinstance(registry, bytes) else registry.encode()
        (home / "machine-local" / "registry.local.toml").write_bytes(data)
    return {"COORDINATOR_SETTINGS_HOME": str(home)}


def _outside_and_inside(applies, env: dict) -> tuple[int, int]:
    return (
        applies(_WRITE, _write("/w/src/x.txt"), env),
        applies(_WRITE, _write("/w/Vendor/Foreign/x.txt"), env),
    )


def test_no_registry_means_no_external_workspace(applies, tmp_path):
    assert _outside_and_inside(applies, _settings(tmp_path, None)) == (0, 0)


@pytest.mark.parametrize(
    "registry",
    [
        '"external_workspaces.f.path" = "{root}"\n',
        "external_workspaces.f.path = '{root}'\n",
        '[external_workspaces.f]\nkind = "x"\npath = "{root}"\n',
        '[external_workspaces]\nf = {{ vcs = "p4", path = "{root}" }}\n',
        "[external_workspaces.f]\nnote = \"\"\"\n[other]\n\"\"\"\npath = '{root}'\n",
    ],
    ids=["quoted-key", "bare-key", "table", "inline-table", "header-in-a-string"],
)
def test_a_registered_external_workspace_starts_the_script_only_inside_it(applies, tmp_path, registry):
    env = _settings(tmp_path, registry.format(root="/nowhere/Foreign/"))
    assert _outside_and_inside(applies, env) == (0, 1)
    assert applies(_WRITE, _write("C:\\w\\foreign\\x.txt"), env) == 1


def test_the_live_registry_shape_starts_nothing_outside_every_workspace(applies, tmp_path):
    env = _settings(tmp_path, (
        "# external_workspaces.z.path = '/w/src'\n"
        '"external_workspaces" = "findable, never a repos peer"\n'
        "\"external_workspaces.f.path\" = 'E:\\Vendor\\Foreign'\n"
        '"external_workspaces.f.kind" = "external-readonly"\n'
        '"external_workspaces.f.vcs" = "p4"\n'
        "\"external_workspaces.gone.path\" = '/no/such/root/Gone'\n"
        '[repos]\npath = "/w/src"\n'
    ))
    assert _outside_and_inside(applies, env) == (0, 1)


@pytest.mark.parametrize(
    "registry",
    [
        '"external_workspaces.f.path" = "E:\\tForeign"\n',
        '"external_workspaces.f.path" = """/w/Other"""\n',
        '"external_workspaces.f.path" = "/w/unterminated\n',
        b"#" + b"a" * (1024 * 1024) + b"\n",
    ],
    ids=["unknown-escape", "triple-quoted", "unterminated", "over-the-cap"],
)
def test_a_registry_it_cannot_read_for_certain_starts_the_script(applies, tmp_path, registry):
    assert applies(_WRITE, _write("/w/src/x.txt"), _settings(tmp_path, registry)) == 1


def test_an_unreadable_registry_starts_the_script(applies, tmp_path):
    env = _settings(tmp_path, None)
    (tmp_path / "settings" / "machine-local" / "registry.toml").mkdir()
    assert applies(_WRITE, _write("/w/src/x.txt"), env) == 1


def test_an_external_workspace_is_also_known_by_its_real_name(applies, tmp_path):
    target = tmp_path / "RealName"
    target.mkdir()
    link = tmp_path / "Alias"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks on this box")
    env = _settings(tmp_path, f"external_workspaces.f.path = '{link}'\n")
    for name, want in (("Alias", 1), ("RealName", 1), ("Else", 0)):
        assert applies(_WRITE, _write(f"/w/{name}/x.txt"), env) == want


def test_split_readme_autosync_a_path_it_cannot_judge_starts_the_script(applies, tmp_path):
    assert applies(_SPLIT, _edit("a.md")) == 1
    blocker = tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")
    assert applies(_SPLIT, _edit(str(blocker / "a.md"))) == 1
    assert applies(_SPLIT, _call("Edit", {}, event="PostToolUse")) == 1
