"""drop_research_block: removes a sizing's research block under the lock, schema-validated."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops._research_sizing import ResearchSizingRefused, drop_research_block

_HEAD = (
    "schema: sizing-object\n"
    "intent: an intent\n"
    "estimate:\n"
    "  tshirt: M\n"
    "route: plan\n"
    "detents: []\n"
    "fork: null\n"
    "xl_exit: null\n"
    "status: routed\n"
    "premise:\n"
    "  provenance: read\n"
    "  evidence: looked\n"
)
_RESEARCH = (
    "research:\n"
    "  value_class: decision\n"
    "  appetite: S\n"
    "  sources:\n"
    "  - web\n"
)
_TAIL = "plan: docs/plans/x.md\n"
_OPEN = "requirement_register:\n  rows:\n  - id: R1\n    source_text: Implement the follow-up\n    status: open\n"


@pytest.fixture(autouse=True)
def _repo_marker(tmp_path):
    (tmp_path / ".git").mkdir()


def _sizing(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def test_the_block_is_removed_and_the_prior_bytes_returned(tmp_path):
    before = _HEAD + _RESEARCH + _TAIL
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    got = drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert got == before.encode("utf-8")
    after = p.read_text(encoding="utf-8")
    assert after == _HEAD + _TAIL
    doc = yaml.safe_load(after)
    assert "research" not in doc
    assert doc == {k: v for k, v in yaml.safe_load(before).items() if k != "research"}


def test_an_absent_block_returns_none_and_writes_nothing(tmp_path):
    p = _sizing(tmp_path, "state/sizings/a.yaml", _HEAD + _TAIL)
    mtime = p.stat().st_mtime_ns
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") is None
    assert p.read_bytes() == (_HEAD + _TAIL).encode("utf-8")
    assert p.stat().st_mtime_ns == mtime


def test_an_explicit_nonresearch_route_is_unchanged_even_with_open_rows(tmp_path):
    before = _HEAD.replace("route: plan", "route: shape") + _RESEARCH + _OPEN
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert yaml.safe_load(p.read_text())["route"] == "shape"


@pytest.mark.parametrize("size, route", [("XS", "dispatch"), ("S", "spec-dispatch"),
                                         ("M", "plan"), ("L", "plan"),
                                         ("XL", "pm-decision"), ("XXL", "goal-setting")])
def test_open_research_sizing_restores_the_size_route(tmp_path, size, route):
    before = (_HEAD.replace("tshirt: M", f"tshirt: {size}")
              .replace("route: plan", "route: research  # keep comment") + _RESEARCH + _OPEN)
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") == before.encode()
    assert f"route: {route}  # keep comment" in p.read_text()
    assert "research" not in yaml.safe_load(p.read_text())
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") is None


def test_recorded_build_route_and_approval_are_preserved(tmp_path):
    before = (_HEAD.replace("tshirt: M", "tshirt: L").replace("route: plan", "route: research")
              + _RESEARCH + _OPEN + "exit_criterion:\n  statement: build done\n  accepted:\n"
              "    source: engine-size-rule\n    rule: reviewed\n    tshirt: L\n"
              "    route: spec-dispatch\n    on: '2026-12-23'\n    mode: ceo\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    doc = yaml.safe_load(p.read_text())
    assert doc["route"] == "spec-dispatch"
    assert doc["exit_criterion"] == yaml.safe_load(before)["exit_criterion"]


@pytest.mark.parametrize("size, recorded, expected", [
    ("S", "plan", "spec-dispatch"),
    ("XXL", "spec-dispatch", "goal-setting"),
])
def test_incompatible_recorded_route_does_not_override_the_size(tmp_path, size, recorded, expected):
    before = (_HEAD.replace("tshirt: M", f"tshirt: {size}").replace("route: plan", "route: research")
              + _RESEARCH + _OPEN + "exit_criterion:\n  statement: build done\n  accepted:\n"
              "    source: engine-size-rule\n    rule: reviewed\n"
              f"    tshirt: {size}\n    route: {recorded}\n    on: '2026-12-23'\n    mode: ceo\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    doc = yaml.safe_load(p.read_text())
    assert doc["route"] == expected
    assert doc["exit_criterion"] == yaml.safe_load(before)["exit_criterion"]


@pytest.mark.parametrize("intent, tail", [("Research the topic", ""),
    ("implement the follow-up", _OPEN.replace("open", "met\n    wired: true")),
    ("Research only, no builds", _OPEN),
    ("Research only", _OPEN),
    ("Research the topic", _OPEN.replace("Implement the follow-up", "Research the topic"))])
def test_research_only_or_settled_sizing_keeps_its_route(tmp_path, intent, tail):
    before = (_HEAD.replace("route: plan", "route: research")
              .replace("an intent", intent) + _RESEARCH + tail)
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert yaml.safe_load(p.read_text())["route"] == "research"


def test_settled_build_row_does_not_authorize_an_open_research_row(tmp_path):
    before = (_HEAD.replace("route: plan", "route: research")
              .replace("an intent", "Research the topic") + _RESEARCH
              + _OPEN.replace("status: open", "status: met\n    wired: true")
              + "  - id: R2\n    source_text: Research the topic\n    status: open\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert yaml.safe_load(p.read_text())["route"] == "research"


@pytest.mark.parametrize("writes, expected", [
    (["<footprint authored at run time>"], "research"),
    (["src/build.py"], "plan"),
])
def test_only_concrete_writes_authorize_build_without_build_text(tmp_path, writes, expected):
    before = (_HEAD.replace("route: plan", "route: research")
              .replace("an intent", "Research the topic") + _RESEARCH
              + _OPEN.replace("Implement the follow-up", "Research the topic")
              + yaml.safe_dump({"writes": writes}))
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert yaml.safe_load(p.read_text())["route"] == expected


@pytest.mark.parametrize("size, exit_choice, expected", [
    ("XXL", "roadmap", "roadmap"), ("XXL", "null", "goal-setting"),
    ("XL", "shape", "pm-decision"), ("XL", "null", "pm-decision"),
])
def test_recorded_large_size_exit_and_hold_are_respected(tmp_path, size, exit_choice, expected):
    from coordinator_core.ops.dispatch_emit.sizing_fire import effective_route

    before = (_HEAD.replace("tshirt: M", f"tshirt: {size}").replace("route: plan", "route: research")
              .replace("xl_exit: null", f"xl_exit: {exit_choice}") + _RESEARCH + _OPEN)
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    doc = yaml.safe_load(p.read_text())
    assert effective_route(doc) == expected
    assert doc["xl_exit"] == yaml.safe_load(before)["xl_exit"]


@pytest.mark.parametrize("intent, exit_choice, expected", [
    ("Coordinate the follow-up programme", "roadmap", "goal-setting"),
    ("Coordinate the follow-up programme", "null", "goal-setting"),
    ("Research only, no builds", "roadmap", "research"),
])
def test_programme_route_authority_without_build_keywords(tmp_path, intent, exit_choice, expected):
    before = (_HEAD.replace("tshirt: M", "tshirt: XXL").replace("route: plan", "route: research")
              .replace("an intent", intent).replace("detents: []", "detents: [goal_setting_pm_gated]")
              .replace("xl_exit: null", f"xl_exit: {exit_choice}") + _RESEARCH
              + _OPEN.replace("Implement the follow-up", "Coordinate the follow-up programme")
              + "exit_criterion:\n  statement: Every loss has a landed fix or a recorded ruling.\n  accepted: null\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    doc = yaml.safe_load(p.read_text())
    assert doc["route"] == expected
    assert doc["exit_criterion"] == yaml.safe_load(before)["exit_criterion"]
    assert doc["xl_exit"] == yaml.safe_load(before)["xl_exit"]


def test_goal_setting_detent_alone_does_not_authorize_a_research_only_sizing(tmp_path):
    before = (_HEAD.replace("tshirt: M", "tshirt: XXL").replace("route: plan", "route: research")
              .replace("an intent", "Research the topic").replace("detents: []", "detents: [goal_setting_pm_gated]")
              + _RESEARCH + _OPEN.replace("Implement the follow-up", "Research the topic")
              + "exit_criterion:\n  statement: Evidence for the research question.\n  accepted: null\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert yaml.safe_load(p.read_text())["route"] == "research"


def test_archived_open_research_route_with_crlf(tmp_path):
    before = (_HEAD.replace("route: plan", "route: 'research'") + _RESEARCH + _OPEN).replace("\n", "\r\n")
    p = _sizing(tmp_path, "archive/sizings/2026/a.yaml", before)
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") == before.encode()
    assert b"route: plan\r\n" in p.read_bytes()
    assert b"\n" not in p.read_bytes().replace(b"\r\n", b"")


def test_an_archived_sizing_resolves(tmp_path):
    p = _sizing(tmp_path, "archive/sizings/2026/a.yaml", _HEAD + _RESEARCH + _TAIL)
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") is not None
    assert "research" not in yaml.safe_load(p.read_text(encoding="utf-8"))


def test_a_path_outside_the_sizings_home_is_refused(tmp_path):
    p = _sizing(tmp_path, "docs/x.yaml", _HEAD + _RESEARCH)
    with pytest.raises(ResearchSizingRefused):
        drop_research_block(tmp_path, "docs/x.yaml")
    with pytest.raises(ResearchSizingRefused):
        drop_research_block(tmp_path, "state/sizings/../../docs/x.yaml")
    assert p.read_bytes() == (_HEAD + _RESEARCH).encode("utf-8")


def test_a_missing_sizing_is_refused(tmp_path):
    with pytest.raises(ResearchSizingRefused):
        drop_research_block(tmp_path, "state/sizings/nope.yaml")


def test_crlf_is_preserved(tmp_path):
    before = (_HEAD + _RESEARCH + _TAIL).replace("\n", "\r\n")
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") == before.encode("utf-8")
    assert p.read_bytes() == (_HEAD + _TAIL).replace("\n", "\r\n").encode("utf-8")


def test_a_legacy_invalid_sizing_still_drops(tmp_path):
    p = _sizing(tmp_path, "state/sizings/a.yaml", "size: S\n" + _RESEARCH)
    assert drop_research_block(tmp_path, "state/sizings/a.yaml") is not None
    assert p.read_text(encoding="utf-8") == "size: S\n"


def test_a_flat_cite_of_a_sharded_sizing_drops_the_block(tmp_path):
    p = _sizing(tmp_path, "state/sizings/2026-11/2026-11-03-a.yaml", "size: S\n" + _RESEARCH)
    assert drop_research_block(tmp_path, "state/sizings/2026-11-03-a.yaml") is not None
    assert p.read_text(encoding="utf-8") == "size: S\n"


def test_a_removal_that_introduces_a_schema_error_is_refused(tmp_path, monkeypatch):
    import coordinator_core.ops._research_sizing as mod

    calls = iter([{("research", "boom")}, set()])
    monkeypatch.setattr(mod, "_error_keys", lambda _t: next(calls))
    before = _HEAD + _RESEARCH + _TAIL
    p = _sizing(tmp_path, "state/sizings/a.yaml", before)
    with pytest.raises(ResearchSizingRefused, match="boom"):
        drop_research_block(tmp_path, "state/sizings/a.yaml")
    assert p.read_bytes() == before.encode("utf-8")
