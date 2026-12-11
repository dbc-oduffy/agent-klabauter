"""review.prep bind_run_id: explicit-path slices freeze under the halted run's prefix and record the bind."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import review_prep_bind as rpb
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
from coordinator_core.ops.tests.test_review_prep import _base, _write, repo  # noqa: F401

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
    prefix = run_prep_slice_prefix(RUN, _base(repo))
    assert Path(reply["whole_diff_path"]).name.startswith(prefix)
    assert Path(reply["sidecar_path"]).name.startswith(prefix)
    bind = json.loads((d / rpb.FROZEN_BIND_FILE).read_text(encoding="utf-8"))
    assert bind["slice_prefix"] == prefix and bind["base"] == _base(repo)
    assert bind["paths"] == sorted([*DECLARED, ADDED]) and bind["added"] == [ADDED]
    assert bind["pre_review_manifest"] == reply["pre_review_manifest"]
    assert (repo / bind["pre_review_manifest"]).is_file()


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
