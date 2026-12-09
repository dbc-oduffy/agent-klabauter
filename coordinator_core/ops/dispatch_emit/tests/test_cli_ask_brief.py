"""CLI ask route: --brief/--brief-file/--context reach compose_ask_script and the receipt."""

from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, cli

_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_REAL = ask_compose.compose_ask_script


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


@pytest.fixture
def seen(monkeypatch):
    got: list = []

    def spy(**kwargs):
        got.append(kwargs.get("em_brief"))
        if "em_brief" not in inspect.signature(_REAL).parameters:
            kwargs.pop("em_brief", None)
        return _REAL(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", spy)
    return got


def _emit(repo, capsys, *argv):
    rc = cli.main([*argv, "--repo-root", str(repo)])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_inline_brief_emits_and_reaches_compose(repo, capsys, seen):
    rc, out, _ = _emit(repo, capsys, "--ask", "add a thing", "--brief", "be careful")
    assert rc == 0
    assert seen[0].text == "be careful" and seen[0].source == "inline"
    receipt = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))
    assert receipt["em_brief"]["sha256"] == hashlib.sha256(b"be careful").hexdigest()


def test_brief_file_and_context_reach_receipt(repo, capsys, seen):
    (repo / "b.md").write_text("from file", encoding="utf-8")
    (repo / "c.md").write_text("ctx", encoding="utf-8")
    rc, out, _ = _emit(
        repo, capsys, "--ask", "x", "--brief-file", "b.md", "--context", "c.md"
    )
    assert rc == 0
    receipt = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))
    assert receipt["em_brief"]["source"] == "b.md"
    assert receipt["em_brief"]["context"] == ["c.md"]


def test_no_brief_passes_none(repo, capsys, seen):
    rc, _, _ = _emit(repo, capsys, "--ask", "x")
    assert rc == 0 and seen == [None]


def test_brief_and_brief_file_is_usage(repo, capsys):
    rc, _, err = _emit(repo, capsys, "--ask", "x", "--brief", "t", "--brief-file", "f")
    assert rc == cli.EXIT_USAGE and "--brief-file" in err


def test_brief_file_without_ask_is_usage(repo, capsys):
    rc, _, err = _emit(repo, capsys, "--brief-file", "f", "--plan", "p.md")
    assert rc == cli.EXIT_USAGE and "--brief-file requires" in err


def test_missing_context_refuses_naming_path(repo, capsys):
    rc, _, err = _emit(repo, capsys, "--ask", "x", "--brief", "t", "--context", "nope.md")
    assert rc == cli.EXIT_DATA_ERROR and "nope.md" in err


def test_pipeline_brief_refusal_unchanged_off_ask(repo, capsys):
    rc, _, err = _emit(repo, capsys, "--brief", "x", "--plan", "p.md")
    assert rc == cli.EXIT_USAGE and "--brief require --pipeline" in err


def test_context_still_refused_off_ask_and_research(repo, capsys):
    rc, _, err = _emit(repo, capsys, "--context", "c.md", "--plan", "p.md")
    assert rc == cli.EXIT_USAGE and "--context requires --from-sizing or --research" in err


def test_a_missing_brief_file_refuses_before_the_admission_hold(repo, monkeypatch, capsys):
    from coordinator_core.ops.dispatch_emit import admission

    def _no_wait(*a, **k):
        raise AssertionError("admission reached before the argv refusal")

    monkeypatch.setattr(admission, "await_admission", _no_wait)
    assert cli.main(["--ask", "probe", "--brief-file", "absent.md"]) == cli.EXIT_DATA_ERROR
    assert "--brief-file absent.md" in capsys.readouterr().err


def _own_scratch_file(tmp_path_factory, monkeypatch, sid):
    tmp = tmp_path_factory.mktemp("ext") / "tmp"
    f = tmp / "claude" / "proj" / sid / "scratchpad" / "ctx.md"
    f.parent.mkdir(parents=True)
    f.write_text("ctx", encoding="utf-8")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp))
    return f


def test_own_scratchpad_context_reaches_receipt(repo, capsys, seen, tmp_path_factory, monkeypatch):
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "11111111-2222-3333-4444-555555555555")
    rc, out, err = _emit(repo, capsys, "--ask", "x", "--brief", "t", "--context", str(f))
    assert rc == 0, err
    receipt = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))
    assert receipt["em_brief"]["context"] == [f.resolve().as_posix()]
    assert receipt["em_brief"]["caller_session"] == {
        "id": "11111111-2222-3333-4444-555555555555", "provenance": "env:COORDINATOR_SESSION_ID",
    }
    (check,) = receipt["em_brief"]["context_checks"]
    assert check["precheck_exists"] is True and check["bound_to_caller"] is True


