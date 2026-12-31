"""A sender face whose registry files are in use is released fully, removed later and rebuilt on the next send.

A real router on temporary directories. The in-use error is injected at unlink and replace for a chosen set of
paths, so every case runs on every OS; the Windows cases also hold a real open handle.
"""
import asyncio
import contextlib
import importlib.util
import os
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("face_in_use_rig", HERE / "test_unimatrix_send_missing_endpoint_retry.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
router = base.router


@pytest.fixture(autouse=True)
def the_cap_is_always_near(monkeypatch):
    """Idle listeners stay bound until the listener cap is near; here each finished send releases its own for room."""
    real = router.Router._transport_done

    def done(self, name, *, release=True):
        real(self, name, release=release)
        if release and name in self.transport_servers and not self.transport_sending.get(name) and not self.draining:
            self._release_listener_for_room(name)

    monkeypatch.setattr(router.Router, "_transport_done", done)


class Holds:
    """Paths that refuse unlink and replace-over with PermissionError until freed."""

    def __init__(self, monkeypatch):
        self.paths, self.refused = set(), []
        real_unlink, real_replace = os.unlink, os.replace

        def check(path):
            if str(path) in self.paths:
                self.refused.append(str(path))
                raise PermissionError(13, "file in use (injected)", str(path))

        def unlink(path, *a, **kw):
            check(path)
            return real_unlink(path, *a, **kw)

        def replace(src, dst, *a, **kw):
            check(dst)
            return real_replace(src, dst, *a, **kw)

        monkeypatch.setattr(os, "unlink", unlink)
        monkeypatch.setattr(os, "replace", replace)


def on_first_delivery(rig, act):
    """Run `act(name, reg)` while the first delivery's sender face is bound."""
    seen = []

    def hook(_endpoint):
        ((name, (_, reg)),) = rig.r.transport_servers.items()
        seen.append((name, reg))
        act(name, reg)

    rig.on_open = [hook]
    return seen


async def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert predicate()


def assert_released(r, name):
    assert name not in r.transport_servers and name not in r.transport_sources
    assert name not in r.transport_targets and not r.fd_budget.holds(name)
    assert name in r.transport_released


async def two_messages(rig, *replies):
    old = rig.endpoint("old")
    await until(lambda: len(rig.inboxes[old]) >= len(replies))
    await asyncio.sleep(0.1)
    assert [f["msg_id"] for f in rig.inboxes[old]] == [reply["msg_id"] for reply in replies]


@pytest.mark.parametrize("held", [("entry",), ("key",), ("entry", "key")])
@pytest.mark.parametrize("free_during_retries", [True, False])
def test_a_held_file_is_released_and_removed_later(tmp_path, monkeypatch, held, free_during_retries):
    holds = Holds(monkeypatch)
    if not free_during_retries:
        monkeypatch.setattr(router, "OWED_RETRY_SECONDS", (0.01,))

    async def scenario(rig):
        seen = on_first_delivery(rig, lambda _n, reg: holds.paths.update(getattr(reg, a) for a in held))
        first = await rig.send()
        assert first["ok"], first
        ((name, reg),) = seen
        assert_released(rig.r, name)
        assert all(os.path.exists(getattr(reg, a)) for a in held)
        if not free_during_retries:
            await asyncio.sleep(0.1)
        holds.paths.clear()
        await until(lambda: not os.path.exists(reg.entry) and not os.path.exists(reg.key))
        assert not rig.r.owed_removals
        second = await rig.send()
        assert second["ok"], second
        await two_messages(rig, first, second)

    base.run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("held", [("entry",), ("key",), ("entry", "key")])
def test_a_second_send_while_held_rebinds_and_no_late_delete_reaches_it(tmp_path, monkeypatch, held):
    holds = Holds(monkeypatch)

    async def scenario(rig):
        seen = on_first_delivery(rig, lambda _n, reg: holds.paths.update(getattr(reg, a) for a in held))
        first = await rig.send()
        assert first["ok"], first
        ((name, old),) = seen
        rebound = []

        def keep(_endpoint):
            rebound.append(rig.r.transport_servers[name][1])
            rig.r._transport_started(name)

        rig.on_open = [keep]
        second = await rig.send()
        assert second["ok"], second
        (new,) = rebound
        assert (new.entry, new.key) == (old.entry, old.key)
        assert not rig.r.owed_removals
        holds.paths.clear()
        await until(lambda: not rig.r.owed_writes)
        await asyncio.sleep(sum(router.OWED_RETRY_SECONDS) + 0.05)
        assert Path(new.entry).exists()
        assert new.token in Path(new.key).read_text(encoding="utf-8")
        await two_messages(rig, first, second)

    base.run(tmp_path, monkeypatch, scenario)


def test_the_senders_name_with_no_listener_is_bound_again(tmp_path, monkeypatch):
    async def scenario(rig):
        seen = on_first_delivery(rig, lambda name, _r: rig.r._transport_started(name))
        first = await rig.send()
        assert first["ok"], first
        ((name, _),) = seen
        server, reg = rig.r.transport_servers.pop(name)
        server.close()
        router._unlink(reg.endpoint)
        second = await rig.send()
        assert second["ok"], second
        assert second["sender"] == name
        await two_messages(rig, first, second)

    base.run(tmp_path, monkeypatch, scenario)


def test_a_face_that_cannot_be_rebuilt_is_named_missing(tmp_path, monkeypatch):
    async def scenario(rig):
        seen = on_first_delivery(rig, lambda name, _r: rig.r._transport_started(name))
        assert (await rig.send())["ok"]
        ((name, _),) = seen
        server, reg = rig.r.transport_servers.pop(name)
        server.close()
        router._unlink(reg.endpoint)

        async def refuse(_name):
            raise RuntimeError("no listener")

        monkeypatch.setattr(rig.r, "_bind_transport_face", refuse)
        reply = await rig.send()
        assert not reply["ok"]
        assert "sender face" in reply["error"] and "is missing" in reply["error"]
        assert len(await rig.received(rig.endpoint("old"))) == 1

    base.run(tmp_path, monkeypatch, scenario)


def test_an_error_that_is_not_in_use_is_logged_and_the_release_finishes(tmp_path, monkeypatch):
    real_unlink, broken, logged = os.unlink, set(), []

    def unlink(path, *a, **kw):
        if str(path) in broken:
            raise OSError(5, "io error", str(path))
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(os, "unlink", unlink)

    async def scenario(rig):
        real_log = rig.r.log
        monkeypatch.setattr(rig.r, "log", lambda *a: (logged.append(a[0]), real_log(*a)))
        seen = on_first_delivery(rig, lambda _n, reg: broken.add(reg.entry))
        reply = await rig.send()
        assert reply["ok"], reply
        assert_released(rig.r, seen[0][0])
        assert "REMOVE-FAILED" in logged and not rig.r.owed_removals
        broken.clear()

    base.run(tmp_path, monkeypatch, scenario)


def test_shutdown_with_a_held_file_completes_and_frees_the_lease(tmp_path, monkeypatch):
    holds = Holds(monkeypatch)

    async def scenario(rig):
        seen = on_first_delivery(rig, lambda name, _r: rig.r._transport_started(name))
        assert (await rig.send())["ok"]
        ((_, reg),) = seen
        holds.paths.update((reg.entry, reg.key))
        await rig.r.stop()
        assert rig.r.lease is None and not rig.r.transport_servers
        holds.paths.clear()

    base.run(tmp_path, monkeypatch, scenario)


@pytest.mark.deliberate_wall_clock(reason="a file is held by another process; the loop must not wait for it")
def test_a_held_file_never_stalls_the_loop(tmp_path, monkeypatch):
    holds = Holds(monkeypatch)

    async def scenario(rig):
        gaps, done = [], asyncio.Event()

        async def heartbeat():
            last = time.monotonic()
            while not done.is_set():
                await asyncio.sleep(0.005)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        sleeps = []
        real_sleep = time.sleep
        loop_thread = base.asyncio.get_running_loop()

        def sleep(seconds):
            with contextlib.suppress(RuntimeError):
                if asyncio.get_running_loop() is loop_thread:
                    sleeps.append(seconds)
            real_sleep(seconds)

        seen = on_first_delivery(rig, lambda _n, reg: holds.paths.update((reg.entry, reg.key)))
        assert (await rig.send())["ok"]
        monkeypatch.setattr(time, "sleep", sleep)
        beat = asyncio.create_task(heartbeat())
        reply = await rig.send()
        assert reply["ok"], reply
        await asyncio.sleep(1.0)
        done.set()
        await beat
        assert seen and holds.refused
        assert sleeps == [], "a wait for a held file ran on the loop thread"
        assert max(gaps) < 0.5, max(gaps)
        holds.paths.clear()

    base.run(tmp_path, monkeypatch, scenario)


def test_a_bind_that_fails_keeps_the_released_files_owed(tmp_path, monkeypatch):
    holds = Holds(monkeypatch)

    async def scenario(rig):
        seen = on_first_delivery(rig, lambda _n, reg: holds.paths.add(reg.entry))
        assert (await rig.send())["ok"]
        ((_, reg),) = seen

        async def refuse(_handler, _endpoint):
            raise OSError(5, "no socket")

        monkeypatch.setattr(router, "start_private_server", refuse)
        reply = await rig.send()
        assert not reply["ok"]
        assert "sender face" in reply["error"] and "is missing" in reply["error"]
        assert reg.entry in rig.r.owed_removals
        holds.paths.clear()
        rig.r._settle_owed()
        assert not os.path.exists(reg.entry) and not rig.r.owed_removals

    base.run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("held", [("entry",), ("key",), ("entry", "key")])
def test_a_rebind_writes_what_it_can_and_the_reply_names_a_missing_entry(tmp_path, monkeypatch, held):
    holds = Holds(monkeypatch)

    async def scenario(rig):
        seen = on_first_delivery(rig, lambda _n, reg: holds.paths.update(getattr(reg, a) for a in held))
        assert (await rig.send())["ok"]
        ((name, old),) = seen
        # the entry is gone unless it is the held file, so its presence after the rebind shows it was written
        assert os.path.exists(old.entry) == ("entry" in held)
        rebound = []

        def keep(_endpoint):
            rebound.append(rig.r.transport_servers[name][1])
            rig.r._transport_started(name)

        rig.on_open = [keep]
        reply = await rig.send()
        assert reply["ok"], reply
        (new,) = rebound
        assert os.path.exists(new.entry)
        assert ("sender_unregistered" in reply) == ("entry" in held)
        assert rig.r.owed_writes[name] is new
        holds.paths.clear()
        rig.r._settle_owed()
        assert not rig.r.owed_writes and new.entry_error is None
        assert new.token in Path(new.key).read_text(encoding="utf-8")

    base.run(tmp_path, monkeypatch, scenario)


@contextlib.contextmanager
def real_or_injected_hold(holds, path):
    """A real open handle on Windows; the injected refusal elsewhere, where a handle blocks nothing."""
    if os.name == "nt":
        with open(path, "rb"):
            yield
    else:
        holds.paths.add(path)
        try:
            yield
        finally:
            holds.paths.discard(path)


@pytest.mark.skipif(os.name != "nt", reason="an open handle blocks unlink only on Windows")
@pytest.mark.parametrize("held", ["entry", "key"])
def test_a_real_open_handle_on_windows(tmp_path, monkeypatch, held):
    async def scenario(rig):
        handles = []
        seen = on_first_delivery(rig, lambda _n, reg: handles.append(open(getattr(reg, held), "rb")))
        try:
            first = await rig.send()
            assert first["ok"], first
            ((name, reg),) = seen
            assert_released(rig.r, name)
            assert os.path.exists(getattr(reg, held))
            second = await rig.send()
            assert second["ok"], second
        finally:
            for handle in handles:
                handle.close()
        await until(lambda: not os.path.exists(reg.entry) and not os.path.exists(reg.key))
        await two_messages(rig, first, second)

    base.run(tmp_path, monkeypatch, scenario)


class _RouterShim:
    """The router module pinned to the test router's control endpoint."""

    def __init__(self, ctl):
        self._ctl = ctl
        self.ROUTER_ENDPOINT_SEED = router.ROUTER_ENDPOINT_SEED

    def endpoint_path(self, seed, endpoint_dir=None):
        return self._ctl

    def request_line(self, ctl, req, *a, **kw):
        return router.request_line(ctl, req, *a, **kw)


def test_unimatrix_send_answers_ok_twice_with_the_face_entry_held(tmp_path, monkeypatch, capsys):
    holds = Holds(monkeypatch)
    send_spec = importlib.util.spec_from_file_location("face_in_use_send", HERE.parent / "unimatrix-send.py")
    send = importlib.util.module_from_spec(send_spec)
    send_spec.loader.exec_module(send)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    for var in ("MUSE_SESSION_ID", "MUSE_THREAD_ID", "VIBE_SESSION_ID", "CODEX_THREAD_ID",
                "ANTIGRAVITY_CONVERSATION_ID", "UNIMATRIX_GROK_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                "GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_SESSION_ID", base.SENDER_SID)

    async def scenario(rig):
        # trap: `own_session_name` takes the last entry carrying this pid, so the sender's file must sort last.
        (rig.sessions / "sender.json").rename(rig.sessions / "zz-sender.json")
        monkeypatch.setattr(send, "_router", lambda: _RouterShim(rig.r.ctl))
        held = []

        def hold(_name, reg):
            held.append((reg, real_or_injected_hold(holds, reg.entry)))
            held[-1][1].__enter__()

        on_first_delivery(rig, hold)
        try:
            for text in ("first", "second"):
                rc = await asyncio.to_thread(send.main, ["--to", "target", text])
                out = capsys.readouterr()
                assert rc == 0, out.err
            ((reg, _),) = held
            assert os.path.exists(reg.entry)
        finally:
            for _, hold_ in held:
                hold_.__exit__(None, None, None)
        await until(lambda: not os.path.exists(reg.entry))
        frames = await rig.received(rig.endpoint("old"))
        assert len(frames) == 2
        assert "first" in str(frames[0]) and "second" in str(frames[1])

    base.run(tmp_path, monkeypatch, scenario)
