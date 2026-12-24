"""review.reverify: lists review edits against the pre-review snapshot and restores implicated files."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_findings_ledger
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import review_edit_source, review_edits
from coordinator_core.ops.tests.test_review_tripwires import stage
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REAL_POPEN = subprocess.Popen
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SESSION = "sess-own"
PREFIX = "prep-t"
BASE = "abc1234"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A tmp repo with a hand-built P3 snapshot of pkg/mod.py and tests/test_mod.py."""
    original = {
        "pkg/mod.py": b"VALUE = 1\n",
        "pkg/other.py": b"OTHER = 1\n",
        "tests/test_mod.py": b"from pkg.mod import VALUE\n\n\ndef test_v():\n    assert VALUE == 1\n",
        "tests/test_plain.py": b"def test_p():\n    assert True\n",
    }
    for rel, data in original.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    snap = Path(share_dir(str(tmp_path), SESSION)) / f"{PREFIX}.pre-review"
    snap.mkdir(parents=True)
    for data in original.values():
        (snap / _sha(data)).write_bytes(data)
    (snap / "manifest.json").write_text(
        json.dumps({
            "base": BASE,
            "recorded_at": "2026-10-19T00:00:00Z",
            "paths": list(original),
            "files": {rel: _sha(data) for rel, data in original.items()},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})

    def run_member_agents(*_a, **_k):
        """Every agent in the patched write record also wrote under this run's slice prefix."""
        by_agent: dict = {}
        for path, agent in review_edits.review_writes(tmp_path, None, None).items():
            by_agent.setdefault(agent, {f".coordinator-local/x/{PREFIX}/note.md"}).add(path)
        return by_agent

    monkeypatch.setattr(review_edit_source, "session_agent_writes", run_member_agents)
    declared: list = []
    monkeypatch.setattr(rr, "declare_write", lambda p: declared.append(Path(p).as_posix()))

    def boom(*_a, **_k):
        raise AssertionError("review.reverify spawned a process")

    monkeypatch.setattr(subprocess, "Popen", boom)
    return tmp_path, original, declared


def _list(root):
    return rr.review_reverify(root, base=BASE, slice_prefix=PREFIX, session_id=SESSION)


def _manifest_path(root) -> Path:
    return Path(share_dir(str(root), SESSION)) / f"{PREFIX}.pre-review" / "manifest.json"


def _set_base(root, base) -> None:
    path = _manifest_path(root)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["base"] = base
    path.write_text(json.dumps(data), encoding="utf-8")


def _revert(root, failing, **kw):
    return rr.review_reverify(root, base=BASE, slice_prefix=PREFIX, session_id=SESSION, failing=failing, **kw)


def test_snapshot_is_found_under_the_resolved_session_key(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    out = rr.review_reverify(root, base=BASE, slice_prefix=PREFIX)
    assert out["error"] is None
    assert out["snapshot"].endswith(f"{SESSION}/{PREFIX}.pre-review/manifest.json")


def test_snapshot_is_not_found_under_another_sessions_key(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-other")
    out = rr.review_reverify(root, base=BASE, slice_prefix=PREFIX)
    assert out["error"] is None
    assert out["snapshot"] is None
    assert out["snapshot_missing"] == f"no pre-review snapshot for {PREFIX}"
    assert out["degraded"] == [f"no pre-review snapshot for {PREFIX}"]
    assert out["edited_unmeasured"] == out["edited"]


def test_missing_snapshot_still_errors_in_revert_and_probe_modes(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-other")
    out = rr.review_reverify(root, base=BASE, slice_prefix=PREFIX, failing=["tests/test_mod.py::test_v"])
    assert out["error"] == f"no pre-review snapshot for {PREFIX}"
    out = rr.review_reverify(root, base=BASE, slice_prefix=PREFIX, failing=[], probe="open")
    assert out["error"] == f"no pre-review snapshot for {PREFIX}"


def _stage_run_snapshot(root, run_id: str, base: str) -> str:
    from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

    prefix = run_prep_slice_prefix(run_id, base)
    snap = Path(share_dir(str(root), SESSION)) / f"{prefix}.pre-review"
    snap.mkdir(parents=True)
    data = b"VALUE = 1\n"
    (snap / _sha(data)).write_bytes(data)
    (snap / "manifest.json").write_text(
        json.dumps({"base": base, "paths": ["pkg/mod.py"], "files": {"pkg/mod.py": _sha(data)}}), encoding="utf-8"
    )
    return prefix


def test_a_foreign_run_prep_prefix_resolves_to_the_current_runs_own_snapshot(world) -> None:
    root, _orig, _ = world
    own = _stage_run_snapshot(root, "ask-new", BASE)
    older = "manifest-ask-old-007584dab8e0-prep"
    out = rr.review_reverify(root, base=BASE, slice_prefix=older, session_id=SESSION, run_key="ask-new")
    assert out["error"] is None
    assert out["snapshot"].endswith(f"{own}.pre-review/manifest.json")
    assert "snapshot_missing" not in out


def test_a_foreign_run_prep_prefix_never_reads_the_other_runs_snapshot(world) -> None:
    root, _orig, _ = world
    older = _stage_run_snapshot(root, "ask-old", BASE)
    out = rr.review_reverify(root, base=BASE, slice_prefix=older, session_id=SESSION, run_key="ask-new")
    assert out["error"] is None
    assert out["snapshot"] is None
    assert out["snapshot_missing"].startswith("no pre-review snapshot for manifest-ask-new-")


def test_a_missing_own_snapshot_falls_back_to_the_runs_declared_paths(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    from coordinator_core.ops import review_prep

    monkeypatch.setattr(review_prep, "declared_paths_and_held", lambda *_a, **_k: (["pkg/mod.py"], {}))
    stage(root, ["tests/test_mod.py"])
    out = rr.review_reverify(root, base=BASE, slice_prefix="manifest-ask-old-x-prep", session_id=SESSION, run_key="ask-new")
    assert out["error"] is None
    assert out["edited"] == ["pkg/mod.py"]
    assert "tests/test_mod.py" in out["owned"]
    assert out["snapshot_missing"]


def test_a_path_bearing_run_key_is_refused_and_a_bare_one_is_not(world) -> None:
    root, _orig, _ = world
    own = "manifest-ask-new-x-prep"
    refused = rr.review_reverify(root, base=BASE, slice_prefix=own, session_id=SESSION, run_key="../x")
    assert "run_key must be a bare name" in refused["error"]
    accepted = rr.review_reverify(root, base=BASE, slice_prefix=own, session_id=SESSION, run_key="ask-new")
    assert accepted["error"] is None


def test_handler_slice_prefixes_degrade_per_entry_when_a_snapshot_is_missing(world) -> None:
    root, _orig, _ = world
    out = rr._handler(
        {"base": BASE, "slice_prefixes": [PREFIX, "manifest-ask-old-x-prep"], "session_id": SESSION, "run_key": "ask-new"},
        root,
    )
    assert out["error"] is None
    first, second = out["inventories"]
    assert first["error"] is None and first["snapshot"].endswith(f"{PREFIX}.pre-review/manifest.json")
    assert second["error"] is None and second["snapshot"] is None
    assert second["snapshot_missing"].startswith("no pre-review snapshot for manifest-ask-new-")


def test_explicit_session_id_wins_over_the_resolved_one(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-other")
    out = rr.review_reverify(root, base=BASE, slice_prefix=PREFIX, session_id=SESSION)
    assert out["error"] is None


def test_list_mode_reports_modified_deleted_and_created(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    (root / "pkg/other.py").unlink()
    (root / "tests/test_new.py").write_text("def test_n():\n    assert False\n", encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_new.py": "a1"})
    out = _list(root)
    assert out["error"] is None
    assert out["edited"] == ["pkg/mod.py", "pkg/other.py"]
    assert out["created"] == ["tests/test_new.py"]
    assert out["snapshot"].endswith(f"{PREFIX}.pre-review/manifest.json")
    assert "pkg/mod.py" in out["scope_files"]


def test_list_mode_surfaces_land_findings_and_scan_notes(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    comment = {"path": "pkg/mod.py", "text": "# x"}
    provenance = {"sha": "a" * 40}

    seen: dict = {}

    def land(_root, _base, notes=None, degraded=None, paths=None):
        seen["paths"] = paths
        degraded.append("comment scan incomplete: 2 file(s) over the 0.3s budget not lexed")
        notes.append("comment scan failed: OSError")
        return [comment], [provenance]

    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.setattr(rr, "_land_findings", land)
    out = _list(root)
    assert out["comment_findings"] == [comment]
    assert out["provenance_findings"] == [provenance]
    assert out["degraded"] == ["comment scan incomplete: 2 file(s) over the 0.3s budget not lexed"]
    assert out["error"] == "comment scan failed: OSError"
    assert seen["paths"] == ["pkg/mod.py"]


def test_list_mode_budget_overrun_is_not_an_error(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.setattr(rr, "_LAND_SCAN_BUDGET_S", -1.0)
    monkeypatch.setattr(rr, "_FULL_SHA_RE", rr.re.compile(r".+"))
    monkeypatch.setattr(rr.authorship, "default_runner", _overrun_runner)
    monkeypatch.setattr(rr.governed_by, "provenance_findings", lambda *_a, **_k: [])
    out = _list(root)
    assert out["error"] is None
    assert len(out["degraded"]) == 1 and out["degraded"][0].startswith("comment scan incomplete: 1 file(s)")


def _overrun_runner(args, _cwd, _stdin):
    if args[:1] == ["log"]:
        return (
            f"\x1e{'b' * 40}\x1f edit\n\nSession-Id: abc-123\n\x1f\n"
            "diff --git a/pkg/mod.py b/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1,0 +2 @@\n+# note\n"
        ).encode()
    blob = lambda text: b"%s blob %d\n%s\n" % (b"c" * 40, len(text), text)  # noqa: E731
    return blob(b"VALUE = 1\n") + blob(b"VALUE = 2\n# note\n")


def _ledger(monkeypatch, *rows) -> list[str]:
    """Patch the findings ledger to ``rows`` (applied rows) and return the sidecars param."""
    monkeypatch.setattr(review_findings_ledger, "read_ledger", lambda _p: (True, list(rows)))
    return ["review.md"]


def _row(fid, file, before, after):
    return {"id": fid, "file": file, "before": before, "after": after}


def test_failing_id_in_edited_test_file_inverts_the_finding_byte_for_byte(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, declared = world
    (root / "tests/test_plain.py").write_bytes(b"def test_p():\n    assert undefined_local\n")
    sidecars = _ledger(monkeypatch, _row("F1", "tests/test_plain.py", "    assert True\n", "    assert undefined_local\n"))
    out = _revert(root, ["tests/test_plain.py::test_p"], sidecars=sidecars)
    assert out["error"] is None
    assert [(e["path"], e["action"], e["tests"]) for e in out["reverted"]] == [
        ("tests/test_plain.py", "reverted-findings", ["tests/test_plain.py::test_p"])
    ]
    assert (root / "tests/test_plain.py").read_bytes() == orig["tests/test_plain.py"]
    assert out["unattributed"] == []
    assert declared.count((root / "tests/test_plain.py").as_posix()) == 1


def test_failing_test_importing_an_edited_module_inverts_that_modules_finding(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, _ = world
    (root / "pkg/mod.py").write_bytes(b"VALUE = 99\n")
    sidecars = _ledger(monkeypatch, _row("F1", "pkg/mod.py", "VALUE = 1\n", "VALUE = 99\n"))
    out = _revert(root, ["tests/test_mod.py::test_v"], sidecars=sidecars)
    assert [e["path"] for e in out["reverted"]] == ["pkg/mod.py"]
    assert (root / "pkg/mod.py").read_bytes() == orig["pkg/mod.py"]


def test_created_test_file_named_by_failing_id_is_removed(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    new = root / "tests/test_new.py"
    new.write_text("def test_n():\n    assert False\n", encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_new.py": "a1"})
    out = _revert(root, ["tests/test_new.py::test_n"])
    assert [(e["path"], e["action"]) for e in out["reverted"]] == [("tests/test_new.py", "removed")]
    assert not new.exists()
    kept = root / out["reverted"][0]["kept_at"]
    assert kept.read_text(encoding="utf-8") == "def test_n():\n    assert False\n"
    assert "removed" in kept.parts


def test_untracked_file_of_an_agent_that_wrote_a_foreign_path_is_foreign_and_untouched(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sibling run's agent wrote a declared path and an undeclared untracked one; neither is this run's."""
    root, _orig, _ = world
    declared = root / "docs/plans/sib.md"
    undeclared = root / "scratch/sib/notes.md"
    own = root / "tests/test_own.py"
    for f in (declared, undeclared, own):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"def test_x():\n    assert False\n")
    monkeypatch.setattr(
        review_edits, "review_writes",
        lambda *_a, **_k: {"docs/plans/sib.md": "sib", "scratch/sib/notes.md": "sib", "tests/test_own.py": "mine"},
    )
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {"docs/plans/sib.md": "run-b"})
    listed = _list(root)
    assert listed["created"] == ["tests/test_own.py"]
    assert listed["foreign"] == ["docs/plans/sib.md", "scratch/sib/notes.md"]
    out = _revert(root, ["scratch/sib/notes.md::test_x", "tests/test_own.py::test_x"])
    assert [r["path"] for r in out["reverted"]] == ["tests/test_own.py"]
    assert declared.exists() and undeclared.exists()


def test_id_implicating_nothing_is_unattributed(world) -> None:
    root, _orig, _ = world
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    out = _revert(root, ["tests/test_plain.py::test_p"])
    assert out["reverted"] == []
    assert out["unattributed"] == ["tests/test_plain.py::test_p"]
    assert (root / "pkg/other.py").read_text(encoding="utf-8") == "OTHER = 2\n"


def _export(root, name, *, red=(), export: str = "ok", exit_code: int = 1):
    tail = json.dumps({"baseline_export": {"export": export, "runner_exit": exit_code}})
    body = "".join(f"FAILED {i} - AssertionError\n" for i in red) + tail + "\n"
    (root / name).write_text(body, encoding="utf-8")
    return name


def test_base_export_red_ids_are_pre_existing(world) -> None:
    root, _orig, _ = world
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    path = _export(root, "base.txt", red=["tests/test_plain.py::test_p"])
    out = _revert(root, ["tests/test_plain.py::test_p"], base_export_path=path)
    assert out["pre_existing"] == ["tests/test_plain.py::test_p"]
    assert out["unattributed"] == [] and out["unmeasured"] == []
    assert out["base_unmeasured"] is False


@pytest.mark.parametrize("export,code", [("fail", 1), ("ok", 2), ("ok", 3)])
def test_base_export_invalid_tail_moves_unattributed_to_unmeasured(world, export, code) -> None:
    root, _orig, _ = world
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    path = _export(root, "base.txt", red=["tests/test_plain.py::test_p"], export=export, exit_code=code)
    out = _revert(root, ["tests/test_plain.py::test_p"], base_export_path=path)
    assert out["base_unmeasured"] is True
    assert out["pre_existing"] == [] and out["unattributed"] == []
    assert out["unmeasured"] == ["tests/test_plain.py::test_p"]


def test_base_export_missing_or_non_json_file_is_unmeasured(world) -> None:
    root, _orig, _ = world
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    (root / "junk.txt").write_text("FAILED x::y\nnot json\n", encoding="utf-8")
    for path in ("absent.txt", "junk.txt"):
        out = _revert(root, ["tests/test_plain.py::test_p"], base_export_path=path)
        assert out["base_unmeasured"] is True
        assert out["unmeasured"] == ["tests/test_plain.py::test_p"]


def test_without_base_export_path_the_response_has_no_unmeasured_keys(world) -> None:
    root, _orig, _ = world
    out = _revert(root, ["tests/test_plain.py::test_p"])
    assert "unmeasured" not in out and "base_unmeasured" not in out


def test_handler_rejects_a_non_string_base_export_path(world) -> None:
    root, _orig, _ = world
    out = rr._handler({"failing": ["a::b"], "base_export_path": 5, "base": BASE,
                       "slice_prefix": PREFIX, "session_id": SESSION}, repo_root=root)
    assert out["error"] and "base_export_path" in out["error"]


def test_second_identical_revert_reverts_nothing_and_keeps_the_record(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "tests/test_plain.py").write_text("def test_p():\n    assert nope\n", encoding="utf-8")
    sidecars = _ledger(monkeypatch, _row("F1", "tests/test_plain.py", "    assert True\n", "    assert nope\n"))
    first = _revert(root, ["tests/test_plain.py::test_p"], sidecars=sidecars)
    second = _revert(root, ["tests/test_plain.py::test_p"], sidecars=sidecars)
    assert len(first["reverted"]) == 1
    assert second["reverted"] == [] and second["unattributed"] == []
    assert second["kept"] == []
    record = json.loads((root / second["record"]).read_text(encoding="utf-8"))
    assert [e["path"] for e in record["reverted"]] == ["tests/test_plain.py"]


def test_revert_returns_finding_ids_for_the_reverted_path_only(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "tests/test_plain.py").write_text("def test_p():\n    assert nope\n", encoding="utf-8")
    sidecars = _ledger(
        monkeypatch,
        _row("F1", "tests/test_plain.py", "    assert True\n", "    assert nope\n"),
        _row("F2", "pkg/mod.py", "VALUE = 1\n", "VALUE = 2\n"),
    )
    out = _revert(root, ["tests/test_plain.py::test_p"], sidecars=sidecars)
    assert out["reverted"][0]["findings"] == [{"sidecar": "review.md", "id": "F1"}]


def test_edited_path_with_no_applied_finding_is_kept_and_untouched(world) -> None:
    root, _orig, _ = world
    edit = "def test_p():\n    assert nope\n"
    (root / "tests/test_plain.py").write_text(edit, encoding="utf-8")
    bare = _revert(root, ["tests/test_plain.py::test_p"])
    assert bare["error"] is None and bare["reverted"] == []
    assert bare["kept"] == [{
        "path": "tests/test_plain.py",
        "tests": ["tests/test_plain.py::test_p"],
        "findings": [{"sidecar": None, "id": None, "reason": "no-finding"}],
    }]
    assert (root / "tests/test_plain.py").read_text(encoding="utf-8") == edit


def test_handler_validates_probe_and_failing_before(world) -> None:
    root, _orig, _ = world
    base = {"base": BASE, "slice_prefix": PREFIX, "session_id": SESSION}
    assert "probe" in rr._handler({**base, "probe": "sideways"}, root)["error"]
    assert "requires failing" in rr._handler({**base, "probe": "open"}, root)["error"]
    assert "failing_before" in rr._handler({**base, "failing": [], "failing_before": "x"}, root)["error"]


def test_revert_refuses_while_a_probe_is_open(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "tests/test_plain.py").write_bytes(b"def test_p():\n    assert nope\n")
    sidecars = _ledger(monkeypatch, _row("F1", "tests/test_plain.py", "    assert True\n", "    assert nope\n"))
    failing = ["tests/test_plain.py::test_p"]
    opened = rr.review_reverify(
        root, base=BASE, slice_prefix=PREFIX, session_id=SESSION, failing=failing, sidecars=sidecars, probe="open"
    )
    assert opened["error"] is None and opened["rerun"] == failing
    assert (root / "tests/test_plain.py").read_bytes() == _orig["tests/test_plain.py"]
    out = _revert(root, failing, sidecars=sidecars)
    assert out["error"] and "probe" in out["error"] and out["reverted"] == []
    closed = rr.review_reverify(
        root, base=BASE, slice_prefix=PREFIX, session_id=SESSION, failing=failing, probe="close"
    )
    assert closed["error"] is None
    assert (root / "tests/test_plain.py").read_text(encoding="utf-8") == "def test_p():\n    assert nope\n"


def test_no_manifest_is_reported_not_an_error(world) -> None:
    root, _orig, _ = world
    out = rr.review_reverify(root, base=BASE, slice_prefix="missing", session_id=SESSION)
    assert out["error"] is None and out["edited"] == []
    assert out["snapshot_missing"] == "no pre-review snapshot for missing"


@pytest.mark.parametrize("prefix", ["../x", "a/b", "a\\b", ".."])
def test_path_shaped_slice_prefix_is_refused(world, prefix) -> None:
    root, _orig, _ = world
    out = rr.review_reverify(root, base=BASE, slice_prefix=prefix, session_id=SESSION)
    assert "bare name" in out["error"]


def test_path_escaping_the_root_is_an_error(world) -> None:
    root, _orig, _ = world
    manifest = Path(share_dir(str(root), SESSION)) / f"{PREFIX}.pre-review" / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["files"]["../escape.py"] = "0" * 64
    manifest.write_text(json.dumps(data), encoding="utf-8")
    out = _revert(root, ["tests/test_plain.py::test_p"])
    assert out["error"] and out["reverted"] == []


def test_handler_requires_repo_root_and_dispatches(world) -> None:
    root, _orig, _ = world
    assert rr._handler({"base": BASE, "slice_prefix": PREFIX}, None)["error"]
    out = rr._handler({"base": BASE, "slice_prefix": PREFIX, "session_id": SESSION}, root)
    assert out["error"] is None and out["edited"] == []


def test_concurrent_run_dirty_file_is_foreign_and_never_reverted(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs share a session: run B's declared file and a pre-snapshot dirty file sit in the
    tree beside run A's own created file. Reverify of A leaves B's bytes untouched."""
    root, _orig, _ = world
    b_declared = root / "tests/test_b_declared.py"
    b_old = root / "tests/test_b_old.py"
    a_new = root / "tests/test_a_new.py"
    for f in (b_declared, b_old, a_new):
        f.write_bytes(b"def test_x():\n    assert False\n")
    import os
    os.utime(b_old, (1.0, 1.0))
    before = {f: f.read_bytes() for f in (b_declared, b_old)}
    monkeypatch.setattr(
        review_edits, "review_writes",
        lambda *_a, **_k: {"tests/test_b_declared.py": "a1", "tests/test_b_old.py": "a2", "tests/test_a_new.py": "a3"},
    )
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {"tests/test_b_declared.py": "run-b"})
    listed = _list(root)
    assert listed["created"] == ["tests/test_a_new.py"]
    assert listed["foreign"] == ["tests/test_b_declared.py", "tests/test_b_old.py"]
    out = _revert(root, [
        "tests/test_b_declared.py::test_x", "tests/test_b_old.py::test_x", "tests/test_a_new.py::test_x",
    ])
    assert [r["path"] for r in out["reverted"]] == ["tests/test_a_new.py"]
    assert out["foreign"] == ["tests/test_b_declared.py::test_x", "tests/test_b_old.py::test_x"]
    assert {f: f.read_bytes() for f in (b_declared, b_old)} == before
    assert not a_new.exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_tracked_at_base_undeclared_foreign_file_is_not_removed(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path tracked in the snapshot's base commit cannot be review-created, even when no sibling
    declared it and its mtime is after the snapshot."""
    root, _orig, _ = world
    tracked = root / "tests/test_tracked_foreign.py"
    tracked.write_bytes(b"def test_x():\n    assert True\n")
    base = _commit_tracked(root, monkeypatch, ["tests/test_tracked_foreign.py"])
    tracked.write_bytes(b"def test_x():\n    assert False\n")
    before = tracked.read_bytes()
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_tracked_foreign.py": "a1"})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    out = rr.review_reverify(
        root, base=base, slice_prefix=PREFIX, session_id=SESSION, failing=["tests/test_tracked_foreign.py::test_x"]
    )
    assert out["reverted"] == []
    assert out["foreign"] == ["tests/test_tracked_foreign.py::test_x"]
    assert tracked.read_bytes() == before


def _commit_tracked(root, monkeypatch, rels):
    """Commit ``rels`` as the run base and re-point the manifest at it."""
    import os

    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for argv in (["init", "-q"], ["add", *rels], ["commit", "-q", "-m", "base"]):
        git_setup.run(["git", "-C", str(root), *argv], check=True, env=env, capture_output=True, creationflags=_NOWIN)
    base = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, creationflags=_NOWIN,
    ).stdout.strip()
    _set_base(root, base)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("spawn")))
    monkeypatch.setattr(rr, "_land_findings", lambda *_a, **_k: ([], []))
    return base


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_list_mode_outside_declared_reports_tracked_review_fix_not_in_manifest(world, monkeypatch):
    root, _orig, _ = world
    own = root / "tests/test_contracts.py"
    sib = root / "tests/test_sibling_declared.py"
    other = root / "tests/test_other_agent.py"
    for f in (own, sib, other):
        f.write_bytes(b"def test_x():\n    assert True\n")
    base = _commit_tracked(root, monkeypatch, ["tests/test_contracts.py", "tests/test_sibling_declared.py", "tests/test_other_agent.py"])
    for f in (own, sib, other):
        f.write_bytes(b"def test_x():\n    assert False\n")
    writes = {"tests/test_contracts.py": "a1", "tests/test_sibling_declared.py": "a1", "tests/test_other_agent.py": "stranger"}
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: dict(writes))
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {"tests/test_sibling_declared.py": "run-b"})
    monkeypatch.setattr(
        review_edit_source, "session_agent_writes",
        lambda *_a, **_k: {"a1": {f".coordinator-local/x/{PREFIX}/note.md"}},
    )
    out = rr.review_reverify(root, base=base, slice_prefix=PREFIX, session_id=SESSION)
    assert out["error"] is None
    assert out["outside_declared"] == ["tests/test_contracts.py"]
    # No review-written path is the run's own, so `created` is the run-diff derivation over the manifest, never the outside path.
    assert out["derived_from"] == "run_diff"
    assert "tests/test_contracts.py" not in out["created"]
    assert out["foreign"] == ["tests/test_other_agent.py", "tests/test_sibling_declared.py"]
    assert "tests/test_contracts.py" not in out["edited"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_outside_declared_path_is_foreign_in_revert_mode_and_untouched(world, monkeypatch):
    root, _orig, _ = world
    tracked = root / "tests/test_contracts.py"
    tracked.write_bytes(b"def test_x():\n    assert True\n")
    base = _commit_tracked(root, monkeypatch, ["tests/test_contracts.py"])
    tracked.write_bytes(b"def test_x():\n    assert False\n")
    before = tracked.read_bytes()
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_contracts.py": "a1"})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(
        review_edit_source, "session_agent_writes",
        lambda *_a, **_k: {"a1": {f".coordinator-local/x/{PREFIX}/note.md"}},
    )
    out = rr.review_reverify(
        root, base=base, slice_prefix=PREFIX, session_id=SESSION, failing=["tests/test_contracts.py::test_x"]
    )
    assert out["reverted"] == []
    assert out["foreign"] == ["tests/test_contracts.py::test_x"]
    assert tracked.read_bytes() == before


def test_list_mode_without_a_write_record_has_empty_outside_declared(world):
    root, _orig, _ = world
    assert _list(root)["outside_declared"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_removed_created_path_leaves_no_intent_to_add_entry(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)

    def git(*args) -> str:
        return git_setup.run(
            ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, creationflags=_NOWIN
        ).stdout

    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("add", "pkg", "tests/test_plain.py", "tests/test_mod.py")
    git("commit", "-q", "-m", "seed")
    base = git("rev-parse", "HEAD").strip()
    _set_base(root, base)
    new = root / "tests/test_new.py"
    new.write_text("def test_n():\n    assert False\n", encoding="utf-8")
    git("add", "-N", "tests/test_new.py")
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    git("add", "pkg/other.py")
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"tests/test_new.py": "a1"})

    out = rr.review_reverify(
        root, base=base, slice_prefix=PREFIX, session_id=SESSION, failing=["tests/test_new.py::test_n"]
    )

    assert out["error"] is None and out["index_residue"] == []
    assert not new.exists()
    assert git("ls-files", "--", "tests/test_new.py") == ""
    assert git("diff", "--cached", "--name-only").split() == ["pkg/other.py"]


def _add_tripwire(root) -> None:
    (root / "tests/test_tripwire.py").write_text(
        'def test_t():\n    assert open("pkg/mod.py")\n', encoding="utf-8"
    )
    stage(root, ["tests/test_tripwire.py"])


def test_tripwire_list_mode_returns_test_naming_an_edited_file(world) -> None:
    root, _orig, _ = world
    _add_tripwire(root)
    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert _list(root)["tripwires"] == ["tests/test_tripwire.py"]


def test_tripwire_list_mode_created_file_selects_own_dir_walker_not_shallow_walkers(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    walk = 'from pathlib import Path\nfor p in Path("{}").rglob("*.py"):\n    pass\n'
    (root / "tests/test_walk_root.py").write_text(walk.format("pkg"), encoding="utf-8")
    (root / "tests/test_walk_own.py").write_text(walk.format("pkg/sub"), encoding="utf-8")
    (root / "tests/test_names_mod.py").write_text('X = "pkg/mod.py"\n', encoding="utf-8")
    stage(root, ["tests/test_walk_root.py", "tests/test_walk_own.py", "tests/test_names_mod.py"])
    (root / "pkg/sub").mkdir()
    (root / "pkg/sub/new.py").write_text("X = 1\n", encoding="utf-8")
    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {"pkg/sub/new.py": "a1"})
    out = _list(root)
    assert out["tripwires"] == ["tests/test_names_mod.py", "tests/test_walk_own.py"]


def test_tripwire_list_mode_ignores_unrelated_edit_and_empty_edit_set(world) -> None:
    root, _orig, _ = world
    _add_tripwire(root)
    assert _list(root)["tripwires"] == []
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    assert _list(root)["tripwires"] == []


def test_tripwire_edited_test_file_naming_another_edit_stays_in_edited_only(world) -> None:
    root, _orig, _ = world
    (root / "tests/test_plain.py").write_text('X = "pkg/mod.py"\n', encoding="utf-8")
    stage(root, ["tests/test_plain.py"])
    (root / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    out = _list(root)
    assert "tests/test_plain.py" in out["edited"]
    assert out["tripwires"] == []


def test_tripwire_failing_node_inverts_the_finding_in_the_file_it_names(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, _ = world
    _add_tripwire(root)
    (root / "pkg/mod.py").write_bytes(b"VALUE = 2\n")
    sidecars = _ledger(monkeypatch, _row("F1", "pkg/mod.py", "VALUE = 1\n", "VALUE = 2\n"))
    out = _revert(root, ["tests/test_tripwire.py::test_t"], sidecars=sidecars)
    assert [(e["path"], e["tests"]) for e in out["reverted"]] == [
        ("pkg/mod.py", ["tests/test_tripwire.py::test_t"])
    ]
    assert out["unattributed"] == []
    assert (root / "pkg/mod.py").read_bytes() == orig["pkg/mod.py"]


def test_tripwire_failing_node_naming_only_unedited_file_is_unattributed(world) -> None:
    root, _orig, _ = world
    _add_tripwire(root)
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    out = _revert(root, ["tests/test_tripwire.py::test_t"])
    assert out["reverted"] == []
    assert out["unattributed"] == ["tests/test_tripwire.py::test_t"]


_PEER_NODE = "tests/test_plain.py::test_gate"
_PEER_FILE = "benchmarks/peer_untracked.py"


def _untracked_peer(root, monkeypatch, *, text_paths):
    """A peer's untracked file the node's failure names; HEAD holds every other path."""
    f = root / _PEER_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"import threading\n")
    monkeypatch.setattr(rr, "_head_readable", lambda _r: True)
    monkeypatch.setattr(rr.git_state, "head_blobs", lambda r, paths: {
        p: (0o100644, _sha1(r / p)) for p in paths if p != _PEER_FILE
    })
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.land_run.foreign_halted_withheld", lambda *_a, **_k: {},
    )
    return {_PEER_NODE: "AmpSite(path='" + "', path='".join(text_paths) + "')"}


def _sha1(path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def test_base_green_red_raised_only_by_an_untracked_out_of_footprint_file_is_foreign_red(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    out_text = _untracked_peer(root, monkeypatch, text_paths=[_PEER_FILE])
    out = _revert(root, [_PEER_NODE], failing_at_base=[], run_id="me", failing_output=out_text)
    assert out["foreign_red"] == {_PEER_NODE: [_PEER_FILE]}
    assert out["unattributed"] == [] and out["sibling_owned"] == []
    assert _PEER_NODE not in out["passed_at_base"]


def test_base_green_red_whose_cause_is_in_the_declared_writes_stays_owned(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    out_text = _untracked_peer(root, monkeypatch, text_paths=[_PEER_FILE, "pkg/other.py"])
    (root / "pkg/other.py").write_bytes(b"OTHER = 2\n")
    monkeypatch.setattr(rr.git_state, "head_blobs", lambda r, paths: {
        p: (0o100644, "0" * 40 if p == "pkg/other.py" else _sha1(r / p)) for p in paths if p != _PEER_FILE
    })
    out = _revert(root, [_PEER_NODE], failing_at_base=[], run_id="me", failing_output=out_text)
    assert out["foreign_red"] == {} and out["unattributed"] == [_PEER_NODE]


def _base_tree(monkeypatch, root, base_bytes):
    """Pin the manifest base to a 40-hex commit whose tree holds ``base_bytes`` (path -> bytes); returns the sha."""
    sha = "b" * 40
    _set_base(root, sha)
    blobs = {f"{i:040x}": data for i, data in enumerate(base_bytes.values(), 1)}
    by_path = dict(zip(base_bytes, blobs))
    monkeypatch.setattr(rr.git_state, "read_commit", lambda _r, s: type("C", (), {"tree": "t" * 40})() if s == sha else None)
    monkeypatch.setattr(rr, "_leaves", lambda _r, _t, rels: {p: (0o100644, by_path[p]) for p in rels if p in by_path})
    monkeypatch.setattr(rr, "_blob", lambda _r, entry: blobs[entry[1]])
    monkeypatch.setattr(rr, "_land_findings", lambda *_a, **_k: ([], []))
    return sha


def test_list_mode_derives_edited_and_created_from_the_run_diff_when_review_changed_nothing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, _ = world
    path = _manifest_path(root)
    data = json.loads(path.read_text(encoding="utf-8"))
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests/x.test.js").write_bytes(b"test('x', () => {});\n")
    data["files"]["tests/x.test.js"] = _sha(b"test('x', () => {});\n")
    path.write_text(json.dumps(data), encoding="utf-8")
    base = {k: v for k, v in orig.items()}
    base["pkg/mod.py"] = b"VALUE = 0\n"
    sha = _base_tree(monkeypatch, root, base)
    out = rr.review_reverify(root, base=sha, slice_prefix=PREFIX, session_id=SESSION)
    assert out["edited"] == ["pkg/mod.py"]
    assert out["created"] == ["tests/x.test.js"]
    assert out["derived_from"] == "run_diff"


def test_list_mode_keeps_review_edits_and_does_not_derive_when_review_changed_something(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, _ = world
    (root / "pkg/other.py").write_bytes(b"OTHER = 9\n")
    sha = _base_tree(monkeypatch, root, {**orig, "pkg/mod.py": b"VALUE = 0\n"})
    out = rr.review_reverify(root, base=sha, slice_prefix=PREFIX, session_id=SESSION)
    assert out["edited"] == ["pkg/other.py"]
    assert "derived_from" not in out


def test_list_mode_run_diff_is_empty_when_files_match_base(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, orig, _ = world
    sha = _base_tree(monkeypatch, root, orig)
    out = rr.review_reverify(root, base=sha, slice_prefix=PREFIX, session_id=SESSION)
    assert out["edited"] == [] and out["created"] == [] and "derived_from" not in out


def _stub_measure(monkeypatch, red, calls):
    from coordinator_core.ops import reverify_base_measure

    def measure(sha, ids, _root, _budget):
        calls.append((sha, list(ids)))
        return {i for i in ids if i in red}, {i for i in ids if i not in red}, None

    monkeypatch.setattr(reverify_base_measure, "measure_ids", measure)


def test_red_outside_the_write_set_that_is_red_at_base_is_pre_existing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    base = "a" * 40
    _set_base(root, base)
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    calls: list = []
    node = "tests/test_untouched.py::test_u"
    _stub_measure(monkeypatch, {node}, calls)
    out = rr.review_reverify(root, base=base, slice_prefix=PREFIX, session_id=SESSION, failing=[node])
    assert calls == [(base, [node])]
    assert out["pre_existing"] == [node]
    assert out["unattributed"] == []


def test_red_outside_the_write_set_that_is_green_at_base_stays_a_blocker(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    base = "b" * 40
    _set_base(root, base)
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    calls: list = []
    node = "tests/test_untouched.py::test_u"
    _stub_measure(monkeypatch, set(), calls)
    out = rr.review_reverify(root, base=base, slice_prefix=PREFIX, session_id=SESSION, failing=[node])
    assert calls and calls[0][1] == [node]
    assert out["pre_existing"] == []
    assert out["unattributed"] == [node]


def test_measure_retrying_stops_at_the_cap_on_changing_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import reverify_base_measure

    n = {"i": 0}
    sleeps: list = []

    def measure(_sha, _ids, _root, _budget):
        n["i"] += 1
        return set(), set(), f"err{n['i']}"

    monkeypatch.setattr(reverify_base_measure, "measure_ids", measure)
    monkeypatch.setattr(rr.time, "sleep", sleeps.append)
    out = rr._measure_retrying("a" * 40, ["x"], Path("."))
    assert n["i"] == rr._MEASURE_MAX_RETRIES + 1 and out[2] == f"err{n['i']}"
    assert len(sleeps) == rr._MEASURE_MAX_RETRIES and max(sleeps) <= rr._MEASURE_BACKOFF_CEILING_S


def test_measure_retrying_identical_error_stands_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import reverify_base_measure

    n = {"i": 0}

    def measure(_sha, _ids, _root, _budget):
        n["i"] += 1
        return set(), set(), "same"

    monkeypatch.setattr(reverify_base_measure, "measure_ids", measure)
    monkeypatch.setattr(rr.time, "sleep", lambda _s: None)
    assert rr._measure_retrying("a" * 40, ["x"], Path("."))[2] == "same" and n["i"] == 2


def _numbered(n: int, mark: dict | None = None) -> bytes:
    mark = mark or {}
    return "".join(f"{mark.get(i, f'line {i}')}\n" for i in range(n)).encode()


def test_merge_foreign_delta_over_the_line_cap_merges_disjoint_hunks() -> None:
    n = 2500
    own = _numbered(n)
    post = _numbered(n, {10: "foreign edit"})
    head = _numbered(n, {2000: "head edit"})
    merged = rr._merge_foreign_delta(own, post, head)
    assert merged == _numbered(n, {10: "foreign edit", 2000: "head edit"})


def test_merge_foreign_delta_over_the_line_cap_refuses_a_collision_with_head() -> None:
    n = 2500
    own = _numbered(n)
    assert rr._merge_foreign_delta(own, _numbered(n, {10: "foreign"}), _numbered(n, {10: "head"})) is None


def _touch_world(monkeypatch: pytest.MonkeyPatch, head: bytes, own: bytes):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    monkeypatch.setattr(cov, "_head_sources", lambda _r, rels: {r: head for r in rels})
    monkeypatch.setattr(cov, "own_hunk_overrides", lambda _r, _id, rels, **_k: {r: own for r in rels})


def test_touched_by_own_hunks_splits_a_changed_test_from_an_untouched_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = b"def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"
    own = b"def test_a():\n    assert 2\n\n\ndef test_b():\n    assert 1\n"
    _touch_world(monkeypatch, head, own)
    nodes = ["tests/t.py::test_a", "tests/t.py::test_b"]
    assert rr._touched_by_own_hunks(tmp_path, "run", nodes, {"tests/t.py"}) == {"tests/t.py::test_a"}


def test_touched_by_own_hunks_counts_changed_shared_code_for_every_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = b"import os\n\n\ndef test_a():\n    assert 1\n"
    own = b"import sys\n\n\ndef test_a():\n    assert 1\n"
    _touch_world(monkeypatch, head, own)
    assert rr._touched_by_own_hunks(tmp_path, "run", ["tests/t.py::test_a"], {"tests/t.py"}) == {"tests/t.py::test_a"}


def test_touched_by_own_hunks_ignores_a_file_the_run_never_wrote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _touch_world(monkeypatch, b"", b"")
    assert rr._touched_by_own_hunks(tmp_path, "run", ["tests/t.py::test_a"], set()) == set()


def test_merge_foreign_delta_refuses_an_image_past_its_own_bound() -> None:
    from coordinator_core.git.own_delta_merge import MAX_FOLD_LINES

    n = MAX_FOLD_LINES + 1
    own = _numbered(n)
    assert rr._merge_foreign_delta(own, _numbered(n, {3: "x"}), _numbered(n, {9: "h"})) is None


def test_ruled_foreign_red_the_run_never_touched_is_adopted_as_sibling_owned(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    monkeypatch.setattr(rr, "_touched_by_own_hunks", lambda _r, _run, _nodes, _w: set())
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    node = "tests/test_plain.py::test_p"
    out = _revert(root, [node], run_id="run-a", ruled_foreign={node: "run-b"})
    assert out["error"] is None
    assert out["ruled_foreign"] == {node: "run-b"}
    assert node in out["sibling_owned"]
    assert out["unattributed"] == []


def test_ruled_foreign_red_the_run_touched_stays_blocking(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _ = world
    (root / "pkg/other.py").write_text("OTHER = 2\n", encoding="utf-8")
    node = "tests/test_plain.py::test_p"
    monkeypatch.setattr(rr, "_touched_by_own_hunks", lambda _r, _run, nodes, _w: set(nodes))
    out = _revert(root, [node], run_id="run-a", ruled_foreign={node: "run-b"})
    assert out["ruled_foreign"] == {}
    assert out["unattributed"] == [node]


def test_defines_test_accepts_a_def_and_refuses_a_call_or_comment() -> None:
    assert rr._defines_test(b"class T:\n    async def test_a(self):\n        pass\n", "test_a")
    assert not rr._defines_test(b"# test_a was removed\nhelper(test_a)\ndef test_ab(): pass\n", "test_a")
