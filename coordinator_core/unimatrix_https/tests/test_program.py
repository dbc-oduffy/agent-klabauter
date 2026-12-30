"""Without a built program beside it, the installer puts nothing in place: `agent-klabauter unimatrix-https` does the work."""

from __future__ import annotations

from coordinator_core.unimatrix_https import program


def test_without_a_built_program_nothing_is_installed(tmp_path):
    assert program.install(tmp_path / "bin") is None
    assert not (tmp_path / "bin").exists()
