"""The door refuses the git forms that destroy uncommitted work when the engine took the question and gave no verdict
in time, and only then (state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md,
2026-12-24-forced-checkout-without-verdict.md). An engine that is down or whose answer broke leaves them allowed.
Commands are question text; nothing runs them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.warm.door.tests.test_cold_leg_kill_telemetry import _HANG, _Harness, door  # noqa: F401 -- fixture
from coordinator_core.warm.door.tests.test_door_resolves_published_engine_pointer import _write_pointer
from coordinator_core.warm.door.tests.test_protected_delete_native_verdict import (
    _EngineStub,
    _error,
    _reason,
    override_door,  # noqa: F401 -- fixture
)
from coordinator_core.warm.tests.work_loss_forms import FORMS, OVERRIDES
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_OP = "hooks.dispatch_event"
_LATE = "The guard gave no verdict in time; this can destroy uncommitted work. Run it again."
_LOST = "The guard's worker stopped before it gave a verdict; this can destroy uncommitted work. Run it again."
_OUT_OF_TIME = _error(-32004, "warm dispatch indeterminate: exceeded its own budget before returning.")
_CRASH = "raise SystemExit(1)\n"
_RAN_OUT = "print('{\"systemMessage\": \"coordinator: guard did not finish in time; allowed, not evaluated.\"}')\n"
_ALLOWS = "print('{}')\n"
_DENIES = (
    "print('{\"hookSpecificOutput\": {\"hookEventName\": \"PreToolUse\", \"permissionDecision\": \"deny\", "
    "\"permissionDecisionReason\": \"judged cold\"}}')\n"
)

_REFUSED = [
    ("Bash", "git reset --hard"), ("Bash", "git clean -fdx"), ("PowerShell", "git clean -fd"),
    ("Bash", "cd sub && git reset --hard HEAD~1; ls"), ("Bash", "bash -c 'git clean --force'"),
    ("Bash", "git checkout -f main"), ("Bash", "git switch -f main"), ("PowerShell", "git restore ."),
]
_PASS = [
    ("Bash", "git reset --soft HEAD~1"), ("Bash", "git clean -nfd"), ("Bash", "echo git reset --hard"),
    ("Bash", "git commit -m 'then git reset --hard'"), ("Bash", "ls -la"), ("Read", "git reset --hard"),
    ("Bash", "git checkout -f -- a.py"), ("Bash", "git restore --staged ."),
]


class _Asked:
    def __init__(self, door, tmp_path, monkeypatch) -> None:
        for name in ("COORDINATOR_ALLOW_UNJUDGED", "COORDINATOR_ALLOW_ORPHAN", "COORDINATOR_OVERRIDE_GIT_REVERT", "COORDINATOR_OVERRIDE_GIT_CLEAN"):
            monkeypatch.delenv(name, raising=False)
        self._door, self._tmp, self._patch, self._made = door, tmp_path, monkeypatch, []

    def __call__(self, reply, cold: str | None, command: str, tool: str = "Bash", op: str = _OP, exe=None, args=(), engine_ref=None, **payload):
        base = self._tmp / f"ask-{len(self._made)}"
        base.mkdir()
        harness = _Harness(self._door, base, cold, self._patch)
        self._made.append(harness)
        body = {"hook_event_name": "PreToolUse", "session_id": "work-loss", "tool_name": tool, "cwd": str(base),
                "tool_input": {"command": command}, **payload}
        env = dict(os.environ, COORDINATOR_DOOR_ENGINE_ROOT=str(harness.root), COORDINATOR_DOOR_STDIN_MODE="hook")
        if engine_ref:
            harness._exe = base / harness._exe.name
            shutil.copyfile(self._door, harness._exe)
            harness._exe.chmod(0o700)
            env.pop("COORDINATOR_DOOR_ENGINE_ROOT", None)
            missing = str(base / "missing")
            if engine_ref == "bad-python":
                invalid = base / "invalid.exe"
                invalid.touch()
                (base / "door.python.txt").write_text(str(invalid), encoding="utf-8")
                env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(harness.root)
            elif engine_ref == "sidecar":
                (base / "door.engine-root.txt").write_text(missing, encoding="utf-8")
            elif engine_ref == "pointer":
                _write_pointer(harness.home, missing)
            elif engine_ref != "none":
                env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(base) if engine_ref == "unstamped" else missing
        stub = None if reply == "absent" else _EngineStub(harness.root, harness._runtime, reply)
        if exe is not None:
            harness._exe = harness.root / "watched.exe" if os.name == "nt" else exe
            if os.name == "nt":
                shutil.copyfile(exe, harness._exe)
        try:
            proc = subprocess.run([str(harness._exe), op, *args], input=json.dumps(body).encode(), capture_output=True, env=env,
                                  cwd=str(harness.root), timeout=60, **no_console_creationflags())
        finally:
            if stub:
                stub.close()
        self.stderr = proc.stderr.decode("utf-8", "replace")
        out = proc.stdout.decode("utf-8", "replace")
        assert proc.returncode == 0, (proc.returncode, out, proc.stderr)
        log = harness.home / "state" / "door-fail-open.log"
        self.log = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        return out

    def close(self) -> None:
        for harness in self._made:
            harness.close()


@pytest.fixture
def ask(door, tmp_path, monkeypatch):  # noqa: F811
    asked = _Asked(door, tmp_path, monkeypatch)
    yield asked
    asked.close()


@pytest.mark.parametrize("cold", [_HANG, _CRASH, _RAN_OUT], ids=["cold-late", "cold-crashed", "cold-out-of-time"])
@pytest.mark.parametrize("tool, command", _REFUSED)
def test_a_call_out_of_time_is_refused(ask, cold, tool, command):
    assert _reason(ask(_OUT_OF_TIME, cold, command, tool)) == _LATE
    assert "work-loss refused, no guard verdict in time: git " in ask.log


@pytest.mark.parametrize("op", [_OP, "hooks.preuse_bash_dispatch"])
@pytest.mark.parametrize("reply, text", [
    (_error(-32010, "warm dispatch refused: every dispatch worker (8) has held a task past 5s"), _LATE),
    (_error(-32004, "warm dispatch indeterminate [worker_died: op='hooks.dispatch_event'"), _LOST),
    (None, _LATE),
], ids=["every-worker-busy", "worker-died", "silent"])
def test_each_way_a_reached_engine_gives_no_verdict_is_refused(ask, op, reply, text):
    assert _reason(ask(reply, _HANG, "git reset --hard", op=op)) == text


@pytest.mark.parametrize("reply", [
    "absent", b"", b"not json\n", _error(-32603, "ImportError: broken"), _error(-32011, "engine token skew"),
], ids=["engine-down", "connection-lost", "unreadable", "import-failure", "other-engine"])
def test_a_broken_or_absent_engine_leaves_it_allowed_with_a_warning(ask, reply):
    for command in ("git reset --hard", "git clean -fd", "git checkout -f", "git checkout .", "git restore ."):
        out = ask(reply, _CRASH, command)
        assert _reason(out) is None and out.strip() not in ("", "{}"), out
        assert ask.log.count("cause=work-loss allowed") == 1
        assert _LOST_WARNING in json.loads(out)["systemMessage"]


_LOST_WARNING = "Not checked: this can destroy uncommitted work, yours and that of other sessions in this folder."
_WORK_LOSS = ["git reset --hard", "git clean -f", "git checkout -f", "git switch -f", "git checkout -- .", "git restore ."]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("form", _WORK_LOSS)
def test_each_unchecked_form_has_one_warning_and_one_count(ask, tool, form):
    command = form + ("d" if form == "git clean -f" else " main" if form.endswith("-f") else "")
    for cold in (_CRASH, "", None, _RAN_OUT):
        body = json.loads(ask("absent", cold, command, tool))
        assert _LOST_WARNING in body["systemMessage"]
        assert "permissionDecision" not in body["hookSpecificOutput"]
        assert ask.log.count("cause=work-loss allowed") == 1
        assert form in ask.log


def test_an_unreached_engine_and_late_helper_only_warn(ask):
    out = ask("absent", _HANG, "git reset --hard")
    assert _reason(out) is None and _LOST_WARNING in json.loads(out)["systemMessage"]
    assert ask.log.count("cause=work-loss allowed") == 1


_MISSED = [
    "coordinator: guard did not run -- the engine is down",
    "coordinator: guard did not finish in time; allowed, not evaluated.",
    "coordinator: the shell guards crashed; allowed, not evaluated.",
]


def _cold_answer(answer):
    return f"print({json.dumps(answer)!r})\n"


@pytest.mark.parametrize("notice", _MISSED)
def test_an_explicit_cold_miss_still_separates_the_two_git_lists(ask, notice):
    answer = {"systemMessage": notice}
    cold = _cold_answer(answer)
    assert _reason(ask("absent", cold, "git push --force origin main"))
    warned = ask("absent", cold, "git reset --hard")
    assert _reason(warned) is None and _LOST_WARNING in json.loads(warned)["systemMessage"]
    assert json.loads(ask("absent", cold, "git status")) == answer


@pytest.mark.parametrize("notice", _MISSED)
def test_a_real_cold_answer_can_quote_a_miss_or_refuse_with_one(ask, notice):
    for answer in [
        {"systemMessage": f"Earlier message was {notice}"},
        {"hookSpecificOutput": {"additionalContext": notice, "systemMessage": notice}},
        {"systemMessage": notice, "hookSpecificOutput": {
            "permissionDecision": "deny", "permissionDecisionReason": "original refusal",
        }},
        {"systemMessage": notice, "decision": "block", "reason": "original refusal"},
    ]:
        for cmd in ("git reset --hard", "git push --force origin main"):
            out = ask("absent", _cold_answer(answer), cmd)
            assert out.rstrip("\r\n") == json.dumps(answer)


@pytest.mark.parametrize("tool, command", _PASS)
def test_other_commands_are_not_refused(ask, tool, command):
    assert _reason(ask(_OUT_OF_TIME, _CRASH, command, tool)) is None
    assert "cause=work-loss" not in ask.log


@pytest.mark.parametrize("command, name", [
    ("git reset --hard", "COORDINATOR_ALLOW_ORPHAN"), ("git reset --hard", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    ("git clean -fd", "COORDINATOR_OVERRIDE_GIT_CLEAN"), ("git switch -f main", "COORDINATOR_OVERRIDE_GIT_REVERT"),
])
@pytest.mark.parametrize("place", ["environment", "payload"])
def test_the_overrides_allow_it(ask, monkeypatch, command, name, place):
    extra = {"env": {name: "1"}} if place == "payload" else {}
    if place == "environment":
        monkeypatch.setenv(name, "1")
    assert _reason(ask(_OUT_OF_TIME, _CRASH, command, **extra)) is None
    assert "work-loss allowed, no guard verdict in time: git " in ask.log


@pytest.mark.parametrize("cold, reason", [(_ALLOWS, None), (_DENIES, "judged cold")], ids=["allows", "denies"])
def test_a_cold_verdict_in_time_stands(ask, cold, reason):
    """At full load the cold guard can miss its 500 ms, which is a refusal of its own; one verdict in time is enough."""
    for _ in range(5):
        got = _reason(ask(_OUT_OF_TIME, cold, "git reset --hard"))
        if got != _LATE:
            break
        time.sleep(0.5)
    assert got == reason


@pytest.mark.parametrize("op, payload", [
    ("hooks.some_other_op", {}), (_OP, {"hook_event_name": "PostToolUse"}),
], ids=["not-a-guard", "not-pretooluse"])
def test_a_question_that_is_no_guard_question_refuses_nothing(ask, op, payload):
    assert "deny" not in ask(_OUT_OF_TIME, _CRASH, "git reset --hard", op=op, **payload)


def test_a_search_rewrite_never_lets_the_command_beside_it_through(ask):
    """The door's own rewrite of a repo-root search is an allow of the whole command."""
    out = ask(_OUT_OF_TIME, _CRASH, "grep -rn needle . ; git reset --hard", op="hooks.preuse_bash_dispatch")
    assert _reason(out) == _LATE


