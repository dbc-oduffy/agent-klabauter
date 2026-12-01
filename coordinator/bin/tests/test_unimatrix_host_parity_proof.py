"""unimatrix-host-parity-proof: VT screen on byte fixtures, roster parsing, and the five checks against a scripted host."""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "unimatrix-host-parity-proof.py"
spec = importlib.util.spec_from_file_location("unimatrix_host_parity_proof", BIN)
hp = importlib.util.module_from_spec(spec)
sys.modules["unimatrix_host_parity_proof"] = hp
spec.loader.exec_module(hp)

NAME = "vibe-8f3a2c10"
SKILL_DESC = "Absorb every branch by true merge, then prune."


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class ScriptedHost:
    """A stand-in TUI: chrome with the name on the bottom row, answers by prompt shape."""

    def __init__(self, clock, name=NAME, chrome=True, knows=True, skills=("consolidate-git", "pickup", "sizing"),
                 replies=True, bar_row=hp.ROWS, title_name=False, lose_bar_on_scroll=False):
        self.clock, self.name, self.chrome, self.knows = clock, name, chrome, knows
        self.skills, self.replies = skills, replies
        self.bar_row, self.lose_bar_on_scroll, self.bar_lost = bar_row, lose_bar_on_scroll, False
        self.typed, self.reaped, self.turns = "", False, 0
        title = name if title_name else "Vibe"
        self.out = [f"\x1b[2J\x1b[H\x1b]0;{title}\x07> \r\n".encode()]
        self.out.append(self._status())

    def _status(self):
        if not self.chrome or self.bar_lost:
            return b""
        return (f"\x1b7\x1b[{self.bar_row};1H\x1b[2K{self.name} ctx {self.turns}% ~$0.0{self.turns}\x1b8"
                .encode())

    def read(self, timeout):
        if self.out:
            return self.out.pop(0)
        self.clock.t += timeout
        return b""

    def write(self, data):
        if data in (hp.PAGE_UP, hp.PAGE_DOWN):
            if self.lose_bar_on_scroll:
                self.bar_lost = True
                self.out.append(f"\x1b7\x1b[{self.bar_row};1H\x1b[2K\x1b8".encode())
            return
        if data == b"\r":
            self._answer(self.typed)
            self.typed = ""
        else:
            self.typed += data.decode()
            self.out.append(data)

    def _answer(self, text):
        self.turns += 1
        if "own Unimatrix session name" in text:
            reply = self.name if self.knows else "I do not have a session name"
        elif "List the name of every skill" in text:
            reply = "\r\n".join(self.skills)
        elif "Invoke the consolidate-git" in text:
            reply = SKILL_DESC
        elif "Print the numbers" in text:
            reply = "\r\n".join(str(n) for n in range(1, hp.ROWS + 31))
        elif "unimatrix-send --to" in text:
            nonce = re.search(r"\[parity (\w+)\]", text).group(1)
            reply = ("got " + "ACK-" + nonce[::-1]) if self.replies else "no reply yet"
        else:
            reply = "ready"
        self.out.append(f"\r\n● {reply}\r\n> ".encode())
        self.out.append(self._status())

    def alive(self):
        return not self.reaped

    def reap(self):
        self.reaped = True


class DeadHost:
    def __init__(self):
        self.out = [b"Error: --model only applies to a new session\r\n"]
        self.reaped = False

    def read(self, timeout):
        return self.out.pop(0) if self.out else b""

    def write(self, data):
        raise OSError(5, "Input/output error")

    def alive(self):
        return False

    def reap(self):
        self.reaped = True


