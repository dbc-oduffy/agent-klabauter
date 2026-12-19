"""import_closure.detect over a halted-shape landing set (five ~270KB .py files, 1.37MB) stays under 500ms process time,
and the statement-only import collector returns the records `collect_imports` does."""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import HeadView, import_closure
from coordinator_core.authoring_leaks.tests._git_fixture import git, write
from coordinator_core.ops.dispatch_emit import land_deadline
from coordinator_core.pyimports import collect_imports

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

FILES = 5
BOUND_S = 0.5
_BODY_LINE = "    out_{i} = helper(alpha, beta=gamma(delta, [x for x in range(3)]), key=lambda v: v.attr.call(v, 1))\n"


def _source(n: int, with_import: bool) -> str:
    head = "from pkg.dep import value\n" if with_import else ""
    body = "".join(_BODY_LINE.format(i=i) for i in range(2800))
    return f"{head}\n\ndef run_{n}(alpha, gamma, delta, helper):\n{body}    return value\n"


@pytest.fixture
def halted_landing(tmp_path: Path) -> list:
    git(tmp_path, "init", "-q")
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/dep.py", "value = 1\n")
    for n in range(FILES):
        write(tmp_path, f"pkg/big{n}.py", _source(n, False))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    for n in range(FILES):
        write(tmp_path, f"pkg/big{n}.py", _source(n, True))
    return [f"pkg/big{n}.py" for n in range(FILES)]


def test_detect_over_halted_shape_set_under_bound(
    tmp_path: Path, halted_landing: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_visitor(tree):
        raise AssertionError("detect walked every expression through the full import visitor")

    monkeypatch.setattr(import_closure, "collect_imports", full_visitor)
    total = sum((tmp_path / p).stat().st_size for p in halted_landing)
    assert total > 1_300_000
    head = HeadView(tmp_path, halted_landing)
    with land_deadline.scope(60):
        start = time.process_time()
        found = import_closure.detect(tmp_path, halted_landing, head)
        elapsed = time.process_time() - start
    assert found == []
    assert elapsed < BOUND_S


def test_import_collection_is_faster_than_the_full_visitor(halted_landing: list, tmp_path: Path) -> None:
    tree = ast.parse((tmp_path / halted_landing[0]).read_text(encoding="utf-8"))
    start = time.process_time()
    for _ in range(3):
        collect_imports(tree)
    full = time.process_time() - start
    start = time.process_time()
    for _ in range(3):
        import_closure._import_records(tree)
    cut = time.process_time() - start
    assert cut * 3 < full


_SHAPES = '''
import a.b, c
from . import x
from ..m import y as z, w
if TYPE_CHECKING:
    import hidden
    from hidden2 import q
else:
    import shown
try:
    import t1
except ImportError:
    import fb
else:
    import t2
finally:
    import t3
class K:
    import inclass
    def f(self):
        from inner import i
        with open("p") as h:
            import inwith
        for _ in range(2):
            import infor
        else:
            import inforelse
        while False:
            import inwhile
        x = lambda: __import__("dyn")
async def g():
    async with k:
        import asyncwith
    async for _ in k:
        import asyncfor
match cmd:
    case 1:
        import case1
    case _:
        from case2 import c2
'''


def test_import_records_match_collect_imports() -> None:
    tree = ast.parse(_SHAPES)
    assert import_closure._import_records(tree) == collect_imports(tree)[0]
    assert "hidden" not in {r.module for r in import_closure._import_records(tree)}


def test_import_records_match_collect_imports_on_package_sources() -> None:
    here = Path(import_closure.__file__).resolve().parent
    sources = sorted(here.rglob("*.py"))[:60]
    assert sources
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert import_closure._import_records(tree) == collect_imports(tree)[0], path.name
