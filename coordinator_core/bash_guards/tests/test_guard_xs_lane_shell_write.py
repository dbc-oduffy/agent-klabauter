"""`xs-lane-shell-write`: an EM Bash write to a product path is advised (never denied; `_denied`
means the advisory came back) unless recovery or a PM hand-work turn admits it, and a write is counted against the XS lane budget the Edit/Write
hook enforces. Repos are hand-built loose git objects; the guard is driven directly through `check`."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json as _json
import os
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
    """The hand-write judgement advisory the guard issues for `cmd` (the envelope), else None. `check`
    never denies; a judged product write now surfaces as this advisory instead."""
    body = {"session_id": SID, "cwd": str(root), **payload}
    envelope = guard.verdict(cmd, SID, str(root), body)
    text = str((envelope or {}).get("hookSpecificOutput", {}))
    judged = "Judged write:" in text and "hand write is allowed" not in text
    return envelope if judged else None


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
    assert guard.check(_heredoc(str(root / "pkg" / "mod.py")), SID, str(root), {"session_id": SID, "cwd": str(root)}) is None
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


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 /x/unimatrix-send.py --to em --message \"please run python3 -c and write the file\"",
        "python3 /x/unimatrix-send.py --message 'then node -e to write and unlink it'",
        "unimatrix-send --message \"try bash -s and append a line\"",
    ],
    ids=["double-quoted-message", "single-quoted-message", "bare-sender"],
)
def test_an_interpreter_phrase_inside_a_quoted_argument_is_not_an_inline_body(cmd) -> None:
    assert not guard._interpreter_body_write(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 -c \"open('pkg/mod.py', 'w').write('x')\"",
        "python3 /x/unimatrix-send.py --message 'hi'; python3 -c \"open('pkg/mod.py','w').write('x')\"",
        "echo 'it is' && node -e \"fs.writeFileSync('x','1')\"",
        "ruby -e 'File.write(\"pkg/mod.rb\", \"x\")'",
    ],
    ids=["plain", "after-a-quoted-message", "after-quoted-echo", "bash-c-single-quoted-body"],
)
def test_a_real_interpreter_inline_body_is_still_a_body_write(cmd) -> None:
    assert guard._interpreter_body_write(cmd)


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
    assert not _denied(record)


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
    """True when `_run` returned the hand-write judgement advisory (the write the guard used to deny)."""
    return record is not None


def test_em_product_shell_write_is_advised_with_no_lane_and_no_ask(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))
    assert xb.read_lane(root, SID) is None


@pytest.mark.parametrize("cmd", list(_WRITE_SHAPES.values()), ids=list(_WRITE_SHAPES))
def test_em_interpreter_body_write_to_product_path_is_advised(undirected, cmd) -> None:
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


def test_shell_write_to_state_cross_repo_is_admitted(undirected) -> None:
    root, _ = undirected
    draft = str(root / "state" / "cross-repo" / "outbox" / "x.md")
    assert _run(root, _heredoc(draft)) is None
    assert _run(root, "printf x >> state/cross-repo/outbox/x.md") is None


@pytest.mark.parametrize("dest", ["state/bug-backlog/x.yaml", "state/warp/r1/halted.json"])
def test_a_state_record_heredoc_is_admitted_and_never_judged_through_dispatch(undirected, monkeypatch: pytest.MonkeyPatch, dest) -> None:
    root, _ = undirected
    seen: list = []
    for name in ("hand_write_deny", "advised_deny_envelope", "shell_write_budget"):
        real = getattr(hook, name)
        monkeypatch.setattr(hook, name, lambda *a, _real=real, **k: seen.append(a) or _real(*a, **k))
    state_cmd = f"cat > {dest} <<'EOF'\nk: v\nEOF"
    out = _decision(_dispatch_run(root, state_cmd))
    assert out.get("permissionDecision") != "deny"
    assert seen == []
    assert _run(root, state_cmd) is None
    assert _run(root, _heredoc(str(root / dest))) is None
    assert seen == []
    product = _decision(_dispatch_run(root, "cat > pkg/mod.py <<'EOF'\nx = 1\nEOF"))
    assert product.get("permissionDecision") != "deny"
    assert _denied(_run(root, f"cat > {dest} <<'EOF'\nk: v\nEOF\nprintf x >> pkg/mod.py"))


def test_a_nested_state_dir_and_the_bare_state_name_are_not_state_records(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, "printf x >> pkg/state/bug-backlog/x.py"))
    assert _denied(_run(root, "printf x >> state/../pkg/mod.py"))


@pytest.mark.parametrize("dest", [".coordinator-local/memo-outbox/m.md", "state/cross-repo/outbox/m.md"])
def test_memo_drafting_body_naming_product_paths_is_admitted(undirected, dest) -> None:
    root, _ = undirected
    body = "see coordinator_core/foo.py and python -c write\n"
    assert _run(root, _heredoc(str(root / dest), body)) is None
    cmd = f"python3 - > {dest} <<'EOF'\nimport sys; sys.stdout.write('see coordinator_core/foo.py')\nEOF"
    assert _run(root, cmd) is None


def test_product_writes_beside_or_without_a_memo_target_stay_denied(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, "printf x >> pkg/mod.py"))
    assert _denied(_run(root, "printf x >> state/cross-repo/o.md && printf x >> pkg/mod.py"))
    body_write = "python3 - <<'EOF'\nopen('pkg/mod.py','w').write('y')\nEOF"
    assert _denied(_run(root, body_write))


def test_a_nested_state_cross_repo_exempts_nothing(undirected, tmp_path: Path) -> None:
    root, _ = undirected
    assert hook._is_cross_repo_state(str(root / "state" / "cross-repo" / "x.md"))
    assert not hook._is_cross_repo_state(str(root / "pkg" / "state" / "cross-repo" / "x.py"))
    assert not hook._is_cross_repo_state(str(tmp_path / "state" / "cross-repo" / "x.py"))
    assert _denied(_run(root, "printf x >> pkg/state/cross-repo/x.py"))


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


@pytest.mark.parametrize(
    "cmd",
    [
        'D=~/X/ladder-engines/klab-src-1; for f in a.py b.py; do echo x > "$D/$f"; done',
        'for f in a.py b.py; do cat src/$f > "$D/$f"; done',
        "echo x > ${OUT}/mod.py",
        "echo x > $(mktemp -d)/mod.py",
    ],
)
def test_a_redirect_to_an_unresolved_variable_path_is_never_denied(pending_sizing, cmd) -> None:
    assert _run(pending_sizing, cmd) is None


def test_a_redirect_outside_the_repo_is_never_denied(pending_sizing, tmp_path: Path) -> None:
    outside = tmp_path / "klab-src-1" / "mod.py"
    assert _run(pending_sizing, f"echo x > {outside}") is None


def test_a_resolved_in_repo_redirect_in_a_loop_is_still_denied(pending_sizing) -> None:
    assert _denied(_run(pending_sizing, "for f in a; do echo x > coordinator_core/foo.py; done"))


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
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("route: s\n")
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
    assert [os.path.normpath(p) for p in seen] == [str(root / "pkg" / "mod.py")]


def test_the_session_scratch_root_is_a_coordination_artifact_and_a_sibling_of_it_is_not(pad, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook, "_enclosing_repo_root", lambda p: str(tmp_path))  # a `scratch` ancestor of tmp_path must not decide the verdict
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


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory beside the repo on no registry scratch root: a session scratchpad stand-in."""
    d = tmp_path / "session-scratchpad"
    d.mkdir()
    return d


