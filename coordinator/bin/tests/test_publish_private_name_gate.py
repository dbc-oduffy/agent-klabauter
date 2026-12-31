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
from coordinator_core.testing import git_setup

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


def _run_both(env):
    import contextlib
    import io

    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        rc = env.publish_mod.main(["row-a"])
    return rc, out.getvalue(), err.getvalue()


def test_a_private_name_hit_refuses_landing_and_prints_no_push_or_landed_text(tmp_path, monkeypatch):
    env = _live_gate_env(tmp_path, monkeypatch, f"see {_NAME} for details\n")
    head_before = env.publish_mod._git_head(env.repo)
    rc, out, err = _run_both(env)
    combined = out + err

    assert rc == 2
    assert env.names("land_diff") == []
    assert env.publish_mod._git_head(env.repo) == head_before
    assert not (env.repo / "sub-a" / "payload.txt").exists()
    assert "percolate-push" not in combined
    assert "Next step: this round is committed locally" not in combined
    assert "To publish" not in combined
    assert "row-a: PUBLISHED" not in combined
    assert "row-a: REFUSED" in out
    assert "rows landed" not in combined
    assert "no row landed" in combined


def test_a_clean_round_still_prints_published_and_the_push_next_step(tmp_path, monkeypatch):
    env = _live_gate_env(tmp_path, monkeypatch, "published\n")
    rc, out, err = _run_both(env)

    assert rc == 0, err
    assert "row-a: PUBLISHED" in out
    assert "percolate-push row-a" in out + err


def test_the_private_name_gate_runs_before_every_other_end_of_run_gate(tmp_path, monkeypatch):
    env = _q._setup(tmp_path, monkeypatch, True)
    rc, err = _q._run(env)
    assert rc == 0, err
    assert [e[0] for _i, e in env.gate_events()][0] == _GATE


def test_default_publish_passes_a_clean_row_output(tmp_path, monkeypatch):
    env = _live_gate_env(tmp_path, monkeypatch, "published\n")
    rc, err = _q._run(env)
    assert rc == 0, err
    assert "private-name gate FAILED" not in err
    assert "private-name hit (" not in err
    assert "private-name gate could not" not in err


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
        git_setup.run(["git", "init", "-q", str(src)], check=True)
        git_setup.run(["git", "-C", str(src), "add", "-A"], check=True)
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")
    rels = [rel for rel, _ in publish_mod._row_payload_files(target, repo_key_literals)]
    assert "hooks/shipped.py" in rels
    assert "hooks/tests/test_private.py" not in rels


def test_row_payload_and_inject_reads_carry_the_path_so_wire_spans_apply(tmp_path, monkeypatch):
    from coordinator_core.hooks import oss_operative_strings as oss
    from coordinator_core.percolate import engine, private_name_scan, repo_key_literals

    rel = "pkg/cloud_setup.py"
    monkeypatch.setattr(oss, "WIRE_CONSTANT_SITES", ((rel, "FULL_HISTORY_CHECKOUTS", _NAME),))
    body = f'FULL_HISTORY_CHECKOUTS = frozenset({{"{_NAME}"}})\n# see {_NAME}\n'
    publish_mod = _q._h._load_publish_module()
    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / rel).write_text(body, encoding="utf-8")
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")
    section = {"hooks": [], "file_surface": {"exclude_basenames": ["cloud_setup.py"]}}
    params = engine._resolve_transform_params(section)
    files = publish_mod._row_payload_files(target, repo_key_literals)
    got = publish_mod._private_name_row_hits(
        target, section, params, files, private_name_scan, engine, repo_key_literals, "payload"
    )
    assert got == {rel: 1}

    inject = {"inject": [{"src": str(src / rel), "dst": rel}]}
    monkeypatch.setattr(publish_mod, "_resolve_inject_src_placeholders", lambda s, r: inject)
    monkeypatch.setattr(publish_mod, "_materialize_inject_srcs", lambda s, r, p: s)
    injected = publish_mod._private_name_inject_hits(
        target, section, params, private_name_scan, engine, None, None
    )
    assert injected == {rel: 1}


def _git(repo, *args):
    import subprocess

    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def _committed_tree(root, files):
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")


