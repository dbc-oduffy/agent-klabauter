"""`xs-lane-shell-write`: an EM Bash write to a product path is hard-denied unless recovery or a PM
hand-work turn admits it, and an admitted write is counted against the XS lane budget the Edit/Write
hook enforces. Repos are hand-built loose git objects; the guard is driven directly through `check`."""

from __future__ import annotations

import hashlib
import json as _json
import tempfile
import zlib
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.bash_guards import _shell_write_projection as projection
from coordinator_core.bash_guards import dispatch as _dispatch
from coordinator_core.bash_guards import guard_xs_lane_shell_write as guard
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.session import xs_lane_budget as xb

SID = "sess-xs-shell"


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    p = git / "objects" / sha[:2] / sha[2:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(zlib.compress(raw))
    return sha


def _make_repo(tmp_path: Path, files: dict) -> tuple[Path, str]:
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    body = b""
    for name, text in sorted(files.items()):
        (root / name).write_text(text)
        body += b"100644 " + name.encode() + b"\0" + bytes.fromhex(_obj(git, "blob", text.encode()))
    tree = _obj(git, "tree", body)
    sha = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "refs" / "heads" / "main").write_text(sha + "\n")
    return root, sha


def _lines(n: int, tag: str = "l") -> str:
    return "".join(f"{tag}{i}\n" for i in range(n))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: True)
    root, sha = _make_repo(tmp_path, {"a.py": _lines(10), "b.py": _lines(10)})
    return root, sha


def _heredoc(path: str, body: str = "x = 1\ny = 2\n", op: str = ">") -> str:
    path = path.replace("\\", "/")  # bash reads a backslash as an escape; a real command carries `/`
    return f"cat {op} {path} <<'EOF'\n{body}EOF"


def _run(root: Path, cmd: str, **payload):
    return guard.check(cmd, SID, str(root), {"session_id": SID, "cwd": str(root), **payload})


def _spend_the_budget(root: Path) -> None:
    for rel in ("a.py", "b.py"):
        (root / rel).write_text(_lines(10, "changed"))
        xb.add_path(root, SID, rel)


def test_two_line_heredoc_in_budget_is_admitted_and_counted(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None
    assert xb.read_lane(root, SID)["paths"] == ["pkg/mod.py"]


def test_two_line_heredoc_is_admitted_once_the_budget_is_spent(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch):
    """Advisory-counter records the guard wrote."""
    from coordinator_core import guard_advisory_counter as counter

    calls: list = []
    monkeypatch.setattr(counter, "record_advisory_fire", lambda name, sid, cwd=None: calls.append((name, sid)))
    return calls


@pytest.mark.parametrize(
    "envelope",
    [
        {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "XS budget spent"}},
        {"hookSpecificOutput": {"additionalContext": "XS budget used 1/2 files"}},
    ],
    ids=["deny-verdict", "advisory-verdict"],
)
def test_a_budget_verdict_is_logged_and_never_returned(env, monkeypatch: pytest.MonkeyPatch, logged, envelope) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    monkeypatch.setattr(hook, "shell_write_budget", lambda *a, **k: envelope)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None
    assert logged == [("xs-lane-shell-write", SID)]


def test_an_admitted_write_logs_nothing(env, logged) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None
    assert logged == []


def test_relative_target_resolves_against_cwd(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, _heredoc("pkg/rel.py")) is None
    assert xb.read_lane(root, SID)["paths"] == ["pkg/rel.py"]


