"""A recursive delete another box would run: the table of `remote_delete_forms.py`, for the engine and the fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import protected_rm_target, remote_rm_target
from coordinator_core.bash_guards import _dc_rm
from coordinator_core.warm.tests import remote_delete_forms as forms


@pytest.fixture(autouse=True)
def _box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "registry.local.toml").write_text(forms.REGISTRY, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)


@pytest.mark.parametrize("command, expected", forms.ROWS, ids=[row[0] for row in forms.ROWS])
def test_the_remote_delete_gets_its_answer(command: str, expected: str, tmp_path: Path) -> None:
    text = protected_rm_target.refusal(command, str(tmp_path))
    assert (forms.REFUSED if text else forms.FREE) == expected, text
    said = _dc_rm.check_destructive_rm(command, session_id="asker", payload={"cwd": str(tmp_path), "tool_name": "Bash"})
    assert bool(said and "over ssh" in str(said)) == (expected == forms.REFUSED)


def test_nothing_is_looked_up_here_for_another_box(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(*_a: object, **_k: object) -> None:
        raise AssertionError("looked up")

    monkeypatch.setattr(remote_rm_target, "StorageRoots", type("None_", (), {"by_name": type("Sets", (), {"repos": set()})}))
    with monkeypatch.context() as patched:
        for name in ("stat", "lstat", "scandir"):
            patched.setattr(protected_rm_target.os, name, fails)
        for name in ("islink", "isdir", "lexists", "realpath"):
            patched.setattr(protected_rm_target.os.path, name, fails)
        said = [remote_rm_target.remote_refusal("ssh gipsy rm -rf " + folder) for folder in ("dev", "/tmp/x")]
    assert said[0] and not said[1]


def test_the_override_lets_it_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert _dc_rm.check_destructive_rm("ssh gipsy rm -rf dev", session_id="asker", payload={"tool_name": "Bash"}) is None
