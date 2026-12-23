"""booted_warm_engine teardown stops every server of its clone, a detached one included, before deleting the clone."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from coordinator_core.benchmarks import isolated_clone as ic
from coordinator_core.warm import breadcrumb, pair_stop


class _Exited:
    def poll(self) -> int:
        return 0


@pytest.mark.parametrize("raise_inside", [False, True])
def test_teardown_stops_the_clones_servers_while_the_clone_still_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raise_inside: bool
) -> None:
    parent = tmp_path / "clone-parent"
    root = parent / "clone"
    crumbs = [{"pid": 4242}]
    stopped: list = []
    monkeypatch.setattr(ic, "mkdtemp_for_clone", lambda *a, **k: parent)
    monkeypatch.setattr(ic, "clone_engine", lambda source, dest, **k: dest.mkdir(parents=True))
    monkeypatch.setattr(ic, "spawn_clone_server", lambda dest: (_Exited(), None))
    monkeypatch.setattr(ic, "reap_processes_under", lambda r: ic.Reaped())
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda **k: crumbs.pop() if crumbs else None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda **k: tmp_path / "svc")
    monkeypatch.setattr(pair_stop, "stop_warm_pair", lambda r, **k: stopped.append((Path(r), Path(r).is_dir())))

    expected = pytest.raises(RuntimeError, match="body failed") if raise_inside else contextlib.nullcontext()
    with expected:
        with ic.booted_warm_engine(tmp_path, prefix="x-", entrypoint="e", label="l"):
            if raise_inside:
                raise RuntimeError("body failed")

    assert stopped == [(root, True)]
    assert not parent.exists()
