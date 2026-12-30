"""Tests for the out-of-harness doctor command.

The doctor exists because five occurrences in two days of the same incident class left the
agent unable to repair the break, since the break removed Write, Edit and Bash. Its value is
therefore entirely in being *right* about a broken machine while a human reads it in a plain
terminal — a doctor that reports OK on a broken layer is worse than no doctor, because it
converts "something is wrong" into "something is wrong and the tool says it isn't".

These drive the real CLI as a subprocess rather than calling the op directly. Invocation is
part of what is under test: the trampoline resolves its own agent-klabauter root and the whole point is
that it runs with no Claude Code process involved.

Fixtures point `MACHINE_LOCAL_REPOS_CONTENT_ROOT` at a throwaway tree. Never at the live one — a health check
tested against live shared config is the thing it is meant to catch.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]
_DOCTOR = _AGENT_KLABAUTER_ROOT / "coordinator" / "bin" / "doctor.py"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_default_doctor_names_runnable_registry_repair_for_missing_root(monkeypatch, tmp_path, capsys):
    from coordinator_core.ops import doctor
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    pointer = tmp_path / "settings" / "machine-local" / "registry.local.toml"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(pointer.parent))

    def engine():
        if not pointer.is_file():
            raise RuntimeError("no engine pointer")
        import tomllib
        return tomllib.loads(pointer.read_text())["repos.agent_klabauter"]

    monkeypatch.setattr("coordinator_core.engine_root.coordinator_engine_root", engine)
    # Keep the production entry/report, isolating unrelated host probes.
    monkeypatch.setattr(doctor, "run_doctor", lambda **kw: (
        doctor.DoctorReport(layers=[doctor._check_sibling_resolution()]), []))
    assert doctor.main([]) == 1
    out = capsys.readouterr().out
    repair = _AGENT_KLABAUTER_ROOT / "coordinator" / "bin" / "machine-local.py"
    assert str(repair) in out and str(pointer) in out
    result = subprocess.run(
        [sys.executable, str(repair), "set", "repos.agent_klabauter", str(_AGENT_KLABAUTER_ROOT)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        env=dict(os.environ, MACHINE_LOCAL_REGISTRY_DIR=str(pointer.parent)), creationflags=_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    doctor.main([])
    assert "engine root did not resolve" not in capsys.readouterr().out


def _write_hooks(checkout: Path, command: str) -> None:
    hooks_dir = checkout / "coordinator" / "hooks"
    (hooks_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
                {"type": "command", "command": command}]}]}},
            indent=2,
        )
    )


_LOADER = (
    "import os,sys;b=sys.argv.pop();exec(open(b,encoding='utf-8').read()) if os.path.isfile(b) "
    "else sys.stderr.write(\"COORDINATOR HOOK SEAM: bootstrap missing, hooks fail OPEN: \"+b)"
)


def _write_hooks_exec_form(checkout: Path, script_token: str) -> None:
    """The exec-form registration `fail_open_launcher.wrap_command_exec` emits and
    every live hooks.json entry uses: bare interpreter in `command`, real argv in
    `args`, no shell in the path. The doctor's original extractor only understood
    the legacy single-string form, so against this shape every entry parsed as
    "shape not understood" and the missing-on-disk stat never ran."""
    hooks_dir = checkout / "coordinator" / "hooks"
    (hooks_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [{
                "type": "command",
                "command": "python3",
                "timeout": 15,
                "args": [
                    "-c", _LOADER,
                    script_token,
                    "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_venv_inject.py",
                    "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/_hook_boot.py",
                ],
            }]}]}},
            indent=2,
        )
    )


def _isolated_settings_home(checkout: Path) -> Path:
    """Throwaway settings-home carrying a current resolve-agent-klabauter shim, so the machine's
    real installed shim and registered clones cannot decide the healthy verdict."""
    home = checkout.parent / "settings-home"
    (home / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy(
        _AGENT_KLABAUTER_ROOT / "coordinator" / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py",
        home / "bin" / "_resolve_agent_klabauter.py",
    )
    _seed_engine_site(home)
    from coordinator_core.group_em.box_registry import ensure_identity

    ensure_identity(home)
    return home


def _seed_engine_site(home: Path) -> None:
    """An engine-site stamped for the interpreter `python3` resolves to, so the engine-site
    currency layer reads this machine's PATH rather than deciding the healthy verdict."""
    interp = shutil.which("python3") or shutil.which("python")
    match = re.match(r"^python(\d+)\.(\d+)", os.path.basename(os.path.realpath(interp))) if interp else None
    if not match:
        return
    site = home / "engine-site"
    (site / "yaml").mkdir(parents=True, exist_ok=True)
    (site / ".engine-site-stamp").write_text(f"{match.group(1)}.{match.group(2)}\nseed\n")


