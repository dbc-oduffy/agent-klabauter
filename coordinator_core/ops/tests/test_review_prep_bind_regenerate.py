"""review_prep_bind.regenerate: a halted run's withheld record is rewritten from the frozen snapshot blobs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from coordinator_core.ops import review_prep_bind as rpb
from coordinator_core.ops.dispatch_emit import halted_withheld_index
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE
from coordinator_core.ops.pre_review_dir import pre_review_dir
from coordinator_core.session.machinery_paths import share_dir

RUN = "ask-regen1"
PREFIX = "manifest-ask-regen1-abcdef012345-prep"
FROZEN = {"src/a.py": b"frozen a\n", "src/added.py": b"frozen added\n"}
STALE = "0" * 40


def _stage(root: Path, *, verdict: str | None = "PASS", deleted: bool = False) -> Path:
    d = record_dir(root, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"review_declared_paths": ["src/a.py", "src/keep.py"]}), encoding="utf-8")
    (d / "halted.json").write_text(
        json.dumps({
            "status": "halted", "sizing_rel": "state/sizings/s.yaml",
            "run_artifacts": {"withheld": {"src/a.py": "edited", "src/keep.py": "edited"}, "other": 1},
        }),
        encoding="utf-8",
    )
    (d / WITHHELD_PRINTS_FILE).write_text(json.dumps({"src/a.py": STALE, "src/keep.py": "k" * 40}), encoding="utf-8")
    halted_withheld_index.add_run(
        root, RUN, ["src/a.py", "src/keep.py"], sizing_rel="state/sizings/s.yaml",
        prints={"src/a.py": STALE, "src/keep.py": "k" * 40},
    )
    share = Path(share_dir(str(root), "sess"))
    snap = pre_review_dir(share, PREFIX)
    snap.mkdir(parents=True)
    files = {}
    for rel, data in FROZEN.items():
        digest = hashlib.sha256(data).hexdigest()
        (snap / digest).write_bytes(data)
        files[rel] = digest
    if deleted:
        files.pop("src/a.py")
    (snap / "manifest.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    if verdict is not None:
        (share / f"{PREFIX}-g1-prep.review.md").write_text(f"---\nverdict: {verdict}\n---\n\nbody\n", encoding="utf-8")
    rpb.record_bind(d, "abcdef012345" + "0" * 28, PREFIX, ["src/a.py", "src/added.py"], ["src/added.py"])
    return d


def _stores(root: Path, d: Path) -> tuple:
    marker = json.loads((d / "halted.json").read_text(encoding="utf-8"))
    prints = json.loads((d / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    entry = halted_withheld_index.entries(root)[RUN]
    return marker["run_artifacts"], prints, entry


def test_stale_record_ends_with_snapshot_blobs_in_all_three_stores(tmp_path):
    d = _stage(tmp_path)
    worktree = tmp_path / "src"
    worktree.mkdir()
    (worktree / "a.py").write_bytes(b"mutated after the freeze\n")
    want = {rel: blob_sha(data) for rel, data in FROZEN.items()}
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is True, r
    arts, prints, entry = _stores(tmp_path, d)
    assert set(arts["withheld"]) == {"src/a.py", "src/added.py", "src/keep.py"}
    assert arts["withheld"]["src/a.py"] == "edited" and arts["other"] == 1
    assert prints["src/a.py"] == want["src/a.py"] != blob_sha(b"mutated after the freeze\n")
    assert prints["src/added.py"] == want["src/added.py"] and prints["src/keep.py"] == "k" * 40
    assert set(entry.paths) == set(arts["withheld"]) and dict(entry.prints) == prints


def test_no_verdict_refused_and_record_byte_identical(tmp_path):
    d = _stage(tmp_path, verdict=None)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    index_before = halted_withheld_index.entries(tmp_path)[RUN]
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "no review verdict" in r["refusal"]
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before
    assert halted_withheld_index.entries(tmp_path)[RUN] == index_before


def test_non_pass_verdict_refused(tmp_path):
    d = _stage(tmp_path, verdict="REQUIRES_CHANGES")
    before = (d / "halted.json").read_bytes()
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "REQUIRES_CHANGES" in r["refusal"]
    assert (d / "halted.json").read_bytes() == before


def test_no_bind_recorded_refused(tmp_path):
    d = _stage(tmp_path)
    (d / rpb.FROZEN_BIND_FILE).unlink()
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and r["refusal"] == f"no bind recorded for run {RUN}"


def test_missing_snapshot_blob_refuses_whole_call(tmp_path):
    d = _stage(tmp_path)
    snap = pre_review_dir(Path(share_dir(str(tmp_path), "sess")), PREFIX)
    (snap / hashlib.sha256(FROZEN["src/added.py"]).hexdigest()).unlink()
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "src/added.py" in r["refusal"]
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before


def test_path_deleted_at_freeze_is_dropped(tmp_path):
    d = _stage(tmp_path, deleted=True)
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is True and r["dropped"] == ["src/a.py"]
    arts, prints, entry = _stores(tmp_path, d)
    assert set(arts["withheld"]) == {"src/added.py", "src/keep.py"}
    assert "src/a.py" not in prints and "src/a.py" not in entry.paths
