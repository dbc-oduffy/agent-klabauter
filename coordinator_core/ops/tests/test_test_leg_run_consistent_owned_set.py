"""test_leg_run at the review leg's own flags (--repo-root, --run-id, --out, no --base-sha) measures every run-owned path at its current blob as one set, records pytest's -rA tail on a body-less red, and reports a red that passes in place as passed with a `mirror_disagreed` note."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runConsistentOwnedSet"
MOD = "pkg/mod.py"
WIDE = "pkg/wide.py"
OWNED = "pkg/tests/test_owned.py"
CONFTEST = "pkg/tests/conftest.py"
DATA = "pkg/tests/data.txt"
SUMMARY_MARK = "short test summary info"
NO_ID = "with no failing id"


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _blob(text):
    return kept_work.blob_sha(text.encode("utf-8"))


@pytest.fixture
def run_repo(tmp_path, monkeypatch):
    """A committed package: `pkg/mod.py` (VALUE = 1) and `pkg/wide.py` (WIDTH = 1); everything a test adds is
    untracked, and the temp dir is private to the test."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, "pkg/__init__.py", "")
    _put(root, MOD, "VALUE = 1\n")
    _put(root, WIDE, "WIDTH = 1\n")
    _put(root, "pkg/tests/__init__.py", "")
    _put(root, "pkg/tests/test_seed.py", "def test_seed():\n    assert True\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


def _record(root, **entries):
    """The run's `touched-blobs.json`: `path=(base_text_or_None, recorded_run_text)`, the blob ids derived."""
    doc = {
        path: {"base": None if base is None else _blob(base), "run": _blob(recorded)}
        for path, (base, recorded) in entries.items()
    }
    stranded_sibling.write(root / "state" / "warp" / RUN, doc)


def _declare(root, *paths):
    _put(root, f"state/warp/{RUN}/manifest.json", json.dumps({"doc_writes": list(paths)}))


def _leg(root, out, target=OWNED):
    """The receipt of `test_leg_run.main` at the review leg's flags (`execute_review._test_leg_clause`)."""
    tlr.main(["--repo-root", str(root), "--run-id", RUN, "--out", str(out), "--", target])
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.fixture
def mirror_bytes(monkeypatch):
    """Per overlaid path, whether the mirror file's bytes equalled the worktree file's at the moment the leg
    prepared it: `{rel: bool}` of the last `cov._prepare` call."""
    seen: dict[str, bool] = {}
    real = cov._prepare

    def spy(root, mroot, sha, leg, overlay=(), closure=None, overrides=None):
        dest = real(root, mroot, sha, leg, overlay, closure, overrides)
        seen.clear()
        for rel in overlay:
            mirror, live = Path(dest) / rel, Path(root) / rel
            seen[rel] = mirror.is_file() and live.is_file() and mirror.read_bytes() == live.read_bytes()
        return dest

    monkeypatch.setattr(cov, "_prepare", spy)
    return seen


def test_a_tracked_source_edited_after_recording_is_exported_at_its_current_bytes_with_the_untracked_test(
        run_repo, tmp_path, mirror_bytes):
    root = run_repo
    _put(root, MOD, "VALUE = 2\n")
    _record(root, **{MOD: ("VALUE = 1\n", "VALUE = 2\n")})
    _put(root, MOD, "VALUE = 3\n")
    _put(root, OWNED, "from pkg.mod import VALUE\n\n\ndef test_owned():\n    assert VALUE == 3\n")

    receipt = _leg(root, tmp_path / "o.json")

    assert receipt["status"] == "pass" and not receipt["failing"], receipt
    assert MOD in receipt["own_tree"]["overlaid"], receipt["own_tree"]
    assert receipt["own_tree"]["remeasured"] == [MOD], receipt["own_tree"]
    assert mirror_bytes.get(MOD) is True, mirror_bytes


def test_a_recorded_path_still_at_its_recorded_blob_is_overlaid_and_not_remeasured(run_repo, tmp_path):
    root = run_repo
    _put(root, MOD, "VALUE = 2\n")
    _record(root, **{MOD: ("VALUE = 1\n", "VALUE = 2\n")})
    _put(root, OWNED, "from pkg.mod import VALUE\n\n\ndef test_owned():\n    assert VALUE == 2\n")

    receipt = _leg(root, tmp_path / "o.json")

    assert receipt["status"] == "pass", receipt
    assert MOD in receipt["own_tree"]["overlaid"], receipt["own_tree"]
    assert receipt["own_tree"]["remeasured"] == [], receipt["own_tree"]


def test_an_untracked_test_recorded_then_changed_and_the_widened_module_are_both_exported_at_worktree_bytes(
        run_repo, tmp_path, mirror_bytes):
    root = run_repo
    _put(root, OWNED, "def test_owned():\n    assert False, 'recorded draft'\n")
    _put(root, WIDE, "WIDTH = 2\n")
    _record(root, **{
        OWNED: (None, "def test_owned():\n    assert False, 'recorded draft'\n"),
        WIDE: ("WIDTH = 1\n", "WIDTH = 2\n"),
    })
    _put(root, OWNED, "from pkg.wide import WIDTH, EXTRA\n\n\ndef test_owned():\n    assert (WIDTH, EXTRA) == (3, 4)\n")
    _put(root, WIDE, "WIDTH = 3\nEXTRA = 4\n")

    receipt = _leg(root, tmp_path / "o.json")

    assert receipt["status"] == "pass" and not receipt["failing"], receipt
    assert {OWNED, WIDE} <= set(receipt["own_tree"]["overlaid"]), receipt["own_tree"]
    assert set(receipt["own_tree"]["remeasured"]) == {OWNED, WIDE}, receipt["own_tree"]
    assert mirror_bytes.get(OWNED) is True and mirror_bytes.get(WIDE) is True, mirror_bytes


def test_a_body_less_red_records_pytests_rA_summary_in_the_failing_detail(run_repo, tmp_path):
    root = run_repo
    _put(root, CONFTEST, "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 1\n")
    _put(root, OWNED, "def test_owned():\n    assert True\n")
    _declare(root, OWNED, CONFTEST)

    receipt = _leg(root, tmp_path / "o.json")

    messages = " ".join(d["message"] for d in receipt["failing_detail"])
    assert NO_ID in messages, receipt["failing_detail"]
    assert SUMMARY_MARK in messages, receipt["failing_detail"]


def _reads_data_test():
    return ("from pathlib import Path\n\n\ndef test_reads_data():\n"
            "    assert (Path(__file__).parent / 'data.txt').read_text() == 'x'\n")


def _drop_from_mirror(monkeypatch, rel):
    """`cov._prepare` that leaves `rel` out of the mirror it returns: a red caused only by the export."""
    real = cov._prepare

    def prepare(root, mroot, sha, leg, overlay=(), closure=None, overrides=None):
        dest = real(root, mroot, sha, leg, overlay, closure, overrides)
        (Path(dest) / rel).unlink(missing_ok=True)
        return dest

    monkeypatch.setattr(cov, "_prepare", prepare)


def test_a_red_caused_only_by_the_mirror_that_passes_in_place_is_reported_passed_with_a_mirror_disagreed_note(
        run_repo, tmp_path, monkeypatch):
    root = run_repo
    _put(root, DATA, "x")
    _put(root, OWNED, _reads_data_test())
    _declare(root, OWNED, DATA)
    _drop_from_mirror(monkeypatch, DATA)
    node = f"{OWNED}::test_reads_data"

    receipt = _leg(root, tmp_path / "o.json")

    assert node in receipt["mirror_disagreed"], receipt
    assert node not in receipt["failing"], receipt
    assert all(d["node_id"] != node for d in receipt["failing_detail"]), receipt["failing_detail"]
    assert not receipt.get("leg_infra_fault"), receipt
    assert receipt.get("leg_type") != "test_infra", receipt
    assert receipt["status"] == "pass" and receipt["status_after"] == "pass", receipt


def test_the_same_test_with_a_faithful_mirror_passes_with_no_leg_infra_fault(run_repo, tmp_path):
    root = run_repo
    _put(root, DATA, "x")
    _put(root, OWNED, _reads_data_test())
    _declare(root, OWNED, DATA)

    receipt = _leg(root, tmp_path / "o.json")

    assert receipt["status"] == "pass" and not receipt["failing"], receipt
    assert not receipt.get("leg_infra_fault"), receipt
    assert receipt.get("leg_type") != "test_infra", receipt


def test_a_red_that_fails_in_place_too_stays_a_failing_test_with_no_leg_infra_fault(run_repo, tmp_path):
    root = run_repo
    _put(root, OWNED, "def test_owned():\n    assert False, 'real red'\n")
    _declare(root, OWNED)
    node = f"{OWNED}::test_owned"

    receipt = _leg(root, tmp_path / "o.json")

    assert node in receipt["failing"], receipt
    assert not receipt.get("leg_infra_fault"), receipt
    assert receipt.get("leg_type") != "test_infra", receipt
