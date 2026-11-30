from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import runtime_ignore_apply as mod
from coordinator_core.install.runtime_ignore_apply import HEADER, apply_runtime_ignore
from coordinator_core.workday_start.runtime_ignore_set import ENGINE_RUNTIME_IGNORE_RULES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEMPLATE = "# managed\n.coordinator-local/\nstate/watch.json\nscratch/\n"
WARP = "state/warp/*/prompts/"
RECEIPTS = ENGINE_RUNTIME_IGNORE_RULES


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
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


def test_appends_only_missing_and_second_run_is_noop(repo, template):
    _write(repo, ".gitignore", "scratch/\n")
    res = apply_runtime_ignore(repo, template)
    assert res.appended == (".coordinator-local/", "state/watch.json", WARP, *RECEIPTS)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert text.count(HEADER) == 1
    assert text.count("scratch/") == 1
    again = apply_runtime_ignore(repo, template)
    assert again.appended == () and again.untracked == ()
    assert (repo / ".gitignore").read_text(encoding="utf-8") == text


def test_creates_gitignore_when_absent(repo, template):
    apply_runtime_ignore(repo, template)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert text.startswith(HEADER)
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
    original = f".coordinator-local/\nstate/watch.json\nscratch/\n{WARP}\n" + "\n".join(RECEIPTS) + "\n"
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


@pytest.mark.parametrize("name", ["Game.uproject", "Plug.uplugin"])
def test_unreal_repo_still_gets_intermediate(repo, tmp_path, name):
    tmpl = tmp_path / "tmpl-unreal"
    tmpl.write_text(UNREAL_TEMPLATE, encoding="utf-8")
    _write(repo, name, "{}\n")
    res = apply_runtime_ignore(repo, tmpl)
    assert "Intermediate/" in res.appended
    assert "Intermediate/" in (repo / ".gitignore").read_text(encoding="utf-8")


def test_template_none_still_applies_engine_rule(repo, monkeypatch):
    monkeypatch.setattr(mod, "resolve_template_path", lambda: None)
    _write(repo, "state/warp/run1/prompts/a.md")
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo)
    assert res.skipped == "template not found"
    assert res.appended == (WARP, *RECEIPTS)
    assert res.untracked == ("state/warp/run1/prompts/a.md",)
    assert WARP in (repo / ".gitignore").read_text(encoding="utf-8")


def test_warp_prompts_ignored_and_untracked_keeping_other_state(repo, template):
    _write(repo, "state/warp/run1/prompts/reword.md")
    _write(repo, "state/warp/run1/prompts/sub/b.md")
    _write(repo, "state/plans/p.md")
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert WARP in res.appended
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
    apply_runtime_ignore(repo, tmpl)
    assert (repo / ".gitignore").read_text(encoding="utf-8").count(WARP) == 1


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
    assert set(res.untracked) == {"state/test-runs/r1/receipt.json"}
    assert _tracked(repo) == {
        "state/warp/clean-clone-proofs/p1.json",
        "state/queue-grind/q1/evidence/e.md",
        "state/queue-grind/q1/summary.md",
    }


def test_warp_run_state_ignored_but_committed_records_and_other_state_kept(repo, template):
    for rel in ("state/warp/run1/halted.json", "state/warp/run1/receipt.json", "state/plans/p.md"):
        _write(repo, rel)
    _git(repo, "add", "-f", "-A")
    res = apply_runtime_ignore(repo, template)
    assert res.untracked == ()
    assert _tracked(repo) == {"state/warp/run1/halted.json", "state/warp/run1/receipt.json", "state/plans/p.md"}
    assert _git(repo, "check-ignore", "state/warp/run2/halted.json").strip() == "state/warp/run2/halted.json"


def test_receipt_rule_not_duplicated_when_template_carries_it(repo, tmp_path):
    tmpl = tmp_path / "tmpl-receipts"
    tmpl.write_text(TEMPLATE + "state/test-runs/\n", encoding="utf-8")
    apply_runtime_ignore(repo, tmpl)
    assert (repo / ".gitignore").read_text(encoding="utf-8").count("state/test-runs/") == 1


def _precover(repo: Path) -> None:
    """A .gitignore covering every rule, so the one batched check-ignore does not run."""
    _write(repo, ".gitignore", TEMPLATE + WARP + "\n" + "\n".join(RECEIPTS) + "\n")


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
        env={**os.environ, "PYTHONPATH": str(root)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert (done.returncode, done.stderr) == (1, "")
    assert (repo / ".git/index.lock").exists()
    res = apply_runtime_ignore(repo, template)
    assert "state/watch.json" in res.untracked
    assert "state/watch.json" not in _tracked(repo)
    assert _lock_residue(repo) == []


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
