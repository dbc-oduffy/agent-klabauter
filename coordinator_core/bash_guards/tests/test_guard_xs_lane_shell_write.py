"""`xs-lane-shell-write`: an EM Bash write to a product path is hard-denied unless recovery or a PM
hand-work turn admits it, and an admitted write is counted against the XS lane budget the Edit/Write
hook enforces. Repos are hand-built loose git objects; the guard is driven directly through `check`."""

from __future__ import annotations

import datetime as _dt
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


_TODAY = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
_SIZING = f"state/sizings/{_TODAY[:7]}/{_TODAY}-demo-aaaaaa.yaml"
_REVISE = (
    "coordinator-invoke workflow.revise "
    "'{\"run_id\":\"warp-x\",\"note\":\"C2 must write coordinator_core/bash_guards/guard_xs_lane_shell_write.py; "
    "then run python -c checks\"}'"
)
_STEERING_AND_READS = {
    "revise": _REVISE,
    "revise-abs-bin": f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/.x}}/bin/coordinator-invoke" workflow.revise \'{{"note":"python -c write pkg/mod.py"}}\'',
    "dispatch": "coordinator-invoke dispatch.claim_cli_write '{\"path\":\"pkg/mod.py\"}'",
    "invoke-heredoc": "coordinator-invoke sidecar.write --params-file - <<'JSON'\n{\"content\":\"cat > pkg/mod.py\"}\nJSON",
    "send": "unimatrix-send --to x 'write pkg/mod.py then python -c'",
    "ls": "ls state/warp/*/halted.json",
    "cat": "cat state/warp/r1/halted.json",
    "grep": "grep -rn halted state/warp 2>/dev/null",
    "git-show": "git show HEAD:pkg/mod.py",
    "git-diff": "git -C . diff -- pkg/mod.py",
    "py-read": "python3 -c \"import json,glob; print([json.load(open(p)) for p in glob.glob('state/warp/*/halted.json')])\"",
    "chain": "cd . && ls pkg | grep mod",
}


@pytest.mark.parametrize("cmd", list(_STEERING_AND_READS.values()), ids=list(_STEERING_AND_READS))
def test_steering_and_read_only_commands_are_admitted_while_a_sizing_is_pending(undirected, cmd) -> None:
    root, _ = undirected
    assert _run(root, cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "cat > pkg/mod.py <<'EOF'\nx = 1\nEOF",
        "ls && echo x > pkg/mod.py",
        "coordinator-invoke x && cat > pkg/mod.py <<'EOF'\nx\nEOF",
        "python3 -c \"open('pkg/mod.py','w').write('x')\"",
        "grep x f > pkg/mod.py",
        "git diff HEAD > pkg/mod.py",
        "echo $(tee pkg/mod.py)",
        "ls > \"pkg/mod.py\"",
        "echo x >> 'pkg/mod.py'",
    ],
    ids=["cat-heredoc", "chained-redirect", "invoke-then-write", "py-write", "grep-redirect", "git-redirect", "subst",
         "quoted-redirect-target", "quoted-append-target"],
)
def test_a_real_product_write_is_still_denied_beside_an_admitted_program(undirected, cmd) -> None:
    root, _ = undirected
    assert _denied(_run(root, cmd))


_QUOTED_ANGLES = {
    "send-double": 'unimatrix-send --to X "a --engine-root <p> --content-root <p> <registry dir>\\\\registry.local.toml > d"',
    "send-single": "unimatrix-send --to X 'a <p> > b coordinator_core/foo.py'",
    "send-escaped-quote": 'unimatrix-send --to X "say \\"<p>\\" then > coordinator_core/foo.py"',
    "send-multiline": 'unimatrix-send --to X "a\n<p>\n> coordinator_core/foo.py\n"',
    "revise-json": 'coordinator-invoke workflow.revise \'{"run_id":"r","note":"<p> > coordinator_core/foo.py"}\'',
    "revise-heredoc": "coordinator-invoke workflow.revise --params-file - <<'JSON'\n{\"note\":\"<p>\"}\n> coordinator_core/foo.py\nJSON",
    "send-dup-stderr": 'unimatrix-send --to X "<p>" 2>&1',
    "send-devnull": 'unimatrix-send --to X "<p>" > /dev/null 2>&1',
}