def test_the_watchdog_refuses_it_too(ask, override_door, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COORDINATOR_DOOR_TEST_CALL_S", "1")
    assert _reason(ask(None, _HANG, "git reset --hard", exe=override_door)) == _LATE
    assert ask.log.count("cause=work-loss refused, no guard verdict in time: git reset --hard") == 1
    if os.name != "nt":
        assert " elapsed_ms=1000 " in ask.log and " leg=deadline leg_ms=0 " in ask.log
    assert "is the home directory" in _reason(ask(None, _HANG, "rm -rf ~", exe=override_door))


@pytest.fixture(scope="module")
def selftest(tmp_path_factory) -> Path:
    compiler = next((shutil.which(c) for c in ("clang", "cc", "gcc") if shutil.which(c)), None)
    if compiler is None:
        pytest.skip("no C compiler")
    exe = tmp_path_factory.mktemp("selftest") / "door_core_selftest.exe"
    libs = ["-ladvapi32"] if os.name == "nt" else []
    subprocess.run([compiler, "-O2", "-std=c11", "-o", str(exe), str(_DOOR_DIR / "door_core_selftest.c"),
                    str(_DOOR_DIR / "door_core.c"), *libs], check=True, capture_output=True, **no_console_creationflags())
    return exe


def _work_loss(selftest, rows):
    """`<state> <form>` of the door for each (command, tool, env)."""
    lines = "".join(json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "env": env, "tool_input": {"command": c}}) + "\n"
                    for c, tool, env in rows)
    proc = subprocess.run([str(selftest), "--work-loss"], input=lines.encode(), capture_output=True, timeout=60,
                          **no_console_creationflags())
    return proc.stdout.decode().replace("\r", "").split("\n")[:-1]


