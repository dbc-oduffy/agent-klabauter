
from __future__ import annotations
from .conftest import REVIEW_KW

import logging
import re

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.emit import compose_script
from coordinator_core.ops.dispatch_emit.pathspec import (
    DirectoryShapedWriteError,
    NoWritesDeclaredError,
    commit_pathspec,
    commit_prefixes,
    terminal_test_scope,
)
from coordinator_core.ops.dispatch_emit.spine_read import (
    UNDECLARED,
    EmitterRow,
    FileShapedPrefixError,
    InvalidFieldTypeError,
    read_spine,
)
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow, build_waves
from pathlib import Path

_HEADER = "# fixture plan\n\n## Tasks\n\n"
_AUDITS = "state/audits/"


def _write_plan(tmp_path, body: str):
    path = tmp_path / "plan.md"
    path.write_text(_HEADER + "```yaml plan-tasks\n" + body + "\n```\n", encoding="utf-8")
    return path


def _row(id_, writes, writes_under=(), reads=None) -> EmitterRow:
    return EmitterRow(
        id=id_,
        title=f"title-{id_}",
        surface="test",
        writes=writes,
        reads=reads or [],
        depends_on=[],
        writes_under=tuple(writes_under),
    )


def _wave_row(id_, writes, writes_under=()) -> WaveRow:
    return WaveRow(
        id=id_,
        title=f"title-{id_}",
        surface="dispatch_emit",
        writes=writes,
        reads=[],
        depends_on=[],
        writes_under=tuple(writes_under),
    )


