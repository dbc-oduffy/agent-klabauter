"""verify_remainder: import closure inline, export retest through the detached child's verdict."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_remainder_contract as c
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_remainder_verify as v

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

RUN = "run-c2"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _w(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _w(root, "cc/__init__.py", "")
    _w(root, "cc/mod.py", "X = 1\n")
    _w(root, "scratch/.keep", "")
    _git(root, "add", "cc")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _base_export(root: Path) -> None:
    """The run's base export: the tree of the base commit, plus the run-base record."""
    warp = root / "scratch" / "warp" / RUN
    base = warp / v.BASE_EXPORT_NAME
    shutil.copytree(root / "cc", base / "cc")
    (warp / "run-base").write_text(_git(root, "rev-parse", "HEAD"), encoding="utf-8")


def _no_spawn(*_a, **_k):
    pytest.fail("must not spawn")


def test_untracked_importer_yields_import_closure_open(repo):
    _w(repo, "cc/gm/__init__.py", "")
    _w(repo, "cc/gm/rec.py", "Y = 1\n")
    _w(repo, "cc/guard.py", "def f():\n    from cc.gm.rec import Y\n    return Y\n")
    out = v.verify_remainder(repo, RUN, ["cc/guard.py"], spawn=_no_spawn)
    assert out["refused"] == c.REFUSED_IMPORT_CLOSURE_OPEN
    assert out["closure_open"] and "cc/guard.py" in out["closure_open"][0]


def test_closed_importer_without_tests_passes_without_a_child(repo):
    _w(repo, "cc/guard.py", "from cc.mod import X\n")
    out = v.verify_remainder(repo, RUN, ["cc/guard.py"], spawn=_no_spawn)
    assert "refused" not in out and out["retest"]["status"] == "no-tests"


def test_no_base_export_refuses_and_spawns_nothing(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    out = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)
    assert out["refused"] == c.REFUSED_NO_BASE_EXPORT
    assert not v.verdict_path(repo, RUN).exists()


def test_no_verdict_spawns_the_child_once_and_refuses_pending(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _base_export(repo)
    calls: list = []

    def spawn(engine, script, argv, **kw):
        calls.append((script, argv))
        return True

    first = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=spawn)
    again = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)
    assert first["refused"] == again["refused"] == c.REFUSED_RETEST_PENDING
    assert len(calls) == 1 and calls[0][0].endswith("land_remainder_verify.py")
    assert "--child" in calls[0][1] and "cc/test_mod.py" in calls[0][1]


def test_spawn_failure_is_refused_not_pending(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _base_export(repo)
    out = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=lambda *a, **k: False)
    assert out["refused"] == c.REFUSED_RETEST_FAILED
    assert out["retest"]["status"] == "error"


def test_failing_test_in_the_export_yields_retest_failed(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    assert False\n")
    _base_export(repo)
    code = v.run_child(repo, RUN, ["cc/test_mod.py"], run_pass=lambda *a: ("fail", "", [1], True))
    assert code == 1
    out = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)
    assert out["refused"] == c.REFUSED_RETEST_FAILED and out["retest"]["status"] == "fail"
    assert not (repo / "scratch" / "warp" / RUN / "export").exists()


def test_passing_verdict_admits_and_changed_bytes_void_it(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _base_export(repo)
    seen: list = []

    def run_pass(run, export_root, tests, log, deadline):
        seen.append((Path(export_root) / tests[0]).read_text(encoding="utf-8"))
        return "pass", "", [0], True

    assert v.run_child(repo, RUN, ["cc/test_mod.py"], run_pass=run_pass) == 0
    assert seen == ["def test_a():\n    pass\n"]
    ok = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)
    assert "refused" not in ok and ok["retest"]["status"] == "pass"

    _w(repo, "cc/test_mod.py", "def test_a():\n    assert 1\n")
    assert v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)["refused"] == c.REFUSED_NO_BASE_EXPORT
    (repo / "scratch" / "warp" / RUN / "run-base").unlink()
    _base_export(repo)
    calls: list = []
    stale = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=lambda *a, **k: calls.append(a) or True)
    assert stale["refused"] == c.REFUSED_RETEST_PENDING and len(calls) == 1


def test_stale_running_record_respawns(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _base_export(repo)
    from coordinator_core.ops.dispatch_emit import landing_retest

    v._write_verdict(v.verdict_path(repo, RUN), {
        "status": "running", "deadline": "2000-01-01T00:00:00+00:00",
        "fingerprint": landing_retest.landing_fingerprint(repo, ["cc/test_mod.py"]),
    })
    calls: list = []
    out = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=lambda *a, **k: calls.append(a) or True)
    assert out["refused"] == c.REFUSED_RETEST_PENDING and len(calls) == 1


