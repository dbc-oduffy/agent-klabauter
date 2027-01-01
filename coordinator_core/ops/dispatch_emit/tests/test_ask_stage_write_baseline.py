"""ask.stage records write_baseline for each dispatched row's declared file writes."""

from __future__ import annotations

import hashlib
import json
import subprocess

import pytest
import yaml

from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit.ask_contract import ManifestRow
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha, fingerprint
from coordinator_core.testing import git_setup
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import SimpleNamespace

SIZING_REL = "state/sizings/2026-10-23-fixture.yaml"


def _sizing(repo) -> None:
    doc = {"intent": "Fix pkg/a.py and pkg/new.py.", "exit_criterion": {"statement": "ok"}, "estimate": {"tshirt": "XS"}}
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def test_stage_records_dirty_blob_and_null_for_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sizing(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty\n", encoding="utf-8", newline="\n")

    def boom(*a, **k):
        raise AssertionError("spawn")

    real = ask_stage._write_baseline.capture

    def guarded(root, paths):
        monkeypatch.setattr(subprocess, "Popen", boom)
        try:
            return real(root, paths)
        finally:
            monkeypatch.undo()

    monkeypatch.setattr(ask_stage._write_baseline, "capture", guarded)
    m = stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py", "pkg/new.py"])
    data = json.loads(json.dumps(m.to_json()))
    assert data["write_baseline"]["pkg/a.py"] == fingerprint(tmp_path, "pkg/a.py")
    assert data["write_baseline"]["pkg/a.py"] is not None
    assert data["write_baseline"]["pkg/new.py"] is None


def test_directories_and_globs_are_never_baselined(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "f.py").write_text("x\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("d", "d/", "g/*.py", "f.py"), 0)]
    assert set(ask_stage._stage_write_baseline(tmp_path, rows)) == {"f.py"}


def test_adopting_row_paths_are_absent(tmp_path: Path) -> None:
    (tmp_path / "s.py").write_text("x\n", encoding="utf-8", newline="\n")
    rows = [
        ManifestRow("S1", "executor", "sonnet", "b.md", ("s.py",), 0, adopts_stranded=True),
        ManifestRow("C1", "executor", "sonnet", "b.md", ("c.py",), 0),
    ]
    assert ask_stage._stage_write_baseline(tmp_path, rows) == {"c.py": None}


def _halt(tmp_path, run_id, baseline, base_sha="a" * 40) -> Path:
    rec = ask_stage.record_dir(tmp_path, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "x", "run_base_sha": base_sha}), encoding="utf-8", newline="\n"
    )
    (rec / "manifest.json").write_text(json.dumps({"write_baseline": baseline}), encoding="utf-8", newline="\n")
    return rec


EXTRA_BYTES = b"base content\n"
BASE_EXTRA = blob_sha(EXTRA_BYTES)


def _oid(kind: bytes, payload: bytes) -> str:
    return hashlib.sha1(kind + b" %d\0" % len(payload) + payload).hexdigest()


_PKG_TREE = b"100644 extra.py\0" + bytes.fromhex(BASE_EXTRA)
_ROOT_TREE = b"40000 pkg\0" + bytes.fromhex(_oid(b"tree", _PKG_TREE))
_COMMIT = b"tree " + _oid(b"tree", _ROOT_TREE).encode() + b"\n\nbase\n"
BASE = _oid(b"commit", _COMMIT)


@pytest.fixture
def base_repo(tmp_path: Path) -> Path:
    """A `.git` holding commit `BASE` whose tree holds only pkg/extra.py, written in process."""
    gitdir = tmp_path / ".git"
    (gitdir / "objects").mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
    for kind, payload in ((b"blob", EXTRA_BYTES), (b"tree", _PKG_TREE), (b"tree", _ROOT_TREE), (b"commit", _COMMIT)):
        write_object(gitdir, kind, payload)
    return tmp_path


def test_refire_baseline_is_the_halted_run_base_not_the_live_tree(tmp_path: Path, base_repo) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("first fire output\n", encoding="utf-8", newline="\n")
    (tmp_path / "pkg" / "extra.py").write_text("live\n", encoding="utf-8", newline="\n")
    base_a = "0" * 40
    rec = _halt(tmp_path, "r1", {"pkg/a.py": base_a, "pkg/new.py": None}, BASE)
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/a.py", "pkg/new.py", "pkg/extra.py"), 0)]
    got = ask_stage._stage_write_baseline(tmp_path, rows, rec)
    assert got["pkg/a.py"] == base_a
    assert got["pkg/new.py"] is None
    assert got["pkg/extra.py"] == BASE_EXTRA != fingerprint(tmp_path, "pkg/extra.py")
    # the earlier fire's output differs from that baseline, so it counts as written
    assert ask_stage._write_baseline.unwritten(tmp_path, got, ["pkg/a.py"]) == []


def test_refire_without_a_usable_manifest_baselines_at_the_run_base(tmp_path: Path, base_repo) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "extra.py").write_text("first fire output\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/extra.py", "pkg/new.py"), 0)]
    for i, manifest in enumerate((None, "{not json", json.dumps({"rows": []}))):
        rec = _halt(tmp_path, f"m{i}", {}, BASE)
        if manifest is None:
            (rec / "manifest.json").unlink()
        else:
            (rec / "manifest.json").write_text(manifest, encoding="utf-8")
        got = ask_stage._stage_write_baseline(tmp_path, rows, rec)
        assert got == {"pkg/extra.py": BASE_EXTRA, "pkg/new.py": None}
        # the halted fire's output is written work, not unwritten
        assert ask_stage._write_baseline.unwritten(tmp_path, got, ["pkg/extra.py"]) == []


@pytest.fixture(autouse=True)
def _hermetic_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No system, global or env-injected git config: the zero-spawn path is read against a known stack."""
    empty = tmp_path.parent / f"{tmp_path.name}-empty-gitconfig"
    empty.write_text("", encoding="utf-8", newline="\n")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)


@pytest.fixture
def git_spawns(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Counts `run_git` spawns made by `ask_stage`; any other process start fails the test."""
    from coordinator_core.git import run as git_run

    real = git_run.run_git
    calls: list[list[str]] = []

    def counting(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(git_run, "run_git", counting)
    return calls


def test_refire_baseline_converts_in_process_with_zero_spawns(base_repo, git_spawns, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("process spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ask_stage._run_base_blobs(base_repo, BASE, ["pkg/extra.py", "pkg/nope.py"]) == {
        "pkg/extra.py": BASE_EXTRA,
        "pkg/nope.py": None,
    }
    (base_repo / ".gitattributes").write_text("* text eol=crlf\n", encoding="utf-8", newline="\n")
    assert ask_stage._run_base_blobs(base_repo, BASE, ["pkg/extra.py"]) == {
        "pkg/extra.py": blob_sha(b"base content\r\n")
    }
    assert git_spawns == []


def _real_repo(tmp_path, attrs=None):
    """A real git repo whose base commit holds LF files f.txt and g.txt; returns (root, base sha)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    root = tmp_path / "real"
    root.mkdir()

    def git(*a) -> str:
        return git_setup.run(
            ["git", "-C", str(root), *a], check=True, capture_output=True, text=True, creationflags=flags
        ).stdout.strip()

    git("init", "-q")
    if attrs:
        (root / ".gitattributes").write_text(attrs, encoding="utf-8", newline="\n")
        git("add", "--", ".gitattributes")
    for name in ("f.txt", "g.txt"):
        (root / name).write_bytes(b"a\nb\n")
        git("add", "--", name)
    git("-c", "user.email=t@t", "-c", "user.name=t", "-c", "core.autocrlf=false", "commit", "-qm", "base")
    return root, git("rev-parse", "HEAD"), git


CRLF_SHA = blob_sha(b"a\r\nb\r\n")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_plain_config_refire_baseline_spawns_nothing_on_a_real_repo(tmp_path: Path, git_spawns) -> None:
    root, base, _ = _real_repo(tmp_path)
    assert ask_stage._run_base_blobs(root, base, ["f.txt", "g.txt"]) == {
        "f.txt": blob_sha(b"a\nb\n"),
        "g.txt": blob_sha(b"a\nb\n"),
    }
    assert git_spawns == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_eol_crlf_attribute_converts_in_process_on_a_real_repo(tmp_path: Path, git_spawns) -> None:
    root, base, _ = _real_repo(tmp_path, attrs="f.txt text eol=crlf\n")
    assert ask_stage._run_base_blobs(root, base, ["f.txt", "g.txt"]) == {
        "f.txt": CRLF_SHA,
        "g.txt": blob_sha(b"a\nb\n"),
    }
    assert git_spawns == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_repo_autocrlf_true_takes_one_spawn_and_succeeds(tmp_path: Path, git_spawns) -> None:
    root, base, git = _real_repo(tmp_path)
    git("config", "core.autocrlf", "true")
    assert ask_stage._run_base_blobs(root, base, ["f.txt", "g.txt"]) == {"f.txt": CRLF_SHA, "g.txt": CRLF_SHA}
    assert len(git_spawns) == 1


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_global_only_autocrlf_true_takes_the_spawn_path(tmp_path: Path, git_spawns, monkeypatch: pytest.MonkeyPatch) -> None:
    root, base, _ = _real_repo(tmp_path)
    glob = tmp_path / "global-gitconfig"
    glob.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(glob))
    assert ask_stage._run_base_blobs(root, base, ["f.txt"]) == {"f.txt": CRLF_SHA}
    assert len(git_spawns) == 1


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_env_injected_autocrlf_takes_the_spawn_path(tmp_path: Path, git_spawns, monkeypatch: pytest.MonkeyPatch) -> None:
    root, base, _ = _real_repo(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    assert ask_stage._run_base_blobs(root, base, ["f.txt"]) == {"f.txt": CRLF_SHA}
    assert len(git_spawns) == 1


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("autocrlf", ["false", "true"])
def test_filter_and_text_auto_paths_share_one_spawn_and_never_refuse(
    tmp_path: Path, git_spawns, autocrlf: str,
) -> None:
    root, base, git = _real_repo(tmp_path, attrs="f.txt filter=nothing\ng.txt text=auto\n")
    git("config", "core.autocrlf", autocrlf)
    paths = ["f.txt", "g.txt"]
    expected = {
        path: blob_sha(subprocess.run(
            ["git", "cat-file", "--filters", f"{base}:{path}"],
            cwd=root,
            check=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout)
        for path in paths
    }
    assert git_spawns == []
    assert ask_stage._run_base_blobs(root, base, paths) == expected
    assert git_spawns == [["cat-file", "--batch", "--filters"]]


def test_refire_whose_run_base_cannot_be_read_refuses_by_name(tmp_path: Path) -> None:
    rec = _halt(tmp_path, "bad", {}, BASE)
    (rec / "manifest.json").unlink()
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/extra.py",), 0)]
    with pytest.raises(ask_stage.RefireBaselineError):
        ask_stage._stage_write_baseline(tmp_path, rows, rec)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_refire_baseline_is_in_the_fingerprint_domain_under_an_eol_rule(tmp_path: Path) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def git(*a) -> None:
        git_setup.run(
            ["git", "-C", str(tmp_path), "-c", "core.autocrlf=false", *a],
            check=True,
            capture_output=True,
            creationflags=flags,
        )

    git("init", "-q")
    (tmp_path / ".gitattributes").write_text("* text eol=crlf\n", encoding="utf-8", newline="\n")
    (tmp_path / "f.txt").write_text("a\nb\n", encoding="utf-8", newline="\n")
    git("add", "--", ".gitattributes", "f.txt")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        creationflags=flags,
    ).stdout.strip()
    (tmp_path / "f.txt").write_bytes(b"a\r\nb\r\n")  # the checkout-converted bytes of the committed blob
    (tmp_path / "g.txt").write_text("late\n", encoding="utf-8", newline="\n")
    rec = _halt(tmp_path, "eol", {}, base)
    (rec / "manifest.json").unlink()
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("f.txt", "g.txt"), 0)]
    got = ask_stage._stage_write_baseline(tmp_path, rows, rec)
    assert got == {"f.txt": fingerprint(tmp_path, "f.txt"), "g.txt": None}
    assert ask_stage._write_baseline.unwritten(tmp_path, got, ["f.txt", "g.txt"]) == ["f.txt"]


def test_refire_with_a_whitespace_path_refuses_before_spawning_git(tmp_path: Path, base_repo, git_spawns) -> None:
    rec = _halt(tmp_path, "ws", {}, BASE)
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/has space.py",), 0)]
    with pytest.raises(ask_stage.RefireBaselineError):
        ask_stage._stage_write_baseline(tmp_path, rows, rec)
    assert git_spawns == []


def test_refire_with_every_path_recorded_spawns_no_git(tmp_path: Path, base_repo, git_spawns) -> None:
    rec = _halt(tmp_path, "full", {"pkg/a.py": None}, BASE)
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/a.py",), 0)]
    assert ask_stage._stage_write_baseline(tmp_path, rows, rec) == {"pkg/a.py": None}
    assert git_spawns == []


def test_non_refire_record_still_captures_the_live_tree(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("a.py",), 0)]
    rec = ask_stage.record_dir(tmp_path, "r2")
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({"write_baseline": {"a.py": "0" * 40}}), encoding="utf-8")
    assert ask_stage._stage_write_baseline(tmp_path, rows, rec) == {"a.py": fingerprint(tmp_path, "a.py")}
    assert ask_stage._stage_write_baseline(tmp_path, rows) == {"a.py": fingerprint(tmp_path, "a.py")}


def test_stage_of_a_halted_run_keeps_the_prior_baseline(tmp_path: Path, base_repo) -> None:
    _sizing(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("first fire output\n", encoding="utf-8", newline="\n")
    _halt(tmp_path, "r3", {"pkg/a.py": "0" * 40, "pkg/new.py": None}, BASE)
    m = stage(tmp_path, run_id="r3", sizing_rel=SIZING_REL, writes=["pkg/a.py", "pkg/new.py"])
    assert m.write_baseline["pkg/a.py"] == "0" * 40
    assert m.write_baseline["pkg/new.py"] is None


@pytest.mark.parametrize("damaged", ["source", "prior"])
def test_refire_refuses_owned_drift_with_a_damaged_manifest(tmp_path: Path, damaged: str) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index
    from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_kept_review_hunks import (
        HUNKS, KEPT_RUN, _halt_holding, _plan, _record, _stage,
    )

    _plan(tmp_path)
    recorded = _record(tmp_path, KEPT_RUN)
    source = ask_stage.record_dir(tmp_path, KEPT_RUN)
    prior = ask_stage.record_dir(tmp_path, "older-run")
    prior.mkdir(parents=True)
    (prior / "run.json").write_text("{}", encoding="utf-8")
    damaged_record = source if damaged == "source" else prior
    (damaged_record / "manifest.json").write_text('{"rows": null}', encoding="utf-8")
    (source / "run.json").write_text('{"resumed_from": "older-run"}', encoding="utf-8")

    owned = HUNKS[1]
    _halt_holding(tmp_path, "halted-peer", owned)
    halted_withheld_index.add_run(tmp_path, "halted-peer", [owned])
    changed = b"unexplained owned edit\n"
    (tmp_path / owned).write_bytes(changed)

    reply = _stage(tmp_path)

    assert reply["error"].startswith("kept-hunks-drifted:")
    assert f"{owned} (recorded {recorded[owned]})" in reply["error"]
    assert (tmp_path / owned).read_bytes() == changed


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_capture_persists_the_raw_crlf_blob_and_it_matches_head(tmp_path: Path) -> None:
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.tests._kept_fixture import crlf_repo, git

    root, _, _, _ = crlf_repo(tmp_path)
    rel = "docs/fresh.txt"
    (root / rel).write_bytes(b"one\n")
    git(root, "add", rel)
    git(root, "commit", "-q", "-m", "fresh")
    crlf = b"one\r\n"
    (root / rel).write_bytes(crlf)
    head_sha = git(root, "rev-parse", f"HEAD:{rel}")
    assert not (resolve_git_common_dir(root) / "objects" / blob_sha(crlf)[:2] / blob_sha(crlf)[2:]).exists()

    got = ask_stage._write_baseline.capture(root, [rel, "docs/absent.txt"])

    assert got == {rel: blob_sha(crlf), "docs/absent.txt": None}
    assert read_object(resolve_git_common_dir(root), got[rel]) == ("blob", crlf)
    (root / rel).unlink()
    assert kept_work.matches_committed(root, rel, got[rel], head_sha)


def test_capture_survives_an_unwritable_object_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8", newline="\n")

    def deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr("coordinator_core.git.git_objects.write_object", deny)
    assert ask_stage._write_baseline.capture(tmp_path, ["a.py"]) == {"a.py": fingerprint(tmp_path, "a.py")}


def test_run_base_blobs_persist_each_segment_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The git-filtered path stores each converted body: the store holds only the raw (CRLF) blob, so
    the converted blob `BASE_EXTRA` is absent until `_run_base_blobs` persists it."""
    from types import SimpleNamespace

    from coordinator_core.git.git_objects import read_object

    raw = b"base content\r\n"
    pkg_tree = b"100644 extra.py\0" + bytes.fromhex(blob_sha(raw))
    root_tree = b"40000 pkg\0" + bytes.fromhex(_oid(b"tree", pkg_tree))
    commit = b"tree " + _oid(b"tree", root_tree).encode() + b"\n\nbase\n"
    base = _oid(b"commit", commit)
    gitdir = tmp_path / ".git"
    (gitdir / "objects").mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
    for kind, payload in ((b"blob", raw), (b"tree", pkg_tree), (b"tree", root_tree), (b"commit", commit)):
        write_object(gitdir, kind, payload)
    # Probe the loose file, not `read_object`: it caches a miss per (dir, sha).
    loose = gitdir / "objects" / BASE_EXTRA[:2] / BASE_EXTRA[2:]
    assert not loose.exists()

    def fake_run_git(args, cwd=None, input=None, **_) -> SimpleNamespace:
        tok = input.decode("utf-8").splitlines()[1][:-1].encode()
        b = base.encode()
        out = b"%s commit 0\n%s\n%s0 missing\n" % (b, commit, tok)
        out += b"%s blob %d\n%s\n%s1 missing\n" % (b, len(EXTRA_BYTES), EXTRA_BYTES, tok)
        out += b"%s:pkg/gone.py missing\n%s2 missing\n" % (b, tok)
        return SimpleNamespace(returncode=0, stdout_bytes=out)

    monkeypatch.setattr(ask_stage, "_config_forces_git", lambda root: True)
    monkeypatch.setattr("coordinator_core.git.run.run_git", fake_run_git)
    got = ask_stage._run_base_blobs(tmp_path, base, ["pkg/extra.py", "pkg/gone.py"])
    assert got == {"pkg/extra.py": BASE_EXTRA, "pkg/gone.py": None}
    assert read_object(gitdir, BASE_EXTRA) == ("blob", EXTRA_BYTES)


def _refire_with_git_results(tmp_path: Path, base_repo, monkeypatch: pytest.MonkeyPatch, results: list):
    """Drive `_stage_write_baseline` (refire) with `run_git` returning `results` in order; returns (call count, outcome)."""
    from types import SimpleNamespace

    (tmp_path / "pkg").mkdir(exist_ok=True)
    rec = _halt(tmp_path, "inf", {}, BASE)
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/extra.py",), 0)]
    calls: list[int] = []
    queue = list(results)

    def fake(args, cwd=None, input=None, **_):
        calls.append(1)
        kind = queue.pop(0)
        if kind == "good":
            tok = input.decode("utf-8").splitlines()[1][:-1].encode()
            b = BASE.encode()
            out = b"%s commit %d\n%s\n%s0 missing\n" % (b, len(_COMMIT), _COMMIT, tok)
            out += b"%s blob %d\n%s\n%s1 missing\n" % (b, len(EXTRA_BYTES), EXTRA_BYTES, tok)
            return SimpleNamespace(returncode=0, stdout_bytes=out, timed_out=False)
        if kind == "nosentinel":
            return SimpleNamespace(returncode=0, stdout_bytes=b"no sentinel\n", timed_out=False)
        rc, timed_out = kind
        return SimpleNamespace(returncode=rc, stdout_bytes=b"", timed_out=timed_out)

    monkeypatch.setattr(ask_stage, "_config_forces_git", lambda root: True)
    monkeypatch.setattr("coordinator_core.git.run.run_git", fake)
    try:
        return calls, ask_stage._stage_write_baseline(tmp_path, rows, rec)
    except Exception as exc:
        return calls, exc


@pytest.mark.parametrize("transient", [(-1, True), (-1, False), (127, False)])
def test_refire_retries_one_launch_or_timeout_failure_then_succeeds(tmp_path, base_repo, monkeypatch, transient) -> None:
    calls, got = _refire_with_git_results(tmp_path, base_repo, monkeypatch, [transient, "good"])
    assert got == {"pkg/extra.py": BASE_EXTRA}
    assert len(calls) == 2


@pytest.mark.parametrize(
    "failure, cause",
    [((-1, True), "timed out"), ((-1, False), "timed out"), ((127, False), "could not be launched")],
)
def test_refire_two_launch_or_timeout_failures_raise_an_infra_error_not_unreadable(
    tmp_path, base_repo, monkeypatch, failure, cause
) -> None:
    calls, err = _refire_with_git_results(tmp_path, base_repo, monkeypatch, [failure, failure])
    assert isinstance(err, ask_stage.RefireBaselineInfraError)
    assert not isinstance(err, ask_stage.RefireBaselineError)
    assert cause in str(err) and "cannot read paths" not in str(err)
    assert len(calls) == 2


def test_refire_a_real_git_refusal_stays_unreadable_without_retry(tmp_path, base_repo, monkeypatch) -> None:
    calls, err = _refire_with_git_results(tmp_path, base_repo, monkeypatch, [(128, False)])
    assert isinstance(err, ask_stage.RefireBaselineError)
    assert "rc=128" in str(err)
    assert len(calls) == 1


def test_refire_missing_sentinel_is_a_refusal_without_retry(tmp_path, base_repo, monkeypatch) -> None:
    calls, err = _refire_with_git_results(tmp_path, base_repo, monkeypatch, ["nosentinel"])
    assert isinstance(err, ask_stage.RefireBaselineError)
    assert not isinstance(err, ask_stage.RefireBaselineInfraError)
    assert "cannot read paths" in str(err) and "rc=0" in str(err)
    assert len(calls) == 1


def test_adopts_stranded_flag_is_deterministic() -> None:
    f = ask_stage._adopts_stranded
    assert f({"authorization": {"source": "em-inferred", "rationale": "the stranded 9 files"}})
    assert not f({"authorization": {"source": "em-inferred", "rationale": "other"}})
    assert not f({"authorization": {"source": "pm", "rationale": "stranded"}})
    assert not f({"title": "adopt stranded work"})
    assert not f(None)


def test_preimages_freeze_the_pre_mutation_view_for_fresh_paths(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("pre-mutation\n", encoding="utf-8", newline="\n")
    frozen = ask_stage._freeze_write_preimages(tmp_path, None, None, ["a.py", "new.py"])
    # stage-owned mutations after the freeze: a rewrite of a pre-existing path, a creation
    (tmp_path / "a.py").write_text("stage rewrote it\n", encoding="utf-8", newline="\n")
    (tmp_path / "new.py").write_text("stage created it\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("a.py", "new.py"), 0)]
    assert ask_stage._stage_write_baseline(tmp_path, rows, preimages=frozen) == {
        "a.py": blob_sha(b"pre-mutation\n"), "new.py": None,
    }


def test_preimages_never_override_the_refire_run_base(tmp_path: Path, base_repo) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "extra.py").write_text("first fire output\n", encoding="utf-8", newline="\n")
    rec = _halt(tmp_path, "r1", {"pkg/a.py": None}, BASE)
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("pkg/extra.py",), 0)]
    preimages = {"pkg/extra.py": fingerprint(tmp_path, "pkg/extra.py")}  # the post-mutation view
    assert ask_stage._stage_write_baseline(tmp_path, rows, rec, preimages=preimages) == {"pkg/extra.py": BASE_EXTRA}


def test_preimages_never_override_a_taken_over_runs_recorded_baseline(tmp_path: Path) -> None:
    rec = ask_stage.record_dir(tmp_path, "r1")
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({"write_baseline": {"a.py": "0" * 40}}), encoding="utf-8")
    (rec / "takeover.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("live tree\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("a.py",), 0)]
    preimages = {"a.py": fingerprint(tmp_path, "a.py")}
    assert ask_stage._stage_write_baseline(tmp_path, rows, rec, preimages=preimages) == {"a.py": "0" * 40}


def test_stage_freezes_the_preimage_of_a_path_the_stage_itself_creates(tmp_path: Path) -> None:
    """The N1 seam: the stage's own brief write to a declared path must not become that path's
    baseline. The manifest keeps the pre-freeze view (absent -> null) and carries the stage-created
    state separately at work entry, so stage creation alone supplies zero worker credit."""
    _sizing(tmp_path)
    brief = "scratch/warp/r1/briefs/X1.md"
    m = stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=[brief])
    assert m.write_baseline[brief] is None
    assert (tmp_path / brief).is_file()  # the stage owned this creation
    manifest = json.loads((tmp_path / "state" / "warp" / "r1" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["write_baseline"][brief] is None
    assert manifest["write_entry_baseline"][brief] == fingerprint(tmp_path, brief)


def test_stage_without_preimages_keeps_the_live_tree_capture(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8", newline="\n")
    rows = [ManifestRow("C1", "executor", "sonnet", "b.md", ("a.py",), 0)]
    assert ask_stage._stage_write_baseline(tmp_path, rows, preimages=None) == {"a.py": fingerprint(tmp_path, "a.py")}


def test_cold_index_stage_reply_carries_an_index_cold_note_naming_the_rebuild_remedy(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _sizing(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty\n", encoding="utf-8", newline="\n")
    report: dict = {}
    stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py"], family_report=report)
    cold = [w for w in report.get("warnings", ()) if str(w).startswith("index_cold")]
    assert len(cold) == 1 and idx.REBUILD_COMMAND in cold[0]
    assert not (tmp_path / idx.INDEX_DIR / idx.SENTINEL).exists()


def test_warm_index_stage_reply_carries_no_index_cold_note(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _sizing(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("dirty\n", encoding="utf-8", newline="\n")
    idx.atomic_write_bytes(idx._dir(tmp_path) / idx.SENTINEL, b"")
    report: dict = {}
    stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py"], family_report=report)
    assert not [w for w in report.get("warnings", ()) if str(w).startswith("index_cold")]
