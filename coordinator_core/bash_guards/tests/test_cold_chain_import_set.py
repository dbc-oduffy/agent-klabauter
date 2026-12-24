"""A cold process imports a pruned guard's module only when its command can trigger it, and answers the warm verdict either way."""
import json
import subprocess
import sys
import textwrap

import pytest

from coordinator_core.bash_guards import dispatch, guard_table

PRUNED = sorted(name for name, row in guard_table.ROWS.items() if row.triggers is not guard_table.ALWAYS)
_REAL_BUILD_GUARD_CHAIN = dispatch._build_guard_chain

_PROBE = textwrap.dedent(
    """
    import json, sys
    from coordinator_core.bash_guards import dispatch, guard_table
    cmd = sys.argv[1]
    dispatch._build_guard_chain(cmd, "s", ".", {"tool_name": "Bash", "tool_input": {"command": cmd}}, None, None, None, prune=True)
    print(json.dumps(sorted(m.rsplit(".", 1)[1] for m in sys.modules if m.startswith("coordinator_core.bash_guards."))))
    """
)


def _imported_guard_modules(command: str) -> set:
    out = subprocess.run([sys.executable, "-c", _PROBE, command], capture_output=True, text=True, check=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return set(json.loads(out.stdout.strip().splitlines()[-1]))


_IMPORTED_BY_AN_ALWAYS_GUARD = frozenset({"block-whole-filesystem-scan", "block-worktree-creation"})


@pytest.mark.parametrize("name", [n for n in PRUNED if n not in _IMPORTED_BY_AN_ALWAYS_GUARD])
def test_a_pruned_guard_module_is_not_imported_for_a_command_that_cannot_trigger_it(name):
    module = guard_table.ROWS[name].module
    assert module not in _imported_guard_modules("echo hi")


def test_the_perforce_fence_module_stays_out_of_an_inert_commands_import_set():
    assert "p4_verb_fence" not in _imported_guard_modules("echo hi")


@pytest.mark.parametrize(
    ("name", "command"),
    (("p4-verb-fence", "p4 submit -c 1"), ("block-worktree-creation", "git worktree add x"), ("block-held-push", "git push origin main")),
)
def test_a_command_that_can_trigger_a_pruned_guard_imports_its_module(name, command):
    assert guard_table.ROWS[name].module in _imported_guard_modules(command)


_IDENTITY_PROBE = textwrap.dedent(
    """
    import json, sys
    from coordinator_core.bash_guards import dispatch
    cmd = sys.argv[1]
    payload = {"tool_name": "Bash", "tool_input": {"command": cmd}, **json.loads(sys.argv[2])}
    dispatch._build_guard_chain(cmd, "s", ".", payload, None, None, None, prune=True)
    print(json.dumps(sorted(m.rsplit(".", 1)[1] for m in sys.modules if m.startswith("coordinator_core.bash_guards."))))
    """
)

_IDENTITY_GUARDS = {
    "block-subagent-plan-body-bash-write": "block_subagent_plan_body_bash_write",
    "block-reviewer-bash-outside-allowlist": "block_reviewer_bash_outside_allowlist",
    "block-subagent-commit": "block_subagent_commit",
    "guard-host-subagent-bash-ban": "guard_host_subagent_bash_ban",
    "guard-host-subagent-bash-spawn-shapes": "guard_host_subagent_bash_spawn_shapes",
    "guard-subagent-heavy-ue-launch": "guard_subagent_heavy_ue_launch",
}
_SUBAGENT_SIGNALS = (
    {"agent_id": "a1"},
    {"agent_type": "coordinator:executor"},
    {"subagent_type": "coordinator:executor"},
    {"transcript_path": "/x/y/subagents/agent-a1.jsonl"},
)


def _imported_with_identity(command: str, identity: dict) -> set:
    out = subprocess.run(
        [sys.executable, "-c", _IDENTITY_PROBE, command, json.dumps(identity)],
        capture_output=True, text=True, check=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return set(json.loads(out.stdout.strip().splitlines()[-1]))


def test_an_identity_guard_module_is_not_imported_for_a_payload_that_names_no_subagent():
    imported = _imported_with_identity("echo hi", {})
    # trap: guard_subagent_heavy_ue_launch is also imported by _heavy_command_class (always-run admission guard), so only its chain slot is pruned.
    assert not imported & (set(_IDENTITY_GUARDS.values()) - {"guard_subagent_heavy_ue_launch"}), imported
    assert "block_subagent_commit" not in _imported_with_identity("git commit -m x", {"transcript_path": "/x/main.jsonl"})


@pytest.mark.parametrize("identity", _SUBAGENT_SIGNALS)
def test_any_subagent_signal_imports_every_identity_guard_module(identity):
    imported = _imported_with_identity("echo hi", identity)
    assert set(_IDENTITY_GUARDS.values()) <= imported, set(_IDENTITY_GUARDS.values()) - imported


def test_the_identity_rows_carry_their_modules_and_stay_always():
    for name, module in _IDENTITY_GUARDS.items():
        row = guard_table.ROWS[name]
        assert row.module == module and row.triggers is guard_table.ALWAYS, name


def _verdict(command, monkeypatch, prune, **identity):
    monkeypatch.setattr(dispatch, "_build_guard_chain", lambda *a, **k: _REAL_BUILD_GUARD_CHAIN(*a, **{**k, "prune": prune}))
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "s-cold", "cwd": ".", **identity}
    return json.dumps(dispatch.evaluate_payload_json(json.dumps(payload)), sort_keys=True, default=str)


@pytest.mark.parametrize(
    "identity",
    (
        {}, {"agent_id": "a1", "agent_type": "coordinator:executor"}, {"agent_type": "coordinator:reviewer"},
        {"transcript_path": "/x/subagents/agent-a1.jsonl"}, {"transcript_path": "/x/main.jsonl"},
    ),
)
@pytest.mark.parametrize(
    "command",
    (
        "p4 submit -c 1", "p4 shelve -c 1", "p4.exe submit", "git p4 submit", "chmod -w file", "attrib +r file",
        "powershell -EncodedCommand AAAA", "echo hi", "ls -la", "git status", "git commit -m x",
        "git -C /tmp commit -am x", "rm -rf build", "cat docs/plans/x.md > docs/plans/y.md",
    ),
)
@pytest.mark.parametrize("env", ({}, {"COORDINATOR_AGENT_CONTEXT": "subagent", "COORDINATOR_DISABLE_INPROCESS_SEARCH": "1"}))
def test_the_pruned_chain_answers_the_full_chains_verdict(command, identity, env, monkeypatch, tmp_path):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(dispatch._VERDICT_ONLY_ENV, "1")
    monkeypatch.chdir(tmp_path)
    assert _verdict(command, monkeypatch, True, **identity) == _verdict(command, monkeypatch, False, **identity)