def _outside_witnesses(out: Path) -> dict:
    p = str(out).replace("\\", "/")
    return {
        "1-python-json-load-open-run-json": (
            "python3 -c \"import json,glob; d=json.load(open(glob.glob('state/warp/*/run.json')[0])); print(d.get('status'))\""
        ),
        "1-python-open-join-single-letter-name": (
            "python3 -c \"import json,os; print(json.load(open(os.path.join('state/warp/x', 'a'))))\""
        ),
        "2-mkdir-and-git-show-redirect": f"mkdir -p {p} && git show HEAD:a.py > {p}/base",
        "3-scratch-heredoc": f"cat > {p}/f.txt <<'EOF'\nhi\nEOF",
        "3-scratch-heredoc-py-body": f"cat > {p}/probe.py <<'EOF'\nx = 1\nEOF",
        "3-scratch-redirect-append": f"echo x >> {p}/log",
        "3-scratch-python-writes-outside": f"python3 -c \"open('{p}/o.txt', 'w').write('x')\"",
    }


@pytest.mark.parametrize("name", list(_outside_witnesses(Path("/p"))))
def test_a_witnessed_shape_is_not_denied_with_a_run_live_and_not_fired(undirected, outside, name) -> None:
    root, _ = undirected
    assert _run(root, _outside_witnesses(outside)[name]) is None, name


@pytest.mark.parametrize("name", list(_outside_witnesses(Path("/p"))))
def test_a_witnessed_shape_is_not_denied_beside_a_pending_sizing(pending_sizing, outside, name) -> None:
    assert not _denied(_run(pending_sizing, _outside_witnesses(outside)[name])), name


def test_the_outside_witnesses_are_denied_once_aimed_into_the_repo(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, "mkdir -p pkg && git show HEAD:a.py > pkg/base.py"))
    assert _denied(_run(root, "cat > pkg/f.py <<'EOF'\nhi\nEOF"))


def test_a_target_outside_the_repo_reaches_neither_the_deny_nor_the_budget(undirected, outside, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    seen: list = []
    stray = projection.ShellWrite(str(outside / "stray.py"), None, False)
    monkeypatch.setattr(projection, "shell_writes", lambda *a, **k: [stray])
    monkeypatch.setattr(hook, "hand_write_deny", lambda *a, **k: seen.append("deny"))
    monkeypatch.setattr(hook, "shell_write_budget", lambda *a, **k: seen.append("budget"))
    assert _run(root, f"cat > {outside / 'stray.py'} <<'EOF'\nx = 1\nEOF") is None
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        "print(open(os.path.join(d, 'a')).read())",
        "print(json.load(open(p, 'r', encoding='utf-8')))",
        "print(json.load(open(p, mode='rb')))",
        "print(sorted(json.load(open(f)) for f in glob.glob('x')))",
    ],
)
def test_a_read_mode_open_is_not_a_python_body_write(body) -> None:
    assert not guard._PY_BODY_WRITE_RE.search(body)


@pytest.mark.parametrize(
    "body",
    [
        "open(os.path.join(d, 'a'), 'w').write(x)",
        "open(p, mode='a')",
        "open(p, encoding='utf-8', mode='w')",
        "json.dump(x, open(p, 'wb'))",
        "open(p, 'r+')",
    ],
)
def test_a_write_mode_open_is_still_a_python_body_write(body) -> None:
    assert guard._PY_BODY_WRITE_RE.search(body)


_BATON_REL = "state/handoffs/2026-12/2026-12-09-scaffold-fill.md"
_RAW_BATON = "---\ntitle: PLACEHOLDER title\nsummary: PLACEHOLDER summary\n---\n\n## Context\n\n<!-- Replace with the context -->\n"
_FILLED_BATON = "---\ntitle: Real title\nsummary: Real summary\n---\n\n## Context\n\nFilled.\n"