def test_empty_session_env_refuses_naming_the_variable(repo, capsys, tmp_path_factory, monkeypatch):
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "11111111-2222-3333-4444-555555555555")
    for name in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    from coordinator_core.ops.dispatch_emit import emission_receipt

    monkeypatch.setattr(emission_receipt, "resolve_session_id", lambda *a, **k: "")
    rc, _, err = _emit(repo, capsys, "--ask", "x", "--brief", "t", "--context", str(f))
    assert rc == cli.EXIT_DATA_ERROR and "session id missing" in err and "COORDINATOR_SESSION_ID" in err


def test_precheck_binds_the_params_carried_session_the_emit_reads(repo, tmp_path_factory, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBriefRefused

    carried = "99999999-0000-0000-0000-000000000000"
    f = _own_scratch_file(tmp_path_factory, monkeypatch, carried)
    (check,) = cli._context_precheck(repo, {"session_id": carried}, brief_file=None, context=[str(f)])
    assert check["bound_to_caller"] is True
    with pytest.raises(EmBriefRefused, match="other-session-scratchpad"):
        cli._context_precheck(repo, {}, brief_file=None, context=[str(f)])


def test_other_session_scratchpad_refuses_at_precheck(repo, capsys, tmp_path_factory, monkeypatch):
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "99999999-0000-0000-0000-000000000000")
    rc, _, err = _emit(repo, capsys, "--ask", "x", "--brief", "t", "--context", str(f))
    assert rc == cli.EXIT_DATA_ERROR and "other-session-scratchpad" in err


def test_recorded_sizing_brief_keeps_caller_session_and_checks(repo, capsys, tmp_path_factory, monkeypatch):
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract

    (repo / ".git").mkdir(exist_ok=True)
    rel = "state/sizings/2026-10-14-intake.yaml"
    doc = contract.intake_record(name="intake", turn={"text": "ship it", "turn": 4}, today="2026-10-14")
    doc["em_analysis"][contract.EM_BRIEF_KEY] = "EM-DIRECTIVE recorded"
    (repo / rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "11111111-2222-3333-4444-555555555555")
    rc, out, err = _emit(repo, capsys, "--ask", "--sizing", rel, "--context", str(f))
    assert rc == 0, err
    fields = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))["em_brief"]
    assert fields["source"] == rel
    assert fields["caller_session"]["id"] == "11111111-2222-3333-4444-555555555555"
    (check,) = fields["context_checks"]
    assert check["precheck_exists"] is True and check["bound_to_caller"] is True
    (pre,) = fields["precheck_context_checks"]
    assert pre["precheck_exists"] is True and pre["bound_to_caller"] is True


def _sizing_with_context_paths(repo, paths):
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract

    (repo / ".git").mkdir(exist_ok=True)
    rel = "state/sizings/2026-10-14-intake.yaml"
    doc = contract.intake_record(name="intake", turn={"text": "ship it", "turn": 4}, today="2026-10-14")
    doc["em_analysis"][contract.EM_BRIEF_KEY] = "EM-DIRECTIVE recorded"
    if paths:
        doc["em_analysis"][contract.EM_CONTEXT_PATHS_KEY] = "\n".join(str(p) for p in paths)
    (repo / rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return rel


def test_sizing_context_paths_forward_precheck_and_bind_session(repo, capsys, tmp_path_factory, monkeypatch):
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "11111111-2222-3333-4444-555555555555")
    rel = _sizing_with_context_paths(repo, [f])
    rc, out, err = _emit(repo, capsys, "--ask", "--sizing", rel)
    assert rc == 0, err
    fields = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))["em_brief"]
    assert fields["caller_session"]["id"] == "11111111-2222-3333-4444-555555555555"
    (check,) = fields["context_checks"]
    assert check["precheck_exists"] is True and check["bound_to_caller"] is True
    (pre,) = fields["precheck_context_checks"]
    assert pre["bound_to_caller"] is True


def test_sizing_brief_without_context_still_records_caller_session(repo, capsys):
    rel = _sizing_with_context_paths(repo, [])
    rc, out, err = _emit(repo, capsys, "--ask", "--sizing", rel)
    assert rc == 0, err
    fields = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))["em_brief"]
    assert fields["caller_session"]["id"] == "11111111-2222-3333-4444-555555555555"
    assert fields["context_checks"] == []


def test_sizing_other_session_scratch_is_refused_not_bound(repo, capsys, tmp_path_factory, monkeypatch):
    f = _own_scratch_file(tmp_path_factory, monkeypatch, "99999999-0000-0000-0000-000000000000")
    rel = _sizing_with_context_paths(repo, [f])
    rc, _, err = _emit(repo, capsys, "--ask", "--sizing", rel)
    assert rc == cli.EXIT_DATA_ERROR and "other-session-scratchpad" in err
