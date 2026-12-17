"""A halt commit lands a product file, its pinning test and any file defining a symbol it reads together or
withholds them together: product/test pairs, Python name pairs and emitted-JS identifier pairs (`_cancelCheck`).

Driven through the production halt writers at default params: `land_run_halt.land` and
`halted_record_commit` (reached through `dispatch.terminal_commit`)."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.dispatch_emit import land_run_halt, review_edits, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halt_landed_closure import (
    IGNORED_ARTIFACT,
    LOST_DEFINITION,
    LOST_JS_DEFINITION,
    TEST_WITHOUT_SOURCE,
    close_landing,
)
from coordinator_core.ops.dispatch_emit.tests import _widened_halt_fixture as widened
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as halt
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import RUN, _git, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_ask_x.py::test_x"]}

SRC = "pkg/ask_compose.py"
TST = "pkg/tests/test_ask_compose.py"
SRC_HEAD = "OLD = 1\n"
SRC_TREE = "OLD = 1\nNEW = 2\n"
TST_HEAD = "def test_old():\n    pass\n"
TST_TREE = "from pkg import ask_compose\n\n\ndef test_new():\n    assert ask_compose.NEW == 2\n"

USER = "pkg/ask_compose_js.py"
DEFINER = "pkg/emit.py"
USER_HEAD = 'SCRIPT = "const x = 1;\\n"\n'
USER_TREE = 'SCRIPT = "const x = 1;\\nawait _cancelCheck();\\n"\n'
DEFINER_HEAD = 'PRELUDE = "const y = 2;\\n"\n'
DEFINER_TREE = 'PRELUDE = "const y = 2;\\nasync function _cancelCheck() { return 0; }\\n"\n'

TARGET = "pk/m.py"
IMPORTER = "pk/u.py"
TARGET_HEAD = "def old():\n    pass\n"
TARGET_TREE = TARGET_HEAD + "\n\ndef note_ids():\n    return []\n"
IMPORTER_HEAD = "def run():\n    return 1\n"
IMPORTER_TREE = "def run():\n    from pk import m\n\n    return m.note_ids()\n"


@pytest.fixture
def halt_repo(tmp_path, monkeypatch):
    """The `_widened_halt_fixture` repo, no live peer declaring any path."""
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    return widened.build_repo(tmp_path).repo


def _seed(root, files: dict) -> None:
    for rel, text in files.items():
        halt._write(root, rel, text)
    halt._git(root, "add", *files)
    halt._git(root, "commit", "-q", "-m", "seed")


def _declare(root, chunks: dict) -> None:
    halt._record(root)
    halt._chunks(root, chunks)


def _head(root, rel: str):
    listed = halt._git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", rel).strip()
    return halt._git(root, "show", f"HEAD:{rel}") if listed else None


def _peer_holds(monkeypatch, *held: str) -> None:
    def fake(root, paths, holds=None, own_sid=None, abandoned_holds=None, held_out=None):
        holds.extend((p, "peer-sid") for p in paths if p in held)
        return []

    monkeypatch.setattr(commit_v2, "_peer_claim_warnings", fake)


def test_a_landed_product_and_its_own_dirty_test_land_together(halt_repo):
    _seed(halt_repo, {SRC: SRC_HEAD, TST: TST_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    halt._write(halt_repo, SRC, SRC_TREE)
    halt._write(halt_repo, TST, TST_TREE)

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, SRC) == SRC_TREE and _head(halt_repo, TST) == TST_TREE


def test_a_peer_held_test_takes_its_product_with_it(halt_repo, monkeypatch):
    _seed(halt_repo, {SRC: SRC_HEAD, TST: TST_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    halt._write(halt_repo, SRC, SRC_TREE)
    halt._write(halt_repo, TST, TST_TREE)
    _peer_holds(monkeypatch, TST)

    out = halt._call(halt_repo, BLOCKED)

    assert out["withheld"][TST] == land_run_halt.PEER_HELD
    assert SRC in out["withheld"], out
    assert _head(halt_repo, SRC) == SRC_HEAD and _head(halt_repo, TST) == TST_HEAD


def test_a_peer_held_product_takes_its_test_with_it(halt_repo, monkeypatch):
    _seed(halt_repo, {SRC: SRC_HEAD})
    _declare(halt_repo, {"C1": [SRC, TST]})
    halt._write(halt_repo, SRC, SRC_TREE)
    halt._write(halt_repo, TST, TST_TREE)
    _peer_holds(monkeypatch, SRC)

    out = halt._call(halt_repo, BLOCKED)

    assert out["withheld"][SRC] == land_run_halt.PEER_HELD
    assert TST in out["withheld"], out
    assert _head(halt_repo, SRC) == SRC_HEAD and _head(halt_repo, TST) is None


def test_an_emitted_js_user_lands_with_the_own_dirty_definer_of_cancel_check(halt_repo):
    _seed(halt_repo, {USER: USER_HEAD, DEFINER: DEFINER_HEAD})
    _declare(halt_repo, {"C1": [USER, DEFINER]})
    halt._write(halt_repo, USER, USER_TREE)
    halt._write(halt_repo, DEFINER, DEFINER_TREE)

    out = halt._call(halt_repo, BLOCKED)

    assert out["committed"] is True, out
    assert _head(halt_repo, USER) == USER_TREE
    assert "async function _cancelCheck" in _head(halt_repo, DEFINER)


def test_close_landing_pulls_the_own_dirty_definer_of_a_called_js_identifier(halt_repo):
    _seed(halt_repo, {USER: USER_HEAD, DEFINER: DEFINER_HEAD})
    halt._write(halt_repo, USER, USER_TREE)
    halt._write(halt_repo, DEFINER, DEFINER_TREE)

    landing, pulled, withheld = close_landing(halt_repo, {USER}, [], {USER, DEFINER}, {})

    assert pulled == [DEFINER] and landing == {USER, DEFINER} and withheld == {}


def test_close_landing_never_pulls_a_definer_the_run_does_not_own(halt_repo):
    _seed(halt_repo, {USER: USER_HEAD, DEFINER: DEFINER_HEAD})
    halt._write(halt_repo, USER, USER_TREE)
    halt._write(halt_repo, DEFINER, DEFINER_TREE)

    landing, pulled, withheld = close_landing(halt_repo, {USER}, [], {USER}, {}, dirty={USER, DEFINER})

    assert pulled == [] and landing == set() and withheld == {USER: LOST_JS_DEFINITION}


def test_a_peer_held_definer_withholds_the_js_user_and_head_never_uses_it_undefined(halt_repo, monkeypatch):
    _seed(halt_repo, {USER: USER_HEAD, DEFINER: DEFINER_HEAD})
    _declare(halt_repo, {"C1": [USER, DEFINER]})
    halt._write(halt_repo, USER, USER_TREE)
    halt._write(halt_repo, DEFINER, DEFINER_TREE)
    _peer_holds(monkeypatch, DEFINER)

    out = halt._call(halt_repo, BLOCKED)

    assert out["withheld"][DEFINER] == land_run_halt.PEER_HELD
    assert USER in out["withheld"], out
    for sha in halt._git(halt_repo, "rev-list", "HEAD").split():
        if halt._git(halt_repo, "ls-tree", "--name-only", sha, "--", USER).strip() != USER:
            continue
        used = "_cancelCheck(" in halt._git(halt_repo, "show", f"{sha}:{USER}")
        defined = any(
            "function _cancelCheck" in halt._git(halt_repo, "show", f"{sha}:{rel}")
            for rel in halt._git(halt_repo, "ls-tree", "-r", "--name-only", sha).split()
            if rel.endswith(".py")
        )
        assert defined or not used, f"{sha} uses _cancelCheck without defining it"
    assert _head(halt_repo, USER) == USER_HEAD and _head(halt_repo, DEFINER) == DEFINER_HEAD


def test_a_peer_held_definer_of_a_python_name_withholds_the_importer(halt_repo, monkeypatch):
    _seed(halt_repo, {"pk/__init__.py": "", TARGET: TARGET_HEAD, IMPORTER: IMPORTER_HEAD})
    _declare(halt_repo, {"C1": [IMPORTER], "C2": [TARGET]})
    halt._write(halt_repo, IMPORTER, IMPORTER_TREE)
    halt._write(halt_repo, TARGET, TARGET_TREE)
    _peer_holds(monkeypatch, TARGET)

    out = halt._call(halt_repo, BLOCKED)

    assert out["withheld"][TARGET] == land_run_halt.PEER_HELD
    assert IMPORTER in out["withheld"], out
    assert _head(halt_repo, IMPORTER) == IMPORTER_HEAD and _head(halt_repo, TARGET) == TARGET_HEAD


def test_close_landing_withholds_an_importer_whose_definer_is_not_own(halt_repo):
    _seed(halt_repo, {"pk/__init__.py": "", TARGET: TARGET_HEAD, IMPORTER: IMPORTER_HEAD})
    halt._write(halt_repo, IMPORTER, IMPORTER_TREE)
    halt._write(halt_repo, TARGET, TARGET_TREE)

    landing, pulled, withheld = close_landing(halt_repo, {IMPORTER}, [], {IMPORTER}, {}, dirty={IMPORTER, TARGET})

    assert pulled == [] and landing == set() and withheld == {IMPORTER: LOST_DEFINITION}


def test_close_landing_withholds_a_force_added_ignored_run_artifact(halt_repo):
    art = f"{RECORD_DIR_ROOT}/{RUN}/evicted.json"
    _seed(halt_repo, {".gitignore": f"{RECORD_DIR_ROOT}/*/*\n!{RECORD_DIR_ROOT}/*/halted*\n"})
    halt._write(halt_repo, art, "{}")
    halt._git(halt_repo, "add", "-f", art)
    halt._write(halt_repo, TARGET, TARGET_TREE)

    landing, _pulled, withheld = close_landing(halt_repo, [art, TARGET], [], [art, TARGET], {}, dirty={art, TARGET})

    assert withheld == {art: IGNORED_ARTIFACT} and landing == [TARGET]


def test_close_landing_keeps_a_whitelisted_run_artifact(halt_repo):
    kept = f"{RECORD_DIR_ROOT}/{RUN}/halted.json"
    _seed(halt_repo, {".gitignore": f"{RECORD_DIR_ROOT}/*/*\n!{RECORD_DIR_ROOT}/*/halted*\n"})
    halt._write(halt_repo, kept, "{}")

    landing, _pulled, withheld = close_landing(halt_repo, [kept], [], [kept], {}, dirty={kept})

    assert withheld == {} and landing == [kept]


def test_a_test_pinning_an_attribute_absent_at_head_pulls_the_own_definer(halt_repo):
    test = "pk/tests/test_u.py"
    _seed(halt_repo, {"pk/__init__.py": "", TARGET: TARGET_HEAD})
    halt._write(halt_repo, test, "from pk import m\n\n\ndef test_ids():\n    assert m.note_ids() == []\n")
    halt._write(halt_repo, TARGET, TARGET_TREE)

    landing, pulled, withheld = close_landing(halt_repo, [test], [], [test, TARGET], {}, dirty={test, TARGET})

    assert pulled == [TARGET] and set(landing) == {test, TARGET} and withheld == {}


def test_a_test_pinning_an_attribute_absent_at_head_is_withheld_when_the_definer_is_not_own(halt_repo):
    test = "pk/tests/test_u.py"
    _seed(halt_repo, {"pk/__init__.py": "", TARGET: TARGET_HEAD})
    halt._write(halt_repo, test, "from pk import m\n\n\ndef test_ids():\n    assert m.note_ids() == []\n")
    halt._write(halt_repo, TARGET, TARGET_TREE)

    landing, pulled, withheld = close_landing(halt_repo, [test], [], [test], {}, dirty={test, TARGET})

    assert pulled == [] and landing == [] and withheld == {test: TEST_WITHOUT_SOURCE}


# ---- halted_record_commit (dispatch.terminal_commit) ----------------------------------------------------------------

REVIEW_BLOCKED = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_headless_x.py::test_x"]}
HSRC = "pkg/headless.py"
HTST = "pkg/tests/test_headless_x.py"
HSRC_HEAD = "OLD = 1\n"
HSRC_TREE = "OLD = 1\n\n\ndef fresh():\n    return 1\n"
HTST_TREE = "from pkg import headless\n\n\ndef test_x():\n    assert headless.fresh() == 1\n"


def _blob(root, text: str, rel: str) -> str:
    halt._write(root, rel, text)
    return _git(["hash-object", "-w", rel], root).strip()


def _terminal_run(root, baseline: dict) -> None:
    halt._write(root, HSRC, HSRC_HEAD)
    _git(["add", HSRC], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    blobs = {k: _blob(root, v, k) for k, v in baseline.items()}
    halt._write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", **REVIEW_BLOCKED,
        "run_artifacts": {"withheld": {p: "halt-record-only" for p in (HSRC, HTST)}},
    }))
    halt._write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": blobs}))
    halt._write(root, HSRC, HSRC_TREE)
    halt._write(root, HTST, HTST_TREE)


def _terminal_land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: REVIEW_BLOCKED}, repo_root=root / ".git")


def test_halted_record_commit_never_holds_one_of_the_product_test_pair_at_head(repo):
    _terminal_run(repo, {HSRC: HSRC_HEAD})

    out = _terminal_land(repo)

    source_landed = _head(repo, HSRC) == HSRC_TREE
    test_landed = _head(repo, HTST) == HTST_TREE
    assert source_landed == test_landed, (out.get("refused"), out.get("error"), out.get("withheld"))
    assert (repo / HSRC).read_text(encoding="utf-8") == HSRC_TREE
    assert (repo / HTST).read_text(encoding="utf-8") == HTST_TREE


def test_halted_record_commit_withholds_the_test_with_a_withheld_product(repo):
    peer = HSRC_HEAD.replace("OLD", "PEER")
    _terminal_run(repo, {HSRC: peer})

    out = _terminal_land(repo)

    assert out["withheld"].get(HSRC) and out["withheld"].get(HTST), out["withheld"]
    assert _head(repo, HSRC) == HSRC_HEAD and _head(repo, HTST) is None
    assert (repo / HTST).read_text(encoding="utf-8") == HTST_TREE