def _record_handoff_apply(home: Path, root: Path, session: str, *, withheld: str | None, run: str = "a" * 32) -> None:
    run_dir = home / "ceremony-runs" / run
    run_dir.mkdir(parents=True)
    request = {"phase": "apply", "session_id": session, "ceremony": "handoff", "repo_root": str(root)}
    decision = {"commit_withheld": {"path": withheld, "reasons": ["summary is still the scaffold placeholder"]}} if withheld else {}
    (run_dir / "request.json").write_text(_json.dumps(request), encoding="utf-8")
    (run_dir / "result.json").write_text(_json.dumps({"decision_object": decision}), encoding="utf-8")


@pytest.fixture
def scaffolded(undirected, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    root, sha = undirected
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    (root / _BATON_REL).parent.mkdir(parents=True)
    (root / _BATON_REL).write_text(_RAW_BATON, encoding="utf-8")
    _record_handoff_apply(home, root, SID, withheld=_BATON_REL)
    return root, str(home)


_FILL_PY = (
    "python3 - <<'PY'\nfrom pathlib import Path\n"
    "Path('" + _BATON_REL + "').write_text('Context: edit coordinator_core/foo.py and a.py next.')\nPY"
)


_FILL_MIXED_PY = _FILL_PY.replace("\nPY", "\nPath('coordinator_core/foo.py').write_text('x')\nPY")


def test_a_shell_write_filling_the_ceremony_scaffolded_baton_is_admitted_under_a_live_run(scaffolded) -> None:
    root, _ = scaffolded
    assert _run(root, _FILL_PY) is None


def test_the_same_fill_is_denied_with_no_ceremony_record(undirected, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "empty-home"))
    (root / _BATON_REL).parent.mkdir(parents=True)
    (root / _BATON_REL).write_text(_RAW_BATON, encoding="utf-8")
    assert _denied(_run(root, _FILL_MIXED_PY))


def test_a_write_to_another_in_repo_path_in_the_same_session_is_still_denied(scaffolded) -> None:
    root, _ = scaffolded
    assert _denied(_run(root, _heredoc(str(root / "pkg" / "mod.py"))))


@pytest.mark.parametrize(
    "extra",
    [
        "printf x > pkg/mod.py",
        "cat > pkg/mod.py <<'EOF'\nx = 1\nEOF",
    ],
)
def test_a_mixed_command_with_an_owed_and_a_non_owed_target_stays_denied(scaffolded, extra) -> None:
    root, _ = scaffolded
    assert _denied(_run(root, f"printf done >> {_BATON_REL}\n{extra}"))


def test_an_interpreter_body_writing_a_quoted_product_path_beside_the_baton_stays_denied(scaffolded) -> None:
    root, _ = scaffolded
    cmd = f"python3 - <<'PY'\nfrom pathlib import Path\nPath('{_BATON_REL}').write_text('x')\nPath('pkg/mod.py').write_text('y')\nPY"
    assert _denied(_run(root, cmd))


def test_a_filled_baton_is_no_longer_owed(scaffolded) -> None:
    root, _ = scaffolded
    assert _run(root, _FILL_PY) is None
    (root / _BATON_REL).write_text(_FILLED_BATON, encoding="utf-8")
    assert _denied(_run(root, _FILL_MIXED_PY))


@pytest.mark.parametrize("who", ["other-session", "other-ceremony", "other-repo"])
def test_a_record_of_another_session_ceremony_or_repo_owes_nothing(scaffolded, tmp_path: Path, who) -> None:
    root, home = scaffolded
    run_dir = Path(home) / "ceremony-runs" / ("a" * 32)
    request = _json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
    request.update({"other-session": {"session_id": "someone-else"}, "other-ceremony": {"ceremony": "pickup"}, "other-repo": {"repo_root": str(tmp_path / "elsewhere")}}[who])
    (run_dir / "request.json").write_text(_json.dumps(request), encoding="utf-8")
    assert _denied(_run(root, _FILL_MIXED_PY))


def test_the_owed_fill_passes_dispatch_and_a_non_owed_write_is_denied_through_dispatch(scaffolded) -> None:
    root, _ = scaffolded
    assert _decision(_dispatch_run(root, _FILL_PY)).get("permissionDecision") != "deny"
    assert _decision(_dispatch_run(root, _heredoc(str(root / "pkg" / "mod.py")))).get("permissionDecision") != "deny"


def test_apostrophes_in_an_earlier_heredoc_body_do_not_hide_a_later_interpreter_body_write() -> None:
    from coordinator_core.bash_guards.guard_xs_lane_shell_write import _interpreter_body_write, _quoted_offsets

    cmd = "cat <<EOF\nit's data, don't mask\nEOF\npython3 -c \"open('pkg/mod.py','w').write('x')\""
    assert _interpreter_body_write(cmd)
    flags = _quoted_offsets(cmd)
    assert flags is not None and not flags[cmd.index("python3")]


def test_an_interpreter_name_inside_a_heredoc_body_is_still_data() -> None:
    from coordinator_core.bash_guards.guard_xs_lane_shell_write import _interpreter_body_write

    assert not _interpreter_body_write("cat <<EOF\npython3 -c \"open('a','w').write('x')\"\nEOF")