def _armed_config_dir(checkout: Path, settings_home: Path) -> Path:
    """A config dir whose settings deliver one hook (a script no plugin hooks.json names, so
    the surfaces do not double-deliver) plus a content-root pointer rung: the hook plane reads ARMED."""
    config = checkout.parent / "config"
    config.mkdir(exist_ok=True)
    guard = config / "settings-only-guard.py"
    guard.write_text("import sys\nsys.exit(0)\n")
    hook = {"type": "command", "command": "python3", "args": ["-c", _LOADER, str(guard)]}
    (config / "settings.json").write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [hook]}]}})
    )
    sidecar = checkout / "coordinator" / "hooks" / "effective-delivery.json"
    hooks_json = sidecar.parent / "hooks.json"
    if hooks_json.is_file():
        tails = sorted(set(re.findall(r"scripts/[\w.-]+\.py", hooks_json.read_text())))
        direct = [{"id": t, "script": t, "tool_names": ["Write"]} for t in tails]
        sidecar.write_text(json.dumps(
            {"x-effective-delivery": {"version": 1, "carriers": {}, "direct": direct, "retired": []}}
        ))
    (settings_home / "machine-local").mkdir(parents=True, exist_ok=True)
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.content_root\" = {json.dumps(str(checkout))}\n", encoding="utf-8"
    )
    return config


def _run_doctor(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    settings_home = _isolated_settings_home(checkout)
    config = _armed_config_dir(checkout, settings_home)
    return subprocess.run(
        [sys.executable, str(_DOCTOR), *args],
        capture_output=True, text=True, creationflags=_NO_WINDOW,
        # Both roots pinned explicitly. Otherwise the sibling-resolution layer reports
        # BROKEN under pytest (the machine-local registry is not reachable there) and every
        # assertion about the hook layer ends up hostage to an unrelated one.
        #
        # COORDINATOR_ENGINE_ROOT, not AGENT_KLABAUTER_ROOT. C14 (`fb1421af2`) stopped `engine_root`
        # honouring the old name -- it is read now only to emit the "no longer honoured"
        # advisory -- so the pin above silently stopped landing and the hostage situation
        # this comment describes came back, as four reds that read as unrelated. This file
        # is the same population as
        # state/bug-backlog/2026-08-25-fixture-env-dicts-still-pin-the-retired-agent-klabauter-live-root,
        # missed by that sweep because a fixture WRITES the var and never reads it.
        env=dict(
            os.environ,
            MACHINE_LOCAL_REPOS_CONTENT_ROOT=str(checkout),
            CLAUDE_PLUGIN_ROOT=str(checkout / "coordinator"),
            REPO_PROJECT_MAKIMA=str(_AGENT_KLABAUTER_ROOT),
            COORDINATOR_ENGINE_ROOT=str(_AGENT_KLABAUTER_ROOT),
            # Empty machine-local registry: the git-hook currency layer otherwise
            # reads this machine's real registered clones.
            COORDINATOR_SETTINGS_HOME=str(settings_home),
            MACHINE_LOCAL_REGISTRY_DIR=str(settings_home / "machine-local"),
            CLAUDE_CONFIG_DIR=str(config),
        ),
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "coordinator-content-repo"
    (root / "coordinator" / "hooks" / "scripts").mkdir(parents=True)
    return root


def test_registration_pointing_at_a_missing_script_is_reported_broken(checkout: Path):
    """The exact 2026-07-29 incident: a registration outliving the script it names. Every
    on-disk consistency check passed while this was true, which is why the doctor has to be
    the thing that catches it."""
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/deleted-by-a-peer.py")

    result = _run_doctor(checkout)

    assert result.returncode == 1, result.stdout
    assert "BROKEN" in result.stdout
    assert "deleted-by-a-peer.py" in result.stdout, "the report must name the missing script"
    assert "Hook registration" in result.stdout


def test_a_healthy_registration_is_quiet(checkout: Path):
    """Quiet on clean. A check that fires on benign states is muted within a week, and this
    guard family already has members that went inert exactly that way."""
    script = checkout / "coordinator" / "hooks" / "scripts" / "real.py"
    script.write_text("import sys\nsys.exit(0)\n")
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")

    result = _run_doctor(checkout)

    assert "BROKEN" not in result.stdout, result.stdout
    assert "registered script missing" not in result.stdout


def test_a_bare_registration_is_flagged_as_not_fail_open(checkout: Path):
    """A present script that is nonetheless registered bare is a latent instance of the same
    incident — it works until the day the path stops resolving."""
    script = checkout / "coordinator" / "hooks" / "scripts" / "real.py"
    script.write_text("import sys\nsys.exit(0)\n")
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")

    result = _run_doctor(checkout)

    assert "bare" in result.stdout.lower(), result.stdout


def test_exit_code_distinguishes_broken_from_healthy(checkout: Path):
    """A caller gating on this must be able to tell the two apart without parsing prose."""
    script = checkout / "coordinator" / "hooks" / "scripts" / "real.py"
    script.write_text("import sys\nsys.exit(0)\n")
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")
    healthy = _run_doctor(checkout).returncode

    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/gone.py")
    broken = _run_doctor(checkout).returncode

    assert broken == 1
    assert healthy != broken


def test_exec_form_registration_pointing_at_a_missing_script_is_reported_broken(checkout: Path):
    """The vacuous-pass regression (coordinator-content-repo-em memo, 2026-08-17). Under the
    single-string-only extractor this case reported `[OK]` while emitting a
    `broken` finding for every entry — the true pass and the vacuous pass were
    the same green."""
    _write_hooks_exec_form(
        checkout, "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/deleted-by-a-peer.py"
    )

    result = _run_doctor(checkout)

    assert result.returncode == 1, result.stdout
    assert "BROKEN" in result.stdout, result.stdout
    assert "deleted-by-a-peer.py" in result.stdout, "the report must name the missing script"
    assert "shape not understood" not in result.stdout


def test_a_healthy_exec_form_registration_is_quiet_and_reads_as_wrapped(checkout: Path):
    """Polarity check. The seam marker lives in `args`, not `command`, so testing
    `command` alone reported every exec-form hook as bare — and, inverted, would
    have reported a genuinely unwrapped hook as wrapped, suppressing the warning
    that exists because that state bricks every tool call."""
    scripts = checkout / "coordinator" / "hooks" / "scripts"
    for name in ("real.py", "_hook_venv_inject.py", "_hook_boot.py"):
        (scripts / name).write_text("import sys\nsys.exit(0)\n")
    _write_hooks_exec_form(checkout, "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")

    result = _run_doctor(checkout)

    assert "BROKEN" not in result.stdout, result.stdout
    assert "registered script missing" not in result.stdout
    assert "bare" not in result.stdout.lower(), "exec form IS fail-open-wrapped"


def test_a_finding_the_layer_calls_broken_can_never_report_ok(checkout: Path):
    """Defect B standalone, independent of any one encoding: status is derived
    from the findings, not from the missing-script counter. An unparseable
    registration is the general case — any future shape migration lands here."""
    hooks_dir = checkout / "coordinator" / "hooks"
    (hooks_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
                {"type": "command", "command": "node", "args": ["--some-future-shape"]}]}]}},
            indent=2,
        )
    )

    result = _run_doctor(checkout)

    assert result.returncode == 1, result.stdout
    assert "BROKEN" in result.stdout, result.stdout


