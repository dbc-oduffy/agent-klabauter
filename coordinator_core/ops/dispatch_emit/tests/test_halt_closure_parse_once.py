"""The halt landing's closure passes share one parse and one import scan per file text, inside a `call_io_scope`."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import import_closure, module_attrs
from coordinator_core.authoring_leaks.tests._git_fixture import git, write
from coordinator_core.git import call_io_scope
from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.ops.dispatch_emit import (
    halt_landed_closure,
    halt_tree_check,
    land_deadline,
    landing_reach,
    own_hunk_candidate as ohc,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN = ["pkg/producer.py", "pkg/user.py", "pkg/helper.py", "pkg/tests/test_user.py", "pkg/tests/test_other.py"]
HELD = "pkg/producer.py"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/producer.py", "def old():\n    return 1\n")
    write(tmp_path, "pkg/user.py", "x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "head")
    write(tmp_path, "pkg/producer.py", "def old():\n    return 1\n\ndef fresh():\n    return 2\n")
    write(tmp_path, "pkg/user.py", "from pkg.producer import fresh\nx = fresh()\n")
    write(tmp_path, "pkg/helper.py", "from pkg import user\n")
    write(tmp_path, "pkg/tests/test_user.py", "from pkg import helper\n\ndef test_a():\n    pass\n")
    write(tmp_path, "pkg/tests/test_other.py", "def test_b():\n    pass\n")
    ch._definitions.cache_clear()
    ch._scan_source.cache_clear()
    import_closure._parse_recent.cache_clear()
    import_closure._target_bound_names.cache_clear()
    return tmp_path


def _passes(root: Path) -> tuple:
    broken = halt_tree_check.broken_paths(root, OWN, OWN)
    closed = ohc.close_over(root, OWN, [HELD], own_sources=OWN)
    landing = [p for p in OWN if p != HELD]
    view = halt_landed_closure.close_landing(root, landing, [], OWN, {HELD: "held"})
    return broken, closed, view, ohc.close_over(root, OWN, [HELD], own_sources=OWN)


def _count(monkeypatch) -> tuple:
    parses: Counter = Counter()
    scans: Counter = Counter()
    real_parse, real_scan = ast.parse, landing_reach._scan_imports

    def parse(source, *a, **k):
        parses[source] += 1
        return real_parse(source, *a, **k)

    def scan(text):
        scans[text] += 1
        return real_scan(text)

    monkeypatch.setattr(ast, "parse", parse)
    monkeypatch.setattr(landing_reach, "_scan_imports", scan)
    return parses, scans


def test_each_text_is_parsed_and_scanned_once_across_passes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parses, scans = _count(monkeypatch)
    with call_io_scope.call_io_scope():
        _passes(root)
    assert parses and scans
    assert max(parses.values()) == 1, [s for s, n in parses.items() if n > 1]
    assert max(scans.values()) == 1, [s for s, n in scans.items() if n > 1]


def test_a_file_rewritten_between_passes_is_parsed_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parses, _scans = _count(monkeypatch)
    with call_io_scope.call_io_scope():
        assert halt_tree_check.broken_paths(root, ["pkg/user.py"], []) == {}
        write(root, "pkg/user.py", "def broken(:\n")
        found = halt_tree_check.broken_paths(root, ["pkg/user.py"], [])
    assert found["pkg/user.py"].startswith("1: syntax error:")
    assert parses["def broken(:\n"] == 1


def test_scoped_and_unscoped_passes_return_the_same(root: Path) -> None:
    unscoped = _passes(root)
    with call_io_scope.call_io_scope():
        scoped = _passes(root)
    assert scoped == unscoped
    _broken, closed, (landing, pulled, withheld), _again = scoped
    assert closed["pkg/user.py"] == ohc.CONSUMER_REASON.format(
        why="imports pkg.producer.fresh, defined only in withheld pkg/producer.py"
    )
    assert closed["pkg/tests/test_user.py"] == ohc.TEST_OF_WITHHELD_REASON
    assert landing == ["pkg/helper.py", "pkg/tests/test_other.py"]
    assert pulled == []
    assert withheld == {
        HELD: "held",
        "pkg/user.py": halt_landed_closure.LOST_DEFINITION,
        "pkg/tests/test_user.py": ohc.TEST_OF_WITHHELD_REASON,
    }


def test_work_after_detect_is_charged_to_its_own_step(root: Path) -> None:
    with call_io_scope.call_io_scope(), land_deadline.scope(60):
        halt_landed_closure.close_landing(root, ["pkg/user.py"], [], OWN, {})
        legs = [row["leg"] for row in land_deadline.leg_receipt()]
    after = legs[legs.index("authoring_leaks.import_closure.detect") + 1]
    assert after == "halt_landed_closure.lost_definitions", legs
    assert {"halt_landed_closure.js_step", "halt_landed_closure.over_step"} <= set(legs)


def test_walk_nodes_matches_ast_walk() -> None:
    for module in (module_attrs, ch, ohc, import_closure):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        assert module_attrs.walk_nodes(tree) == list(ast.walk(tree))


def test_attribute_refs_binding_and_shadow_rules() -> None:
    source = (
        "import a.b\nfrom p import m, n\nif TYPE_CHECKING:\n    import hidden\n"
        "a.b.f()\nm.g\nn.h\nn = 1\nhidden.x\nm.g.deeper\n"
    )
    refs = module_attrs.attribute_refs(ast.parse(source), "pkg/x.py")
    assert [(r.module, r.name, r.lineno) for r in refs] == [("a.b", "f", 5), ("p.m", "g", 6)]
