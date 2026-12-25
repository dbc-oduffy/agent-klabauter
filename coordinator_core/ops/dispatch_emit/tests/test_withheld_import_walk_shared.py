"""The withheld-test walk reads and parses each distinct file once per pass and answers as an unshared walk does."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import HeadView, import_closure
from coordinator_core.ops.dispatch_emit import halted_record_eviction as ev
from coordinator_core.ops.dispatch_emit import landing_reach
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

PRODUCT = "product/held.py"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> tuple:
    for rel, text in {
        PRODUCT: "VALUE = 1\n",
        "pkg/__init__.py": "",
        "pkg/hub.py": "from pkg import a, b, broken\n",
        "pkg/a.py": "from . import b\n",
        "pkg/b.py": "from pkg import a\nfrom pkg import deep\n",
        "pkg/broken.py": "def (:\n",
        "pkg/deep.py": "import product.held\n",
        "pkg/clean.py": "VALUE = 2\n",
        "pkg/other.py": "VALUE = 2\n",
    }.items():
        _write(tmp_path, rel, text)
    tests = []
    for i in range(20):
        rel = f"tests/test_t{i:02d}.py"
        if i == 0:
            text = "import pkg.clean\nimport pkg.other\nimport no.such.module\n"
        elif i == 1:
            text = "def (:\n"
        elif i == 2:
            text = f"PATH = '{PRODUCT}'\n"
        elif i % 2:
            text = f"from pkg import clean\n\ndef test_{i}():\n    pass\n"
        else:
            text = f"from pkg import hub\n\ndef test_{i}():\n    pass\n"
        _write(tmp_path, rel, text)
        tests.append(rel)
    tests.append("tests/test_missing.py")
    return tmp_path, tests


def _unshared(root: Path, tests: list) -> dict:
    found = {}
    for rel in tests:
        reached = ev._reached_withheld(root, rel, {PRODUCT})
        if reached is not None:
            found[rel] = f"{ev.WITHHELD_WITH_PRODUCT}: {reached}"
    return found


def _count(monkeypatch: pytest.MonkeyPatch) -> tuple:
    parses: list = []
    reads: list = []
    real_parse, real_read = ast.parse, Path.read_text

    def parse(source, *a, **k):
        parses.append(source)
        return real_parse(source, *a, **k)

    def read_text(self, *a, **k):
        if self.suffix == ".py":
            reads.append(self.as_posix())
        return real_read(self, *a, **k)

    monkeypatch.setattr(ast, "parse", parse)
    monkeypatch.setattr(Path, "read_text", read_text)
    return parses, reads


def test_one_pass_reads_and_parses_each_file_once_with_the_unshared_answers(tree, monkeypatch) -> None:
    root, tests = tree
    expected = _unshared(root, tests)
    assert expected["tests/test_t04.py"] and expected["tests/test_t02.py"]
    assert "tests/test_t00.py" not in expected and "tests/test_missing.py" not in expected

    parses, reads = _count(monkeypatch)
    paths, withheld = list(tests), {PRODUCT: "held"}
    ev.withhold_tests_of_withheld_product(root, paths, withheld)

    withheld.pop(PRODUCT)
    assert withheld == expected
    assert paths == [t for t in tests if t not in expected]
    assert len(reads) == len(set(reads))
    assert len(parses) == len(set(parses))


def test_a_new_pass_reads_a_rewritten_file_again(tree) -> None:
    root, _tests = tree
    with ohc.shared_imports():
        paths, withheld = ["tests/test_t03.py"], {PRODUCT: "held"}
        ev.withhold_tests_of_withheld_product(root, paths, withheld)
        assert paths == ["tests/test_t03.py"]
        _write(root, "pkg/clean.py", "import product.held\n")
        ev.withhold_tests_of_withheld_product(root, paths, withheld)
    assert paths == []
    assert withheld["tests/test_t03.py"] == f"{ev.WITHHELD_WITH_PRODUCT}: {PRODUCT}"


def test_one_failed_read_does_not_fail_another_test(tree, monkeypatch) -> None:
    root, _tests = tree
    real_read = Path.read_text

    def read_text(self, *a, **k):
        if self.name == "test_t03.py":
            raise PermissionError(self.name)
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read_text)
    paths, withheld = ["tests/test_t03.py", "tests/test_t05.py"], {PRODUCT: "held"}
    ev.withhold_tests_of_withheld_product(root, paths, withheld)
    assert paths == ["tests/test_t05.py"]
    assert withheld["tests/test_t03.py"].endswith("(unanalysable)")


def test_the_scan_scope_ends_with_its_outermost_exit(monkeypatch) -> None:
    text = "import os\n"
    scans: list = []
    real = landing_reach._scan_imports
    monkeypatch.setattr(landing_reach, "_scan_imports", lambda source: (scans.append(source), real(source))[1])
    with ohc.shared_imports():
        with ohc.shared_imports():
            ohc._import_statements(text)
        ohc._import_statements(text)
    assert len(scans) == 1
    ohc._import_statements(text)
    assert len(scans) == 2


def test_detect_parses_each_text_once_past_the_lru_bounds(tmp_path: Path, monkeypatch) -> None:
    count = 200
    # An indented binding defeats the line scan, so every target name lookup needs the tree.
    for i in range(count):
        _write(tmp_path, f"targets/t{i:03d}.py", f"if True:\n    NAME_{i} = {i}\n")
    body = "".join(f"from targets.t{i:03d} import NAME_{i}\n" for i in range(count))
    gate = [f"targets/t{i:03d}.py" for i in range(count)] + ["first.py", "second.py"]
    _write(tmp_path, "first.py", body + "from targets.t000 import ABSENT\n")
    _write(tmp_path, "second.py", body + "ORDINAL = 2\n")
    import_closure._parse_recent.cache_clear()
    import_closure._target_bound_names.cache_clear()
    monkeypatch.setattr(import_closure, "HeadView", HeadView)
    parses, _reads = _count(monkeypatch)

    class _NoHead:
        def __init__(self, *a, **k) -> None:
            pass

        def head_text(self, rel):
            return None

        def in_head(self, rel):
            return False

        def worktree_differs(self, rel):
            return True

    monkeypatch.setattr(import_closure, "HeadView", _NoHead)
    found = import_closure.detect(tmp_path, gate, _NoHead())

    assert [f.path for f in found] == ["first.py"]
    assert "ABSENT" in found[0].detail
    assert len(parses) == len(set(parses))