def test_a_hook_with_no_parseable_command_is_reported_broken_not_ok(checkout: Path):
    """The same "OK on zero parsed registrations" pathology the status-derivation
    fix (above) closes, one call frame earlier: `_hook_argv` used to return
    `None` silently for a missing/non-string/empty `command`, so
    `_iter_hook_commands` never yielded the entry, `total` stayed 0, and the
    doc took the early `return "ok", [], True` branch — a doc where every hook
    is unparseable read as clean. `_iter_hook_commands` now yields the entry
    with `argv=None` so it counts toward `total` and becomes a `broken`
    finding instead of vanishing."""
    hooks_dir = checkout / "coordinator" / "hooks"
    (hooks_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
                {"type": "command"}]}]}},
            indent=2,
        )
    )

    result = _run_doctor(checkout)

    assert result.returncode == 1, result.stdout
    assert "BROKEN" in result.stdout, result.stdout
    assert "shape not understood" in result.stdout, result.stdout


def _install_real_launcher(checkout: Path) -> None:
    """Copy the LIVE `fail_open_launcher.py` into the throwaway tree.

    The seam this exercises is a cross-repo API boundary — a hand-written stub
    would keep passing through exactly the rename that broke it (`wrap_command`
    -> `wrap_command_exec`), which is the defect, not the test. Skips rather
    than fabricating when coordinator-content-repo is not reachable."""
    # `coordinator_checkout()` is deliberately quarantined to a throwaway stub
    # under pytest, so the real checkout comes from conftest's collection-time
    # capture instead — the same escape hatch the manifest read uses.
    from coordinator_core import conftest as suite_conftest

    real_root = getattr(suite_conftest, "_REAL_CONTENT_ROOT", "")

    src = (
        Path(real_root) / "coordinator" / "hooks" / "fail_open_launcher.py"
        if real_root
        else None
    )
    if not src or not src.is_file():
        pytest.skip("coordinator-content-repo fail_open_launcher not reachable — nothing real to bind against")
    (checkout / "coordinator" / "hooks").mkdir(parents=True, exist_ok=True)
    (checkout / "coordinator" / "hooks" / "fail_open_launcher.py").write_text(
        src.read_text(encoding="utf-8"), encoding="utf-8"
    )