_WRITE_RUN = "warp-2026-12-09-git-path-write-set-and-xs-guard-read-813592-20261209T221820-1f7d7f"
_LEG = f"state/warp/{_WRITE_RUN}/test-leg.json"
_CD = "cd state/warp/run-shutil-fix && "
_READ_BODIES = {
    "json-load-open": f"import json; d = json.load(open('{_LEG}')); print(d)",
    "open-r": f"print(open('{_LEG}', 'r').read())",
    "pathlib-read-text": f"import pathlib; print(pathlib.Path('{_LEG}').read_text())",
    "pathlib-open-r": f"import pathlib; print(pathlib.Path('{_LEG}').open('r').read())",
}
_PRODUCT = "pkg/mod.py"
_WRITE_BODIES = {
    "open-w": f"open('{_PRODUCT}', 'w').write('x')",
    "open-a": f"open('{_PRODUCT}', 'a')",
    "write-text": f"import pathlib; pathlib.Path('{_PRODUCT}').write_text('x')",
}


@pytest.mark.parametrize("prefix", ["", "cd . && ", _CD], ids=["bare", "compound", "cd-into-shutil-dir"])
@pytest.mark.parametrize("name", list(_READ_BODIES))
def test_a_read_only_python_c_of_a_run_artifact_passes_through_check(undirected, prefix, name) -> None:
    root, _ = undirected
    assert _run(root, f'{prefix}python3 -c "{_READ_BODIES[name]}"') is None


@pytest.mark.parametrize("prefix", ["", "cd . && ", _CD], ids=["bare", "compound", "cd-into-shutil-dir"])
@pytest.mark.parametrize("name", list(_WRITE_BODIES))
def test_a_python_c_write_of_a_run_artifact_is_still_denied_through_check(undirected, prefix, name) -> None:
    root, _ = undirected
    assert _denied(_run(root, f'{prefix}python3 -c "{_WRITE_BODIES[name]}"'))


def test_a_write_marker_before_the_interpreter_is_not_its_body() -> None:
    assert not guard._interpreter_body_write(_CD + "python3 -c \"import json; json.load(open('t.json'))\"")
    assert not guard._interpreter_body_write("echo x.write_text(1) | python3 -c \"import sys; print(sys.stdin.read())\"")
    assert guard._interpreter_body_write(_CD + "python3 -c \"open('t.json', 'w')\"")


_READ_SHAPES = {
    "sed-n-test-file": "sed -n '1,5p' a.py | python3 -c \"import sys; print('write', sys.stdin.read())\"",
    "node-e-property-access": "node -e \"const c = {name: 'a', value: 'b'}; console.log('write', c.name+'='+c.value)\"",
    "python-c-comparison": "python3 -c \"print('write', store.query<5)\"",
    "runner-positional-arg": "node -e \"console.log('write')\" node_modules/@playwright/test/cli.js",
}


@pytest.mark.parametrize("name", list(_READ_SHAPES))
def test_a_read_that_an_interpreter_body_dresses_as_a_write_is_not_denied(undirected, name) -> None:
    root, _ = undirected
    (root / "node_modules" / "@playwright" / "test").mkdir(parents=True)
    (root / "node_modules" / "@playwright" / "test" / "cli.js").write_text("")
    assert not _denied(_run(root, _READ_SHAPES[name])), name


@pytest.mark.parametrize(
    "cmd",
    [
        "node -e \"require('fs').writeFileSync('pkg/mod.py', 'x')\"",
        "python3 -c \"open('pkg/mod.py', 'w').write('x')\"",
        "sed -i 's/a/b/' a.py",
        "echo x > pkg/mod.py",
    ],
    ids=["node-write-literal", "python-open-w", "sed-i", "redirect"],
)
def test_a_real_write_is_still_denied(undirected, cmd) -> None:
    root, _ = undirected
    assert _denied(_run(root, cmd))


@pytest.mark.parametrize(
    "cmd",
    [
        "coordinator-invoke.exe ceremony.commit_v2 --params-file scratch/p.json",
        "python /x/bin/coordinator-invoke.py test_verdict.record --params-file scratch/p.json",
        "python3 -m coordinator_core.invoke ceremony.commit_v2 --params-file scratch/p.json",
    ],
)
def test_every_spelling_of_the_invoke_door_is_steering(cmd) -> None:
    assert guard.is_steering_or_read_only(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "python /x/bin/other.py --params-file scratch/p.json",
        "python3 -m coordinator_core.other ceremony.commit_v2",
        "python /x/bin/coordinator-invoke.py ceremony.commit_v2 > coordinator_core/foo.py",
    ],
)
def test_a_lookalike_of_the_invoke_door_is_not_steering(cmd) -> None:
    assert not guard.is_steering_or_read_only(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "systemctl show x.service",
        "systemctl --user status x.service",
        "systemctl --system is-active x.service",
        "systemctl --user show -p ActiveState x.service",
        "systemctl --user --property ExecStart show x.service",
        "systemctl is-enabled x.service",
        "systemctl is-failed x.service",
        "systemctl --user list-units --type service",
        "systemctl list-unit-files",
        "systemctl cat x.service",
        "systemctl --user status x.service 2>&1 | grep -c Active",
    ],
)
def test_a_systemctl_query_verb_is_read_only_and_names_no_write_target(undirected, cmd) -> None:
    root, _ = undirected
    assert guard.is_steering_or_read_only(cmd)
    assert _run(root, cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "systemctl --user restart x.service",
        "systemctl start x.service",
        "systemctl stop x.service",
        "systemctl enable x.service",
        "systemctl edit x.service",
        "systemctl --user -p Foo restart x.service",
        "systemctl",
        "systemctl --user",
        "systemctl show x.service > pkg/mod.py",
        "systemctl show x.service && cat > pkg/mod.py <<'EOF'\nx\nEOF",
    ],
)
def test_a_systemctl_mutating_or_verbless_command_is_not_read_only(cmd) -> None:
    assert not guard.is_steering_or_read_only(cmd)


