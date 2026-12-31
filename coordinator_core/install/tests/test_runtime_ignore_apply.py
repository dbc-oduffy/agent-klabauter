from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import runtime_ignore_apply as mod
from coordinator_core.testing import git_setup
from coordinator_core.install.runtime_ignore_apply import HEADER, apply_runtime_ignore
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_READERS
from coordinator_core.testing.git_template import git_template_session, seed_commit  # noqa: F401
from coordinator_core.workday_start.runtime_ignore_set import ENGINE_RUNTIME_IGNORE_RULES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEMPLATE = "# managed\n.coordinator-local/\nstate/watch.json\nscratch/\n"
WARP = "state/warp/*/prompts/"
RECEIPTS = tuple(rule for rule in ENGINE_RUNTIME_IGNORE_RULES if rule != "state/warp/")
BLOCK = "\n".join(mod._state_warp_block_lines())


def _git(root: Path, *args: str, check: bool = True) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=check, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    return root


@pytest.fixture()
def template(tmp_path: Path) -> Path:
    p = tmp_path / "tmpl"
    p.write_text(TEMPLATE, encoding="utf-8")
    return p


def _tracked(root: Path) -> set[str]:
    return set(_git(root, "ls-files").split())


def _land(root: Path, run: str) -> None:
    """Mark `run` finished (untracked `landed` marker), so it is clearable."""
    _write(root, f"state/warp/{run}/halted.json", '{"status": "landed", "sha": "%s"}\n' % seed_commit(root))


def test_appends_only_missing_and_second_run_is_noop(repo, template):
    _write(repo, ".gitignore", "scratch/\n")
    res = apply_runtime_ignore(repo, template)
    assert res.appended == (".coordinator-local/", "state/watch.json", *RECEIPTS)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert text.count(HEADER) == 1
    assert text.count("scratch/") == 1
    again = apply_runtime_ignore(repo, template)
    assert again.appended == () and again.untracked == ()
    assert (repo / ".gitignore").read_text(encoding="utf-8") == text


def test_creates_gitignore_when_absent(repo, template):
    apply_runtime_ignore(repo, template)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert HEADER in text
    assert "state/watch.json" in text


def test_crlf_preserved(repo, template):
    (repo / ".gitignore").write_bytes(b"build/\r\n")
    apply_runtime_ignore(repo, template)
    raw = (repo / ".gitignore").read_bytes()
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")


def test_untracks_but_keeps_on_disk_and_exempts_memo_outbox(repo, template):
    _write(repo, "state/watch.json")
    _write(repo, ".coordinator-local/dispatch-briefs/a.md")
    _write(repo, ".coordinator-local/memo-outbox/sent/m.md")
    _write(repo, "keep.txt")
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert ".coordinator-local/dispatch-briefs/a.md" in res.untracked
    assert "state/watch.json" in res.untracked
    assert not any("memo-outbox" in p for p in res.untracked)
    tracked = _tracked(repo)
    assert ".coordinator-local/memo-outbox/sent/m.md" in tracked
    assert "keep.txt" in tracked
    assert "state/watch.json" not in tracked
    assert (repo / "state/watch.json").exists()
    assert (repo / ".coordinator-local/dispatch-briefs/a.md").exists()


UNREAL_TEMPLATE = TEMPLATE + "Intermediate/\n"


def test_non_unreal_repo_gets_no_unreal_rule_and_gitignore_unchanged(repo, tmp_path):
    tmpl = tmp_path / "tmpl-unreal"
    tmpl.write_text(UNREAL_TEMPLATE, encoding="utf-8")
    original = ".coordinator-local/\nstate/watch.json\nscratch/\n" + "\n".join(RECEIPTS) + "\n" + BLOCK + "\n"
    (repo / ".gitignore").write_bytes(original.encode())
    res = apply_runtime_ignore(repo, tmpl)
    assert res.appended == ()
    assert (repo / ".gitignore").read_bytes() == original.encode()


def test_non_unreal_repo_still_gets_other_rules(repo, tmp_path):
    tmpl = tmp_path / "tmpl-unreal"
    tmpl.write_text(UNREAL_TEMPLATE, encoding="utf-8")
    apply_runtime_ignore(repo, tmpl)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert "state/watch.json" in text
    assert "Intermediate/" not in text


def test_unreal_repo_still_gets_intermediate(repo, tmp_path):
    tmpl = tmp_path / "tmpl-unreal"
    tmpl.write_text(UNREAL_TEMPLATE, encoding="utf-8")
    _write(repo, "Game.uproject", "{}\n")
    res = apply_runtime_ignore(repo, tmpl)
    assert "Intermediate/" in res.appended
    assert "Intermediate/" in (repo / ".gitignore").read_text(encoding="utf-8")


