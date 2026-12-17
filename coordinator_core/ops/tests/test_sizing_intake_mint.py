"""sizing.intake_mint: newest-turn seed, optional em_brief, mint-twice guard, schema validity.

Run: python -m pytest coordinator_core/ops/tests/test_sizing_intake_mint.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.frontmatter.schema_validate import validate_frontmatter
from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.ops import sizing_intake as mod
from coordinator_core.session_baton import store

SID = "sid-intake"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    sdir = tmp_path / "hub" / SID
    sdir.mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    return tmp_path


def _turns(*prompts: str) -> None:
    for p in prompts:
        assert PT.append_turn(p, session_id=SID)["ok"]


def _mint(repo: Path, **params) -> dict:
    return mod._handler({"name": "Do The Thing", "session_id": SID, **params}, repo_root=repo)


def _doc(repo: Path, out: dict) -> dict:
    return yaml.safe_load((repo / out["sizing_path"]).read_text(encoding="utf-8"))


def test_seeds_only_the_newest_turn(repo):
    _turns("first ask", "second ask", "third and newest ask")
    out = _mint(repo)
    assert out["exit_code"] == 0 and out["turn"] == 2
    doc = _doc(repo, out)
    assert [v["text"] for v in doc["pm_verbatims"]] == ["third and newest ask"]
    assert doc["intent"] == "third and newest ask"
    assert out["sizing_path"].endswith("-do-the-thing.yaml")
    assert out["submit"] == (
        'Workflow({name: "coordinator:engine-ask", args: {sizing: "' + out["sizing_path"] + '"}})'
    )


def test_default_mint_lands_in_the_month_shard(repo):
    from datetime import date
    _turns("an ask")
    out = _mint(repo)
    month = date.today().strftime("%Y-%m")
    assert out["sizing_path"].startswith(f"state/sizings/{month}/")
    assert not list((repo / "state" / "sizings").glob("*.yaml"))


def test_output_is_schema_valid(repo):
    _turns("ship it now please")
    out = _mint(repo, em_brief="keep it small")
    assert validate_frontmatter(_doc(repo, out), mod._SIZING_SCHEMA_PATH) == []


@pytest.mark.parametrize("brief,expect", [(None, None), ("", None), ("   ", None),
                                          ("  go wide  ", "go wide")])
def test_em_brief_is_optional_and_never_blocks(repo, brief, expect):
    _turns("an ask")
    params = {} if brief is None else {"em_brief": brief}
    out = _mint(repo, **params)
    assert out["exit_code"] == 0
    assert _doc(repo, out)["em_analysis"].get("em_brief") == expect


def test_no_recorded_turn_mints_relayed(repo):
    out = _mint(repo, source="relayed", sender="peer-x", relayed_text="please do X")
    assert out["exit_code"] == 0 and out["turn"] is None and out["provenance"] == "relayed"
    doc = _doc(repo, out)
    assert "pm_verbatims" not in doc
    assert doc["em_analysis"]["provenance"] == "relayed"
    assert doc["em_analysis"]["relayed_text"] == "please do X"
    assert doc["em_analysis"]["relayed_sender"] == "peer-x"
    assert doc["intent"] == "please do X"
    assert validate_frontmatter(doc, mod._SIZING_SCHEMA_PATH) == []


@pytest.mark.parametrize("text,expect", [
    ('the ask said "sources repo+web".', ["repo", "web"]),
    ("sources: web, repo and structured please", ["web", "repo", "structured"]),
    ("Sources repo", ["repo"]),
    ("sources repo+repo", ["repo"]),
    ("look at the repo and the web", []),
    ("", []),
])
def test_named_sources(text, expect):
    assert mod.named_sources(text) == expect


def test_ask_naming_repo_and_web_mints_both_sources(repo):
    out = _mint(repo, source="relayed", relayed_text='run with "sources repo+web" please')
    doc = _doc(repo, out)
    assert doc["research"]["sources"] == ["repo", "web"]
    assert validate_frontmatter(doc, mod._SIZING_SCHEMA_PATH) == []


def test_ask_naming_only_repo_keeps_a_repo_only_source_list(repo):
    _turns("use sources repo for this")
    assert _doc(repo, _mint(repo))["research"]["sources"] == ["repo"]


def test_ask_naming_no_source_mints_no_research_block(repo):
    _turns("an ask about the repo and the web")
    assert "research" not in _doc(repo, _mint(repo))


@pytest.mark.parametrize("text,expect", [
    ("please write DELIVERY.md when done", ["DELIVERY.md"]),
    ("Update `docs/CHANGELOG.md` and README.md, then write reports/out.md.", ["docs/CHANGELOG.md", "README.md", "reports/out.md"]),
    ("write DELIVERY.md and write DELIVERY.md", ["DELIVERY.md"]),
    ("read DELIVERY.md and fix the bug", []),
    ("write the code in /etc/notes.md", []),
    ("write ../escape.md", []),
    ("write https://example.com/a.md", []),
    ("do not write DELIVERY.md", []),
    ("don't update README.md", []),
    ("never produce DELIVERY.md. Then write NOTES.md", ["NOTES.md"]),
    ("", []),
])
def test_named_deliverables(text, expect):
    assert mod.named_deliverables(text) == expect


def test_ask_naming_a_deliverable_mints_it_into_writes_and_the_lane_declares_it(repo):
    from coordinator_core.ops.dispatch_emit.ask_stage import doc_writes
    out = _mint(repo, source="relayed", relayed_text="fix the ledger fsync and write DELIVERY.md")
    doc = _doc(repo, out)
    assert doc["writes"] == ["DELIVERY.md"]
    assert validate_frontmatter(doc, mod._SIZING_SCHEMA_PATH) == []
    assert doc_writes("r1", doc) == ("docs/delivery/r1.md", "DELIVERY.md")


def test_ask_naming_no_deliverable_mints_no_writes(repo):
    _turns("fix the ledger fsync")
    assert "writes" not in _doc(repo, _mint(repo))


def test_turnless_ask_without_source_is_relayed(repo):
    out = _mint(repo)
    assert out["exit_code"] == 0 and out["provenance"] == "relayed"
    assert _doc(repo, out)["em_analysis"]["relayed_sender"] == "unknown"


def test_relayed_source_ignores_a_recorded_turn_and_leaves_the_mark(repo):
    _turns("pm words")
    out = _mint(repo, source="relayed", sender="peer", relayed_text="peer ask")
    assert out["exit_code"] == 0 and out["turn"] is None
    assert "pm_verbatims" not in _doc(repo, out)
    pm = _mint(repo, name="pm one", source="pm")
    assert pm["exit_code"] == 0 and pm["turn"] == 0 and pm["provenance"] == "pm-verbatim"
    assert [v["text"] for v in _doc(repo, pm)["pm_verbatims"]] == ["pm words"]


def test_refuses_an_existing_path(repo, monkeypatch):
    _turns("an ask")
    from datetime import date
    target = repo / "state" / "sizings" / date.today().strftime("%Y-%m") / f"{date.today().isoformat()}-do-the-thing.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("schema: sizing-object\n", encoding="utf-8")
    out = _mint(repo)
    assert out["exit_code"] == 1 and "already exists" in out["error"]
    assert target.read_text(encoding="utf-8") == "schema: sizing-object\n"


def test_second_mint_of_the_same_turn_refuses(repo):
    _turns("an ask")
    assert _mint(repo)["exit_code"] == 0
    again = _mint(repo, name="other name")
    assert again["exit_code"] == 1 and "turn 0 is already sized" in again["error"]
    assert not list((repo / "state" / "sizings").glob("**/*other-name*"))


def test_a_newer_turn_mints_after_the_mark(repo):
    _turns("an ask")
    assert _mint(repo)["exit_code"] == 0
    _turns("a later ask")
    out = _mint(repo, name="later")
    assert out["exit_code"] == 0 and out["turn"] == 1


def _status(repo: Path, out: dict) -> str:
    return _doc(repo, out)["status"]


def test_a_newer_mint_supersedes_the_sessions_untouched_draft(repo):
    _turns("an ask")
    first = _mint(repo)
    _turns("a later ask")
    second = _mint(repo, name="later")
    assert second["exit_code"] == 0 and second["superseded"] == [first["sizing_path"]]
    doc = _doc(repo, first)
    assert doc["status"] == "superseded" and second["sizing_path"] in doc["superseded_note"]
    assert _status(repo, second) == "draft"


def test_a_draft_with_later_activity_survives_a_newer_mint(repo):
    _turns("an ask")
    first = _mint(repo)
    path = repo / first["sizing_path"]
    path.write_text(path.read_text(encoding="utf-8").replace("status: draft", "status: routed"), encoding="utf-8")
    _turns("a later ask")
    second = _mint(repo, name="later")
    assert "superseded" not in second
    assert _status(repo, first) == "routed"


def test_another_sessions_draft_is_never_touched(repo, monkeypatch):
    (repo / "hub" / "sid-other").mkdir()
    _turns("an ask")
    other = mod._handler(
        {"name": "other", "session_id": "sid-other", "source": "relayed", "relayed_text": "x"}, repo_root=repo
    )
    _mint(repo)
    assert _status(repo, other) == "draft"


def test_a_supersede_failure_warns_and_the_mint_still_lands(repo, monkeypatch):
    _turns("an ask")
    first = _mint(repo)

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr("coordinator_core.ops.sizing_supersede.retire_sizing", boom)
    _turns("a later ask")
    second = _mint(repo, name="later")
    assert second["exit_code"] == 0 and second["applied"] is True
    assert "disk gone" in second["warnings"][0]
    assert _status(repo, first) == "draft"


def test_missing_name_refuses(repo):
    _turns("an ask")
    out = mod._handler({"name": "  ", "session_id": SID}, repo_root=repo)
    assert out["exit_code"] == 1 and "name" in out["error"]
