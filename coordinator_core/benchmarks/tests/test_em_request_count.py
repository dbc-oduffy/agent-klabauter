"""em_request_count: distinct main-thread assistant ids, attributed to the input that provoked each."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import em_request_count as erc


def _assistant(mid: str, **extra) -> dict:
    return {"type": "assistant", "isSidechain": False, "message": {"id": mid, "role": "assistant", "content": []}, **extra}


def _user(text: str) -> dict:
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": text}}


def _result(text: str) -> dict:
    block = {"type": "tool_result", "tool_use_id": "t1", "content": text}
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [block]}}


def _hook(text: str, event: str = "PostToolUse") -> dict:
    return {"type": "attachment", "isSidechain": False, "attachment": {"type": "hook_additional_context", "content": [text], "hookEvent": event}}


def _queued(text: str) -> dict:
    return {"type": "attachment", "isSidechain": False, "attachment": {"type": "queued_command", "prompt": text}}


def _write(path: Path, entries: list) -> Path:
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def _provokers(tmp_path: Path, *window: dict) -> dict:
    entries = [_user("go"), _assistant("m0"), *window, _assistant("m1")]
    out = erc.count(_write(tmp_path / "t.jsonl", entries))
    assert out["requests"] == 2
    return out["provokers"]


@pytest.mark.parametrize(
    "window,tag",
    [
        ([_hook("[em-turn-budget] 6 turns since the run landed, bar 5.")], "em-turn-budget"),
        ([_hook("EM poll while workflow runs -- the completion notification wakes you", "PreToolUse")], "poll-advisory"),
        ([_result("relay-argv-mismatch: params file not found")], "relay-argv"),
        ([_result('{"halted": "commit_stage"}')], "commit-gate"),
        ([_result("chained child run-1 is minted")], "chain"),
        ([_result('{"stage_pending": {"handle": {}}}')], "stage-pending"),
        ([_result('{"next_action": {"resume_run_id": "r"}}')], "halt-resume"),
        ([_queued("<task-notification><status>completed</status></task-notification>")], "workflow-notification"),
        ([_user("<task-notification><status>completed</status></task-notification>")], "workflow-notification"),
        ([_result("ok"), _hook("[coordinator] SIDECAR ADVISORY: read the sidecar")], "postuse-advisory"),
        ([_user("now check the diff")], "user"),
        ([_result("plain output")], "tool-result"),
    ],
)
def test_each_tag_is_attributed_to_the_input_before_the_request(tmp_path, window, tag):
    expected = {"user": 2} if tag == "user" else {"user": 1, tag: 1}
    assert _provokers(tmp_path, *window) == expected


def test_a_known_marker_outranks_a_generic_postuse_hook(tmp_path):
    got = _provokers(tmp_path, _hook("[em-turn-budget] 6 turns"), _hook("other advisory"))
    assert got == {"user": 1, "em-turn-budget": 1}


def test_pre_tool_hook_context_is_not_a_postuse_advisory(tmp_path):
    got = _provokers(tmp_path, _result("ok"), _hook("[coordinator] narrow the type", "PreToolUse"))
    assert got == {"user": 1, "tool-result": 1}


def test_split_lines_of_one_message_id_count_once(tmp_path):
    entries = [_user("go"), _assistant("m0"), _assistant("m0"), _assistant("m0"), _result("x"), _assistant("m1")]
    assert erc.count(_write(tmp_path / "t.jsonl", entries))["requests"] == 2


def test_sidechain_and_synthetic_assistants_are_not_requests(tmp_path):
    side = _assistant("s0")
    side["isSidechain"] = True
    synthetic = _assistant("syn")
    synthetic["message"]["model"] = "<synthetic>"
    entries = [_user("go"), _assistant("m0"), side, synthetic, _result("x"), _assistant("m1")]
    assert erc.count(_write(tmp_path / "t.jsonl", entries))["requests"] == 2


def test_sidechain_input_does_not_attribute_a_main_request(tmp_path):
    side_hook = _hook("[em-turn-budget] 6 turns")
    side_hook["isSidechain"] = True
    got = _provokers(tmp_path, side_hook, _result("plain"))
    assert got == {"user": 1, "tool-result": 1}


def test_malformed_and_blank_lines_are_skipped(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text("\n{not json\n" + json.dumps(_assistant("m0")) + "\n[1]\n", encoding="utf-8")
    assert erc.count(path) == {"requests": 1, "provokers": {"user": 1}}


def test_render_prints_total_then_one_line_per_provoker():
    out = erc.render({"requests": 3, "provokers": {"user": 1, "workflow-notification": 2}})
    assert out == "requests=3\nprovoker=user count=1\nprovoker=workflow-notification count=2"


def test_cli_transcript_prints_requests_line(tmp_path, capsys):
    path = _write(tmp_path / "t.jsonl", [_user("go"), _assistant("m0"), _result("x"), _assistant("m1")])
    assert erc.main(["--transcript", str(path)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "requests=2"
    assert "provoker=tool-result count=1" in out


def test_cli_positional_transcript_matches_the_flag_form(tmp_path, capsys):
    path = _write(tmp_path / "t.jsonl", [_user("go"), _assistant("m0"), _result("x"), _assistant("m1")])
    assert erc.main([str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "requests=2"


def test_cli_without_a_source_or_with_two_is_a_usage_error(tmp_path):
    with pytest.raises(SystemExit) as none_given:
        erc.main([])
    assert none_given.value.code == 2
    with pytest.raises(SystemExit) as two_given:
        erc.main([str(tmp_path / "a.jsonl"), "--run-id", "r"])
    assert two_given.value.code == 2


def test_cli_missing_transcript_exits_2(tmp_path, capsys):
    assert erc.main(["--transcript", str(tmp_path / "absent.jsonl")]) == 2


def _stage_run(repo: Path, run_id: str, sid: str) -> None:
    run_dir = repo / "state" / "warp" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"submitter_session_id": sid}), encoding="utf-8")


def test_run_id_resolves_the_submitter_transcript(tmp_path, capsys):
    repo, projects = tmp_path / "repo", tmp_path / "projects"
    _stage_run(repo, "run-1", "sess-1")
    (projects / "proj" / "sess-1" / "subagents").mkdir(parents=True)
    _write(projects / "proj" / "sess-1.jsonl", [_user("go"), _assistant("m0")])
    argv = ["--run-id", "run-1", "--repo-root", str(repo), "--projects-root", str(projects)]
    assert erc.main(argv) == 0
    assert capsys.readouterr().out.splitlines()[0] == "requests=1"


def test_unresolvable_run_is_a_typed_refusal_not_zeros(tmp_path, capsys):
    argv = ["--run-id", "nope", "--repo-root", str(tmp_path), "--projects-root", str(tmp_path)]
    assert erc.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["refused"] == "run-record-missing"


def test_run_with_session_dir_but_no_transcript_file_refuses(tmp_path, capsys):
    repo, projects = tmp_path / "repo", tmp_path / "projects"
    _stage_run(repo, "run-2", "sess-2")
    (projects / "proj" / "sess-2" / "subagents").mkdir(parents=True)
    argv = ["--run-id", "run-2", "--repo-root", str(repo), "--projects-root", str(projects)]
    assert erc.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["refused"] == "transcript-missing"