def test_fix_does_not_crash_or_rewrite_already_exec_wrapped_registrations(checkout: Path):
    """Defect C: `--fix` called `fail_open_launcher.wrap_command`, removed in
    favour of `wrap_command_exec`. Since the bareness probe read only the
    `command` string (`python3`), every live hook looked unwrapped, so `--fix`
    reached the missing attribute — an uncaught AttributeError on a repair path
    whose entire premise is being usable on a broken machine."""
    scripts = checkout / "coordinator" / "hooks" / "scripts"
    for name in ("real.py", "_hook_venv_inject.py", "_hook_boot.py"):
        (scripts / name).write_text("import sys\nsys.exit(0)\n")
    hooks_json = checkout / "coordinator" / "hooks" / "hooks.json"
    _write_hooks_exec_form(checkout, "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")
    _install_real_launcher(checkout)
    before = hooks_json.read_text()

    result = _run_doctor(checkout, "--fix")

    assert "Traceback" not in result.stderr, result.stderr
    assert "unimportable" not in result.stdout, "the launcher must actually have been bound"
    assert hooks_json.read_text() == before, "already-wrapped registrations must be left alone"


def test_fix_wraps_a_bare_registration_into_the_exec_form(checkout: Path):
    """The repair path's positive case, bound against the real launcher: a bare
    hook comes back as an exec-form registration, and the doctor then reads its
    own repair as healthy — the round trip, not just the write."""
    scripts = checkout / "coordinator" / "hooks" / "scripts"
    for name in ("real.py", "_hook_venv_inject.py", "_hook_boot.py"):
        (scripts / name).write_text("import sys\nsys.exit(0)\n")
    hooks_json = checkout / "coordinator" / "hooks" / "hooks.json"
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")
    _install_real_launcher(checkout)

    result = _run_doctor(checkout, "--fix")

    assert "Traceback" not in result.stderr, result.stderr
    hook = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook["command"] == "python3"
    assert "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py" in hook["args"]

    after = _run_doctor(checkout)
    assert "BROKEN" not in after.stdout, after.stdout
    # pytest's per-test tmp dir is named after this test ("..._a_bare_registra0"), and the doctor echoes paths
    scrubbed = after.stdout.replace(checkout.parent.name, "<tmp>")
    assert "bare" not in scrubbed.lower(), "the doctor must read back its own repair as wrapped"


def test_legacy_form_survives_windows_path_separators(monkeypatch):
    """Windows is first-class here, so the legacy single-string extractor may
    not depend on POSIX escape semantics. Under `shlex.split`'s POSIX mode every
    backslash in a native path is eaten, the resulting path stats absent, and
    the layer reports a registration broken that is in fact fine — a false RED,
    the mirror of the false GREEN this whole family exists to prevent.

    Driven in-process rather than through the CLI: the defect is keyed on
    `os.name`, and the point is to exercise the `nt` branch from a POSIX box.
    """
    from coordinator_core.ops import doctor

    native = "<drive>:\\hooks\\scripts\\sessionstart-dispatch.py"
    hook = {"type": "command", "command": f"python3 {native}"}

    monkeypatch.setattr(doctor.os, "name", "nt")
    argv = doctor._hook_argv(hook)

    assert argv == ["python3", native], argv
    assert doctor._extract_script_path(argv) == native


def test_legacy_form_strips_quotes_from_a_path_containing_spaces(monkeypatch):
    """`posix=False` is what preserves the separators, but it also hands back
    the surrounding quotes — so the quote-stripping is load-bearing, not
    cosmetic: an unstripped token stats as a path beginning with `\"`."""
    from coordinator_core.ops import doctor

    native = "<drive>:\\Program Files\\hooks\\dispatch.py"
    hook = {"type": "command", "command": f'python3 "{native}"'}

    monkeypatch.setattr(doctor.os, "name", "nt")
    argv = doctor._hook_argv(hook)

    assert doctor._extract_script_path(argv) == native


@pytest.mark.parametrize(
    "interpreter",
    [
        "<drive>:\\Users\\u\\AppData\\Local\\Programs\\Python\\Python313\\python3.EXE",
        "<drive>:/Users/u/AppData/Local/Programs/Python/Python313/python.exe",
        "/usr/bin/python3",
        "python3",
    ],
    ids=["windows-backslash-EXE", "windows-forward-exe", "posix-absolute", "bare"],
)
def test_an_absolute_interpreter_path_is_understood(interpreter):
    """A registration is recognised by the interpreter's BASENAME, not by the
    whole argv[0] token.

    Observed 2026-08-26 on a healthy box: a live example-game-repo hook registered as
    `<...>\\Python313\\python3.EXE <script>.py` — firing on every tool call —
    was reported `broken: command shape not understood`, because the gate
    compared argv[0] against the bare names only. Windows is first-class here
    and an absolute interpreter path is its ORDINARY shape, so the bare-name
    case is the exception, not the rule.

    The cost of getting this wrong is not one wrong line: a checker that calls
    a working registration broken is the finding a reader learns to scroll
    past, and the true finding then arrives into an audience that has stopped
    reading it.
    """
    from coordinator_core.ops import doctor

    script = "/plugins/x/hooks/scripts/nudge.py"
    assert doctor._extract_script_path([interpreter, script]) == script


