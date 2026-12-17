"""Synthetic-tree tests for _session_census."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards._heavy_admission_contract import ProcRow
from coordinator_core.bash_guards._session_census import heavy_roots, resolve_anchor, session_census


class _Prims:
    def __init__(self, rows):
        self._rows = rows

    def snapshot(self):
        return self._rows

    def alive(self, pid, ctime):
        return True

    def creation_time(self, pid):
        return None

    def parent(self, pid):
        return None

    def image_name(self, pid):
        return None


def R(pid, ppid, ctime, name):
    return ProcRow(pid, ppid, ctime, name)


def test_chain_through_wrappers_finds_claude():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash.exe"), R(3, 2, 30, "cmd.exe"),
            R(4, 3, 40, "pwsh.exe"), R(5, 4, 50, "python.exe")]
    a = resolve_anchor({"pid": 5}, _Prims(rows))
    assert a is not None and a.pid == 1


def test_nested_claude_is_nearest_anchor():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash"), R(3, 2, 30, "claude"),
            R(4, 3, 40, "python")]
    assert resolve_anchor({"pid": 4}, _Prims(rows)).pid == 3


def test_pid_reuse_hop_fails_closed():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 99, "bash"), R(3, 2, 30, "python")]
    assert resolve_anchor({"pid": 3}, _Prims(rows)) is None


@pytest.fixture
def linux_fallback(monkeypatch):
    from coordinator_core.bash_guards import _session_census as census

    monkeypatch.setattr(census, "_reparent_fallback_enabled", lambda: True)


def _reparented(*extra):
    # the background shell double-forked: the hook (4) hangs off init, not off claude (2)
    return [R(1, 0, 1, "systemd"), R(2, 1, 10, "claude"), R(3, 2, 20, "bash"),
            R(4, 1, 30, "python3"), *extra]


def test_reparented_background_hook_reaches_its_claude_on_linux(linux_fallback):
    assert resolve_anchor({"pid": 4}, _Prims(_reparented())).pid == 2


def test_reparented_hook_is_not_anchored_off_linux(monkeypatch):
    from coordinator_core.bash_guards import _session_census as census

    monkeypatch.setattr(census, "_reparent_fallback_enabled", lambda: False)
    assert resolve_anchor({"pid": 4}, _Prims(_reparented())) is None


def test_reparented_hook_with_two_session_hosts_is_ambiguous(linux_fallback):
    rows = _reparented(R(5, 1, 12, "claude"))
    assert resolve_anchor({"pid": 4}, _Prims(rows)) is None


def test_reparented_hook_with_no_session_host_has_no_anchor(linux_fallback):
    rows = [R(1, 0, 1, "systemd"), R(4, 1, 30, "python3")]
    assert resolve_anchor({"pid": 4}, _Prims(rows)) is None


def test_session_host_younger_than_the_reparented_hook_is_not_its_anchor(linux_fallback):
    rows = [R(1, 0, 1, "systemd"), R(4, 1, 30, "python3"), R(2, 1, 40, "claude")]
    assert resolve_anchor({"pid": 4}, _Prims(rows)) is None


def test_pid_reuse_stays_none_with_the_linux_fallback(linux_fallback):
    rows = [R(1, 0, 10, "claude"), R(2, 1, 99, "bash"), R(3, 2, 30, "python")]
    assert resolve_anchor({"pid": 3}, _Prims(rows)) is None


def test_unresolvable_anchor_inputs():
    rows = [R(1, 0, 10, "systemd"), R(2, 1, 20, "python")]
    p = _Prims(rows)
    assert resolve_anchor({"pid": 2}, p) is None
    assert resolve_anchor({}, p) is None
    assert resolve_anchor({"pid": "x"}, p) is None
    assert resolve_anchor({"pid": 77}, p) is None
    assert resolve_anchor({"pid": 2}, _Prims(None)) is None


def test_census_counts_heavy_and_shells_and_stops_at_nested_claude():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash"), R(3, 2, 30, "node.exe"),
            R(4, 1, 25, "pwsh"), R(5, 4, 26, "claude.exe"), R(6, 5, 40, "node.exe"),
            R(7, 1, 27, "conhost.exe")]
    p = _Prims(rows)
    c = session_census(rows[0], p)
    assert [r.pid for r in c.heavy] == [3]
    assert sorted(r.pid for r in c.shells) == [2, 4]


def test_mcp_and_language_servers_are_never_counted():
    # The live Windows shape: cmd-wrapped MCP, a native MCP exe, an LSP, and the Bash tool shell.
    rows = [R(1, 0, 10, "claude.exe"),
            R(2, 1, 11, "cmd.exe"), R(3, 2, 12, "node.exe"), R(4, 3, 13, "cmd.exe"), R(5, 4, 14, "node.exe"),
            R(6, 1, 15, "notebooklm-mcp.exe"), R(7, 6, 16, "python.exe"),
            R(8, 1, 17, "pyright-langserver.exe"), R(9, 8, 18, "python.exe"), R(10, 9, 19, "node.exe"),
            R(11, 1, 20, "node.exe"),
            R(12, 1, 21, "bash.exe"), R(13, 12, 22, "bash.exe"), R(14, 13, 23, "node.exe")]
    c = session_census(rows[0], _Prims(rows))
    assert [r.pid for r in c.heavy] == [14]
    assert [r.pid for r in c.shells] == [12]


def test_an_orphan_is_not_charged_to_the_session():
    rows = [R(1, 0, 10, "claude.exe"), R(8, 999, 50, "vitest"), R(9, 999, 5, "node"),
            R(10, 999, 60, "notepad")]
    c = session_census(rows[0], _Prims(rows))
    assert c.heavy == ()


def test_reused_pid_child_not_descended():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash"), R(3, 2, 15, "node")]
    c = session_census(rows[0], _Prims(rows))
    assert c.heavy == ()


def test_exclude_pids_drops_own_wrapper():
    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash"), R(3, 1, 21, "bash")]
    c = session_census(rows[0], _Prims(rows), exclude_pids={2})
    assert [r.pid for r in c.shells] == [3]


def test_unreadable_snapshot_returns_none():
    assert session_census(R(1, 0, 10, "claude"), _Prims(None)) is None


def test_orphan_trees_finds_a_fork_stub_orphan_holding_a_heavy_image():
    # The live Windows shape: the tool command's root bash has a parent (the fork stub) that exited.
    from coordinator_core.bash_guards._session_census import orphan_trees

    rows = [R(1, 0, 10, "claude.exe"), R(12, 999, 50, "bash.exe"), R(13, 12, 51, "bash.exe"),
            R(14, 13, 52, "node.exe"), R(15, 14, 53, "cmd.exe"), R(16, 15, 54, "node.exe"),
            R(20, 998, 60, "bash.exe"), R(21, 20, 61, "grep.exe")]
    trees = orphan_trees(rows, since_ctime=40)
    assert [t.root.pid for t in trees] == [12]
    assert trees[0].lead == "node"
    assert sorted(r.pid for r in trees[0].heavy) == [14, 16]


def test_orphan_trees_ignores_roots_older_than_since_and_live_parented_rows():
    from coordinator_core.bash_guards._session_census import orphan_trees

    rows = [R(1, 0, 10, "claude.exe"), R(2, 1, 20, "bash"), R(3, 2, 30, "node"), R(12, 999, 5, "node")]
    assert orphan_trees(rows, since_ctime=8) == []


def test_a_reused_pid_parent_makes_its_child_an_orphan():
    from coordinator_core.bash_guards._session_census import orphan_trees

    rows = [R(7, 0, 90, "explorer.exe"), R(8, 7, 50, "node.exe")]
    assert [t.root.pid for t in orphan_trees(rows, since_ctime=0)] == [8]


def test_claimed_heavy_counts_one_command_per_tree():
    from coordinator_core.bash_guards._session_census import claimed_heavy

    rows = [R(12, 999, 50, "bash.exe"), R(14, 12, 52, "node.exe"), R(16, 14, 54, "node.exe")]
    assert [r.pid for r in claimed_heavy(rows, {(12, 50)})] == [14]
    assert claimed_heavy(rows, set()) == []


def test_one_command_chain_counts_once():
    # pnpm -> tsx cli (node) -> node: one command, three heavy images.
    rows = [
        R(1, 0, 1, "claude"), R(2, 1, 2, "bash"),
        R(3, 2, 3, "pnpm"), R(4, 3, 4, "node"), R(5, 4, 5, "node"),
    ]
    assert [r.pid for r in heavy_roots(rows[2:], rows)] == [3]


def test_two_commands_count_twice():
    rows = [
        R(1, 0, 1, "claude"), R(2, 1, 2, "bash"), R(6, 1, 6, "bash"),
        R(3, 2, 3, "pnpm"), R(4, 3, 4, "node"), R(7, 6, 7, "vitest"),
    ]
    assert sorted(r.pid for r in heavy_roots([rows[3], rows[4], rows[5]], rows)) == [3, 7]


def test_a_heavy_launcher_above_the_anchor_does_not_zero_the_count():
    # npx -> claude -> bash -> pnpm -> node: the launcher is not part of the session.
    rows = [
        R(1, 0, 1, "npx"), R(2, 1, 2, "claude"), R(3, 2, 3, "bash"),
        R(4, 3, 4, "pnpm"), R(5, 4, 5, "node"),
    ]
    heavy = [rows[0]] + rows[3:]
    assert [r.pid for r in heavy_roots(heavy, rows)] == [1]
    assert sorted(r.pid for r in heavy_roots(heavy, rows, anchor_pid=2)) == [1, 4]


class _AlivePrims(_Prims):
    def __init__(self, live):
        super().__init__([])
        self._live = set(live)

    def alive(self, pid, ctime):
        return pid in self._live


def test_live_heavy_commands_drops_dead_roots_and_light_pollers():
    from coordinator_core.bash_guards._session_census import live_heavy_commands

    dead, poller, real = R(1, 0, 1, "python"), R(2, 0, 2, "python"), R(3, 0, 3, "python")
    lines = {1: "python a.py", 2: "python scratch/pr_watch.py 5", 3: "python -m pytest"}
    out = live_heavy_commands([dead, poller, real], _AlivePrims({2, 3}), lines.get)
    assert out == [real]


def test_light_script_match_is_python_only_and_unreadable_counts_heavy():
    from coordinator_core.bash_guards._session_census import live_heavy_commands

    node = R(1, 0, 1, "node")
    py = R(2, 0, 2, "python")
    out = live_heavy_commands([node, py], _AlivePrims({1, 2}), lambda pid: "x pr_watch.py" if pid == 1 else None)
    assert out == [node, py]


def test_command_line_reads_this_process():
    import os
    import sys

    from coordinator_core.bash_guards._session_census import command_line

    if sys.platform not in ("win32",) and not sys.platform.startswith("linux"):
        return
    line = command_line(os.getpid())
    assert line and ("python" in line.lower() or "pytest" in line.lower())


def test_codex_anchors_tool_shell_and_owns_its_heavy_processes():
    rows = [R(1, 0, 10, "codex.exe"), R(2, 1, 20, "pwsh.exe"),
            R(3, 2, 30, "python.exe"), R(4, 2, 31, "codex.exe"),
            R(5, 4, 40, "pwsh.exe"), R(6, 5, 50, "python.exe")]
    p = _Prims(rows)
    assert resolve_anchor({"pid": 3}, p) == rows[0]
    assert resolve_anchor({"pid": 6}, p) == rows[3]
    assert [row.pid for row in session_census(rows[0], p).heavy] == [3]


def test_codex_helper_image_is_not_a_session_anchor():
    from coordinator_core.bash_guards._session_census import _is_claude

    rows = [R(1, 0, 10, "codex-windows-sandbox-service.exe"), R(2, 1, 20, "pwsh.exe")]
    assert resolve_anchor({"pid": 2}, _Prims(rows)) is None
    assert _is_claude("codex.exe")
    assert _is_claude("codex-aarch64-apple-darwin")
    assert not _is_claude("codex-windows-sandbox-service.exe")
    assert not _is_claude("codex-helper")
    triple = [R(1, 0, 10, "codex-aarch64-apple-darwin"), R(2, 1, 20, "bash")]
    assert resolve_anchor({"pid": 2}, _Prims(triple)).pid == 1


def test_grok_binary_anchors_its_shell_and_not_the_launcher():
    rows = [R(1, 0, 10, "grok-coordinator"), R(2, 1, 20, "Python"),
            R(3, 2, 30, "grok-1.0.92-macos-aarch64"), R(4, 3, 40, "bash"),
            R(5, 4, 50, "Python")]
    p = _Prims(rows)
    assert resolve_anchor({"pid": 5}, p) == rows[2]
    assert [row.pid for row in session_census(rows[2], p).heavy] == [5]


def test_plain_grok_image_is_a_session_anchor():
    rows = [R(1, 0, 10, "grok.exe"), R(2, 1, 20, "bash.exe"), R(3, 2, 30, "python.exe")]
    assert resolve_anchor({"pid": 3}, _Prims(rows)).pid == 1


def test_a_later_grok_version_is_still_the_anchor():
    rows = [R(1, 0, 10, "grok-9.0.1-linux-x64"), R(2, 1, 20, "bash"), R(3, 2, 30, "python")]
    assert resolve_anchor({"pid": 3}, _Prims(rows)).pid == 1


def test_grok_launcher_and_helper_are_not_session_anchors():
    assert resolve_anchor(
        {"pid": 2}, _Prims([R(1, 0, 10, "grok-coordinator"), R(2, 1, 20, "bash")])
    ) is None
    assert resolve_anchor(
        {"pid": 2}, _Prims([R(1, 0, 10, "grok-helper"), R(2, 1, 20, "bash")])
    ) is None


@pytest.mark.parametrize("image", ["muse", "muse.exe", "muse-bin-1.4.25", "muse-bin", "vibe", "vibe.exe", "vibe-rs"])
def test_muse_and_vibe_images_anchor_a_guarded_command(image):
    rows = [R(1, 0, 10, image), R(2, 1, 20, "bash"), R(3, 2, 30, "node")]
    p = _Prims(rows)
    assert resolve_anchor({"pid": 3}, p).pid == 1
    assert [r.pid for r in session_census(rows[0], p).heavy] == [3]


@pytest.mark.parametrize("image", ["muse-coordinator", "vibe-coordinator", "museum", "vibe-helper", "python", "python3"])
def test_launchers_and_lookalikes_are_not_session_hosts(image):
    rows = [R(1, 0, 10, image), R(2, 1, 20, "bash"), R(3, 2, 30, "node")]
    assert resolve_anchor({"pid": 3}, _Prims(rows)) is None