def test_a_systemctl_query_redirected_into_a_product_path_is_still_denied(undirected) -> None:
    root, _ = undirected
    assert _denied(_run(root, "systemctl show x.service > pkg/mod.py"))


_PLAN_REL = "docs/plans/2026-12/2026-12-11-landing-d8e848"
_RECONSTRUCT_BODY = (
    "import os, subprocess, sys, tempfile\n"
    "src = sys.argv[1]\n"
    "tmp = tempfile.mkdtemp()\n"
    "env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'), GIT_OBJECT_DIRECTORY=os.path.join(tmp, 'obj'))\n"
    "for name in os.listdir(src):\n"
    "    subprocess.run(['git', 'update-index', '--add', name], env=env, cwd=src)\n"
    "print(subprocess.run(['git', 'write-tree'], env=env, capture_output=True, text=True).stdout)\n"
)


def _plan_dir(root: Path) -> str:
    plan = root / _PLAN_REL
    plan.mkdir(parents=True)
    (plan / "plan.md").write_text("# plan\n")
    return str(plan).replace("\\", "/")


def _reconstruct(plan: str, body: str = _RECONSTRUCT_BODY) -> str:
    return f"python3 - {plan} <<'EOF'\n{body}EOF"


def test_a_disposable_reconstruction_reading_a_plan_dir_names_no_write_target(env) -> None:
    root, _ = env
    plan = _plan_dir(root)
    cmd = _reconstruct(plan)
    assert projection.shell_writes(cmd, str(root), str(root)) == []
    assert guard._unprojectable_extras(cmd, str(root), str(root), []) == []


def test_a_disposable_reconstruction_reading_a_plan_dir_is_allowed_at_default_arguments(undirected) -> None:
    root, _ = undirected
    assert _run(root, _reconstruct(_plan_dir(root))) is None


@pytest.mark.parametrize(
    "body",
    [
        "import os, sys\nopen(os.path.join(sys.argv[1], 'x.md'), 'w').write('x')\n",
        "import sys\nfrom pathlib import Path\nd = Path(sys.argv[1])\n(d / 'x.md').write_text('x')\n",
        "import sys\nopen(sys.argv[1] + '/x.md', 'w').write('x')\n",
        "import shutil, sys\nshutil.copy('a.py', sys.argv[1])\n",
        "import shutil, sys\ndst = sys.argv[1]\nshutil.rmtree(dst)\n",
        "import sys\nfor p in sys.argv[1:]:\n    open(p, 'w').write('x')\n",
        "import sys\na, b = sys.argv[1:3]\nopen(b, 'w').write('x')\n",
        "import sys\nfor p in [q for q in sys.argv[1:]]:\n    open(p, 'w').write('x')\n",
        "import subprocess, sys\nsubprocess.run(['cp', 'a', sys.argv[1] + '/x.md'])\n",
        "import os, sys\nos.system('cp a ' + sys.argv[1])\n",
        "import os, sys\nos.makedirs(sys.argv[1])\n",
        "import shutil, sys\nshutil.copytree('a', sys.argv[1])\n",
    ],
    ids=[
        "open-join", "path-write-text", "open-concat", "copy-dest", "rmtree-bound", "for-loop", "tuple-unpack",
        "comprehension", "subprocess-cp", "os-system", "makedirs", "copytree",
    ],
)
def test_a_heredoc_that_writes_through_its_argument_still_names_the_plan_dir(undirected, body) -> None:
    root, _ = undirected
    plan = _plan_dir(root)
    cmd = _reconstruct(plan, body)
    extras = guard._unprojectable_extras(cmd, str(root), str(root), [])
    assert os.path.normpath(plan) in [os.path.normpath(e.abs_path) for e in extras]


def test_a_heredoc_that_writes_a_literal_plan_path_is_still_judged(undirected) -> None:
    root, _ = undirected
    plan = _plan_dir(root)
    cmd = _reconstruct(plan, f"open('{plan}/x.md', 'w').write('x')\n")
    paths = {os.path.normpath(e.abs_path) for e in guard._unprojectable_extras(cmd, str(root), str(root), [])}
    assert os.path.normpath(plan + "/x.md") in paths


def test_a_plan_dir_argument_to_a_separate_write_command_is_still_judged(undirected) -> None:
    root, _ = undirected
    plan = _plan_dir(root)
    cmd = f"cp a.py {plan}/x.md; " + _reconstruct(plan)
    paths = {os.path.normpath(t.abs_path) for t in projection.shell_writes(cmd, str(root), str(root))}
    paths |= {os.path.normpath(e.abs_path) for e in guard._unprojectable_extras(cmd, str(root), str(root), [])}
    assert os.path.normpath(plan + "/x.md") in paths


_TEMP_HEAD = "import os, subprocess, sys, tempfile\nimport pathlib, shutil\ntd = tempfile.mkdtemp()\n"
_TEMP_BASED_INPUT_BODIES = {
    "join-mirror": "os.makedirs(os.path.join(td, sys.argv[1]))\n",
    "path-mirror": "(pathlib.Path(td) / sys.argv[1]).mkdir(parents=True)\n",
    "copytree-into-temp": "shutil.copytree(sys.argv[1], os.path.join(td, 'p'))\n",
    "git-string-spawn": "os.system(f'GIT_INDEX_FILE={td}/i git --work-tree={sys.argv[1]} add -A')\n",
    "git-concat-spawn": "subprocess.run('git --work-tree=' + sys.argv[1] + ' ls-files', shell=True)\n",
    "with-tempdir": "with tempfile.TemporaryDirectory() as d:\n    os.makedirs(os.path.join(d, sys.argv[1]))\n",
}


