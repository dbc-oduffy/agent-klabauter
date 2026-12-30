"""A commit_v2 timeout prints its Attempt-Id and a fail-closed terminal outcome."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import re
import sys
import types

import pytest
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

pytestmark = pytest.mark.complete

_BIN_DIR = pathlib.Path(__file__).resolve().parent.parent
_KEY = "132512-0-414174515000000"
_POLL = f"""python3 -m coordinator_core.invoke warm.request_status '{{"key": "{_KEY}", "expect_engine": {{"pid": 76680}}}}' --bare"""
_WARM_TIMEOUT = RuntimeError(
    "cc_invoke: warm dispatch indeterminate (op=ceremony.commit_v2): no reply. Reconcile: " + _POLL
)
_COLD_TIMEOUT = RuntimeError(
    "cc_invoke: engine timeout after 36s (op=ceremony.commit_v2) -- no answer arrived"
)
_RETRY_CMD = "coordinator-invoke ceremony.commit_v2 '{\"paths\": [\"touched.py\"]}'"


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "coordinator_safe_commit_timeout", str(_BIN_DIR / "coordinator-safe-commit.py")
    )
    spec = importlib.util.spec_from_loader("coordinator_safe_commit_timeout", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


def _drive(monkeypatch, tmp_path, capsys, commit_error, poll_answer):
    """Run do_pathspec to a commit_v2 timeout; returns (exit code or None, stderr, calls)."""
    init_repo_from_template(tmp_path)
    (tmp_path / "touched.py").write_text("x = 1\n", encoding="utf-8")
    mod = _load_cli_module()
    args = mod.parse_args(["fix it", "--", "touched.py"])
    monkeypatch.chdir(tmp_path)
    calls = []

    def _fake_cc_invoke(op, params, worktree_root):
        calls.append((op, params))
        if op == "ceremony.commit_v2":
            raise commit_error
        if isinstance(poll_answer, Exception):
            raise poll_answer
        return poll_answer

    fake = types.ModuleType("cc_invoke")
    fake.cc_invoke = _fake_cc_invoke
    fake.is_timeout_error = lambda exc: str(exc).startswith("cc_invoke: engine timeout after")
    fake.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "cc_invoke", fake)
    monkeypatch.setattr(mod, "_bootstrap_engine", lambda: None)
    mod.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setattr(mod, "_refuse_contested_pathspec", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_warn_undeclared_untracked_siblings", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_resolve_pre_sha_for_reconcile", lambda root: None)
    monkeypatch.setattr(mod, "_print_committed_state", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_RECONCILE_SETTLE_SECS", 0.0)
    monkeypatch.setattr(mod.time, "sleep", lambda *_a: None)
    code = None
    try:
        mod.do_pathspec(args)
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr().err, calls


def _assert_attempt_id_first(err: str) -> str:
    match = re.search(r"^Attempt-Id: ([0-9a-f]{32})$", err, re.MULTILINE)
    assert match, err
    assert err.index(match.group(0)) < err.index("ceremony.commit_v2:"), err
    return match.group(1)


def test_warm_committed_verdict_exits_zero_with_sha(monkeypatch, tmp_path, capsys):
    sha = "a1b2c3d4" * 5
    answer = {"state": "finished", "outcome": "result", "land_record": {"verdict": "committed", "sha": sha}}
    code, err, calls = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    _assert_attempt_id_first(err)
    assert code == 0
    assert f"committed sha={sha}" in err
    poll = [c for c in calls if c[0] == "warm.request_status"]
    assert poll == [("warm.request_status", {"key": _KEY, "expect_engine": {"pid": 76680}})]
    assert [c[0] for c in calls].count("ceremony.commit_v2") == 1, "no second mutation"


def test_committed_without_a_full_sha_fails_closed(monkeypatch, tmp_path, capsys):
    answer = {"state": "finished", "land_record": {"verdict": "committed", "sha": "abc"}}
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    assert code == 1
    assert "inconclusive settles_on=" in err
    assert "committed sha=" not in err


def test_visible_trailer_with_an_active_writer_is_not_a_landing(monkeypatch, tmp_path, capsys):
    """The local trailer search finds a sha while the resident says the writer is still active:
    the resident's envelope governs, and the trailer is readback only."""
    import coordinator_core.ops.ceremony.commit_reconcile as reconcile

    found = reconcile.ReconcileProbe(sha="f" * 40)
    monkeypatch.setattr(reconcile, "_reconcile_landed_despite_failure", lambda *a, **k: found)
    answer = {
        "state": "executing",
        "land_record": {
            "verdict": "inconclusive",
            "retry": {"eligible": False, "settles_on": ["worker_end", "attributable_commit"]},
        },
    }
    code, err, calls = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    assert code == 1
    assert "inconclusive settles_on=worker_end,attributable_commit" in err
    assert "committed sha=" not in err and "retry=" not in err
    assert [c[0] for c in calls].count("ceremony.commit_v2") == 1