def test_a_prefix_only_row_reads_as_declared_empty_writes(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: dated audit
  surface: state/audits
  writes_under:
    - state/audits/
"""
    (row,) = read_spine(_write_plan(tmp_path, body))
    assert row.writes == []
    assert row.writes_under == (_AUDITS,)


def test_a_row_without_the_key_keeps_undeclared_writes_and_no_prefix(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: nothing declared
  surface: some/surface
"""
    (row,) = read_spine(_write_plan(tmp_path, body))
    assert row.writes is UNDECLARED
    assert row.writes_under == ()


def test_a_backslash_terminated_prefix_is_accepted(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: windows-authored prefix
  surface: state/audits
  writes_under:
    - "state\\\\audits\\\\"
"""
    (row,) = read_spine(_write_plan(tmp_path, body))
    assert row.writes_under == ("state/audits/",)


def test_a_file_shaped_prefix_is_refused_naming_row_and_entry(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: file in the prefix field
  surface: state/audits
  writes_under:
    - state/audits/report.md
"""
    with pytest.raises(FileShapedPrefixError) as excinfo:
        read_spine(_write_plan(tmp_path, body))
    assert "C1" in str(excinfo.value)
    assert "state/audits/report.md" in str(excinfo.value)


def test_a_scalar_prefix_is_refused(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: scalar prefix
  surface: state/audits
  writes_under: state/audits/
"""
    with pytest.raises(InvalidFieldTypeError):
        read_spine(_write_plan(tmp_path, body))


def test_an_epistemic_premise_gated_prefix_row_is_not_held_out(tmp_path: Path) -> None:
    # The holdout keys on UNDECLARED writes. A prefix row has declared where
    # it writes, so it must be scheduled after its gate, not held.
    body = """\
- id: C1
  title: decides
  surface: a.py
  writes:
    - a.py
- id: C2
  title: records the verdict in a dated audit
  surface: state/audits
  writes_under:
    - state/audits/
  depends_on:
    - chunk: C1
      gate_kind: epistemic-premise
"""
    waves = build_waves(read_spine(_write_plan(tmp_path, body)))
    assert [[row.id for row in wave] for wave in waves] == [["C1"], ["C2"]]
    assert waves[1][0].writes_under == (_AUDITS,)


def test_two_rows_under_one_prefix_cannot_share_a_wave() -> None:
    waves = build_waves([_row("C1", [], [_AUDITS]), _row("C2", [], [_AUDITS])])
    assert len(waves) == 2


def test_a_prefix_and_a_file_beneath_it_cannot_share_a_wave() -> None:
    waves = build_waves(
        [_row("C1", [], [_AUDITS]), _row("C2", ["state/audits/2026-09-11-x.md"])]
    )
    assert len(waves) == 2


def test_disjoint_prefixes_share_a_wave() -> None:
    waves = build_waves([_row("C1", [], [_AUDITS]), _row("C2", [], ["state/lessons/"])])
    assert len(waves) == 1


def test_a_reader_under_a_prefix_lands_after_its_writer() -> None:
    rows = [
        _row("C2", ["b.py"], reads=["state/audits/2026-09-11-x.md"]),
        _row("C1", [], [_AUDITS]),
    ]
    waves = build_waves(rows)
    assert [[row.id for row in wave] for wave in waves] == [["C1"], ["C2"]]


def test_a_reader_of_the_prefixs_own_ancestor_lands_after_its_writer() -> None:
    rows = [
        _row("C2", ["b.py"], reads=["state/"]),
        _row("C1", [], [_AUDITS]),
    ]
    waves = build_waves(rows)
    assert [[row.id for row in wave] for wave in waves] == [["C1"], ["C2"]]


def test_two_rows_sharing_a_backslash_spelled_prefix_from_a_spine_cannot_share_a_wave(
    tmp_path: Path,
) -> None:
    body = """\
- id: C1
  title: first dated audit
  surface: state/audits
  writes_under:
    - "state\\\\audits\\\\"
- id: C2
  title: second dated audit
  surface: state/audits
  writes_under:
    - "state\\\\audits\\\\"
"""
    waves = build_waves(read_spine(_write_plan(tmp_path, body)))
    assert len(waves) == 2


def test_a_prefix_only_wave_returns_an_empty_static_pathspec_without_refusing(caplog: pytest.LogCaptureFixture) -> None:
    wave = [_wave_row("C1", [], [_AUDITS])]
    with caplog.at_level(logging.WARNING):
        assert commit_pathspec(wave) == []
    assert "writes: [] declared" not in caplog.text
    assert commit_prefixes(wave) == [("C1", (_AUDITS,))]


def test_prefixes_stay_attributed_to_their_own_row() -> None:
    wave = [
        _wave_row("C1", ["a.py"]),
        _wave_row("C2", [], [_AUDITS]),
        _wave_row("C3", [], ["state/lessons/"]),
    ]
    assert commit_pathspec(wave) == ["a.py"]
    assert commit_prefixes(wave) == [("C2", (_AUDITS,)), ("C3", ("state/lessons/",))]


def test_an_all_empty_wave_without_a_prefix_still_refuses() -> None:
    with pytest.raises(NoWritesDeclaredError):
        commit_pathspec([_wave_row("C1", []), _wave_row("C2", [])])


def test_the_directory_shaped_refusal_names_the_prefix_spelling() -> None:
    with pytest.raises(DirectoryShapedWriteError) as excinfo:
        commit_pathspec([_wave_row("C1", [_AUDITS])])
    assert "writes_under:" in str(excinfo.value)


def test_a_prefix_only_spine_has_a_legitimately_empty_test_scope() -> None:
    assert terminal_test_scope([[_wave_row("C1", [], [_AUDITS])]]) == []


def test_a_prefix_only_wave_still_names_its_prefix_in_the_row_prompt() -> None:
    script = compose_script(
        [[_wave_row("C1", [], [_AUDITS])]],
        name="wf",
        description="prefix wave",
        plan_path="docs/plans/fake-plan.md", **REVIEW_KW,
    )
    assert "state/audits/" in script


def test_the_executor_names_its_own_prefix_files_and_never_runs_porcelain_over_the_prefix() -> None:
    contract = emit._row_return_contract(
        _wave_row("C1", ["a.py"], [_AUDITS]), "docs/plans/2026-09-11-x.md"
    )
    assert "created-under-prefix:" in contract
    footprint = re.search(r"not a fence: (.*?)\. Create and edit", contract).group(1)
    assert _AUDITS in footprint
    (porcelain,) = [
        paths
        for paths in re.findall(r"git status --porcelain -- (.*?) \| cut", contract)
        if paths != "<footprint paths>"
    ]
    assert "a.py" in porcelain
    assert "state/audits" not in porcelain


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_gitignored_batch_with_a_prefix_still_keeps_its_commit_phase(tmp_path: Path) -> None:
    import subprocess as _subprocess

    repo = tmp_path / "r"
    repo.mkdir()

    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def _git(*args, check: bool = True):
        return _subprocess.run(
            ["git", *args], cwd=str(repo), capture_output=True, text=True, check=check, **no_console_creationflags()
        )

    _git("init", "-q", "-b", "work/z")
    _git("config", "user.email", "t@local")
    _git("config", "user.name", "t")
    (repo / ".gitignore").write_text("registry/registry.db\n", encoding="utf-8")
    (repo / "registry").mkdir()
    _git("add", "-A")
    _git("commit", "-q", "-m", "seed")

    waves = [[_wave_row("C1", ["registry/registry.db"], [_AUDITS])]]
    script = compose_script(waves, name="wf", description="ignored+prefix", repo_root=repo, **REVIEW_KW)

    from coordinator_core.ops.dispatch_emit.commit_request import parse_marker

    request = parse_marker(script)
    assert request is not None
    assert request.chunks[0].prefixes == (_AUDITS,)


def test_a_row_without_prefixes_gets_no_prefix_claim_field() -> None:
    contract = emit._row_return_contract(
        _wave_row("C1", ["a.py"]), "docs/plans/2026-09-11-x.md"
    )
    assert "created-under-prefix:" not in contract
