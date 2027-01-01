from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "handoff-housekeeping.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("handoff_housekeeping_close_exit", str(_SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _stub(mod, monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "_ensure_agent_klabauter_on_path", lambda: str(tmp_path))
    monkeypatch.setattr(mod, "_stamp_archive_sweeps_liveness", lambda _root: None)
    import coordinator_core.lifecycle as lifecycle
    import coordinator_core.ops.fleet._common as fleet_common
    import coordinator_core.ops.fleet.memo_heal as memo_heal

    monkeypatch.setattr(lifecycle, "git_common_dir", lambda _p: tmp_path / ".git")
    monkeypatch.setattr(fleet_common, "main_worktree_root", lambda _c: tmp_path)
    monkeypatch.setattr(memo_heal, "_memo_heal_inbox", lambda *_a, **_k: {"exit_code": 0, "acted": []})


def test_a_failed_close_pass_exits_nonzero_and_still_reports_the_sweep(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle

    monkeypatch.setattr(
        cycle, "_handler",
        lambda _p, _c: {"exit_code": 0, "archived": ["a", "b"], "closed": 1,
                        "close_error": "ValueError: boom"},
    )

    assert mod.main(["--cap", "5"]) == 1
    captured = capsys.readouterr()
    assert "closed 1, archived 2" in captured.out
    assert "close pass failed: ValueError: boom" in captured.err


def test_a_clean_close_pass_still_exits_zero(tmp_path, monkeypatch):
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle

    monkeypatch.setattr(
        cycle, "_handler",
        lambda _p, _c: {"exit_code": 0, "archived": [], "closed": 0, "close_error": None},
    )

    assert mod.main(["--cap", "5"]) == 0


def test_a_failed_archive_reports_the_refused_record_and_reason(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle

    monkeypatch.setattr(
        cycle, "_handler",
        lambda _p, _c: {"exit_code": 0, "failed": [
            {"id": "state/handoffs/pending.md", "reason": "untracked-at-head: source is uncommitted"},
        ]},
    )

    assert mod.main(["--cap", "5"]) == 1
    err = capsys.readouterr().err
    assert "1 move(s) failed" in err
    assert "state/handoffs/pending.md: untracked-at-head: source is uncommitted" in err


def test_dry_run_lists_the_would_release_set(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle
    import coordinator_core.ops.fleet.archive_terminal_handoffs as ath

    monkeypatch.setattr(ath, "plan_sweep", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(
        cycle, "plan_gate_releases",
        lambda _w, _c: {"would_release": ["state/handoffs/x.md"], "dead_blockers": [],
                        "unresolvable_blockers": [{"id": "y"}]},
    )

    assert mod.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would release 1 gated handoff(s)" in out
    assert "state/handoffs/x.md" in out
    assert "1 name a blocker that resolves to no handoff" in out


def test_a_held_gate_is_named_and_old_files_left_is_explained(tmp_path, monkeypatch, capsys):
    """Real cycle over a real record: a shipped blocker, a `gate_notes` hold, `native.tidy` unset."""
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle
    import coordinator_core.ops.fleet.archive_terminal_handoffs as ath

    live = tmp_path / "state" / "handoffs"
    live.mkdir(parents=True)
    (live / "blocker.md").write_text("---\nstub_id: b-1\ndeployment_state: shipped\n---\n", encoding="utf-8")
    (live / "held.md").write_text(
        "---\nstub_id: h-1\ndeployment_state: awaiting_gate\nblocked_by: [b-1]\ngate_notes: ask first\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ath, "plan_sweep", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(cycle.machine_resolver, "registry_get_strict", lambda _key: None)

    assert mod.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would release 0 gated handoff(s)" in out
    assert "gate held: state/handoffs/held.md (by gate_notes)" in out

    real = cycle.plan_gate_releases(tmp_path, tmp_path / ".git")
    monkeypatch.setattr(
        cycle, "_handler",
        lambda _p, _c: {"exit_code": 0, "gates_held": real["gates_held"], "not_swept": [cycle._why_old_files_stay()]},
    )
    assert mod.main(["--cap", "5"]) == 0
    out = capsys.readouterr().out
    assert "gate held: state/handoffs/held.md (by gate_notes)" in out
    assert "old files were left: native.tidy is not yes" in out


def test_dry_run_with_no_close_skips_the_release_plan(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _stub(mod, monkeypatch, tmp_path)
    import coordinator_core.housekeeping.cycle as cycle
    import coordinator_core.ops.fleet.archive_terminal_handoffs as ath

    monkeypatch.setattr(ath, "plan_sweep", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(cycle, "plan_gate_releases", lambda *_a: pytest.fail("planned"))

    assert mod.main(["--dry-run", "--no-close"]) == 0
    assert "would release" not in capsys.readouterr().out