def test_visible_trailer_after_a_failed_poll_is_readback_only(monkeypatch, tmp_path, capsys):
    import coordinator_core.ops.ceremony.commit_reconcile as reconcile

    found = reconcile.ReconcileProbe(sha="e" * 40)
    monkeypatch.setattr(reconcile, "_reconcile_landed_despite_failure", lambda *a, **k: found)
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, RuntimeError("no engine"))
    assert code == 1
    assert ("e" * 40) in err and "readback evidence only" in err
    assert "inconclusive settles_on=worker_end,attributable_commit" in err
    assert "committed sha=" not in err


def test_cold_visible_trailer_is_inconclusive(monkeypatch, tmp_path, capsys):
    import coordinator_core.ops.ceremony.commit_reconcile as reconcile

    found = reconcile.ReconcileProbe(sha="d" * 40)
    monkeypatch.setattr(reconcile, "_reconcile_landed_despite_failure", lambda *a, **k: found)
    code, err, calls = _drive(monkeypatch, tmp_path, capsys, _COLD_TIMEOUT, {})
    assert code == 1
    assert ("d" * 40) in err and "inconclusive settles_on=" in err
    assert [c[0] for c in calls] == ["ceremony.commit_v2"]


def test_warm_not_committed_prints_the_retry_command(monkeypatch, tmp_path, capsys):
    answer = {
        "state": "finished",
        "land_record": {
            "verdict": "not_committed",
            "retry": {"eligible": True, "command": _RETRY_CMD, "gate": "worker ended"},
        },
    }
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    _assert_attempt_id_first(err)
    assert code == 1
    assert f"not_committed retry={_RETRY_CMD}" in err
    assert "retry is safe" not in err


def test_warm_inconclusive_offers_no_retry(monkeypatch, tmp_path, capsys):
    answer = {
        "state": "executing",
        "land_record": {
            "verdict": "inconclusive",
            "retry": {"eligible": False, "settles_on": ["worker_end", "attributable_commit"]},
            "settles_on": ["worker_end", "attributable_commit"],
        },
    }
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    _assert_attempt_id_first(err)
    assert code == 1
    assert "inconclusive settles_on=worker_end,attributable_commit" in err
    assert "retry is safe" not in err and "retry=" not in err


def test_not_committed_with_an_ineligible_gate_fails_closed(monkeypatch, tmp_path, capsys):
    answer = {
        "state": "finished",
        "land_record": {"verdict": "not_committed", "retry": {"eligible": False}},
    }
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, answer)
    assert code == 1
    assert "inconclusive settles_on=" in err
    assert "retry=" not in err


def test_unanswerable_poll_is_inconclusive(monkeypatch, tmp_path, capsys):
    code, err, _ = _drive(monkeypatch, tmp_path, capsys, _WARM_TIMEOUT, RuntimeError("no engine"))
    _assert_attempt_id_first(err)
    assert code == 1
    assert "inconclusive settles_on=worker_end,attributable_commit" in err
    assert "retry is safe" not in err


def test_cold_timeout_names_no_key_and_is_inconclusive(monkeypatch, tmp_path, capsys):
    code, err, calls = _drive(monkeypatch, tmp_path, capsys, _COLD_TIMEOUT, {})
    attempt_id = _assert_attempt_id_first(err)
    assert code == 1
    assert [c[0] for c in calls] == ["ceremony.commit_v2"], "no key, so no poll"
    assert "inconclusive settles_on=worker_end,attributable_commit" in err
    assert f"git log --grep={attempt_id}" in err
    assert "retry is safe" not in err and "retry=" not in err


def test_poll_regex_parses_the_command_the_warm_client_emits():
    from coordinator_core.warm import client

    command = client._poll_command_for(_KEY, {"pid": 76680})
    mod = _load_cli_module()
    err = RuntimeError(f"cc_invoke: warm dispatch indeterminate (op=ceremony.commit_v2): no reply. Reconcile: {command}")
    assert mod._poll_params_from_error(err) == {"key": _KEY, "expect_engine": {"pid": 76680}}
    assert mod._poll_params_from_error(_COLD_TIMEOUT) is None
