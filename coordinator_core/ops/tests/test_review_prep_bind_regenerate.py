"""review_prep_bind.regenerate: a halted run's withheld record is rewritten from the frozen snapshot blobs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep_bind as rpb
from coordinator_core.testing import git_setup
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


def test_other_halted_keys_unchanged(tmp_path):
    d = _stage(tmp_path)
    before = json.loads((d / "halted.json").read_text(encoding="utf-8"))
    assert rpb.regenerate(tmp_path, RUN)["ok"] is True
    after = json.loads((d / "halted.json").read_text(encoding="utf-8"))
    # Every write of the marker stamps its own time.
    assert after["halted_at"]
    loose = {"run_artifacts", "test_leg", "unclaimed_reason", "halted_at"}
    for key in (set(before) | set(after)) - loose:
        assert before.get(key) == after.get(key), key
    assert {k: v for k, v in after["run_artifacts"].items() if k != "withheld"} == {"other": 1}


def test_adjacent_prefix_name_is_not_a_verdict(tmp_path):
    d = _stage(tmp_path, verdict=None)
    share = Path(share_dir(str(tmp_path), "sess"))
    (share / f"{PREFIX}extra.md").write_text("---\nverdict: PASS\n---\n\nbody\n", encoding="utf-8")
    before = (d / "halted.json").read_bytes()
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "no review verdict" in r["refusal"]
    assert (d / "halted.json").read_bytes() == before


def test_manifest_path_outside_the_repo_is_ignored(tmp_path):
    d = _stage(tmp_path)
    outside = tmp_path.parent / "outside-manifest.json"
    outside.write_text(json.dumps({"files": {}}), encoding="utf-8")
    bind_path = d / rpb.FROZEN_BIND_FILE
    bind = json.loads(bind_path.read_text(encoding="utf-8"))
    bind["pre_review_manifest"] = "../" + outside.name
    bind_path.write_text(json.dumps(bind), encoding="utf-8")
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is True, r
    prints = json.loads((d / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    assert prints["src/a.py"] == blob_sha(FROZEN["src/a.py"])


def test_no_verdict_refused_and_record_byte_identical(tmp_path):
    d = _stage(tmp_path, verdict=None)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    index_before = halted_withheld_index.entries(tmp_path)[RUN]
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "no review verdict" in r["refusal"]
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before
    assert halted_withheld_index.entries(tmp_path)[RUN] == index_before


@pytest.mark.parametrize("verdict", ["OK", "WARN"])
def test_reviewer_ok_and_warn_verdicts_pass(tmp_path, verdict):
    _stage(tmp_path, verdict=verdict)
    assert rpb.regenerate(tmp_path, RUN)["ok"] is True


def test_sidecar_older_than_the_frozen_snapshot_is_not_a_verdict(tmp_path):
    import os

    d = _stage(tmp_path)
    share = Path(share_dir(str(tmp_path), "sess"))
    manifest = pre_review_dir(share, PREFIX) / "manifest.json"
    old = manifest.stat().st_mtime - 100
    os.utime(share / f"{PREFIX}-g1-prep.review.md", (old, old))
    before = (d / "halted.json").read_bytes()
    r = rpb.regenerate(tmp_path, RUN)
    assert r["ok"] is False and "no review verdict" in r["refusal"]
    assert (d / "halted.json").read_bytes() == before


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


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_stale_record_bound_through_review_prep_matches_frozen_blobs(tmp_path):
    """R1: bind explicit-path slices through review.prep, then regenerate from the frozen blobs."""
    import subprocess

    from coordinator_core.ops import review_prep as rp
    from coordinator_core.win_portability import no_console_creationflags

    flags = no_console_creationflags()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "T"],
        ["config", "core.longpaths", "true"],
    ):
        git_setup.run(
            ["git", "-C", str(tmp_path), *args], capture_output=True, text=True, check=True, **flags,
        )
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    (tmp_path / "seed.py").write_text("x = 1\n", encoding="utf-8")
    git_setup.run(
        ["git", "-C", str(tmp_path), "add", "-A"], capture_output=True, text=True, check=True, **flags,
    )
    git_setup.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"],
        capture_output=True, text=True, check=True, **flags,
    )

    run = "ask-regen-r1"
    declared, added = "src/a.py", "src/added.py"
    d = record_dir(tmp_path, run)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(
        json.dumps({"review_declared_paths": [declared]}), encoding="utf-8",
    )
    (d / "halted.json").write_text(json.dumps({
        "status": "halted", "sizing_rel": "state/sizings/s.yaml",
        "run_artifacts": {"withheld": {declared: "edited"}, "other": 1},
    }), encoding="utf-8")
    (d / WITHHELD_PRINTS_FILE).write_text(json.dumps({declared: STALE}), encoding="utf-8")
    halted_withheld_index.add_run(
        tmp_path, run, [declared], sizing_rel="state/sizings/s.yaml", prints={declared: STALE},
    )
    (d / "add_writes.jsonl").write_text(
        json.dumps({"chunk": "C2", "path": added, "reason": "r", "witness": "sess"}) + "\n",
        encoding="utf-8",
    )
    for rel, text in ((declared, "v = 1\n"), (added, "v = 2\n")):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    base = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True, **flags,
    ).stdout.strip()
    reply = rp._handler({
        "base": base, "plan_path": "docs/plans/p.md", "worktree": True, "session_id": "sess-own",
        "bind_run_id": run, "paths": [declared, added],
    }, tmp_path)
    assert reply.get("error") is None, reply
    manifest = tmp_path / reply["pre_review_manifest"]
    files = json.loads(manifest.read_text(encoding="utf-8"))["files"]
    want = {rel: blob_sha((manifest.parent / digest).read_bytes()) for rel, digest in files.items()}
    prefix = json.loads((d / rpb.FROZEN_BIND_FILE).read_text(encoding="utf-8"))["slice_prefix"]
    share = Path(share_dir(str(tmp_path), "sess-own"))
    (share / f"{prefix}-g1-prep.review.md").write_text("---\nverdict: PASS\n---\n\nbody\n", encoding="utf-8")
    (tmp_path / declared).write_bytes(b"mutated after the freeze\n")
    regen = rp._handler({"bind_run_id": run, "regenerate": True}, tmp_path)
    assert regen.get("ok") is True, regen
    marker = json.loads((d / "halted.json").read_text(encoding="utf-8"))
    prints = json.loads((d / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    entry = halted_withheld_index.entries(tmp_path)[run]
    arts = marker["run_artifacts"]
    assert prints[declared] == want[declared] != blob_sha(b"mutated after the freeze\n")
    assert prints[added] == want[added]
    assert arts["withheld"][declared] == "edited" and arts["withheld"][added] == rpb.BOUND_REASON
    assert arts["other"] == 1
    assert set(entry.paths) == set(arts["withheld"]) and dict(entry.prints) == prints
