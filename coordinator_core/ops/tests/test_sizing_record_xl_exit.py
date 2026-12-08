"""
coordinator_core.ops.tests.test_sizing_record_xl_exit — the "sizing.record_xl_exit" writer (EM pick, em_rationale, recommended default).

Run (from repo root):
    python3 -m pytest coordinator_core/ops/tests/test_sizing_record_xl_exit.py -q
"""

from __future__ import annotations

from pathlib import Path

import yaml

import coordinator_core.ops.sizing_record_xl_exit as mod
from coordinator_core.authz.classification import OP_CLASSIFICATION
from coordinator_core.op_scopes import _OP_KEY_SCOPE
from coordinator_core.ops._registry_map import OP_MODULE_MAP
import pytest

_WHY = "one deliverable; roadmap carries it."
_REF = "ask-1"
_EM = f"{_REF}: {_WHY}"


def _seed(tmp_path: Path, xl_exit: str = "null") -> Path:
    (tmp_path / ".git").mkdir()
    path = tmp_path / "state" / "sizings" / "20260101-a.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join(
            [
                "schema: sizing-object",
                "intent: Test intent, verbatim.",
                "estimate:",
                "  tshirt: XL",
                "  provisional: true",
                "route: pm-decision",
                "detents: []",
                "fork: null",
                f"xl_exit: {xl_exit}",
                "status: routed",
                "premise:",
                "  provenance: read",
                "  evidence: test fixture",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _run(tmp_path: Path, pick: str, why: str = _WHY, **extra) -> dict:
    params = {
        "sizing": "state/sizings/20260101-a.yaml",
        "xl_exit": pick,
        "em_rationale": why,
        "ruling_ref": _REF,
        "decided_on": "2026-10-03",
        **extra,
    }
    return mod._handler(params, repo_root=tmp_path / ".git")


def _doc(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_records_pick_rationale_and_date(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    r = _run(tmp_path, "roadmap")
    assert r["exit_code"] == 0 and r["applied"] is True, r
    d = _doc(p)
    assert d["xl_exit"] == "roadmap"
    assert d["pm_resolution"] == {"decided_on": "2026-10-03", "xl_exit_em": _EM}
    assert d["route"] == "pm-decision"


def test_shape_then_roadmap_overwrites(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    assert _run(tmp_path, "shape", "shape it first")["applied"] is True
    r = _run(tmp_path, "roadmap")
    assert r["exit_code"] == 0 and r["applied"] is True, r
    d = _doc(p)
    assert d["xl_exit"] == "roadmap" and d["pm_resolution"]["xl_exit_em"] == _EM


@pytest.mark.parametrize("pick", ["fan_out", "split", "accept_multi_session"])
def test_every_running_pick_records(tmp_path: Path, pick: str) -> None:
    p = _seed(tmp_path)
    r = _run(tmp_path, pick)
    assert r["exit_code"] == 0 and r["applied"] is True, r
    d = _doc(p)
    assert d["xl_exit"] == pick and d["pm_resolution"]["xl_exit_em"] == _EM
    assert "initiatives" not in d and "parent_id" not in d


def test_shape_then_fan_out_overwrites_but_fan_out_then_roadmap_refused(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    assert _run(tmp_path, "shape", "shape it first")["applied"] is True
    r = _run(tmp_path, "fan_out")
    assert r["exit_code"] == 0 and r["applied"] is True, r
    assert _doc(p)["xl_exit"] == "fan_out"
    before = p.read_text(encoding="utf-8")
    r = _run(tmp_path, "roadmap")
    assert r["exit_code"] == 1 and "already" in r["error"], r
    assert p.read_text(encoding="utf-8") == before


def test_same_pick_is_idempotent_and_keeps_first_rationale(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    _run(tmp_path, "roadmap")
    r = _run(tmp_path, "roadmap", "different words")
    assert r["exit_code"] == 0 and r["applied"] is False
    assert _doc(p)["pm_resolution"]["xl_exit_em"] == _EM


def test_settled_exit_is_not_re_decided(tmp_path: Path) -> None:
    p = _seed(tmp_path, "roadmap")
    before = p.read_text(encoding="utf-8")
    for pick in ("shape", "accept_multi_session"):
        r = _run(tmp_path, pick)
        assert r["exit_code"] == 1 and "already" in r["error"], r
    assert p.read_text(encoding="utf-8") == before


def test_preserves_existing_pm_resolution_keys(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    p.write_text(
        p.read_text(encoding="utf-8")
        + "pm_resolution:\n  decided_on: '2026-09-01'\n  wiki_home: docs/wiki\n",
        encoding="utf-8",
    )
    assert _run(tmp_path, "shape")["applied"] is True
    pm = _doc(p)["pm_resolution"]
    assert pm["wiki_home"] == "docs/wiki" and pm["xl_exit_em"] == _EM
    assert pm["decided_on"] == "2026-10-03"


def test_refusals(tmp_path: Path) -> None:
    p = _seed(tmp_path)
    before = p.read_text(encoding="utf-8")
    assert _run(tmp_path, "roadmap", "  ")["exit_code"] == 1
    assert _run(tmp_path, "roadmap", ruling_ref="")["exit_code"] == 1
    assert _run(tmp_path, "bogus")["exit_code"] == 1
    assert _run(tmp_path, "roadmap", decided_on="10/03")["exit_code"] == 1
    assert _run(tmp_path, "roadmap", sizing="../escape.yaml")["exit_code"] == 1
    assert p.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("extra", [{"pm_quote": "go roadmap"}, {"apm_ruling": "one deliverable"}])
def test_pm_quote_and_apm_ruling_are_refused_naming_em_rationale(tmp_path: Path, extra: dict) -> None:
    p = _seed(tmp_path)
    before = p.read_text(encoding="utf-8")
    r = _run(tmp_path, "roadmap", **extra)
    assert r["exit_code"] == 1 and "em_rationale" in r["error"], r
    r = mod._handler(
        {"sizing": "state/sizings/20260101-a.yaml", "xl_exit": "roadmap", "ruling_ref": _REF, **extra},
        repo_root=tmp_path / ".git",
    )
    assert r["exit_code"] == 1 and "em_rationale" in r["error"], r
    assert p.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("mode", ["ceo", "pm", "hands-on"])
def test_every_interaction_mode_records_the_em_pick(tmp_path: Path, mode: str) -> None:
    p = _seed(tmp_path)
    p.write_text(p.read_text(encoding="utf-8") + f"interaction_mode: {mode}\n", encoding="utf-8")
    r = _run(tmp_path, "accept_multi_session")
    assert r["exit_code"] == 0 and r["applied"] is True, r
    assert _doc(p)["pm_resolution"]["xl_exit_em"] == _EM


def test_recommended_xl_exit_is_the_exit_plan_routing_resolves_to() -> None:
    from coordinator_core.roadmap.plan_gate import _XL_EXIT_RESOLVING_TO_PLAN

    assert mod.recommended_xl_exit({"route": "pm-decision"}) == _XL_EXIT_RESOLVING_TO_PLAN
    assert mod.recommended_xl_exit({}) == "accept_multi_session"
    assert mod.recommended_xl_exit({}) in mod.XL_EXIT_PICKS


def test_registered_everywhere() -> None:
    assert OP_CLASSIFICATION.get("sizing.record_xl_exit") is not None
    assert _OP_KEY_SCOPE.get("sizing.record_xl_exit") == "common_dir"
    assert OP_MODULE_MAP["sizing.record_xl_exit"] == "coordinator_core.ops.sizing_record_xl_exit"
