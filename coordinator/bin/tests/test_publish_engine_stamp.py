"""
coordinator.bin.tests.test_publish_engine_stamp

Pins the publisher's engine-build-stamp contract to the engine's own reader.

`publish.py` writes `coordinator_core/.engine-stamp` into the engine row's
restricted tree; `coordinator_core.warm.skew.compute_client_token` reads it and
derives the warm engine's generation token from its bytes. The two live in
different processes with no shared import -- publish.py runs standalone against
a `percolate` lib path and deliberately does not import the package it
publishes -- so the filename is duplicated on both sides.

A silent divergence here does not fail loudly. It degrades: the published
engine simply stops carrying a stamp the reader recognises, the token falls
back to the git-ref fingerprint, and the warm engine returns to rotating its
generation every ~32 seconds on a shared branch (measured 2026-08-18) while
every test elsewhere stays green. That is the failure this test exists to make
impossible.
"""

import re
from pathlib import Path

from coordinator_core.warm import skew

_PUBLISH_PY = Path(__file__).resolve().parents[1] / "publish.py"


def _publisher_stamp_filename() -> str:
    """Read the publisher's constant textually rather than by import --
    importing `publish.py` executes its module-level `percolate` imports,
    which resolve only under the script's own sys.path bootstrap."""
    src = _PUBLISH_PY.read_text(encoding="utf-8")
    match = re.search(r'^_ENGINE_STAMP_FILENAME\s*=\s*"([^"]+)"', src, re.MULTILINE)
    assert match is not None, "publish.py no longer defines _ENGINE_STAMP_FILENAME"
    return match.group(1)


def _publisher_engine_touching_paths() -> tuple:
    """Read the publisher's duplicate of `skew._ENGINE_TOUCHING_PATHS`
    textually, same reason as `_publisher_stamp_filename` above."""
    src = _PUBLISH_PY.read_text(encoding="utf-8")
    match = re.search(r'^_ENGINE_TOUCHING_PATHS\s*=\s*(\([^)]*\))', src, re.MULTILINE)
    assert match is not None, "publish.py no longer defines _ENGINE_TOUCHING_PATHS"
    return eval(match.group(1))  # noqa: S307 -- a literal tuple of string paths, own source file


def test_publisher_and_engine_agree_on_the_stamp_filename():
    assert _publisher_stamp_filename() == skew.ENGINE_STAMP_FILENAME, (
        "publish.py writes a stamp filename the engine's own reader does not "
        "look for -- the published engine would silently fall back to the "
        "git-ref token and resume rotating its generation on every peer commit"
    )


def test_publisher_and_skew_agree_on_engine_touching_paths():
    """`publish.py`'s `_scoped_engine_stamp_sha` and `skew.py`'s own
    `publish_lag()` must agree on what "engine surface" means -- a commit
    `publish_lag` would count as unpublished engine lag is exactly the kind
    of commit that must rotate the stamp, and one it would not count must
    not rotate it either. A silent divergence here does not fail loudly: it
    reintroduces the coarse-stamp defect for whichever path is now scoped
    wider than the other, invisibly, since both sides stay green on their
    own tests."""
    assert _publisher_engine_touching_paths() == skew._ENGINE_TOUCHING_PATHS, (
        "publish.py's _ENGINE_TOUCHING_PATHS duplicate has drifted from "
        "skew._ENGINE_TOUCHING_PATHS -- the stamp writer and publish_lag() "
        "now disagree about what counts as engine-touching"
    )


def test_publisher_writes_the_stamp_only_for_the_engine_package_row():
    """Scoped by the same predicate as the import-closure gate, on the cold row
    stage and on the warm derived writes alike. A stamp in a `bin/` or `lib/`
    row would name a generation nothing reads."""
    src = _PUBLISH_PY.read_text(encoding="utf-8")
    assert "if target.source_dir.name == _CLOSURE_PACKAGE_NAME and only_paths is None:" in src
    assert "if t.source_dir.name == _CLOSURE_PACKAGE_NAME and t.name in succeeded_row_names" in src
    assert "_ENGINE_STAMP_FILENAME" in src


def test_stamp_is_written_after_the_gates_not_before():
    """A refused round must not ship a stamp. Pins ordering: the stamp write
    appears AFTER the import-closure gate's failure return in the source."""
    src = _PUBLISH_PY.read_text(encoding="utf-8")
    closure_fail = src.index("import-closure violation(s) in")
    stamp_write = src.index("Engine build stamp:")
    assert closure_fail < stamp_write, (
        "the engine stamp is written before the closure gate can refuse the "
        "row -- a failing round would ship a stamp naming a build it rejected"
    )


_MIRROR_GITIGNORE = Path(__file__).resolve().parents[3] / "dist" / "klabauter-toplevel" / ".gitignore"


def _mirror_ignores(rel: str) -> bool:
    lines = {ln.strip() for ln in _MIRROR_GITIGNORE.read_text(encoding="utf-8").splitlines()}
    return rel in lines


def test_mirror_gitignore_names_the_three_untracked_door_artifacts_exactly():
    """A built door leaves `door`, `door.engine-root.txt` and `door.provenance.json` untracked in a
    published engine checkout; the mirror ignores each by exact path."""
    for name in ("door", "door.engine-root.txt", "door.provenance.json"):
        assert _mirror_ignores(f"coordinator_core/warm/door/{name}"), name


def test_mirror_gitignore_never_hides_the_tracked_door_binaries():
    """`door.exe`, `door-w.exe` and their provenance are tracked payload: no glob may swallow them."""
    lines = {ln.strip() for ln in _MIRROR_GITIGNORE.read_text(encoding="utf-8").splitlines()}
    door_dir = "coordinator_core/warm/door"
    assert f"{door_dir}/" not in lines and f"{door_dir}/*" not in lines and f"{door_dir}/door*" not in lines
    for tracked in ("door.exe", "door-w.exe", "door-w.exe.provenance.json"):
        assert f"{door_dir}/{tracked}" not in lines, tracked