def test_an_http_hook_is_not_a_broken_command(checkout: Path):
    """A `type: "http"` registration has no script path BY CONSTRUCTION, so the
    command layer has nothing to say about it and must stay quiet.

    Observed 2026-08-26: the live PreToolUse fan-in is an http entry pointing at
    the warm engine, and this layer reported it `broken: command shape not
    understood` — the warm entrypoint, working, called broken on a healthy box.
    The layer still SAYS it audited nothing rather than returning a bare `ok`;
    "nothing to check" and "everything checks out" must not print the same.
    """
    from coordinator_core.ops import doctor

    hooks_dir = checkout / "coordinator" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "http",
                                    "url": "http://127.0.0.1:47623/hook",
                                    "timeout": 15,
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    status, findings, present = doctor._check_one_hooks_doc(
        hooks_dir / "hooks.json", str(checkout), "hooks.json"
    )

    assert present is True
    assert status == "ok", [f.message for f in findings]
    assert not [f for f in findings if f.severity == "broken"]
    assert any("non-command" in f.message for f in findings), [f.message for f in findings]


def test_an_http_hook_does_not_swallow_a_broken_sibling_command(checkout: Path):
    """The `continue` that skips a non-command entry lives mid-loop, right
    next to the `total`/`bare` counters — the exact shape that silently
    swallows a sibling finding if a future edit reorders those counters. A
    matcher block carrying one `type: "http"` entry AND one genuinely broken
    `command` entry must still report `broken` with the broken finding
    present; the http entry must not short-circuit or miscount its sibling.

    """
    from coordinator_core.ops import doctor

    hooks_dir = checkout / "coordinator" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "http",
                                    "url": "http://127.0.0.1:47623/hook",
                                    "timeout": 15,
                                },
                                {
                                    "type": "command",
                                    "command": "python3 /plugins/x/hooks/scripts/missing.py",
                                },
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    status, findings, present = doctor._check_one_hooks_doc(
        hooks_dir / "hooks.json", str(checkout), "hooks.json"
    )

    assert present is True
    assert status == "broken", [f.message for f in findings]
    broken = [f for f in findings if f.severity == "broken"]
    assert broken, [f.message for f in findings]
    assert any("missing on disk" in f.message for f in broken), [f.message for f in findings]


def test_a_typo_type_with_zero_real_commands_is_broken_not_ok(checkout: Path):
    """The `total == 0` branch, hit with a broken finding already sitting in
    `findings` and no counted command registrations at all. A doc whose ONLY
    entry is a `command`-shaped hook with a misspelled `type` (e.g.
    `"Command"`) never increments `total` — it falls into the unrecognized-type
    branch above the `total` counter — so this is the one case that reaches
    `total == 0` carrying a `broken` finding with zero non-command entries
    either. Must still report `broken`, never the bare `ok` the `total == 0`
    early-return would otherwise take.

    """
    from coordinator_core.ops import doctor

    hooks_dir = checkout / "coordinator" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "Command",
                                    "command": "python3 /plugins/x/hooks/scripts/nudge.py",
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    status, findings, present = doctor._check_one_hooks_doc(
        hooks_dir / "hooks.json", str(checkout), "hooks.json"
    )

    assert present is True
    assert status == "broken", [f.message for f in findings]
    broken = [f for f in findings if f.severity == "broken"]
    assert broken, [f.message for f in findings]
    assert any("unrecognized hook type" in f.message for f in broken), [f.message for f in findings]


def test_a_non_python_interpreter_is_still_not_understood():
    """Negative half, so the basename match does not become "accept anything":
    only python/python3 reduce to a script path. A node or sh registration is
    genuinely a shape this layer does not read, and must keep saying so."""
    from coordinator_core.ops import doctor

    assert doctor._extract_script_path(["/usr/bin/node", "hook.py"]) is None
    assert doctor._extract_script_path(["<drive>:\\tools\\pythonish.exe", "hook.py"]) is None


def test_reports_rather_than_raises_on_an_unreadable_hooks_document(checkout: Path):
    """A layer it cannot evaluate must say so. Absence of a check must never be
    indistinguishable from the check passing — that is the pathology the whole plan is
    about."""
    hooks_dir = checkout / "coordinator" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text("{ not valid json")

    result = _run_doctor(checkout)

    assert result.returncode == 1, result.stdout
    assert "Traceback" not in result.stderr, "must report, not crash: " + result.stderr


def _make_flat_mirror(root: Path) -> None:
    """The published flat mirror: the repo root IS the coordinator content root,
    gated by its own plugin manifest, with no `coordinator/` segment anywhere.
    A container registers this layout, and the doctor reported every layer that
    reads DoE content BROKEN against it while the content sat plainly on disk."""
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "coordinator-claude"}\n')
    (root / "hooks" / "scripts").mkdir(parents=True, exist_ok=True)


def _write_flat_hooks(root: Path, command: str) -> None:
    (root / "hooks" / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
                {"type": "command", "command": command}]}]}},
            indent=2,
        )
    )


