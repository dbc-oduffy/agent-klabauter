"""run_record_pathspec / clamp: the run-id allow-set accepts the run's dir and named files and refuses everything else."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.halt_record_pathspec import (
    RUN_BLOB_STORES,
    RecordPathspecError,
    clamp,
    run_record_pathspec,
)

RUN = "ask-20261015T000000-aaaaaa"
OTHER = "ask-20261015T000001-bbbbbb"
DIR = f"state/warp/{RUN}"
OUTCOME = f"state/run-evidence/{RUN}/outcome.json"


def _spec():
    return run_record_pathspec(RUN, DIR, [OUTCOME, "state/sizings/2026-12/x.yaml"])


@pytest.mark.parametrize(
    "path",
    [f"{DIR}/halted.json", f"{DIR}/sub/deep.txt", f"./{DIR}/ask.md", f"state\\warp\\{RUN}\\ask.md", OUTCOME, "state/sizings/2026-12/x.yaml"],
)
def test_accepts_run_dir_and_named(path):
    assert _spec().allows(path) is True


@pytest.mark.parametrize(
    "path",
    [
        f"state/warp/{OTHER}/x",
        f"{DIR}-sibling/x",
        DIR,
        "docs/plans/other.md",
        "state/sizings/2026-12/y.yaml",
        "product.py",
        f"{DIR}/../{OTHER}/x",
        f"state/run-evidence/{OTHER}/outcome.json",
    ],
)
def test_refuses_everything_else(path):
    assert _spec().allows(path) is False


def test_blob_store_constants_are_the_producers_dirs():
    assert RUN_BLOB_STORES == ("withheld-blobs", "stage-dirt-blobs")


@pytest.mark.parametrize("store", ["withheld-blobs", "stage-dirt-blobs"])
@pytest.mark.parametrize("tail", ["02779e0fd1134dde", "index.json", "sub/deep.bin"])
def test_blob_stores_are_refused_but_siblings_stay_allowed(store, tail):
    spec = _spec()
    assert spec.allows(f"{DIR}/{store}/{tail}") is False
    assert spec.allows(f"./{DIR}/{store}/{tail}") is False
    assert spec.allows(f"{DIR}/{store}x/{tail}") is True
    assert spec.allows(f"{DIR}/halted.json") is True


@pytest.mark.parametrize("store", ["withheld-blobs", "stage-dirt-blobs"])
def test_blob_stores_are_refused_in_backslash_spelling(store):
    spec = _spec()
    win = f"state\\warp\\{RUN}\\{store}\\02779e0fd1134dde"
    assert spec.allows(win) is False
    assert spec.allows(f".\\{win}") is False
    assert spec.allows(f"state\\warp\\{RUN}\\{store}x\\a") is True
    kept, dropped = clamp([win, f"state\\warp\\{RUN}\\halted.json"], spec)
    assert dropped == [win]
    assert kept == [f"state\\warp\\{RUN}\\halted.json"]


def test_named_path_inside_a_blob_store_is_refused():
    blob = f"{DIR}/withheld-blobs/abc"
    spec = run_record_pathspec(RUN, DIR, [blob, OUTCOME])
    assert spec.allows(blob) is False
    assert spec.allows(OUTCOME) is True


def test_clamp_drops_blob_stores():
    paths = [f"{DIR}/halted.json", f"{DIR}/withheld-blobs/a", f"{DIR}/stage-dirt-blobs/b"]
    kept, dropped = clamp(paths, _spec())
    assert kept == [f"{DIR}/halted.json"]
    assert dropped == paths[1:]


def test_clamp_splits_and_preserves_order():
    paths = ["product.py", f"{DIR}/halted.json", f"state/warp/{OTHER}/x", OUTCOME, "tests/test_p.py"]
    kept, dropped = clamp(paths, _spec())
    assert kept == [f"{DIR}/halted.json", OUTCOME]
    assert dropped == ["product.py", f"state/warp/{OTHER}/x", "tests/test_p.py"]


@pytest.mark.parametrize(
    "run_id,record_dir",
    [
        (RUN, f"state/warp/{OTHER}"),
        (RUN, "state/warp"),
        (RUN, f"state/warp/{RUN}/sub"),
        (RUN, f"state/warp/../{RUN}"),
        (RUN, f"docs/plans/{RUN}"),
        ("../x", "state/warp/../x"),
        ("", "state/warp/"),
        ("a/b", "state/warp/a/b"),
    ],
)
def test_record_dir_that_escapes_is_refused(run_id, record_dir):
    with pytest.raises(RecordPathspecError):
        run_record_pathspec(run_id, record_dir, [])


@pytest.mark.parametrize("bad", ["../etc/x", "/abs/x", "C:/x", "a/../../b", ""])
def test_named_path_that_escapes_is_left_out_and_the_record_still_lands(bad):
    spec = run_record_pathspec(RUN, DIR, [bad, OUTCOME])
    assert spec.named == {OUTCOME}
    assert not bad or spec.allows(bad) is False
    assert spec.allows(f"{DIR}/halted.json") is True
