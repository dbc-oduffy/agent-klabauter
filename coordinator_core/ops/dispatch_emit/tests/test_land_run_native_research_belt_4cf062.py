import pytest

from coordinator_core.ops.dispatch_emit import own_edit_journal, research_belts
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import (
    RECORD_DIR_ROOT, RUN, _MINTING_REVIEW, _call, _git, _write, repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_emit_research_belts import _plugin

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_landing_judges_the_report_in_process_and_can_retry(repo, tmp_path, monkeypatch):
    plugin = _plugin(
        tmp_path, "aligner", floor="S", triggers=[{"kind": "path-segment", "value": "a.py"}],
    )
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [plugin])
    head = _git(repo, "rev-parse", "HEAD")

    denied = _call(repo, inline_review=_MINTING_REVIEW)
    assert denied["committed"] is False, denied
    assert denied["research_belt"]["cause"] == "output_malformed", denied
    assert _git(repo, "rev-parse", "HEAD") == head

    _write(repo, f"{RECORD_DIR_ROOT}/{RUN}/end-of-run/aligner.md", "- MISS: a missing citation\n")
    # The report creates state/warp/<run>, which becomes the record dir and hides the scratch journal.
    own_edit_journal.append(repo / RECORD_DIR_ROOT / RUN, "a.py", "write", "", "a\n")
    landed = _call(repo, inline_review=_MINTING_REVIEW)
    assert landed["committed"] is True, landed
    assert landed["research_belt"]["findings"] == [{
        "plugin": "aligner", "kind": "MISS", "text": "- MISS: a missing citation",
        "class": "diff", "halting": False,
    }]
