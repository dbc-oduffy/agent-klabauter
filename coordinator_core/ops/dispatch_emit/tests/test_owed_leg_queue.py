"""owed_leg_queue: owed legs persist per halt and drop once the plan discharges them."""

from __future__ import annotations

import yaml

from coordinator_core.ops.dispatch_emit.owed_leg_queue import (
    discharge_post_land_leg,
    open_owed_legs,
    render_owed_legs,
    write_owed_legs,
)
from pathlib import Path

PLAN = "docs/plans/p.md"


def _plan(root, dispositions):
    rows = "".join(
        f"- id: {rid}\n  title: t\n  change_kind: code-edit\n  surface: a.md\n"
        f"  writes: [a.md]\n  disposition: {disp}\n  body: b\n"
        for rid, disp in dispositions.items()
    )
    path = root / PLAN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n" + rows + "```\n",
        encoding="utf-8",
    )
    return path


OWED = [
    {"id": "E1", "reason": "em-performed", "detail": "wire it"},
    {"id": "O1", "reason": "operator", "detail": "slot leg"},
]


def test_write_persists_one_yaml_per_owed_row(tmp_path: Path) -> None:
    paths = write_owed_legs(tmp_path, "run-1", PLAN, OWED)
    assert [p.name for p in paths] == ["run-1--E1.yaml", "run-1--O1.yaml"]
    record = yaml.safe_load(paths[0].read_text(encoding="utf-8"))
    assert {k: record[k] for k in ("id", "run_id", "plan", "reason", "detail")} == {
        "id": "E1", "run_id": "run-1", "plan": PLAN, "reason": "em-performed", "detail": "wire it",
    }
    assert record["created"]
    assert b"\r\n" not in paths[0].read_bytes()


def test_write_is_idempotent_and_keeps_created(tmp_path: Path) -> None:
    first = write_owed_legs(tmp_path, "run-1", PLAN, OWED)[0]
    stamped = yaml.safe_load(first.read_text(encoding="utf-8"))
    stamped["created"] = "2020-01-01T00:00:00Z"
    first.write_text(yaml.safe_dump(stamped), encoding="utf-8")
    write_owed_legs(tmp_path, "run-1", PLAN, [{"id": "E1", "reason": "em-performed", "detail": "new"}])
    record = yaml.safe_load(first.read_text(encoding="utf-8"))
    assert record["created"] == "2020-01-01T00:00:00Z"
    assert record["detail"] == "new"
    assert len(list((tmp_path / "state" / "owed-legs").glob("*.yaml"))) == 2


def test_write_skips_rows_without_an_id(tmp_path: Path) -> None:
    assert write_owed_legs(tmp_path, "r", PLAN, [{"reason": "operator"}, {"id": "", "reason": "x"}]) == []


def test_open_lists_every_leg_while_the_plan_rows_are_open(tmp_path: Path) -> None:
    _plan(tmp_path, {"E1": "open", "O1": "open"})
    write_owed_legs(tmp_path, "run-1", PLAN, OWED)
    assert [r["id"] for r in open_owed_legs(tmp_path)] == ["E1", "O1"]


def test_disposition_off_open_discharges_the_leg(tmp_path: Path) -> None:
    _plan(tmp_path, {"E1": "open", "O1": "coded"})
    write_owed_legs(tmp_path, "run-1", PLAN, OWED)
    assert [r["id"] for r in open_owed_legs(tmp_path)] == ["E1"]


def test_em_discharge_in_the_evidence_sidecar_discharges_an_open_row(tmp_path: Path) -> None:
    plan = _plan(tmp_path, {"E1": "open", "O1": "open"})
    write_owed_legs(tmp_path, "run-1", PLAN, OWED)
    plan.with_name("p.evidence.yaml").write_text(
        yaml.safe_dump({"em_discharged": {"E1": {"recorded_at": "2026-11-04T00:00:00Z", "text": "done"}}}),
        encoding="utf-8",
    )
    assert [r["id"] for r in open_owed_legs(tmp_path)] == ["O1"]


def test_an_unreadable_plan_leaves_the_leg_open(tmp_path: Path) -> None:
    write_owed_legs(tmp_path, "run-1", PLAN, OWED)
    assert [r["id"] for r in open_owed_legs(tmp_path)] == ["E1", "O1"]


def test_no_queue_dir_and_malformed_files_read_as_empty(tmp_path: Path) -> None:
    assert open_owed_legs(tmp_path) == []
    directory = tmp_path / "state" / "owed-legs"
    directory.mkdir(parents=True)
    (directory / "bad.yaml").write_text(": : [", encoding="utf-8")
    (directory / "list.yaml").write_text("- a\n", encoding="utf-8")
    assert open_owed_legs(tmp_path) == []


def test_render_one_line_per_row() -> None:
    rows = [{"run_id": "r1", "id": "E1", "reason": "em-performed", "plan": PLAN}]
    assert render_owed_legs(rows) == f"OWED r1 E1 (em-performed) {PLAN}"
    assert render_owed_legs([]) == ""


def test_kind_and_recheck_persist_and_plain_rows_omit_them(tmp_path: Path) -> None:
    rows = [
        {"id": "P1", "reason": "post-land-proof", "detail": "d", "kind": "post_land_proof", "recheck": "cmd -q"},
        {"id": "E1", "reason": "em-performed", "detail": "d"},
    ]
    paths = write_owed_legs(tmp_path, "run-1", PLAN, rows)
    proof = yaml.safe_load(paths[0].read_text(encoding="utf-8"))
    plain = yaml.safe_load(paths[1].read_text(encoding="utf-8"))
    assert (proof["kind"], proof["recheck"]) == ("post_land_proof", "cmd -q")
    assert "kind" not in plain and "recheck" not in plain


def test_discharge_post_land_leg_closes_only_the_matching_proof_record(tmp_path: Path) -> None:
    proof = {"reason": "post-land-proof", "detail": "d", "kind": "post_land_proof"}
    write_owed_legs(tmp_path, "run-1", "", [
        {**proof, "id": "R1-post-land-proof", "recheck": "cmd sizing=state/a.yaml"},
        {**proof, "id": "R2-post-land-proof", "recheck": "cmd sizing=state/a.yaml"},
    ])
    write_owed_legs(tmp_path, "run-2", "", [{**proof, "id": "R1-post-land-proof", "recheck": "cmd sizing=state/b.yaml"}])
    write_owed_legs(tmp_path, "run-3", PLAN, [{"id": "R1-post-land-proof", "reason": "operator", "detail": "d"}])
    closed = discharge_post_land_leg(
        tmp_path, "R1-post-land-proof", "state/a.yaml", discharged_by="post-serve discharged", sha="abc", at="t"
    )
    assert closed == ["run-1--R1-post-land-proof.yaml"]
    record = yaml.safe_load((tmp_path / "state" / "owed-legs" / closed[0]).read_text(encoding="utf-8"))
    assert (record["status"], record["discharged_by"], record["discharged_sha"]) == (
        "discharged", "post-serve discharged", "abc",
    )
    assert [(r["run_id"], r["id"]) for r in open_owed_legs(tmp_path)] == [
        ("run-1", "R2-post-land-proof"), ("run-2", "R1-post-land-proof"), ("run-3", "R1-post-land-proof"),
    ]
    assert discharge_post_land_leg(
        tmp_path, "R1-post-land-proof", "state/a.yaml", discharged_by="x", sha="abc", at="t"
    ) == []
