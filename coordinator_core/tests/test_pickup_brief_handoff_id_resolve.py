"""pickup_brief.resolve_artifact resolves a bare handoff_id (hnd-<slug>-<hex>) to its baton."""
from pathlib import Path

import pytest

from coordinator_core import pickup_brief

pytestmark = pytest.mark.complete

_ID = "hnd-agent-klabauter-audit-fixes-and-mac-eng-b78783"


def _baton(root: Path, rel: str, handoff_id: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\nhandoff_id: {handoff_id}\n---\n\nbody\n", encoding="utf-8")
    return p


def test_a_bare_handoff_id_resolves_to_the_live_baton_carrying_it(tmp_path):
    _baton(tmp_path, "state/handoffs/2026-12/2026-12-14-agent-klabauter-audit-fixes-and-mac-engine-handov.md", _ID)
    _baton(tmp_path, "state/handoffs/2026-12/2026-12-14-agent-klabauter-audit-fixes-other.md", "hnd-agent-klabauter-audit-fixes-other-aaaa11")

    result = pickup_brief.resolve_artifact(_ID, tmp_path)

    resolution = result["plan_id_resolution"]
    assert resolution["resolved"].endswith("2026-12-14-agent-klabauter-audit-fixes-and-mac-engine-handov.md")
    assert resolution["via"] == "handoff frontmatter handoff_id"


def test_a_successor_whose_filename_lacks_its_id_slug_still_resolves(tmp_path):
    successor_id = "hnd-agent-klabauter-em-verified-recover-3c79b9"
    _baton(tmp_path, "state/handoffs/2026-12/2026-12-18-agent-klabauter-em-engine-runs-stalled-on-subagen.md", successor_id)

    result = pickup_brief.resolve_artifact(successor_id, tmp_path)

    assert result["plan_id_resolution"]["resolved"].endswith("2026-12-18-agent-klabauter-em-engine-runs-stalled-on-subagen.md")


def test_a_bare_handoff_id_matching_no_baton_is_not_found_after_trying_the_handoff_tier(tmp_path):
    _baton(tmp_path, "state/handoffs/2026-12/2026-12-14-agent-klabauter-audit-fixes-other.md", "hnd-agent-klabauter-audit-fixes-other-aaaa11")

    with pytest.raises(pickup_brief._ArtifactNotFound, match="frontmatter handoff_id"):
        pickup_brief.resolve_artifact(_ID, tmp_path)
