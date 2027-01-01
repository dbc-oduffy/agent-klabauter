"""A product landing and a halt landing refuse a .py importing a worktree-only module before commit_paths."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import hand_edit_record, landing_integrity
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as halt
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import repo as halt_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


# external-constraint: only a failing-test `review_blocked` halt lands product; any other commits records only.
LANDS_OWN_SET = {"halted": "review_blocked", "blocker": "failing_test", "reason": "a test is red"}
_prod_land = prod._land


def _land(root, **extra) -> dict:
    return _prod_land(root, **{"inline_review": reviewed(), **extra})

REASON = landing_integrity.IMPORT_CLOSURE_UNTRACKED
IMPORTER = "from wt_pkg.mod import X\n"


def _author(root, rel: str, text: str) -> None:
    journaled_write(root, prod.RUN, rel, text)
    prod._author(root, rel, text)


def _halt_chunks(root, chunks: dict) -> None:
    for paths in chunks.values():
        for p in paths:
            journaled_write(root, halt.RUN, p, f"{p} = 1\n")
    halt._chunks(root, chunks)


def _worktree_only_module(root) -> None:
    (root / "wt_pkg").mkdir(exist_ok=True)
    (root / "wt_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "wt_pkg" / "mod.py").write_text("X = 1\n", encoding="utf-8")


def _provenance_reasons(out: dict) -> list:
    return [e["reason"] for e in out.get("provenance") or []]


def test_product_landing_lands_and_records_the_import_closure_as_provenance(product_repo):
    _author(product_repo, "src/a.py", IMPORTER)
    _worktree_only_module(product_repo)
    prod._declare(product_repo, "src/a.py")
    prod._record_dir(product_repo)

    out = _land(product_repo)

    assert out["committed"] is True, out
    assert out.get("refused") is None, out
    assert REASON in _provenance_reasons(out), out
    assert "src/a.py" in prod._tree(product_repo)
    entry = next(e for e in out["provenance"] if e["reason"] == REASON)
    assert entry["importer"] == "src/a.py", entry
    assert entry["module"] == "wt_pkg.mod", entry


def test_provenance_entries_adds_importer_and_module_only_for_import_closure():
    F = landing_integrity.Finding
    out = landing_integrity.provenance_entries([
        F("a.py", REASON, "3: imports X from pkg.mod; pkg/mod.py is untracked"),
        F("b.py", "out-of-ask-hunks", "x"),
    ])
    assert (out[0]["importer"], out[0]["module"]) == ("a.py", "pkg.mod")
    assert "importer" not in out[1] and "module" not in out[1]


def test_product_landing_without_the_import_lands(product_repo):
    _author(product_repo, "src/a.py", "X = 1\n")
    _worktree_only_module(product_repo)
    prod._declare(product_repo, "src/a.py")
    prod._record_dir(product_repo)

    out = _land(product_repo)

    assert out["committed"] is True, out
    assert "src/a.py" in prod._tree(product_repo)


def test_halt_landing_withholds_the_importing_chunk_and_names_why(halt_repo):
    repo = halt_repo
    halt._record(repo)
    _halt_chunks(repo, {"C1": ["bad.py"], "C2": ["good.py"]})
    journaled_write(repo, halt.RUN, "bad.py", IMPORTER)
    _worktree_only_module(repo)

    out = halt._call(repo, LANDS_OWN_SET, **halt.PASSING)

    assert out["committed"] is False and out["holds"] == "records", out
    assert "import_closure" in out["left_out"]["bad.py"] and "wt_pkg.mod" in out["left_out"]["bad.py"], out
    assert set(out["rows_left"]) == {"C1", "C2"}, out
    assert not {"bad.py", "good.py"} & set(halt._names(repo, halt._sha(out))), out
    assert (repo / "bad.py").read_text(encoding="utf-8") == IMPORTER


def test_halt_landing_without_the_import_lands(halt_repo):
    repo = halt_repo
    halt._record(repo)
    _halt_chunks(repo, {"C1": ["bad.py"]})
    _worktree_only_module(repo)

    out = halt._call(repo, LANDS_OWN_SET, **halt.PASSING)

    assert out["committed"] is True, out
    assert "withheld" not in out
    assert "bad.py" in halt._names(repo, out["sha"])


def _seed_module_and_importer(root, importer_text: str) -> None:
    prod._write(root, "rp/__init__.py", "")
    prod._write(root, "rp/helper.py", "X = 1\n")
    prod._write(root, "rp/user.py", importer_text)
    prod._git(["add", "."], root)
    prod._git(["commit", "-q", "-m", "seed module and importer"], root)


def _delete_module_leave_importer_dirty(root, importer_text: str) -> None:
    (root / "rp" / "helper.py").unlink()
    _author(root, "rp/user.py", importer_text + "# edited\n")
    prod._declare(root, "rp/helper.py", "rp/user.py")
    prod._record_dir(root)
    hand_edit_record.record_deletion(record_dir(root, prod.RUN), "rp/helper.py")


def test_product_landing_lands_a_deletion_a_residue_file_still_imports_and_records_it(product_repo):
    _seed_module_and_importer(product_repo, "from rp.helper import X\n")
    _delete_module_leave_importer_dirty(product_repo, "from rp.helper import X\n")

    out = _land(product_repo, withhold_paths=[{"path": "rp/user.py", "reason": "peer owns it"}])

    assert out["committed"] is True, out
    assert REASON in _provenance_reasons(out), out
    assert "rp/user.py" in str(out["provenance"]), out
    assert "rp/helper.py" in prod._tree(product_repo)


def test_product_landing_lands_a_deletion_no_residue_file_imports(product_repo):
    _seed_module_and_importer(product_repo, "Y = 2\n")
    _delete_module_leave_importer_dirty(product_repo, "Y = 2\n")

    out = _land(product_repo, withhold_paths=[{"path": "rp/user.py", "reason": "peer owns it"}])

    assert out["committed"] is True, out
    assert "rp/helper.py" in prod._tree(product_repo)


def _detector_raises(monkeypatch) -> None:
    from coordinator_core.authoring_leaks import import_closure

    def boom(*_a, **_k):
        raise RuntimeError("detector down")

    monkeypatch.setattr(import_closure, "detect", boom)


def test_product_landing_lands_when_the_detector_raises_and_records_it(product_repo, monkeypatch):
    _author(product_repo, "src/a.py", "X = 1\n")
    prod._declare(product_repo, "src/a.py")
    prod._record_dir(product_repo)
    _detector_raises(monkeypatch)

    out = _land(product_repo)

    assert out["committed"] is True, out
    assert REASON in _provenance_reasons(out), out


def test_halt_landing_withholds_every_chunk_when_the_detector_raises(halt_repo, monkeypatch):
    repo = halt_repo
    halt._record(repo)
    _halt_chunks(repo, {"C1": ["a.py"], "C2": ["b.py"]})
    _detector_raises(monkeypatch)

    out = halt._call(repo, LANDS_OWN_SET, **halt.PASSING)

    assert out["committed"] is False and out["holds"] == "records", out
    assert out["left_out"] == {"a.py": "closure-unjudged", "b.py": "closure-unjudged"}, out
    assert not {"a.py", "b.py"} & set(halt._names(repo, halt._sha(out))), out
