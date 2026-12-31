"""agent_leg_remote: placement, local fallback, diff apply to declared writes only, receipts and the far-side ops."""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.group_em import run_delta
from coordinator_core.ops import agent_leg_remote as alr
from coordinator_core.ops import test_leg_remote as tlr
from coordinator_core.testing import git_setup

SHA = "a" * 40
BOX = {"box_id": "gipsy", "transport": {"kind": "ssh", "host": "gipsy", "invoke": "/x/coordinator-invoke"}}
CHOSEN = {"box": BOX, "box_id": "gipsy", "local": False, "load_pct": 10.0, "local_load_pct": 80.0, "reason": "remote_below_local"}
LOCAL = {"box": None, "box_id": "machine-a", "local": True, "load_pct": 80.0, "local_load_pct": 80.0, "reason": "no_remote_below_local"}


def _git(root: Path, *args: str, data: bytes = b"") -> bytes:
    done = git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         input=data, capture_output=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.py").write_text("one\n", encoding="utf-8")
    (root / "b.py").write_text("keep\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _diff_of(root: Path, **edits: str) -> bytes:
    for name, text in edits.items():
        (root / (name + ".py")).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    diff = _git(root, "diff", "--binary", "--cached", "HEAD")
    _git(root, "reset", "-q", "--hard", "HEAD")
    return diff


def _bundle(root=None):
    patch, files = b"", {}
    return {"head_sha": SHA, "patch": patch, "files": files, "digest": run_delta._digest(SHA, patch, files)}


@pytest.fixture
def leg(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(run_delta, "bundle", lambda r, run_id: _bundle())
    prompt = tmp_path / "executor.prompt"
    prompt.write_text("do the row", encoding="utf-8")
    out = tmp_path / "run" / "executor.result.json"
    argv = ["--leg", "executor", "--prompt-file", str(prompt), "--out", str(out), "--repo-root", str(repo),
            "--writes", "a.py", "c.py"]
    return type("Leg", (), {"argv": argv, "out": out, "repo": repo, "prompt": prompt})


def _remote(replies, calls):
    def remote(box, op, stdin_bytes, *, timeout):
        calls.append((op, json.loads(stdin_bytes)))
        step = replies.pop(0)
        return step(op) if callable(step) else step

    return remote


def _ok(reply):
    return {"ok": True, "reply": reply}


def _done(reply, diff=b""):
    return _ok({"ok": True, "state": "done", "rc": 0,
                "verdict": {"reply": reply, "diff_b64": base64.b64encode(diff).decode()}})


def _run(argv, chooser, remote):
    ticks = iter(range(0, 100_000, 1))
    return alr.main(argv, chooser=lambda leg_name: chooser, remote=remote, clock=lambda: next(ticks), sleep=lambda s: None)


def _receipt(leg):
    return json.loads((leg.out.parent / "executor-placement.json").read_text(encoding="utf-8"))


def test_executor_places_remote_and_applies_diff_to_declared_writes_only(leg, capsys):
    diff = _diff_of(leg.repo, a="two\n", b="changed\n")
    calls: list = []
    remote = _remote([_ok({"ok": True, "job": "j"}), _ok({"ok": True, "state": "running"}), _done("DONE: C1", diff)], calls)
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert (leg.repo / "a.py").read_text(encoding="utf-8") == "two\n"
    assert (leg.repo / "b.py").read_text(encoding="utf-8") == "keep\n"
    body = json.loads(leg.out.read_text(encoding="utf-8"))
    assert (body["placed"], body["reply"], body["box_id"], body["fallback"]) == (True, "DONE: C1", "gipsy", None)
    assert json.loads(capsys.readouterr().out) == body
    rec = _receipt(leg)
    assert (rec["box_id"], rec["load_pct"], rec["local_load_pct"], rec["fallback"]) == ("gipsy", 10.0, 80.0, None)
    assert (rec["head_sha"], rec["delta_digest"], rec["dropped_paths"]) == (SHA, _bundle()["digest"], ["b.py"])
    assert [c[0] for c in calls] == ["agent_leg.remote_run", "agent_leg.remote_poll", "agent_leg.remote_poll"]
    assert calls[0][1]["prompt"] == "do the row" and calls[0][1]["writes"] == ["a.py", "c.py"]


def test_review_places_remote_with_structured_reply_and_no_diff(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(run_delta, "bundle", lambda r, run_id: _bundle())
    prompt = tmp_path / "review.prompt"
    prompt.write_text("review it", encoding="utf-8")
    out = tmp_path / "run" / "review.result.json"
    verdict = {"verdict": "ok"}
    calls: list = []
    remote = _remote([_ok({"ok": True, "job": "j"}), _done(verdict)], calls)
    argv = ["--leg", "review", "--prompt-file", str(prompt), "--out", str(out), "--repo-root", str(repo),
            "--schema-file", str(_schema_file(tmp_path))]
    assert _run(argv, CHOSEN, remote) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["reply"] == verdict
    assert json.loads((out.parent / "review-placement.json").read_text(encoding="utf-8"))["fallback"] is None
    assert calls[0][1]["schema"] == {"type": "object"} and calls[0][1]["leg"] == "review"


def _schema_file(tmp_path):
    path = tmp_path / "schema.json"
    path.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    return path


def test_local_choice_reports_unplaced_with_receipt_and_no_remote_call(leg, capsys):
    remote = _remote([], [])
    assert _run(leg.argv, LOCAL, remote) == 0
    body = json.loads(leg.out.read_text(encoding="utf-8"))
    assert (body["placed"], body["fallback"], body["reason"]) == (False, "local", "no_remote_below_local")
    rec = _receipt(leg)
    assert (rec["fallback"], rec["reason"], rec["head_sha"]) == ("local", "no_remote_below_local", None)
    assert json.loads(capsys.readouterr().out)["placed"] is False


def test_executor_without_declared_writes_is_never_placed_and_never_asks_the_chooser(leg):
    argv = [a for a in leg.argv[:-3]]
    asked: list = []

    def chooser(leg_name):
        asked.append(leg_name)
        return CHOSEN

    ticks = iter(range(100))
    alr.main(argv, chooser=chooser, remote=_remote([], []), clock=lambda: next(ticks), sleep=lambda s: None)
    assert asked == []
    assert json.loads(leg.out.read_text(encoding="utf-8"))["reason"] == "no_declared_writes"


def test_unreachable_remote_reports_local_fallback_with_the_transport_reason(leg):
    remote = _remote([{"ok": False, "state": "unknown", "reason": "ssh_exit_255"}], [])
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert json.loads(leg.out.read_text(encoding="utf-8"))["placed"] is False
    rec = _receipt(leg)
    assert (rec["fallback"], rec["reason"], rec["box_id"]) == ("local", "ssh_exit_255", "gipsy")


def test_far_box_without_agent_cli_falls_back_with_that_reason(leg):
    remote = _remote([_ok({"ok": False, "reason": "no-agent-cli"})], [])
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert _receipt(leg)["reason"] == "no-agent-cli"


def test_diff_that_does_not_apply_falls_back_local_and_leaves_the_tree_alone(leg):
    diff = _diff_of(leg.repo, a="two\n")
    (leg.repo / "a.py").write_text("peer edit\n", encoding="utf-8")
    remote = _remote([_ok({"ok": True, "job": "j"}), _done("DONE", diff)], [])
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert (leg.repo / "a.py").read_text(encoding="utf-8") == "peer edit\n"
    rec = _receipt(leg)
    assert rec["fallback"] == "local" and rec["reason"].startswith("diff_apply_failed:")
    assert json.loads(leg.out.read_text(encoding="utf-8"))["placed"] is False


def test_sha_absent_ships_a_git_bundle_once(leg, monkeypatch):
    monkeypatch.setattr(tlr, "_git_bundle", lambda root, have: b"packed")
    calls: list = []
    remote = _remote([_ok({"ok": False, "reason": "sha_absent", "have": None}), _ok({"ok": True, "job": "j"}),
                      _done("DONE", b"")], calls)
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert "git_bundle_b64" not in calls[0][1] and base64.b64decode(calls[1][1]["git_bundle_b64"]) == b"packed"
    assert json.loads(leg.out.read_text(encoding="utf-8"))["placed"] is True


def test_lost_remote_job_falls_back(leg):
    remote = _remote([_ok({"ok": True, "job": "j"}), _ok({"ok": True, "state": "lost"})], [])
    assert _run(leg.argv, CHOSEN, remote) == 0
    assert _receipt(leg)["reason"] == "remote_job_lost"


def test_missing_required_argument_is_a_usage_error(tmp_path):
    assert alr.main(["--leg", "executor"]) == alr.EXIT_USAGE
    assert alr.main(["--leg", "bogus", "--prompt-file", "p", "--out", str(tmp_path / "o.json")]) == alr.EXIT_USAGE


def test_missing_required_argument_prints_one_not_placeable_object(capsys):
    assert alr.main(["--leg", "executor"]) == alr.EXIT_USAGE
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"placed": False, "not_placeable": "missing --prompt-file, --out"}
    assert "--leg, --prompt-file and --out are required" in captured.err


def test_bad_arguments_print_one_not_placeable_object(capsys):
    assert alr.main(["--no-such-flag"]) == alr.EXIT_USAGE
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert body["placed"] is False and body["not_placeable"].startswith("bad arguments")
    assert "bad arguments" in captured.err


def _token(argv):
    return base64.urlsafe_b64encode(json.dumps(argv).encode("utf-8")).decode().rstrip("=")


def test_argv_token_parses_to_the_same_arguments_as_the_plain_list(tmp_path):
    argv = ["--leg", "executor", "--prompt-file", "D:/a b/it's \"q\" é.md", "--out", str(tmp_path / "o.json"),
            "--writes", "a.py", "b.py"]
    args = alr._parser().parse_args(alr._decode_argv_token(_token(argv)))
    assert args.leg == "executor" and args.prompt_file == "D:/a b/it's \"q\" é.md"
    assert args.writes == ["a.py", "b.py"]


def test_argv_token_keeps_percent_and_non_ascii_literal():
    argv = ["--prompt-file", "scratch/a%20b.md", "--out", "x%7B%7D-é-日本.json"]
    assert alr._decode_argv_token(_token(argv)) == argv


def test_main_with_argv_token_reaches_the_required_argument_check(capsys):
    assert alr.main(["--argv", _token(["--leg", "executor"])]) == alr.EXIT_USAGE
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"placed": False, "not_placeable": "missing --prompt-file, --out"}


@pytest.mark.parametrize("token", ["!!!", base64.urlsafe_b64encode(b"%7B%7D").decode(),
                                   base64.urlsafe_b64encode(b"%5B1%5D").decode(),
                                   base64.urlsafe_b64encode(b"\xff\xfe").decode()])
def test_bad_argv_token_prints_one_not_placeable_object(token, capsys):
    assert alr.main(["--argv", token]) == alr.EXIT_USAGE
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert body["placed"] is False and body["not_placeable"].startswith("bad arguments")
    assert "bad arguments" in captured.err


def test_words_after_the_argv_token_are_a_typed_not_placeable_naming_them(capsys):
    token = _token(["--leg", "executor", "--prompt-file", "p", "--out", "o.json"])
    assert alr.main(["--argv", token, "Read", "x.md", "in", "full"]) == alr.EXIT_USAGE
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert body["placed"] is False and "Read x.md in full" in body["not_placeable"]
    assert "words after the --argv token" in captured.err


def test_the_command_line_of_a_default_composed_worker_brief_never_returns_a_usage_error(tmp_path, monkeypatch):
    import shlex

    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_placed_leg_argv_parses as composed

    from coordinator_core.conftest import _REAL_CONTENT_ROOT

    plugin_root = Path(_REAL_CONTENT_ROOT) / "coordinator"
    if not (plugin_root / "snippets").is_dir():
        pytest.skip("no coordinator content checkout to compose a worker brief against")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    # the prefix reader needs the unjoined script; joining drops newlines only
    monkeypatch.setattr(composed.ask_compose, "_join_code_lines", lambda text: text)
    script = composed._compose(residual=True)
    leg, extra, row = composed._CASES["plain"]
    command = composed._command(composed._prefix(script, leg, extra, row))
    assert command is not None
    tokens = shlex.split(command, posix=True)
    argv = tokens[tokens.index(composed._MODULE) + 1:]
    assert argv[0] == "--argv" and len(argv) == 2
    monkeypatch.chdir(tmp_path)
    written = []
    monkeypatch.setattr(alr, "_emit", lambda out, body: written.append(("emit", body)))
    monkeypatch.setattr(alr, "_receipt", lambda out, *a, **kw: written.append(("receipt", out)))
    rc = alr.main(argv, chooser=lambda leg_name: LOCAL, remote=_remote([], []))
    assert rc != alr.EXIT_USAGE
    assert [kind for kind, _ in written] == ["receipt", "emit"] and written[1][1]["leg"] == "executor"


@pytest.mark.parametrize("run_abs", ["run//nested", r"run\nested"])
@pytest.mark.parametrize("placed", [True, False])
def test_composed_placement_result_has_command_identity(leg, tmp_path, monkeypatch, capsys, run_abs, placed):
    import re
    import shlex
    import textwrap

    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_placed_leg_argv_parses as composed

    # Keep a normalization-sensitive path spelling even when running on POSIX.
    run_abs = tmp_path.as_posix() + "/" + run_abs
    script = textwrap.dedent(ask_compose._placed_leg_js("probe", str(leg.repo), run_abs)) + "\n"
    row = {"id": "C1", "brief_path": str(leg.prompt), "model": "sonnet", "writes": ["a.py"]}
    prefix = composed._prefix(script, "executor", [], row)
    command = composed._command(prefix)
    assert command is not None
    tokens = shlex.split(command, posix=True)
    argv = tokens[tokens.index(composed._MODULE) + 1:]
    assert len(argv) == 2 and argv[0] == "--argv"
    args = alr._parser().parse_args(alr._decode_argv_token(argv[1]))
    condition = re.search(r"`leg` equal to `([^`]+)`, `out` equal to `([^`]+)` and a non-null `reply`", prefix)
    assert condition is not None
    assert (args.leg, args.out) == condition.groups()
    assert args.out == run_abs + "/executor-C1.result.json"

    reply = "DONE: C1"
    calls = []
    steps = []
    if placed:
        steps = [_ok({"ok": True, "job": "j"}), _done(reply, _diff_of(leg.repo, a="two\n"))]
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    monkeypatch.chdir(foreign)
    assert _run(argv, CHOSEN if placed else LOCAL, _remote(steps, calls)) == 0
    printed = json.loads(capsys.readouterr().out)
    disk = json.loads(Path(args.out).read_text(encoding="utf-8"))
    assert printed == disk
    assert (printed["leg"], printed["out"]) == (args.leg, args.out)
    assert printed["placed"] is placed
    assert (printed["reply"], printed["fallback"]) == ((reply, None) if placed else (None, "local"))
    assert (leg.repo / "a.py").read_text(encoding="utf-8") == ("two\n" if placed else "one\n")
    assert [call[0] for call in calls] == ([alr.CALL_RUN, alr.CALL_POLL] if placed else [])


@pytest.mark.parametrize("kind", ["executor", "review"])
@pytest.mark.parametrize("location", ["root", "nested", "both", "decoy-only", "absolute", "neither"])
def test_placement_takes_the_composed_brief_only_from_the_named_repo(leg, tmp_path, monkeypatch, capsys, kind, location):
    import shlex
    import textwrap

    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_placed_leg_argv_parses as composed

    nested = leg.repo / "nested"
    relative = Path("work") / "brief.md"
    prompt, decoy = leg.repo / relative, nested / relative
    for path in (prompt, decoy):
        path.parent.mkdir(parents=True)
    present = location not in ("decoy-only", "neither")
    if present:
        prompt.write_bytes(b"root brief\r\n")
    if location in ("both", "decoy-only", "absolute"):
        decoy.write_text("unrelated brief", encoding="utf-8")
    script = textwrap.dedent(ask_compose._placed_leg_js("probe", str(leg.repo), str(tmp_path / "run"))) + "\n"
    row = {"id": "C1", "brief_path": (prompt if location == "absolute" else relative).as_posix(),
           "model": "sonnet", "writes": ["a.py"]}
    extra = ["--schema-name", "falsifier_integrity_result"] if kind == "review" else []
    tokens = shlex.split(composed._command(composed._prefix(script, kind, extra, row)), posix=True)
    argv = tokens[tokens.index(composed._MODULE) + 1:]
    monkeypatch.chdir(leg.repo if location == "root" else nested)
    calls = []
    reply = {"findings": []} if kind == "review" else "DONE: C1"
    transport = _remote([_ok({"ok": True, "job": "j"}), _done(reply)], calls)
    assert _run(argv, CHOSEN, transport) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer == json.loads(Path(answer["out"]).read_text(encoding="utf-8"))
    assert answer["placed"] is present and answer["leg"] == kind
    if present:
        assert [op for op, _ in calls] == [alr.CALL_RUN, alr.CALL_POLL]
        assert calls[0][1]["prompt"] == "root brief\n"
        assert answer["reply"] == reply
    else:
        assert not calls and answer["box_id"] is None and answer["reply"] is None
        assert answer["reason"].startswith("inputs_unreadable:")


@pytest.mark.parametrize("mode", ["missing-root", "outside-root"])
def test_relative_brief_cannot_fall_back_to_cwd(leg, monkeypatch, capsys, mode):
    monkeypatch.chdir(leg.prompt.parent)
    relative = leg.prompt.name
    args = list(leg.argv)
    if mode == "missing-root":
        index = args.index("--repo-root")
        del args[index:index + 2]
    else:
        relative = "../" + relative
    args[args.index("--prompt-file") + 1] = relative
    calls = []
    assert _run(args, CHOSEN, _remote([], calls)) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["placed"] is False and reply["reason"].startswith("inputs_unreadable:")
    assert not calls


def test_apply_diff_keeps_only_declared_paths(repo):
    diff = _diff_of(repo, a="two\n", b="changed\n")
    applied, dropped, error = alr.apply_diff(repo, diff, ["a.py"])
    assert (applied, dropped, error) == (["a.py"], ["b.py"], "")
    assert (repo / "b.py").read_text(encoding="utf-8") == "keep\n"
    assert alr.apply_diff(repo, diff, ["zzz.py"])[0] == []


def test_reply_of_prefers_structured_output_and_tails_text():
    assert alr._reply_of({"structured_output": {"v": 1}, "result": "x"}, "review", {"type": "object"}) == {"v": 1}
    assert alr._reply_of({"result": json.dumps({"v": 2})}, "review", {"type": "object"}) == {"v": 2}
    assert alr._reply_of({"result": "not json"}, "review", {"type": "object"}) is None
    assert alr._reply_of({"result": "z" * 20_000}, "executor", None) == "z" * alr.REPLY_TAIL_CHARS


@pytest.fixture
def far(tmp_path, repo, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    spawned: list = []
    monkeypatch.setattr(tlr, "_scratch_root", lambda: scratch)
    monkeypatch.setattr(alr, "_agent_cli", lambda: "/far/claude")
    monkeypatch.setattr(tlr, "_spawn_detached", lambda argv, jdir: spawned.append((argv, jdir)) or 4321)
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    bundle = {"head_sha": head, "patch": b"", "files": {}, "digest": run_delta._digest(head, b"", {})}
    params = {"leg": "executor", "prompt": "p", "schema": None, "model": None, "budget_s": 60,
              "head_sha": head, "digest": bundle["digest"], "patch_b64": "", "files_b64": {}}
    return type("Far", (), {"scratch": scratch, "spawned": spawned, "params": params, "repo": repo})


def test_remote_run_starts_a_detached_job_and_poll_reads_its_result(far, monkeypatch):
    monkeypatch.setattr(tlr, "_alive", lambda pid: True)
    reply = alr.remote_run(far.params, repo_root=far.repo)
    assert reply["ok"] is True and far.spawned[0][0][-2] == "--far-wrap"
    job = reply["job"]
    assert alr.remote_poll({"job": job})["state"] == "running"
    jdir = tlr._job_dir(far.scratch, job)
    (jdir / "result.json").write_text(json.dumps({"reply": "DONE", "diff_b64": ""}), encoding="utf-8")
    (jdir / "exit.json").write_text(json.dumps({"rc": 0, "stage": "done"}), encoding="utf-8")
    done = alr.remote_poll({"job": job})
    assert (done["state"], done["verdict"]["reply"]) == ("done", "DONE")


def test_remote_run_refuses_a_missing_agent_cli_a_bad_digest_and_an_absent_sha(far, monkeypatch):
    monkeypatch.setattr(alr, "_agent_cli", lambda: None)
    assert alr.remote_run(far.params, repo_root=far.repo) == {"ok": False, "reason": "no-agent-cli"}
    monkeypatch.setattr(alr, "_agent_cli", lambda: "/far/claude")
    assert alr.remote_run({**far.params, "digest": "0" * 64}, repo_root=far.repo)["reason"] == "digest_mismatch"
    gone = "b" * 40
    absent = {**far.params, "head_sha": gone, "digest": run_delta._digest(gone, b"", {})}
    reply = alr.remote_run(absent, repo_root=far.repo)
    assert (reply["ok"], reply["reason"]) == (False, "sha_absent")
    assert alr.remote_run({"leg": "bogus"}, repo_root=far.repo)["reason"] == "bad_params"
    assert far.spawned == []


def test_remote_run_without_the_scratch_root_key_is_a_typed_refusal_naming_it(far, monkeypatch):
    monkeypatch.setattr(tlr, "_scratch_root", lambda: None)
    reply = alr.remote_run(far.params, repo_root=far.repo)
    assert reply == {"ok": False, "reason": "settings-key-missing: paths.scratch_root"}
    assert alr.remote_poll({"job": "0123456789abcdef-01234567"})["reason"].startswith("settings-key-missing")


def test_remote_poll_reports_a_dead_job_lost(far, monkeypatch):
    job = alr.remote_run(far.params, repo_root=far.repo)["job"]
    monkeypatch.setattr(tlr, "_alive", lambda pid: False)
    assert alr.remote_poll({"job": job})["state"] == "lost"
    assert alr.remote_poll({"job": "../x"})["reason"] == "bad_params"


def _npm_install(home: Path, *, native: bool, script: bool) -> Path:
    npm = home / "AppData" / "Roaming" / "npm"
    pkg = npm / "node_modules" / "@anthropic-ai" / "claude-code"
    (pkg / "bin").mkdir(parents=True)
    (npm / "claude.cmd").write_text("@echo off\r\n", encoding="utf-8")
    if native:
        (pkg / "bin" / "claude.exe").write_bytes(b"MZ")
    if script:
        (pkg / "cli.js").write_text("//", encoding="utf-8")
    return npm


def test_windows_cmd_shim_resolves_to_its_native_target_never_the_shim(tmp_path):
    npm = _npm_install(tmp_path, native=True, script=False)
    cli = alr._agent_cli(windows=True, which=lambda n: str(npm / "claude.cmd") if n == "claude" else None, home=tmp_path)
    assert cli == [str(npm / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe")]


def test_windows_cmd_shim_falls_back_to_node_plus_script(tmp_path):
    npm = _npm_install(tmp_path, native=False, script=True)
    which = {"claude": str(npm / "claude.cmd"), "node": "C:/node/node.exe"}.get
    cli = alr._agent_cli(windows=True, which=which, home=tmp_path)
    assert cli == ["C:/node/node.exe", str(npm / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js")]


def test_windows_shim_without_a_native_target_is_refused(tmp_path):
    npm = _npm_install(tmp_path, native=False, script=False)
    assert alr._agent_cli(windows=True, which=lambda n: str(npm / "claude.cmd") if n == "claude" else None,
                          home=tmp_path) is None


def test_windows_native_exe_on_path_is_used_and_posix_resolution_is_unchanged(tmp_path):
    exe = str(tmp_path / "claude.exe")
    assert alr._agent_cli(windows=True, which=lambda n: exe if n == "claude.exe" else None, home=tmp_path) == [exe]
    assert alr._agent_cli(windows=False, which=lambda n: "/usr/bin/claude", home=tmp_path) == ["/usr/bin/claude"]
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    (tmp_path / ".local" / "bin" / "claude").write_text("", encoding="utf-8")
    assert alr._agent_cli(windows=False, which=lambda n: None, home=tmp_path) == [str(tmp_path / ".local/bin/claude")]


def test_wrap_launches_the_native_argv_with_an_ampersand_schema_verbatim(tmp_path, monkeypatch):
    jdir = tmp_path / "job"
    jdir.mkdir()
    schema = {"type": "object", "description": "a & b && c"}
    native = str(tmp_path / "claude.exe")
    (jdir / "job.json").write_text(json.dumps({
        "repo": str(tmp_path), "head_sha": "a" * 40, "digest": "d", "patch_b64": "", "files_b64": {},
        "leg": "review", "prompt": "x & y", "schema": schema, "model": None, "budget_s": 5, "cli": [native],
    }), encoding="utf-8")
    export = tmp_path / "export"
    export.mkdir()
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if cmd[0] == native:
            body = json.dumps({"structured_output": {"ok": True}}).encode()
        else:
            body = json.dumps({"export_dir": str(export)}).encode()
        return subprocess.CompletedProcess(cmd, 0, stdout=body if cmd[0] == native else body.decode(), stderr="")

    monkeypatch.setattr(alr.subprocess, "run", fake_run)
    monkeypatch.setattr(tlr, "_git", lambda *a, **k: subprocess.CompletedProcess([], 0, stdout=b"", stderr=b""))
    settings_bin = tmp_path / "settings" / "bin"
    settings_bin.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_bin.parent))
    monkeypatch.setenv("PATH", "base")
    monkeypatch.setattr(alr, "registered_plugin_flags", lambda: ["--plugin-dir", "/far/coordinator"])
    assert alr._wrap(jdir) == 0
    cmd, kw = next(c for c in calls if c[0][0] == native)
    assert kw["env"]["PATH"].split(os.pathsep) == ["base", str(settings_bin)]
    assert not cmd[0].lower().endswith((".cmd", ".bat"))
    assert cmd[cmd.index("--plugin-dir") + 1] == "/far/coordinator"
    assert cmd[cmd.index("--json-schema") + 1] == json.dumps(schema)
    assert not kw.get("shell")
    assert not (jdir / "wrap.err").exists(), (jdir / "wrap.err").read_text() if (jdir / "wrap.err").exists() else ""
