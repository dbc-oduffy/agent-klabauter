"""land_run never commits a test whose own product path the landing evicts."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests._git_fixture import head_before_record_commits, journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _no_new_red_clone_leg(monkeypatch) -> None:
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})


BASE = "ZERO = 'a'\n"
NEW = BASE + "ADDED = 'b'\n"
TEST_BASE = "def test_it():\n    assert True\n"
TEST_READS_OLD = "from pk import {mod}\n\n\ndef test_it():\n    assert {mod}.ZERO == 'a'\n"
HELPER_TEST = "from pk.tests import support\n\n\ndef test_it():\n    assert support.ZERO == 'a'\n"


def _head(repo) -> str:
    return prod._git(["rev-parse", "HEAD"], repo).strip()


def _seed(repo, *rels: str) -> None:
    prod._write(repo, "pk/__init__.py", "")
    prod._write(repo, "pk/tests/__init__.py", "")
    prod._write(repo, "pk/other.py", "x = 1\n")
    for rel in rels:
        prod._write(repo, rel, TEST_BASE if rel.rsplit("/", 1)[-1].startswith("test_") and "/tests/" in rel else BASE)
    prod._git(["add", "."], repo)
    prod._git(["commit", "-q", "-m", "seed pk"], repo)


def _own(repo, rel: str, text: str) -> None:
    (repo / rel).unlink(missing_ok=True)  # trap: a journaled insert at line 1 cannot replay; journal a whole write
    journaled_write(repo, prod.RUN, rel, text)
    prod._author(repo, rel, text)


def _withhold(path: str, on: bool, reason: str = "parked") -> dict:
    return {"withhold_paths": [{"path": path, "reason": reason}]} if on else {}


def _product_run(repo, product: str, mod: str, *, withhold: bool) -> dict:
    _seed(repo, product, "pk/tests/test_it.py")
    _own(repo, product, NEW)
    _own(repo, "pk/tests/test_it.py", TEST_READS_OLD.format(mod=mod))
    _own(repo, "pk/other.py", "x = 2\n")
    prod._declare(repo, product, "pk/tests/test_it.py", "pk/other.py")
    prod._record_dir(repo)
    return prod._land(repo, inline_review=reviewed(), **_withhold(product, withhold))


@pytest.mark.parametrize("product,mod", [("pk/test_m.py", "test_m"), ("pk/m.py", "m")])
def test_an_evicted_product_never_lands_its_test_alone(product_repo, product, mod) -> None:
    out = _product_run(product_repo, product, mod, withhold=True)

    assert out["committed"] is True and out.get("refused") is None, out
    tree = prod._tree(product_repo)
    assert "pk/other.py" in tree
    assert product not in tree and "pk/tests/test_it.py" not in tree
    assert out["withheld"]["pk/tests/test_it.py"] == f"{land_run.TEST_WITHOUT_SOURCE}: {product}", out


@pytest.mark.parametrize("product,mod", [("pk/test_m.py", "test_m"), ("pk/m.py", "m")])
def test_a_product_that_lands_keeps_its_test(product_repo, product, mod) -> None:
    out = _product_run(product_repo, product, mod, withhold=False)

    assert out["committed"] is True, out
    assert {product, "pk/tests/test_it.py", "pk/other.py"} <= set(prod._tree(product_repo))
    assert "pk/tests/test_it.py" not in (out.get("withheld") or {})


def _helper_run(repo, *, withhold: bool, heads: list | None = None, reason: str = "parked") -> dict:
    _seed(repo, "pk/tests/support.py", "pk/tests/test_it.py")
    if heads is not None:
        heads.append(_head(repo))
    _own(repo, "pk/tests/support.py", NEW)
    _own(repo, "pk/tests/test_it.py", HELPER_TEST)
    prod._declare(repo, "pk/tests/support.py", "pk/tests/test_it.py")
    prod._record_dir(repo)
    return prod._land(repo, inline_review=reviewed(), **_withhold("pk/tests/support.py", withhold, reason))


def test_a_landed_test_importing_an_evicted_own_path_is_refused_naming_it(product_repo) -> None:
    heads: list = []
    out = _helper_run(product_repo, withhold=True, heads=heads)

    assert out["committed"] is False and out["sha"] is None, out
    assert out["refused"] == land_run.TEST_PRODUCT_EVICTED, out
    assert out["paths"] == ["pk/tests/support.py"], out
    assert "pk/tests/support.py" in out["error"] and "pk/tests/test_it.py" in out["error"], out
    assert {e["path"] for e in out["integrity"]} == {"pk/tests/test_it.py"}, out
    assert head_before_record_commits(product_repo) == heads[0]


def test_the_same_import_lands_when_the_own_path_lands_with_it(product_repo) -> None:
    out = _helper_run(product_repo, withhold=False)

    assert out["committed"] is True and out.get("refused") is None, out
    assert {"pk/tests/support.py", "pk/tests/test_it.py"} <= set(prod._tree(product_repo))


@pytest.mark.parametrize("reason", ["never-commit", "sibling-repo"])
def test_an_eviction_that_is_not_a_loss_does_not_refuse_the_importer(product_repo, monkeypatch, reason) -> None:
    target = "pk/tests/support.py"
    if reason == "never-commit":
        monkeypatch.setattr("coordinator_core.ops.ceremony.commit_gates.is_never_commit", lambda p: p == target)
    else:
        monkeypatch.setattr(
            "coordinator_core.ops.dispatch_emit.cross_repo_write_refusal.sibling_write",
            lambda p, root: "other-repo" if p == target else None,
        )
    assert reason in land_run._EVICTION_NOT_A_LOSS

    out = _helper_run(product_repo, withhold=False)

    assert out.get("refused") != land_run.TEST_PRODUCT_EVICTED, out


def test_a_test_importing_a_dropped_test_is_dropped_in_a_later_round(tmp_path) -> None:
    for rel, text in {
        "pk/__init__.py": "",
        "pk/tests/__init__.py": "",
        "pk/m.py": "ZERO = 'a'\n",
        "pk/tests/test_a.py": "from pk import m\n",
        "pk/tests/test_b.py": "from pk.tests import test_a\n",
        "pk/tests/test_c.py": "x = 1\n",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    paths = ["pk/tests/test_a.py", "pk/tests/test_b.py", "pk/tests/test_c.py"]

    out = land_run._tests_dropped_to_fixpoint(tmp_path, paths, set(), {}, {"pk/m.py"})

    assert set(out) == {"pk/tests/test_a.py", "pk/tests/test_b.py"}, out
    assert out["pk/tests/test_b.py"] == f"{land_run.TEST_WITHOUT_SOURCE}: pk/tests/test_a.py", out
