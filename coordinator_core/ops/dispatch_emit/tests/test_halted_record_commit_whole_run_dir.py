"""A halted run's commit lands its run-dir files only; record writes outside the run dir and product dirt stay dirty."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
RECORD = "state/run-evidence/e1.md"
PRODUCT = "product.py"


@pytest.fixture
def open_repo(repo):
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    return repo


def _run_with_untracked_record(root) -> None:
    rec = _write_record(root, RUN, ("ask.md", "pm-intent.md", "run.json", "manifest.json"))
    (rec / "manifest.json").write_text(json.dumps({"review_declared_paths": [RECORD]}), encoding="utf-8")
    (rec / "prompts").mkdir()
    (rec / "prompts" / "p1.md").write_text("p\n", encoding="utf-8")
    (root / "state" / "run-evidence").mkdir(parents=True)
    (root / RECORD).write_text("evidence\n", encoding="utf-8")
    (rec / "write_prints.json").write_text(json.dumps({RECORD: blob_sha(b"evidence\n")}), encoding="utf-8")
    (root / PRODUCT).write_text("x = 2000\n", encoding="utf-8")


def test_a_halt_commit_lands_the_run_dir_files_and_withholds_the_printed_record_write_outside_it(open_repo):
    _run_with_untracked_record(open_repo)

    out = _call(open_repo)

    assert out["committed"] is True, out
    landed = set(_landed(open_repo, out, "--name-only"))
    assert f"{RUN_DIR}/halted.json" in landed
    assert RECORD not in landed
    assert (open_repo / RECORD).read_text(encoding="utf-8") == "evidence\n"
    assert RECORD in _git(["ls-files", "--others", "--exclude-standard", "--", RECORD], open_repo).split()
    assert PRODUCT not in landed
    assert all(p.startswith(RUN_DIR + "/") or p == outcome_rel(RUN) for p in landed), sorted(landed)


def test_a_halt_commit_never_lands_product_dirt(open_repo):
    _run_with_untracked_record(open_repo)

    out = _call(open_repo)

    assert PRODUCT not in set(_landed(open_repo, out, "--name-only"))
    assert PRODUCT in _git(["diff", "--name-only"], open_repo).split()


TRACKED_RECORD = "docs/shared-record.md"
PEER_RUN = "ask-20261114T205015-c35e97"


def _text(edits: dict) -> str:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11))


def _blob(root, text: str) -> str:
    (root / TRACKED_RECORD).write_text(text, encoding="utf-8")
    return _git(["hash-object", "-w", TRACKED_RECORD], root).strip()


def _tracked_record_with_a_peer_hunk(root) -> None:
    """A tracked declared record write: the run wrote line 8, a live peer run wrote line 2, both are in the tree."""
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    (root / "docs").mkdir(exist_ok=True)
    head_blob = _blob(root, _text({}))
    _git(["add", TRACKED_RECORD], root)
    _git(["commit", "-q", "-m", "shared record"], root)
    own_blob = _blob(root, _text({8: "OWN"}))
    peer_blob = _blob(root, _text({2: "PEER"}))
    (root / TRACKED_RECORD).write_text(_text({2: "PEER", 8: "OWN"}), encoding="utf-8")
    rec = _write_record(root, RUN, ("ask.md", "pm-intent.md", "run.json"))
    (rec / "manifest.json").write_text(json.dumps({"review_declared_paths": [TRACKED_RECORD]}), encoding="utf-8")
    (rec / "write_prints.json").write_text(json.dumps({TRACKED_RECORD: own_blob}), encoding="utf-8")
    stranded_sibling.write(root / RECORD_DIR_ROOT / PEER_RUN, {TRACKED_RECORD: {"base": head_blob, "run": peer_blob}})


def test_a_dirty_tracked_record_write_outside_the_run_dir_is_withheld_with_both_hunks_dirty(open_repo):
    _tracked_record_with_a_peer_hunk(open_repo)

    out = _call(open_repo)

    assert out["committed"] is True, out
    assert TRACKED_RECORD not in _landed(open_repo, out, "--name-only")
    assert _git(["show", f"HEAD:{TRACKED_RECORD}"], open_repo) == _text({})
    assert (open_repo / TRACKED_RECORD).read_text(encoding="utf-8") == _text({2: "PEER", 8: "OWN"})
    assert TRACKED_RECORD in _git(["diff", "--name-only"], open_repo).split()


def test_a_dirty_tracked_record_write_no_run_printed_is_withheld_not_landed(open_repo):
    _tracked_record_with_a_peer_hunk(open_repo)
    (open_repo / RECORD_DIR_ROOT / RUN / "write_prints.json").unlink()

    out = _call(open_repo)

    assert out["committed"] is True, out
    assert TRACKED_RECORD not in _landed(open_repo, out, "--name-only")
    assert TRACKED_RECORD in out["record_withheld"], out
    assert _git(["show", f"HEAD:{TRACKED_RECORD}"], open_repo) == _text({})


def test_an_ignored_run_dir_stays_out_of_the_halt_commit(open_repo):
    (open_repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\nstate/warp/\n", encoding="utf-8")
    _run_with_untracked_record(open_repo)

    out = _call(open_repo)

    assert not [p for p in _landed(open_repo, out, "--name-only") if p.startswith(RUN_DIR + "/")]