def test_stale_agent_klabauter_shipped_dest_file_is_refreshed_or_removed(tmp_path):
    from coordinator_core.percolate import private_name_scan

    publish_mod = _q._h._load_publish_module()
    stale = f"old copy naming {_NAME}\n"
    src, dest, union = tmp_path / "src", tmp_path / "dest", tmp_path / "union"
    _committed_tree(src, {
        "bin/stale.json": "clean now\n",
        "bin/live.py": "x = 1\n",
        "bin/ignored.json": "clean\n",
        "bin/withheld.py": "clean\n",
        ".percolate-ignore": "bin/ignored.json\n",
    })
    _committed_tree(dest, {
        "bin/stale.json": stale,
        "bin/live.py": "x = 0\n",
        "bin/ignored.json": stale,
        "bin/withheld.py": stale,
        "docs/foreign.md": stale,
    })
    (union / "bin").mkdir(parents=True)
    (union / "bin" / "live.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    target = types.SimpleNamespace(
        name="row", source_dir=src, dest_dir=dest, allowlist="bin,!bin/withheld.py", source_map=""
    )
    entries = {"bin/live.py": union / "bin" / "live.py"}
    deletions: "set[str]" = set()
    modes: "dict[str, int]" = {}

    def seeded_union_hits():
        import shutil

        seen = tmp_path / "seen"
        shutil.copytree(union, seen)
        (seen / "bin" / "stale.json").write_text(stale, encoding="utf-8", newline="\n")
        hits = private_name_scan.scan_tree(seen)
        shutil.rmtree(seen)
        return hits

    assert seeded_union_hits() == {"bin/stale.json": 1}

    publish_mod._reconcile_stale_shipped_dest(
        dest, union, [(target, None)], entries, deletions, modes,
        head_paths=publish_mod._head_tree_blob_shas(dest),
        round_pinned_shas={},
        publish_form=lambda _target, _rel, data: data,
    )

    assert (union / "bin" / "stale.json").read_text(encoding="utf-8") == "clean now\n"
    assert entries["bin/stale.json"] == union / "bin" / "stale.json"
    assert deletions == {"bin/withheld.py"}
    assert not (union / "bin" / "withheld.py").exists()
    assert not (union / "bin" / "ignored.json").exists()
    assert not (union / "docs").exists()
    assert "bin/ignored.json" not in deletions and "docs/foreign.md" not in deletions
    assert private_name_scan.scan_tree(union) == {}


def test_a_refreshed_file_is_published_through_its_rows_transform(monkeypatch):
    publish_mod = _q._h._load_publish_module()
    section = {
        "hooks": ["substitute"],
        "substitute": [{"key": _NAME, "value": "content-root"}],
        "file_surface": {"exclude_basenames": ["kept.md"]},
    }
    monkeypatch.setattr(
        publish_mod, "_import_percolate_store_resolve_target", lambda: lambda store, name: section
    )
    form = publish_mod._row_publish_form(types.SimpleNamespace(store=None))
    target = types.SimpleNamespace(name="row")
    body = f"see {_NAME}\n".encode()

    assert form(target, "doc.md", body) == b"see content-root\n"
    assert form(target, "kept.md", body) == body
    assert form(target, "bin.dat", b"\0" + body) == b"\0" + body
    assert publish_mod._row_publish_form(None) is None


def test_the_union_reconciles_stale_dest_files_before_the_gate_scans_it(tmp_path, monkeypatch):
    publish_mod = _q._h._load_publish_module()
    calls: "list[str]" = []
    monkeypatch.setattr(publish_mod, "_head_tree_blob_shas", lambda _root: {"bin/x.json": "0" * 40})
    monkeypatch.setattr(publish_mod, "_source_deleted_paths", lambda _targets: set())
    monkeypatch.setattr(publish_mod, "_PastPublishedNames", lambda _repo: object())
    monkeypatch.setattr(publish_mod, "_source_repo", lambda: tmp_path)
    monkeypatch.setattr(publish_mod, "_row_publish_form", lambda _ctx: None)
    monkeypatch.setattr(publish_mod, "_create_publish_staging_dir", lambda _root: tmp_path / "union")
    monkeypatch.setattr(publish_mod, "_source_declared_modes", lambda *a, **k: {})
    monkeypatch.setattr(publish_mod, "_ignore_reaped_dest_rels", lambda *a, **k: set())
    monkeypatch.setattr(
        publish_mod, "_reconcile_stale_shipped_dest", lambda *a, **k: calls.append("reconcile")
    )

    def surviving(*a, **k):
        calls.append("survivors")
        return {}, []

    monkeypatch.setattr(publish_mod, "_surviving_writes", surviving)
    (tmp_path / "union").mkdir()
    plan = publish_mod._RootPlan(cold=object(), warm=None, toplevel=None, head="h", signature=None)

    publish_mod._assemble_root_union(
        tmp_path, plan, [],
        root_targets=[], succeeded_row_names=[], rows_feeding_root=None, round_pinned_shas={},
    )

    assert calls == ["reconcile", "survivors"]