def test_python_heredoc_into_product_py_is_admitted_unmeasured(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    cmd = "python3 - <<'PY'\nopen('pkg/step_ledger.py', 'w').write('x = 1\\n')\nPY"
    assert _run(root, cmd) is None


@pytest.mark.parametrize(
    "target",
    ["notes.md", "scratch/probe.py", "data.json"],
    ids=["doc-extension", "scratch-dir", "data-extension"],
)
def test_non_product_targets_are_not_denied(env, target) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    assert _run(root, _heredoc(str(root / target))) is None


def test_out_of_repo_target_is_not_denied(env, tmp_path: Path) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert _run(root, _heredoc(str(elsewhere / "mod.py"))) is None


def test_subagent_write_is_not_denied(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py")), agent_id="sub") is None


def test_sized_session_without_a_lane_is_not_denied(env) -> None:
    root, _ = env
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None
    assert xb.read_lane(root, SID) is None


def test_warn_level_returns_no_record(env, monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    monkeypatch.setattr(mp, "guard_level", lambda name: "warn")
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


def test_command_without_a_write_token_never_reads_targets(env, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = env

    def boom(*args, **kwargs):
        raise AssertionError("shell_writes must not run for a command with no write token")

    monkeypatch.setattr(projection, "shell_writes", boom)
    assert _run(root, "ls -la") is None


def test_a_crash_admits(env, monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)

    def boom(*args, **kwargs):
        raise RuntimeError("seam failure")

    monkeypatch.setattr(projection, "shell_writes", boom)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


def test_a_fired_session_gets_no_lane_advice_or_edit_route(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import flag_em_poll_in_flight

    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    monkeypatch.setattr(flag_em_poll_in_flight, "session_workflow_run_ids", lambda sid: ["run-1"])
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


R75 = "python3 -I - <<'EOF'\nfrom pathlib import Path\np = 'pkg/step_ledger.py'\nopen(p, 'w').write('x = 1\\n')\nEOF"


def _dispatch_run(root, cmd, **extra):
    raw = _json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": SID, "cwd": str(root), **extra})
    return _dispatch.evaluate_payload_json(raw)


def _decision(envelope):
    return (envelope or {}).get("hookSpecificOutput", {})


def test_a_spent_budget_heredoc_surfaces_its_verdict_through_dispatch(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    out = _decision(_dispatch_run(root, _heredoc(str(root / "pkg" / "extra.py"))))
    surfaced = " ".join(str(out.get(key) or "") for key in ("permissionDecisionReason", "additionalContext"))
    assert "xs budget" in surfaced.lower()


@pytest.mark.parametrize("level", ["strict", "warn"])
def test_r75_python_stdin_heredoc_is_neither_denied_nor_advised_through_dispatch(env, monkeypatch: pytest.MonkeyPatch, level) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    monkeypatch.setattr(mp, "guard_level", lambda name: level)
    out = _decision(_dispatch_run(root, R75))
    assert out.get("permissionDecision") != "deny"
    assert "xs budget" not in (out.get("additionalContext") or "").lower()
    assert "Budget unmeasurable" not in (out.get("additionalContext") or "")


_WRITE_SHAPES = {
    "python-c": "python3 -c \"open('pkg/mod.py', 'w').write('x = 1')\"",
    "python-i-dash-pipe": "printf '%s' \"open('pkg/mod.py', 'w').write('x')\" | python3 -I -",
    "node-e": "node -e \"require('fs').writeFileSync('pkg/mod.js', 'x')\"",
    "node-dash-pipe": "echo \"require('fs').writeFileSync('pkg/mod.js', 'x')\" | node -",
    "ruby-e": "ruby -e \"File.write('pkg/mod.rb', 'x')\"",
    "ruby-dash-heredoc": "ruby - <<'EOF'\nFile.write('pkg/mod.rb', 'x')\nEOF",
    "bash-s-heredoc": "bash -s <<'EOF'\nprintf x > pkg/mod.py\nEOF",
}


@pytest.mark.parametrize("cmd", list(_WRITE_SHAPES.values()), ids=list(_WRITE_SHAPES))
def test_interpreter_body_write_to_product_path_is_admitted_unmeasured(env, cmd) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 -c \"print(1 + 1)\"",
        "python3 -c \"print(open('pkg/mod.py').read())\"",
        "node -e \"console.log(process.version)\"",
        "python3 -I - <<'EOF'\nprint('hello')\nEOF",
        "python3 -c \"import sys; sys.stdout.write('x')\"",
    ],
    ids=["no-path", "read-only-open", "node-no-path", "heredoc-no-path", "dotted-write-call-not-a-path"],
)
def test_read_only_interpreter_call_is_admitted(env, cmd) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, cmd) is None


def test_advised_session_admits_a_product_shell_write(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks._em_write_budget import advised_deny_envelope, arm_advised

    root, _sha = env
    cmd = _heredoc("pkg/new_mod.py")
    arm_advised(str(root), SID)
    assert _run(root, cmd) is None
    assert _run(root, _heredoc("scratch/probe.py")) is None
    monkeypatch.setattr(_em_post_fire, "fired", lambda sid: True)
    assert advised_deny_envelope(str(root), SID) is None


def test_advised_session_at_warn_is_not_denied(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks._em_write_budget import arm_advised

    root, _sha = env
    monkeypatch.setattr(mp, "guard_level", lambda name: "warn")
    arm_advised(str(root), SID)
    record = _run(root, _heredoc("pkg/new_mod.py"))
    assert record is None or record.verdict_kind != "deny"


def test_cold_chain_forwards_the_envelope_and_stays_silent_for_a_subagent(env) -> None:
    from coordinator_core.host_hooks import cold_chain

    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    payload = {"session_id": SID, "cwd": str(root), "tool_name": "Bash",
               "tool_input": {"command": _heredoc(str(root / "pkg" / "extra.py"))}}
    assert "XS budget spent" in str(cold_chain.shell_write_advisory(payload))
    assert cold_chain.shell_write_advisory(dict(payload, agent_id="sub-1")) is None
    assert cold_chain.shell_write_advisory(dict(payload, tool_input={"command": "ls -la"})) is None


def test_the_cold_chain_marks_cover_every_guard_prefilter_token() -> None:
    from coordinator_core.host_hooks import cold_chain

    assert set(guard._PREFILTER_TOKENS) <= set(cold_chain._SHELL_WRITE_MARKS)


@pytest.mark.parametrize(
    "cmd",
    ["python3 -c \"open('x','w').write('1')\"", "python - <<'EOF'\nopen('x','w').write('1')\nEOF", "node -e \"fs.writeFileSync('x','1')\"",
     "ruby -e 'File.write(1)'", "perl -e 'unlink 1'", "deno --eval 'write'"],
)
def test_every_interpreter_body_write_form_passes_the_cold_chain_marks(cmd: str) -> None:
    from coordinator_core.host_hooks import cold_chain

    assert guard._interpreter_body_write(cmd)
    assert any(m in cmd for m in cold_chain._SHELL_WRITE_MARKS)


def test_verdict_returns_the_envelope_the_check_swallows_and_none_for_a_harmless_command(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    _spend_the_budget(root)
    payload = {"session_id": SID, "cwd": str(root)}
    envelope = guard.verdict(_heredoc(str(root / "pkg" / "extra.py")), SID, str(root), payload)
    assert "XS budget spent" in str(envelope)
    assert guard.check(_heredoc(str(root / "pkg" / "extra2.py")), SID, str(root), payload) is None
    assert guard.verdict("ls -la", SID, str(root), payload) is None
    assert guard.verdict("", SID, str(root), payload) is None


@pytest.fixture
def undirected(env, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    return env


def _denied(record) -> bool:
    return record is not None and record.verdict_kind == "deny"


def test_em_product_shell_write_is_hard_denied_with_no_lane_and_no_ask(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert xb.read_lane(root, SID) is None


@pytest.mark.parametrize("cmd", list(_WRITE_SHAPES.values()), ids=list(_WRITE_SHAPES))
def test_em_interpreter_body_write_to_product_path_is_hard_denied(undirected, cmd) -> None:
    root, _ = undirected
    assert _denied(_run(root, cmd))


@pytest.mark.parametrize("target", ["notes.md", "scratch/probe.py", "data.json"])
def test_em_non_product_shell_write_is_not_denied(undirected, target) -> None:
    root, _ = undirected
    assert not _denied(_run(root, _heredoc(str(root / target))))


def test_worker_env_payload_is_not_denied_as_an_em(undirected) -> None:
    root, _ = undirected
    cmd = _heredoc(str(root / "pkg" / "mod.py"))
    for extra in ({"agent_id": "sub"}, {"env": {"COORDINATOR_AGENT_WORKER": "1"}}, {"env": {"COORDINATOR_AGENT_ROLE": "workflow-agent"}}):
        assert _run(root, cmd, **extra) is None


def test_terminal_engine_failure_recovery_admits_the_em_write(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    cmd = _heredoc(str(root / "pkg" / "mod.py"))
    assert _denied(_run(root, cmd))
    monkeypatch.setattr(_em_post_fire, "terminal_recovery_authorized", lambda r, s: True)
    assert _run(root, cmd) is None


def test_a_pm_hand_work_turn_admits_the_em_write_inside_the_lane(env) -> None:
    root, sha = env
    assert xb.open_xs_lane(root, SID, sha)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


def test_a_crash_in_the_hard_deny_allows(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected

    def boom(*args, **kwargs):
        raise RuntimeError("seam failure")

    monkeypatch.setattr(hook, "hand_write_deny", boom)
    assert _run(root, _heredoc(str(root / "pkg" / "mod.py"))) is None


def test_shell_write_to_a_memo_outbox_draft_is_admitted_and_product_py_is_denied(undirected) -> None:
    root, _ = undirected
    draft = str(root / ".coordinator-local" / "memo-outbox" / "t.md")
    assert _run(root, "printf x >> .coordinator-local/memo-outbox/t.md") is None
    assert _run(root, _heredoc(draft)) is None
    assert _run(root, "printf x >> .coordinator-local/state.json") is None
    assert _denied(_run(root, "printf x >> coordinator_core/zz.py"))
    assert _denied(_run(root, _heredoc(str(root / "coordinator_core" / "zz.py"))))


def test_a_coordinator_local_above_the_repo_root_exempts_nothing(undirected, tmp_path: Path) -> None:
    root, _ = undirected
    assert not hook._is_local_state_dir(str(tmp_path / ".coordinator-local" / "x.py"))
    assert hook._is_local_state_dir(str(root / ".coordinator-local" / "x.py"))
    assert not hook._is_local_state_dir(str(root / "pkg" / ".coordinator-local" / "x.py"))


_PUSH = "git push origin main && python3 coordinator/bin/percolate-round.py --dest d 2>&1"


def test_recovery_push_with_a_product_write_riding_along_is_still_denied(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    monkeypatch.setattr(_em_post_fire, "has_terminal_prior_fires", lambda r, s: True)
    assert _run(root, _PUSH) is None
    assert _denied(_run(root, f"{_PUSH} && printf x >> coordinator_core/zz.py"))


def test_publish_only_short_circuits_the_guard_only_with_terminal_prior_fires(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    cmd = "git push origin main 2>&1"
    called = []

    monkeypatch.setattr(_em_post_fire, "has_terminal_prior_fires", lambda r, s: False)
    monkeypatch.setattr(projection, "shell_writes", lambda *a, **k: called.append(1) or [])
    _run(root, cmd)
    assert called, "without terminal prior fires the guard still classifies the targets"
    called.clear()
    monkeypatch.setattr(_em_post_fire, "has_terminal_prior_fires", lambda r, s: True)
    assert _run(root, cmd) is None
    assert not called


def test_a_plain_git_stage_commit_is_not_a_product_write(undirected) -> None:
    root, _ = undirected
    assert not _denied(_run(root, "git add a.py && git commit -m x"))
