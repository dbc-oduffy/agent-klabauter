"""The exact argv the run's commit stage emits (`ask_compose`: one bare
`coordinator-invoke dispatch.terminal_commit --params-file <posix path>`) passes
block_subagent_commit for the run's git-commit-agent, in both the commit and the halt-record
form; every other subagent and every deviation from that argv stays denied."""

from __future__ import annotations

import json

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

_COMMIT_AGENT = "coordinator:git-commit-agent"
_SCRIPT = "scratch/warp/a.workflow.mjs"
_RUN = "ask-1"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return tmp_path


def _transcript(tmp_path, params: dict) -> str:
    d = tmp_path / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    block = chan.render_params_block(params)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *block.split("\n")])
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return str(f)


def _emitted_argv(repo) -> str:
    return f"coordinator-invoke dispatch.terminal_commit --params-file {chan.params_path(repo, _RUN).as_posix()}"


def _check(cmd: str, transcript: str, agent_type: str = _COMMIT_AGENT):
    return _enveloped(guard.check)(
        {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "session_id": "s",
            "cwd": None,
            "agent_id": "deadbeef0123",
            "agent_type": agent_type,
            "transcript_path": transcript,
        }
    )


@pytest.mark.parametrize("halted", [False, True])
def test_the_commit_stage_argv_is_admitted(repo, halted) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    params["halted_by"] = {"reason": "x"} if halted else None
    if not halted:
        params.pop("halted_by")
        params["incomplete_chunks"] = []
    assert _check(_emitted_argv(repo), _transcript(repo, params)) is None


