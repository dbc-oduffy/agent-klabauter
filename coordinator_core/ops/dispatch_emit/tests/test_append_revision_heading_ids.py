"""append_revision stamps every heading with its stable revision id, a verbatim and its note included."""

from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import pipeline_run

_HEADING = re.compile(r"(?m)^## (revision-\d+): \S+ from em \((verbatim|note)\)$")


def test_a_verbatim_and_its_note_get_distinct_ids(tmp_path):
    run = "pipeline-research-x"
    pipeline_run.append_revision(tmp_path, run, "first", "em", "note")
    pipeline_run.append_revision(tmp_path, run, "second", "em", "verbatim")
    path = pipeline_run.append_revision(tmp_path, run, "second gloss", "em", "note")
    found = _HEADING.findall(path.read_text(encoding="utf-8"))
    assert found == [("revision-1", "note"), ("revision-2", "verbatim"), ("revision-3", "note")]
    assert len(pipeline_run.REVISION_HEADING_RE.findall(path.read_text(encoding="utf-8"))) == 3


def test_ids_continue_after_a_headed_legacy_block(tmp_path):
    run = "pipeline-research-y"
    legacy = tmp_path / pipeline_run.revisions_rel(run)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("## 2026-12-01T10:00:00Z from em (verbatim)\n\nold\n\n", encoding="utf-8")
    pipeline_run.append_revision(tmp_path, run, "new", "em", "note")
    assert "## revision-2: " in legacy.read_text(encoding="utf-8")
