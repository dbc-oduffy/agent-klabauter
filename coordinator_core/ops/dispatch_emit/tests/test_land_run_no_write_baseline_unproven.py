"""dispatch.land_run: a declared path the manifest holds no write baseline for lands only what the run's own edit
journal explains. A line typed by hand, which no record names, stays dirty and the reply names the path."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import hand_edit_record, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, ManifestRow, StageManifest, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

UNBASED = "pkg/unbased.py"
OTHER = "pkg/other.py"
SEED = "a = 1\nb = 2\n"
STAGED = json.dumps({"started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300))})
TYPED = "typed = 0  # nobody recorded this line\n"


def _build(root: Path) -> None:
    for rel in (UNBASED, OTHER):
        prod._write(root, rel, SEED)
    prod._git(["add", UNBASED, OTHER], root)
    prod._git(["commit", "-q", "-m", "seed files"], root)
    prod._record_dir(root)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{prod.RUN}",
        rows=(ManifestRow(
            id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md",
            writes=(UNBASED, OTHER), wave=0,
        ),),
        review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{prod.RUN}/commit-request.txt",
        write_baseline={OTHER: prod._git(["rev-parse", f"HEAD:{OTHER}"], root).strip()},
    )
    (record_dir(root, prod.RUN) / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")


def _own_edit(root: Path, rel: str) -> None:
    text = (root / rel).read_text(encoding="utf-8").replace("b = 2", "b = 3")
    prod._author(root, rel, text)
    own_edit_journal.append(record_dir(root, prod.RUN), rel, "edit", "b = 2", "b = 3", run_id=prod.RUN)


def _type(root: Path, rel: str) -> None:
    prod._write(root, rel, TYPED + (root / rel).read_text(encoding="utf-8"))


def _land(root: Path, *paths: str) -> dict:
    prod._declare(root, *paths)
    return prod._land(root, inline_review=reviewed())


def _head(root: Path, rel: str) -> str:
    return prod._git(["show", f"HEAD:{rel}"], root)


@pytest.mark.parametrize("measured", [False, True])
def test_a_typed_line_the_run_never_wrote_does_not_land(repo, measured):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import measured_rev

    _build(repo)
    _type(repo, UNBASED)
    if measured:
        measured_rev.measured_rev(prod.RUN, [UNBASED], repo)
    head = prod._git(["rev-parse", "HEAD"], repo)

    out = _land(repo, UNBASED)

    assert out.get("committed") is False, out
    assert UNBASED in out["unlanded_paths"], out
    assert prod._git(["rev-parse", "HEAD"], repo) == head
    assert (repo / UNBASED).read_text(encoding="utf-8") == TYPED + SEED


def test_an_unproven_path_stays_out_beside_a_path_that_lands(repo):  # noqa: F811
    _build(repo)
    _type(repo, UNBASED)
    _own_edit(repo, OTHER)

    out = _land(repo, UNBASED, OTHER)

    assert out.get("committed") is True, out
    assert "b = 3" in _head(repo, OTHER)
    assert TYPED not in _head(repo, UNBASED)
    assert out["unlanded_paths"] == [UNBASED], out


def test_a_failing_remedy_text_does_not_hide_the_path_left_out(repo, monkeypatch):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import write_proof

    def broken(*_args, **_kwargs):
        raise RuntimeError("made up")

    _build(repo)
    _type(repo, UNBASED)
    _own_edit(repo, OTHER)
    monkeypatch.setattr(write_proof, "remedy", broken)

    out = _land(repo, UNBASED, OTHER)

    assert out.get("committed") is True, out
    assert out["unlanded_paths"] == [UNBASED], out


def test_a_line_typed_before_the_runs_edit_never_lands(repo):  # noqa: F811
    _build(repo)
    _type(repo, UNBASED)
    _own_edit(repo, UNBASED)

    out = _land(repo, UNBASED)

    assert TYPED not in _head(repo, UNBASED), out
    assert TYPED in (repo / UNBASED).read_text(encoding="utf-8")


def test_a_path_a_row_claimed_as_its_clis_output_lands_and_is_named(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import cli_write_claim
    from coordinator_core.session import touch_record

    _build(repo)
    prod._author(repo, OTHER, "generated = 1\n")
    (record_dir(repo, prod.RUN) / "run-stage.json").write_text(STAGED, encoding="utf-8")
    sha = touch_record.compute_content_hash(repo / OTHER)
    cli_write_claim._record(record_dir(repo, prod.RUN), {"row": "C1", "path": OTHER, "cli": "gen", "sha256": sha, "session": prod.SELF})

    out = _land(repo, OTHER)

    assert out.get("committed") is True, out
    assert _head(repo, OTHER) == "generated = 1\n"
    assert out["landed_by_claim"] == [OTHER], out


def test_a_path_whose_journal_explains_every_line_lands(repo):  # noqa: F811
    _build(repo)
    _own_edit(repo, UNBASED)

    out = _land(repo, UNBASED)

    assert out.get("committed") is True, out
    assert _head(repo, UNBASED) == "a = 1\nb = 3\n"
    assert "unlanded_paths" not in out, out


def test_a_recorded_deletion_of_a_declared_path_still_lands(repo):  # noqa: F811
    from coordinator_core.session import scope as session_scope

    _build(repo)
    (repo / UNBASED).unlink()
    hand_edit_record.record_deletion(record_dir(repo, prod.RUN), UNBASED)
    session_scope.touch(prod.SELF, UNBASED, cwd=str(repo))
    _own_edit(repo, OTHER)

    out = _land(repo, UNBASED, OTHER)

    assert out.get("committed") is True, out
    assert UNBASED not in prod._git(["ls-tree", "-r", "--name-only", "HEAD"], repo).split()