def test_the_land_run_argv_is_admitted(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    tp = _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    argv = _emitted_argv(repo).replace("dispatch.terminal_commit", "dispatch.land_run")
    assert _check(argv, tp) is None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8"))["run_id"] == _RUN


def _reason(verdict) -> str:
    return verdict["hookSpecificOutput"]["permissionDecisionReason"]


def _no_block_transcript(tmp_path) -> str:
    d = tmp_path / "proj2" / "subagents" / "workflows" / "wf_y"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Commit."}}) + "\n", encoding="utf-8")
    return str(f)


@pytest.mark.parametrize("verb", ["dispatch.land_run", "dispatch.terminal_commit"])
def test_an_existing_minted_params_file_is_admitted_without_a_prompt_block(repo, verb) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    path = chan.params_path(repo, _RUN)
    assert chan.materialize(path, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    argv = _emitted_argv(repo).replace("dispatch.terminal_commit", verb)
    assert _check(argv, _no_block_transcript(repo)) is None


def test_an_existing_params_file_with_an_unminted_token_is_refused(repo) -> None:
    path = chan.params_path(repo, _RUN)
    assert chan.materialize(path, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "never-minted"})
    verdict = _check(_emitted_argv(repo), _no_block_transcript(repo))
    assert verdict is not None
    assert "the run token is spent, expired or not the one minted" in _reason(verdict)


def test_a_remint_clears_the_prior_mints_params_file(repo) -> None:
    # e9d482 (2026-10-28): a refire re-minted while the hung first attempt's params file stayed,
    # and the refire's no-block land_run read the old token back and was refused.
    path = chan.params_path(repo, _RUN)
    assert chan.materialize(path, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": run_token.mint(repo, _RUN, _SCRIPT)})
    run_token.mint(repo, _RUN, _SCRIPT)
    assert not path.exists()


def test_an_existing_minted_params_file_outside_the_canonical_path_is_refused(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    other = repo / "elsewhere.json"
    assert chan.materialize(other, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    argv = f"coordinator-invoke dispatch.land_run --params-file {other.as_posix()}"
    assert _check(argv, _no_block_transcript(repo)) is not None


def test_a_missing_params_file_without_a_prompt_block_is_refused_naming_the_path(repo) -> None:
    path = chan.params_path(repo, _RUN)
    verdict = _check(_emitted_argv(repo), _no_block_transcript(repo))
    assert verdict is not None
    assert "missing" in _reason(verdict)
    assert path.as_posix() in _reason(verdict)


@pytest.mark.parametrize("content", ["{not json", "[]", '{"run_id": "ask-1"}'])
def test_an_unparseable_params_file_without_a_prompt_block_is_refused_naming_the_path(repo, content) -> None:
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    verdict = _check(_emitted_argv(repo), _no_block_transcript(repo))
    assert verdict is not None
    assert "unparseable" in _reason(verdict)
    assert path.as_posix() in _reason(verdict)


def _cross_repo(tmp_path, monkeypatch):
    cwd_repo = tmp_path / "cwd_repo"
    other = tmp_path / "other_repo"
    for r in (cwd_repo, other):
        (r / ".git").mkdir(parents=True)
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(cwd_repo))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return cwd_repo, other


def _cross_argv(other) -> str:
    return (
        f"coordinator-invoke dispatch.land_run --params-file {chan.params_path(other, _RUN).as_posix()}"
        f" --repo {other.as_posix()}"
    )


def test_a_cross_repo_land_run_params_file_is_admitted_without_a_prompt_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, other = _cross_repo(tmp_path, monkeypatch)
    token = run_token.mint(other, _RUN, _SCRIPT)
    assert chan.materialize(chan.params_path(other, _RUN), {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    assert _check(_cross_argv(other), _no_block_transcript(tmp_path)) is None


def test_a_cross_repo_missing_params_file_is_refused_naming_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, other = _cross_repo(tmp_path, monkeypatch)
    verdict = _check(_cross_argv(other), _no_block_transcript(tmp_path))
    assert verdict is not None
    assert chan.params_path(other, _RUN).as_posix() in _reason(verdict)


def _layered_transcript(tmp_path, params: dict, *, relay: str, attachment_bytes: int) -> str:
    """Relay record, an `attachment` record (optionally over the read cap), then the computed task."""
    d = tmp_path / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *chan.render_params_block(params).split("\n")])
    records = [
        {"type": "user", "message": {"role": "user", "content": relay}},
        {"type": "attachment", "attachment": {"type": "instructions", "content": "x" * attachment_bytes}},
        {"type": "user", "message": {"role": "user", "content": prompt}},
    ]
    f = d / "agent-a.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return str(f)


@pytest.mark.parametrize("attachment_bytes", [30_000, chan.READ_CAP_BYTES + 5_000])
def test_the_halt_commit_land_run_argv_is_admitted_behind_an_attachment_record(repo, attachment_bytes) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "halted_by": {"reason": "x"}}
    tp = _layered_transcript(repo, params, relay=f"{chan.RELAY_HEADER} relayed", attachment_bytes=attachment_bytes)
    argv = _emitted_argv(repo).replace("dispatch.terminal_commit", "dispatch.land_run") + f" --repo {repo.as_posix()}"
    assert _check(argv, tp) is None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8"))["run_id"] == _RUN


def test_a_params_block_quoted_only_in_the_relay_record_is_still_refused(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    d = repo / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True)
    relay = f"{chan.RELAY_HEADER}\n" + chan.render_params_block(params)
    f = d / "agent-a.jsonl"
    f.write_text(
        json.dumps({"type": "user", "message": {"content": relay}}) + "\n"
        + json.dumps({"type": "attachment", "attachment": {}}) + "\n",
        encoding="utf-8",
    )
    assert _check(_emitted_argv(repo), str(f)) is not None
    assert not chan.params_path(repo, _RUN).exists()


def _cd(repo, sep: str) -> str:
    return f"cd {repo.as_posix()} {sep} "


@pytest.mark.parametrize("sep", ["&&", ";"])
def test_a_cd_prefixed_argv_is_denied_but_its_params_file_is_written(repo, sep) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    verdict = _check(_cd(repo, sep) + _emitted_argv(repo), _transcript(repo, params))
    assert verdict is not None
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"
    canonical = chan.params_path(repo, _RUN)
    assert json.loads(canonical.read_text(encoding="utf-8")) == params


@pytest.mark.parametrize("sep", ["&&", ";"])
def test_a_cd_prefixed_argv_with_a_missing_token_writes_nothing_and_names_the_token_leg(repo, sep) -> None:
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "never-minted", "incomplete_chunks": []}
    verdict = _check(_cd(repo, sep) + _emitted_argv(repo), _transcript(repo, params))
    assert verdict is not None
    assert not chan.params_path(repo, _RUN).exists()
    assert "the run token is spent, expired or not the one minted" in (
        verdict["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_a_cd_prefixed_relative_params_path_writes_nothing(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    cmd = f"cd {repo.as_posix()} && coordinator-invoke dispatch.terminal_commit --params-file scratch/x.json"
    assert _check(cmd, _transcript(repo, params)) is not None
    assert not chan.params_path(repo, _RUN).exists()


@pytest.mark.parametrize(
    "build",
    [
        lambda a, r: a + " && git commit -am x",
        lambda a, r: a + " ; git add -A",
        lambda a, r: "git status && " + a,
        lambda a, r: f"cd {r.as_posix()} && git status && " + a,
        lambda a, r: f"cd {r.as_posix()} extra && " + a,
    ],
)
def test_any_extra_segment_other_than_a_bare_cd_or_mkdir_p_never_writes_the_params_file(repo, build) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    assert _check(build(_emitted_argv(repo), repo), _transcript(repo, params)) is not None
    assert not chan.params_path(repo, _RUN).exists()


@pytest.mark.parametrize("sep", ["&&", ";"])
def test_a_mkdir_p_prefixed_argv_is_denied_but_its_params_file_is_written(repo, sep) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    cmd = f"mkdir -p {repo.as_posix()}/sidecar/ {sep} " + _emitted_argv(repo)
    verdict = _check(cmd, _transcript(repo, params))
    assert verdict is not None
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8")) == params


@pytest.mark.parametrize(
    "prefix",
    [
        "mkdir {r}/s && ",
        "mkdir -p -m 700 {r}/s && ",
        "mkdir -p && ",
        "mkdir -pv {r}/s && ",
        "mkdir -p {r}/s -m 700 && ",
    ],
)
def test_a_malformed_mkdir_prefix_never_writes_the_params_file(repo, prefix) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    cmd = prefix.format(r=repo.as_posix()) + _emitted_argv(repo)
    assert _check(cmd, _transcript(repo, params)) is not None
    assert not chan.params_path(repo, _RUN).exists()


def test_a_mkdir_p_prefixed_relative_params_path_writes_nothing(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}
    cmd = f"mkdir -p {repo.as_posix()}/s && coordinator-invoke dispatch.terminal_commit --params-file scratch/x.json"
    assert _check(cmd, _transcript(repo, params)) is not None
    assert not chan.params_path(repo, _RUN).exists()


@pytest.mark.parametrize("agent_type", ["coordinator:executor", "general-purpose", ""])
def test_the_same_argv_from_any_other_subagent_is_denied(repo, agent_type) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    tp = _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    assert _check(_emitted_argv(repo), tp, agent_type=agent_type) is not None


@pytest.mark.parametrize(
    "suffix", [" ; git add -A", " && git commit -am x", " --extra"],
)
def test_a_deviation_from_the_emitted_argv_is_denied(repo, suffix) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    tp = _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    assert _check(_emitted_argv(repo) + suffix, tp) is not None


def _refused_note(repo) -> Path:
    return chan.params_path(repo, _RUN).with_name(chan.REFUSAL_FILE_NAME)


def _land_run_argv(repo) -> str:
    return _emitted_argv(repo).replace("dispatch.terminal_commit", "dispatch.land_run") + f" --repo {repo.as_posix()}"


def test_a_token_refusal_leaves_a_note_the_missing_file_diagnosis_names(repo) -> None:
    # 272860: the refusal was demoted to allow and its text dropped, so the op could only say
    # "never written" with no cause.
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32, "halted_by": {"reason": "x"}}
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is not None
    assert not path.exists()
    assert _refused_note(repo).read_text(encoding="utf-8") == "block_subagent_commit: " + guard._LEG_PARAMS_TOKEN
    assert guard._LEG_PARAMS_TOKEN in chan.missing_file_diagnosis(str(path))


def test_a_halt_commit_whose_live_token_was_consumed_mid_run_is_admitted_from_the_retired_record(repo) -> None:
    # 272860: a peer consumed the live record mid-run; the retired record still admits the
    # record-only halt commit, and a re-mint to a different token no longer matches the prompt.
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "halted_by": {"reason": "x"}}
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    tp = _transcript(repo, params)
    run_token.consume(repo, _RUN)
    assert _check(_land_run_argv(repo), tp) is None
    assert json.loads(path.read_text(encoding="utf-8")) == params
    path.unlink()
    run_token.mint(repo, _RUN, _SCRIPT)
    assert _check(_land_run_argv(repo), tp) is not None
    assert not path.exists()
    assert _refused_note(repo).read_text(encoding="utf-8") == "block_subagent_commit: " + guard._LEG_PARAMS_TOKEN


def test_a_halt_commit_with_a_claimed_record_is_admitted(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "halted_by": {"reason": "x"}}
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    assert run_token.redeem(repo, _RUN, token, _SCRIPT)
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is None
    assert path.exists()


def test_a_halt_commit_with_a_spent_receipt_is_admitted(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token, "halted_by": {"reason": "x"}}
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    assert run_token.redeem(repo, _RUN, token, _SCRIPT)
    run_token.consume(repo, _RUN, landed={"sha": "abc", "rows": [], "paths": []})
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is None
    assert path.exists()


def test_a_halt_commit_with_a_wrong_token_after_retirement_is_refused(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32, "halted_by": {"reason": "x"}}
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    run_token.consume(repo, _RUN)
    assert token != params["run_token"]
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is not None
    assert not path.exists()


_LATER_SCRIPT = "scratch/warp/b.workflow.mjs"


def _record_launcher(repo, script: str) -> None:
    rd = repo / "state" / "warp" / _RUN
    rd.mkdir(parents=True, exist_ok=True)
    with open(rd / "refire-launches.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"script_path": script, "launched_at": 1.0, "kind": "refire"}) + "\n")


def test_a_token_retired_by_a_later_launcher_is_refused_naming_that_launchers_script(repo) -> None:
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32, "halted_by": {"reason": "x"}}
    chan.params_path(repo, _RUN).parent.mkdir(parents=True)
    _record_launcher(repo, _LATER_SCRIPT)
    verdict = _check(_land_run_argv(repo), _transcript(repo, params))
    assert verdict is not None
    assert _LATER_SCRIPT in _reason(verdict)
    assert guard._LEG_PARAMS_SUPERSEDED in _refused_note(repo).read_text(encoding="utf-8")


def test_a_token_refusal_keeps_the_unchanged_text_when_no_later_launcher_exists(repo) -> None:
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32, "halted_by": {"reason": "x"}}
    chan.params_path(repo, _RUN).parent.mkdir(parents=True)
    verdict = _check(_land_run_argv(repo), _transcript(repo, params))
    assert _reason(verdict) == guard._GIT_COMMIT_AGENT_LEG_MESSAGES[guard._LEG_PARAMS_TOKEN]
    _record_launcher(repo, _SCRIPT)
    verdict = _check(_land_run_argv(repo), _transcript(repo, params))
    assert _reason(verdict) == guard._GIT_COMMIT_AGENT_LEG_MESSAGES[guard._LEG_PARAMS_TOKEN]


