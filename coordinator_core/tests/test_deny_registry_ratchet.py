"""Ratchet: nothing denies recoverable work unless deny_registry names its irreversible class."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from coordinator_core import deny_registry as dr
from coordinator_core.git import repo_root
from coordinator_core import machine_profile as mp

ROOT = Path(dr.__file__).resolve().parent
# Discovery covers only modules declaring CLASS = "hard-deny"; a deny emitted elsewhere is
# held by the apply_guard_level clamp tests below, not by this scan.
_CLASS_HARD_DENY = re.compile(r'^CLASS\s*=\s*["\']hard-deny["\']', re.M)


@pytest.fixture(autouse=True)
def _empty_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    d = tmp_path / "reg"
    d.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(d))
    for key in list(os.environ):
        if key.startswith("MACHINE_LOCAL_COORDINATOR_"):
            monkeypatch.delenv(key)
    mp.reset_cache()
    yield
    mp.reset_cache()


def _denies(out):
    """True when the guard-level output still carries a hard deny (a nudge line is not one)."""
    if not out:
        return False
    spec = out.get("hookSpecificOutput", {})
    return spec.get("permissionDecision") == "deny" or out.get("decision") == "block"


def _deny(event: str = "PreToolUse") -> dict[str, dict[str, str]]:
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "permissionDecision": "deny",
            "permissionDecisionReason": "BLOCKED: x",
        }
    }


def _kebab_names_in_tree() -> set[str]:
    names = {p.stem.replace("_", "-") for p in (ROOT / "write_guards").glob("*.py")}
    names |= {p.stem.replace("_", "-") for p in (ROOT / "hooks").rglob("*.py")}
    names |= {"branch-creation"}  # host_hooks/branch_creation.py: the Codex-host shim deny
    from coordinator_core.bash_guards.roster import guard_roster

    names |= {e.id for e in guard_roster()}
    names |= set(dr.RUST_ONLY_GUARDS)
    return names


def _not_held_by_rust(guards: dict[str, str]) -> list[str]:
    repo = ROOT.parent
    return sorted(
        name
        for name, source in guards.items()
        if not (repo / source).is_file() or f'"{name}"' not in (repo / source).read_text(encoding="utf-8")
    )


def test_every_rust_only_guard_is_registered_and_held_by_its_rust_source() -> None:
    from coordinator_core.bash_guards.roster import guard_roster

    names = set(dr.RUST_ONLY_GUARDS)
    assert names <= set(dr.GUARD_DENY_CLASS) | set(dr.SUBAGENT_DENY_CLASS)
    assert not names & {e.id for e in guard_roster()}, "a guard with a Python body is not Rust only"
    assert all(source.endswith(".rs") for source in dr.RUST_ONLY_GUARDS.values())
    assert _not_held_by_rust(dr.RUST_ONLY_GUARDS) == []


def test_a_rust_only_name_the_source_does_not_hold_is_red() -> None:
    source = next(iter(dr.RUST_ONLY_GUARDS.values()))
    assert _not_held_by_rust({"block-injected-new-deny": source}) == ["block-injected-new-deny"]
    assert _not_held_by_rust({"block-perforce-submit": "crates/nope.rs"}) == ["block-perforce-submit"]


def test_a_registered_guard_in_no_roster_and_not_rust_only_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(dr.GUARD_DENY_CLASS, "block-injected-new-deny", dr.BOX_DEGRADING)
    with pytest.raises(AssertionError, match="block-injected-new-deny"):
        test_every_registered_guard_names_a_real_guard()


def test_registry_is_internally_consistent() -> None:
    assert dr.registry_problems() == []


def test_every_registered_guard_names_a_real_guard() -> None:
    known = _kebab_names_in_tree()
    unknown = sorted(n for n in (*dr.GUARD_DENY_CLASS, *dr.SUBAGENT_DENY_CLASS) if n not in known)
    assert not unknown, f"registry names no guard: {unknown}"


def test_floor_views_derive_from_the_registry() -> None:
    assert mp.FLOOR_GUARDS == frozenset(dr.GUARD_DENY_CLASS)
    assert mp.SUBAGENT_FLOOR_GUARDS == frozenset(dr.SUBAGENT_DENY_CLASS)


def test_registered_guard_keeps_its_deny_at_every_level_and_unregistered_never_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = sorted(dr.GUARD_DENY_CLASS)
    unregistered = sorted(n for n in _kebab_names_in_tree() if n not in dr.GUARD_DENY_CLASS)
    assert registered and unregistered
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        mp.reset_cache()
        for name in registered:
            deny = _deny()
            if name in mp.DOCTRINE_LEVEL_GUARDS:
                assert mp.apply_guard_level(name, deny, subagent=True) is deny, (name, level)
                assert not _denies(mp.apply_guard_level(name, _deny())), (name, level)
            else:
                assert mp.apply_guard_level(name, deny) is deny, (name, level)
        for name in unregistered:
            assert not _denies(mp.apply_guard_level(name, _deny())), (name, level)
            assert not _denies(mp.apply_guard_level(name, _deny("Stop"))), (name, level)


def test_every_hard_deny_class_module_is_registered_or_clamped() -> None:
    declared = []
    for sub in ("bash_guards", "write_guards", "hooks"):
        for path in sorted((ROOT / sub).rglob("*.py")):
            if "tests" in path.parts:
                continue
            if _CLASS_HARD_DENY.search(path.read_text(encoding="utf-8")):
                declared.append(path.stem.replace("_", "-"))
    assert declared
    for name in declared:
        if name in dr.GUARD_DENY_CLASS or name in dr.SUBAGENT_DENY_CLASS:
            continue
        assert mp.resolved_level(name) == "log", name
        assert not _denies(mp.apply_guard_level(name, _deny())), name


def test_every_op_refusal_is_classed_or_pending_a_named_fix() -> None:
    sites = dr.op_refusal_sites(ROOT / "ops")
    assert len({s.rsplit(":", 1)[0] for s in sites}) >= 20
    assert dr.registry_problems(refusal_sites=sites) == []


def test_every_registered_op_refusal_still_exists() -> None:
    sites = dr.op_refusal_sites(ROOT / "ops")
    stale = sorted(k for k in dr.OP_REFUSAL_CLASS if k not in sites)
    assert not stale, f"registry entries with no raise site: {stale}"


@pytest.mark.parametrize("ancestor", ["regular", "tests"])
def test_injected_unregistered_op_refusal_turns_the_ratchet_red(
    tmp_path: Path, ancestor: str
) -> None:
    ops = tmp_path / ancestor / "ops"
    source = "def f():\n    raise NewThingRefused('x')\n"
    for relative in ("newop.py", "nested/tests/hidden.py", "test_hidden.py", "conftest.py"):
        path = ops / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    site = "coordinator_core.ops.newop:NewThingRefused"
    sites = dr.op_refusal_sites(ops)
    assert sites == {site: 1}
    assert dr.registry_problems(refusal_sites=sites) == [
        (site, "op refusal is neither classed nor pending a named fix")
    ]


def test_injected_test_file_refusal_is_not_a_site(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    (ops / "tests").mkdir(parents=True)
    (ops / "tests" / "t.py").write_text("raise FooRefused()\n", encoding="utf-8")
    (ops / "test_x.py").write_text("raise FooRefused()\n", encoding="utf-8")
    assert dr.op_refusal_sites(ops) == {}


def test_a_class_outside_the_closed_list_is_red() -> None:
    bad_guard = {"block-new-thing": "convenience"}
    assert [p[0] for p in dr.registry_problems(guard_classes=bad_guard)] == ["block-new-thing"]
    bad_op = {"m:XRefused": "convenience", "m:YRefused": {"pending_fix": ""}, "m:ZRefused": {"owner": "C1"}}
    assert sorted(p[0] for p in dr.registry_problems(op_classes=bad_op)) == [
        "m:XRefused",
        "m:YRefused",
        "m:ZRefused",
    ]


def test_lost_definition_landing_refusal_is_head_integrity_and_a_stray_class_is_red() -> None:
    assert dr.LANDING_REFUSAL_CLASS["lost-definition"] == dr.HEAD_INTEGRITY
    assert dr.HEAD_INTEGRITY in dr.IRREVERSIBLE_CLASSES
    assert dr.registry_problems(landing_classes={"lost-definition": dr.HEAD_INTEGRITY}) == []
    assert [p[0] for p in dr.registry_problems(landing_classes={"x-reason": "convenience"})] == ["x-reason"]
    assert [p[0] for p in dr.registry_problems(landing_classes={"x-reason": dr.DISRUPTIVE})] == ["x-reason"]


def test_every_landing_refusal_kind_is_classed() -> None:
    from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import LANDING_REFUSAL_KINDS

    assert LANDING_REFUSAL_KINDS <= set(dr.LANDING_REFUSAL_CLASS)


def test_disruptive_is_a_guard_class_and_not_an_op_class() -> None:
    assert dr.DISRUPTIVE in dr.GUARD_CLASSES
    assert dr.DISRUPTIVE not in dr.IRREVERSIBLE_CLASSES
    assert dr.registry_problems(op_classes={"m:XRefused": dr.DISRUPTIVE})


def test_post_fire_and_foreign_write_guards_are_not_registered() -> None:
    gone = {
        "block-topic-branch",
        "block-approval-sentinel-creation",
        "block-unreal-engine-resave",
        "block-consumed-handoff-edit",
    }
    assert not gone & (set(dr.GUARD_DENY_CLASS) | set(dr.SUBAGENT_DENY_CLASS))
    assert not gone & (mp.FLOOR_GUARDS | mp.SUBAGENT_FLOOR_GUARDS)


def test_cross_repo_is_a_guard_only_class_and_the_foreign_repo_bumps_are_registered() -> None:
    assert dr.CROSS_REPO in dr.GUARD_CLASSES
    assert dr.CROSS_REPO not in dr.IRREVERSIBLE_CLASSES
    assert dr.registry_problems(op_classes={"m:XRefused": dr.CROSS_REPO})
    for guard in ("bump-foreign-repo-write", "bump-out-of-repo-tool-write"):
        assert dr.guard_deny_class(guard) == "cross-repo"
        assert guard not in dr.ADVISORY_BY_RULING
        assert guard in mp.FLOOR_GUARDS
    assert "bump-outside-repo-write" in dr.ADVISORY_BY_RULING
    assert dr.guard_deny_class("bump-outside-repo-write") is None


def test_restricted_source_is_a_guard_only_class_held_by_the_engine_corpus_guard() -> None:
    assert dr.RESTRICTED_SOURCE in dr.GUARD_CLASSES
    assert dr.RESTRICTED_SOURCE not in dr.IRREVERSIBLE_CLASSES
    assert dr.registry_problems(op_classes={"m:XRefused": dr.RESTRICTED_SOURCE})
    assert dr.guard_deny_class("guard-engine-corpus-only") == dr.RESTRICTED_SOURCE
    assert "guard-engine-corpus-only" not in dr.ADVISORY_BY_RULING


@pytest.mark.parametrize("guard", ["nudge-em-code-dispatch", "block-em-post-fire-product-write"])
def test_em_hand_product_write_guards_are_advisory_by_ruling_and_no_deny_class(guard: str) -> None:
    assert guard in dr.ADVISORY_BY_RULING
    assert guard not in dr.GUARD_DENY_CLASS
    assert dr.guard_deny_class(guard) is None
    assert guard not in dr.PM_RULED_EXCEPTIONS
    assert mp.resolved_level(guard) == "log"
    assert mp.resolved_level(guard, subagent=True) == "log"


def test_blanket_git_add_denies_at_every_level_and_names_the_commit_op(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.bash_guards import _dc_git_probe, _dc_git_shared
    from coordinator_core.bash_guards import dispatch_checks as guard
    from coordinator_core.guard_messages.testing import envelope_of

    assert dr.GUARD_DENY_CLASS["blanket-git-add"] == dr.DISRUPTIVE
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(_dc_git_shared, "_is_hazard_repo", lambda r: True)

    def fake_git(args, cwd=None, timeout: float = 2.0, extra_env=None):
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            return 0, str(root) + "\n"
        if args[:2] == ["add", "--dry-run"]:
            return 0, "add 'src/peer.py'\n"
        raise AssertionError(args)

    monkeypatch.setattr(_dc_git_probe, "_run_git", fake_git)
    monkeypatch.setattr(repo_root, "show_toplevel", lambda cwd=None: str(root))
    result = guard.check_blanket_git_add("git add -A", session_id="s1", hook_payload={})
    assert result is not None
    env = envelope_of(result)
    assert "ceremony.commit_v2" in env["hookSpecificOutput"]["permissionDecisionReason"]
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        mp.reset_cache()
        assert mp.apply_guard_level("blanket-git-add", env) is env, level


def test_subagent_destructive_action_denies_a_subagent_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard
    from coordinator_core.guard_messages.testing import envelope_of

    assert dr.SUBAGENT_DENY_CLASS["block-subagent-destructive-action"] == dr.BOX_DEGRADING
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git reset --hard HEAD~3"},
        "session_id": "s1",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    env = envelope_of(guard.check(payload))
    assert env is not None
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        mp.reset_cache()
        assert mp.apply_guard_level("block-subagent-destructive-action", env, subagent=True) is env, level
        assert _denies(mp.apply_guard_level("block-subagent-destructive-action", env)), level


def test_clone_shaped_cruft_is_box_degrading_and_denies_a_subagent_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.bash_guards import block_clone_shaped_cruft as guard
    from coordinator_core.guard_messages.testing import envelope_of

    assert dr.SUBAGENT_DENY_CLASS["block-clone-shaped-cruft"] == dr.BOX_DEGRADING
    assert "block-clone-shaped-cruft" not in dr.GUARD_DENY_CLASS
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": f"cp -r {tmp_path / 'repo'} {tmp_path / 'copy'}"},
        "session_id": "s1",
        "cwd": str(tmp_path),
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    env = envelope_of(guard.check(payload))
    assert _denies(env)
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        mp.reset_cache()
        assert mp.apply_guard_level("block-clone-shaped-cruft", env, subagent=True) is env, level
        assert _denies(mp.apply_guard_level("block-clone-shaped-cruft", env)) is False, level
    em = {k: v for k, v in payload.items() if k not in ("agent_id", "agent_type")}
    assert not _denies(envelope_of(guard.check(em)))


@pytest.mark.parametrize(
    "command",
    [
        "git frobnicate",
        "export GIT_INDEX_FILE=scratch/idx-abc987 && git read-tree HEAD && git write-tree",
        "git update-ref refs/heads/x new old",
    ],
)
def test_subagent_destructive_action_never_denies_local_recoverable_git(command) -> None:
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard
    from coordinator_core.guard_messages.testing import envelope_of

    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "s1",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    assert not _denies(envelope_of(guard.check(payload)))


def test_subagent_destructive_action_still_denies_unguarded_ref_move() -> None:
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard
    from coordinator_core.guard_messages.testing import envelope_of

    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git update-ref refs/heads/x new"},
        "session_id": "s1",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    assert _denies(envelope_of(guard.check(payload)))


def test_drive_root_new_dir_guards_are_box_degrading_denies() -> None:
    for name in ("block-drive-root-new-dir-write", "block-drive-root-new-dir-bash-write"):
        assert dr.GUARD_DENY_CLASS[name] == dr.BOX_DEGRADING
        assert name not in dr.ADVISORY_BY_RULING


def test_malformed_request_is_op_only() -> None:
    assert dr.MALFORMED_REQUEST not in dr.GUARD_CLASSES
    assert [p[0] for p in dr.registry_problems(guard_classes={"g": dr.MALFORMED_REQUEST})] == ["g"]


def test_injected_unregistered_deny_is_clamped_to_a_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(dr.GUARD_DENY_CLASS, "block-injected-new-deny", dr.BOX_DEGRADING)
    assert "block-injected-new-deny" not in mp.FLOOR_GUARDS
    assert not _denies(mp.apply_guard_level("block-injected-new-deny", _deny()))
    assert not _denies(mp.apply_guard_level("block-injected-new-deny", _deny(), session_id="s"))


def test_unregistered_deny_writes_a_record_and_no_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    shared = tmp_path / "share"
    monkeypatch.setattr(
        "coordinator_core.guard_advisory_counter._share_dir", lambda root, sid: str(shared / sid)
    )
    out = mp.apply_guard_level("block-some-demoted-guard", _deny(), session_id="sess-1", cwd=str(tmp_path))
    assert not _denies(out)
    record = (shared / "sess-1" / "advisory-fire-counts.jsonl").read_text(encoding="utf-8")
    assert '"guard": "block-some-demoted-guard"' in record


def test_a_failing_record_never_reaches_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("coordinator_core.guard_advisory_counter.record_advisory_fire", boom)
    out = mp.apply_guard_level("block-some-demoted-guard", _deny(), session_id="s", cwd="/nonexistent")
    assert not _denies(out)


def test_dispatch_drops_a_crashed_unregistered_guard_and_keeps_a_registered_one_denying() -> None:
    from coordinator_core.bash_guards import dispatch

    crash = dispatch._crash_deny("block-some-demoted-guard", RuntimeError("x"))
    assert not _denies(dispatch._apply_guard_level("block-some-demoted-guard", crash))
    crash = dispatch._crash_deny("destructive-rm", RuntimeError("x"))
    assert dispatch._apply_guard_level("destructive-rm", crash) is crash


def test_uncapped_pytest_plugin_guard_is_box_degrading_and_keeps_its_deny_at_every_level(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import guard_uncapped_pytest_plugin as guard

    assert dr.GUARD_DENY_CLASS["guard-uncapped-pytest-plugin"] == dr.BOX_DEGRADING
    env = guard.check({"tool_name": "Bash", "tool_input": {"command": "pytest -p myplugin tests/"}})
    assert env is not None
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        mp.reset_cache()
        assert mp.apply_guard_level("guard-uncapped-pytest-plugin", env) is env, level
