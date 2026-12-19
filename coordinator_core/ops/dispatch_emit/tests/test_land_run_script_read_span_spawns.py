"""The land_run.script_read-to-dirty_scan span spends no network spawn on a land ref behind its upstream: the land
fast-forwards to the tracking ref on disk, and `upstream_behind.check` still fetches by default."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_stamp_ancestry, upstream_behind
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401  (fixture)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _spy_git(monkeypatch: pytest.MonkeyPatch) -> list:
    argvs: list = []
    real = upstream_behind._git

    def spy(root, args, **kwargs):
        argvs.append(list(args))
        return real(root, args, **kwargs)

    monkeypatch.setattr(upstream_behind, "_git", spy)
    return argvs


def _behind_by_two(world) -> None:
    root, base = world
    origin = ub.give_upstream(root, base)
    ub.origin_advances(root, origin, base, "o0")
    ub.origin_advances(root, origin, base, "o1")


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    ub.git(root, "init", "-q")
    ub.git(root, "config", "core.autocrlf", "false")
    ub.commit(root, "seed")
    return root, tmp_path


def test_check_without_fetch_fast_forwards_on_the_tracking_ref_and_spawns_no_fetch(world, monkeypatch) -> None:
    _behind_by_two(world)
    argvs = _spy_git(monkeypatch)

    verdict = upstream_behind.check(world[0], fetch=False)

    assert verdict.state == upstream_behind.FAST_FORWARDED
    assert (world[0] / "o1").is_file()
    assert not [a for a in argvs if "fetch" in a], argvs
    assert [a for a in argvs if "merge" in a]


def test_check_fetches_by_default(world, monkeypatch) -> None:
    _behind_by_two(world)
    argvs = _spy_git(monkeypatch)

    assert upstream_behind.check(world[0]).state == upstream_behind.FAST_FORWARDED

    assert [a for a in argvs if "fetch" in a], argvs


def test_land_fast_forwards_a_behind_land_ref_without_a_fetch_spawn(product_repo, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(land_stamp_ancestry, "live_stamp_sha", lambda: None)
    origin = ub.give_upstream(product_repo, product_repo.parent)
    ub.origin_advances(product_repo, origin, product_repo.parent, "o0")
    ub.origin_advances(product_repo, origin, product_repo.parent, "o1")
    prod._author(product_repo, "src/a.py", "a = 1\n")
    prod._declare(product_repo, "src/a.py")
    prod._record_dir(product_repo)
    argvs = _spy_git(monkeypatch)

    out = prod._land(product_repo)

    assert out["committed"] is True, out
    assert (product_repo / "o1").is_file()
    assert not [a for a in argvs if "fetch" in a], argvs
    assert len(argvs) <= 2, argvs