@pytest.mark.parametrize("body", list(_TEMP_BASED_INPUT_BODIES.values()), ids=list(_TEMP_BASED_INPUT_BODIES))
def test_a_plan_dir_argument_used_as_input_or_under_an_os_temp_base_is_no_write(undirected, body) -> None:
    root, _ = undirected
    cmd = _reconstruct(_plan_dir(root), _TEMP_HEAD + body)
    assert guard._unprojectable_extras(cmd, str(root), str(root), []) == []
    assert _run(root, cmd) is None


_STILL_JUDGED_BODIES = {
    "git-checkout-string": "os.system('git checkout -- ' + sys.argv[1])\n",
    "git-then-rm": "os.system('git ls-files ' + sys.argv[1] + '; rm -rf ' + sys.argv[1])\n",
    "git-list-checkout": "subprocess.run(['git', 'checkout', '--', sys.argv[1]])\n",
    "git-bisect-list": "subprocess.run(['git', 'bisect', sys.argv[1]])\n",
    "git-filter-branch-list": "subprocess.run(['git', 'filter-branch', sys.argv[1]])\n",
    "git-mergetool-string": "os.system('git mergetool ' + sys.argv[1])\n",
    "git-config-file-string": "os.system('git config --file ' + sys.argv[1] + ' k v')\n",
    "unknown-base-join": "os.makedirs(os.path.join(os.getcwd(), sys.argv[1]))\n",
    "temp-copy-back": "shutil.copytree(os.path.join(td, 'p'), sys.argv[1])\n",
    "temp-src-literal-dst": f"shutil.copytree(td, '{_PLAN_REL}/mirror')\n",
}


@pytest.mark.parametrize("body", list(_STILL_JUDGED_BODIES.values()), ids=list(_STILL_JUDGED_BODIES))
def test_a_plan_dir_write_beside_an_os_temp_base_is_still_judged(undirected, body) -> None:
    root, _ = undirected
    plan = _plan_dir(root)
    cmd = _reconstruct(plan, _TEMP_HEAD + body)
    paths = {os.path.normpath(e.abs_path) for e in guard._unprojectable_extras(cmd, str(root), str(root), [])}
    assert any(p.startswith(os.path.normpath(plan)) for p in paths)


_PATHLIB_HEAD = "from pathlib import Path; "


@pytest.mark.parametrize(
    "body",
    [
        "root = Path('.coordinator-local'); n = 1; (root/f'x-{n}.json').write_text('x')",
        "root = Path('.coordinator-local'); (root/'x').write_text('x')",
        "root = Path('.coordinator-local'); n = 1; open(root/f'x-{n}.json', 'w').write('x')",
        "n = 1; p = Path('.coordinator-local')/f'x-{n}.json'; p.write_text('x')",
    ],
    ids=["fstring-write-text", "constant-write-text", "fstring-open", "inline-bind"],
)
def test_pathlib_division_under_an_untracked_scratch_root_is_not_denied(undirected, body) -> None:
    root, _ = undirected
    cmd = f'python3 -c "{_PATHLIB_HEAD}{body}"'
    assert not _denied(_run(root, cmd))
    literals = guard._py_write_literals(_PATHLIB_HEAD + body)
    assert literals and all(p.startswith(".coordinator-local/") for p in literals)
    assert "root/f" not in literals


def test_pathlib_division_with_a_dynamic_suffix_under_a_tracked_root_is_still_caught(undirected) -> None:
    root, _ = undirected
    body = "root = Path('pkg'); n = 1; (root/f'x-{n}.py').write_text('x')"
    assert guard._py_write_literals(_PATHLIB_HEAD + body) == ["pkg/x-_.py"]
    assert _denied(_run(root, f'python3 -c "{_PATHLIB_HEAD}{body}"'))


def test_pathlib_division_with_no_static_prefix_is_never_denied(undirected) -> None:
    root, _ = undirected
    body = "n = 1; (Path(sys.argv[1])/f'x-{n}.py').write_text('x')"
    assert guard._py_write_literals(_PATHLIB_HEAD + body) == []
    assert not _denied(_run(root, f'python3 -c "{_PATHLIB_HEAD}{body}"'))


def test_a_division_suffix_is_not_a_cwd_relative_write_but_a_real_open_of_it_still_is(undirected) -> None:
    root, _ = undirected
    suffix_only = "root = Path('pkg'); (root/'mod.py').write_text('x')"
    assert _denied(_run(root, f'python3 -c "{_PATHLIB_HEAD}{suffix_only}"'))
    both = "root = Path('.coordinator-local'); (root/'mod.py').write_text('x'); open('mod.py', 'w').write('y')"
    assert _denied(_run(root, f'python3 -c "{_PATHLIB_HEAD}{both}"'))


def _scratchpad_revise(root: Path) -> str:
    pad = Path(tempfile.gettempdir()) / "claude" / "s" / SID / "scratchpad"
    params = (pad / "rev-x.json").as_posix()
    return (
        f"python3 - <<'PY'\nimport json\nopen('{params}', 'w').write(json.dumps({{'run_id': 'warp-x'}}))\nPY\n"
        f"coordinator-invoke workflow.revise --params-file {params}"
    )


@pytest.mark.parametrize("advised", [False, True], ids=["no-lane", "advised-lane"])
def test_a_scratchpad_heredoc_then_coordinator_invoke_is_not_denied_through_dispatch(undirected, advised) -> None:
    root, _ = undirected
    if advised:
        hook.arm_advised(str(root), SID)
    cmd = _scratchpad_revise(root)
    assert _run(root, cmd) is None
    assert guard.verdict(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)}) is None
    assert _decision(_dispatch_run(root, cmd)).get("permissionDecision") != "deny"


