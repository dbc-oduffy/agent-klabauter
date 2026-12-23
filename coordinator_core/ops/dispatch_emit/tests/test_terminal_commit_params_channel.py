"""Unit pins for the terminal-commit params channel contract."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as ch
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

PARAMS = {
    "run_id": "warp-x-1",
    "run_token": "a" * 32,
    "script_path": "D:\\w\\run.js",  # abs-path-ok: fixture backslash path
    "paths": ["C:\\x", "E:\\y\\z"],
    "note": 'say "hi"\nsecond line',
}
HEADER = "[Workflow harness \u2014 computed task] The task text below was computed at runtime.\n"


def _indent(text: str) -> str:
    return HEADER + "\n".join("  " + ln for ln in text.split("\n"))


def _spawn_file(tmp_path, first_record, extra: str = ""):
    p = tmp_path / "proj" / "subagents" / "workflows" / "wf_x" / "agent-a.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(first_record) + "\n" + extra, encoding="utf-8")
    return p


def _record(prompt):
    return {"type": "user", "message": {"role": "user", "content": prompt}}


@pytest.mark.parametrize("root", ["C:/Users/x/repo", "/home/x/repo"])
def test_params_path_is_forward_slash_absolute_shape(root) -> None:
    p = ch.params_path(root, "warp-x-1")
    assert p is not None
    assert "\\" not in p.as_posix()
    assert p.as_posix().endswith("/scratch/warp/warp-x-1/terminal-commit-params.json")


@pytest.mark.parametrize("bad", ["", "../x", "a/b", None, 5, "-x"])
def test_params_path_rejects_bad_run_id(bad) -> None:
    assert ch.params_path("/r", bad) is None


def test_block_round_trips_with_backslashes_quotes_and_newlines() -> None:
    assert ch.prompt_params(ch.render_params_block(PARAMS)) == PARAMS


def test_harness_indented_copy_parses_the_same() -> None:
    prompt = "run this\n" + ch.render_params_block(PARAMS) + "\nafter"
    assert ch.prompt_params(_indent(prompt)) == PARAMS


def test_block_survives_line_separator_characters_in_a_value() -> None:
    params = {**PARAMS, "note": "a b c\u0085d"}
    assert ch.prompt_params(_indent("x\n" + ch.render_params_block(params))) == params


def test_prompt_params_rejects_malformed() -> None:
    block = ch.render_params_block(PARAMS)
    no_token = {k: v for k, v in PARAMS.items() if k != "run_token"}
    for bad in (
        "no block here",
        block + "\n" + block,
        f"{ch.BLOCK_OPEN}\n[1]\n{ch.BLOCK_CLOSE}",
        ch.render_params_block(no_token),
        f"{ch.BLOCK_OPEN}\nnot json\n{ch.BLOCK_CLOSE}",
        None,
    ):
        assert ch.prompt_params(bad) is None


def test_read_spawn_prompt_returns_prompt_exactly(tmp_path: Path) -> None:
    prompt = _indent("x\n" + ch.render_params_block(PARAMS))
    assert ch.read_spawn_prompt(str(_spawn_file(tmp_path, _record(prompt)))) == prompt


def test_read_spawn_prompt_accepts_backslash_separators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = _spawn_file(tmp_path, _record("hello"))
    winpath = str(f).replace("/", "\\")
    real_open = open

    def open_translating(path, *args, **kwargs):
        # POSIX treats backslashes as filename characters; map back so the Windows-separator
        # path still reaches the real file.
        return real_open(str(path).replace("\\", "/"), *args, **kwargs)

    monkeypatch.setattr(ch, "open", open_translating, raising=False)
    assert "\\" in winpath and "/" not in winpath
    assert ch.read_spawn_prompt(winpath) == "hello"


def test_read_spawn_prompt_requires_workflow_spawn_segments(tmp_path: Path) -> None:
    f = tmp_path / "plain.jsonl"
    f.write_text(json.dumps(_record("p")) + "\n", encoding="utf-8")
    assert ch.read_spawn_prompt(str(f)) is None
    g = tmp_path / "subagents" / "agent-a.jsonl"
    g.parent.mkdir()
    g.write_text(json.dumps(_record("p")) + "\n", encoding="utf-8")
    assert ch.read_spawn_prompt(str(g)) is None


def test_read_spawn_prompt_rejects_unreadable_shapes(tmp_path: Path) -> None:
    assert ch.read_spawn_prompt(str(tmp_path / "subagents" / "workflows" / "m.jsonl")) is None
    assert ch.read_spawn_prompt(None) is None
    d = tmp_path / "subagents" / "workflows" / "wf"
    d.mkdir(parents=True)
    bad = d / "bad.jsonl"
    bad.write_text("not json\n", encoding="utf-8")
    assert ch.read_spawn_prompt(str(bad)) is None
    big = d / "big.jsonl"
    big.write_text(json.dumps(_record("x" * (ch.PROMPT_RECORD_CAP_BYTES + 10))) + "\n", encoding="utf-8")
    assert ch.read_spawn_prompt(str(big)) is None
    nonstr = d / "nonstr.jsonl"
    nonstr.write_text(json.dumps(_record([{"type": "text"}])) + "\n", encoding="utf-8")
    assert ch.read_spawn_prompt(str(nonstr)) is None
    notuser = d / "notuser.jsonl"
    notuser.write_text(json.dumps({"type": "assistant", "message": {"content": "p"}}) + "\n")
    assert ch.read_spawn_prompt(str(notuser)) is None


RELAY = f"{ch.RELAY_HEADER} please run the thing"


def _lines(*records) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def test_read_spawn_prompt_skips_non_user_records_and_returns_first_non_relay_user_record(tmp_path: Path) -> None:
    f = _spawn_file(tmp_path, {"type": "system"}, extra=_lines(_record("second")))
    assert ch.read_spawn_prompt(str(f)) == "second"
    g = _spawn_file(tmp_path / "g", _record("first"), extra=_lines(_record("second")))
    assert ch.read_spawn_prompt(str(g)) == "first"


def test_read_spawn_prompt_returns_computed_record_behind_the_relay(tmp_path: Path) -> None:
    prompt = _indent("x\n" + ch.render_params_block(PARAMS))
    f = _spawn_file(tmp_path, _record(RELAY), extra=_lines(_record(prompt)))
    assert ch.read_spawn_prompt(str(f)) == prompt
    assert ch.prompt_params(ch.read_spawn_prompt(str(f))) == PARAMS


def test_block_inside_the_relay_record_is_never_returned(tmp_path: Path) -> None:
    relay = RELAY + "\n" + ch.render_params_block(PARAMS)
    f = _spawn_file(tmp_path, _record(relay), extra=_lines(_record("no block")))
    assert ch.prompt_params(ch.read_spawn_prompt(str(f))) is None


def test_relay_with_over_cap_second_record_returns_none(tmp_path: Path) -> None:
    f = _spawn_file(tmp_path, _record(RELAY), extra=_lines(_record("x" * (ch.PROMPT_RECORD_CAP_BYTES + 10))))
    assert ch.read_spawn_prompt(str(f)) is None


def test_a_prompt_past_the_params_file_cap_still_yields_its_block(tmp_path: Path) -> None:
    prompt = "x" * (ch.READ_CAP_BYTES + 7000) + "\n" + _indent(ch.render_params_block(PARAMS))
    assert len(json.dumps(_record(prompt))) > ch.READ_CAP_BYTES
    f = _spawn_file(tmp_path, _record(prompt))
    assert ch.prompt_params(ch.read_spawn_prompt(str(f))) == PARAMS


def test_third_record_is_never_read(tmp_path: Path) -> None:
    block = _indent(ch.render_params_block(PARAMS))
    f = _spawn_file(tmp_path, _record(RELAY), extra=_lines(_record("second"), _record(block)))
    assert ch.read_spawn_prompt(str(f)) == "second"


def test_prompt_record_beyond_max_prompt_records_is_never_read(tmp_path: Path) -> None:
    filler = [{"type": "attachment"}] * ch.MAX_PROMPT_RECORDS
    f = _spawn_file(tmp_path, _record(RELAY), extra=_lines(*filler, _record("late")))
    assert ch.read_spawn_prompt(str(f)) is None


def test_materialize_writes_ascii_json_equal_to_input_and_replaces(tmp_path: Path) -> None:
    target = tmp_path / "scratch" / "warp" / "r" / ch.PARAMS_FILE_NAME
    assert ch.materialize(target, {"old": "\u00e9"})
    params = {**PARAMS, "uni": "caf\u00e9 \u2014"}
    assert ch.materialize(target, params)
    raw = target.read_bytes()
    raw.decode("ascii")
    assert json.loads(raw) == params
    assert [p.name for p in target.parent.iterdir()] == [ch.PARAMS_FILE_NAME]


def _product(run_id: str = "ask-1"):
    return {**PARAMS, "run_id": run_id, "inline_review": {"verdict": "approved"}}


def test_product_materialize_records_land_params_and_a_halt_leaves_them(tmp_path: Path) -> None:
    target = ch.params_path(tmp_path, "ask-1")
    assert ch.land_params_path(tmp_path, "ask-1") == target.with_name(ch.LAND_PARAMS_FILE_NAME)
    product = _product()
    assert ch.materialize(target, product)
    land = ch.land_params_path(tmp_path, "ask-1")
    recorded = land.read_bytes()
    assert recorded == target.read_bytes()
    assert ch.recorded_land_params(tmp_path, "ask-1") == product
    halted = {**PARAMS, "run_id": "ask-1", "halted_by": "engine-stop", "consumed_returns": []}
    assert ch.materialize(target, halted)
    assert json.loads(target.read_bytes()) == halted
    assert land.read_bytes() == recorded
    halted_with_review = {**halted, "inline_review": {"verdict": "x"}}
    assert ch.materialize(target, halted_with_review)
    assert land.read_bytes() == recorded


def test_a_params_write_without_inline_review_records_no_land_params(tmp_path: Path) -> None:
    target = ch.params_path(tmp_path, "ask-1")
    assert ch.materialize(target, {**PARAMS, "run_id": "ask-1"})
    assert not ch.land_params_path(tmp_path, "ask-1").exists()
    assert ch.materialize(target, {**PARAMS, "run_id": "ask-1", "inline_review": "no"})
    assert not ch.land_params_path(tmp_path, "ask-1").exists()


def test_a_failed_sibling_write_does_not_flip_materialize(tmp_path: Path) -> None:
    target = ch.params_path(tmp_path, "ask-1")
    target.parent.mkdir(parents=True)
    target.with_name(ch.LAND_PARAMS_FILE_NAME).mkdir()
    assert ch.materialize(target, _product()) is True
    assert ch.recorded_land_params(tmp_path, "ask-1") is None


def test_recorded_land_params_refuses_mismatch_missing_review_and_garbage(tmp_path: Path) -> None:
    assert ch.recorded_land_params(tmp_path, "ask-1") is None
    assert ch.recorded_land_params(tmp_path, "../x") is None
    land = ch.land_params_path(tmp_path, "ask-1")
    land.parent.mkdir(parents=True)
    land.write_text(json.dumps(_product("ask-2")), encoding="utf-8")
    assert ch.recorded_land_params(tmp_path, "ask-1") is None
    land.write_text(json.dumps({**PARAMS, "run_id": "ask-1"}), encoding="utf-8")
    assert ch.recorded_land_params(tmp_path, "ask-1") is None
    land.write_text(json.dumps({**_product(), "run_token": 3}), encoding="utf-8")
    assert ch.recorded_land_params(tmp_path, "ask-1") is None
    land.write_text("not json", encoding="utf-8")
    assert ch.recorded_land_params(tmp_path, "ask-1") is None


def test_materialize_returns_false_when_parent_is_a_file(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    assert ch.materialize(blocker / "sub" / ch.PARAMS_FILE_NAME, PARAMS) is False


def test_missing_file_diagnosis_names_run_and_writer(tmp_path: Path) -> None:
    diagnosis = ch.missing_file_diagnosis(str(tmp_path / "scratch" / "warp" / "run-1" / ch.PARAMS_FILE_NAME))
    assert diagnosis is not None
    assert "run-1" in diagnosis
    assert "block_subagent_commit" in diagnosis
    assert "Not dispatched" in diagnosis


def test_missing_file_diagnosis_accepts_forward_slash_and_relative() -> None:
    assert ch.missing_file_diagnosis("scratch/warp/run-1/" + ch.PARAMS_FILE_NAME) is not None


def test_missing_file_diagnosis_is_none_when_the_file_exists(tmp_path: Path) -> None:
    path = tmp_path / "scratch" / "warp" / "run-1" / ch.PARAMS_FILE_NAME
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    assert ch.missing_file_diagnosis(str(path)) is None
    below = tmp_path / "sub"
    below.mkdir()
    rel = "scratch/warp/run-1/" + ch.PARAMS_FILE_NAME
    assert ch.missing_file_diagnosis(rel, below) is None
    assert ch.find_existing(rel, below) == tmp_path / rel


def test_missing_file_diagnosis_still_fires_when_absent_under_cwd(tmp_path: Path) -> None:
    rel = "scratch/warp/run-1/" + ch.PARAMS_FILE_NAME
    assert "was never written" in ch.missing_file_diagnosis(rel, tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="PurePosixPath does not split on backslash")
def test_missing_file_diagnosis_accepts_backslash_separators() -> None:
    assert ch.missing_file_diagnosis("r\\scratch\\warp\\run-1\\" + ch.PARAMS_FILE_NAME) is not None


@pytest.mark.parametrize(
    "path",
    [
        "scratch/warp/run-1/other.json",
        "scratch/warp/-bad/" + ch.PARAMS_FILE_NAME,
        "scratch/other/run-1/" + ch.PARAMS_FILE_NAME,
        "warp/run-1/" + ch.PARAMS_FILE_NAME,
        ch.PARAMS_FILE_NAME,
        "",
    ],
)
def test_missing_file_diagnosis_refuses_other_paths(path) -> None:
    assert ch.missing_file_diagnosis(path) is None


_SCRIPT = "scratch/warp/a.workflow.mjs"


def _fail_open_env(tmp_path, monkeypatch, lines):
    import time

    from coordinator_core.ops.dispatch_emit import run_token

    home = tmp_path / "home"
    (home / "state").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    run_token.mint(repo, "ask-1", _SCRIPT)
    minted = run_token.minted_at(repo, "ask-1")
    assert minted is not None
    body = "".join(
        f"ts={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(minted + off))} deadline_ms=1 cause={cause}\n"
        for off, cause in lines
    )
    (home / "state" / "door-fail-open.log").write_text(body, encoding="utf-8")
    return repo


def test_diagnosis_names_a_door_fail_open_logged_since_the_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fail_open_env(tmp_path, monkeypatch, [(-100, "old one"), (5, "deadline blown")])
    text = ch.missing_file_diagnosis(str(ch.params_path(repo, "ask-1")))
    assert "PreToolUse door failed open" in text and "cause=deadline blown" in text
    assert "old one" not in text and "was not reached" not in text


def test_diagnosis_ignores_a_fail_open_older_than_the_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fail_open_env(tmp_path, monkeypatch, [(-100, "old one"), (-50, "older")])
    text = ch.missing_file_diagnosis(str(ch.params_path(repo, "ask-1")))
    assert "failed open" not in text and "run-token writer was not reached" in text


def test_diagnosis_prefers_the_refusal_note_over_a_fail_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fail_open_env(tmp_path, monkeypatch, [(5, "x")])
    path = ch.params_path(repo, "ask-1")
    path.parent.mkdir(parents=True)
    path.with_name(ch.REFUSAL_FILE_NAME).write_text("some-leg", encoding="utf-8")
    text = ch.missing_file_diagnosis(str(path))
    assert "some-leg" in text and "failed open" not in text


def test_fail_open_note_is_none_without_a_live_record_or_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fail_open_env(tmp_path, monkeypatch, [(5, "x")])
    assert ch.door_fail_open_note(repo, "no-such-run") is None
    (tmp_path / "home" / "state" / "door-fail-open.log").unlink()
    assert ch.door_fail_open_note(repo, "ask-1") is None


def test_fail_open_note_skips_unparseable_ts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fail_open_env(tmp_path, monkeypatch, [(5, "good")])
    log = tmp_path / "home" / "state" / "door-fail-open.log"
    log.write_text(log.read_text(encoding="utf-8") + "ts=garbage cause=bad\n", encoding="utf-8")
    assert "cause=good" in ch.door_fail_open_note(repo, "ask-1")


def test_recover_params_rewrites_the_params_file_from_the_land_params(tmp_path: Path) -> None:
    params = {**PARAMS, "run_id": "run-1", "inline_review": {"a": 1}}
    assert ch.recover_params(tmp_path, "run-1") is None
    ch.materialize(ch.params_path(tmp_path, "run-1"), params)
    ch.params_path(tmp_path, "run-1").unlink()
    recovered = ch.recover_params(tmp_path, "run-1")
    assert recovered == ch.params_path(tmp_path, "run-1")
    assert json.loads(recovered.read_text(encoding="utf-8")) == params


def test_repo_root_of_strips_the_canonical_tail(tmp_path: Path) -> None:
    assert ch.repo_root_of(str(ch.params_path(tmp_path, "run-1"))) == tmp_path
    assert ch.repo_root_of("scratch/warp/run-1/" + ch.PARAMS_FILE_NAME, tmp_path) == tmp_path
    assert ch.repo_root_of("other/x.json") is None


def _minted_prompt(repo, run_id: str = "ask-1", extra_block: bool = False) -> str:
    from coordinator_core.ops.dispatch_emit import run_token

    (repo / ".git").mkdir(exist_ok=True)
    token = run_token.mint(repo, run_id, _SCRIPT)
    block = ch.render_params_block({"run_id": run_id, "run_token": token, "script_path": _SCRIPT})
    return "Commit.\n" + block + ("\n" + block if extra_block else "")


def test_materialize_from_prompt_admits_a_minted_token_and_writes(tmp_path: Path) -> None:
    prompt = _minted_prompt(tmp_path)
    written, leg = ch.materialize_from_prompt(tmp_path, prompt)
    assert leg is None
    assert written == ch.params_path(tmp_path, "ask-1")
    assert json.loads(written.read_text(encoding="utf-8")) == ch.prompt_params(prompt)


@pytest.mark.parametrize("extra_block", [False, True])
def test_materialize_from_prompt_refuses_zero_or_two_blocks(tmp_path: Path, extra_block) -> None:
    prompt = "Commit." if not extra_block else _minted_prompt(tmp_path, extra_block=True)
    assert ch.materialize_from_prompt(tmp_path, prompt) == (None, "no-params-block")
    assert not (tmp_path / "scratch").exists() or not list((tmp_path / "scratch").rglob(ch.PARAMS_FILE_NAME))


def test_materialize_from_prompt_refuses_a_bad_run_id(tmp_path: Path) -> None:
    block = ch.render_params_block({"run_id": "../x", "run_token": "t", "script_path": _SCRIPT})
    assert ch.materialize_from_prompt(tmp_path, block) == (None, "params-path")


def test_materialize_from_prompt_refuses_an_unminted_token_and_writes_nothing(tmp_path: Path) -> None:
    block = ch.render_params_block({"run_id": "ask-1", "run_token": "f" * 32, "script_path": _SCRIPT})
    canonical, leg = ch.materialize_from_prompt(tmp_path, block)
    assert leg == "params-token"
    assert canonical == ch.params_path(tmp_path, "ask-1")
    assert not canonical.exists()


def test_materialize_from_prompt_reports_a_failed_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _minted_prompt(tmp_path)
    monkeypatch.setattr(ch, "materialize", lambda path, params: False)
    canonical, leg = ch.materialize_from_prompt(tmp_path, prompt)
    assert leg == "params-write"
    assert canonical == ch.params_path(tmp_path, "ask-1")


def test_prewrite_for_spawn_round_trips_apostrophes_quotes_and_newlines(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, "ask-1", _SCRIPT)
    params = {"run_id": "ask-1", "run_token": token, "script_path": _SCRIPT, "note": "it's", "q": 'say "hi"', "nl": "a\nb"}
    written, leg = ch.prewrite_for_spawn(tmp_path, "Commit.\n" + ch.render_params_block(params))
    assert leg is None
    assert json.loads(written.read_text(encoding="utf-8")) == params


def test_prewrite_for_spawn_clears_a_stale_refusal_only_on_success(tmp_path: Path) -> None:
    target = ch.params_path(tmp_path, "ask-1")
    target.parent.mkdir(parents=True)
    ch.note_refusal(str(target), "stale")
    refusal = target.with_name(ch.REFUSAL_FILE_NAME)
    bad = ch.render_params_block({"run_id": "ask-1", "run_token": "f" * 32, "script_path": _SCRIPT})
    assert ch.prewrite_for_spawn(tmp_path, bad)[1] == "params-token"
    assert refusal.exists()
    assert ch.prewrite_for_spawn(tmp_path, _minted_prompt(tmp_path)) == (target, None)
    assert not refusal.exists()


@pytest.mark.parametrize("bad", ["", "../x", "a/b", None, 5, "-x"])
def test_params_writer_bound_refuses_a_bad_run_id(tmp_path: Path, bad) -> None:
    assert ch.params_writer_bound(tmp_path, bad) is False


def test_params_writer_bound_needs_the_writer_seam_to_call_prewrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ch.params_writer_bound(tmp_path, "ask-1") is True
    seam = tmp_path / "hook.py"
    seam.write_text("def compose_catering(): pass\n", encoding="utf-8")
    monkeypatch.setattr(ch, "PRE_SPAWN_WRITER_FILE", seam)
    assert ch.params_writer_bound(tmp_path, "ask-1") is False
    monkeypatch.setattr(ch, "PRE_SPAWN_WRITER_FILE", tmp_path / "absent.py")
    assert ch.params_writer_bound(tmp_path, "ask-1") is False


@pytest.mark.spawns_process
def test_js_and_python_block_agree() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    prog = ch.PARAMS_BLOCK_JS + f"\nprocess.stdout.write(_terminalCommitParamsBlock({json.dumps(PARAMS)}));"
    out = subprocess.run(
        [node, "-"], input=prog.encode("utf-8"), capture_output=True, timeout=30, **no_console_creationflags()
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode("utf-8") == ch.render_params_block(PARAMS)


_SESSION = "sess-door-open"


def _door_failed_open_run(tmp_path, monkeypatch, run_id: str = "ask-1", token=None, receipt: bool = True):
    """A run whose spawn prompt carries the params block but whose guard writer never ran:
    no params file, no land-params sibling, a door fail-open logged after the mint."""
    from coordinator_core.ops.dispatch_emit import run_token

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    minted = run_token.mint(repo, run_id, _SCRIPT)
    params = {
        "run_id": run_id,
        "run_token": token or minted,
        "script_path": _SCRIPT,
        "inline_review": {"verdict": "met"},
    }
    prompt = "Commit.\n" + ch.render_params_block(params)
    wf = claude / "projects" / "slug" / _SESSION / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    (wf / "agent-a.jsonl").write_text(json.dumps(_record(prompt)) + "\n", encoding="utf-8")
    if receipt:
        script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.with_name(script.name + ".emitted.json").write_text(
            json.dumps({"session_id": _SESSION}), encoding="utf-8"
        )
    return repo, params


def test_recover_params_rederives_from_the_spawn_prompt_when_the_door_failed_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, params = _door_failed_open_run(tmp_path, monkeypatch)
    target = ch.params_path(repo, "ask-1")
    assert not target.exists() and not ch.land_params_path(repo, "ask-1").exists()
    recovered = ch.recover_params(repo, "ask-1")
    assert recovered == target
    assert json.loads(target.read_text(encoding="utf-8")) == params
    assert ch.recorded_land_params(repo, "ask-1") == params


def test_cli_retry_recovers_and_never_reports_the_file_unwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.invoke import __main__ as invoke_main

    repo, _ = _door_failed_open_run(tmp_path, monkeypatch)
    _, stderr, _ = invoke_main._dispatch_argv(
        ["dispatch.land_run", "--params-file", str(ch.params_path(repo, "ask-1"))], str(repo), allow_warm=False
    )
    assert "recovered it" in stderr
    assert "was never written" not in stderr


def test_spawn_recovery_refuses_a_token_the_run_never_minted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _door_failed_open_run(tmp_path, monkeypatch, token="f" * 32)
    assert ch.recover_params(repo, "ask-1") is None
    assert not ch.params_path(repo, "ask-1").exists()


def test_spawn_recovery_needs_the_runs_emission_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _door_failed_open_run(tmp_path, monkeypatch, receipt=False)
    assert ch.recover_params(repo, "ask-1") is None


def test_spawn_recovery_ignores_another_runs_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _door_failed_open_run(tmp_path, monkeypatch)
    assert ch.recover_params(repo, "ask-2") is None


_UNICODE_PARAMS = {**PARAMS, "note": "café   \U0001f600 it's", "paths": ["a" * k for k in range(1, 6)]}


@pytest.mark.parametrize("params", [PARAMS, _UNICODE_PARAMS])
def test_line_round_trips_and_is_one_opaque_line(params) -> None:
    line = ch.render_params_line(params)
    assert line.startswith(ch.LINE_PREFIX) and "\n" not in line and "=" not in line
    assert '"run_token"' not in line and params["run_token"] not in line
    assert ch.prompt_params(line) == params
    assert ch.prompt_params(_indent("Commit.\n" + line + "\nafter")) == params


def test_line_and_legacy_block_each_decode_alone_but_not_together() -> None:
    line, block = ch.render_params_line(PARAMS), ch.render_params_block(PARAMS)
    assert ch.prompt_params(block) == PARAMS
    assert ch.prompt_params(line) == PARAMS
    assert ch.prompt_params(line + "\n" + block) is None
    assert ch.prompt_params(line + "\n" + line) is None
    assert ch.prompt_params(line + "\n" + ch.BLOCK_OPEN) is None
    assert ch.prompt_params(line + "\n" + ch.BLOCK_CLOSE) is None


def test_line_rejects_malformed_payloads() -> None:
    good = ch.render_params_line(PARAMS)
    no_token = {k: v for k, v in PARAMS.items() if k != "run_token"}
    for bad in (
        ch.LINE_PREFIX,
        ch.LINE_PREFIX + "!!!!",
        ch.LINE_PREFIX + "A",
        good + "AAAA",
        ch.render_params_line(no_token),
        ch.LINE_PREFIX + "WzFd",  # base64url of "[1]"
        ch.LINE_PREFIX + "bm90IGpzb24",  # "not json"
        ch.LINE_PREFIX + "/+/+",  # standard-alphabet characters
    ):
        assert ch.prompt_params(bad) is None


def test_prewrite_for_spawn_writes_from_the_line_carrier(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, "ask-1", _SCRIPT)
    params = {"run_id": "ask-1", "run_token": token, "script_path": _SCRIPT, "note": "it's é", "nl": "a\nb"}
    written, leg = ch.prewrite_for_spawn(tmp_path, _indent("Commit.\n" + ch.render_params_line(params)))
    assert leg is None
    assert json.loads(written.read_text(encoding="utf-8")) == params
    forged = {**params, "run_token": "f" * 32}
    assert ch.prewrite_for_spawn(tmp_path, ch.render_params_line(forged))[1] == "params-token"


_REFIRE_RUN = "warp-2026-12-10-01215d-3-host-parity-20261210T110758-ed6035"
_RESUME_SCRIPT = f"state/warp/{_REFIRE_RUN}/resume-script.workflow.mjs"


def _refired_run(repo: Path, run_id: str = _REFIRE_RUN, launcher_script: str = _RESUME_SCRIPT) -> str:
    """A halted run's refire: the token is minted against the run's scratch script (as `_resume_fire_args` does)
    and `refire-launches.jsonl` names the resume script the refire launched. Returns the token."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halt_resume_record, run_token

    (repo / ".git").mkdir(exist_ok=True)
    token = run_token.mint(repo, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs", carry_prior=True)
    rd = ask_contract.record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    halt_resume_record.write_refire_record(rd, repo / launcher_script, "stored", None, 1.0)
    return token


def _refire_prompt(token: str, script: str, run_id: str = _REFIRE_RUN) -> str:
    return "Commit.\n" + ch.render_params_block({"run_id": run_id, "run_token": token, "script_path": script})


def test_a_refire_prompt_naming_the_current_launcher_script_writes_the_params_file(tmp_path: Path) -> None:
    token = _refired_run(tmp_path)
    prompt = _refire_prompt(token, _RESUME_SCRIPT)
    target = ch.params_path(tmp_path, _REFIRE_RUN)
    assert ch.prewrite_for_spawn(tmp_path, prompt) == (target, None)
    assert json.loads(target.read_text(encoding="utf-8")) == ch.prompt_params(prompt)


def test_a_refire_prompt_naming_the_launcher_by_absolute_path_writes_the_params_file(tmp_path: Path) -> None:
    token = _refired_run(tmp_path)
    prompt = _refire_prompt(token, (tmp_path / _RESUME_SCRIPT).as_posix())
    assert ch.prewrite_for_spawn(tmp_path, prompt)[1] is None


def test_a_refire_prompt_refuses_a_forged_token(tmp_path: Path) -> None:
    _refired_run(tmp_path)
    canonical, leg = ch.prewrite_for_spawn(tmp_path, _refire_prompt("f" * 32, _RESUME_SCRIPT))
    assert leg == "params-token"
    assert not canonical.exists()


def test_a_refire_prompt_refuses_a_script_that_is_not_the_runs_launcher(tmp_path: Path) -> None:
    token = _refired_run(tmp_path)
    canonical, leg = ch.prewrite_for_spawn(tmp_path, _refire_prompt(token, "scratch/warp/other.workflow.mjs"))
    assert leg == "params-token"
    assert not canonical.exists()


def test_a_refire_prompt_refuses_another_runs_token(tmp_path: Path) -> None:
    other = "warp-2026-12-10-other-20261210T110758-aaaaaa"
    other_token = _refired_run(tmp_path, other, f"state/warp/{other}/resume-script.workflow.mjs")
    token = _refired_run(tmp_path)
    assert other_token != token
    canonical, leg = ch.prewrite_for_spawn(tmp_path, _refire_prompt(other_token, _RESUME_SCRIPT))
    assert leg == "params-token"
    assert not canonical.exists()


def _unlaunched_run(tmp_path: Path) -> str:
    from coordinator_core.ops.dispatch_emit import run_token

    (tmp_path / ".git").mkdir()
    return run_token.mint(tmp_path, _REFIRE_RUN, f"{RUN_DIR_ROOT}/{_REFIRE_RUN}.workflow.mjs")


def test_a_run_with_no_launcher_record_is_admitted_under_its_own_resume_script(tmp_path: Path) -> None:
    token = _unlaunched_run(tmp_path)
    target = ch.params_path(tmp_path, _REFIRE_RUN)
    assert ch.prewrite_for_spawn(tmp_path, _refire_prompt(token, _RESUME_SCRIPT)) == (target, None)
    assert target.is_file()


@pytest.mark.parametrize("script", [
    "state/warp/warp-2026-12-10-other-20261210T110758-aaaaaa/resume-script.workflow.mjs",
    "scratch/warp/warp-2026-12-10-other-20261210T110758-aaaaaa.workflow.mjs",
    "scratch/warp/other.workflow.mjs",
])
def test_a_run_with_no_launcher_record_refuses_any_script_but_its_own_two(tmp_path: Path, script: str) -> None:
    token = _unlaunched_run(tmp_path)
    assert ch.prewrite_for_spawn(tmp_path, _refire_prompt(token, script))[1] == "params-token"
    assert not ch.params_path(tmp_path, _REFIRE_RUN).exists()


@pytest.mark.spawns_process
def test_js_and_python_line_agree() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    for params in (PARAMS, _UNICODE_PARAMS, {**PARAMS, "note": "😀"}):
        prog = ch.PARAMS_LINE_JS + f"\nprocess.stdout.write(_terminalCommitParamsLine({json.dumps(params)}));"
        out = subprocess.run(
            [node, "-"], input=prog.encode("utf-8"), capture_output=True, timeout=30, **no_console_creationflags()
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.decode("utf-8") == ch.render_params_line(params)