def test_the_door_and_the_shared_table(selftest):
    rows = [((c, "Bash", {}), f"1 {form}" if form else "0 ") for c, form in FORMS.items()]
    every = {name for names in OVERRIDES.values() for name in names}
    rows += [((c, "Bash", {name: "1"}), f"{2 if name in OVERRIDES[form] else 1} {form}")
             for c, form in FORMS.items() if form for name in sorted(every)]
    got = _work_loss(selftest, [row for row, _want in rows])
    assert [(row, g, w) for (row, w), g in zip(rows, got, strict=True) if g != w] == []


def test_the_door_reads_commands_as_the_engine_does(selftest):
    loss = pytest.importorskip("coordinator_core.hooks._unjudged_work_loss", reason="the engine's half is not in this tree")
    gits = [f"git {sub} {a} {b}".rstrip() for sub in ("reset", "clean", "checkout", "switch", "restore")
            for a in ("--hard", "--har", "--h", "-f", "-fd", "-nf", "--force", "-e", "--exclude", ".", "--", "-S", "-SW", "-xdf>o",
                      "--discard-changes", "-b", "-cf", "-s", "-f --")
            for b in ("", "--hard", "-n", "-f", "--dry-run", ".", "HEAD", "-- .")]
    frames = ["%s", "\n\\  %s", "ls; %s", "sudo -u me %s", "bash -c '%s'", 'echo "$(%s)"', "echo '$(%s)'", "x=`%s`", "# %s",
              "cat <<EOF\n%s\nEOF", "@'\n%s\n'@", "pwsh -Command %s", "git -C sub -c a=b x; %s", "echo %s", "cmd /c %s", "C:/t/git.exe -q; %s"]
    rows = [(frame % git, tool, {}) for frame in frames for git in gits for tool in ("Bash", "PowerShell")]
    got = _work_loss(selftest, rows)
    want = [f"1 {form}" if (form := loss.form_of(c, tool == "PowerShell")) else "0 " for c, tool, _env in rows]
    assert len(got) == len(want) and sum(w[0] == "1" for w in want) > 1000
    assert [(row, g, w) for row, g, w in zip(rows, got, want) if g != w][:10] == []


