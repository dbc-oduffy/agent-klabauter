"""review.prep bind_run_id: explicit-path slices freeze under the halted run's prefix and record the bind."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import review_prep_bind as rpb
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
from coordinator_core.ops.tests.test_review_prep import _base, _git, _write, repo  # noqa: F401

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-bind-m1"
DECLARED = ["a/one.py"]
ADDED = "a/added.py"


def _stage(repo: Path, status: str = "halted") -> Path:
    d = record_dir(repo, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"review_declared_paths": DECLARED}), encoding="utf-8")
    (d / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    (d / "add_writes.jsonl").write_text(
        json.dumps({"chunk": "C1", "path": ADDED, "reason": "r", "witness": "sess"}) + "\n", encoding="utf-8"
    )
    return d


def _params(repo: Path, **kw) -> dict:
    return {
        "base": _base(repo), "plan_path": "docs/plans/p.md", "worktree": True, "session_id": "sess-own",
        "bind_run_id": RUN, **kw,
    }


def test_bind_freezes_under_the_run_prefix_and_records_the_bind(repo):
    _write(repo, [*DECLARED, ADDED], 3)
    d = _stage(repo)
    reply = rp._handler(_params(repo, paths=[*DECLARED, ADDED]), repo)
    assert reply["error"] is None and reply["slices"]
    assert reply["verdict"] == "single-reviewer-ok"
    assert [s["id"] for s in reply["slices"]] == ["whole-diff"]
    prefix = run_prep_slice_prefix(RUN, _base(repo))
    assert Path(reply["whole_diff_path"]).name.startswith(prefix)
    assert Path(reply["sidecar_path"]).name.startswith(prefix)
    bind = json.loads((d / rpb.FROZEN_BIND_FILE).read_text(encoding="utf-8"))
    assert bind["slice_prefix"] == prefix and bind["base"] == _base(repo)
    assert bind["paths"] == sorted([*DECLARED, ADDED]) and bind["added"] == [ADDED]
    assert bind["pre_review_manifest"] == reply["pre_review_manifest"]
    assert (repo / bind["pre_review_manifest"]).is_file()


def _unreferenced_commit(repo: Path, parent: str, content: str) -> str:
    """A commit on ``parent`` writing ``content`` to DECLARED[0], reachable from no ref; index and HEAD are left as they were."""
    (repo / DECLARED[0]).parent.mkdir(parents=True, exist_ok=True)
    (repo / DECLARED[0]).write_text(content, encoding="utf-8")
    _git(repo, "add", DECLARED[0])
    tree = _git(repo, "write-tree").strip()
    sha = _git(repo, "commit-tree", tree, "-p", parent, "-m", "unreferenced").strip()
    _git(repo, "reset", "-q")
    return sha


def test_bind_with_head_freezes_head_blobs_and_persists_head_and_run(repo):
    init = _base(repo)
    base = _unreferenced_commit(repo, init, "v = 1\n")
    head = _unreferenced_commit(repo, base, "v = 1\nw = 2\n")
    dirty = "v = 999\n" * 4
    (repo / DECLARED[0]).write_text(dirty, encoding="utf-8")
    _stage(repo)
    assert _git(repo, "rev-parse", "HEAD").strip() == init
    assert not _git(repo, "branch", "--contains", head).strip()

    params = _params(repo, paths=DECLARED, base=base, head=head)
    params.pop("worktree")
    assert "slice_prefix" not in params
    reply = rp._handler(params, repo)

    assert reply["error"] is None
    head_sha = hashlib.sha256(b"v = 1\nw = 2\n").hexdigest()
    assert reply["reviewed_sha256"] == {DECLARED[0]: head_sha}
    assert head_sha != hashlib.sha256(dirty.encode("utf-8")).hexdigest()
    manifest = json.loads((repo / reply["pre_review_manifest"]).read_text(encoding="utf-8"))
    assert manifest["head"] == head and manifest["bind_run_id"] == RUN and manifest["base"] == base
    assert manifest["files"] == {DECLARED[0]: head_sha}
    diff = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert "+w = 2" in diff and "v = 999" not in diff


def test_non_bind_range_manifest_keeps_the_tree_head_and_no_run(repo):
    init = _base(repo)
    head = _unreferenced_commit(repo, init, "v = 1\n")
    reply = rp._handler(
        {"base": init, "head": head, "paths": DECLARED, "plan_path": "docs/plans/p.md", "slice_prefix": "prep-plain-r",
         "session_id": "sess-own"},
        repo,
    )
    assert reply["error"] is None
    manifest = json.loads((repo / reply["pre_review_manifest"]).read_text(encoding="utf-8"))
    assert manifest["head"] == init and "bind_run_id" not in manifest


def test_partitioned_bind_slice_ids_start_with_the_run_prefix(repo):
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    d = record_dir(repo, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"review_declared_paths": rels}), encoding="utf-8")
    (d / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    reply = rp._handler(_params(repo, paths=rels), repo)
    prefix = run_prep_slice_prefix(RUN, _base(repo))
    assert reply["error"] is None and reply["verdict"] == "PARTITION-MANDATORY"
    assert reply["slices"] and all(s["id"].startswith(prefix + "-") for s in reply["slices"])
    bind = json.loads((d / rpb.FROZEN_BIND_FILE).read_text(encoding="utf-8"))
    assert bind["slice_prefix"] == prefix and bind["paths"] == sorted(rels)


def test_undeclared_path_refused_and_nothing_written(repo):
    _write(repo, [*DECLARED, "a/other.py"], 3)
    d = _stage(repo)
    reply = rp._handler(_params(repo, paths=[*DECLARED, "a/other.py"]), repo)
    assert reply["slices"] == [] and "a/other.py" in reply["error"]
    assert not (d / rpb.FROZEN_BIND_FILE).exists()


def test_non_halted_run_refused(repo):
    _write(repo, DECLARED, 3)
    d = _stage(repo, status="running")
    reply = rp._handler(_params(repo, paths=DECLARED), repo)
    assert reply["slices"] == [] and f"run {RUN} is not halted" in reply["error"]
    assert not (d / rpb.FROZEN_BIND_FILE).exists()


@pytest.mark.parametrize(
    "extra",
    [{"run_id": RUN}, {"leg": True}, {"bind_run_id": ""}, {"bind_run_id": 7}],
    ids=["run_id", "leg", "empty", "non-string"],
)
def test_malformed_bind_calls_refused(repo, extra):
    _write(repo, DECLARED, 3)
    d = _stage(repo)
    reply = rp._handler(_params(repo, paths=DECLARED, **extra), repo)
    assert reply["slices"] == [] and reply["error"]
    assert not (d / rpb.FROZEN_BIND_FILE).exists()


def test_bind_requires_paths_and_a_sha_base(repo):
    _write(repo, DECLARED, 3)
    _stage(repo)
    assert "paths" in rp._handler(_params(repo), repo)["error"]
    assert "base" in rp._handler({**_params(repo, paths=DECLARED), "base": "HEAD"}, repo)["error"]


def test_regenerate_delegates_without_paths_or_base(repo, monkeypatch):
    seen = []
    monkeypatch.setattr(rpb, "regenerate", lambda root, run: seen.append((Path(root), run)) or {"ok": True})
    reply = rp._handler({"bind_run_id": RUN, "regenerate": True}, repo)
    assert reply == {"ok": True} and seen == [(repo, RUN)]


def test_plain_paths_and_run_id_modes_unchanged(repo):
    _write(repo, DECLARED, 3)
    d = _stage(repo)
    plain = rp._handler({**_params(repo, paths=DECLARED), "slice_prefix": "prep-plain"} | {"bind_run_id": None}, repo)
    assert plain["error"] is None and plain["slices"]
    assert not (d / rpb.FROZEN_BIND_FILE).exists()
    both = rp._handler({"paths": DECLARED, "run_id": RUN, "base": _base(repo), "worktree": True}, repo)
    assert "exactly one of paths or run_id" in both["error"]