def _scoped_env(tmp_path, monkeypatch, files):
    """A committed source row, a destination repo with a loose gate-state dir, and the gate runner."""
    publish_mod = _q._h._load_publish_module()
    src, dest = tmp_path / "src", tmp_path / "dest"
    _committed_tree(src, files)
    (dest / ".git").mkdir(parents=True)
    state = tmp_path / "gate-state"
    monkeypatch.setattr(publish_mod, "_gate_state_dir", lambda _git_dir: state)
    monkeypatch.setattr(publish_mod, "_resolve_inject_src_placeholders", lambda s, r: s)
    monkeypatch.setattr(publish_mod, "_materialize_inject_srcs", lambda s, r, p: s)
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=dest, allowlist="")
    section = {"hooks": []}

    def run(changed, manifest=None):
        scopes = {"row": (changed, manifest)}
        return publish_mod.dispatch_end_of_run_private_name_gate(
            None, [(target, section)], [], row_scopes=scopes
        )

    return publish_mod, src, state, run


def test_a_clean_full_pass_stamps_and_the_next_round_scans_only_the_changed_paths(tmp_path, monkeypatch, capsys):
    publish_mod, src, state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": "clean\n"})

    assert run(None) is True
    assert "private-name: mode=full files=2" in capsys.readouterr().out
    assert (state / "private-name-row.stamp").is_file()

    (src / "b.txt").write_text(f"see {_NAME}\n", encoding="utf-8", newline="\n")
    assert run({"a.txt"}) is True
    assert "private-name: mode=paths files=1" in capsys.readouterr().out

    assert run({"b.txt"}) is False
    captured = capsys.readouterr()
    assert "private-name: mode=paths files=1" in captured.out
    assert "b.txt: 1" in captured.err


def test_the_gate_takes_the_round_changed_set_as_a_kwarg_and_goes_to_paths_after_a_clean_pass(tmp_path, monkeypatch, capsys):
    publish_mod, src, state, _run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": "clean\n"})
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")

    def kw_run(changed):
        return publish_mod.dispatch_end_of_run_private_name_gate(None, [(target, {"hooks": []})], [], changed=changed)

    assert kw_run({"a.txt"}) is True
    assert "private-name: mode=full files=2" in capsys.readouterr().out
    assert kw_run({"a.txt"}) is True
    assert "private-name: mode=paths files=1" in capsys.readouterr().out

    monkeypatch.setattr(publish_mod, "_gate_rule_version", lambda _module: "a-new-rule-set")
    assert kw_run({"a.txt"}) is True
    assert "private-name: mode=full files=2" in capsys.readouterr().out


def test_a_rule_set_change_forces_a_full_scan_of_that_gate(tmp_path, monkeypatch, capsys):
    publish_mod, src, state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": "clean\n"})
    assert run(None) is True
    (src / "b.txt").write_text(f"see {_NAME}\n", encoding="utf-8", newline="\n")
    capsys.readouterr()

    monkeypatch.setattr(publish_mod, "_gate_rule_version", lambda _module: "a-new-rule-set")
    assert run({"a.txt"}) is False
    captured = capsys.readouterr()
    assert "private-name: mode=full files=2" in captured.out
    assert "b.txt: 1" in captured.err


def test_a_failed_round_never_writes_the_stamp(tmp_path, monkeypatch, capsys):
    _publish_mod, src, state, run = _scoped_env(
        tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": f"see {_NAME}\n"}
    )

    assert run(None) is False
    assert not (state / "private-name-row.stamp").exists()
    assert "mode=full" in capsys.readouterr().out
    assert run({"a.txt"}) is False
    assert "mode=full" in capsys.readouterr().out


def test_a_scoped_pass_does_not_advance_the_stamp(tmp_path, monkeypatch):
    publish_mod, _src, _state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n"})
    writes: "list[str]" = []
    real_write = publish_mod._gate_stamp_write
    monkeypatch.setattr(
        publish_mod, "_gate_stamp_write", lambda *a, **k: (writes.append(a[1]), real_write(*a, **k))[1]
    )

    assert run(None) is True
    assert writes == ["private-name-row"]
    assert run({"a.txt"}) is True
    assert writes == ["private-name-row"]
    assert run(None) is True
    assert writes == ["private-name-row", "private-name-row"]


def test_a_renamed_changed_file_is_scanned_under_its_source_path(tmp_path, monkeypatch, capsys):
    _publish_mod, src, _state, run = _scoped_env(
        tmp_path, monkeypatch, {"a.txt": "clean\n", "old-name.txt": "clean\n"}
    )
    assert run(None) is True
    (src / "old-name.txt").write_text(f"see {_NAME}\n", encoding="utf-8", newline="\n")
    manifest = [{"old_path": "old-name.txt", "new_path": "new-name.txt", "kind": "file"}]
    capsys.readouterr()

    assert run({"new-name.txt"}, manifest) is False
    captured = capsys.readouterr()
    assert "private-name: mode=paths files=1" in captured.out
    assert "old-name.txt: 1" in captured.err