def prover(clock, hosts, peer="coordinator-content-repo-d6", roster_hidden=False, resume_dies=False, late_roster=False,
           **hostkw):
    spawned = []

    def spawn(argv, env, cwd):
        if resume_dies and argv[1:] == list(hp.HOSTS["vibe"].resume):
            host = DeadHost()
            spawned.append((argv, host))
            return host
        host = ScriptedHost(clock, **hostkw)
        spawned.append((argv, host))
        return host

    def roster(env):
        rows = [{"name": "coordinator-content-repo-d6", "box": "b", "this_box": "yes", "vendor": "claude", "state": "session"}]
        started = bool(spawned) and (not late_roster or any(getattr(h, "turns", 0) for _, h in spawned))
        if started and not roster_hidden:
            rows.append({"name": NAME, "box": "b", "this_box": "yes", "vendor": "mistral", "state": "ready"})
        return rows

    p = hp.Prover("vibe", peer, launcher="/bin/vibe-coordinator", skills_root=hosts, spawn=spawn,
                  roster=roster, clock=clock, sleep=clock.sleep, environ={"PATH": "/bin"})
    return p, spawned


@pytest.fixture
def skills_root(tmp_path):
    for name in ("consolidate-git", "pickup", "sizing"):
        d = tmp_path / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f'---\nname: {name}\ndescription: "{SKILL_DESC}"\n---\nbody\n')
    return str(tmp_path / "skills")


def test_screen_cursor_erase_and_title():
    s = hp.Screen(5, 20)
    s.feed(b"\x1b]2;my title\x07hello\r\nworld\x1b[1;3H\x1b[KXY\x1b[3;1Hz")
    assert s.lines()[:3] == ["heXY", "world", "z"]
    assert s.title == "my title"


def test_screen_title_ended_by_string_terminator():
    s = hp.Screen(3, 10)
    s.feed(b"\x1b]0;one\x1b\\abc")
    assert s.title == "one" and s.lines()[0] == "abc"


def test_screen_scroll_keeps_history_and_clear_screen():
    s = hp.Screen(3, 10)
    s.feed(b"a\r\nb\r\nc\r\nd")
    assert s.lines() == ["b", "c", "d"] and s.history == ["a"]
    assert "a" in s.full_text().splitlines()
    s.feed(b"\x1b[2J")
    assert s.text() == ""


def test_screen_utf8_split_across_feeds_and_sgr_ignored():
    s = hp.Screen(2, 10)
    raw = "● ok".encode()
    s.feed(b"\x1b[31m" + raw[:2])
    s.feed(raw[2:] + b"\x1b[0m")
    assert s.lines()[0] == "● ok"


def test_screen_wraps_at_width_and_scroll_region():
    s = hp.Screen(4, 5)
    s.feed(b"abcdefg")
    assert s.lines()[:2] == ["abcde", "fg"]
    s2 = hp.Screen(5, 5)
    s2.feed(b"\x1b[2;4r\x1b[4;1Hx\r\ny")
    assert s2.lines()[3] == "y" and s2.lines()[2] == "x"


def test_screen_insert_and_delete_chars():
    s = hp.Screen(2, 10)
    s.feed(b"abcdef\x1b[1;3H\x1b[2P")
    assert s.lines()[0] == "abef"
    s.feed(b"\x1b[1;2H\x1b[2@")
    assert s.lines()[0] == "a  bef"


def test_parse_roster_and_new_rows():
    text = ("NAME\tBOX\tTHIS-BOX\tVENDOR\tSTATE\tALIVE\tPENDING\n"
            "coordinator-content-repo-d6\tm\tyes\tclaude\tsession\t-\t-\n"
            "vibe-1\tm\tyes\tmistral\tready\t-\t-\n"
            "vibe-far\tfar\tno\tmistral\tready\t-\t-\n"
            "Send with unimatrix-send.py --to <listed-name> <message>.\n")
    rows = hp.parse_roster(text)
    assert [r["name"] for r in rows] == ["coordinator-content-repo-d6", "vibe-1", "vibe-far"]
    got = hp.new_host_rows(rows[:1], rows, hp.HOSTS["vibe"])
    assert [r["name"] for r in got] == ["vibe-1"]
    assert hp.new_host_rows(rows, rows, hp.HOSTS["vibe"]) == []


