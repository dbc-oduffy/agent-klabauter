"""Tests for the DoE bin/lib mirror-parity probe."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.plugin_health import doe_bin_forwarders as mod
from coordinator_core.testing.content_root import resolve_content_root

#: Read at import: conftest points the content root at a stub once a test runs.
_REAL_DOE = resolve_content_root()

#: The surface of DoE's sync script the probe uses, over two plain directories.
FAKE_SYNC = '''
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path

EXCEPTIONS = {"coordinator/bin/kept.py": "DoE-only behaviour"}


class AgentKlabauterUnresolved(RuntimeError):
    pass


@dataclass
class Report:
    differing: list[str] = field(default_factory=list)
    stale_exceptions: list[str] = field(default_factory=list)

    def pending(self):
        return [p for p in self.differing if p not in EXCEPTIONS]


def referenced_agent_klabauter_only(*args):
    raise AssertionError("the slow reference scan ran")


def resolve_agent_klabauter_root(root):
    raise AgentKlabauterUnresolved("repos.agent_klabauter unresolved")


def classify(content_root, agent_klabauter_root):
    referenced_agent_klabauter_only(content_root)
    names = sorted(p.relative_to(content_root).as_posix() for p in (content_root / "coordinator").rglob("*.py"))
    differing = [
        n for n in names
        if (agent_klabauter_root / n).is_file() and (agent_klabauter_root / n).read_bytes() != (content_root / n).read_bytes()
    ]
    return Report(differing, sorted(p for p in EXCEPTIONS if p not in differing)), {}
'''


@pytest.fixture()
def clones(tmp_path: Path):
    """In step: one identical file, one DoE-only file, one excepted file that differs."""
    doe, agent_klabauter = tmp_path / "doe", tmp_path / "agent-klabauter"
    for root in (doe, agent_klabauter):
        (root / "coordinator" / "bin").mkdir(parents=True)
    (doe / "setup").mkdir()
    (doe / mod.SYNC_SCRIPT).write_text(FAKE_SYNC, encoding="utf-8")
    for name, ours, theirs in (("same", "x = 1\n", "x = 1\n"), ("doe_only", "y = 1\n", None), ("kept", "a\n", "b\n")):
        (doe / f"coordinator/bin/{name}.py").write_text(ours, encoding="utf-8")
        if theirs is not None:
            (agent_klabauter / f"coordinator/bin/{name}.py").write_text(theirs, encoding="utf-8")
    return doe, agent_klabauter


def test_a_byte_mirror_with_no_forwarder_in_it_is_clean(clones) -> None:
    doe, agent_klabauter = clones
    assert mod.run(content_root=doe, agent_klabauter_root=agent_klabauter) == (0, [])


def test_a_differing_file_is_listed_with_the_repair(clones) -> None:
    doe, agent_klabauter = clones
    (doe / "coordinator/bin/same.py").write_text("x = 2\n", encoding="utf-8")
    rc, lines = mod.run(content_root=doe, agent_klabauter_root=agent_klabauter)
    assert rc == 1
    assert "  coordinator/bin/same.py" in lines
    assert any(mod.SYNC_SCRIPT in line and "--apply" in line for line in lines)
    assert not any("kept.py" in line or "doe_only.py" in line for line in lines)


def test_a_stale_exception_is_listed(clones) -> None:
    doe, agent_klabauter = clones
    (doe / "coordinator/bin/kept.py").write_text("b\n", encoding="utf-8")
    rc, lines = mod.run(content_root=doe, agent_klabauter_root=agent_klabauter)
    assert rc == 1 and lines[0].startswith("1 stale") and lines[1:] == ["  coordinator/bin/kept.py"]


def test_no_doe_clone_or_no_sync_script_is_a_note(clones, tmp_path: Path) -> None:
    doe, agent_klabauter = clones
    (doe / mod.SYNC_SCRIPT).unlink()
    for root in (tmp_path / "missing", doe):
        rc, lines = mod.run(content_root=root, agent_klabauter_root=agent_klabauter)
        assert rc == 0 and len(lines) == 1 and lines[0].startswith("[skip]")


def test_unregistered_agent_klabauter_is_a_note(clones) -> None:
    rc, lines = mod.run(content_root=clones[0])
    assert rc == 0 and lines == ["[skip] doe-bin-mirror: repos.agent_klabauter unresolved"]


@pytest.mark.parametrize("body", ["raise ValueError('boom')\n", "EXCEPTIONS = {}\n"], ids=["raises", "api-gone"])
def test_a_sync_script_that_cannot_run_is_not_reported_clean(clones, body) -> None:
    doe, agent_klabauter = clones
    (doe / mod.SYNC_SCRIPT).write_text(body, encoding="utf-8")
    rc, lines = mod.run(content_root=doe, agent_klabauter_root=agent_klabauter)
    assert rc == 1 and "did not run" in lines[0]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_real_sync_script_answers_the_probe() -> None:
    """Drift itself is not asserted: DoE resyncs on its own schedule."""
    if not _REAL_DOE or not (Path(_REAL_DOE) / mod.SYNC_SCRIPT).is_file():
        pytest.skip("no DoE clone with the sync script")
    _rc, lines = mod.run(content_root=Path(_REAL_DOE), agent_klabauter_root=Path(__file__).resolve().parents[3])
    assert not any("did not run" in line for line in lines), lines
