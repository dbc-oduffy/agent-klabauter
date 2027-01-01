"""peer_hunk_gate sibling-spine reads are bounded per call: only rows touching the landing's paths are loaded,
parses are cached by git blob sha, and a plan with many unclosed HTML comment openers no longer costs
quadratic regex time."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.frontmatter import body_blocks
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_hold_release, peer_hunk_gate, run_dir_stat_cache

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATH = "pkg/execute_review.py"
OTHER = "pkg/other.py"
PLAN = "docs/plans/b.md"
RUN_A = "ask-20261118T000000-aaaaaa"
RUN_B = "ask-20261118T000001-bbbbbb"


@pytest.fixture(autouse=True)
def _clean_caches():
    run_dir_stat_cache.clear()
    peer_hunk_gate._BLOB_SPINES.clear()
    yield
    run_dir_stat_cache.clear()
    peer_hunk_gate._BLOB_SPINES.clear()


def _plan(rows: str, preamble: str = "") -> str:
    return f"# B\n\n{preamble}## Tasks\n\n```yaml plan-tasks\n{rows}```\n"


def _row(row_id: str, *writes: str, extra: str = "") -> str:
    body = "".join(f"    - {w}\n" for w in writes)
    return f"- id: {row_id}\n  title: row {row_id}\n{extra}  writes:\n{body}"


def _sibling(root: Path, run_id: str, plan_rel: str, plan_text: str) -> None:
    rdir = root / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    sizing_rel = f"state/sizings/{run_id}.yaml"
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")
    (root / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (root / sizing_rel).write_text(f'plan: "{plan_rel}"\n', encoding="utf-8")
    (root / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / plan_rel).write_bytes(plan_text.encode("utf-8"))  # LF on every OS: the spine locator reads LF fences


def _spines(root: Path, run_ids: list, wanted: list) -> dict:
    with peer_hunk_gate._spine_wanted(wanted):
        return peer_hunk_gate._sibling_spines(root, run_ids)


def test_rows_touching_the_wanted_paths_are_the_only_ones_answered(tmp_path: Path) -> None:
    text = _plan(_row("C0", PATH, "pkg/a.py") + _row("C1", "pkg/b.py") + _row("C2", "pkg/c.py"))
    _sibling(tmp_path, RUN_A, PLAN, text)
    assert _spines(tmp_path, [RUN_A], [PATH])[RUN_A] == {PATH, "pkg/a.py"}
    assert _spines(tmp_path, [RUN_A], ["pkg/nothing.py"])[RUN_A] == set()
    assert peer_hunk_gate._sibling_spines(tmp_path, [RUN_A])[RUN_A] == {PATH, "pkg/a.py", "pkg/b.py", "pkg/c.py"}


def test_a_row_not_touching_the_wanted_paths_is_not_loaded_whatever_its_other_keys_hold(tmp_path: Path) -> None:
    broken = "- id: C1\n  title: [unclosed\n  writes:\n    - pkg/b.py\n"
    text = _plan(_row("C0", PATH) + broken)
    _sibling(tmp_path, RUN_A, PLAN, text)
    assert _spines(tmp_path, [RUN_A], [PATH])[RUN_A] == {PATH}


def test_a_row_whose_writes_key_cannot_parse_still_holds_every_wanted_path(tmp_path: Path) -> None:
    text = _plan(_row("C0", "pkg/a.py") + "- id: C1\n  writes: [unclosed\n")
    _sibling(tmp_path, RUN_A, PLAN, text)
    assert isinstance(_spines(tmp_path, [RUN_A], [PATH])[RUN_A], Exception)


def test_a_writes_line_inside_a_block_scalar_is_not_the_rows_writes_key(tmp_path: Path) -> None:
    prose = "  body: |\n    writes: [unclosed\n    more\n"
    text = _plan("- id: C0\n" + prose + "  writes:\n    - pkg/a.py\n")
    _sibling(tmp_path, RUN_A, PLAN, text)
    assert _spines(tmp_path, [RUN_A], [PATH])[RUN_A] == set()


def test_inline_and_dash_line_writes_forms_are_read(tmp_path: Path) -> None:
    rows = f"- writes: [{PATH}]\n  id: C0\n- id: C1\n  writes: [pkg/a.py, 'pkg/b.py']\n"
    _sibling(tmp_path, RUN_A, PLAN, _plan(rows))
    assert _spines(tmp_path, [RUN_A], [PATH, "pkg/b.py"])[RUN_A] == {PATH, "pkg/a.py", "pkg/b.py"}


def test_a_spine_that_is_not_a_column_zero_row_list_is_parsed_whole(tmp_path: Path) -> None:
    rows = f"[{{id: C0, writes: [{PATH}]}}, {{id: C1, writes: [pkg/a.py]}}]\n"
    _sibling(tmp_path, RUN_A, PLAN, _plan(rows))
    assert _spines(tmp_path, [RUN_A], [PATH])[RUN_A] == {PATH}


def test_identical_plan_bytes_at_two_paths_parse_once_and_survive_a_restat(tmp_path: Path, monkeypatch) -> None:
    text = _plan(_row("C0", PATH))
    _sibling(tmp_path, RUN_A, PLAN, text)
    _sibling(tmp_path, RUN_B, "docs/plans/copy.md", text)
    calls: list = []
    real = peer_hunk_gate._rows_touching
    monkeypatch.setattr(peer_hunk_gate, "_rows_touching", lambda body, wanted: calls.append(1) or real(body, wanted))
    out = _spines(tmp_path, [RUN_A, RUN_B], [PATH])
    assert out[RUN_A] == out[RUN_B] == {PATH}
    assert len(calls) == 1
    (tmp_path / PLAN).write_bytes(text.encode("utf-8"))  # same bytes, new stat: the blob sha is unchanged
    run_dir_stat_cache.clear()
    _spines(tmp_path, [RUN_A], [PATH])
    assert len(calls) == 1
    (tmp_path / PLAN).write_bytes((text + "\n<!-- x -->\n").encode("utf-8"))
    _spines(tmp_path, [RUN_A], [PATH])
    assert len(calls) == 2


def test_blob_answers_are_held_in_the_release_scope_state(tmp_path: Path) -> None:
    _sibling(tmp_path, RUN_A, PLAN, _plan(_row("C0", PATH)))
    with halted_hold_release.release_scope():
        _spines(tmp_path, [RUN_A], [PATH])
        assert any(k[1] == frozenset({PATH}) for k in halted_hold_release._SCOPE.get()["sibling_blob_spines"])
    assert not peer_hunk_gate._BLOB_SPINES


def test_a_blob_sha_matches_git_hash_object() -> None:
    assert peer_hunk_gate._git_blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def _offending_plan(openers: int) -> str:
    """A plan quoting many `<!--` openers with no closer, ahead of its spine."""
    prose = "".join(f"see <!-- note {n}\n" for n in range(openers))
    return _plan(_row("C0", PATH), preamble=prose + "\n")


def test_unclosed_comment_openers_cost_linear_time_and_still_locate_the_spine() -> None:
    text = _offending_plan(6000)
    assert len(text) > 90_000
    start = time.process_time()
    located = body_blocks.locate_fenced_block(text)
    assert time.process_time() - start < 0.5  # the regex rescan cost seconds at this size
    assert located.status is body_blocks.LocateStatus.LOCATED
    assert PATH in located.body


@pytest.mark.parametrize(
    "text",
    [
        "a <!-- b --> c <!-- d\n--> e",
        "<!--x--><!--y-->",
        "<!-->z-->",
        "<!-- open only",
        "no comments",
        "<!--a--> mid <!-- unclosed <!-- also",
        "<!---->",
    ],
)
def test_comment_blanking_is_length_preserving_and_matches_the_regex_reading(text: str) -> None:
    import re

    expected = re.sub(r"<!--.*?-->", lambda m: " " * len(m.group(0)), text, flags=re.DOTALL)
    assert body_blocks._blank_comments(text) == expected


def test_a_sibling_with_the_offending_plan_shape_is_read_within_a_process_time_bound(tmp_path: Path) -> None:
    _sibling(tmp_path, RUN_A, PLAN, _offending_plan(6000))
    start = time.process_time()
    spine = _spines(tmp_path, [RUN_A], [PATH])[RUN_A]
    assert time.process_time() - start < 0.5
    assert spine == {PATH}


def _count_yaml_loads(monkeypatch) -> list:
    import yaml

    calls: list = []
    real = yaml.load
    monkeypatch.setattr(yaml, "load", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_unrelated_siblings_cost_one_plan_read_and_one_yaml_load_each_however_many_rows(tmp_path: Path, monkeypatch) -> None:
    run_ids = [f"ask-20261118T0000{n:02d}-{n:06x}" for n in range(30)]
    for n, run_id in enumerate(run_ids):
        rows = _row("C0", f"pkg/own{n}.py") + f"- id: C1\n  title: t\n  writes: [pkg/x{n}.py, pkg/y{n}.py]\n"
        rows += "".join(_row(f"R{k}", f"pkg/r{n}_{k}.py") for k in range(8))
        _sibling(tmp_path, run_id, f"docs/plans/p{n}.md", _plan(rows))
    reads: list = []
    real_read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self.name) or real_read(self))
    loads = _count_yaml_loads(monkeypatch)
    spines = _spines(tmp_path, run_ids, [PATH])
    assert all(spines[r] == set() for r in run_ids)
    plan_reads = [n for n in reads if n.startswith("p") and n.endswith(".md")]
    assert len(plan_reads) == len(run_ids)  # one read per plan, however many rows
    assert len(loads) == len(run_ids)  # each sibling's sizing only: no plan row is loaded


def test_unrelated_rows_that_are_not_plain_share_one_yaml_load_per_plan(tmp_path: Path, monkeypatch) -> None:
    rows = "".join(f"- id: R{k}\n  writes: ['pkg/q{k}.py']\n" for k in range(8))
    _sibling(tmp_path, RUN_A, PLAN, _plan(rows))
    loads = _count_yaml_loads(monkeypatch)
    assert _spines(tmp_path, [RUN_A], [PATH])[RUN_A] == set()
    assert len(loads) == 2  # the sizing and one combined plan load


def test_the_combined_fragment_load_still_raises_on_one_bad_writes_key_and_still_finds_a_touching_row(tmp_path: Path) -> None:
    bad = _plan(_row("C0", "pkg/a.py") + _row("C1", "pkg/b.py") + "- id: C2\n  writes: {a: [unclosed\n")
    _sibling(tmp_path, RUN_A, PLAN, bad)
    assert isinstance(_spines(tmp_path, [RUN_A], [PATH])[RUN_A], Exception)
    good = _plan(_row("C0", "pkg/a.py") + "- id: C1\n  writes:\n  - pkg/b.py\n" + _row("C2", PATH, "pkg/c.py"))
    _sibling(tmp_path, RUN_B, "docs/plans/good.md", good)
    assert _spines(tmp_path, [RUN_B], ["pkg/b.py", PATH])[RUN_B] == {"pkg/b.py", PATH, "pkg/c.py"}


def test_the_gate_holds_a_sibling_whose_row_touches_the_landing_path_and_not_one_that_does_not(tmp_path: Path) -> None:
    import subprocess

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.session import core as session_core

    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(
        ["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    own = "5e1f0000-0000-4000-8000-0000000000c1"
    session_core.init(own, cwd=str(root))
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    hold, free = f"ask-{stamp}-a1a1a1", f"ask-{stamp}-b2b2b2"
    _sibling(root, hold, "docs/plans/hold.md", _plan(_row("C0", PATH)))
    _sibling(root, free, "docs/plans/free.md", _plan(_row("C0", OTHER)))
    for run_id in (hold, free):
        run_token.mint(root, run_id, "b.mjs", session_id=own)
    holds = peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH])
    assert holds == [(PATH, hold)]
    assert peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [OTHER], [OTHER]) == [(OTHER, free)]


def _leg(name: str, secs: float, cpu_ms: float) -> dict:
    return {"leg": name, "elapsed_secs": secs, "process_time_ms": cpu_ms, "child_cpu_ms": 0.0, "spawns": 0}


def test_a_halt_names_the_costliest_span_of_a_recurring_leg_not_its_first() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    legs = [
        _leg("peer_hunk_gate.sibling_spine", 0.002, 15.6),
        _leg("peer_hunk_gate.sibling_spine", 0.003, 0.0),
        _leg("peer_hunk_gate.sibling_spine", 3.296, 1500.0),
        _leg("land_run.receipts", 0.021, 15.6),
    ]
    overrun = land_deadline.receipt_fields(land_deadline.LandDeadlineExceeded("clean_overlay_verify.reverify_on_mismatch", legs))["overrun"]
    assert overrun["step"] == "peer_hunk_gate.sibling_spine"
    assert overrun["measured_secs"] == 3.296  # the first span of the name measured 0.002s
