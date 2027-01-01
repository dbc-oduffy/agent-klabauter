"""The fire (`dispatch.ask_gate`) and land (`dispatch.land_run`) handlers proceed past a diverged land ref, flagging it and merging nothing, with `upstream_behind.check` unstubbed."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import (  # noqa: F401  (repo is a fixture)
    _base,
    _fire,
    _land_ref_refusal,
    _upstream_world,
    repo as gate_repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run import _upstream_land
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401  (fixture)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _local_commit(repo, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8", newline="\n")
    ub.git(repo, "add", name)
    ub.git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", f"local {name}")


def _identity(repo) -> None:
    ub.git(repo, "config", "user.email", "t@example.com")
    ub.git(repo, "config", "user.name", "t")


def test_fire_with_a_run_id_flags_a_clean_diverged_land_ref_and_merges_nothing(gate_repo) -> None:
    repo = gate_repo
    ub_mod, origin = _upstream_world(repo)
    _identity(repo)
    _local_commit(repo, "mine.txt", "mine\n")
    ub_mod.origin_advances(repo, origin, _base(repo), "theirs.txt")
    head = ub.git(repo, "rev-parse", "HEAD")

    out = _fire(repo)

    assert _land_ref_refusal(out) == "", out
    assert out["land_ref"]["state"] == "diverged" and "1 ahead of and 1 behind" in out["land_ref"]["verdict"], out
    assert ub.git(repo, "rev-parse", "HEAD") == head


def test_fire_with_a_run_id_flags_a_conflicting_diverged_land_ref_without_refusing(gate_repo) -> None:
    repo = gate_repo
    ub_mod, origin = _upstream_world(repo)
    _identity(repo)
    _local_commit(repo, "o1", "local clash\n")
    ub_mod.origin_advances(repo, origin, _base(repo), "o1")
    head = ub.git(repo, "rev-parse", "HEAD")

    out = _fire(repo)

    assert _land_ref_refusal(out) == "", out
    assert out["land_ref"]["state"] == "diverged" and "1 ahead of and 1 behind" in out["land_ref"]["verdict"], out
    assert ub.git(repo, "rev-parse", "HEAD") == head


def test_land_commits_on_a_clean_diverged_land_ref_and_merges_nothing(product_repo, monkeypatch) -> None:
    out = _upstream_land(product_repo, monkeypatch, local=1, remote=1)

    assert out["committed"] is True and out["refused"] is None, out
    assert out["land_ref"]["state"] == "diverged", out
    assert (product_repo / "local-0").is_file() and not (product_repo / "o0").exists()


def test_land_commits_on_a_conflicting_diverged_land_ref_and_flags_it(product_repo, monkeypatch) -> None:
    out = _upstream_land(product_repo, monkeypatch, local=1, remote=1, clash=True)

    assert out["committed"] is True and out["refused"] is None, out
    assert "1 ahead of and 1 behind" in out["land_ref"]["verdict"], out
    assert (product_repo / "o0").read_text(encoding="utf-8") == "local clash\n"


def test_a_refire_after_the_land_ref_catches_up_re_checks_it_live_and_drops_the_flag(gate_repo) -> None:
    repo = gate_repo
    ub_mod, origin = _upstream_world(repo)
    _identity(repo)
    _local_commit(repo, "o1", "local clash\n")
    ub_mod.origin_advances(repo, origin, _base(repo), "o1")

    flagged = _fire(repo)
    assert flagged["land_ref"]["state"] == "diverged", flagged

    ub.git(repo, "reset", "-q", "--hard", "@{u}")
    upstream = ub.git(repo, "rev-parse", "@{u}")

    refired = _fire(repo)

    assert _land_ref_refusal(refired) == "", refired
    assert not refired.get("land_ref") and "ahead of and" not in str(refired), refired
    assert ub.git(repo, "rev-parse", "HEAD") == upstream
