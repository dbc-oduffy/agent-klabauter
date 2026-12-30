# plugin_compose fixture provenance

The plugin files that an ask compose reads, as byte copies of coordinator-content-repo `coordinator/` at `973ffcc241`:
`workflows/plan-blitz.mjs`, `subagent-sandbox-policy.yaml` and `contract/review-signals.json`. `snippets/` is what
marks a folder as a plugin root. `test_compose_cold_cpu_golden.py` composes against this copy, so its pin moves with
the engine only and holds on every box, whatever plugin is installed there. Re-copy the files when an engine change
needs the newer text, and renew the pin with them.