def test_a_retired_token_from_an_existing_file_names_the_later_launcher(repo) -> None:
    run_token.mint(repo, _RUN, _SCRIPT)
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32}), encoding="utf-8")
    _record_launcher(repo, _LATER_SCRIPT)
    verdict = _check(_land_run_argv(repo), _no_block_transcript(repo))
    assert _LATER_SCRIPT in _reason(verdict)


def test_a_refire_token_in_an_existing_file_is_admitted_under_the_launchers_script(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    _record_launcher(repo, _LATER_SCRIPT)
    path = chan.params_path(repo, _RUN)
    assert chan.materialize(path, {"script_path": _LATER_SCRIPT, "run_id": _RUN, "run_token": token})
    assert _check(_land_run_argv(repo), _no_block_transcript(repo)) is None


@pytest.mark.parametrize("token, script", [("0" * 32, _LATER_SCRIPT), (None, "scratch/warp/c.workflow.mjs")], ids=["forged-token", "other-script"])
def test_a_refire_token_in_an_existing_file_is_refused_when_forged_or_for_another_script(repo, token, script) -> None:
    minted = run_token.mint(repo, _RUN, _SCRIPT)
    _record_launcher(repo, _LATER_SCRIPT)
    path = chan.params_path(repo, _RUN)
    assert chan.materialize(path, {"script_path": script, "run_id": _RUN, "run_token": token or minted})
    assert _check(_land_run_argv(repo), _no_block_transcript(repo)) is not None


def test_an_admit_clears_the_note_a_prior_refusal_left(repo) -> None:
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    bad = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32}
    assert _check(_land_run_argv(repo), _transcript(repo, bad)) is not None
    assert _refused_note(repo).exists()
    good = {**bad, "run_token": run_token.mint(repo, _RUN, _SCRIPT), "halted_by": {"reason": "x"}}
    assert _check(_land_run_argv(repo), _transcript(repo, good)) is None
    assert not _refused_note(repo).exists()
    assert json.loads(path.read_text(encoding="utf-8")) == good


