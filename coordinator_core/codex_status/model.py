"""Incremental native-event ledger; copied fork history is charged once."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime

from coordinator_core.usage.price_table import estimate_usd, RATE_PROVENANCE, model_family
_UNSET = object()


def epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def configure(row, model, effort, speed, observed_at):
    stamp = epoch(observed_at)
    prior = row.get("configuration_at")
    if prior is not None and (stamp is None or stamp < prior):
        return
    if model and model != row.get("model"):
        row.pop("window", None)
        row.pop("used", None)
        row.pop("auto_compact_limit", None)
        row.pop("auto_compact_scope", None)
        row.pop("raw_context_window", None)
    row.update(model=model, effort=effort, speed=speed, configuration_at=stamp)


def empty(root: str) -> dict:
    return {"version": 6, "root": root, "threads": {}, "seen": {}, "files": {},
            "coverage": {"subagents": False, "workflows": False}, "warnings": []}


def thread(state: dict, sid: str) -> dict:
    return state["threads"].setdefault(sid, {"parent": None, "model": None, "effort": None,
                                             "usd": 0.0, "native_usd": 0.0, "canonical_usd": 0.0, "joined_canonical_usd": 0.0,
                                             "native_events": 0, "canonical_events": 0, "joined_canonical_events": 0,
                                             "unpriced_events": 0, "observations": 0, "priced_events": 0})


def warn(state, message):
    if message not in state["warnings"]:
        state["warnings"].append(message)


def attach_parent(state, row, parent):
    if not isinstance(parent, str) or not parent or row.get("parent_conflict"):
        return
    if row.get("parent") and row["parent"] != parent:
        warn(state, "conflicting parent identities; ambiguous child spend is excluded")
        row.update(parent=None, parent_conflict=True)
    else:
        row["parent"] = parent


def counts(raw: dict) -> dict:
    if not isinstance(raw, dict) or any(snake not in raw and camel not in raw for snake, camel in
                                      (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                                       ("cached_input_tokens", "cachedInputTokens"))):
        raise ValueError("native usage is missing required input/output/cache-read counters")
    fields = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
              "cached_input_tokens": "cachedInputTokens", "cache_write_input_tokens": "cacheWriteInputTokens",
              "total_tokens": "totalTokens"}
    out = {}
    for snake, camel in fields.items():
        value = raw.get(snake, raw.get(camel, 0))
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid native token count")
        out[snake] = int(value)
    return out


def _price_usage(state, model, usage, speed):
    if (isinstance(model, str) and model.startswith("gpt-") and usage.get("cache_creation_input_tokens")
            and "ttl_12h_tokens" not in usage):
        warn(state, "cache-write retention unavailable; estimate assumes 30m writes")
    return estimate_usd(model, usage, speed)


def _native_usage_key(turn_id, total):
    return hashlib.sha256(json.dumps([turn_id, total], sort_keys=True).encode()).hexdigest()


def observe_usage(state: dict, sid: str, turn_id: str | None, usage: dict, observed_at=None,
                  pricing_model=_UNSET, pricing_speed=_UNSET) -> None:
    owner = thread(state, sid)
    total = counts(usage.get("total", usage.get("total_token_usage", {})))
    raw_last = usage.get("last", usage.get("last_token_usage", {}))
    last = counts(raw_last)
    if not last["input_tokens"] and not last["output_tokens"]:
        return  # Empty initial/rate-limit snapshots are not a settled request.
    window = usage.get("modelContextWindow", usage.get("model_context_window"))
    observed = epoch(observed_at)
    prior = max(owner.get("usage_at") or 0, owner.get("configuration_at") or 0)
    if isinstance(window, int) and not isinstance(window, bool) and window > 0 and (not prior or observed is not None and observed >= prior):
        owner["window"] = window
        owner["used"] = last["total_tokens"]
        owner["usage_at"] = observed
    if not turn_id:
        warn(state, "usage without a stable turn identity was not priced")
        return
    key = _native_usage_key(turn_id, total)
    previous = owner.get("cumulative")
    owner["cumulative"] = total
    if key in state["seen"]:
        return
    cached, written = last["cached_input_tokens"], last["cache_write_input_tokens"]
    uncached = last["input_tokens"] - cached - written
    if uncached < 0:
        warn(state, "cache counters exceed observed input; usage is unpriced")
        owner["unpriced_events"] += 1
        return
    normalized = {"input_tokens": uncached, "output_tokens": last["output_tokens"],
                  "cache_read_input_tokens": cached, "cache_creation_input_tokens": written}
    if "ttl_12h_tokens" in raw_last:
        normalized["ttl_12h_tokens"] = raw_last["ttl_12h_tokens"]
    priced_model = owner.get("model") if pricing_model is _UNSET else pricing_model
    speed = owner.get("speed") if pricing_speed is _UNSET else pricing_speed
    price = _price_usage(state, priced_model, normalized, speed)
    pending = state.setdefault("pending_unpriced", {})
    if key in pending:
        if price is None:
            return
        old = thread(state, pending.pop(key))
        old["unpriced_events"] -= 1
        old["observations"] -= 1
        old[state.setdefault("pending_counters", {}).pop(key, "native_events")] -= 1
        state.setdefault("pending_models", {}).pop(key, None)
    if price is None:
        pending[key] = sid
        state.setdefault("pending_counters", {})[key] = "native_events"
        state.setdefault("pending_models", {})[key] = priced_model
    else:
        state["seen"][key] = True
    owner["observations"] += 1
    owner["native_events"] += 1
    if price is None:
        owner["unpriced_events"] += 1
    else:
        owner["usd"] += price
        owner.setdefault("native_charges", {})[key] = price
        owner["native_usd"] += price
        owner["priced_events"] += 1
    if priced_model:
        models = owner.setdefault("observed_models", [])
        if priced_model not in models:
            models.append(priced_model)
    # Last usage is one request; lifetime totals cannot safely be priced at
    # the latest model/tier. An initial gap remains explicitly incomplete.
    if previous is None and any(total[field] > last[field] for field in total):
        warn(state, "some usage predates the first priced observation")


def ingest(state: dict, event: dict, source: dict) -> None:
    kind, payload = event.get("type"), event.get("payload") or {}
    method, params = event.get("method"), event.get("params") or {}
    if kind == "coordinator_execution":
        parent, request = payload.get("parent_session_id"), payload.get("request_id")
        if not isinstance(parent, str) or not isinstance(request, str):
            warn(state, "workflow execution lacks parent/request identity")
            return
        key = json.dumps([parent, request])
        execution = state.setdefault("executions", {}).setdefault(key, {
            "parent": parent, "request_id": request})
        if payload.get("phase") == "started":
            execution["started"] = True
        elif payload.get("phase") == "completed":
            ids = payload.get("usage_request_ids", [])
            if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
                warn(state, "workflow terminal receipt has invalid usage identities")
                return
            execution.update(terminal=True, session_id=payload.get("session_id"),
                             usage_status=payload.get("usage_status"),
                             usage_request_ids=ids)
        return
    if kind == "coordinator_usage":
        sid, request = payload.get("session_id"), payload.get("request_id")
        if not isinstance(sid, str) or not isinstance(request, str) or payload.get("usage_format") != "coordinator-canonical-v1":
            warn(state, "workflow usage lacks actual identity or canonical counter format")
            return
        sources = source.setdefault("usage_thread_ids", [])
        if sid not in sources:
            sources.append(sid)
        row = thread(state, sid)
        attach_parent(state, row, payload.get("parent_session_id"))
        configure(row, payload.get("model"), payload.get("effort"), payload.get("service_tier"), event.get("timestamp"))
        native_turn, native_total = payload.get("native_turn_id"), payload.get("native_total_usage")
        joined = isinstance(native_turn, str) and isinstance(native_total, dict)
        if joined:
            key = _native_usage_key(native_turn, counts(native_total))
        else:
            key = hashlib.sha256(json.dumps([sid, request, payload.get("provider")]).encode()).hexdigest()
        state.setdefault("usage_requests", {})[json.dumps([sid, request])] = key
        if (joined and key in state["seen"]) or key in state.get("conflicting_requests", {}):
            return
        usage = payload.get("usage")
        if not isinstance(usage, dict) or any(field not in usage for field in ("input_tokens", "output_tokens",
                                                                             "cache_read_input_tokens", "cache_creation_input_tokens")):
            warn(state, "workflow usage is missing required canonical counters")
            return
        for field in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            value = usage.get(field, 0)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid canonical workflow usage")
        price = _price_usage(state, payload.get("model"), usage, payload.get("service_tier"))
        if not joined:
            # Only complete, priceable observations establish a charge. A later complete
            # observation can still repair a previously unknown rate.
            tier = payload.get("service_tier") or "default"
            basis = [payload.get("model"), {"standard": "default", "priority": "fast"}.get(tier, tier),
                     *[usage.get(name, 0) for name in ("input_tokens", "output_tokens",
                       "cache_read_input_tokens", "cache_creation_input_tokens", "ttl_12h_tokens")]]
            previous = state["seen"].get(key)
            if previous is not None:
                if price is not None and previous["basis"] != basis:
                    del state["seen"][key]
                    state.setdefault("conflicting_requests", {})[key] = True
                    row["canonical_usd"] -= previous["price"]
                    row["usd"] -= previous["price"]
                    row["priced_events"] -= 1
                    row["unpriced_events"] += 1
                    row.get("canonical_responses", {}).pop(request, None)
                    warn(state, f"conflicting workflow usage for {sid}/{request}; cost unknown")
                return
        pending = state.setdefault("pending_unpriced", {})
        counter = "joined_canonical_events" if joined else "canonical_events"
        if key in pending:
            if price is None:
                return
            old = thread(state, pending.pop(key))
            old["unpriced_events"] -= 1
            old["observations"] -= 1
            # A native observation can be repaired by canonical data and vice versa.
            prior_counter = state.setdefault("pending_counters", {}).pop(key, counter)
            old[prior_counter] -= 1
            state.setdefault("pending_models", {}).pop(key, None)
        if price is None:
            pending[key] = sid
            state.setdefault("pending_counters", {})[key] = counter
            state.setdefault("pending_models", {})[key] = payload.get("model")
        else:
            state["seen"][key] = True if joined else {"basis": basis, "price": price}
        row["observations"] += 1
        row[counter] += 1
        if payload.get("model"):
            models = row.setdefault("observed_models", [])
            if payload["model"] not in models:
                models.append(payload["model"])
        if price is None:
            row["unpriced_events"] += 1
        else:
            if joined:
                row.setdefault("native_charges", {})[key] = price
            elif payload.get("provider") == "codex" and re.fullmatch(r"resp_[A-Za-z0-9_-]+", request):
                # Broker execution IDs include the fire and ordinal, separated by a colon.
                row.setdefault("canonical_responses", {})[request] = price
            row["usd"] += price
            row["joined_canonical_usd" if joined else "canonical_usd"] += price
            row["priced_events"] += 1
        return
    if kind == "session_meta" and not source.get("thread_id"):
        sid = payload.get("id")
        if not isinstance(sid, str) or not sid:
            return
        source["thread_id"] = sid
        owner = thread(state, sid)
        parent = payload.get("parent_thread_id")
        if parent is None and isinstance(payload.get("source"), dict):
            parent = (payload["source"].get("subagent", {}).get("thread_spawn", {}).get("parent_thread_id"))
        attach_parent(state, owner, parent or source.get("parent_override"))
        owner["cwd"] = payload.get("cwd")
        owner["cli_version"] = payload.get("cli_version")
        return
    if method == "thread/started":
        metadata = params.get("thread", {})
        sid = metadata.get("id")
        if sid:
            owner = thread(state, sid)
            attach_parent(state, owner, metadata.get("parentThreadId"))
            owner["cwd"] = metadata.get("cwd")
            configure(owner, metadata.get("model"), metadata.get("reasoningEffort"), None, event.get("timestamp"))
        return
    if method == "thread/tokenUsage/updated":
        sid = params.get("threadId")
        if sid:
            observe_usage(state, sid, params.get("turnId"), params.get("tokenUsage") or {}, event.get("timestamp"))
        return
    if method == "model/rerouted" and params.get("threadId"):
        row = thread(state, params["threadId"])
        configure(row, params.get("toModel"), row.get("effort"), row.get("speed"), event.get("timestamp"))
        return
    if method == "thread/compacted" or (method == "item/completed" and (params.get("item") or {}).get("type") == "contextCompaction"):
        if params.get("threadId"):
            thread(state, params["threadId"]).pop("used", None)
        return
    sid = source.get("thread_id")
    if not sid:
        return
    owner = thread(state, sid)
    if kind == "token_usage_record":
        response_id = payload.get("response_id")
        turn = payload.get("turn_id")
        if (payload.get("thread_id") == sid and isinstance(turn, str) and turn
                and isinstance(response_id, str) and response_id):
            key = _native_usage_key(turn, counts(payload.get("thread_token_usage")))
            ids = owner.setdefault("native_response_ids", {})
            # Conflicting response IDs for one observation leave its overlap unknown.
            ids[key] = response_id if ids.get(key, response_id) == response_id else None
        return
    if kind == "turn_context":
        model = payload.get("model")
        mode = payload.get("collaboration_mode")
        settings = mode.get("settings") if isinstance(mode, dict) else None
        effort = payload.get("effort") or (settings.get("reasoning_effort") if isinstance(settings, dict) else None)
        source.update(model=model, effort=effort, speed=payload.get("service_tier"))
        configure(owner, model, effort, payload.get("service_tier"), event.get("timestamp"))
        if owner.get("configuration_at") == epoch(event.get("timestamp")):
            owner.pop("auto_compact_limit", None)
            owner["auto_compact_scope"] = payload.get("model_auto_compact_token_limit_scope")
            owner.pop("raw_context_window", None)
            raw = payload.get("model_context_window")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                owner["raw_context_window"] = raw
            limit = payload.get("model_auto_compact_token_limit")
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                owner["auto_compact_limit"] = limit
            if isinstance(payload.get("profile"), str):
                owner["profile"] = payload["profile"]
        source["turn_id"] = payload.get("turn_id")
    elif kind == "event_msg" and payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
        observe_usage(state, sid, source.get("turn_id"), payload["info"], event.get("timestamp"), source.get("model"), source.get("speed"))
    elif kind == "compacted":
        owner.pop("used", None)  # Lifetime spend survives; old context doesn't.


def repriceable_threads(state: dict) -> set[str]:
    """Threads holding unpriced events whose model the price table now knows."""
    models = state.get("pending_models", {})
    threads = state.get("threads", {})

    def known(key: str, sid: str) -> bool:
        # Pending rows persisted before pending_models existed carry no model; fall back to the thread's.
        if key in models:
            return bool(model_family(models[key]))
        return any(model_family(m) for m in threads.get(sid, {}).get("observed_models", []))
    return {sid for key, sid in state.get("pending_unpriced", {}).items() if known(key, sid)}


def own_thread(state: dict) -> str:
    """The thread whose usage is this session's own: the thread the hook's own transcript carried, else the session id."""
    return state.get("own_thread") or state["root"]


def descendants(state: dict) -> set[str]:
    selected = {state["root"], own_thread(state)}
    while True:
        added = {sid for sid, row in state["threads"].items() if row.get("parent") in selected}
        if added <= selected:
            return selected
        selected |= added


def summary(state: dict, alias: str | None = None) -> dict:
    root = thread(state, own_thread(state))
    included = descendants(state)
    rows = [row for sid, row in state["threads"].items() if sid in included]
    overlap = False
    usd = 0.0
    priced_events = 0
    for row in rows:
        native = {}
        identities = row.get("native_response_ids", {})
        for key, charge in row.get("native_charges", {}).items():
            response = identities.get(key)
            if response:
                native[response] = max(charge, native.get(response, 0.0))
        canonical = row.get("canonical_responses", {})
        # Three independently supported lower bounds. Unknown IDs on either
        # stream cannot establish that its subtotal is additional spend.
        response_sum = sum(max(native.get(r, 0.0), canonical.get(r, 0.0))
                           for r in native.keys() | canonical.keys())
        usd += max(row["native_usd"] + row["joined_canonical_usd"], row["canonical_usd"], response_sum)
        priced_events += row.get("priced_events", 0) - len(native.keys() & canonical.keys())
        native_count = row["native_events"] + row["joined_canonical_events"]
        if native_count and row["canonical_events"]:
            overlap |= len(native) != native_count or len(canonical) != row["canonical_events"]
    warnings = list(state["warnings"])
    if any(sid not in included and (row.get("observations") or row.get("unpriced_events"))
           for sid, row in state["threads"].items()):
        warnings.append("observed usage has unknown or unrelated parent ownership; excluded from this root estimate")
    if overlap:
        warnings.append("native and workflow recorders overlap without a request join; only proven distinct responses contribute beyond each stream subtotal")
    remaining = None
    if root.get("window") and root.get("used") is not None:
        remaining = max(0, min(100, 100 * (1 - root["used"] / root["window"])))
    executions = [e for e in state.get("executions", {}).values() if e["parent"] in included]
    requests = state.get("usage_requests", {})
    missing_terminal = [e["request_id"] for e in executions if not e.get("terminal")]
    missing_usage = [e["request_id"] for e in executions if not (
        e.get("started") and e.get("terminal") and e.get("usage_status") in {"appended", "duplicate"}
        and e.get("session_id") in included and e.get("usage_request_ids")
        and all(requests.get(json.dumps([e["session_id"], request])) in state["seen"]
                for request in e["usage_request_ids"]))]
    covered = {json.dumps([e.get("session_id"), request]) for e in executions
               for request in e.get("usage_request_ids", [])}
    untracked = [key for key in requests if json.loads(key)[0] in included and key not in covered]
    coverage = dict(state["coverage"])
    registered = state.get("registered_inventory", {})
    if registered:
        expected = registered.get("expected", {})
        missing_usage_ids = set(missing_usage)
        workflow_sessions = {e.get("session_id") for e in executions
                             if e["request_id"] not in missing_usage_ids}
        coverage["subagents"] = bool(registered.get("complete") and state.get("backlog_complete")
            and included <= set(expected) | workflow_sessions
            and all(sid in included and thread(state, sid).get("observations")
                    and (sid == state["root"] or record.get("ended"))
                    and record.get("transcript_path") in state["files"]
                    for sid, record in expected.items()))
    if executions:
        coverage["workflows"] = bool(not missing_usage and not untracked and state.get("backlog_complete"))
    return {"session_id": state["root"], "alias": alias, "model": root.get("model"),
            "effort": root.get("effort"), "remaining_percent": remaining,
            "context_window": root.get("window"), "captured_at": root.get("usage_at"),
            "context_basis": "observed model context window; not an independently observed compaction threshold",
            "usd": usd, "priced_events": priced_events,
            "unpriced_events": sum(r["unpriced_events"] for r in rows), "threads": len(rows),
            "coverage": coverage, "warnings": warnings,
            "execution_inventory": {"expected": len(executions), "missing_terminal": missing_terminal,
                                    "missing_usage": missing_usage, "untracked_usage": untracked},
            "registered_inventory": registered,
            "backlog_complete": state.get("backlog_complete", False),
            "rate_provenance": {m: RATE_PROVENANCE.get(model_family(m), {"basis": "legacy engine price table" if model_family(m) else "unpriced; no known model rate"})
                                for m in {model for r in rows for model in [r.get("model"), *r.get("observed_models", [])]} if m}}


def missing_inputs(state: dict, value: dict, searched: str) -> list[str]:
    """Why context or cost is unknown, from the current state only; empty when both are known.

    `searched` names the Codex sessions directory a missing rollout was looked for in.
    """
    context_missing = value.get("context_percent") is None
    cost_missing = not value.get("priced_events")
    if not (context_missing or cost_missing):
        return []
    own = own_thread(state)
    included = descendants(state)
    rows = {sid: row for sid, row in state["threads"].items() if sid in included}
    seen = any(row.get("observations") or row.get("unpriced_events") for row in rows.values())
    read = seen or any(source.get("thread_id") in included for source in state["files"].values())
    reasons = []
    if not read:
        reasons.append(f"no rollout found for thread {own}; looked in {searched} (today's and yesterday's "
                       "directories) and the registered transcripts; pass --rollout")
    others = sorted(sid for sid, row in state["threads"].items()
                    if sid not in included and (row.get("observations") or row.get("unpriced_events")))
    if others:
        reasons.append(f"usage found only under thread {', '.join(others)}, not this session's own thread {own}")
    if read and not seen:
        reasons.append(f"rollout read but it has no usage row yet (thread {own})")
    if seen and cost_missing:
        models = set(state.get("pending_models", {}).values())
        models |= {m for row in rows.values() for m in row.get("observed_models", [])}
        found = False
        for model in sorted(models, key=str):
            found = True
            if not model:
                reasons.append("usage read but no model id was recorded for it")
            elif not model_family(model):
                reasons.append(f"usage read but model id {model} has no price in the price table")
            else:
                tiers = {row.get("speed") for row in rows.values()} - {None}
                reasons.append(f"usage read but the service tier {', '.join(sorted(map(str, tiers))) or 'default'} "
                               f"has no price for {model}")
        if not found:
            reasons.append("usage read but no event could be priced")
    if seen and context_missing:
        reasons.append("usage read but it reports no context window")
    return reasons
