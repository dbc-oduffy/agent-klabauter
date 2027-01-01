"""coordinator_core/ops/tests/test_plan_signoff.py — "plan.signoff": rows, groupings, countersign, refusals."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

from coordinator_core.frontmatter.schema_validate import parse_frontmatter
from coordinator_core.frontmatter.body_blocks import locate_fenced_block
from coordinator_core.ops import plan_signoff as mod
from pathlib import Path

PLAN = """---
title: t
created: 2026-10-09
author: a
status: executing
plan_id: pln-x-111111
grouping_approvals:
  # kept comment
  do:
    status: pending
  spun_off:
    status: pending
    approver: null
---

## Tasks

```yaml plan-tasks
- id: A1
  title: first
  change_kind: code-edit
  surface: a.py
  writes: [a.py]
  disposition: open
- id: A2
  title: second
  change_kind: code-edit
  surface: b.py
  writes: [b.py]
  disposition: open
- id: S1
  title: spun
  disposition: spun_off
  disposition_detail: moved elsewhere
```
"""

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RULING = "Angelique ruled the rows may proceed"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True, **no_console_creationflags())
    (tmp_path / "docs/plans").mkdir(parents=True)
    (tmp_path / "docs/plans/p.md").write_text(PLAN, encoding="utf-8")
    monkeypatch.setattr(mod, "main_worktree_root", lambda r: r)
    return tmp_path


def _call(root, target, source: str = "pm", **kw):
    params = {"plan_path": "docs/plans/p.md", "target": target, "source": source, "on": "2026-10-09", **kw}
    if source == "pm":
        params.setdefault("pm_quote", "yes do it")
    else:
        params.setdefault("apm_ruling", RULING)
        params.setdefault("ruling_ref", "docs/plans/p.md")
    return mod._handler(params, root)


def _text(root):
    return (root / "docs/plans/p.md").read_text(encoding="utf-8")


def _rows(root):
    return {r["id"]: r for r in yaml.safe_load(locate_fenced_block(_text(root)).body)}


def _fm(root):
    return parse_frontmatter(_text(root))["frontmatter"]


def test_row_pm_signoff(root) -> None:
    res = _call(root, {"rows": ["A1"]})
    assert res["applied"] is True
    row = _rows(root)["A1"]
    assert row["pm_approved"] is True
    assert row["signoff"] == {"source": "pm", "pm_quote": "yes do it", "on": "2026-10-09"}
    assert "pm_approved" not in _rows(root)["A2"]


def test_row_apm_signoff(root) -> None:
    _call(root, {"rows": ["A1", "A2"]}, source="apm")
    sig = _rows(root)["A2"]["signoff"]
    assert sig["source"] == "apm" and sig["apm_ruling"] == RULING and sig["ruling_ref"] == "docs/plans/p.md"


def test_row_countersign_keeps_apm_in_history(root) -> None:
    _call(root, {"rows": ["A1"]}, source="apm")
    _call(root, {"rows": ["A1"]}, pm_quote="verified")
    sig = _rows(root)["A1"]["signoff"]
    assert sig["source"] == "pm" and sig["pm_quote"] == "verified"
    assert [h["source"] for h in sig["history"]] == ["apm"]
    assert sig["history"][0]["apm_ruling"] == RULING


def test_apm_over_pm_refused(root) -> None:
    _call(root, {"rows": ["A1"]})
    before = _text(root)
    with pytest.raises(ValueError, match="already signed off by the PM"):
        _call(root, {"rows": ["A1"]}, source="apm")
    assert _text(root) == before


def test_apm_over_apm_refused(root) -> None:
    _call(root, {"rows": ["A1"]}, source="apm")
    with pytest.raises(ValueError, match="already signed off by the APM"):
        _call(root, {"rows": ["A1"]}, source="apm")


def test_irreversible_ruling_refused(root) -> None:
    before = _text(root)
    with pytest.raises(ValueError, match="irreversible"):
        _call(root, {"rows": ["A1"]}, source="apm", apm_ruling="ok to merge to main")
    assert _text(root) == before


def test_apm_requires_ruling_ref(root) -> None:
    with pytest.raises(ValueError, match="ruling_ref"):
        _call(root, {"rows": ["A1"]}, source="apm", ruling_ref="")


def test_absolute_ruling_ref_refused(root) -> None:
    with pytest.raises(ValueError, match="absolute"):
        _call(root, {"rows": ["A1"]}, source="apm", ruling_ref="/etc/ruling.md")


def test_batch_is_atomic(root) -> None:
    before = _text(root)
    with pytest.raises(ValueError, match="not found"):
        _call(root, {"rows": ["A1", "NOPE"]})
    assert _text(root) == before


def test_untouched_rows_keep_their_bytes(root) -> None:
    _call(root, {"rows": ["A1"]})
    assert "- id: A2\n  title: second\n  change_kind: code-edit\n  surface: b.py\n  writes: [b.py]\n" in _text(root)


def test_grouping_pm_signoff(root) -> None:
    res = _call(root, {"grouping": "spun_off"}, pm_quote="spin it off")
    assert res["applied"] is True
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["status"] == "approved" and block["approver"] == "PM"
    assert block["pm_utterance"] == "spin it off"
    assert block["digest"].startswith("sha256:")
    assert block["signoff"]["source"] == "pm"
    assert "# kept comment" in _text(root)
    assert _fm(root)["grouping_approvals"]["do"] == {"status": "pending"}


def test_grouping_apm_then_pm_countersign(root) -> None:
    _call(root, {"grouping": "spun_off"}, source="apm")
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["approver"] == "APM" and block["pm_utterance"] == RULING
    _call(root, {"grouping": "spun_off"}, pm_quote="countersigned")
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["approver"] == "PM" and block["pm_utterance"] == "countersigned"
    assert block["signoff"]["history"][0]["source"] == "apm"


@pytest.mark.parametrize("source", ["pm", "apm"])
def test_a_grouping_this_op_signs_passes_the_grouping_check(root, source) -> None:
    from coordinator_core.frontmatter.schema_validate import _grouping_signoff_error

    _call(root, {"grouping": "spun_off"}, **({"source": "apm"} if source == "apm" else {}))
    assert _grouping_signoff_error("spun_off", _fm(root)["grouping_approvals"]["spun_off"]) is None


@pytest.mark.parametrize("source,approver", [("uhura", "Uhura")])
def test_grouping_delegate_role_signoff(root, source, approver) -> None:
    from coordinator_core.frontmatter.schema_validate import _grouping_signoff_error
    from coordinator_core.ops.signoff_digest import _bucket
    from coordinator_core.ops.signoff_provenance import read_grouping

    mod._handler({"plan_path": "docs/plans/p.md", "target": {"grouping": "spun_off"}, "source": source,
                  "approver": "agent-klabauter-6e", "ruling": "spin it off", "ruling_ref": "docs/plans/p.md",
                  "on": "2026-10-09"}, root)
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["approver"] == approver and block["pm_utterance"] == "spin it off"
    assert block["signoff"] == {"source": source, "approver": "agent-klabauter-6e", "ruling": "spin it off",
                                "ruling_ref": "docs/plans/p.md", "on": "2026-10-09"}
    assert _grouping_signoff_error("spun_off", block) is None
    assert _bucket(read_grouping(block)) == "delegated"
    _call(root, {"grouping": "spun_off"}, pm_quote="countersigned")
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["approver"] == "PM" and block["signoff"]["source"] == "pm"
    assert block["signoff"]["history"] == [{"source": source, "approver": "agent-klabauter-6e",
                                            "ruling": "spin it off", "ruling_ref": "docs/plans/p.md",
                                            "on": "2026-10-09"}]
    assert _grouping_signoff_error("spun_off", block) is None
    with pytest.raises(ValueError, match="already signed off by the PM"):
        mod._handler({"plan_path": "docs/plans/p.md", "target": {"grouping": "spun_off"}, "source": source,
                      "approver": "x", "ruling": "again", "ruling_ref": "docs/plans/p.md"}, root)


def test_delegate_role_on_rows_refused(root) -> None:
    with pytest.raises(ValueError, match="grouping only"):
        mod._handler({"plan_path": "docs/plans/p.md", "target": {"rows": ["A1"]}, "source": "uhura",
                      "approver": "x", "ruling": "ok", "ruling_ref": "docs/plans/p.md"}, root)


@pytest.mark.parametrize("target", [{"grouping": "spun_off"}, {"rows": ["A1"]}])
def test_g_em_source_refused_and_writes_nothing(root, target) -> None:
    before = _text(root)
    with pytest.raises(ValueError, match="source"):
        mod._handler({"plan_path": "docs/plans/p.md", "target": target, "source": "g-em",
                      "approver": "group-em-44", "ruling": "ok", "ruling_ref": "docs/plans/p.md"}, root)
    assert _text(root) == before


def test_historic_g_em_grouping_record_still_reads_and_pm_countersigns(root) -> None:
    from coordinator_core.frontmatter.schema_validate import _grouping_signoff_error

    hist = {"source": "g-em", "approver": "group-em-44", "ruling": "spin it off",
            "ruling_ref": "docs/plans/p.md", "on": "2026-10-09"}
    p = root / "docs/plans/p.md"
    p.write_text(_text(root).replace(
        "  spun_off:\n    status: pending\n    approver: null\n",
        "  spun_off:\n    status: approved\n    approver: G-EM\n    approved_at: 2026-10-09\n"
        "    pm_utterance: spin it off\n    digest: PLACEHOLDER\n    signoff:\n"
        + "".join(f"      {k}: {v}\n" for k, v in hist.items()), 1), encoding="utf-8")
    assert "PLACEHOLDER" in _text(root)
    from coordinator_core.frontmatter.schema_validate import compute_grouping_digest

    p.write_text(_text(root).replace("PLACEHOLDER", compute_grouping_digest(list(_rows(root).values()), "spun_off")),
                 encoding="utf-8")
    assert _grouping_signoff_error("spun_off", _fm(root)["grouping_approvals"]["spun_off"]) is None
    _call(root, {"grouping": "spun_off"}, pm_quote="countersigned")
    block = _fm(root)["grouping_approvals"]["spun_off"]
    assert block["signoff"]["source"] == "pm" and block["signoff"]["history"] == [hist]


def test_delegate_role_requires_approver(root) -> None:
    with pytest.raises(ValueError, match="approver"):
        mod._handler({"plan_path": "docs/plans/p.md", "target": {"grouping": "spun_off"}, "source": "uhura",
                      "ruling": "ok", "ruling_ref": "docs/plans/p.md"}, root)


def test_grouping_apm_over_pm_refused(root) -> None:
    _call(root, {"grouping": "spun_off"})
    with pytest.raises(ValueError, match="already signed off by the PM"):
        _call(root, {"grouping": "spun_off"}, source="apm")


def test_grouping_stale_digest_refused(root) -> None:
    before = _text(root)
    with pytest.raises(ValueError, match="digest"):
        _call(root, {"grouping": "spun_off"}, digest="sha256:" + "0" * 64)
    assert _text(root) == before


def test_grouping_digest_match_accepted(root) -> None:
    from coordinator_core.frontmatter.schema_validate import compute_grouping_digest

    digest = compute_grouping_digest(list(_rows(root).values()), "spun_off")
    assert _call(root, {"grouping": "spun_off"}, digest=digest)["applied"] is True


CUT = {"rows": ["A2"], "disposition": "wont_do"}


def _resolve(root, ids):
    import asyncio

    from coordinator_core.ops import plan_tasks_mutate as ptm

    return asyncio.run(ptm._handler({"plan_path": str(root / "docs/plans/p.md"), "verb": "resolve", "resolves": [
        {"id": i, "disposition": "wont_do", "disposition_detail": "cut", "case_against": "ca"} for i in ids
    ]}, repo_root=root / ".git"))


def _with_ruled_out(root) -> None:
    p = root / "docs/plans/p.md"
    p.write_text(_text(root).replace("  do:\n", "  ruled_out:\n    status: pending\n  do:\n", 1), encoding="utf-8")


def test_empty_grouping_refused_without_cut_set_and_hint_names_route(root) -> None:
    _with_ruled_out(root)
    with pytest.raises(ValueError, match="cut_set"):
        _call(root, {"grouping": "ruled_out"})
    from coordinator_core.frontmatter.schema_validate import _GROUPING_APPROVAL_HINT

    assert "plan.signoff" in _GROUPING_APPROVAL_HINT and "cut_set" in _GROUPING_APPROVAL_HINT


def test_cut_set_signoff_then_resolve_accepts_exactly_that_set(root, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_ruled_out(root)
    res = _call(root, {"grouping": "ruled_out"}, source="uhura", cut_set=CUT, approver="uhura-44",
                ruling="close A2", ruling_ref="docs/plans/p.md")
    assert res["applied"] is True
    block = _fm(root)["grouping_approvals"]["ruled_out"]
    assert block["status"] == "approved" and block["approver"] == "Uhura"
    assert "A2" not in [i for i, r in _rows(root).items() if r.get("disposition") == "wont_do"]
    refused = _resolve(root, ["A1", "A2"])
    assert refused["exit_code"] != 0 and "different cut-set" in str(refused), refused
    assert _rows(root)["A1"]["disposition"] == "open"
    done = _resolve(root, ["A2"])
    assert done["exit_code"] == 0, done
    assert _rows(root)["A2"]["disposition"] == "wont_do"
    assert _rows(root)["A1"]["disposition"] == "open"


def test_cut_set_wrong_grouping_unknown_row_and_no_grouping_refused(root) -> None:
    _with_ruled_out(root)
    before = _text(root)
    with pytest.raises(ValueError, match="does not close"):
        _call(root, {"grouping": "spun_off"}, cut_set=CUT)
    with pytest.raises(ValueError, match="not found"):
        _call(root, {"grouping": "ruled_out"}, cut_set={"rows": ["NOPE"], "disposition": "wont_do"})
    with pytest.raises(ValueError, match="grouping target only"):
        _call(root, {"rows": ["A1"]}, cut_set=CUT)
    assert _text(root) == before


def test_target_shape_refused(root) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        _call(root, {"rows": ["A1"], "grouping": "do"})
    with pytest.raises(ValueError, match="digest applies"):
        _call(root, {"rows": ["A1"]}, digest="sha256:" + "0" * 64)
