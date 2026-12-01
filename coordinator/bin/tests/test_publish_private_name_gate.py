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

    subprocess.run(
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
