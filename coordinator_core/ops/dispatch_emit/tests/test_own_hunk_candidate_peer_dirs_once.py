"""`own_hunk_candidate._peer_dirs`: the recent-run listing of the record root is read once per call scope, not once per
landed path (a halted landing of N paths scanned a ~3000-dir `state/warp` N times)."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import co_tenant_owner, stranded_sibling
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc


def test_the_record_root_is_listed_once_across_every_path_of_a_landing(tmp_path, monkeypatch):
    calls: list = []

    def listing(base, exclude="", cap=0):
        calls.append(exclude)
        return [("peer-a", Path(base) / "peer-a")]

    monkeypatch.setattr(stranded_sibling, "recent_run_dirs", listing)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: ())

    with call_io_scope.call_io_scope():
        dirs = [ohc._peer_dirs(tmp_path, "run-x", f"pkg/m{i}.py") for i in range(25)]

    assert calls == ["run-x"]
    assert all(set(d) == {"peer-a"} for d in dirs)
