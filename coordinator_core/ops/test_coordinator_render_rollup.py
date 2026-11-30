
"""Unit tests for `coordinator_core.ops.coordinator_render_rollup`: the rollup-rendering CLI's argument parsing and handler wiring."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from coordinator_core.ops import coordinator_render_rollup as m


def _patch_common_dir(monkeypatch, common_dir: Path) -> None:
    monkeypatch.setattr(
        "coordinator_core.lifecycle.git_common_dir",
        lambda repo_root: common_dir,
    )


def _patch_handler(monkeypatch, result_or_exc):
    def _fake_handler(params, repo_root=None):
        if isinstance(result_or_exc, Exception):
            raise result_or_exc
        return result_or_exc

    monkeypatch.setattr(
        "coordinator_core.ops.deliverable_rollup._handler",
        _fake_handler,
    )


class TestArgParsing:
    def test_missing_both_args(self):
        assert m.main([]) == 1

    def test_missing_repo_root(self):
        assert m.main(["d-001"]) == 1

    def test_empty_deliverable_id(self):
        assert m.main(["", "/fake/repo"]) == 1

    def test_empty_repo_root(self):
        assert m.main(["d-001", ""]) == 1


class TestRenderContract:

    def test_empty_advances_initiatives_no_stdout(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-001",
                "resolution_mode": "direct",
                "artifacts_matched": 0,
                "advances_initiatives": [],
            },
        )
        rc = m.main(["d-001", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == ""

    def test_one_initiative_one_line(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-002",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "advances_initiatives": [
                    {"id": "agent-klabauter-strangler", "label": "Agent-Klabauter Strangler", "status": "active"}
                ],
            },
        )
        rc = m.main(["d-002", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == "advances initiative Agent-Klabauter Strangler (agent-klabauter-strangler)\n"

    def test_duplicate_id_deduped(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-003",
                "resolution_mode": "direct",
                "artifacts_matched": 3,
                "advances_initiatives": [
                    {"id": "alpha", "label": "Alpha Initiative", "status": "active"},
                    {"id": "beta", "label": "Beta Initiative", "status": None},
                    {"id": "alpha", "label": "Alpha Initiative", "status": "active"},
                ],
            },
        )
        rc = m.main(["d-003", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == (
            "advances initiative Alpha Initiative (alpha)\n"
            "advances initiative Beta Initiative (beta)\n"
        )

    def test_handler_exception_fail_open_no_stdout(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(monkeypatch, AttributeError("'tuple' object has no attribute 'get'"))
        rc = m.main(["d-001", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == ""
        assert "d-001" in out.err

    def test_scan_incomplete_absent_unchanged(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-007",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "advances_initiatives": [
                    {"id": "agent-klabauter-strangler", "label": "Agent-Klabauter Strangler", "status": "active"}
                ],
            },
        )
        rc = m.main(["d-007", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == "advances initiative Agent-Klabauter Strangler (agent-klabauter-strangler)\n"

    def test_scan_incomplete_true_appends_partial_scan_qualifier(
        self, monkeypatch, tmp_path, capsys
    ):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-008",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "scan_incomplete": True,
                "advances_initiatives": [
                    {"id": "agent-klabauter-strangler", "label": "Agent-Klabauter Strangler", "status": "active"}
                ],
            },
        )
        rc = m.main(["d-008", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == (
            "advances initiative Agent-Klabauter Strangler (agent-klabauter-strangler) (partial scan)\n"
        )

    def test_scan_incomplete_false_explicit_unchanged(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-009",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "scan_incomplete": False,
                "advances_initiatives": [
                    {"id": "agent-klabauter-strangler", "label": "Agent-Klabauter Strangler", "status": "active"}
                ],
            },
        )
        rc = m.main(["d-009", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == "advances initiative Agent-Klabauter Strangler (agent-klabauter-strangler)\n"

    def test_scan_incomplete_truthy_non_bool_does_not_trip_qualifier(
        self, monkeypatch, tmp_path, capsys
    ):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-010",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "scan_incomplete": "false",
                "advances_initiatives": [
                    {"id": "agent-klabauter-strangler", "label": "Agent-Klabauter Strangler", "status": "active"}
                ],
            },
        )
        rc = m.main(["d-010", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == "advances initiative Agent-Klabauter Strangler (agent-klabauter-strangler)\n"

    def test_transitive_resolution_mode_no_stdout(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-005",
                "resolution_mode": "transitive",
                "artifacts_matched": 1,
                "advances_initiatives": [{"id": "alpha", "label": "Alpha", "status": None}],
            },
        )
        rc = m.main(["d-005", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == ""


class TestFailOpenPaths:
    def test_repo_root_resolution_failure(self, monkeypatch, capsys):
        def _raise(repo_root):
            raise RuntimeError("not a git repo")

        monkeypatch.setattr("coordinator_core.lifecycle.git_common_dir", _raise)
        rc = m.main(["d-001", "/nonexistent/path/xyz"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == ""
        assert "d-001" in out.err

    def test_non_dict_result_fail_open(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(monkeypatch, ("not", "a", "dict"))
        rc = m.main(["d-001", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == ""

    def test_label_falls_back_to_id_when_absent(self, monkeypatch, tmp_path, capsys):
        _patch_common_dir(monkeypatch, tmp_path)
        _patch_handler(
            monkeypatch,
            {
                "deliverable_id": "d-006",
                "resolution_mode": "direct",
                "artifacts_matched": 1,
                "advances_initiatives": [{"id": "gamma", "label": None, "status": None}],
            },
        )
        rc = m.main(["d-006", "/fake/repo"])
        out = capsys.readouterr()
        assert rc == 0
        assert out.out == "advances initiative gamma (gamma)\n"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