def test_template_none_still_applies_engine_rule(repo, monkeypatch):
    monkeypatch.setattr(mod, "resolve_template_path", lambda: None)
    _write(repo, "state/warp/run1/prompts/a.md")
    _git(repo, "add", "-f", "-A")
    _land(repo, "run1")
    res = apply_runtime_ignore(repo)
    assert res.skipped == "template not found"
    assert res.appended == RECEIPTS
    assert res.untracked == ("state/warp/run1/prompts/a.md",)
    assert _git(repo, "check-ignore", "state/warp/run1/prompts/a.md").strip() == "state/warp/run1/prompts/a.md"


def test_warp_prompts_ignored_and_untracked_keeping_other_state(repo, template):
    _write(repo, "state/warp/run1/prompts/reword.md")
    _write(repo, "state/warp/run1/prompts/sub/b.md")
    _write(repo, "state/plans/p.md")
    _git(repo, "add", "-f", "-A")
    _land(repo, "run1")
    res = apply_runtime_ignore(repo, template)
    assert WARP not in res.appended
    assert set(res.untracked) == {
        "state/warp/run1/prompts/reword.md",
        "state/warp/run1/prompts/sub/b.md",
    }
    assert "state/plans/p.md" in _tracked(repo)
    assert (repo / "state/warp/run1/prompts/reword.md").exists()
    assert apply_runtime_ignore(repo, template).appended == ()


def test_warp_rule_not_duplicated_when_template_carries_it(repo, tmp_path):
    tmpl = tmp_path / "tmpl-warp"
    tmpl.write_text(TEMPLATE + WARP + "\n", encoding="utf-8")
    res = apply_runtime_ignore(repo, tmpl)
    assert WARP not in res.appended
    assert (repo / ".gitignore").read_text(encoding="utf-8").count(WARP) == 0


RECEIPT_PATHS = (
    "state/test-runs/r1/receipt.json",
    "state/warp/clean-clone-proofs/p1.json",
    "state/queue-grind/q1/evidence/e.md",
)


def test_receipt_rules_appended_and_ignore_each_receipt(repo, template):
    res = apply_runtime_ignore(repo, template)
    for rule in RECEIPTS:
        assert rule in res.appended
    for rel in RECEIPT_PATHS:
        assert _git(repo, "check-ignore", rel).strip() == rel


def test_test_run_receipts_untracked_but_committed_run_records_stay(repo, template):
    for rel in (*RECEIPT_PATHS, "state/queue-grind/q1/summary.md"):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert set(res.untracked) == {"state/test-runs/r1/receipt.json", "state/warp/clean-clone-proofs/p1.json"}
    assert _tracked(repo) == {
        "state/queue-grind/q1/evidence/e.md",
        "state/queue-grind/q1/summary.md",
    }


def test_warp_run_state_ignored_but_committed_records_and_other_state_kept(repo, template):
    for rel in ("state/warp/run1/halted.json", "state/warp/run1/receipt.json", "state/plans/p.md"):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert res.untracked == ("state/warp/run1/receipt.json",)
    assert _tracked(repo) == {"state/warp/run1/halted.json", "state/plans/p.md"}
    assert _git(repo, "check-ignore", "state/warp/run2/receipt.json").strip() == "state/warp/run2/receipt.json"
    assert _git(repo, "check-ignore", "state/warp/run2/halted.json", check=False) == ""


def test_receipt_rule_not_duplicated_when_template_carries_it(repo, tmp_path):
    tmpl = tmp_path / "tmpl-receipts"
    tmpl.write_text(TEMPLATE + "state/test-runs/\n", encoding="utf-8")
    apply_runtime_ignore(repo, tmpl)
    assert (repo / ".gitignore").read_text(encoding="utf-8").count("state/test-runs/") == 1


def _precover(repo: Path) -> None:
    """A .gitignore covering every rule, so the one batched check-ignore does not run."""
    _write(repo, ".gitignore", TEMPLATE + "\n".join(RECEIPTS) + "\n" + BLOCK + "\n")