@pytest.mark.parametrize("cmd", list(_QUOTED_ANGLES.values()), ids=list(_QUOTED_ANGLES))
def test_a_quoted_angle_bracket_is_data_not_a_redirect(pending_sizing, cmd) -> None:
    assert guard.redirect_targets(cmd, heredoc_bodies_are_data=True) in ([], ["/dev/null"])
    assert guard.is_steering_or_read_only(cmd)
    assert _run(pending_sizing, cmd) is None


@pytest.mark.parametrize(
    "cmd, target",
    [
        ("echo x > coordinator_core/foo.py", "coordinator_core/foo.py"),
        ("echo x>coordinator_core/foo.py", "coordinator_core/foo.py"),
        ('unimatrix-send --to X "<p>" > coordinator_core/foo.py', "coordinator_core/foo.py"),
        ("unimatrix-send --to X '<p>' >\"coordinator_core/foo.py\"", "coordinator_core/foo.py"),
        ("echo x 2>> coordinator_core/foo.py", "coordinator_core/foo.py"),
        ("echo x &> coordinator_core/foo.py", "coordinator_core/foo.py"),
    ],
)
def test_an_unquoted_redirect_is_still_a_write_and_denied(pending_sizing, cmd, target) -> None:
    assert guard.redirect_targets(cmd) == [target]
    assert not guard.is_steering_or_read_only(cmd)
    assert _denied(_run(pending_sizing, cmd))


def test_a_here_string_does_not_open_a_heredoc_that_hides_a_later_write(pending_sizing) -> None:
    cmd = "cat <<<x\necho y > coordinator_core/foo.py\nx"
    assert guard.redirect_targets(cmd, heredoc_bodies_are_data=True) == ["coordinator_core/foo.py"]
    assert _denied(_run(pending_sizing, cmd))