def test_a_refusal_off_the_canonical_path_leaves_no_note(repo) -> None:
    other = repo / "elsewhere" / "terminal-commit-params.json"
    other.parent.mkdir()
    tp = _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32})
    argv = f"coordinator-invoke dispatch.land_run --params-file {other.as_posix()}"
    assert _check(argv, tp) is not None
    assert not (other.parent / chan.REFUSAL_FILE_NAME).exists()


def test_the_diagnosis_without_a_note_keeps_the_generic_cause(repo) -> None:
    text = chan.missing_file_diagnosis(str(chan.params_path(repo, _RUN)))
    assert "never written" in text and "did not run or refused" in text


@pytest.mark.parametrize("tail", [" 2>&1", " --dry-run"])
def test_an_argv_with_a_redirect_or_extra_flag_is_denied_but_its_params_file_is_written(repo, tail) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    verdict = _check(_emitted_argv(repo) + tail, _transcript(repo, params))
    assert verdict is not None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8")) == params


@pytest.mark.parametrize("tail", [" 2>&1", " --dry-run", " | tail -5", " && echo x"])
def test_an_argv_with_a_redirect_flag_or_second_segment_and_an_unminted_token_writes_nothing(repo, tail) -> None:
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "never-minted"}
    assert _check(_emitted_argv(repo) + tail, _transcript(repo, params)) is not None
    assert not chan.params_path(repo, _RUN).exists()


