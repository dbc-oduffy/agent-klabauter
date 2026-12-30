"""A reported-undelivered id that lands late reconciles to delivered-late and is reported to its sender exactly once."""
import asyncio
import importlib.util
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent
MID = "2b26f5e3c4ac"


def _router(tmp_path):
    spec = importlib.util.spec_from_file_location("undelivered_router", BIN / "unimatrix-peer-router.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    r = module.Router([], sessions_dir=tmp_path / "s", state_dir=tmp_path / "state")
    r.undelivered[MID] = {"sender": "dc", "to": "codex-a", "text": "hi", "sent_at": 1.0,
                          "outcome": module.AGED_OUTCOME, "reported": True, "resent": False, "landed": False}
    return module, r


def _send(r):
    resp = {}
    asyncio.run(r._annotate_send({"op": "send", "as": "dc"}, resp))
    return resp


def test_first_landing_marks_delivered_late_and_rearms_report_once(tmp_path):
    module, r = _router(tmp_path)
    r._mark_landed(None, [MID])
    ent = r.undelivered[MID]
    assert ent["outcome"] == module.DELIVERED_LATE_OUTCOME == "delivered-after-timeout"
    assert ent["landed"] and ent["reported"] is False and ent["landed_at"] > 0
    first = _send(r)
    assert first["undelivered"][MID]["outcome"] == "delivered-after-timeout"
    assert first["undelivered"][MID]["landed_at"] == r.undelivered[MID]["landed_at"]
    for _ in range(3):
        assert "undelivered" not in _send(r)
    assert r.undelivered[MID]["outcome"] == "delivered-after-timeout" and r.undelivered[MID]["reported"] is True


def test_already_landed_entry_is_untouched_by_a_second_landing(tmp_path):
    module, r = _router(tmp_path)
    r._mark_landed(None, [MID])
    _send(r)
    stamp = r.undelivered[MID]["landed_at"]
    r._mark_landed(None, [MID], retire=True)
    ent = r.undelivered[MID]
    assert ent["reported"] is True and ent["landed_at"] == stamp
    assert "undelivered" not in _send(r)


def test_a_landing_before_any_undelivered_report_is_never_reported(tmp_path):
    _, r = _router(tmp_path)
    r.undelivered[MID]["reported"] = False
    r._mark_landed(None, [MID])
    assert "undelivered" not in _send(r)


def _send_cli():
    spec = importlib.util.spec_from_file_location("undelivered_send_cli", BIN / "unimatrix-send.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _main_with_reply(monkeypatch, capsys, undelivered):
    cli = _send_cli()

    class StubRouter:
        ROUTER_ENDPOINT_SEED = "seed"

        @staticmethod
        def endpoint_path(seed, endpoint_dir):
            return "ctl"

    def stub_reply(r, ctl, to, text, seen, sender_from="", *, engine_notice=False) -> int:
        seen.append({"ok": True, "undelivered": undelivered})
        return 0

    monkeypatch.setattr(cli, "_router", lambda: StubRouter)
    monkeypatch.setattr(cli, "_send_one_reply", stub_reply)
    assert cli.main(["--to", "codex-a", "hi"]) == 0
    return capsys.readouterr().out


def test_send_prints_delivered_late_without_a_resend_route(monkeypatch, capsys):
    out = _main_with_reply(monkeypatch, capsys, {MID: {"to": "codex-a", "sent_at": 100.0, "landed_at": 190.4,
                                                         "outcome": "delivered-late"}})
    assert f"delivered late to codex-a: {MID} (after 90s)" in out
    assert "--resend" not in out and "undelivered to" not in out and "lost" not in out


def test_send_without_a_landing_stamp_omits_the_latency(monkeypatch, capsys):
    out = _main_with_reply(monkeypatch, capsys, {MID: {"to": "codex-a", "sent_at": 100.0, "outcome": "delivered-late"}})
    assert f"delivered late to codex-a: {MID}" in out and "after" not in out


def test_send_keeps_undelivered_with_resend_for_any_other_outcome(monkeypatch, capsys):
    out = _main_with_reply(monkeypatch, capsys, {MID: {"to": "codex-a", "sent_at": 100.0, "outcome": "failed"}})
    assert f"undelivered to codex-a: {MID}" in out and f"--resend {MID}" in out
    assert "delivered late" not in out


def test_status_after_aged_then_injected_names_the_late_stage(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    module, r = _router(tmp_path)
    r._journal_codex_write("codex-a", [MID], "held", {MID: {"outcome": module.AGED_OUTCOME}})
    r._journal_codex_write("codex-a", [MID], "injected", {MID: {"outcome": module.LATE_OUTCOME, "late_latency_s": 90.0}})
    assert _send_cli().main(["--status", MID]) == 0
    out = capsys.readouterr().out
    assert "late" in out and "codex-outcomes.jsonl" in out


def test_unlanded_unreported_entry_still_reports_its_original_outcome(tmp_path):
    module, r = _router(tmp_path)
    r.undelivered[MID]["reported"] = False
    resp = _send(r)
    assert resp["undelivered"][MID]["outcome"] == module.AGED_OUTCOME
