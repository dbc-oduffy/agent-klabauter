"""The belt gate re-keys found material from a sizing the run or its lineage held to the run's current sizing."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

RUN = "warp-2026-12-20-probe-20261220T010000-aaaaaa"
PRIOR = "warp-2026-12-19-probe-20261219T010000-bbbbbb"
OLD = "state/sizings/2026-12/2026-12-19-old-a3af93.yaml"
NEW = "state/sizings/2026-12/2026-12-20-new-a3af93.yaml"
FOREIGN = "state/sizings/2026-12/2026-12-18-foreign-ffffff.yaml"
AGENT = "game-dev:ue-corpus-checker"
FINDING = {"topic": "t", "tool": "x", "query": "q", "cite": "c", "summary": "s"}


def _found(sizing: str) -> dict:
    return {
        "schema": "research-found-material", "schema_version": 1, "producer": AGENT, "sizing": sizing,
        "findings": [FINDING], "thin_corpus": [],
    }


def _sizing_file(root: Path, rel: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"estimate": {"tshirt": "M"}}), encoding="utf-8")


def _put(root: Path, run: str, doc: dict) -> Path:
    path = root / "state" / "warp" / run / "pre-planning" / "game-dev" / "research-found-material.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _rebound(root: Path) -> None:
    """`RUN` resumes `PRIOR` and is rebound from OLD to NEW by the real ledger."""
    (root / ".git").mkdir(exist_ok=True)
    for rel in (OLD, NEW):
        _sizing_file(root, rel)
    rl.start(root, PRIOR)
    rl.bind(root, PRIOR, OLD)
    rl.start(root, RUN, resumed_from=PRIOR)
    rl.bind(root, RUN, OLD)
    rl.bind(root, RUN, NEW)
    held = json.loads((root / "state/warp" / RUN / "run.json").read_text(encoding="utf-8"))
    assert held["sizing_rel"] == NEW and OLD in held["earlier_sizings"], held


def _gate(root: Path, sizing: str = NEW, **over) -> dict:
    params = {
        "run_id": RUN, "slot": "pre-planning", "sizing": sizing, **over,
        "providers": [{"plugin": "game-dev", "agent_type": AGENT, "missing": False, "output_contract": "json-only"}],
    }
    return gate._handler(params, repo_root=root)


def _own(root: Path) -> Path:
    return root / "state/warp" / RUN / "pre-planning/game-dev/research-found-material.json"


def _merged(root: Path) -> Path:
    return root / "state/warp" / RUN / "research-found-material.json"


def _sizing_of(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["sizing"]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    _rebound(tmp_path)
    return tmp_path


def test_a_carried_file_naming_the_old_sizing_merges_under_the_new_one(root):
    _put(root, PRIOR, _found(OLD))
    out = _gate(root)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert _sizing_of(_own(root)) == NEW and _sizing_of(_merged(root)) == NEW
    kept = json.loads(_own(root).read_text(encoding="utf-8"))
    assert kept["findings"] == [FINDING] and kept["thin_corpus"] == [] and kept["producer"] == AGENT


def test_the_runs_own_file_naming_the_old_sizing_merges_under_the_new_one(root):
    _put(root, RUN, _found(OLD))
    out = _gate(root)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert _sizing_of(_own(root)) == NEW and _sizing_of(_merged(root)) == NEW


def test_a_backslash_spelling_of_the_old_sizing_is_re_keyed(root):
    _put(root, RUN, _found(OLD.replace("/", "\\")))
    out = _gate(root)
    assert out["verdict"] == "ok", out
    assert _sizing_of(_merged(root)) == NEW


def test_an_own_file_naming_a_sizing_the_run_never_held_still_halts(root):
    path = _put(root, RUN, _found(FOREIGN))
    before = path.read_bytes()
    out = _gate(root)
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED and "is not this run's sizing" in out["message"], out
    assert path.read_bytes() == before and not _merged(root).exists()


def test_a_foreign_lineage_candidate_is_passed_over_for_an_older_valid_one(root):
    older = "warp-2026-12-18-probe-20261218T010000-cccccc"
    rl.start(root, older)
    rl.bind(root, older, OLD)
    (root / "state/warp" / PRIOR / "run.json").write_text(
        json.dumps({"sizing_rel": OLD, "resumed_from": older}), encoding="utf-8")
    (root / "state/warp" / RUN / "run.json").write_text(json.dumps(
        {"sizing_rel": NEW, "earlier_sizings": [OLD], "resumed_from": PRIOR}), encoding="utf-8")
    foreign = _put(root, PRIOR, _found(FOREIGN))
    _put(root, older, {**_found(OLD), "findings": [{**FINDING, "topic": "older"}]})
    out = _gate(root)
    assert out["verdict"] == "ok", out
    assert json.loads(_own(root).read_text(encoding="utf-8"))["findings"][0]["topic"] == "older"
    assert _sizing_of(_own(root)) == NEW and FOREIGN not in _own(root).read_text(encoding="utf-8")
    assert _sizing_of(foreign) == FOREIGN


def test_a_foreign_only_lineage_candidate_is_never_copied_into_the_run(root):
    _put(root, PRIOR, _found(FOREIGN))
    out = _gate(root)
    assert not _own(root).exists()
    assert {s["cause"] for s in out.get("skipped", [])} == {ac.BELT_SKIP_FOUND_MISSING}, out


def test_carry_only_re_keys_a_carried_file(root):
    _put(root, PRIOR, _found(OLD))
    out = _gate(root, carry_only=True)
    assert out["verdict"] == "carried", out
    assert _sizing_of(_own(root)) == NEW and _sizing_of(_merged(root)) == NEW


def test_carry_only_with_a_foreign_candidate_replies_a_gap(root):
    _put(root, PRIOR, _found(FOREIGN))
    out = _gate(root, carry_only=True)
    assert out["verdict"] == "gap" and not _own(root).exists(), out


def test_carry_only_with_a_foreign_own_file_replies_a_gap_and_leaves_it(root):
    path = _put(root, RUN, _found(FOREIGN))
    before = path.read_bytes()
    out = _gate(root, carry_only=True)
    assert out["verdict"] == "gap" and path.read_bytes() == before, out


def test_a_gate_call_given_the_superseded_sizing_halts_on_a_file_naming_the_current_one(root):
    path = _put(root, RUN, _found(NEW))
    before = path.read_bytes()
    out = _gate(root, sizing=OLD)
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED, out
    assert path.read_bytes() == before


def test_a_superseded_gate_sizing_never_re_keys_a_carried_file_back(root):
    _put(root, PRIOR, _found(NEW))
    out = _gate(root, sizing=OLD)
    assert not _own(root).exists()
    assert {s["cause"] for s in out.get("skipped", [])} == {ac.BELT_SKIP_FOUND_MISSING}, out


def test_a_file_already_naming_the_current_sizing_reads_no_run_records(root, monkeypatch):
    _put(root, RUN, _found(NEW))

    def boom(*a, **k):
        raise AssertionError("held sizings read for a file that already names the sizing")

    monkeypatch.setattr(gate, "_own_sizings", boom)
    assert _gate(root)["verdict"] == "ok"
