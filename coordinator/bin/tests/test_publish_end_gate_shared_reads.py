"""The three end-of-run publish gates read each payload file once and fail when they read nothing.

Drives the private-name, live-identifier and repo-key-literal dispatchers in round order under one
`GateReads` and counts real opens by patching `Path.open` and `Path.read_bytes`. The private name is
built from parts: a literal here would be scrubbed from the published copy of this test.

Run: python -m pytest coordinator/bin/tests/test_publish_end_gate_shared_reads.py -q
"""

from __future__ import annotations

import collections
import importlib.util
import sys
import types
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

_BIN_DIR = Path(__file__).resolve().parent.parent
_NAME = "doe" + "-claude"
_GATES = ("private_name", "live_identifier", "repo_key_literal")
_PAYLOAD = 6


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_end_gate_shared_reads_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
_CTX = types.SimpleNamespace(engine_agent_klabauter=object())

_RENAMES = {
    "hooks": ["substitute"],
    "substitute": [
        {"key": "LIVE_BAD", "value": "LIVE_RENAMED"},
        {"key": "repos.bad", "value": "repos.renamed"},
    ],
}


class _Row:
    """One row over a plain (non-git) source dir, publishing into `<repo>/<sub>`."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str = "row", sub: str = "", repo: str = "mirror") -> None:
        from coordinator_core.percolate import engine

        monkeypatch.setattr(publish, "_gate_state_dir", lambda git_dir: git_dir / "agent-klabauter-gate-result")
        monkeypatch.setattr(engine, "_transform_memo_dir", lambda: tmp_path / "memo")
        self.tmp = tmp_path
        self.src = tmp_path / f"src-{name}"
        self.src.mkdir(exist_ok=True)
        (tmp_path / repo / ".git").mkdir(parents=True, exist_ok=True)
        for i in range(_PAYLOAD - 1):
            self.write(f"f{i}.py", f'import os\nx = os.environ.get("KEY_{i}")\n')
        self.write("README.md", "plain prose\n")
        self.target = types.SimpleNamespace(
            name=name, source_dir=self.src, dest_dir=tmp_path / repo / sub if sub else tmp_path / repo, allowlist=""
        )
        self.section = _RENAMES

    def write(self, rel: str, text: str) -> None:
        (self.src / rel).write_text(text, encoding="utf-8")

    def rows(self) -> "list[tuple]":
        return [(self.target, self.section)]


def _round(rows, tmp_path, *, scopes=None, unions=(), union_scopes=None):
    """`(verdicts per gate, stats)` of one round: the three gates in round order under one reader."""
    publish._gate_reads_begin()
    reads = publish._GATE_READS
    try:
        verdicts = {
            "private_name": publish.dispatch_end_of_run_private_name_gate(
                _CTX, rows, list(unions), percolate_root=tmp_path, round_pinned_shas={},
                row_scopes=scopes, union_scopes=union_scopes,
            ),
            "live_identifier": publish.dispatch_end_of_run_live_identifier_gate(_CTX, rows, row_scopes=scopes),
            "repo_key_literal": publish.dispatch_end_of_run_repo_key_literal_gate(_CTX, rows, row_scopes=scopes),
        }
        stats = (
            {
                "opens": reads.opens["payload"],
                "requests": reads.requests["payload"],
                "files": reads.distinct["payload"],
                "totals": {k: dict(v) for k, v in reads.totals.items()},
            }
            if reads is not None
            else {}
        )
    finally:
        publish._gate_reads_end()
    return verdicts, stats


def _judged(stats: dict, gate: str) -> int:
    totals = stats["totals"]
    if gate == "repo_key_literal":
        return max(totals.get(k, {}).get("judged", 0) for k in ("repo_key_literal.drift", "repo_key_literal.codename"))
    return totals[gate]["judged"]


def _reused(stats: dict, gate: str) -> int:
    totals = stats["totals"]
    if gate == "repo_key_literal":
        return min(totals.get(k, {}).get("reused", 0) for k in ("repo_key_literal.drift",))
    return totals[gate]["reused"]


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch):
    """Count real opens of paths under any `src-` dir, keyed by path."""
    counts: "collections.Counter[str]" = collections.Counter()
    real_open, real_read_bytes = Path.open, Path.read_bytes
    nested = [0]

    def counted_open(self, *args, **kwargs):
        if not nested[0] and "/src-" in str(self):
            counts[str(self)] += 1
        return real_open(self, *args, **kwargs)

    def counted_read_bytes(self, *args, **kwargs):
        if "/src-" in str(self):
            counts[str(self)] += 1
        nested[0] += 1
        try:
            return real_read_bytes(self, *args, **kwargs)
        finally:
            nested[0] -= 1

    monkeypatch.setattr(Path, "open", counted_open)
    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    return counts


def test_each_payload_file_is_opened_once_across_the_three_gates(tmp_path, monkeypatch, opens):
    row = _Row(tmp_path, monkeypatch)
    opens.clear()
    verdicts, stats = _round(row.rows(), tmp_path)
    assert verdicts == {g: True for g in _GATES}
    assert stats["files"] == _PAYLOAD and stats["opens"] == _PAYLOAD
    assert stats["requests"] > stats["opens"]
    assert len(opens) == _PAYLOAD and set(opens.values()) == {1}


def test_a_second_round_judges_nothing_and_still_opens_each_file_once(tmp_path, monkeypatch, opens):
    row = _Row(tmp_path, monkeypatch)
    _round(row.rows(), tmp_path)
    opens.clear()
    verdicts, stats = _round(row.rows(), tmp_path)
    assert verdicts == {g: True for g in _GATES}
    assert all(_judged(stats, g) == 0 for g in _GATES)
    assert all(_reused(stats, g) > 0 for g in _GATES)
    assert len(opens) == _PAYLOAD and set(opens.values()) == {1}


def test_editing_one_file_judges_that_file_only(tmp_path, monkeypatch):
    row = _Row(tmp_path, monkeypatch)
    _round(row.rows(), tmp_path)
    row.write("f2.py", 'import os\nx = os.environ.get("KEY_CHANGED")\n')
    verdicts, stats = _round(row.rows(), tmp_path)
    assert verdicts == {g: True for g in _GATES}
    assert [_judged(stats, g) for g in _GATES] == [1, 1, 1]


_PLANTS = {
    "private_name": ("f1.py", f"# written for {_NAME}\n"),
    "live_identifier": ("f1.py", 'import os\nx = os.environ.get("LIVE_BAD")\n'),
    "repo_key_literal": ("f1.py", 'KEY = "repos.bad"\n'),
}


@pytest.mark.parametrize("gate", _GATES)
def test_a_planted_violation_is_refused_cold_and_again_when_served_from_the_store(tmp_path, monkeypatch, gate):
    row = _Row(tmp_path, monkeypatch)
    rel, text = _PLANTS[gate]
    row.write(rel, text)
    cold, cold_stats = _round(row.rows(), tmp_path)
    assert cold[gate] is False
    assert all(cold[other] for other in _GATES if other != gate)
    warm, warm_stats = _round(row.rows(), tmp_path)
    assert warm[gate] is False
    assert _judged(warm_stats, gate) == 0 and _judged(cold_stats, gate) > 0


def test_rows_of_one_mirror_with_different_prefixes_do_not_share_a_verdict(tmp_path, monkeypatch):
    first = _Row(tmp_path, monkeypatch, name="one", sub="a")
    second = _Row(tmp_path, monkeypatch, name="two", sub="b")
    _round(first.rows(), tmp_path)
    _, again = _round(first.rows(), tmp_path)
    assert all(_judged(again, g) == 0 for g in _GATES)
    _, other = _round(second.rows(), tmp_path)
    assert all(_judged(other, g) > 0 for g in _GATES)
    assert all(_reused(other, g) == 0 for g in _GATES)


@pytest.mark.parametrize("gate", _GATES)
def test_a_row_with_a_missing_source_dir_fails_its_gate(tmp_path, monkeypatch, capsys, gate):
    row = _Row(tmp_path, monkeypatch, name="gone")
    row.target.source_dir = tmp_path / "does-not-exist"
    verdicts, _ = _round(row.rows(), tmp_path)
    assert verdicts[gate] is False
    err = capsys.readouterr().err
    assert "gone" in err and "not a directory" in err


@pytest.mark.parametrize("gate", _GATES)
def test_a_full_scan_of_zero_files_fails_its_gate(tmp_path, monkeypatch, capsys, gate):
    row = _Row(tmp_path, monkeypatch, name="hollow")
    empty = tmp_path / "src-empty"
    empty.mkdir()
    row.target.source_dir = empty
    verdicts, _ = _round(row.rows(), tmp_path)
    assert verdicts[gate] is False
    assert "hollow" in capsys.readouterr().err


def test_a_warm_row_with_an_empty_changed_set_still_passes(tmp_path, monkeypatch):
    row = _Row(tmp_path, monkeypatch)
    init_repo_from_template(row.src)
    git_setup.run(["git", "-C", str(row.src), "add", "-A"], check=True)
    verdicts, _ = _round(row.rows(), tmp_path)
    assert verdicts == {g: True for g in _GATES}
    verdicts, stats = _round(row.rows(), tmp_path, scopes={"row": (set(), None)})
    assert verdicts == {g: True for g in _GATES}
    assert stats["files"] == 0


def test_an_assembled_tree_that_is_missing_or_cold_and_empty_fails_the_private_name_gate(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    repo = tmp_path / "mirror"
    missing = tmp_path / "no-such-union"
    verdicts, _ = _round(row.rows(), tmp_path, unions=[("mirror", missing)], union_scopes={missing: (repo, None, True)})
    assert verdicts["private_name"] is False
    assert "not a directory" in capsys.readouterr().err

    hollow = tmp_path / "hollow-union"
    hollow.mkdir()
    verdicts, _ = _round(row.rows(), tmp_path, unions=[("mirror", hollow)], union_scopes={hollow: (repo, None, True)})
    assert verdicts["private_name"] is False
    assert "found no file" in capsys.readouterr().err


def test_an_assembled_file_is_read_once_and_a_planted_name_in_it_is_refused(tmp_path, monkeypatch):
    row = _Row(tmp_path, monkeypatch)
    union = tmp_path / "union"
    union.mkdir()
    (union / "ok.txt").write_text("clean\n", encoding="utf-8")
    (union / "bad.txt").write_text(f"see {_NAME}\n", encoding="utf-8")
    publish._gate_reads_begin()
    reads = publish._GATE_READS
    try:
        ok = publish.dispatch_end_of_run_private_name_gate(
            _CTX, row.rows(), [("mirror", union)], percolate_root=tmp_path, round_pinned_shas={},
            union_scopes={union: (tmp_path / "mirror", None, True)},
        )
        assembled = (reads.distinct["assembled"], reads.opens["assembled"])
    finally:
        publish._gate_reads_end()
    assert ok is False
    assert assembled == (2, 2)


def test_a_symlink_is_judged_on_its_path_and_never_opened(tmp_path, monkeypatch, opens):
    row = _Row(tmp_path, monkeypatch)
    (row.src / f"{_NAME}-link.txt").symlink_to(row.src / "README.md")
    opens.clear()
    verdicts, _ = _round(row.rows(), tmp_path)
    assert verdicts["private_name"] is False
    assert str(row.src / f"{_NAME}-link.txt") not in opens


def test_the_round_prints_the_gate_reads_lines_before_the_reader_is_dropped(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    _round(row.rows(), tmp_path)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("gate_reads:")]
    assert lines[0].startswith(f"gate_reads: files={_PAYLOAD} opens={_PAYLOAD} requests=")
    assert "injected_files=0 assembled_files=0 assembled_opens=0" in lines[0]
    assert [ln.split()[1] for ln in lines[1:]] == [f"gate={g}" for g in _GATES]
    assert publish._GATE_READS is None


def test_an_engine_without_gate_reads_takes_todays_path_and_still_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "_gate_reads_new", lambda: None)
    row = _Row(tmp_path, monkeypatch)
    rel, text = _PLANTS["repo_key_literal"]
    assert _round(row.rows(), tmp_path)[0] == {g: True for g in _GATES}
    row.write(rel, text)
    assert _round(row.rows(), tmp_path)[0]["repo_key_literal"] is False
    row.write(rel, f"# {_NAME}\n")
    assert _round(row.rows(), tmp_path)[0]["private_name"] is False
    assert publish._GATE_READS is None