def test_unsafe_run_id_is_rejected(repo):
    _w(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    with pytest.raises(ValueError):
        v.verify_remainder(repo, "../x", ["cc/test_mod.py"], spawn=_no_spawn)


def _freeze(root: Path, rel: str, text: str) -> dict:
    """Write ``text`` at ``rel``, hash it into the object store, and return ``{rel: blob sha}``."""
    _w(root, rel, text)
    return {rel: _git(root, "hash-object", "-w", rel)}


def test_blobs_key_the_verdict_and_the_child_tests_the_frozen_bytes_not_disk(repo):
    blobs = _freeze(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _w(repo, "cc/test_mod.py", "def test_a():\n    assert 0  # edited after the freeze\n")
    _base_export(repo)
    seen: list = []

    def run_pass(run, export_root, tests, log, deadline):
        seen.append((Path(export_root) / tests[0]).read_text(encoding="utf-8"))
        return "pass", "", [0], True

    assert v.run_child(repo, RUN, ["cc/test_mod.py"], run_pass=run_pass, blobs=blobs) == 0
    assert seen == ["def test_a():\n    pass\n"]
    record = v._read_verdict(v.verdict_path(repo, RUN))
    assert record["fingerprint"] == blobs and record["status"] == "pass"

    ok = v.verify_remainder(repo, RUN, [], spawn=_no_spawn, blobs=blobs)
    assert "refused" not in ok and ok["retest"]["status"] == "pass"
    # The same verdict is no verdict for the on-disk bytes.
    on_disk = v.verify_remainder(repo, RUN, ["cc/test_mod.py"], spawn=_no_spawn)
    assert on_disk["refused"] == c.REFUSED_NO_BASE_EXPORT


def test_diverged_blobs_skip_the_inline_closure_and_pass_the_blobs_to_the_child(repo):
    _w(repo, "cc/gm/__init__.py", "")
    _w(repo, "cc/gm/rec.py", "Y = 1\n")
    blobs = _freeze(repo, "cc/guard.py", "def f():\n    from cc.gm.rec import Y\n    return Y\n")
    blobs.update(_freeze(repo, "cc/test_mod.py", "def test_a():\n    pass\n"))
    _w(repo, "cc/guard.py", "X = 2\n")
    _base_export(repo)
    calls: list = []

    def spawn(engine, script, argv, **kw):
        calls.append(argv)
        return True

    out = v.verify_remainder(repo, RUN, [], spawn=spawn, blobs=blobs)
    assert out["refused"] == c.REFUSED_RETEST_PENDING and len(calls) == 1
    pairs = [calls[0][i + 1] for i, a in enumerate(calls[0]) if a == "--blob"]
    assert sorted(pairs) == sorted(f"{p}={s}" for p, s in blobs.items())
    assert v.main(calls[0]) == 1


def test_child_records_a_frozen_closure_failure_as_import_closure_open(repo):
    _w(repo, "cc/gm/__init__.py", "")
    _w(repo, "cc/gm/rec.py", "Y = 1\n")
    blobs = _freeze(repo, "cc/guard.py", "def f():\n    from cc.gm.rec import Y\n    return Y\n")
    blobs.update(_freeze(repo, "cc/test_mod.py", "def test_a():\n    pass\n"))
    _w(repo, "cc/guard.py", "X = 2\n")
    _base_export(repo)
    code = v.run_child(repo, RUN, [], run_pass=lambda *a: pytest.fail("closure-open must not run tests"), blobs=blobs)
    assert code == 1
    out = v.verify_remainder(repo, RUN, [], spawn=_no_spawn, blobs=blobs)
    assert out["refused"] == c.REFUSED_IMPORT_CLOSURE_OPEN
    assert out["closure_open"] and "cc/guard.py" in out["closure_open"][0]


def test_diverged_blobs_without_tests_need_no_base_export_and_pass_through_the_child(repo):
    blobs = _freeze(repo, "cc/guard.py", "from cc.mod import X\n")
    _w(repo, "cc/guard.py", "X = 2\n")
    calls: list = []
    first = v.verify_remainder(repo, RUN, [], spawn=lambda *a, **k: calls.append(a) or True, blobs=blobs)
    assert first["refused"] == c.REFUSED_RETEST_PENDING and len(calls) == 1
    assert v.run_child(repo, RUN, [], run_pass=lambda *a: pytest.fail("no tests"), blobs=blobs) == 0
    done = v.verify_remainder(repo, RUN, [], spawn=_no_spawn, blobs=blobs)
    assert "refused" not in done and done["retest"]["status"] == "no-tests"


def test_undiverged_blobs_check_closure_on_disk_inline(repo):
    _w(repo, "cc/gm/__init__.py", "")
    _w(repo, "cc/gm/rec.py", "Y = 1\n")
    blobs = _freeze(repo, "cc/guard.py", "def f():\n    from cc.gm.rec import Y\n    return Y\n")
    out = v.verify_remainder(repo, RUN, [], spawn=_no_spawn, blobs=blobs)
    assert out["refused"] == c.REFUSED_IMPORT_CLOSURE_OPEN


def test_a_blob_missing_from_the_object_store_is_an_error_verdict(repo):
    _freeze(repo, "cc/test_mod.py", "def test_a():\n    pass\n")
    _w(repo, "cc/test_mod.py", "def test_a():\n    assert 0\n")
    _base_export(repo)
    missing = {"cc/test_mod.py": "1" * 40}
    assert v.run_child(repo, RUN, [], run_pass=lambda *a: pytest.fail("no run"), blobs=missing) == 2
    assert v._read_verdict(v.verdict_path(repo, RUN))["status"] == "error"
