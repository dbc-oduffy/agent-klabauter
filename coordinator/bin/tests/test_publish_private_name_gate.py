"""publish.py refuses output that matches the private content-repo name.

The assembled-output leg drives `publish_mod.main(["row-a"])` at default arguments through the
real `_run_round` with only the private-name gate left live; the row-payload leg calls the gate's
row reader over a row section with a real transform. The name is built from parts: a literal
here would be scrubbed from the published copy of this test.

Run: python -m pytest coordinator/bin/tests/test_publish_private_name_gate.py -q
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_publish_quiesces_warm_pair as _q  # noqa: E402

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_GATE = "dispatch_end_of_run_private_name_gate"
_NAME = "doe" + "-claude"


def _live_gate_env(tmp_path, monkeypatch, payload: str):
    monkeypatch.setattr(_q, "GATES", tuple(g for g in _q.GATES if g != _GATE))
    env = _q._setup(tmp_path, monkeypatch, True)
    stage = env.publish_mod.process_target

    def stage_payload(*a, **k):
        staged = stage(*a, **k)
        if staged is not None:
            (staged.staging_dir / "payload.txt").write_text(payload, encoding="utf-8", newline="\n")
        return staged

    monkeypatch.setattr(env.publish_mod, "process_target", stage_payload)
    return env


def test_default_publish_refuses_a_planted_name_in_a_row_output(tmp_path, monkeypatch):
    env = _live_gate_env(tmp_path, monkeypatch, f"see {_NAME} for details\n")
    rc, err = _q._run(env)
    assert rc != 0, err
    assert "payload.txt: 1" in err
    assert "private-name gate FAILED" in err
    assert env.names("land_diff") == []


def test_default_publish_passes_a_clean_row_output(tmp_path, monkeypatch):
    env = _live_gate_env(tmp_path, monkeypatch, "published\n")
    rc, err = _q._run(env)
    assert rc == 0, err
    assert "private-name" not in err


def test_the_gate_is_a_round_gate_the_quiesce_suite_counts():
    assert _GATE in _q.GATES


def _row(tmp_path, publish_mod):
    from coordinator_core.percolate import engine, private_name_scan, repo_key_literals

    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "swapped.md").write_text(f"see {_NAME} here\n", encoding="utf-8")
    (src / "kept.md").write_text(f"raw {_NAME.upper()} stays\n", encoding="utf-8")
    (src / "pkg" / f"{_NAME}-notes.txt").write_text("clean\n", encoding="utf-8")
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")
    section = {
        "hooks": ["substitute", "basename-rename"],
        "substitute": [{"key": _NAME, "value": "content-root"}],
        "basename_rename": [{"src": f"{_NAME}-notes.txt", "dst": "content-notes.txt"}],
        "file_surface": {"exclude_basenames": ["kept.md"]},
    }
    params = engine._resolve_transform_params(section)
    files = publish_mod._row_payload_files(target, repo_key_literals)

    def hits(sec=section, prm=params):
        return publish_mod._private_name_row_hits(
            target, sec, prm, files, private_name_scan, engine, repo_key_literals, "payload"
        )

    return section, hits


def test_row_payload_is_read_through_the_rows_transform_and_renames(tmp_path):
    from coordinator_core.percolate import engine

    publish_mod = _q._h._load_publish_module()
    section, hits = _row(tmp_path, publish_mod)
    assert hits() == {"kept.md": 1}

    unrenamed = {**section, "basename_rename": []}
    assert hits(unrenamed, engine._resolve_transform_params(unrenamed)) == {
        "kept.md": 1,
        f"pkg/{_NAME}-notes.txt": 1,
    }

    unswapped = {**section, "substitute": []}
    assert hits(unswapped, engine._resolve_transform_params(unswapped)) == {"kept.md": 1, "swapped.md": 1}


@pytest.mark.parametrize("tracked", [True, False])
def test_row_payload_drops_what_the_rows_percolate_ignore_keeps_out(tmp_path, tracked):
    import subprocess

    from coordinator_core.percolate import repo_key_literals

    publish_mod = _q._h._load_publish_module()
    src = tmp_path / "src"
    (src / "hooks" / "tests").mkdir(parents=True)
    (src / "hooks" / "tests" / "test_private.py").write_text("x\n", encoding="utf-8")
    (src / "hooks" / "shipped.py").write_text("x\n", encoding="utf-8")
    (src / ".percolate-ignore").write_text("hooks/tests/test_private.py\n", encoding="utf-8")
    if tracked:
        subprocess.run(["git", "init", "-q", str(src)], check=True)
        subprocess.run(["git", "-C", str(src), "add", "-A"], check=True)
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")
    rels = [rel for rel, _ in publish_mod._row_payload_files(target, repo_key_literals)]
    assert "hooks/shipped.py" in rels
    assert "hooks/tests/test_private.py" not in rels
