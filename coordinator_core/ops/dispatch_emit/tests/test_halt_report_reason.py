"""A path-only blocker reason in a halt record is resolved to the report's own reason line."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.halt_report_reason import resolve_halt_reasons

REPORT = ".coordinator-local/subagent-share/dispatch-reports/p/C3.md"


def _halted(tmp_path, body):
    f = tmp_path / REPORT
    f.parent.mkdir(parents=True)
    f.write_text(body, encoding="utf-8")
    return {"halted": "dependents_unstarted", "reason": f"dependents unstarted: C4 (held by C3); C3: blocker report {REPORT}"}


def test_path_only_reason_resolves_to_status_and_reason(tmp_path):
    out = resolve_halt_reasons(_halted(tmp_path, "status: PARTIAL\nReason: installed CLI replay not run\n"), [tmp_path])
    assert "C3: PARTIAL: installed CLI replay not run (report " + REPORT + ")" in out["reason"]
    assert "blocker report" not in out["reason"]


def test_unreadable_or_escaping_path_stays_as_written(tmp_path):
    halted = {"reason": "x; C3: blocker report ../../etc/secret.md"}
    assert resolve_halt_reasons(halted, [tmp_path]) == halted
    missing = {"reason": f"x; C3: blocker report {REPORT}"}
    assert resolve_halt_reasons(missing, [tmp_path]) == missing
