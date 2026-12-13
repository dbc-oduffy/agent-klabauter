"""dispatch.adopt_predecessor_work: credits a halted predecessor's kept prints into a fresh run, explicitly."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import adopt_predecessor_work as apw
from coordinator_core.ops.dispatch_emit import sizing_fire
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha, fingerprint
from coordinator_core.ops.dispatch_emit.write_baseline import common_dir_for, persist_raw

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11-18-adopt-fixture.yaml"
FRESH = "warp-2026-11-18-adopt-fixture-20261118T020202-def456"
PRED = "warp-2026-11-18-adopt-fixture-20261118T010101-abc123"
KEPT, OTHER = "a/kept.py", "a/other.py"


def _repo(root: Path) -> None:
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def _file(root: Path, rel: str, text: str) -> str:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(text.encode("utf-8"))
    return fingerprint(root, rel)


def _persist(root: Path, text: str) -> str:
    persist_raw(common_dir_for(root), text.encode("utf-8"))
    return blob_sha(text.encode("utf-8"))


def _fresh(root: Path, sizing: str = SIZING, baseline: dict | None = None) -> Path:
    home = root / RECORD_DIR_ROOT / FRESH
    home.mkdir(parents=True, exist_ok=True)
    (home / "run.json").write_text(json.dumps({"sizing_rel": sizing}) + "\n", encoding="utf-8")
    base = {KEPT: "f" * 40, OTHER: "e" * 40} if baseline is None else baseline
    (home / "manifest.json").write_text(json.dumps({"rows": [], "write_baseline": base}), encoding="utf-8")
    return home


def _pred(root: Path, kept: dict, *, status: str | None = "halted", sizing: str = SIZING, stage: str = "halted") -> Path:
    home = root / RECORD_DIR_ROOT / PRED
    home.mkdir(parents=True, exist_ok=True)
    (home / "run.json").write_text(json.dumps({"sizing_rel": sizing}) + "\n", encoding="utf-8")
    (home / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    if status:
        (home / "halted.json").write_text(json.dumps({"status": status, "sizing_rel": sizing}), encoding="utf-8")
    (home / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": kept}}, "plan_gate": None, "post_checkpoint": {}}), encoding="utf-8"
    )
    return home


def _baseline(home: Path) -> dict:
    return json.loads((home / "manifest.json").read_text(encoding="utf-8"))["write_baseline"]


def _run_json(home: Path) -> dict:
    return json.loads((home / "run.json").read_text(encoding="utf-8"))


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    _repo(tmp_path)

    def no_spawn(*args, **kwargs):
        raise AssertionError("adoption spawned a git process")

    monkeypatch.setattr("coordinator_core.git.run.run_git", no_spawn)
    return tmp_path


def test_a_kept_path_carrying_its_print_is_credited(root):
    fp = _file(root, KEPT, "x = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: fp})
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["ok"] and out["applied"] is True and out["adopted"] == [KEPT] and out["refused"] == {}
    assert _baseline(fresh)[KEPT] is None and _baseline(fresh)[OTHER] == "e" * 40
    assert _run_json(fresh)["adopted_from"] == [PRED]
    assert _run_json(fresh)["sizing_rel"] == SIZING


def _evicted(home: Path, rel: str, blob: str) -> None:
    (home / "evicted.json").write_text(json.dumps({rel: {"blob": blob, "head": blob}}), encoding="utf-8")


def test_an_evicted_path_whose_live_blob_equals_its_own_blob_is_credited(root):
    fp = _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _evicted(pred, KEPT, fp)
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is True and out["adopted"] == [KEPT] and out["refused"] == {}
    assert _baseline(fresh)[KEPT] is None


def test_an_evicted_path_whose_live_blob_moved_off_its_own_blob_is_refused(root):
    stale = _file(root, KEPT, "x = 1\n")
    _file(root, KEPT, "x = 2222\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _evicted(pred, KEPT, stale)
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is False and list(out["refused"]) == [KEPT]
    assert _baseline(fresh)[KEPT] == "f" * 40


def test_an_unparsable_evicted_record_credits_nothing_and_is_named_in_an_advisory(root, capsys):
    _file(root, KEPT, "x = 1\n")
    _fresh(root)
    pred = _pred(root, {})
    (pred / "evicted.json").write_text("{not json", encoding="utf-8")
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is False and out["adopted"] == []
    assert str(pred / "evicted.json") in capsys.readouterr().err


def test_a_peer_hunk_beside_the_print_keeps_the_credit(root):
    print_ = _persist(root, "x = 1\n")
    _file(root, KEPT, "x = 1\ny = 2\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: print_})
    assert apw.adopt_predecessor_work(root, FRESH, PRED)["adopted"] == [KEPT]


def test_a_foreign_rewrite_is_refused_by_name_and_the_rest_credited(root):
    print_ = _persist(root, "x = 1\n")
    _file(root, KEPT, "totally = 'other'\n")
    other = _file(root, OTHER, "ok = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: print_, OTHER: other})
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["adopted"] == [OTHER] and list(out["refused"]) == [KEPT]
    assert _baseline(fresh)[KEPT] == "f" * 40 and _baseline(fresh)[OTHER] is None


def test_an_absent_kept_path_is_refused_by_name(root):
    fresh, _ = _fresh(root), _pred(root, {KEPT: "a" * 40})
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is False and list(out["refused"]) == [KEPT]
    assert "adopted_from" not in _run_json(fresh) and _baseline(fresh)[KEPT] == "f" * 40


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"sizing": "state/sizings/other.yaml"}, "not " + SIZING),
        ({"status": None, "stage": "execute"}, "still running"),
        ({"status": None, "stage": "landed"}, "landed"),
        ({"status": "resumed"}, "only a halted or superseded"),
        ({"status": "landed"}, "only a halted or superseded"),
    ],
)
def test_an_unadoptable_predecessor_is_refused_and_nothing_written(root, kwargs, fragment):
    fp = _file(root, KEPT, "x = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: fp}, **kwargs)
    before = (fresh / "manifest.json").read_bytes(), (fresh / "run.json").read_bytes()
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["ok"] is False and fragment in out["error"]
    assert ((fresh / "manifest.json").read_bytes(), (fresh / "run.json").read_bytes()) == before


def test_a_superseded_predecessor_is_adoptable(root):
    fp = _file(root, KEPT, "x = 1\n")
    _fresh(root), _pred(root, {KEPT: fp}, status="superseded")
    assert apw.adopt_predecessor_work(root, FRESH, PRED)["adopted"] == [KEPT]


def test_a_second_adoption_replies_applied_false_and_writes_nothing(root):
    fp = _file(root, KEPT, "x = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: fp})
    assert apw.adopt_predecessor_work(root, FRESH, PRED)["applied"] is True
    after = (fresh / "manifest.json").read_bytes(), (fresh / "run.json").read_bytes()
    again = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert again["ok"] is True and again["applied"] is False and again["adopted"] == []
    assert ((fresh / "manifest.json").read_bytes(), (fresh / "run.json").read_bytes()) == after


def test_a_run_never_adopts_itself(root):
    _fresh(root)
    assert apw.adopt_predecessor_work(root, FRESH, FRESH)["ok"] is False


def test_adoption_is_explicit_a_fresh_mint_credits_nothing_until_called(root):
    fp = _file(root, KEPT, "x = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: fp})
    assert sizing_fire._kept_rows(root, SIZING, ["C1"]) == ((), None)
    assert _baseline(fresh)[KEPT] == "f" * 40


def test_the_registered_handler_replies_like_the_function(root):
    fp = _file(root, KEPT, "x = 1\n")
    _fresh(root), _pred(root, {KEPT: fp})
    assert apw._handler({"predecessor": PRED}, repo_root=root) == {"error": f"{apw.OP_NAME} requires run_id"}
    assert apw._handler({"run_id": FRESH}, repo_root=root) == {"error": f"{apw.OP_NAME} requires predecessor"}
    assert apw._handler({"run_id": FRESH, "predecessor": PRED}, repo_root=root)["adopted"] == [KEPT]


def _pred_manifest(home: Path, baseline: dict, writes: list) -> None:
    (home / "kept.json").unlink()
    (home / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": writes}], "write_baseline": baseline}), encoding="utf-8"
    )


def test_a_halted_manifest_only_predecessor_is_adopted_with_provenance(root):
    _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: None}, [KEPT])
    out = apw._handler({"run_id": FRESH, "predecessor": PRED}, repo_root=root)
    assert out["ok"] and out["applied"] is True and out["adopted"] == [KEPT] and out["refused"] == {}
    assert out["provenance"] == {KEPT: "predecessor halted/manifest record"}
    assert _baseline(fresh)[KEPT] is None
    run = _run_json(fresh)
    assert run["adopted_from"] == [PRED]
    assert run["adopted_provenance"] == {PRED: {KEPT: "predecessor halted/manifest record"}}
    assert not (pred / "kept.json").exists() and not (pred / "evicted.json").exists()


def test_a_manifest_path_at_its_baseline_or_absent_is_refused_and_named(root):
    at_base = _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: at_base}, [KEPT, OTHER])
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is False and out["adopted"] == [] and sorted(out["refused"]) == [KEPT, OTHER]
    assert _baseline(fresh)[KEPT] == "f" * 40 and "adopted_from" not in _run_json(fresh)


def test_an_unreadable_predecessor_manifest_is_refused_not_credited(root):
    _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: None}, [KEPT])
    (pred / "manifest.json").write_text("{not json", encoding="utf-8")
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is False and list(out["refused"]) == ["manifest.json"]
    assert _baseline(fresh)[KEPT] == "f" * 40


def test_a_pinned_blob_is_credited_only_inside_the_manifest_scope(root):
    pinned = _file(root, KEPT, "x = 1\n")
    stray = _file(root, OTHER, "y = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: pinned}, [KEPT])
    out = apw.adopt_predecessor_work(root, FRESH, PRED, {KEPT: pinned, OTHER: stray})
    assert out["adopted"] == [KEPT] and out["provenance"][KEPT].startswith("pinned blob hash")
    assert _baseline(fresh)[OTHER] == "e" * 40
    assert OTHER not in out["adopted"] and OTHER not in out["refused"]


def test_a_mismatched_pin_on_a_path_at_its_baseline_credits_nothing(root):
    live = _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: live}, [KEPT])
    out = apw.adopt_predecessor_work(root, FRESH, PRED, {"./" + KEPT: "0" * 40})
    assert out["applied"] is False and out["adopted"] == [] and list(out["refused"]) == [KEPT]
    assert _baseline(fresh)[KEPT] == "f" * 40


def test_a_mismatched_pin_on_a_moved_manifest_path_is_adopted_by_the_manifest_rule(root):
    _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: None}, [KEPT])
    out = apw.adopt_predecessor_work(root, FRESH, PRED, {KEPT: "0" * 40})
    assert out["applied"] is True and out["adopted"] == [KEPT] and out["refused"] == {}
    assert out["provenance"] == {KEPT: "predecessor halted/manifest record"}
    assert _baseline(fresh)[KEPT] is None


def test_a_foreign_rewrite_of_a_manifest_only_path_is_adopted_with_manifest_provenance(root):
    base = _file(root, KEPT, "x = 1\n")
    _file(root, KEPT, "x = 2  # foreign\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: base}, [KEPT])
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is True and out["adopted"] == [KEPT]
    assert out["provenance"] == {KEPT: "predecessor halted/manifest record"}


def test_only_pinned_credits_exactly_the_two_pins_among_thirty_drifted_paths(root):
    paths = [f"d/p{i:02d}.py" for i in range(30)]
    for p in paths:
        _file(root, p, f"v = '{p}'\n")
    pins = {p: fingerprint(root, p) for p in paths[:2]}
    fresh, pred = _fresh(root, baseline={p: "f" * 40 for p in paths}), _pred(root, {})
    _pred_manifest(pred, {p: None for p in paths}, paths)
    out = apw._handler(
        {"run_id": FRESH, "predecessor": PRED, "only_pinned": True, "blobs": pins}, repo_root=root
    )
    assert out["ok"] and out["applied"] is True and out["adopted"] == sorted(pins) and out["refused"] == {}
    assert sorted(out["provenance"]) == sorted(pins)
    base = _baseline(fresh)
    assert [p for p in paths if base[p] is None] == sorted(pins)
    assert sorted(_run_json(fresh)["adopted_provenance"][PRED]) == sorted(pins)


def test_only_pinned_refuses_and_names_out_of_scope_and_mismatched_pins_and_skips_kept(root):
    pinned = _file(root, KEPT, "x = 1\n")
    stray = _file(root, OTHER, "y = 1\n")
    fresh, pred = _fresh(root), _pred(root, {KEPT: pinned})
    _pred_manifest(pred, {KEPT: None}, [KEPT])
    (pred / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {OTHER: stray}}}, "plan_gate": None, "post_checkpoint": {}}),
        encoding="utf-8",
    )
    out = apw.adopt_predecessor_work(root, FRESH, PRED, {KEPT: pinned, OTHER: stray, "z/none.py": "1" * 40}, True)
    assert out["adopted"] == [KEPT] and sorted(out["refused"]) == [OTHER, "z/none.py"]
    assert "outside" in out["refused"][OTHER]
    assert _baseline(fresh)[OTHER] == "e" * 40
    assert _run_json(fresh)["adopted_provenance"] == {PRED: {KEPT: out["provenance"][KEPT]}}


def test_only_pinned_refuses_a_pin_whose_live_blob_differs_and_credits_nothing(root):
    _file(root, KEPT, "x = 1\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _pred_manifest(pred, {KEPT: None}, [KEPT])
    out = apw.adopt_predecessor_work(root, FRESH, PRED, {KEPT: "0" * 40}, True)
    assert out["applied"] is False and out["adopted"] == [] and list(out["refused"]) == [KEPT]
    assert _baseline(fresh)[KEPT] == "f" * 40 and "adopted_from" not in _run_json(fresh)


def test_only_pinned_credits_exact_evicted_evidence_without_a_manifest(root):
    owned = _file(root, KEPT, "owned\n")
    wrong_pin = _file(root, "wrong-pin.txt", "foreign\n")
    _file(root, "rewritten.txt", "foreign\n")
    _file(root, "drift.txt", "unrelated drift\n")
    _file(root, "unpinned.txt", "owned\n")
    kept_only = _file(root, OTHER, "kept only\n")
    fresh, pred = _fresh(root, baseline={"drift.txt": "f" * 40}), _pred(root, {OTHER: kept_only})
    (pred / "run.json").unlink()
    (pred / "run-stage.json").unlink()
    (pred / "evicted.json").write_text(json.dumps({
        path: {"blob": owned, "head": None}
        for path in (KEPT, "wrong-pin.txt", "rewritten.txt", "absent.txt", "drift.txt", "unpinned.txt")
    }), encoding="utf-8")

    out = apw._handler({"run_id": FRESH, "predecessor": PRED, "only_pinned": True, "blobs": {
        KEPT: owned, "wrong-pin.txt": wrong_pin, "rewritten.txt": owned, "absent.txt": owned, OTHER: kept_only,
    }}, repo_root=root)

    assert out["ok"] and out["applied"] and out["adopted"] == [KEPT]
    assert set(out["refused"]) == {"wrong-pin.txt", "rewritten.txt", "absent.txt", OTHER}
    assert "recorded" in out["refused"]["wrong-pin.txt"]
    assert "live blob" in out["refused"]["rewritten.txt"]
    assert "absent" in out["refused"]["absent.txt"]
    assert "evicted.json" in out["refused"][OTHER]
    assert out["provenance"] == {KEPT: "evicted.json"}
    assert _baseline(fresh) == {"drift.txt": "f" * 40, KEPT: None}
    assert _run_json(fresh)["adopted_from"] == [PRED]
    assert _run_json(fresh)["adopted_provenance"] == {PRED: {KEPT: "evicted.json"}}


@pytest.mark.parametrize("manifest_text", [None, "{not json", '{"rows": [], "write_baseline": {}}'])
def test_only_pinned_all_refused_leaves_receiving_records_intact(root, manifest_text):
    owned = _file(root, KEPT, "owned\n")
    fresh, pred = _fresh(root), _pred(root, {})
    _evicted(pred, KEPT, owned)
    pin = "0" * 40 if manifest_text is None else owned
    if manifest_text is not None:
        (pred / "manifest.json").write_text(manifest_text, encoding="utf-8")
    records = [fresh / "manifest.json", fresh / "run.json"]
    before = [path.read_bytes() for path in records]

    out = apw._handler({"run_id": FRESH, "predecessor": PRED, "only_pinned": True, "blobs": {KEPT: pin}},
                       repo_root=root)

    assert out["ok"] and not out["applied"] and out["adopted"] == []
    assert set(out["refused"]) == {KEPT} and "provenance" not in out
    if manifest_text is not None:
        assert "manifest" in out["refused"][KEPT]
    assert [path.read_bytes() for path in records] == before


@pytest.mark.parametrize("sizing, status, stage, reason", [
    (SIZING, None, "staged", "still running"),
    (SIZING, "halted", "staged", "evicted pins require a terminal predecessor"),
    (SIZING, "resumed", "staged", "resumed"),
    (SIZING, "halted", "landed", "landed"),
    ("state/sizings/predecessor.yaml", None, "staged", "still running"),
    ("state/sizings/predecessor.yaml", "halted", "halted", "not " + SIZING),
    ("", "halted", "halted", "binds none"),
])
def test_evicted_pins_require_terminal_same_sizing_lineage(root, sizing, status, stage, reason):
    owned = _file(root, KEPT, "owned\n")
    fresh = _fresh(root)
    pred = _pred(root, {}, sizing=sizing, status=status, stage=stage)
    _evicted(pred, KEPT, owned)

    out = apw._handler({"run_id": FRESH, "predecessor": PRED, "only_pinned": True, "blobs": {KEPT: owned}},
                       repo_root=root)

    assert not out["ok"] and reason in out["error"]
    assert "adopted_from" not in _run_json(fresh) and _baseline(fresh)[KEPT] == "f" * 40


def test_only_pinned_without_blobs_is_refused(root):
    fresh, _ = _fresh(root), _pred(root, {})
    for blobs in (None, {}):
        out = apw.adopt_predecessor_work(root, FRESH, PRED, blobs, True)
        assert out["ok"] is False and "only_pinned" in out["error"]
    assert "adopted_from" not in _run_json(fresh)


def test_a_non_boolean_only_pinned_is_refused_not_downgraded_to_the_weaker_rule(root):
    fresh, _ = _fresh(root), _pred(root, {})
    out = apw._handler({"run_id": FRESH, "predecessor": PRED, "only_pinned": "true", "blobs": {KEPT: "1" * 40}}, repo_root=root)
    assert "only_pinned" in out["error"] and "adopted_from" not in _run_json(fresh)


def test_adoption_and_vouch_gate_keep_stage_receipt_matching_manifest(root):
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt

    fp = _file(root, KEPT, "x = 1\n")
    fresh, _ = _fresh(root), _pred(root, {KEPT: fp})
    assert ask_stage_receipt.partial(fresh) is True
    ask_stage_receipt.vouch_gate(root, fresh)
    assert ask_stage_receipt.partial(fresh) is False
    out = apw.adopt_predecessor_work(root, FRESH, PRED)
    assert out["applied"] is True and out["adopted"] == [KEPT]
    assert ask_stage_receipt.partial(fresh) is False