def test_the_steering_op_name_is_not_read_as_a_repo_path_in_a_heredoc_command(undirected) -> None:
    root, _ = undirected
    cmd = _scratchpad_revise(root)
    assert guard._unprojectable_extras(cmd, str(root), str(root), []) == []


@pytest.mark.parametrize("advised", [False, True], ids=["no-lane", "advised-lane"])
@pytest.mark.parametrize("cmd", [_heredoc("pkg/mod.py"), "printf x >> pkg/mod.py", *_WRITE_SHAPES.values()])
def test_no_recoverable_write_is_ever_denied(undirected, advised, cmd) -> None:
    root, _ = undirected
    if advised:
        hook.arm_advised(str(root), SID)
    body = {"session_id": SID, "cwd": str(root)}
    assert guard.check(cmd, SID, str(root), body) is None
    envelope = guard.verdict(cmd, SID, str(root), body)
    inner = (envelope or {}).get("hookSpecificOutput", envelope or {})
    assert inner.get("permissionDecision") != "deny"
    assert _decision(_dispatch_run(root, cmd)).get("permissionDecision") != "deny"
    assert not hasattr(envelope, "verdict_kind") or envelope.verdict_kind != "deny"


def test_a_hard_hand_write_verdict_is_rewritten_to_an_advisory_carrying_its_text(undirected) -> None:
    root, _ = undirected
    hard = []
    cmd = _heredoc(str(root / "pkg" / "mod.py"))
    envelope = guard.verdict(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)}, hard)
    inner = envelope["hookSpecificOutput"]
    assert inner.get("permissionDecision") != "deny"
    assert "Judged write:" in inner["additionalContext"]
    assert hard == []


def test_a_hand_write_advisory_does_not_skip_later_product_targets(undirected, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = undirected
    from coordinator_core._hook_envelope import context_only, deny

    seen = []

    def hand_verdict(payload, session_id, path):
        name = Path(path).name
        seen.append(name)
        return deny("PreToolUse", name)

    monkeypatch.setattr(hook, "hand_write_deny", hand_verdict)
    cmd = "printf x > pkg/mod.py; printf y > pkg/other.py"
    envelope = guard.verdict(cmd, SID, str(root), {"cwd": str(root)})
    assert seen == ["mod.py", "other.py"]
    assert envelope == context_only("PreToolUse", "mod.py")


def test_is_coordination_artifact_covers_the_temp_dir_the_session_scratchpad_and_the_scratch_root(
    undirected, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import run_scratch

    scratch = tmp_path / "configured-scratch"
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    pad = tmp_path / "elsewhere" / "claude" / "s" / SID / "scratchpad" / "rev-x.json"
    assert hook.is_coordination_artifact(str(Path(tempfile.gettempdir()) / "x" / "rev.json"))
    assert hook.is_coordination_artifact(str(scratch / "run" / "out.json"))
    assert hook.is_coordination_artifact(str(pad))
    root, _ = undirected
    assert not hook.is_coordination_artifact(str(root / "pkg" / "mod.py"))
    assert not hook.is_coordination_artifact(str(root / "pkg" / "scratchpad" / "mod.py"))


def test_the_xs_lane_shell_write_guard_is_advisory_by_ruling_in_the_deny_registry() -> None:
    from coordinator_core import deny_registry

    assert "xs-lane-shell-write" in deny_registry.ADVISORY_BY_RULING
    assert deny_registry.guard_deny_class("xs-lane-shell-write") is None
    assert guard.check("printf x >> pkg/mod.py", "s", ".") is None


@pytest.mark.parametrize(
    "target",
    [
        "$run/logs/uv-export.log",
        "${run}/probe.py",
        "state/warp/some-run/logs/uv-export.log",
        "state/warp/some-run/logs/probe.py",
    ],
)
@pytest.mark.parametrize("agent_id", [None, "agent-1"], ids=["em", "agent"])
def test_an_unexpanded_var_or_run_logs_write_is_never_judged_or_counted(undirected, target, agent_id) -> None:
    root, sha = undirected
    assert xb.open_xs_lane(root, SID, sha)
    cmd = f"uv export > {target}"
    payload = {"session_id": SID, "cwd": str(root), "agent_id": agent_id}
    assert guard.verdict(cmd, SID, str(root), payload) is None
    assert guard.check(cmd, SID, str(root), payload) is None
    assert xb.read_lane(root, SID)["paths"] == []


def test_a_product_py_write_is_judged_but_check_still_returns_none(undirected) -> None:
    root, _ = undirected
    cmd = _heredoc(str(root / "pkg" / "mod.py"))
    assert _denied(_run(root, cmd))
    assert guard.check(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)}) is None


@pytest.mark.parametrize(
    "command",
    [
        "Get-FileHash -Algorithm SHA256 -LiteralPath 'build.dll'",
        "git diff --name-status --no-renames -z HEAD^ HEAD -- Source Plugins Config '*.uproject' "
        "'Tests/GoalNet/GoalNetAttachmentTests.cpp'",
        "git rev-parse HEAD; git status --porcelain -- Source Plugins Config '*.uproject'; "
        "git diff --name-status --no-renames -z HEAD^ HEAD -- 'Tests/GoalNet/GoalNetAttachmentTests.cpp'; "
        "Get-FileHash -Algorithm SHA256 -LiteralPath 'Binaries/Win64/UnrealEditor-SoccerSimulator.dll'",
    ],
)
def test_a_read_only_powershell_preflight_does_not_consume_the_write_budget(undirected, command) -> None:
    from coordinator_core.host_hooks import cold_chain

    root, sha = undirected
    assert xb.open_xs_lane(root, SID, sha)
    for _ in range(9):
        xb.increment_code_streak(root, SID)
    before = xb.read_lane(root, SID)
    assert cold_chain.shell_write_advisory({
        "tool_name": "PowerShell", "tool_input": {"command": command},
        "session_id": SID, "cwd": str(root),
    }) is None
    assert _decision(_dispatch_run(root, command, tool_name="PowerShell")).get("permissionDecision") != "deny"
    assert xb.read_lane(root, SID) == before