def test_a_carry_prior_remint_with_the_params_file_missing_is_rewritten_from_the_prompt(repo) -> None:
    held = run_token.mint(repo, _RUN, _SCRIPT, carry_prior=True)
    tp = _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": held})
    run_token.mint(repo, _RUN, _SCRIPT, carry_prior=True)
    chan.params_path(repo, _RUN).unlink(missing_ok=True)
    assert _check(_emitted_argv(repo), tp) is None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8"))["run_token"] == held


def test_a_large_commit_stage_prompt_still_writes_the_params_file(repo) -> None:
    """edfee4: the spawn prompt record was ~71KB, over the params-file read cap."""
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    tp = _transcript(repo, params)
    with open(tp, encoding="utf-8") as fh:
        record = json.loads(fh.readline())
    record["message"]["content"] = "x" * (chan.READ_CAP_BYTES + 7000) + "\n" + record["message"]["content"]
    with open(tp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    assert _check(_emitted_argv(repo), tp) is None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8")) == params


def test_a_backpointer_only_git_commit_agent_gets_the_file_but_is_still_denied(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    # The write widens to effective_type; the admit stays on the raw agent_type.
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: _COMMIT_AGENT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": run_token.mint(repo, _RUN, _SCRIPT)}
    assert _check(_emitted_argv(repo), _transcript(repo, params), agent_type="") is not None
    assert json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8")) == params


def test_a_skipped_writer_leaves_a_note_naming_the_guard_and_the_skip_leg(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: None)
    path = chan.params_path(repo, _RUN)
    path.parent.mkdir(parents=True)
    _check(_emitted_argv(repo), _transcript(repo, {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32}))
    assert _refused_note(repo).read_text(encoding="utf-8") == "block_subagent_commit: " + guard._LEG_SKIP_NO_GIT_ROOT


def test_an_unrelated_subagent_type_gets_no_params_file(repo) -> None:
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": run_token.mint(repo, _RUN, _SCRIPT)}
    assert _check(_emitted_argv(repo), _transcript(repo, params), agent_type="coordinator:executor") is not None
    assert not chan.params_path(repo, _RUN).exists()