def test_flat_mirror_hooks_json_is_found_and_checked(tmp_path: Path):
    root = tmp_path / "coordinator-claude"
    _make_flat_mirror(root)
    _write_flat_hooks(root, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/deleted-by-a-peer.py")

    result = _run_doctor(root)

    assert "deleted-by-a-peer.py" in result.stdout, result.stdout
    assert "cannot check" not in result.stdout, result.stdout


def test_flat_mirror_healthy_registration_is_quiet(tmp_path: Path):
    root = tmp_path / "coordinator-claude"
    _make_flat_mirror(root)
    (root / "hooks" / "scripts" / "real.py").write_text("import sys\nsys.exit(0)\n")
    _write_flat_hooks(root, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")

    result = _run_doctor(root)

    assert "registered script missing" not in result.stdout, result.stdout
    assert "partial checkout" not in result.stdout, result.stdout


def test_bare_directory_is_still_not_a_content_root(tmp_path: Path):
    root = tmp_path / "not-a-clone"
    root.mkdir()

    result = _run_doctor(root)

    assert result.returncode == 1, result.stdout
    assert "BROKEN" in result.stdout
    assert "partial checkout" in result.stdout, result.stdout


# ---------------------------------------------------------------------------
# P105-C5 — resolve-agent-klabauter shim freshness (Layer 6)
#
# Driven in-process (direct calls to `_check_shim_freshness`/`run_doctor`),
# not through the CLI subprocess: the seam under test is a pure filesystem
# compare with no hook-registration document to fixture, and every other
# in-process test in this file (`test_legacy_form_survives_windows_path_
# separators` etc.) uses the same pattern for exactly that reason.
# ---------------------------------------------------------------------------


def _fresh_source_tree(tmp_path: Path, body: str = "print('source')\n") -> Path:
    root = tmp_path / "agent-klabauter-source"
    (root / "coordinator_core").mkdir(parents=True)
    shim_dir = root / "coordinator" / "lib" / "resolve-agent-klabauter"
    shim_dir.mkdir(parents=True)
    (shim_dir / "_resolve_agent_klabauter.py").write_text(body, encoding="utf-8")
    return root


def _install_shim(settings_home: Path, body: str) -> Path:
    bin_dir = settings_home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "_resolve_agent_klabauter.py"
    shim.write_text(body, encoding="utf-8")
    return shim


def test_shim_freshness_identical_is_ok_and_silent(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    source_root = _fresh_source_tree(tmp_path)
    settings_home = tmp_path / "settings-home"
    _install_shim(settings_home, "print('source')\n")
    # No compat mirror on this box.
    monkeypatch.setenv("HOME", str(tmp_path / "no-compat-mirror-home"))

    import coordinator_core.engine_root as engine_root_mod
    monkeypatch.setattr(engine_root_mod, "coordinator_engine_root", lambda: str(source_root))
    import coordinator_core._settings_home as settings_home_mod
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home)

    layer = doctor._check_shim_freshness()

    assert layer.status == "ok", layer.findings
    assert layer.findings == []


def test_shim_freshness_content_differs_is_broken_with_remediation(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    source_root = _fresh_source_tree(tmp_path, body="print('source-v2')\n")
    settings_home = tmp_path / "settings-home"
    _install_shim(settings_home, "print('stale-installed-shim')\n")
    monkeypatch.setenv("HOME", str(tmp_path / "no-compat-mirror-home"))

    import coordinator_core.engine_root as engine_root_mod
    monkeypatch.setattr(engine_root_mod, "coordinator_engine_root", lambda: str(source_root))
    import coordinator_core._settings_home as settings_home_mod
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home)

    layer = doctor._check_shim_freshness()

    assert layer.status == "broken"
    assert len(layer.findings) == 1
    msg = layer.findings[0].message
    assert "content-differs" in msg
    assert f"{source_root}/scripts/setup.py" in msg


def test_shim_freshness_no_installed_shim_is_unknown(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    source_root = _fresh_source_tree(tmp_path)
    settings_home = tmp_path / "settings-home-empty"
    monkeypatch.setenv("HOME", str(tmp_path / "no-compat-mirror-home"))

    import coordinator_core.engine_root as engine_root_mod
    monkeypatch.setattr(engine_root_mod, "coordinator_engine_root", lambda: str(source_root))
    import coordinator_core._settings_home as settings_home_mod
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home)

    layer = doctor._check_shim_freshness()

    assert layer.status == "unknown"
    assert "no installed" in layer.findings[0].message


def test_shim_freshness_unresolvable_source_is_unknown(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    import coordinator_core.engine_root as engine_root_mod

    def _raise():
        raise RuntimeError("cannot resolve AGENT_KLABAUTER_ROOT")

    monkeypatch.setattr(engine_root_mod, "coordinator_engine_root", _raise)

    layer = doctor._check_shim_freshness()

    assert layer.status == "unknown"
    assert "did not resolve" in layer.findings[0].message


def test_shim_freshness_fix_does_not_touch_the_shim(tmp_path: Path, monkeypatch):
    """DETECT-ONLY: `run_doctor(fix=True)` must not rewrite the installed
    shim even when this layer reports it BROKEN."""
    from coordinator_core.ops import doctor

    source_root = _fresh_source_tree(tmp_path, body="print('source-v2')\n")
    settings_home = tmp_path / "settings-home"
    stale_body = "print('stale-installed-shim')\n"
    shim = _install_shim(settings_home, stale_body)
    monkeypatch.setenv("HOME", str(tmp_path / "no-compat-mirror-home"))

    import coordinator_core.engine_root as engine_root_mod
    monkeypatch.setattr(engine_root_mod, "coordinator_engine_root", lambda: str(source_root))
    import coordinator_core._settings_home as settings_home_mod
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: settings_home)

    report, fix_report = doctor.run_doctor(fix=True)

    shim_layer = next(l for l in report.layers if l.name == "Resolve-agent-klabauter shim freshness")
    assert shim_layer.status == "broken"
    assert shim.read_text(encoding="utf-8") == stale_body
    assert not any("_resolve_agent_klabauter" in line for line in fix_report)


def test_a_healthy_install_exits_zero_and_a_double_delivered_hook_exits_one(checkout: Path):
    script = checkout / "coordinator" / "hooks" / "scripts" / "real.py"
    script.write_text("import sys\nsys.exit(0)\n")
    _write_hooks(checkout, "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/real.py")
    healthy = _run_doctor(checkout)
    assert healthy.returncode == 0, healthy.stdout

    config = checkout.parent / "config"
    hook = {"type": "command", "command": f"python3 {script}"}
    (config / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [hook]}]}}))
    doubled = subprocess.run(
        [sys.executable, str(_DOCTOR)], capture_output=True, text=True, creationflags=_NO_WINDOW,
        env=dict(
            os.environ,
            MACHINE_LOCAL_REPOS_CONTENT_ROOT=str(checkout),
            REPO_PROJECT_MAKIMA=str(_AGENT_KLABAUTER_ROOT),
            COORDINATOR_ENGINE_ROOT=str(_AGENT_KLABAUTER_ROOT),
            COORDINATOR_SETTINGS_HOME=str(checkout.parent / "settings-home"),
            CLAUDE_PLUGIN_ROOT=str(checkout / "coordinator"),
            MACHINE_LOCAL_REGISTRY_DIR=str(checkout.parent / "settings-home" / "machine-local"),
            CLAUDE_CONFIG_DIR=str(config),
        ),
    )
    assert doubled.returncode == 1, doubled.stdout
    assert "[BROKEN ] Hook delivery is not duplicated" in doubled.stdout


