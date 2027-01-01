"""The end-of-run scanning gates scale with the round's changed set, not the payload.

A k-path diff over an N-file payload makes the private-name, live-identifier and repo-key-literal
gates scan k files once a clean full pass stamped the row; no stamp, a changed rule version or an
undeterminable change set scans in full. The needle is built from parts: a literal here would be
scrubbed from the published copy of this test.

Run: python -m pytest coordinator/bin/tests/test_publish_diff_scaled_gates.py -q
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PAYLOAD = 40
_NAME = "doe" + "-claude"
_CODENAME = "project" + "_agent_klabauter"


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_diff_scaled_gates_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=str(root), capture_output=True, check=True, creationflags=_NO_WINDOW)


class _Row:
    def __init__(self, tmp_path: Path, monkeypatch, *, name: str = "row") -> None:
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
        monkeypatch.setattr(publish, "_gate_state_dir", lambda git_dir: git_dir / "agent-klabauter-gate-result")
        self.tmp = tmp_path
        self.src = tmp_path / "src"
        self.src.mkdir()
        _git(self.src, "init", "-b", "main")
        for key, value in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false")):
            _git(self.src, "config", key, value)
        for i in range(_PAYLOAD):
            (self.src / f"f{i}.py").write_text(f"VALUE = {i}\n", encoding="utf-8")
        self.commit()
        (tmp_path / "dest" / ".git").mkdir(parents=True)
        self.target = SimpleNamespace(name=name, source_dir=self.src, dest_dir=tmp_path / "dest", allowlist="")
        self.section = {"hooks": []}
        self.ctx = SimpleNamespace(engine_agent_klabauter=object())

    def commit(self) -> None:
        _git(self.src, "add", "-A")
        _git(self.src, "commit", "-q", "-m", "x", "--allow-empty")

    def write(self, rel: str, text: str) -> None:
        (self.src / rel).write_text(text, encoding="utf-8")

    def scopes(self, changed) -> dict:
        return {self.target.name: (None if changed is None else set(changed), None)}

    def live(self, changed, capsys) -> "tuple[bool, str, int]":
        ok = publish.dispatch_end_of_run_live_identifier_gate(
            self.ctx, [(self.target, self.section)], row_scopes=self.scopes(changed)
        )
        return (ok, *_gate_line(capsys, "live-identifier"))

    def repo_key(self, changed, capsys) -> "tuple[bool, str, int]":
        ok = publish.dispatch_end_of_run_repo_key_literal_gate(
            self.ctx, [(self.target, self.section)], row_scopes=self.scopes(changed)
        )
        return (ok, *_gate_line(capsys, "repo-key"))

    def private_name(self, changed, capsys) -> "tuple[bool, str, int]":
        ok = publish.dispatch_end_of_run_private_name_gate(
            self.ctx, [(self.target, self.section)], [], percolate_root=self.tmp, round_pinned_shas={},
            row_scopes=self.scopes(changed),
        )
        return (ok, *_gate_line(capsys, "private-name"))


def _gate_line(capsys, gate: str) -> "tuple[str, int]":
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if f" {gate}:" in ln and "[gate]" in ln)
    return re.search(r"mode=(\w+)", line).group(1), int(re.search(r"files=(\d+)", line).group(1))


_GATES = ("live", "repo_key", "private_name")


@pytest.mark.parametrize("gate", _GATES)
def test_a_stamped_row_scans_only_the_changed_files(tmp_path, monkeypatch, capsys, gate):
    row = _Row(tmp_path, monkeypatch)
    run = getattr(row, gate)
    assert run(None, capsys) == (True, "full", _PAYLOAD)
    row.write("f3.py", "VALUE = 'changed'\n")
    row.write("f9.py", "VALUE = 'changed'\n")
    row.commit()
    ok, mode, files = run({"f3.py", "f9.py"}, capsys)
    assert (ok, mode, files) == (True, "paths", 2)
    assert files < _PAYLOAD


@pytest.mark.parametrize("gate", _GATES)
def test_the_scanned_count_follows_the_diff_not_the_payload(tmp_path, monkeypatch, capsys, gate):
    row = _Row(tmp_path, monkeypatch)
    run = getattr(row, gate)
    run(None, capsys)
    counts = [run({f"f{i}.py" for i in range(k)}, capsys)[2] for k in (0, 1, 5, 20)]
    assert counts == [0, 1, 5, 20]


@pytest.mark.parametrize("gate", _GATES)
def test_no_stamp_or_an_undeterminable_change_set_scans_in_full(tmp_path, monkeypatch, capsys, gate):
    row = _Row(tmp_path, monkeypatch)
    run = getattr(row, gate)
    assert run({"f1.py"}, capsys) == (True, "full", _PAYLOAD)  # no stamp yet
    assert run(None, capsys) == (True, "full", _PAYLOAD)  # undeterminable
    assert run({"f1.py"}, capsys) == (True, "paths", 1)  # stamped by the full pass


def test_a_changed_rule_version_scans_in_full(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    assert row.private_name(None, capsys)[1:] == ("full", _PAYLOAD)
    assert row.private_name({"f1.py"}, capsys)[1:] == ("paths", 1)
    monkeypatch.setattr(publish, "_gate_rule_version", lambda module: "another-rule-version")
    assert row.private_name({"f1.py"}, capsys)[1:] == ("full", _PAYLOAD)


def test_gate_scope_returns_the_changed_set_only_for_a_matching_stamp(tmp_path, monkeypatch):
    row = _Row(tmp_path, monkeypatch)
    assert publish._gate_scope(row.target, {"a"}, "g", "v1", "id") is None
    publish._gate_stamp_write(row.target, "g", "v1", "id")
    assert publish._gate_scope(row.target, {"a"}, "g", "v1", "id") == {"a"}
    assert publish._gate_scope(row.target, {"a"}, "g", "v2", "id") is None
    assert publish._gate_scope(row.target, {"a"}, "g", "v1", "other") is None
    assert publish._gate_scope(row.target, None, "g", "v1", "id") is None


def test_a_scoped_gate_still_refuses_a_hit_in_a_changed_file(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    assert row.private_name(None, capsys)[0] is True
    row.write("f5.py", f"NAME = '{_NAME}'\n")
    row.commit()
    ok, mode, files = row.private_name({"f5.py"}, capsys)
    assert (ok, mode, files) == (False, "paths", 1)


def test_a_waived_repo_key_hit_does_not_keep_the_row_on_full_scans(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    row.write("mod.py", 'KEY = "repos.x"\n')
    row.commit()
    row.section = {"hooks": ["substitute"], "substitute": [{"key": "repos.x", "value": "repos.y"}]}
    assert row.repo_key(None, capsys)[0] is False
    monkeypatch.setattr(
        publish, "_load_repo_key_waivers", lambda *a, **k: {("row", "mod.py", "repos.x", 1, 0): "ruling"}
    )
    assert row.repo_key(None, capsys) == (True, "full", _PAYLOAD + 1)
    ok, mode, files = row.repo_key({"f1.py"}, capsys)
    assert (ok, mode, files) == (True, "paths", 1)


def test_an_unwaived_repo_key_hit_leaves_the_row_unstamped(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    row.write("mod.py", 'KEY = "repos.x"\n')
    row.commit()
    row.section = {"hooks": ["substitute"], "substitute": [{"key": "repos.x", "value": "repos.y"}]}
    assert row.repo_key(None, capsys)[0] is False
    assert row.repo_key({"f1.py"}, capsys)[1:] == ("full", _PAYLOAD + 1)


def test_a_scoped_round_keeps_stored_residuals_and_counts_a_changed_files_own(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch, name="agent-klabauter-row")
    monkeypatch.setattr(publish._load_repo_key_literals(), "CODENAME_RESIDUAL_BASELINE", 10)
    row.write("f2.py", f'X = "{_CODENAME}"\n')
    row.commit()
    row.repo_key(None, capsys)
    publish._codename_residual_commit(row.target)
    capsys.readouterr()

    publish.dispatch_end_of_run_repo_key_literal_gate(
        row.ctx, [(row.target, row.section)], row_scopes=row.scopes({"f7.py"})
    )
    out = capsys.readouterr().out
    assert "codename_files=1" in out
    assert _residual_count_text(out) == 1  # f2.py's stored residual survives an unrelated diff

    row.write("f7.py", f'Y = "{_CODENAME}"\n')
    row.write("f2.py", "X = 1\n")
    row.commit()
    publish.dispatch_end_of_run_repo_key_literal_gate(
        row.ctx, [(row.target, row.section)], row_scopes=row.scopes({"f7.py", "f2.py"})
    )
    out = capsys.readouterr().out
    assert "codename_files=2" in out
    assert _residual_count_text(out) == 1  # f2.py's residual left, f7.py's arrived


def _residual_count_text(out: str) -> int:
    return int(re.search(r"codename residuals for \S+: (\d+)", out).group(1))


def test_a_residual_record_written_by_an_unpublished_round_is_never_read(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch, name="agent-klabauter-row")
    monkeypatch.setattr(publish._load_repo_key_literals(), "CODENAME_RESIDUAL_BASELINE", 10)
    row.write("f2.py", f'X = "{_CODENAME}"\n')
    row.commit()
    row.repo_key(None, capsys)  # gate ran, the round never landed: no commit call
    capsys.readouterr()
    publish.dispatch_end_of_run_repo_key_literal_gate(
        row.ctx, [(row.target, row.section)], row_scopes=row.scopes({"f7.py"})
    )
    assert f"codename_files={_PAYLOAD}" in capsys.readouterr().out


def test_a_residual_record_under_another_identity_counts_in_full(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch, name="agent-klabauter-row")
    row.repo_key(None, capsys)
    publish._codename_residual_commit(row.target)
    path = publish._codename_residual_path(row.target, "repo-key-agent-klabauter-row")
    assert path is not None and path.is_file()
    assert publish._codename_residual_read(row.target, "repo-key-agent-klabauter-row", "another") is None


def test_the_tracked_listing_is_shared_only_inside_the_memo_span(tmp_path, monkeypatch):
    row = _Row(tmp_path, monkeypatch)
    calls: "list[tuple]" = []
    real = publish._git_capture

    def counting(root, *args):
        calls.append(args)
        return real(root, *args)

    monkeypatch.setattr(publish, "_git_capture", counting)
    publish._tracked_listing(row.src)
    publish._tracked_listing(row.src)
    assert len(calls) == 2
    publish._tracked_listing_memo_begin()
    try:
        publish._tracked_listing(row.src)
        publish._tracked_listing(row.src)
        publish._row_payload_files(row.target, publish._load_repo_key_literals())
    finally:
        publish._tracked_listing_memo_end()
    assert len(calls) == 3
