"""The import_closure leg of a ~30-file landing costs under 100ms process time, spawns nothing, and reads only closure paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import import_closure
from coordinator_core.authoring_leaks.tests._git_fixture import git, write
from coordinator_core.ops.dispatch_emit import land_deadline, landing_integrity

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

N = 30
BOUND_MS = 100.0
LEG_ENTRY = "landing_integrity.import_closure_findings"


@pytest.fixture
def landing(tmp_path: Path) -> list:
    git(tmp_path, "init", "-q")
    write(tmp_path, "pkg/__init__.py", "")
    for i in range(N):
        write(tmp_path, f"pkg/m{i}.py", f"def f{i}():\n    return {i}\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    paths = []
    for i in range(N):
        nxt = (i + 1) % N
        write(tmp_path, f"pkg/m{i}.py", f"from pkg.m{nxt} import f{nxt}\n\ndef f{i}():\n    return f{nxt}()\n")
        paths.append(f"pkg/m{i}.py")
    return paths


def _leg_rows(rows: list) -> list:
    return [r for r in rows if r["leg"].startswith("authoring_leaks.import_closure") or r["leg"] == LEG_ENTRY]


def test_leg_process_time_under_bound_without_spawns(tmp_path: Path, landing: list) -> None:
    with land_deadline.scope(60):
        found = landing_integrity.import_closure_findings(tmp_path, landing, [])
        rows = land_deadline.leg_receipt()

    assert found == []
    leg = _leg_rows(rows)
    assert leg
    assert sum(r["process_time_ms"] for r in leg) < BOUND_MS
    assert sum(r["spawns"] for r in leg) == 0
    assert not [r for r in rows if r["leg"] == "authoring_leaks.import_closure._read_text"]


def test_only_closure_paths_are_read_once_each(tmp_path: Path, landing: list, monkeypatch: pytest.MonkeyPatch) -> None:
    handed: list = []
    real_read = import_closure._read_text

    def spy_read(path):
        handed.append(Path(path).relative_to(tmp_path).as_posix())
        return real_read(path)

    monkeypatch.setattr(import_closure, "_read_text", spy_read)
    with land_deadline.scope(60):
        landing_integrity.import_closure_findings(tmp_path, landing, [])

    allowed = set(landing)
    for rel in landing:
        text = (tmp_path / rel).read_text(encoding="utf-8")
        tree = import_closure.parse_shared(text)
        allowed |= import_closure._needed_paths((rel, rec) for rec in import_closure.collect_imports(tree)[0])
    assert handed
    assert set(handed) <= allowed
    assert all(handed.count(p) == 1 for p in set(handed))