def test_run_doctor_appends_the_boot_banner_layers_after_the_eight_existing(monkeypatch):
    from coordinator_core.ops import doctor
    from coordinator_core.ops import doctor_boot_banners as banners

    sentinel = [doctor.Layer("boot-a", "ok", []), doctor.Layer("boot-b", "ok", [])]
    monkeypatch.setattr(banners, "boot_banner_layers", lambda config_dir: sentinel)
    report, _ = doctor.run_doctor()
    assert report.layers[-3:-1] == sentinel
    assert report.layers[-1].name == "Kept blobs are in the object store"


def test_run_doctor_lists_a_seeded_codex_hook_failure_receipt(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    receipts = tmp_path / "hook-receipts" / "codex"
    receipts.mkdir(parents=True)
    (receipts / "20261203T221000Z-PreCompact-9.json").write_text(
        json.dumps({"event": "PreCompact", "exit_code": 42, "ts": "2026-12-03T22:10:00Z"}), encoding="utf-8")
    report, _ = doctor.run_doctor()
    layer = next(l for l in report.layers if l.name == "Codex hook failure receipts")
    assert layer.status == "ok"
    assert "event=PreCompact" in layer.findings[0].message and "exit=42" in layer.findings[0].message
    assert "Codex hook failure receipts" in doctor.render_report(report, [])


def test_armed_kill_switch_stays_ok_and_reports_the_boot_banners_full_detail(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor
    from coordinator_core.ops.session.guard_settings_integrity import (
        evaluate_hooks_kill_switch_full_detail,
    )

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / doctor._HOOKS_DISABLED_MARKER_NAME).write_text("armed\n")
    layer = doctor._check_kill_switch_marker()
    assert layer.status == "ok"
    assert [f.message for f in layer.findings] == [evaluate_hooks_kill_switch_full_detail(tmp_path)]
    assert layer.findings[0].message.strip()


def _point_settings_home(monkeypatch, home: Path) -> None:
    import coordinator_core._settings_home as settings_home_mod

    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: home)