def _count_spawns(monkeypatch) -> list:
    from coordinator_core.workday_start import runtime_ignore_set as ris

    calls: list = []
    real_git, real_popen = ris.run_git, subprocess.Popen
    monkeypatch.setattr(ris, "run_git", lambda *a, **k: (calls.append(("git", a)), real_git(*a, **k))[1])

    def popen(*a, **k):
        calls.append(("popen", a))
        return real_popen(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return calls


def test_untrack_spawns_no_process(repo, template, monkeypatch):
    _precover(repo)
    _write(repo, "state/watch.json")
    _write(repo, "scratch/a.txt")
    _git(repo, "add", "-f", "-A")
    calls = _count_spawns(monkeypatch)
    res = apply_runtime_ignore(repo, template)
    assert set(res.untracked) == {"state/watch.json", "scratch/a.txt"}
    assert calls == []
    assert not (repo / ".git/index.lock").exists()


def test_no_spawn_when_nothing_tracked(repo, template, monkeypatch):
    _precover(repo)
    calls = _count_spawns(monkeypatch)
    apply_runtime_ignore(repo, template)
    assert calls == []


def test_index_write_error_raises_runtime_error_with_its_text(repo, template, monkeypatch):
    _write(repo, "state/watch.json")
    _git(repo, "add", "-f", "-A")

    def boom(*a, **k):
        raise mod.index_write.IndexWriteError("boom")

    monkeypatch.setattr(mod.index_write, "splice_index", boom)
    with pytest.raises(RuntimeError, match="boom"):
        apply_runtime_ignore(repo, template)


def _setup_module():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "scripts" / "setup.py"
    spec = importlib.util.spec_from_file_location("_setup_under_runtime_ignore_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_setup_apply_runtime_gitignore_keeps_run_records_and_untracks_scratch(repo, template, monkeypatch):
    setup_mod = _setup_module()
    monkeypatch.setattr(setup_mod, "resolve_repo_identity", lambda root: setup_mod.IDENTITY_AUTHORING)
    monkeypatch.setattr(mod, "resolve_template_path", lambda: template)
    records = ("state/warp/r1/run.json", "state/queue-grind/q1/evidence/e.md")
    gone = ("state/watch.json", "state/warp/r1/prompts/p.md")
    for rel in (*records, *gone):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    _land(repo, "r1")
    setup_mod.apply_runtime_gitignore(repo, None)
    tracked = _tracked(repo)
    assert set(records) <= tracked
    assert not tracked & set(gone)
    assert not (repo / ".git/index.lock").exists()
    assert not (repo / ".git/index.lock.owner").exists()


def _lock_residue(repo: Path) -> list[str]:
    return sorted(p.name for p in (repo / ".git").glob("index.lock*"))


def test_keyboard_interrupt_in_splice_build_leaves_index_and_no_lock(repo, template, monkeypatch):
    _write(repo, "state/watch.json")
    _git(repo, "add", "-f", "-A")
    before = (repo / ".git/index").read_bytes()

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.index_write, "_splice_locked", interrupt)
    with pytest.raises(KeyboardInterrupt):
        apply_runtime_ignore(repo, template)
    assert (repo / ".git/index").read_bytes() == before
    assert _lock_residue(repo) == []


def test_dead_writer_lock_is_reclaimed_by_the_next_apply(repo, template):
    import os
    import sys

    _write(repo, "state/watch.json")
    _git(repo, "add", "-f", "-A")
    root = Path(__file__).resolve().parents[3]
    code = (
        "import os, sys\n"
        "from coordinator_core.git import index_write\n"
        "held = index_write.prepare_splice(sys.argv[1], {'state/watch.json': index_write.ABSENT})\n"
        "os._exit(1)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(repo)], cwd=root, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(root), "COORDINATOR_SETTINGS_HOME": str(repo.parent / "settings")},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert (done.returncode, done.stderr) == (1, "")
    assert (repo / ".git/index.lock").exists()
    res = apply_runtime_ignore(repo, template)
    assert "state/watch.json" in res.untracked
    assert "state/watch.json" not in _tracked(repo)
    assert _lock_residue(repo) == []


def _ignored(repo: Path, rel: str) -> bool:
    return _git(repo, "check-ignore", rel, check=False).strip() == rel


def test_state_warp_block_installed_with_records_reincluded_and_scratch_ignored(repo, template):
    _write(repo, "state/warp/r1/run.json")
    _write(repo, "state/warp/r1/prompts/x.md")
    _git(repo, "add", "-f", "-A")
    _land(repo, "r1")
    res = apply_runtime_ignore(repo, template)
    assert res.state_warp_block == "appended"
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert text.count(mod.STATE_WARP_BLOCK_BEGIN) == 1
    for name in CROSS_BOX_RECORD_READERS:
        assert not _ignored(repo, f"state/warp/r9/{name}"), name
    for rel in ("state/warp/r9/withheld-own-delta.json", "state/warp/r9/landed.json",
                "state/warp/r9/halted.json.pre-ruling", "state/warp/r9/prompts/p.md", "state/warp/r9/stage.log", "state/warp/r9/sub/deep/f.txt",
                "state/warp/stray.txt"):
        assert _ignored(repo, rel), rel
    tracked = _tracked(repo)
    assert "state/warp/r1/run.json" in tracked
    assert "state/warp/r1/prompts/x.md" not in tracked


def test_state_warp_block_resyncs_in_place_and_replaces_bare_rule(repo, template):
    stale = f"{mod.STATE_WARP_BLOCK_BEGIN}\nstate/warp/*\n{mod.STATE_WARP_BLOCK_END}\nbuild/\nstate/warp/\n"
    _write(repo, ".gitignore", "a/\nstate/warp/\n" + stale)
    res = apply_runtime_ignore(repo, template)
    assert res.state_warp_block == "synced"
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert text.count(mod.STATE_WARP_BLOCK_BEGIN) == 1
    assert "state/warp/\n" not in text.replace("state/warp/*/\n", "")
    assert "!state/warp/*/run.json" in text
    assert "a/\n" in text and "build/\n" in text
    again = apply_runtime_ignore(repo, template)
    assert again.state_warp_block == ""
    assert (repo / ".gitignore").read_text(encoding="utf-8") == text


def test_state_warp_block_applies_without_a_template(repo, monkeypatch):
    monkeypatch.setattr(mod, "resolve_template_path", lambda: None)
    res = apply_runtime_ignore(repo)
    assert res.skipped == "template not found"
    assert res.state_warp_block == "appended"
    assert not _ignored(repo, "state/warp/r1/run.json")


def test_untrack_backoff_stays_under_the_500ms_bar():
    assert sum(mod.UNTRACK_BACKOFF_S) < 0.5


def test_foreign_held_lock_is_left_and_apply_raises(repo, template, monkeypatch):
    _write(repo, "state/watch.json")
    _git(repo, "add", "-f", "-A")
    monkeypatch.setattr(mod, "UNTRACK_BACKOFF_S", (0.0, 0.0))
    lock = repo / ".git/index.lock"
    with open(lock, "wb") as held:
        held.write(b"foreign")
        held.flush()
        with pytest.raises(RuntimeError, match="index untrack failed"):
            apply_runtime_ignore(repo, template)
        assert lock.read_bytes() == b"foreign"
    assert "state/watch.json" in _tracked(repo)


def test_open_and_holding_run_folders_stay_tracked_while_a_landed_run_is_untracked(repo, template):
    open_run = ("state/warp/open/prompts/p.md", "state/warp/open/withheld-blobs/b")
    holding = ("state/warp/holding/prompts/p.md", "state/warp/holding/withheld-blobs/unindexed")
    done = ("state/warp/done/prompts/p.md",)
    other = ("state/warp/open/receipt.json",)
    for rel in (*open_run, *holding, *done, *other):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    _land(repo, "holding")
    _land(repo, "done")
    res = apply_runtime_ignore(repo, template)
    assert res.held == tuple(sorted((*open_run, *holding)))
    assert set(res.untracked) == {*done, *other}
    assert set(open_run) | set(holding) <= _tracked(repo)
    assert not _tracked(repo) & {*done, *other}


def test_predicate_failure_holds_every_run_folder(repo, template, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_clearable

    def boom(*a, **k):
        raise OSError("boom")

    _write(repo, "state/warp/done/prompts/p.md")
    _write(repo, "state/watch.json")
    _git(repo, "add", "-f", "-A")
    _land(repo, "done")
    monkeypatch.setattr(run_clearable, "clearable_runs", boom)
    res = apply_runtime_ignore(repo, template)
    assert res.held == ("state/warp/done/prompts/p.md",)
    assert res.untracked == ("state/watch.json",)
    assert "state/warp/done/prompts/p.md" in _tracked(repo)


def test_tracked_state_warp_scratch_is_untracked_and_kept_records_and_top_level_files_stay(repo, template):
    scratch = ("state/warp/r1/stage-receipt.json", "state/warp/r1/sub/deep/f.txt", "state/warp/r2/usage.json")
    kept = ("state/warp/r1/run.json", "state/warp/r1/halted.json", "state/warp/r2/run-outcome.json",
            "state/warp/fold-bar-bypass-ledger.jsonl")
    for rel in (*scratch, *kept):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert set(res.untracked) == set(scratch)
    assert _tracked(repo) == set(kept)
    assert all((repo / rel).exists() for rel in scratch)
    assert apply_runtime_ignore(repo, template).untracked == ()


def test_state_warp_block_reincludes_exactly_the_kept_list():
    prefix = "!state/warp/*/"
    names = [r[len(prefix):] for r in mod.STATE_WARP_BLOCK_RULES if r.startswith(prefix) and r != prefix]
    assert sorted(names) == sorted(CROSS_BOX_RECORD_READERS)


def test_tracked_withheld_own_delta_is_never_untracked_but_only_at_run_dir_top(repo, template):
    exempt = "state/warp/r1/withheld-own-delta.json"
    gone = ("state/warp/r1/sub/withheld-own-delta.json", "state/warp/r1/landed.json")
    for rel in (exempt, *gone):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert set(res.untracked) == set(gone)
    assert exempt in _tracked(repo)
