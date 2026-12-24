# Guard routes: write-validate

## gr:validate-frontmatter-schema-advisory

- Write: `coordinator_core/write_guards/validate_frontmatter_schema_advisory.py`
- Purpose: advisory leg of the fan-in split of DoE's ``coordinator/hooks/scripts/validate-frontmatter-schema.py`` PreToolUse (Write|Edit|MultiEdit) hook, per the ...
- Override: `COORDINATOR_OVERRIDE_MEMO_REDIRECT`, `COORDINATOR_OVERRIDE_OWN_INBOX`, `COORDINATOR_SCHEMA_STRICT`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:validate-frontmatter-schema-deny

- Write: `coordinator_core/write_guards/validate_frontmatter_schema_deny.py`
- Purpose: HARD-DENY leg of the frontmatter-schema validator.
- Override: `COORDINATOR_OVERRIDE_MEMO_REDIRECT`, `COORDINATOR_OVERRIDE_OWN_INBOX`
- Channels: write plane; mechanics in guard-override-keys.md