def test_box_identity_layer_broken_without_box_json_and_names_remediation(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    _point_settings_home(monkeypatch, tmp_path)
    layer = doctor._check_box_identity()

    assert layer.status == "broken"
    assert doctor.BOX_IDENTITY_REMEDIATION in layer.findings[0].message
    assert not (tmp_path / "state" / "group-em" / "box.json").exists()


def test_box_identity_layer_ok_with_valid_box_json(tmp_path: Path, monkeypatch):
    from coordinator_core.group_em.box_registry import ensure_identity
    from coordinator_core.ops import doctor

    ensure_identity(tmp_path)
    _point_settings_home(monkeypatch, tmp_path)

    assert doctor._check_box_identity().status == "ok"


def test_box_identity_layer_broken_on_malformed_box_json(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    path = tmp_path / "state" / "group-em" / "box.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"box_id": "bad id!"}')
    _point_settings_home(monkeypatch, tmp_path)

    assert doctor._check_box_identity().status == "broken"


def test_fix_box_identity_mints_once_and_never_rewrites(tmp_path: Path, monkeypatch):
    from coordinator_core.group_em.box_registry import local_box_id
    from coordinator_core.ops import doctor

    _point_settings_home(monkeypatch, tmp_path)
    report: list = []
    doctor._fix_box_identity(report)
    minted = local_box_id(tmp_path)

    assert minted.startswith("box-") and len(minted) == 12
    assert doctor._check_box_identity().status == "ok"

    doctor._fix_box_identity(report)
    assert local_box_id(tmp_path) == minted
    assert "left as is" in report[-1]


def test_run_doctor_fix_mints_identity_and_next_run_reports_ok(tmp_path: Path, monkeypatch):
    from coordinator_core.group_em.box_registry import local_box_id
    from coordinator_core.ops import doctor

    _point_settings_home(monkeypatch, tmp_path)
    report, _ = doctor.run_doctor(fix=True)
    first = next(l for l in report.layers if l.name == "Box identity (box.json)")
    assert first.status == "broken"
    assert not report.all_ok

    report2, _ = doctor.run_doctor(fix=False)
    second = next(l for l in report2.layers if l.name == "Box identity (box.json)")
    assert second.status == "ok"
    assert local_box_id(tmp_path).startswith("box-")


_LEGACY_NAME = ".coordinator-claude-settings"
_NEW_NAME = ".agent-coordinator-settings"
_SETTINGS_NAME_LAYER = "Settings home name"


def _box_home(tmp_path: Path, monkeypatch, *, legacy: bool, new: bool) -> Path:
    home = tmp_path / "boxhome"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    for flag, name in ((legacy, _LEGACY_NAME), (new, _NEW_NAME)):
        if flag:
            (home / name).mkdir()
            (home / name / "marker").write_text("x")
    return home


def _snapshot(root: Path) -> list:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_settings_home_layer_reports_an_unmoved_legacy_directory_and_the_command(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    home = _box_home(tmp_path, monkeypatch, legacy=True, new=False)
    before = _snapshot(home)

    layer = doctor._check_settings_home_unmoved()

    assert layer.status == "ok"
    [finding] = layer.findings
    assert finding.severity == "info"
    assert str(home / _LEGACY_NAME) in finding.message
    assert "-m coordinator_core.install.settings_home_cutover check" in finding.message
    assert "-m coordinator_core.install.settings_home_cutover apply" in finding.message
    assert _snapshot(home) == before


def test_settings_home_layer_reports_content_beside_the_new_directory_without_a_move_command(
    tmp_path: Path, monkeypatch
):
    from coordinator_core.ops import doctor

    _box_home(tmp_path, monkeypatch, legacy=True, new=True)

    [finding] = doctor._check_settings_home_unmoved().findings

    assert "beside" in finding.message
    assert "settings_home_cutover apply" not in finding.message


@pytest.mark.parametrize("legacy,new", [(False, True), (False, False)])
def test_settings_home_layer_is_silent_when_nothing_is_unmoved(tmp_path: Path, monkeypatch, legacy, new):
    from coordinator_core.ops import doctor

    _box_home(tmp_path, monkeypatch, legacy=legacy, new=new)

    layer = doctor._check_settings_home_unmoved()

    assert layer.status == "ok" and layer.findings == []


def test_run_doctor_fix_moves_nothing_and_still_reports_the_unmoved_directory(tmp_path: Path, monkeypatch):
    from coordinator_core.ops import doctor

    home = _box_home(tmp_path, monkeypatch, legacy=True, new=False)
    _point_settings_home(monkeypatch, tmp_path / "other-settings")
    monkeypatch.setattr(doctor, "_fix_bare_hook_commands", lambda fix_report: None)
    monkeypatch.setattr(doctor, "_fix_stale_hook_generations", lambda fix_report: None)
    before = _snapshot(home)

    report, _ = doctor.run_doctor(fix=True)

    layer = next(l for l in report.layers if l.name == _SETTINGS_NAME_LAYER)
    assert layer.findings and str(home / _LEGACY_NAME) in layer.findings[0].message
    assert _snapshot(home) == before
    assert not (home / _NEW_NAME).exists()
