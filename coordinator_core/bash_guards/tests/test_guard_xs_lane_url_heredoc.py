"""A URL in a heredoc body is not an in-repo write target; a real repo write there still is."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.bash_guards import guard_xs_lane_shell_write as guard


def test_a_url_in_a_python_heredoc_body_is_not_an_in_repo_write_target(tmp_path: Path) -> None:
    cmd = "python3 - <<'PY'\nbucket = 'gs://example-stats-repo-bucket/raw/data.json'\nprint(bucket)\nPY"
    assert guard._unprojectable_extras(cmd, str(tmp_path), str(tmp_path), []) == []


def test_a_real_heredoc_write_to_a_repo_path_is_still_unprojectable(tmp_path: Path) -> None:
    cmd = ("python3 - <<'PY'\nbucket = 'gs://example-stats-repo-bucket/raw/data.json'\n"
           "open('pkg/mod.py', 'w').write('x')\nPY")
    extras = guard._unprojectable_extras(cmd, str(tmp_path), str(tmp_path), [])
    assert [e.abs_path.replace("\\", "/").rsplit("/", 2)[-2:] for e in extras] == [["pkg", "mod.py"]]