def test_the_deny_names_the_unfired_sizing_path(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    monkeypatch.setattr(hook, "unfired_sizings", lambda payload, sid: ([_SIZING], [_SIZING]))
    text = str(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert "has not fired" in text and _SIZING in text and "<this session's" not in text


def test_a_sizing_whose_submission_minted_a_run_is_not_cited_as_unfired(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    monkeypatch.setattr(hook, "unfired_sizings", lambda payload, sid: ([_SIZING], []))
    text = str(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert "has not fired" not in text


def _stage_touches(root: Path, *rels: str) -> None:
    """Records each `rel` as a timestamped `T` event of this session in `root`'s touch record."""
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.session import touch_record
    from coordinator_core.session_hub_path import session_dir_for

    (root / ".git").mkdir(parents=True, exist_ok=True)
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    for rel in rels:
        touch_record.append_event(sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, name=None)


def test_unfired_sizings_ignores_a_sizing_with_a_run_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    other = f"state/sizings/{_TODAY[:7]}/{_TODAY}-other-bbbbbb.yaml"
    monkeypatch.setattr(sizing, "_repo_root", lambda p: str(tmp_path))
    _stage_touches(tmp_path, _SIZING, other)
    run = tmp_path / "state" / "warp" / "ask-20261208T000000-abcdef"
    run.mkdir(parents=True)
    (run / "run.json").write_text(_json.dumps({"sizing_rel": _SIZING}))
    assert hook.unfired_sizings({"cwd": str(tmp_path)}, SID) == ([_SIZING, other], [other])


@pytest.mark.parametrize("base", ["state/warp", "scratch/warp"])
def test_unfired_sizings_counts_a_research_run_submission_as_fired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    other = f"state/sizings/{_TODAY[:7]}/{_TODAY}-other-bbbbbb.yaml"
    monkeypatch.setattr(sizing, "_repo_root", lambda p: str(tmp_path))
    _stage_touches(tmp_path, _SIZING, other)
    run = tmp_path / base / "pipeline-research-20261208T180112-123a42"
    run.mkdir(parents=True)
    (run / "submission.json").write_text(_json.dumps({"sizing_rel": _SIZING}))
    assert hook.unfired_sizings({"cwd": str(tmp_path)}, SID) == ([_SIZING, other], [other])


def test_an_unreadable_or_foreign_research_record_does_not_count_as_fired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    monkeypatch.setattr(sizing, "_repo_root", lambda p: str(tmp_path))
    _stage_touches(tmp_path, _SIZING)
    warp = tmp_path / "scratch" / "warp"
    (warp / "pipeline-research-20261208T000000-aaaaaa").mkdir(parents=True)
    (warp / "pipeline-research-20261208T000000-aaaaaa" / "submission.json").write_text("{not json")
    (warp / "pipeline-research-20261208T000001-bbbbbb").mkdir()
    (warp / "pipeline-research-20261208T000001-bbbbbb" / "submission.json").write_text(
        _json.dumps({"sizing_rel": f"state/sizings/{_TODAY[:7]}/{_TODAY}-other-bbbbbb.yaml"})
    )
    assert hook.unfired_sizings({"cwd": str(tmp_path)}, SID) == ([_SIZING], [_SIZING])


@pytest.mark.parametrize("cmd", list(_STEERING_AND_READS.values()), ids=list(_STEERING_AND_READS))
def test_steering_and_reads_are_admitted_with_an_unfired_sizing_staged(undirected, monkeypatch: pytest.MonkeyPatch, cmd) -> None:
    root, _ = undirected
    monkeypatch.setattr(hook, "unfired_sizings", lambda payload, sid: ([_SIZING], [_SIZING]))
    assert _run(root, cmd) is None
    assert _denied(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))


def test_a_missing_warp_dir_reads_as_no_minted_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    monkeypatch.setattr(sizing, "_repo_root", lambda p: str(tmp_path))
    _stage_touches(tmp_path, _SIZING)
    assert hook.unfired_sizings({"cwd": str(tmp_path)}, SID) == ([_SIZING], [_SIZING])


_PENDING = f"state/sizings/{_TODAY}-demo-aaaaaa.yaml"


@pytest.fixture
def pending_sizing(undirected, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real S sizing the session touched in the tmp repo, no run minted; the sized state is the real probe."""
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.session import touch_record
    from coordinator_core.session.engine_route_state import session_sizing_state
    from coordinator_core.session_hub_path import session_dir_for

    root, _ = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", session_sizing_state)
    (root / _PENDING).parent.mkdir(parents=True)
    (root / _PENDING).write_text("route: s\n")
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=_PENDING, name=None)
    assert hook.unfired_sizings({"cwd": str(root)}, SID) == ([_PENDING], [_PENDING])
    return root


@pytest.mark.parametrize("cmd", list(_STEERING_AND_READS.values()), ids=list(_STEERING_AND_READS))
def test_steering_and_reads_are_admitted_beside_a_genuinely_pending_sizing(pending_sizing, cmd) -> None:
    assert _run(pending_sizing, cmd) is None


def test_a_pending_month_layout_sizing_is_staged_and_named_in_the_deny(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.session import touch_record
    from coordinator_core.session.engine_route_state import session_sizing_state
    from coordinator_core.session_hub_path import session_dir_for

    root, _ = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", session_sizing_state)
    (root / _SIZING).parent.mkdir(parents=True)
    (root / _SIZING).write_text("route: s\n")
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=_SIZING, name=None)
    assert hook.unfired_sizings({"cwd": str(root)}, SID) == ([_SIZING], [_SIZING])
    text = str(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert "has not fired" in text and _SIZING in text


def test_a_product_heredoc_is_denied_naming_the_genuinely_pending_sizing(pending_sizing) -> None:
    text = str(_run(pending_sizing, _heredoc(str(pending_sizing / "pkg" / "mod.py"))))
    assert "has not fired" in text and _PENDING in text


def test_the_deny_names_a_missing_warp_dir(pending_sizing) -> None:
    text = str(_run(pending_sizing, _heredoc(str(pending_sizing / "pkg" / "mod.py"))))
    assert "state/warp" in text and "missing" in text and _PENDING in text


def test_the_deny_omits_the_warp_dir_cause_when_the_dir_is_readable(pending_sizing) -> None:
    (pending_sizing / "state" / "warp").mkdir(parents=True)
    text = str(_run(pending_sizing, _heredoc(str(pending_sizing / "pkg" / "mod.py"))))
    assert "has not fired" in text and _PENDING in text and "missing" not in text and "unreadable" not in text


_PAD = "scratchpad"


@pytest.fixture
def pad(undirected, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A session scratchpad under a registry scratch root that is neither the repo nor the temp dir."""
    from coordinator_core import temp_layout

    base = tmp_path / "scratch-root"
    (base / _PAD).mkdir(parents=True)
    monkeypatch.setattr(temp_layout, "scratch_root", lambda repo_root=None: base)
    return base / _PAD


def _witnesses(pad_dir: Path) -> dict:
    receipt = str(pad_dir / "receipt.json")
    return {
        "A-python-json-load-write-key": (
            f"python3.13 -c \"import json; d = json.load(open('{receipt}')); "
            "print(d['write_ok'], d['writes'], 'coordinator_core/foo.py')\""
        ),
        "B1-send-tail": "unimatrix-send --to example-retrieval-repo 'check coordinator_core/foo.py then write it' 2>&1 | tail -1",
        "B2-cd": "cd example-retrieval-repo",
        "B3-git-grep-head": "git grep -n write_ok -- coordinator_core | head -5",
        "B-combined": (
            "unimatrix-send --to example-retrieval-repo 'check coordinator_core/foo.py' 2>&1 | tail -1; "
            "cd example-retrieval-repo; git grep -n write_ok -- coordinator_core | head -5"
        ),
        "3-revise-substitution": "coordinator-invoke workflow.revise \"$(cat scratch/revise.json)\"",
        "3-revise-bare-substitution": "coordinator-invoke workflow.revise $(cat scratch/revise.json)",
        "3-revise-backtick": "coordinator-invoke workflow.revise `cat scratch/revise.json`",
        "4-scratch-heredoc": "cat > scratch/revise.json <<EOF\n{\"note\": \"edit coordinator_core/foo.py\"}\nEOF",
        "4-scratch-heredoc-py-body": "cat > scratch/note.py <<'EOF'\nx = 1\nEOF",
        "5-scratchpad-heredoc": f"cat > {pad_dir / 'probe.py'} <<'EOF'\nx = 1\nEOF",
    }


@pytest.mark.parametrize("name", list(_witnesses(Path("/p"))))
def test_the_witness_commands_are_never_denied(pad, name) -> None:
    cmd = _witnesses(pad)[name]
    assert not _denied(_run(pad.parent.parent / "repo", cmd)), name


@pytest.mark.parametrize(
    "name",
    ["A-python-json-load-write-key", "B1-send-tail", "B2-cd", "B3-git-grep-head", "B-combined",
     "3-revise-substitution", "3-revise-bare-substitution", "3-revise-backtick"],
)
def test_the_read_only_witnesses_classify_as_steering_or_read_only(pad, name) -> None:
    assert guard.is_steering_or_read_only(_witnesses(pad)[name]), name


@pytest.mark.parametrize(
    "cmd",
    [
        "git grep -n x > pkg/mod.py",
        "git grep -Osh x",
        "git grep --open-files-in-pager=sh x",
        "python3 -c \"import subprocess; subprocess.run(['touch', 'pkg/mod.py'])\"",
        "python3 -c \"import pathlib; pathlib.Path('pkg/mod.py').open('w')\"",
        "python3 -c \"import os; os.open('pkg/mod.py', os.O_WRONLY)\"",
        "echo $(tee pkg/mod.py)",
        "echo \"$(cat > pkg/mod.py)\"",
        "echo `cat x > pkg/mod.py`",
        "echo $(unterminated",
        "coordinator-invoke workflow.revise \"$(python3 -c \"open('pkg/mod.py','w').write('x')\")\"",
        "python3 -c \"import pathlib; pathlib.Path('pkg/mod.py').write_text('x')\"",
        "python3 -c \"import os; os.rename('pkg/a.py', 'pkg/mod.py')\"",
        "python3 -c \"import shutil; shutil.copy('pkg/a.py', 'pkg/mod.py')\"",
        "python3 -c \"import json; json.dump({}, open('pkg/mod.json', 'w'))\"",
    ],
)
def test_a_write_hiding_in_an_admitted_shape_is_still_not_steering_or_read_only(undirected, cmd) -> None:
    assert not guard.is_steering_or_read_only(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "echo $(tee pkg/mod.py)",
        "git grep -n x > pkg/mod.py",
        "python3 -c \"import pathlib; pathlib.Path('pkg/mod.py').write_text('x')\"",
        "cat > src/scratch_utils/mod.py <<'EOF'\nx = 1\nEOF",
        "cat > pkg/scratchpad/mod.py <<'EOF'\nx = 1\nEOF",
    ],
    ids=["subst-tee", "git-grep-redirect", "pathlib-write-text", "scratch-in-a-name", "scratchpad-in-repo"],
)
def test_a_product_write_stays_denied_beside_the_widened_classifier(undirected, cmd) -> None:
    root, _ = undirected
    assert _denied(_run(root, cmd))


def test_the_scratch_target_never_reaches_hand_write_deny(pad, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    real = hook.hand_write_deny
    monkeypatch.setattr(hook, "hand_write_deny", lambda payload, sid, path, *a, **k: seen.append(path) or real(payload, sid, path, *a, **k))
    root = pad.parent.parent / "repo"
    for cmd in ("cat > scratch/note.py <<'EOF'\nx = 1\nEOF", f"cat > {pad / 'probe.py'} <<'EOF'\nx = 1\nEOF"):
        assert _run(root, cmd) is None
    assert seen == []
    assert _denied(_run(root, "cat > pkg/mod.py <<'EOF'\nx = 1\nEOF"))
    assert seen == [str(root / "pkg" / "mod.py")]


def test_the_session_scratch_root_is_a_coordination_artifact_and_a_sibling_of_it_is_not(pad, tmp_path: Path) -> None:
    assert hook.is_coordination_artifact(str(pad / "x.py"))
    assert hook.is_coordination_artifact(str(pad.parent / "x.py"))
    assert not hook.is_coordination_artifact(str(tmp_path / "scratch-root-sibling" / "x.py"))
    assert not hook.is_coordination_artifact(str(tmp_path / "repo" / "pkg" / "x.py"))


def test_the_deny_names_the_judged_write_target(undirected) -> None:
    root, _ = undirected
    text = str(_run(root, "cat > src/mod.py <<'EOF'\nx = 1\nEOF"))
    assert "Judged write: src/mod.py." in text


def test_the_deny_names_the_target_of_an_absolute_path_repo_relative(undirected) -> None:
    root, _ = undirected
    text = str(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert "Judged write: pkg/mod.py." in text and str(root) not in text.split("Judged write:")[1].split(".", 1)[0]


def test_the_deny_names_an_unreadable_warp_dir(pending_sizing, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    (pending_sizing / "state" / "warp").mkdir(parents=True)
    real = os.listdir

    def deny(p="."):
        if str(p).replace("\\", "/").endswith("state/warp"):
            raise PermissionError("denied")
        return real(p)

    monkeypatch.setattr(os, "listdir", deny)
    text = str(_run(pending_sizing, _heredoc(str(pending_sizing / "pkg" / "mod.py"))))
    assert "unreadable" in text and _PENDING in text


_STALE = "state/sizings/2026-12-06-scorecard-05.yaml"


@pytest.mark.parametrize("name", ["A-python-json-load-write-key", "B1-send-tail", "B2-cd", "B3-git-grep-head", "B-combined"])
def test_witness_a_and_each_b_segment_get_an_offline_verdict_with_a_stale_sizing_touched(pad, name) -> None:
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.session import touch_record
    from coordinator_core.session_hub_path import session_dir_for

    root = pad.parent.parent / "repo"
    (root / _STALE).parent.mkdir(parents=True, exist_ok=True)
    (root / _STALE).write_text("route: s\n")
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    stamp = _dt.datetime(2026, 12, 8, 11, tzinfo=_dt.timezone.utc).timestamp()
    touch_record.append_event(sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=_STALE, timestamp=stamp, name=None)
    record = _run(root, _witnesses(pad)[name])
    print(f"VERDICT {name:<30} {'deny' if _denied(record) else 'none' if record is None else 'advisory'}")
    assert not _denied(record) and "scorecard-05" not in str(record)
