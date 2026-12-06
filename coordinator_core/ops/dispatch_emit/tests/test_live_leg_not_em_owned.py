"""A live-measure leg is excluded as `live-measure`, not em-performed, and is not an EM-owned or after-publish row."""

from __future__ import annotations

from types import SimpleNamespace

from coordinator_core.ops.dispatch_emit.requirements_ledger import AfterPublishCommand, owed_rows
from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS, em_owned_rows, read_spine

LIVE_BODY = "Restart the example-retrieval-repo serve on this tree. Then measure recall with `python bin/measure.py --live`."
PLAIN_BODY = "Perform the verification by hand and record it."


def _plan(tmp_path, *rows):
    text = ""
    for rid, body in rows:
        text += (
            f"- id: {rid}\n  title: t\n  change_kind: script-edit\n  surface: a.md\n  writes: [a.md]\n"
            f"  em_run: true\n  disposition: open\n  acceptance: recall >= 0.9\n  body: {body!r}\n"
        )
    path = tmp_path / "p.md"
    path.write_text("---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n" + text + "```\n", encoding="utf-8")
    return path


def _exclusions(tmp_path, *rows):
    out: list = []
    read_spine(_plan(tmp_path, *rows), out)
    return {e["id"]: e for e in out}


def test_live_leg_row_gets_live_measure_reason(tmp_path):
    ex = _exclusions(tmp_path, ("C10", LIVE_BODY))
    assert ex["C10"]["reason"] == "live-measure"


def test_plain_em_run_row_stays_em_performed(tmp_path):
    ex = _exclusions(tmp_path, ("E1", PLAIN_BODY))
    assert ex["E1"]["reason"] == "em-performed"


def test_live_measure_is_not_em_owned(tmp_path):
    ex = _exclusions(tmp_path, ("C10", LIVE_BODY), ("E1", PLAIN_BODY))
    assert "live-measure" not in EM_OWNED_REASONS
    owned = em_owned_rows(list(ex.values()))
    assert len(owned) == 1 and owned[0].startswith("E1 ")


def test_live_measure_row_is_not_an_after_publish_command():
    owed = [
        SimpleNamespace(id="C10", reason="live-measure", detail="d"),
        SimpleNamespace(id="E1", reason="em-performed", detail="d"),
    ]
    out = owed_rows(owed)
    assert "C10" not in out
    assert isinstance(out["E1"], AfterPublishCommand)