def test_a_multitarget_shell_wrapper_advisory_does_not_advance_the_edit_streak(undirected, monkeypatch) -> None:
    from coordinator_core.host_hooks import cold_chain

    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    for _ in range(9):
        xb.increment_code_streak(root, SID)
    before = xb.read_lane(root, SID)
    command = "printf 'return compile_from_root(project, output_dir)\\n' > wrapper.py; printf x > launcher.py"
    out = _decision(cold_chain.shell_write_advisory({
        "tool_name": "Bash", "tool_input": {"command": command},
        "session_id": SID, "cwd": str(root),
    }))
    assert out.get("permissionDecision") != "deny"
    assert "wrapper.py" in out["additionalContext"]
    assert "temporary pause" not in out["additionalContext"]
    assert xb.read_lane(root, SID) == before


_NEVER_COUNTED = [
    "rg x transcript.jsonl",
    "rg -n 'foo|bar' ~/transcripts/s.jsonl | head -20",
    "rg -c x transcript.jsonl 2>&1 | tail -3",
    "cat f",
    "cat a.py b.py | grep -c def",
    "git log --oneline -5",
    "git -C . show HEAD --stat | head",
    "unimatrix-send peer-1 'rebased > cp mv tee'",
    "unimatrix-send peer-1 \"$(cat notes.txt)\"",
    "unimatrix-send peer-1 <<'EOF'\nstatus: cp a b; sed -i x\nEOF",
    "coordinator-invoke dispatch.status '{\"run_id\": \"r\"}'",
    "python tools/x.py",
    "python3 tools/x.py --flag value | tail -5",
    "python -m coordinator_core.invoke plan.status '{}'",
    "sed -n 1,20p a.py",
    "find . -name '*.py' | wc -l",
    "jq . state.json",
    "ls -la && pwd",
    "stat a.py",
    "diff a.py b.py",
    "test -f a.py && echo yes",
]


@pytest.mark.parametrize("cmd", _NEVER_COUNTED)
def test_a_read_message_engine_or_script_command_is_never_counted_nagged_or_denied(undirected, monkeypatch, cmd) -> None:
    from coordinator_core.host_hooks import cold_chain

    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    for _ in range(9):
        xb.increment_code_streak(root, SID)
    before = xb.read_lane(root, SID)
    event = {"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": SID, "cwd": str(root)}
    assert guard.verdict(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)}) is None
    assert guard.check(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)}) is None
    assert cold_chain.shell_write_advisory(event) is None
    out = _decision(_dispatch_run(root, cmd))
    assert out.get("permissionDecision") != "deny"
    assert not any(t in str(out) for t in ("Judged write", "Engine-first", "Prose edits", "XS budget"))
    assert xb.read_lane(root, SID) == before


@pytest.mark.parametrize(
    "cmd",
    [
        "sed -i 's/a/b/' pkg/mod.py",
        "find . -name '*.py' -delete",
        "rg x f > pkg/out.py",
        "unimatrix-send peer-1 msg > pkg/out.py",
    ],
    ids=["sed-inplace", "find-delete", "rg-redirect", "send-redirect"],
)
def test_a_command_that_writes_a_product_path_is_still_judged(undirected, monkeypatch, cmd) -> None:
    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    assert not guard.is_steering_or_read_only(cmd)


def _prose_nags(root: Path, commands: list) -> list:
    """1-based positions of the commands whose verdict carries the prose-edit reminder."""
    nags = []
    for n, cmd in enumerate(commands, 1):
        envelope = guard.verdict(cmd, SID, str(root), {"session_id": SID, "cwd": str(root)})
        body = (envelope or {}).get("hookSpecificOutput", {})
        assert body.get("permissionDecision") != "deny"
        if "Prose edits" in str(body.get("additionalContext", "")):
            nags.append(n)
    return nags


def test_heredoc_appends_to_prose_never_deny_and_nag_exactly_at_the_tenth_and_twentieth(undirected, monkeypatch) -> None:
    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    cmds = [_heredoc(str(root / "docs" / ("reply.txt" if n % 2 else "notes.md")), f"line {n}\n", op=">>") for n in range(25)]
    assert _prose_nags(root, cmds) == [10, 20]
    assert xb.code_streak(xb.read_lane(root, SID)) == 0


def test_an_out_of_repo_prose_log_is_counted_and_only_ever_advised(undirected, monkeypatch, tmp_path: Path) -> None:
    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    log = tmp_path / "builds" / "review-assertions" / "reviewer-reply.txt"
    log.parent.mkdir(parents=True)
    cmds = [_heredoc(str(log), f"reply {n}\n", op=">>") for n in range(21)]
    assert _prose_nags(root, cmds) == [10, 20]


def test_a_subagent_prose_append_is_never_counted(undirected, monkeypatch) -> None:
    root, sha = undirected
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (False, False))
    assert xb.open_xs_lane(root, SID, sha)
    for n in range(12):
        body = {"session_id": SID, "cwd": str(root), "agent_id": "sub"}
        assert guard.verdict(_heredoc(str(root / "notes.md"), f"x{n}\n", op=">>"), SID, str(root), body) is None
    assert not xb.read_lane(root, SID).get("prose_streak")
