"""Ask about command text only. No remote is configured or contacted."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.bash_guards import _dc_git_misc, block_stash_destruction, dispatch
from coordinator_core.hooks.event_dispatch import dispatch_event
from coordinator_core.testing.tmp_git_repo import tmp_git

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


@pytest.fixture(scope="module")
def repository(tmp_path_factory):
    # Only the fixture creates objects. The branch named unique has one otherwise unreachable commit.
    repo = tmp_path_factory.mktemp("git-text")
    tmp_git(repo, "init", "-b", "main")
    tmp_git(repo, "config", "user.name", "Fixture")
    tmp_git(repo, "config", "user.email", "fixture@example.invalid")
    tmp_git(repo, "commit", "--allow-empty", "-m", "shared")
    new = tmp_git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "unique").stdout.strip()
    tmp_git(repo, "update-ref", "refs/heads/unique", new)
    return repo


@pytest.fixture(autouse=True)
def scope(repository, monkeypatch):
    monkeypatch.chdir(repository)
    monkeypatch.delenv("COORDINATOR_ALLOW_ORPHAN", raising=False)


def _event(repo, text, tool, worker):
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": text},
               "cwd": str(repo), "session_id": "00000000-0000-0000-0000-000000000005"}
    if worker:
        payload.update(agent_id="deadbeef0123", agent_type="coordinator:executor")
    return payload


def _guard(payload):
    cmd = payload["tool_input"]["command"]
    return (_dc_git_misc.check_destructive_git_orphan(cmd, "ask", payload) or block_stash_destruction.check(payload)
            or _dc_git_misc.check_destructive_git_clean(cmd, "ask", payload)
            or _dc_git_misc.check_destructive_git_revert(cmd, "ask", payload))


_CASES = [
    ("git push --force origin main", True),
    ("git branch -D unique", True),
    ("git stash drop", True),
    ("ssh host 'git push --force origin main'", True),
    ('ssh host "git branch -D unique"', True),
    ("ssh host 'git stash drop'", True),
    ("ssh host git stash clear", True),
    ("ssh host git branch -D remote_only", True),
    ("ssh -o ConnectTimeout=5 -i key -p 22 -J jump -t -- user@host 'git -C /remote push -f origin main'", True),
    ("ssh -oHostName=test -p22 -tt -Jjump host 'git -C /remote stash drop stash@{1}'", True),
    ("ssh -i 'my key' host 'cd /remote && git push origin +HEAD:main'", True),
    ("ssh host 'git branch --delete --force remote_only'", True),
    ("ssh host 'git branch -fd unique other'", True),
    ("ssh host 'git branch -d -f unique'", True),
    ("ssh host 'git branch -D main'", True),
    ("ssh host 'ssh inner \"git stash drop\"'", True),
    ("ssh host 'sh -c \"git push --force\"'", True),
    ("bash -c 'ssh host \"git branch -D unique\"'", True),
    ("ssh host 'env -i sh -c \"git stash clear\"'", True),
    ("ssh host sh -s <<'EOF'\ngit stash drop\nEOF", True),
    ("ssh host <<'EOF'\ngit push --force origin main\nEOF", True),
    ("echo 'git branch -D unique' | ssh host sh", True),
    ("ssh host 'git push origin main'", False),
    ("ssh host 'git push --force-with-lease origin topic'", False),
    ("ssh host 'git branch -d main'", False),
    ("ssh host 'git stash list'", False),
    ("ssh host 'git status'", False),
    ("ssh host 'echo \"git branch -D unique\"'", False),
    ("ssh host 'grep \"git stash drop\" notes'", False),
    ("ssh host 'git commit -m \"git push --force origin main\"'", False),
    ("ssh host 'git commit -m \"git branch -D unique\"'", False),
    ("ssh host 'git commit -m \"git stash drop\"'", False),
    ("ssh host 'echo git push --force'", False),
    ("ssh host 'git grep \"git branch -D unique\"'", False),
    ("ssh host cat <<'EOF'\ngit branch -D unique\nEOF", False),
    ("ssh host 'echo ok' # git push --force", False),
    ("echo \"ssh host 'git push --force'\"", False),
    ("grep -F \"ssh host 'git stash drop'\" notes", False),
    ("git commit -m \"ssh host 'git branch -D unique'\"", False),
    ("ssh -o 'LocalCommand=echo git push --force' host 'echo ok'", False),
    ("ssh host 'echo ok' && git stash drop", True),
    ("ssh host 'git -c color.ui=false -C \"/else where\" branch -D missing'", True),
    ("ssh host 'git -C /there -c key=value push --force origin topic'", True),
    ("ssh host 'git -c key=value stash clear'", True),
    ("ssh host 'git status; git stash drop; git status'", True),
    ("ssh host 'cd src && git branch -D missing'", True),
    ("ssh host 'git status\ngit push -f origin main'", True),
    ("ssh host 'echo start; ssh -p 22 inner \"git branch -D missing\"'", True),
    ("ssh host git -C /elsewhere branch -D missing", True),
    ("ssh host 'git stash list && git stash clear'", True),
    ("ssh host 'echo git stash drop' && git branch -D unique", True),
    ("ssh host 'git stash show -p stash@{0}'", False),
    ("ssh host 'git -c key=value branch -d unique'", False),
    ("ssh host 'git push --force-with-lease=main origin main'", False),
    ("ssh -f host git push origin topic", False),
    ("ssh host echo git branch -D unique", False),
    ("ssh host git grep 'git stash drop'", False),
    ("ssh host 'git -c x.note=\"git push --force\" status'", False),
    ("ssh host 'git status; git commit -m \"git branch -D unique\"'", False),
    ("ssh host 'echo example && grep \"git push --force\" notes'", False),
    ("ssh host \"$COMMAND\"", False),
    ("ssh host '$COMMAND'", False),
    ("ssh host '$SHELL_COMMAND branch -D unique'", False),
    ("ssh host 'git $COMMAND --force'", False),
    ("echo 'git stash drop'; ssh host sh", False),
    ("echo 'git stash drop' | ssh host cat", False),
    ("ssh host 'git branch --list' # git branch -D unique", False),
    ("ssh host 'git status'\ngit branch -D unique", True),
    ("ssh host 'git branch -d missing'\ngit push --force origin main", True),
    ("ssh host 'git branch -d unique'; git stash drop", True),
    ("ssh host 'git branch -d unique\ngit stash drop'", True),
    ("ssh host 'git branch --list feature--delete--force'", False),
    ("ssh host 'git branch --list -- -D'", False),
    ("ssh host 'git branch --list \"topic -D main\"'", False),
    ("ssh host 'git push --no-force origin topic'", False),
    ("ssh -o 'ProxyCommand=echo git branch -D unique' host git status", False),
    ("ssh host sh <<< 'git branch -D missing'", True),
    ("printf '%s\\n' 'git stash clear' | ssh host", True),
    ("ssh host 'git status; git stash list' && git branch -d missing", False),
    ("ssh host 'git status; echo \"git branch -D unique\"'", False),
    ("ssh host grep -F 'git push --force' notes", False),
    ("ssh host 'cat <<EOF\ngit stash drop\nEOF\n'", False),
    ("ssh host sh -c 'echo git branch -D unique'", False),
    ("printf '%s\\n' 'git stash clear' | ssh host cat", False),
    ("cat <<'EOF'\nssh host 'git stash drop'\nEOF", False),
    ("ssh host 'git -C /elsewhere status' && echo 'git push --force'", False),
    ("ssh host '$UNRESOLVED' && git push origin topic", False),
    ("ssh host 'git reset --hard'", True),
    ("ssh host git reset --hard origin/main", True),
    ("ssh host 'cd /remote && git reset --hard HEAD~1'", True),
    ("ssh host 'git -C /remote reset -q --hard'", True),
    ("ssh host 'git clean -fd'", True),
    ("ssh host git -C /remote clean -fdx", True),
    ("ssh host 'git status; git clean -ffd -- build'", True),
    ("ssh host sh <<'EOF'\ngit reset --hard\nEOF", True),
    ("ssh host powershell -Command 'git clean -fd'", True),
    ("ssh host \"powershell -Command \\\"try { git reset --hard } catch { }\\\"\"", True),
    ("@'\ncd /remote\ngit stash drop\n'@ | ssh host sh", True),
    ("@'\ngit reset --hard\n'@ | ssh host sh", True),
    ("@'\ngit reset --hard\n'@ | ssh host cat", False),
    ("ssh host 'git reset --keep origin/main'", False),
    ("ssh host 'git reset --soft HEAD~1'", False),
    ("ssh host 'git reset HEAD -- file'", False),
    ("ssh host 'git clean -n'", False),
    ("ssh host 'git clean -ndx'", False),
    ("ssh host 'git clean --dry-run -fd'", False),
    ("ssh host 'grep \"git reset --hard\" notes'", False),
    ("ssh host 'git commit -m \"git clean -fd\"'", False),
    ("git commit -m \"ssh host 'git reset --hard'\"", False),
    ("ssh host 'git log --oneline -3 && make clean'", False),
]


@pytest.mark.parametrize("text,deny", _CASES)
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("worker", [False, True], ids=["main", "worker"])
def test_git_text(repository, tool, worker, text, deny, record_property):
    payload = _event(repository, text, tool, worker)
    start = time.process_time_ns()
    guard = bool(_guard(payload))
    record_property("guard_cpu_us", (time.process_time_ns() - start) // 1000)
    record_property("guard", "deny" if guard else "pass")
    results = []
    for name, ask in (("one_shot", lambda: dispatch.evaluate_payload_json(json.dumps(payload))),
                      ("persistent", lambda: dispatch_event(payload))):
        start = time.process_time_ns()
        answer = ask()
        record_property(name + "_cpu_us", (time.process_time_ns() - start) // 1000)
        output = (answer or {}).get("hookSpecificOutput") or {}
        results.append(output.get("permissionDecision") == "deny")
        record_property(name, "deny" if results[-1] else "pass")
    assert guard == deny
    assert results == [deny, deny]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("command,deny", [
    ("git -C /remote branch -D absent", True),
    ("git -C /remote branch -d unique", False),
    ("git -C /remote push origin topic", False),
    ("git -C /remote push --force", True),
    ("git -C /remote stash drop", True),
    ("echo git -C /remote branch -D unique", False),
])
def test_no_local_ref_or_cwd_for_remote_git(repository, monkeypatch, tool, command, deny):
    def unexpected(*args, **kwargs):
        pytest.fail(f"local Git lookup for remote text: {args}")

    monkeypatch.setattr(_dc_git_misc, "_new_git_memo", lambda: unexpected)
    monkeypatch.setattr(_dc_git_misc, "_local_branch_names", unexpected)
    monkeypatch.setattr(_dc_git_misc, "_extract_git_c_dir", unexpected)
    monkeypatch.setattr(_dc_git_misc, "_orphan_c_cwd", unexpected)
    assert bool(_guard(_event(repository, "ssh host " + command, tool, False))) == deny


@pytest.mark.parametrize("command,remedy", [
    ("git branch -D missing", "git branch -d"),
    ("git push --force", "git push --force-with-lease"),
    ("git stash drop", "git stash show -p"),
    ("git stash clear", "git stash show -p"),
    ("git reset --hard", "git reset --keep"),
    ("git clean -fd", "git clean -n"),
])
def test_remote_reason_names_a_safe_command(repository, command, remedy):
    record = _guard(_event(repository, f"ssh host '{command}'", "Bash", False))
    assert record.em_text == record.summary
    assert "remote box" in record.em_text and remedy in record.em_text
    assert len(record.em_text.splitlines()) == 1


def test_orphan_override_is_request_scoped(repository):
    event = _event(repository, "ssh host 'git branch -D missing'", "Bash", False)
    assert _guard(dict(event, env={"COORDINATOR_ALLOW_ORPHAN": "1"})) is None
    assert _guard(dict(event, env={})) is not None