def test_the_door_and_the_engine_say_the_same():
    loss = pytest.importorskip("coordinator_core.hooks._unjudged_work_loss", reason="the engine's half is not in this tree")
    from coordinator_core.hooks.preuse_bash_dispatch import NO_VERDICT_NOTICE

    header, core = ((_DOOR_DIR / name).read_text(encoding="utf-8") for name in ("door_core.h", "door_core.c"))
    assert (loss.REFUSAL, loss.WORKER_LOST) == (_LATE, _LOST)
    assert f'"{_LATE}"' in header and f'"{_LOST}"' in header
    joined = header.replace('" \\\n    "', "")
    for text in (loss.DELETE_REFUSAL, loss.DELETE_WORKER_LOST, loss.BARE_REFUSAL, loss.BARE_WORKER_LOST):
        assert f'"{text}"' in joined
    assert NO_VERDICT_NOTICE.startswith("coordinator: guard did not finish in time") and "coordinator: guard did not finish in time" in core


@pytest.mark.parametrize("name", ["door.c", "door_posix.c"])
def test_both_doors_refuse_at_the_same_places(name):
    text = (_DOOR_DIR / name).read_text(encoding="utf-8")
    assert text.count("g_no_verdict = door_error_no_verdict(error_code, server_detail);") == 1
    assert text.count("if (emit_work_loss_refusal(&refused_rc))") == 2
    assert text.count("emit_cold_guard_failure(\"the engine answered without a verdict\"") == 1
    assert text.count("work_loss_logged(NULL, 0);") == 1  # the whole-call deadline's refusal is counted too
    passed = text[text.index("static int emit_hook_pass_loudly("):]
    assert "work_loss" not in passed[: passed.index("\n}\n")]