def test_chrome_lines_exclude_echo_and_answers():
    idle = ["> ", f"{NAME} ctx 1%"]
    later = [f"> [parity ab12] who are you {NAME}", f"● {NAME}", f"{NAME} ctx 2%"]
    assert hp.chrome_lines(idle, later, NAME, ("[parity",)) == [f"{NAME} ctx 2%"]


def test_every_host_has_a_launcher_and_resume():
    assert set(hp.HOSTS) == {"vibe", "muse", "codex", "grok", "agy"}
    for spec in hp.HOSTS.values():
        assert spec.launcher.endswith("-coordinator") and spec.resume


def test_find_launcher_prefers_settings_bin(tmp_path):
    (tmp_path / "bin").mkdir()
    target = tmp_path / "bin" / "muse-coordinator"
    target.write_text("x")
    assert hp.find_launcher("muse", settings_dirs=[tmp_path / "bin"]) == str(target)
    assert hp.find_launcher("muse", override="/x/y") == "/x/y"


def test_all_five_checks_pass_against_a_complete_host(skills_root):
    clock = Clock()
    p, spawned = prover(clock, skills_root)
    proof = p.run()
    assert {c: r.ok for c, r in proof.results.items()} == dict.fromkeys(hp.CHECKS, True), proof.as_dict()
    assert proof.ok and len(spawned) == 2
    assert spawned[1][0][1:] == list(hp.HOSTS["vibe"].resume)
    assert all(h.reaped for _, h in spawned)


def test_missing_peer_fails_round_trip_never_skips(skills_root):
    proof = prover(Clock(), skills_root, peer="")[0].run()
    assert not proof.results["round_trip"].ok and "no --peer" in proof.results["round_trip"].detail
    assert not proof.ok


def test_peer_that_never_answers_fails_round_trip(skills_root):
    p, _ = prover(Clock(), skills_root, replies=False)
    p.roundtrip_limit = 20
    proof = p.run()
    assert not proof.results["round_trip"].ok and proof.results["own_name"].ok


def test_name_only_in_the_answer_is_not_screen_name(skills_root):
    proof = prover(Clock(), skills_root, chrome=False)[0].run()
    assert proof.results["own_name"].ok
    assert not proof.results["screen_name"].ok and not proof.ok


def test_a_name_in_the_title_alone_is_not_screen_name(skills_root):
    proof = prover(Clock(), skills_root, chrome=False, title_name=True)[0].run()
    res = proof.results["screen_name"]
    assert not res.ok and "idle=not on the last row" in res.detail and NAME in res.detail


def test_a_bar_lost_on_scroll_fails_screen_name_and_says_where(skills_root):
    proof = prover(Clock(), skills_root, lose_bar_on_scroll=True)[0].run()
    res = proof.results["screen_name"]
    assert not res.ok
    assert "idle=on the last row; after a turn=on the last row" in res.detail
    assert "after PageUp not on the last row" in res.detail
    assert "--- after scrolling ---" in res.screen


def test_a_footer_above_the_last_row_is_not_screen_name(skills_root):
    proof = prover(Clock(), skills_root, bar_row=hp.ROWS - 1)[0].run()
    assert not proof.results["screen_name"].ok and proof.results["own_name"].ok


def test_screen_name_saves_idle_turn_and_scroll_screens_with_the_bar_on_the_last_row(skills_root):
    proof = prover(Clock(), skills_root)[0].run()
    res = proof.results["screen_name"]
    assert res.ok, res.detail
    for marker in ("--- idle ---", "--- after a turn ---", "--- after scrolling ---",
                   "[after numbered lines]", "[after PageUp]", "[after PageDown]"):
        assert marker in res.screen
    assert res.screen.count(NAME) >= 5