def test_the_assembled_union_scan_narrows_to_the_changed_files_after_a_clean_cold_pass(tmp_path, monkeypatch, capsys):
    publish_mod, _src, state, _run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n"})
    dest = tmp_path / "dest"
    union = tmp_path / "union"
    union.mkdir()
    (union / "a.txt").write_text("clean\n", encoding="utf-8", newline="\n")
    (union / "b.txt").write_text("clean\n", encoding="utf-8", newline="\n")

    def gate(changed, cold):
        scopes = {union: (dest, changed, cold)}
        return publish_mod.dispatch_end_of_run_private_name_gate(None, [], [("u", union)], union_scopes=scopes)

    assert gate({union / "a.txt"}, False) is True
    assert "assembled: mode=full" in capsys.readouterr().out
    assert not (state / "private-name-union.stamp").exists()

    assert gate(None, True) is True
    assert (state / "private-name-union.stamp").is_file()
    (union / "b.txt").write_text(f"see {_NAME}\n", encoding="utf-8", newline="\n")
    capsys.readouterr()

    assert gate({union / "a.txt"}, False) is True
    assert "assembled: mode=paths" in capsys.readouterr().out
    assert gate({union / "b.txt"}, False) is False


def test_a_changed_path_that_maps_to_no_payload_entry_scans_in_full(tmp_path, monkeypatch, capsys):
    _publish_mod, src, _state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": "clean\n"})
    assert run(None) is True
    (src / "b.txt").write_text(f"see {_NAME}\n", encoding="utf-8", newline="\n")
    capsys.readouterr()

    assert run({"a.txt", "renamed-away.txt"}) is False
    captured = capsys.readouterr()
    assert "private-name: mode=full files=2" in captured.out
    assert "b.txt: 1" in captured.err


def test_a_changed_set_holding_a_deleted_file_scans_in_full(tmp_path, monkeypatch, capsys):
    _publish_mod, src, _state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n", "b.txt": "clean\n"})
    assert run(None) is True
    capsys.readouterr()

    assert run({"a.txt", "gone.txt"}) is True
    assert "private-name: mode=full files=2" in capsys.readouterr().out
    assert run({"a.txt"}) is True
    assert "private-name: mode=paths files=1" in capsys.readouterr().out


def test_a_failed_stamp_write_says_the_next_round_scans_in_full(tmp_path, monkeypatch, capsys):
    publish_mod, _src, state, run = _scoped_env(tmp_path, monkeypatch, {"a.txt": "clean\n"})
    state.parent.joinpath("gate-state").write_text("not a directory", encoding="utf-8")

    assert run(None) is True
    assert "could not write the private-name-row gate stamp" in capsys.readouterr().out


def _repo_key_env(tmp_path, monkeypatch, files):
    publish_mod, src, state, _run = _scoped_env(tmp_path, monkeypatch, files)
    target = types.SimpleNamespace(name="row", source_dir=src, dest_dir=tmp_path / "dest", allowlist="")
    ctx = types.SimpleNamespace(engine_agent_klabauter=object())

    def run(changed):
        return publish_mod.dispatch_end_of_run_repo_key_literal_gate(
            ctx, [(target, {"hooks": []})], row_scopes={"row": (changed, None)}
        )

    return state, run


def test_the_repo_key_gate_scans_only_the_changed_paths_under_a_clean_full_pass_stamp(tmp_path, monkeypatch, capsys):
    state, run = _repo_key_env(tmp_path, monkeypatch, {"a.py": "x = 1\n", "b.py": "y = 2\n"})

    assert run(None) is True
    assert "mode=full" in (o := capsys.readouterr().out) and "repo-key: files=2" in o
    assert (state / "repo-key-row.stamp").is_file()

    assert run({"a.py"}) is True
    assert "mode=paths" in (o := capsys.readouterr().out) and "repo-key: files=1" in o

    assert run({"a.py", "gone.py"}) is True
    assert "mode=full" in (o := capsys.readouterr().out) and "repo-key: files=2" in o


def test_the_private_name_rule_version_is_the_same_in_every_process():
    import subprocess

    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from coordinator_core.percolate import private_name_scan as s; print(s.facts_version())"
    )
    root = str(Path(__file__).resolve().parents[3])
    seen = {
        subprocess.run(
            [sys.executable, "-c", code, root],
            env={**__import__("os").environ, "PYTHONHASHSEED": seed},
            capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        for seed in ("1", "2", "3", "4")
    }
    assert len(seen) == 1
