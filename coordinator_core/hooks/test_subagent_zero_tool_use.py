"""
coordinator_core.hooks.test_subagent_zero_tool_use — round-trip tests for the
Stage-1 zero-tool-use write op (hooks.subagent_zero_tool_use).

Covers: verified-zero and verified-N counts durable-written; absent transcript
resolves to UNKNOWN with NO store-file creation (the load-bearing rule from the
Coordinator-content-repo contract memo); a present-but-unreadable transcript (a directory in the
transcript's place, exercised without any chmod so it holds on Windows too) also
resolves to UNKNOWN with no write; malformed/partial JSONL lines are tolerated and
skipped without aborting the count; exact record field names + order; append
ordering across two calls; registration-quad presence (OP_CLASSIFICATION,
_OP_KEY_SCOPE, OP_MODULE_MAP) for the op key.

All handlers are async; asyncio.run() is used directly in sync test functions — no
pytest-asyncio dependency, matching coordinator_core/tests/test_hooks_bookkeeping.py.

Spec backlink: cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-detection-engine-op-contract.md
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from coordinator_core.session_hub_path import hub_for_common
import pytest


def _run(coro):
    return asyncio.run(coro)


class _FakeCtx:
    def __init__(self, repo_root: str) -> None:
        self.repo_root = repo_root


def _cs_dir(repo_root: Path) -> Path:
    return hub_for_common(repo_root / ".git")


def _ctx(tmp_path: Path) -> _FakeCtx:
    _cs_dir(tmp_path).mkdir(parents=True, exist_ok=True)
    return _FakeCtx(str(tmp_path / ".git"))


def _store_path(tmp_path: Path, sid: str) -> Path:
    return _cs_dir(tmp_path) / sid / "subagent-zero-tool-use.jsonl"


def _assistant_line(tool_use_count: int, extra_text_blocks: int = 0) -> str:
    """Build a JSONL line shaped like a real transcript assistant record."""
    content = [{"type": "text", "text": "hi"}] * extra_text_blocks
    content += [{"type": "tool_use", "name": "Bash", "input": {}} for _ in range(tool_use_count)]
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content}})


# ---------------------------------------------------------------------------
# Verified counts — durable write
# ---------------------------------------------------------------------------

class TestVerifiedCounts:
    def test_verified_zero_writes_record_with_zero_count(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(0, extra_text_blocks=2) + "\n")
        sid = "sess-zero-0001"
        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-0001",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        store = _store_path(tmp_path, sid)
        assert store.exists()
        record = json.loads(store.read_text().strip())
        assert record["tool_use_count"] == 0

    def test_verified_n_writes_correct_count(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        lines = [
            _assistant_line(2),
            json.dumps({"type": "user", "message": {"content": "ok"}}),
            _assistant_line(3, extra_text_blocks=1),
        ]
        transcript.write_text("\n".join(lines) + "\n")
        sid = "sess-verified-n"
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-000n",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        store = _store_path(tmp_path, sid)
        record = json.loads(store.read_text().strip())
        assert record["tool_use_count"] == 5


# ---------------------------------------------------------------------------
# UNKNOWN — the load-bearing rule
# ---------------------------------------------------------------------------

class TestUnknownNeverZero:
    def test_absent_transcript_is_unknown_no_store_created(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        missing = tmp_path / "does-not-exist.jsonl"
        sid = "sess-absent-0001"
        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-absent",
                "agent_type": "executor",
                "agent_transcript_path": str(missing),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        store = _store_path(tmp_path, sid)
        assert not store.exists(), "store file MUST NOT be created on UNKNOWN"
        assert not (_cs_dir(tmp_path) / sid).exists(), (
            "no per-session bookkeeping dir should be created on UNKNOWN"
        )

    def test_unreadable_transcript_directory_in_place_is_unknown_no_write(self, tmp_path: Path) -> None:
        """A directory sitting at agent_transcript_path — platform-neutral 'unreadable'
        substitute for chmod, which is unreliable on Windows."""
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        bogus = tmp_path / "transcript-is-a-dir.jsonl"
        bogus.mkdir()
        sid = "sess-unreadable-01"
        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-unreadable",
                "agent_type": "executor",
                "agent_transcript_path": str(bogus),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        store = _store_path(tmp_path, sid)
        assert not store.exists(), "store file MUST NOT be created on UNKNOWN (unreadable)"

    def test_unreadable_via_open_raising_oserror_is_unknown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Monkeypatched open() raising OSError — a second, fully platform-neutral
        route to the UNKNOWN branch, independent of filesystem permission semantics."""
        import coordinator_core.hooks.subagent_zero_tool_use as mod
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(1) + "\n")

        real_open = open

        def _raising_open(path, *args, **kwargs):
            if str(path) == str(transcript):
                raise OSError("simulated unreadable transcript")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _raising_open)
        sid = "sess-monkeypatch-01"
        result = _run(mod._handler(
            {
                "session_id": sid,
                "agent_id": "agent-mp",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        store = _store_path(tmp_path, sid)
        assert not store.exists()


# ---------------------------------------------------------------------------
# Malformed / partial JSONL tolerance
# ---------------------------------------------------------------------------

class TestMalformedLinesTolerated:
    def test_malformed_lines_skipped_not_fatal(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        lines = [
            "not json at all {{{",
            json.dumps(["a", "list", "not", "a", "dict"]),
            json.dumps({"type": "assistant"}),  # no "message" key
            json.dumps({"type": "assistant", "message": {"role": "assistant"}}),  # no "content"
            json.dumps({"type": "assistant", "message": {"content": "not-a-list"}}),
            _assistant_line(1),
            "",
        ]
        transcript.write_text("\n".join(lines) + "\n")
        sid = "sess-malformed-01"
        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-malformed",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        store = _store_path(tmp_path, sid)
        record = json.loads(store.read_text().strip())
        assert record["tool_use_count"] == 1


# ---------------------------------------------------------------------------
# Record shape — exact field names and order
# ---------------------------------------------------------------------------

class TestRecordShape:
    def test_exact_field_names_and_order(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(2) + "\n")
        sid = "sess-shape-01"
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-shape",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        store = _store_path(tmp_path, sid)
        line = store.read_text().strip()
        pairs = json.loads(line, object_pairs_hook=lambda p: p)
        keys = [k for k, _ in pairs]
        assert keys == ["kind", "session_id", "agent_id", "agent_type", "tool_use_count", "recorded_at"]
        record = dict(pairs)
        assert record["kind"] == "zero-tool-use"
        assert record["session_id"] == sid
        assert record["agent_id"] == "agent-shape"
        assert record["agent_type"] == "executor"
        assert record["tool_use_count"] == 2
        assert record["recorded_at"].endswith("Z")

    def test_compact_single_line_json(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(0) + "\n")
        sid = "sess-compact-01"
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-compact",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        store = _store_path(tmp_path, sid)
        raw = store.read_bytes()
        assert raw.count(b"\n") == 1
        assert b": " not in raw


# ---------------------------------------------------------------------------
# Append ordering across two calls
# ---------------------------------------------------------------------------

class TestAppendOrdering:
    def test_two_calls_append_in_order(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        sid = "sess-append-01"

        transcript_a = tmp_path / "a.jsonl"
        transcript_a.write_text(_assistant_line(0) + "\n")
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-a",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript_a),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))

        transcript_b = tmp_path / "b.jsonl"
        transcript_b.write_text(_assistant_line(4) + "\n")
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-b",
                "agent_type": "code-reviewer",
                "agent_transcript_path": str(transcript_b),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))

        store = _store_path(tmp_path, sid)
        lines = [ln for ln in store.read_text().splitlines() if ln]
        assert len(lines) == 2
        first, second = (json.loads(ln) for ln in lines)
        assert first["agent_id"] == "agent-a"
        assert first["tool_use_count"] == 0
        assert second["agent_id"] == "agent-b"
        assert second["tool_use_count"] == 4


# ---------------------------------------------------------------------------
# Naming reconciliation (2026-07-26): the store records every verified count,
# not only zero — cross-repo/inbox/2026-07-25-coordinator-content-repo-em-zero-tool-use-store-
# records-every-count.md. These tests pin BOTH halves of that decision end to
# end: a non-zero count is durable-written AND resolves as "did-work"; a zero
# count is durable-written AND still resolves as "zero-tool-use" via the
# Stage-3 query path (hooks.subagent_zero_tool_use_resolve) — the detection
# behavior itself must be unaffected by the naming/documentation-only change.
# ---------------------------------------------------------------------------

class TestNamingReconciliationEndToEnd:
    def test_nonzero_count_is_recorded_and_resolves_did_work(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler as write_handler
        from coordinator_core.hooks.subagent_zero_tool_use_resolve import _handler as resolve_handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(3) + "\n")
        sid = "sess-e2e-nonzero"
        _run(write_handler(
            {
                "session_id": sid,
                "agent_id": "agent-e2e-nonzero",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        store = _store_path(tmp_path, sid)
        record = json.loads(store.read_text().strip())
        assert record["tool_use_count"] == 3

        verdict = _run(resolve_handler(
            {"session_id": sid, "agent_id": "agent-e2e-nonzero", "hook_event_name": "PostToolUse"},
            repo_root=ctx.repo_root,
        ))
        assert verdict["verdict"] == "did-work"
        assert verdict["tool_use_count"] == 3

    def test_zero_count_is_recorded_and_still_resolves_zero_tool_use(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler as write_handler
        from coordinator_core.hooks.subagent_zero_tool_use_resolve import _handler as resolve_handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(0, extra_text_blocks=1) + "\n")
        sid = "sess-e2e-zero"
        _run(write_handler(
            {
                "session_id": sid,
                "agent_id": "agent-e2e-zero",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        store = _store_path(tmp_path, sid)
        record = json.loads(store.read_text().strip())
        assert record["tool_use_count"] == 0
        assert record["kind"] == "zero-tool-use"

        verdict = _run(resolve_handler(
            {"session_id": sid, "agent_id": "agent-e2e-zero", "hook_event_name": "PostToolUse"},
            repo_root=ctx.repo_root,
        ))
        assert verdict["verdict"] == "zero-tool-use"
        assert verdict["tool_use_count"] == 0


class TestSubagentHandbackNotCounted:
    @staticmethod
    def _handback_line() -> str:
        content = [{"type": "tool_use", "name": "SubagentHandback", "input": {"message": "report"}}]
        return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content}})

    def _record(self, tmp_path: Path, lines: list[str], sid: str) -> dict:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("\n".join(lines) + "\n")
        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-handback",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        return json.loads(_store_path(tmp_path, sid).read_text().strip())

    def test_handback_only_transcript_records_zero(self, tmp_path: Path) -> None:
        record = self._record(tmp_path, [self._handback_line()], "sess-handback-only")
        assert record["tool_use_count"] == 0

    def test_real_tool_calls_still_count_alongside_handback(self, tmp_path: Path) -> None:
        record = self._record(
            tmp_path, [_assistant_line(2), self._handback_line()], "sess-handback-mixed"
        )
        assert record["tool_use_count"] == 2


# ---------------------------------------------------------------------------
# Registration quad
# ---------------------------------------------------------------------------

class TestRegistrationQuad:
    def test_op_present_in_all_four_surfaces(self) -> None:
        from coordinator_core.hooks import subagent_zero_tool_use  # noqa: F401 — self-registers
        from coordinator_core.ipc import _REGISTRY
        from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
        from coordinator_core.op_scopes import _OP_KEY_SCOPE
        from coordinator_core.ops._registry_map import OP_MODULE_MAP

        op_key = "hooks.subagent_zero_tool_use"
        assert op_key in _REGISTRY
        assert OP_CLASSIFICATION[op_key] == OpClass.MUTATING
        assert _OP_KEY_SCOPE[op_key] == "common_dir"
        # A hooks.* op maps to the module that registers it: a package entry resolves
        # only through the eager-import fallback, which the owning-module guards refuse.
        assert OP_MODULE_MAP[op_key] == "coordinator_core.hooks.subagent_zero_tool_use"


# ---------------------------------------------------------------------------
# The store directory IS the session directory — this writer is a constructor
# ---------------------------------------------------------------------------

class TestStoreDirIsAnInitialisedSessionDir:
    def test_write_leaves_no_session_dir_without_meta_json(self, tmp_path: Path) -> None:
        """A bare ``makedirs`` here minted a session directory carrying only this
        hook's own store — no ``meta.json``, so no ``stable_pid`` (K-006's F0
        hazard: Layer-1 liveness disarmed) and every later ``update_meta_field``
        write silently no-opping against the absent record. Fails against the
        bare-``makedirs`` shape: the store line is written either way, only
        ``meta.json`` is absent.
        """
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(0) + "\n")
        sid = "sess-constructor-0001"

        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-0001",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))

        sdir = _cs_dir(tmp_path) / sid
        assert (sdir / "subagent-zero-tool-use.jsonl").is_file()
        assert (sdir / "meta.json").is_file(), (
            "the store write minted a session directory with no meta.json -- "
            "the no_meta_json shape K-006's watch counts"
        )

    def test_failed_init_drops_the_record_rather_than_minting_the_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direction of the fail-open: losing one observability line is cheaper
        than a half-initialised session directory, which is invisible to every
        registry-independent liveness arm and no-ops every later meta write.
        """
        import coordinator_core.session.core as session_core
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_assistant_line(0) + "\n")
        sid = "sess-init-fails-0001"

        def _boom(*_a, **_k):
            raise OSError("read-only hub")

        monkeypatch.setattr(session_core, "init", _boom)

        _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-0001",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))

        assert not (_cs_dir(tmp_path) / sid).exists()


# ---------------------------------------------------------------------------
# Final-report persistence — independent second leg
# ---------------------------------------------------------------------------

def _text_line(text: str, extra_tool_use: int = 0) -> str:
    """Build a JSONL assistant line carrying a `text` content block."""
    content = [{"type": "text", "text": text}]
    content += [{"type": "tool_use", "name": "Bash", "input": {}} for _ in range(extra_tool_use)]
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content}})


def _provision_report_sidecar(tmp_path: Path, session_id: str, agent_id: str) -> Path:
    """Provision a minimal report sidecar + pointer, mirroring
    `subagent_sandbox.provision_report`'s own on-disk shape well enough for
    `_read_sidecar_pointer` to resolve it — without invoking the full
    provisioner (out of this test's footprint).

    The rel path MUST live under `session.machinery_paths.machinery_root`'s
    `subagent-share` bucket (`.coordinator-local/subagent-share/`, not the
    tracked `state/` tree) — `_read_sidecar_pointer` refuses to follow a
    pointer whose target does not start with that exact prefix
    (`_sidecar_pointer_prefix`), so a fixture using the wrong prefix produces
    a pointer the source correctly discards, not a source defect."""
    rel = f".coordinator-local/subagent-share/{session_id}/report.md"
    sidecar_path = tmp_path / rel
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.write_text("---\nstatus: open\n---\n\n## Run notes\n\n", encoding="utf-8")

    pointer_dir = hub_for_common(tmp_path / ".git") / ".agent-sidecars" / "report"
    pointer_dir.mkdir(parents=True, exist_ok=True)
    (pointer_dir / agent_id).write_text(rel + "\n", encoding="utf-8")
    return sidecar_path


class TestFinalReportPersistence:
    def test_normal_finish_persists_last_assistant_text_to_the_sidecar(
        self, tmp_path: Path
    ) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-final-report-0001"
        agent_id = "executor-agent-01"
        sidecar_path = _provision_report_sidecar(tmp_path, sid, agent_id)

        transcript = tmp_path / "transcript.jsonl"
        lines = [
            _text_line("first turn, not the last"),
            _text_line("DONE: everything landed", extra_tool_use=1),
        ]
        transcript.write_text("\n".join(lines) + "\n")

        _run(_handler(
            {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))

        body = sidecar_path.read_text(encoding="utf-8")
        assert "## Persisted final report (SubagentStop)" in body
        assert "DONE: everything landed" in body
        assert "first turn, not the last" not in body

    def test_second_call_does_not_double_append(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-final-report-idem"
        agent_id = "executor-agent-idem"
        sidecar_path = _provision_report_sidecar(tmp_path, sid, agent_id)

        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_text_line("only reply") + "\n")

        payload = {
            "session_id": sid,
            "agent_id": agent_id,
            "agent_type": "executor",
            "agent_transcript_path": str(transcript),
            "hook_event_name": "SubagentStop",
        }
        _run(_handler(dict(payload), repo_root=ctx.repo_root))
        _run(_handler(dict(payload), repo_root=ctx.repo_root))

        body = sidecar_path.read_text(encoding="utf-8")
        assert body.count("## Persisted final report (SubagentStop)") == 1

    def test_no_provisioned_sidecar_is_a_silent_no_op(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-no-sidecar-0001"
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_text_line("nobody will read this") + "\n")

        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": "agent-with-no-sidecar",
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        assert not (tmp_path / "state" / "subagent-share").exists()

    def test_missing_transcript_is_a_silent_no_op(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-missing-transcript-0001"
        agent_id = "agent-missing-transcript"
        sidecar_path = _provision_report_sidecar(tmp_path, sid, agent_id)
        before = sidecar_path.read_text(encoding="utf-8")

        missing = tmp_path / "does-not-exist.jsonl"
        result = _run(_handler(
            {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": "executor",
                "agent_transcript_path": str(missing),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert result == {}
        assert sidecar_path.read_text(encoding="utf-8") == before

    def test_empty_transcript_is_a_silent_no_op(self, tmp_path: Path) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-empty-transcript-0001"
        agent_id = "agent-empty-transcript"
        sidecar_path = _provision_report_sidecar(tmp_path, sid, agent_id)
        before = sidecar_path.read_text(encoding="utf-8")

        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("")

        _run(_handler(
            {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert sidecar_path.read_text(encoding="utf-8") == before

    def test_transcript_with_no_assistant_message_is_a_silent_no_op(
        self, tmp_path: Path
    ) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler

        ctx = _ctx(tmp_path)
        sid = "sess-no-assistant-0001"
        agent_id = "agent-no-assistant"
        sidecar_path = _provision_report_sidecar(tmp_path, sid, agent_id)
        before = sidecar_path.read_text(encoding="utf-8")

        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"
        )

        _run(_handler(
            {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": "executor",
                "agent_transcript_path": str(transcript),
                "hook_event_name": "SubagentStop",
            },
            repo_root=ctx.repo_root,
        ))
        assert sidecar_path.read_text(encoding="utf-8") == before

    def test_last_assistant_text_direct_unit(self, tmp_path: Path) -> None:
        """Unit-level pin on `_last_assistant_text` itself, independent of
        the sidecar-persistence plumbing above."""
        from coordinator_core.hooks.subagent_zero_tool_use import _last_assistant_text

        assert _last_assistant_text(str(tmp_path / "absent.jsonl")) == ""

        empty = tmp_path / "empty.jsonl"
        empty.write_text("")
        assert _last_assistant_text(str(empty)) == ""

        transcript = tmp_path / "t.jsonl"
        transcript.write_text(
            "\n".join([_text_line("earlier"), _text_line("later, the real one")]) + "\n"
        )
        assert _last_assistant_text(str(transcript)) == "later, the real one"


# ---------------------------------------------------------------------------
# Terse-reply shaping: advisory always, shaped reply only when the switch is on
# ---------------------------------------------------------------------------

_LONG_REPORT = (
    "DONE: C1\n## Findings\n"
    + "\n".join(f"finding line {i}" for i in range(40))
    + "\nrevise_items: [{\"id\":\"R2\",\"status\":\"met\"}]\n"
    + "<exit-status>DONE</exit-status>"
)


def _stop_payload(sid: str, agent_id: str, transcript: Path) -> dict:
    return {
        "session_id": sid,
        "agent_id": agent_id,
        "agent_type": "executor",
        "agent_transcript_path": str(transcript),
        "hook_event_name": "SubagentStop",
    }


def _friction_rows(tmp_path: Path) -> list:
    log = tmp_path / ".coordinator-local" / "hook-friction.jsonl"
    if not log.exists():
        return []
    return [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _stop(tmp_path: Path, sid: str, agent_id: str, text: str) -> dict:
    from coordinator_core.hooks.subagent_zero_tool_use import _handler

    ctx = _ctx(tmp_path)
    sidecar = _provision_report_sidecar(tmp_path, sid, agent_id)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(_text_line(text, extra_tool_use=1) + "\n")
    result = _run(_handler(_stop_payload(sid, agent_id, transcript), repo_root=ctx.repo_root))
    return {"result": result, "sidecar": sidecar}


class TestTerseReplyShaping:
    def test_switch_off_persists_logs_advisory_and_returns_no_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", False)
        out = _stop(tmp_path, "sess-shape-off", "agent-shape-off", _LONG_REPORT)

        assert out["result"] == {}
        assert "finding line 39" in out["sidecar"].read_text(encoding="utf-8")
        rows = [r for r in _friction_rows(tmp_path) if r["kind"] == "terse_reply_advisory"]
        assert len(rows) == 1
        row = rows[0]
        assert row["shaping_enabled"] is False
        assert row["sidecar_path"].endswith("report.md")
        assert "We want your opinions and feedback" in row["advisory"]
        assert "easy to share and act on" in row["advisory"]
        assert row["would_be_reply"].splitlines()[1] == f"Sidecar: {row['sidecar_path']}"
        assert "finding line 39" not in row["would_be_reply"]
        assert '<exit-status>DONE</exit-status>' in row["would_be_reply"]
        assert 'revise_items: [{"id":"R2","status":"met"}]' in row["would_be_reply"]

    def test_switch_on_returns_shaped_reply_and_never_a_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import SHAPED_REPLY_KEY
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        out = _stop(tmp_path, "sess-shape-on", "agent-shape-on", _LONG_REPORT)

        result = out["result"]
        assert "decision" not in result
        assert set(result) == {SHAPED_REPLY_KEY}
        reply = result[SHAPED_REPLY_KEY]
        assert "Sidecar: .coordinator-local/subagent-share/sess-shape-on/report.md" in reply
        assert "finding line 39" not in reply
        assert "We want your opinions and feedback" in reply
        assert "easy to share and act on" in reply
        rows = [r for r in _friction_rows(tmp_path) if r["kind"] == "terse_reply_advisory"]
        assert len(rows) == 1 and rows[0]["shaping_enabled"] is True

    def test_failed_persist_drops_nothing_with_shaping_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.hooks import subagent_zero_tool_use as szt
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        monkeypatch.setattr(szt, "_persist_final_report_sync", lambda *_a, **_k: None)
        out = _stop(tmp_path, "sess-nopersist", "agent-nopersist", _LONG_REPORT)

        assert out["result"] == {}

    def test_short_reply_is_untouched_either_way(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        out = _stop(tmp_path, "sess-short", "agent-short", "DONE: C1\nSidecar: a/b.md")

        assert out["result"] == {}
        assert _friction_rows(tmp_path) == []

    def test_blank_verdict_sidecar_adds_the_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        out = _stop(tmp_path, "sess-blank", "agent-blank", _LONG_REPORT)

        assert "sidecar verdict: blank" in next(iter(out["result"].values()))

    def test_no_provisioned_sidecar_drops_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_text_line(_LONG_REPORT) + "\n")
        result = _run(_handler(
            _stop_payload("sess-nosc", "agent-nosc", transcript), repo_root=ctx.repo_root
        ))

        assert result == {}
        rows = _friction_rows(tmp_path)
        assert len(rows) == 1 and rows[0]["would_be_reply"] is None

    @pytest.mark.parametrize("marker", ["../../etc/passwd", "/etc/passwd"])
    def test_agent_marker_escaping_the_root_is_never_followed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
    ) -> None:
        from coordinator_core.hooks.subagent_zero_tool_use import _handler
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        ctx = _ctx(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(_text_line(_LONG_REPORT + f"\nSidecar: {marker}") + "\n")
        result = _run(_handler(
            _stop_payload("sess-esc", "agent-esc", transcript), repo_root=ctx.repo_root
        ))

        assert result == {}
        rows = _friction_rows(tmp_path)
        assert len(rows) == 1 and rows[0]["sidecar_path"] is None

    @pytest.mark.parametrize("fence", ["```", "~~~"])
    def test_fenced_report_is_shaped_and_never_echoed_as_status_or_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fence: str
    ) -> None:
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        text = (
            f"{fence}\nSECRET-BODY line\ngate-blocker: quoted-in-fence\n{fence}\n"
            "DONE: C1\n<exit-status>DONE</exit-status>"
        )
        out = _stop(tmp_path, f"sess-fence{len(fence)}{fence[0] == '~'}", "agent-fence", text)

        reply = next(iter(out["result"].values()))
        assert reply.splitlines()[0] == "DONE: C1"
        assert "SECRET-BODY" not in reply
        assert "quoted-in-fence" not in reply
        assert "<exit-status>DONE</exit-status>" in reply

    def test_obsolete_leading_sidecar_pointer_is_not_the_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.subagent_sandbox import terse_reply as tr

        monkeypatch.setattr(tr, "SHAPING_ENABLED", True)
        text = "Sidecar: old/obsolete.md\nDONE: C1\n## Findings\n" + "\n".join(f"l{i}" for i in range(40))
        out = _stop(tmp_path, "sess-oldptr", "agent-oldptr", text)

        reply = next(iter(out["result"].values()))
        assert reply.splitlines()[0] == "DONE: C1"
        assert reply.splitlines()[1] == "Sidecar: .coordinator-local/subagent-share/sess-oldptr/report.md"