def test_a_row_that_joins_after_the_first_prompt_fails_screen_name_at_idle_and_says_so(skills_root):
    proof = prover(Clock(), skills_root, late_roster=True)[0].run()
    res = proof.results["screen_name"]
    assert not res.ok and "joined the roster only after the first prompt" in res.detail


def test_screen_alternate_screen_is_blank_unscrolled_and_restores_the_main_grid():
    s = hp.Screen(3, 10)
    s.feed(b"main\x1b[?1049hALT\r\n\r\n\r\nmore")
    assert "main" not in s.lines() and s.history == []
    assert s.last_row() == "more"
    s.feed(b"\x1b[?1049l")
    assert s.lines()[0] == "main" and s.last_row() == ""


def test_session_that_does_not_know_its_name_fails_own_name(skills_root):
    proof = prover(Clock(), skills_root, knows=False)[0].run()
    assert not proof.results["own_name"].ok and proof.results["roster"].ok


def test_no_new_roster_row_fails_roster_and_dependents(skills_root):
    proof = prover(Clock(), skills_root, roster_hidden=True)[0].run()
    assert not proof.results["roster"].ok
    assert not proof.results["own_name"].ok and not proof.results["screen_name"].ok


def test_a_resume_launcher_that_exits_fails_own_name_and_the_other_checks_still_run(skills_root):
    p, spawned = prover(Clock(), skills_root, resume_dies=True)
    proof = p.run()
    own = proof.results["own_name"]
    assert not own.ok and "--model only applies to a new session" in own.detail
    assert proof.results["skills"].ok and proof.results["screen_name"].ok and proof.results["round_trip"].ok
    assert all(h.reaped for _, h in spawned)


def test_a_row_that_joins_only_after_the_first_prompt_fails_roster_but_names_the_session(skills_root):
    proof = prover(Clock(), skills_root, late_roster=True)[0].run()
    roster = proof.results["roster"]
    assert not roster.ok and "only after the first prompt" in roster.detail
    assert proof.name == NAME and proof.results["own_name"].ok


def test_missing_skills_are_named(skills_root):
    proof = prover(Clock(), skills_root, skills=("pickup",))[0].run()
    res = proof.results["skills"]
    assert not res.ok and "consolidate-git" in res.detail and "sizing" in res.detail


def test_child_env_drops_the_callers_session_identity(skills_root):
    clock = Clock()
    p = hp.Prover("muse", "x", launcher="/bin/m", spawn=lambda *a: None, roster=lambda e: [], clock=clock,
                  sleep=clock.sleep, environ={"CLAUDE_SESSION_ID": "s", "CLAUDE_CODE_SESSION_ID": "t",
                                              "CODEX_THREAD_ID": "c", "KEEP": "1"}, home="/tmp/h")
    assert "CLAUDE_SESSION_ID" not in p.env and "CLAUDE_CODE_SESSION_ID" not in p.env
    assert "CODEX_THREAD_ID" not in p.env and p.env["KEEP"] == "1" and p.env["HOME"] == "/tmp/h"


def test_main_exit_code_and_json(monkeypatch, capsys):
    ok = hp.Proof("vibe")
    for c in hp.CHECKS:
        ok.set(c, True, "fine")

    class Stub:
        result = ok

        def __init__(self, *a, **k):
            pass

        def run(self):
            return Stub.result

    monkeypatch.setattr(hp, "Prover", Stub)
    assert hp.main(["--host", "vibe", "--peer", "p", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    bad = hp.Proof("vibe")
    Stub.result = bad
    assert hp.main(["--host", "vibe"]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "roster: FAIL" in out


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty backend")
def test_posix_pty_round_trip_and_reap():
    term = hp.Term(hp.PosixPty(["cat"], dict(os.environ, TERM="xterm"), os.getcwd()))
    try:
        term.type_line("hello-pty")
        term.pump(1.5)
        assert "hello-pty" in term.screen.text()
        pid = term.backend.pid
    finally:
        term.close()
    assert not term.backend.alive()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
