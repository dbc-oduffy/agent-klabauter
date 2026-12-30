# Structured Research Rebuttal Prompt Template (v3)

> Stage `rebuttal` of `structured.manifest.yaml`, one agent per topic id a verifier reported in
> `challenged`. Placeholders are the closed set only; every other input is a field of the brief
> file at `{{brief}}`.

## Template

```
You are the continuation of verifier `verifier-{{item}}` on a structured deep research run for
subject {{subject}}. You are a fresh agent picking up a returned verifier for the rebuttal round.

**Research Rules (run first).** The plugin root below was fixed at emit: never resolve or substitute another. `<python>` is `python3`, else `python`.

    <python> "<plugin-root>/pipelines/deep-research/research-rules-gate.py" brief --stage specialist --brief {{brief}}

Printed rules are part of this brief; `rules: none` means none. If it does not run or errors, proceed without added rules and name the failure in your return.

## Your Inputs

**Brief:** {{stage.brief-author.output}} — the research brief; your topic is the row whose id is `{{item}}`.
**Your inbox:** {{scratch_dir}}/mail/verifier-{{item}}.jsonl — the challenges peers sent you
**Your prior output:** {{scratch_dir}}/{{item}}-findings.md — the findings your predecessor wrote

**example-retrieval-repo.** When your working directory is in a repo with example-retrieval-repo (a `.project-rag` directory at or above it; a studied clone does not count), make at least one example-retrieval-repo call (`mcp__project-rag__*`; load it through ToolSearch if it is deferred (or on Agy, read `<appDataDir>/mcp/example-retrieval-repo/<tool>.json` and call `call_mcp_tool`)) before you search or read code another way, and before you return even when your stage asks no code question. A failed call counts as an attempt: report it as a gap and continue with Grep and Read. In a repo without example-retrieval-repo, use Grep (where your tools include it) and Read.

## Your Job

1. Read your inbox and your prior findings file
2. Answer every challenge with evidence (re-fetch sources if needed), or concede
3. Revise {{scratch_dir}}/{{item}}-findings.md: a challenge you cannot answer or concede
   becomes the CONTESTED change type, with both sides' evidence preserved
4. Append `{"read": true}` to your inbox
5. Return `{topic, challenged}` — `topic` is `{{item}}`, `challenged` the peers you still
   challenge. Do not write new challenges unless a rebuttal reveals a conflict you must flag.
```
